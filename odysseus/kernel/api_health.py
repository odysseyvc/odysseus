"""Unified API key expiry & credit exhaustion watchdog across all external services.

Detects invalid/expired keys (401/403), exhausted credits/quotas (402 / billing messages),
and low prepaid Vobiz balances both inline during live calls and via free read-only probes.
Persists alert state in ``api_health.json`` with a 12-hour cooldown per (service, status),
auto-clears on recovery, and routes alerts through Telegram if WhatsApp/Vobiz fails.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..journal import Journal
from ..storage import atomic_write_json

SERVICE_INFO: dict[str, dict[str, str]] = {
    "anthropic": {
        "title": "Anthropic (main LLM)",
        "impact": "replies and background tasks",
        "fix": "top up billing or replace ANTHROPIC_API_KEY in settings",
    },
    "openai": {
        "title": "OpenAI",
        "impact": "specialist routing, voice, or image tools",
        "fix": "top up billing or replace OPENAI_API_KEY in settings",
    },
    "gemini": {
        "title": "Google Gemini",
        "impact": "specialist routing or embeddings",
        "fix": "check quota/billing or replace GEMINI_API_KEY in settings",
    },
    "xai": {
        "title": "xAI (Grok)",
        "impact": "specialist routing and X search",
        "fix": "top up billing or replace XAI_API_KEY in settings",
    },
    "exa": {
        "title": "Exa Web Search",
        "impact": "live web search and page reading",
        "fix": "top up Exa credits or replace EXA_API_KEY in settings",
    },
    "mistral": {
        "title": "Mistral (OCR & Voice)",
        "impact": "document OCR and voice notes",
        "fix": "top up Mistral billing or replace MISTRAL_API_KEY in settings",
    },
    "reducto": {
        "title": "Reducto Document Parser",
        "impact": "high-accuracy financial PDF/table/chart extraction",
        "fix": "top up credits or replace REDUCTO_API_KEY in settings",
    },
    "e2b": {
        "title": "E2B Code Sandbox",
        "impact": "running Python scripts and creating decks/PDFs",
        "fix": "top up E2B credits or replace E2B_API_KEY in settings",
    },
    "browser_use": {
        "title": "Browser Automation",
        "impact": "browsing signed-in websites and DocSend decks",
        "fix": "top up Browser Use credits or replace BROWSER_USE_API_KEY in settings",
    },
    "steel": {
        "title": "Steel Cloud Browser",
        "impact": "persistent cloud browser sessions",
        "fix": "top up Steel billing or replace STEEL_API_KEY in settings",
    },
    "composio": {
        "title": "Composio Connector",
        "impact": "third-party app integrations",
        "fix": "check Composio billing or replace COMPOSIO_API_KEY in settings",
    },
    "vobiz": {
        "title": "Vobiz WhatsApp",
        "impact": "sending or receiving WhatsApp messages",
        "fix": "recharge your Vobiz wallet or check VOBIZ_AUTH_ID / VOBIZ_AUTH_TOKEN",
    },
    "meta_whatsapp": {
        "title": "Meta WhatsApp Token",
        "impact": "WhatsApp reactions, typing indicators, or direct delivery",
        "fix": "refresh the permanent system-user WHATSAPP_TOKEN",
    },
    "deepgram": {
        "title": "Deepgram Speech-to-Text",
        "impact": "fast voice note transcription",
        "fix": "top up Deepgram credits or replace DEEPGRAM_API_KEY",
    },
    "groq": {
        "title": "Groq Speech-to-Text",
        "impact": "fast voice note transcription",
        "fix": "check Groq quota or replace GROQ_API_KEY",
    },
    "serper": {
        "title": "Serper Search",
        "impact": "fast factual web search",
        "fix": "top up Serper credits or replace SERPER_API_KEY",
    },
    "brave": {
        "title": "Brave Search",
        "impact": "fast factual web search",
        "fix": "check Brave Search billing or replace BRAVE_API_KEY",
    },
    "github": {
        "title": "GitHub",
        "impact": "sourcing signals and reading notes sync",
        "fix": "refresh GITHUB_TOKEN or ODYSSEUS_READING_TOKEN",
    },
    "attio": {
        "title": "Attio CRM",
        "impact": "reading and filing firm pipeline records",
        "fix": "replace ATTIO_API_KEY or run /disconnect attio then /connect attio",
    },
    "x": {
        "title": "X (Twitter) API",
        "impact": "reading your X timeline, bookmarks, and live founder posts (falling back to web search meanwhile)",
        "fix": "top up API credits at console.x.com",
    },
    "granola": {
        "title": "Granola",
        "impact": "reading meeting notes and transcripts",
        "fix": "run /disconnect granola then /connect granola",
    },
    "docsend": {
        "title": "DocSend",
        "impact": "reading data rooms and deck analytics",
        "fix": "run /disconnect docsend then /connect docsend",
    },
    "harmonic": {
        "title": "Harmonic",
        "impact": "startup company and founder database lookups",
        "fix": "check Harmonic credits or reconnect",
    },
}

_STATUS_RE = re.compile(r"\b(401|402|403)\b")
_CREDITS_RE = re.compile(
    r"(?i)(?:"
    r"credit balance is too low|"
    r"credits?\s*depleted|"
    r"insufficient[_ ]quota|"
    r"insufficient[_ ](?:balance|credits?|funds)|"
    r"payment\s+required|"
    r"exceeded\s+your\s+current\s+quota|"
    r"out\s+of\s+credits|"
    r"billing\s+hard\s+limit|"
    r"billing_not_active|"
    r"account\s+balance\s*(?:is|has)?\s*(?:too\s+)?(?:low|zero|empty)|"
    r"top\s+up.*credit|"
    r"purchase\s+more\s+credits"
    r")"
)
_AUTH_RE = re.compile(
    r"(?i)(?:"
    r"invalid[_ ]api[_ ]key|"
    r"incorrect\s+api\s+key|"
    r"authentication[_ ]error|"
    r"unauthori[sz]ed|"
    r"token[_ ](?:has[_ ])?expired|"
    r"invalid[_ ]token|"
    r"api[_ ]key.*(?:expired|invalid|not\s+valid|revoked)|"
    r"invalid\s+x-api-key|"
    r"invalid\s+auth(?:entication)?|"
    r"error\s+validating\s+access\s+token|"
    r"session\s+has\s+expired|"
    r"\"code\"\s*:\s*190"
    r")"
)


def _extract_status(exc_or_msg: Any, explicit: int | None = None) -> int | None:
    if explicit is not None:
        return int(explicit)
    for attr in ("status_code", "status"):
        val = getattr(exc_or_msg, attr, None)
        if isinstance(val, int) and val > 0:
            return val
    resp = getattr(exc_or_msg, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int) and val > 0:
            return val
    text = str(exc_or_msg or "")
    m = _STATUS_RE.search(text)
    return int(m.group(1)) if m else None


def _extract_text(exc_or_msg: Any) -> str:
    if isinstance(exc_or_msg, str):
        return exc_or_msg
    parts = [str(exc_or_msg or "")]
    for attr in ("body", "message"):
        val = getattr(exc_or_msg, attr, None)
        if val:
            parts.append(str(val))
    resp = getattr(exc_or_msg, "response", None)
    if resp is not None:
        rtxt = getattr(resp, "text", None)
        if isinstance(rtxt, str) and rtxt:
            parts.append(rtxt[:500])
    return " ".join(parts)


def classify_provider_error(service: str, exc_or_msg: Any, status_code: int | None = None) -> tuple[str, str] | None:
    """Classify an external provider failure as ``('credits_exhausted'|'auth_expired', detail)`` or ``None``."""
    code = _extract_status(exc_or_msg, status_code)
    text = " ".join(_extract_text(exc_or_msg).split())
    if code == 402 or _CREDITS_RE.search(text):
        return "credits_exhausted", text[:160] or "HTTP 402"
    if code == 401:
        return "auth_expired", text[:160] or "HTTP 401"
    if code == 403 and _AUTH_RE.search(text):
        return "auth_expired", text[:160] or "HTTP 403"
    return None


def _extract_numeric_balance(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    for key in ("balance", "cash_credits", "wallet_balance", "credits", "available_balance"):
        val = payload.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        if isinstance(val, str):
            try:
                return float(val.replace(",", "").strip())
            except ValueError:
                pass
    for nested_key in ("account", "data", "wallet"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_numeric_balance(nested)
            if found is not None:
                return found
    return None


class ApiHealthMonitor:
    """Tracks API key / credit health across services, deduplicates alerts on disk, and probes proactively."""

    def __init__(
        self,
        state_file: Path,
        journal: Journal,
        send: Callable[[str], Awaitable[None]],
        *,
        fallback_send: Callable[[str], Awaitable[None]] | None = None,
        cooldown_s: float = 43200.0,
        clock: Callable[[], float] = time.time,
        vobiz_low_balance: float = 200.0,
    ):
        self._file = Path(state_file)
        self._journal = journal
        self._send = send
        self._fallback_send = fallback_send
        self._cooldown_s = max(60.0, float(cooldown_s))
        self._clock = clock
        self._vobiz_low_balance = max(0.0, float(vobiz_low_balance))
        self._tasks: set[asyncio.Task[Any]] = set()
        self._state: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def _save(self) -> None:
        try:
            atomic_write_json(self._file, self._state)
        except OSError as e:
            self._journal.write("error", where="api_health.save", error=type(e).__name__)

    @staticmethod
    def format_alert(service: str, status: str, detail: str = "", balance: str = "") -> str:
        meta = SERVICE_INFO.get(service, {
            "title": service.replace("_", " ").title(),
            "impact": "related features",
            "fix": "check your API key and billing settings",
        })
        title, impact, fix = meta["title"], meta["impact"], meta["fix"]
        if status == "credits_exhausted":
            return f"⚠️ **{title} credits are exhausted** — {impact} won't work until you {fix}."
        if status == "low_balance":
            bal = f" ({balance})" if balance else ""
            return f"⚠️ **{title} balance is running low**{bal} — recharge soon so {impact} won't stop."
        return f"⚠️ **{title} API key/token appears expired or invalid** — {impact} won't work until you {fix}."

    async def _deliver_alert(self, service: str, msg: str, reason: str) -> None:
        primary_is_fallback = service in ("vobiz", "meta_whatsapp") and self._fallback_send is not None
        targets = [self._fallback_send] if primary_is_fallback else [self._send]
        if not primary_is_fallback and self._fallback_send is not None:
            targets.append(self._fallback_send)
        for fn in targets:
            if fn is None:
                continue
            try:
                await fn(msg)
                self._journal.write("api_health_alert", service=service, status=reason)
                return
            except Exception:
                continue
        self._journal.write("error", where="api_health.send", service=service)

    def _schedule_alert(self, service: str, status: str, balance: str = "") -> None:
        now_t = self._clock()
        rec = self._state.setdefault(service, {})
        last_at = float(rec.get("last_alerted_at") or 0.0)
        if rec.get("alerted_status") == status and (now_t - last_at) < self._cooldown_s:
            self._save()
            return
        rec["last_alerted_at"] = now_t
        rec["alerted_status"] = status
        self._save()
        msg = self.format_alert(service, status, rec.get("detail", ""), balance=balance)
        try:
            task = asyncio.get_running_loop().create_task(self._deliver_alert(service, msg, status))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        except RuntimeError:
            pass

    def report_error(self, service: str, exc_or_msg: Any, status_code: int | None = None) -> str | None:
        """Record an error if auth/billing related; schedules proactive alert and returns plain-English notice."""
        classified = classify_provider_error(service, exc_or_msg, status_code=status_code)
        if classified is None:
            return None
        reason, detail = classified
        rec = self._state.setdefault(service, {})
        rec["status"] = reason
        rec["detail"] = detail[:160]
        rec["updated_at"] = self._clock()
        self._journal.write("api_health", service=service, status=reason, detail=detail[:160])
        self._schedule_alert(service, reason)
        return self.format_alert(service, reason, detail)

    def report_low_balance(self, service: str, balance: float, currency: str = "₹") -> str | None:
        """Trigger a low-balance warning when prepaid balance falls below threshold."""
        rec = self._state.setdefault(service, {})
        rec["balance"] = round(float(balance), 2)
        if balance >= self._vobiz_low_balance:
            self.report_ok(service)
            return None
        rec["status"] = "low_balance"
        rec["detail"] = f"{currency}{balance:.2f}"
        rec["updated_at"] = self._clock()
        self._journal.write("api_health", service=service, status="low_balance", balance=round(balance, 2))
        self._schedule_alert(service, "low_balance", balance=f"{currency}{balance:.2f}")
        return self.format_alert(service, "low_balance", balance=f"{currency}{balance:.2f}")

    def report_ok(self, service: str) -> None:
        """Clear degraded status once a service succeeds again."""
        rec = self._state.get(service)
        if not rec:
            self._state[service] = {"status": "ok", "detail": "", "updated_at": self._clock(), "last_alerted_at": 0.0, "alerted_status": ""}
            self._save()
            return
        if rec.get("status") != "ok":
            self._journal.write("api_health", service=service, status="recovered")
            rec["status"] = "ok"
            rec["detail"] = ""
            rec["alerted_status"] = ""
            rec["last_alerted_at"] = 0.0
            rec["updated_at"] = self._clock()
            self._save()

    def degraded(self) -> list[tuple[str, dict[str, Any]]]:
        return [(svc, dict(rec)) for svc, rec in sorted(self._state.items()) if rec.get("status") not in (None, "", "ok")]

    def format_status(self, include_healthy: bool = False) -> str:
        bad = self.degraded()
        if not bad:
            if not include_healthy:
                return ""
            checked = sorted(k for k, v in self._state.items() if v.get("status") == "ok")
            if not checked:
                return "All API keys and credits look healthy (no issues detected)."
            names = ", ".join(SERVICE_INFO.get(s, {}).get("title", s) for s in checked)
            return f"All checked API services are healthy ({names})."
        lines = []
        for svc, rec in bad:
            st = rec.get("status", "issue")
            label = {"auth_expired": "key/token expired or invalid", "credits_exhausted": "credits exhausted", "low_balance": f"low balance ({rec.get('detail', '')})"}.get(st, st)
            meta = SERVICE_INFO.get(svc, {"title": svc, "fix": "check settings"})
            lines.append(f"- **{meta['title']}**: {label} — {meta['fix']}")
        return "\n".join(lines)

    async def probe_all(self, settings: Any, http_client: Any = None) -> dict[str, str]:
        """Run free read-only health/balance probes against configured APIs."""
        import httpx

        owns = http_client is None
        client = http_client or httpx.AsyncClient(timeout=10.0, follow_redirects=True)
        outcomes: dict[str, str] = {}
        try:
            checks: list[tuple[str, str, str, dict[str, str], dict[str, Any] | None]] = []
            if getattr(settings, "anthropic_api_key", ""):
                checks.append((
                    "anthropic", "POST", "https://api.anthropic.com/v1/messages/count_tokens",
                    {"x-api-key": settings.anthropic_api_key, "anthropic-version": "2023-06-01"},
                    {"model": getattr(settings, "fast_model", "") or "claude-haiku-4-5", "messages": [{"role": "user", "content": "hi"}]},
                ))
            if getattr(settings, "mistral_api_key", ""):
                checks.append(("mistral", "GET", "https://api.mistral.ai/v1/models", {"Authorization": f"Bearer {settings.mistral_api_key}"}, None))
            if getattr(settings, "e2b_api_key", ""):
                checks.append(("e2b", "GET", "https://api.e2b.dev/sandboxes", {"X-API-Key": settings.e2b_api_key}, None))
            if getattr(settings, "openai_api_key", ""):
                checks.append(("openai", "GET", "https://api.openai.com/v1/models", {"Authorization": f"Bearer {settings.openai_api_key}"}, None))
            if getattr(settings, "gemini_api_key", ""):
                checks.append(("gemini", "GET", "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1", {"x-goog-api-key": settings.gemini_api_key}, None))
            if getattr(settings, "whatsapp_token", ""):
                checks.append(("meta_whatsapp", "GET", "https://graph.facebook.com/v27.0/me/permissions", {"Authorization": f"Bearer {settings.whatsapp_token}"}, None))
            if getattr(settings, "vobiz_auth_id", "") and getattr(settings, "vobiz_auth_token", ""):
                vobiz_chan = getattr(settings, "vobiz_channel_id", "")
                vobiz_url = (
                    f"https://api.vobiz.ai/api/v1/Account/{settings.vobiz_auth_id}/WhatsApp/Channel/{vobiz_chan}/Template/"
                    if vobiz_chan
                    else f"https://api.vobiz.ai/api/v1/Account/{settings.vobiz_auth_id}/"
                )
                checks.append((
                    "vobiz", "GET", vobiz_url,
                    {"X-Auth-ID": settings.vobiz_auth_id, "X-Auth-Token": settings.vobiz_auth_token}, None,
                ))

            async def _probe_one(svc: str, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None) -> None:
                try:
                    if method == "POST":
                        resp = await client.post(url, headers=headers, json=body)
                    else:
                        resp = await client.get(url, headers=headers)
                    sc = int(getattr(resp, "status_code", 0) or 0)
                    txt = str(getattr(resp, "text", "") or "")[:500]
                    if sc in (401, 402, 403):
                        notice = self.report_error(svc, txt or f"HTTP {sc}", status_code=sc)
                        outcomes[svc] = "degraded" if notice else "ok"
                        return
                    if 200 <= sc < 300:
                        if svc == "vobiz":
                            try:
                                bal = _extract_numeric_balance(resp.json())
                            except Exception:
                                bal = None
                            if bal is not None and bal < self._vobiz_low_balance:
                                self.report_low_balance("vobiz", bal)
                                outcomes[svc] = "low_balance"
                                return
                        self.report_ok(svc)
                        outcomes[svc] = "ok"
                    else:
                        outcomes[svc] = f"http_{sc}"
                except Exception:
                    outcomes[svc] = "unreachable"

            await asyncio.gather(*(_probe_one(*c) for c in checks))
        finally:
            if owns:
                await client.aclose()
        self._journal.write("api_health_probe", services=outcomes)
        return outcomes

    async def run_forever(self, settings: Any, first_after_s: float = 180.0, every_s: float = 6 * 3600.0) -> None:
        await asyncio.sleep(first_after_s)
        while True:
            try:
                await self.probe_all(settings)
            except Exception as e:
                self._journal.write("error", where="api_health.probe", error=type(e).__name__)
            await asyncio.sleep(every_s)

    async def wait(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
