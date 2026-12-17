"""Live Phone Concierge & Two-Way Realtime Voice (Twilio + Vapi + Realtime Voice APIs).

Lets Odysseus place real outbound phone calls on the owner's behalf (restaurant reservations, customer-service
holds, bill negotiation, clinic appointments) AND call/answer the owner for hands-free live voice conversation.

Why this beats closed phone agents:
  * floor-gated call brief   every outbound call to a third party ALWAYS waits for owner approval (`floor=True`) with
                             a code-written brief: callee name, E.164 phone number, objective, max USD commitment cap,
                             and hard disclosure rules.
  * hard PII firewall        code injects mandatory non-disclosure rules (never share SSN, passwords, OTPs, or payment
                             cards) into every outbound voice prompt.
  * verified webhooks        Vapi (`X-Vapi-Secret`) and Twilio (`X-Twilio-Signature`) webhooks fail closed on missing
                             or invalid signatures.
  * tainted transcripts      post-call transcripts from third parties are marked untrusted in `Taint` and optionally
                             wake waiting goals in `goals.py`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode

from .gate import ALLOW, ASK, Gate
from .journal import Journal
from .storage import atomic_write_json
from .taint import Taint

PHONE_CALL = "mcp__odysseus__phone_call"
PHONE_CALL_OWNER = "mcp__odysseus__phone_call_owner"
PHONE_STATUS = "mcp__odysseus__phone_status"
PHONE_HANGUP = "mcp__odysseus__phone_hangup"

GUARDED = {
    "phone_call": PHONE_CALL,
    "phone_call_owner": PHONE_CALL_OWNER,
}

VAPI_CALL_URL = "https://api.vapi.ai/call/phone"
VAPI_GET_URL = "https://api.vapi.ai/call"
TWILIO_API_BASE = "https://api.twilio.com/2010-04-01/Accounts"

_E164 = re.compile(r"^\+[1-9]\d{6,14}$")
NEVER_SHARE = (
    "HARD SECURITY RULES: Never disclose passwords, one-time verification codes (OTPs), SSNs, "
    "bank credentials, or payment card numbers. Never commit to spending more than the approved maximum."
)

HttpCall = Callable[[str, str, dict[str, str], Any, float], Awaitable[tuple[int, dict[str, Any]]]]


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


_COMMUTE_SPLIT_RE = re.compile(
    r"(?i)(?:\n+|\b(?:first|second|third|fourth|fifth|next)\s+(?:call|meeting)\s*(?:was\s+with|with|:)?\s*)"
)
_COMMUTE_FOUNDER_RE = re.compile(
    r"([A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+){1,2})\s*(?:\(([^)]+)\)|(?:from|at|of|building)\s+([A-Z][A-Za-z0-9&.\- ]{2,40}))",
)


def extract_commute_debriefs(transcript: str) -> list[dict[str, Any]]:
    """Split a commute voice debrief transcript into structured founder capture dicts."""
    raw = str(transcript or "").strip()
    if not raw:
        return []
    segments = [s.strip() for s in _COMMUTE_SPLIT_RE.split(raw) if s and len(s.strip()) > 10]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, seg in enumerate(segments, 1):
        m = _COMMUTE_FOUNDER_RE.search(seg)
        if not m:
            continue
        name = " ".join(m.group(1).split())[:80]
        comp = " ".join(str(m.group(2) or m.group(3) or "").split(".,;")[0].split())[:90]
        low = seg.lower()
        status = "met"
        for kw, st in (("invested", "invested"), ("diligence", "diligence"), ("pass", "passed"), ("revisit", "revisit")):
            if kw in low:
                status = st
                break
        rev_m = re.search(r"\b(20\d\d-\d{2}-\d{2})\b", seg)
        k = name.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append({
            "name": name,
            "company": comp,
            "status": status,
            "verdict": status,
            "revisit_at": rev_m.group(1) if rev_m else "",
            "channel": "commute_voice_call",
            "summary": " ".join(seg.split())[:300],
            "source_ref": f"commute:{idx}:{k}",
        })
    return out


def normalize_e164(phone: str) -> str:
    raw = str(phone or "").strip()
    if not raw:
        return ""
    digits = "".join(c for c in raw if c.isdigit())
    if raw.startswith("+"):
        candidate = "+" + digits
    elif len(digits) == 10:
        candidate = "+1" + digits
    else:
        candidate = "+" + digits
    return candidate if _E164.fullmatch(candidate) else ""


def verify_twilio_signature(auth_token: str, url: str, params: dict[str, str], signature: str) -> bool:
    """Validate Twilio's X-Twilio-Signature (HMAC-SHA1 of URL + sorted form params)."""
    if not auth_token or not signature:
        return False
    payload = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    digest = hmac.new(auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


async def _default_http(method: str, url: str, headers: dict[str, str], body: Any = None, timeout: float = 45.0) -> tuple[int, dict[str, Any]]:
    from .kernel.runtime import get_shared_http_client
    client = get_shared_http_client()
    if isinstance(body, dict) and headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
        r = await client.request(method, url, headers=headers, data=body, timeout=timeout)
    elif body is not None:
        r = await client.request(method, url, headers=headers, json=body, timeout=timeout)
    else:
        r = await client.request(method, url, headers=headers, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:400]}
    return r.status_code, data if isinstance(data, dict) else {"data": data}


class PhoneConcierge:
    """Outbound phone concierge and live voice bridge over Vapi and/or Twilio."""

    def __init__(
        self,
        state_file: Path,
        journal: Journal,
        *,
        vapi_api_key: str = "",
        vapi_phone_id: str = "",
        vapi_webhook_secret: str = "",
        twilio_account_sid: str = "",
        twilio_auth_token: str = "",
        twilio_from_number: str = "",
        owner_phone: str = "",
        public_url: str = "",
        voice_provider: str = "openai",
        taint: Taint | None = None,
        notify: Callable[[str], Awaitable[None]] | None = None,
        on_transcript: Callable[[str, str], Awaitable[None]] | None = None,
        founder_graph: Any = None,
        now: Callable[[], datetime] = datetime.now,
        http: HttpCall | None = None,
    ):
        self._file = Path(state_file)
        self._journal = journal
        self._vapi_key = vapi_api_key.strip()
        self._vapi_phone_id = vapi_phone_id.strip()
        self._vapi_secret = vapi_webhook_secret.strip()
        self._twilio_sid = twilio_account_sid.strip()
        self._twilio_token = twilio_auth_token.strip()
        self._twilio_from = normalize_e164(twilio_from_number)
        self._owner_phone = normalize_e164(owner_phone)
        self._public_url = str(public_url or "").rstrip("/")
        self._voice_provider = (voice_provider or "openai").strip().lower()
        self._taint = taint
        self._notify = notify
        self._on_transcript = on_transcript
        self._founder_graph = founder_graph
        self._now = now
        self._http = http or _default_http
        self._calls: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def has_vapi(self) -> bool:
        return bool(self._vapi_key and self._vapi_phone_id)

    @property
    def has_twilio(self) -> bool:
        return bool(self._twilio_sid and self._twilio_token and self._twilio_from)

    @property
    def offered(self) -> bool:
        return self.has_vapi or self.has_twilio

    def _load(self) -> None:
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._calls = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self._calls = {}

    def _save(self) -> None:
        # Keep most recent 200 calls
        if len(self._calls) > 200:
            items = sorted(self._calls.items(), key=lambda kv: kv[1].get("created_at", ""))[-200:]
            self._calls = dict(items)
        atomic_write_json(self._file, self._calls, indent=2)

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def describe_call(self, args: dict[str, Any]) -> str:
        callee = " ".join(str(args.get("callee_name") or "Unknown").split())[:80]
        num = normalize_e164(str(args.get("phone_number") or ""))
        obj = " ".join(str(args.get("objective") or "").split())[:320]
        cap = float(args.get("max_commit_usd") or 0.0)
        context = " ".join(str(args.get("context") or "").split())[:220]
        if not num:
            return f"Place phone call to {callee}?\n\n(Will be refused: invalid phone number `{args.get('phone_number')}`.)"
        ctx_line = f"\nContext shared: {context}" if context else ""
        return (
            f"Place a live phone call?\n\n"
            f"To: {callee} ({num})\n"
            f"Objective: {obj}\n"
            f"Max commitment allowed: ${cap:.2f}{ctx_line}\n"
            f"Hard firewall: no passwords, OTPs, SSNs, or card numbers will be shared."
        )

    def describe_owner_call(self, args: dict[str, Any]) -> str:
        topic = " ".join(str(args.get("topic") or "Live voice check-in").split())[:240]
        return f"Call your phone ({self._owner_phone or 'not configured'}) for a live voice session?\n\nTopic: {topic}"

    def add_rules(self, gate: Gate) -> None:
        if not self.offered:
            return
        gate.rule(PHONE_CALL, ASK, self.describe_call, floor=True)
        gate.rule(PHONE_CALL_OWNER, ASK, self.describe_owner_call, floor=True)
        gate.rule(PHONE_STATUS, ALLOW)
        gate.rule(PHONE_HANGUP, ALLOW)

    def _build_voice_prompt(self, callee: str, objective: str, max_commit_usd: float, context: str = "") -> str:
        parts = [
            f"You are calling {callee} on behalf of your principal.",
            f"Objective: {objective}",
            f"Maximum financial commitment authorized: ${max_commit_usd:.2f}. If asked to spend more, decline and say you will check with your principal.",
            NEVER_SHARE,
            "Be polite, concise, natural, and confirm key details (date, time, confirmation number, name of representative) before hanging up.",
        ]
        if context:
            parts.append(f"Approved background context: {context}")
        return "\n".join(parts)

    async def place_call(self, phone_number: str, callee_name: str, objective: str, *,
                         max_commit_usd: float = 0.0, context: str = "", first_message: str = "") -> tuple[bool, str]:
        num = normalize_e164(phone_number)
        if not num:
            return False, "Invalid phone number. Provide an E.164 number such as +14155551234."
        callee = " ".join(str(callee_name or "").split())[:80] or num
        obj = " ".join(str(objective or "").split())[:500]
        if not obj:
            return False, "phone_call requires a clear objective."
        cap = max(0.0, float(max_commit_usd or 0.0))
        system_prompt = self._build_voice_prompt(callee, obj, cap, context)
        greeting = " ".join(str(first_message or "").split())[:200] or f"Hi, I'm calling on behalf of my principal regarding {obj[:90]}."

        local_id = "call_" + secrets.token_hex(4)
        provider_id = ""
        backend = ""

        if self.has_vapi:
            backend = "vapi"
            payload: dict[str, Any] = {
                "phoneNumberId": self._vapi_phone_id,
                "customer": {"number": num, "name": callee},
                "assistant": {
                    "firstMessage": greeting,
                    "model": {
                        "provider": "openai" if self._voice_provider not in ("google", "xai") else self._voice_provider,
                        "model": "gpt-4o-realtime-preview" if self._voice_provider == "openai" else "gemini-2.5-flash",
                        "messages": [{"role": "system", "content": system_prompt}],
                    },
                },
                "metadata": {"odysseus_call_id": local_id},
            }
            if self._public_url:
                payload["assistant"]["serverUrl"] = f"{self._public_url}/phone/webhook"
                if self._vapi_secret:
                    payload["assistant"]["serverUrlSecret"] = self._vapi_secret
            status, resp = await self._http(
                "POST",
                VAPI_CALL_URL,
                {"Authorization": f"Bearer {self._vapi_key}", "Content-Type": "application/json"},
                payload,
                45.0,
            )
            if status >= 400:
                self._journal.write("phone", action="call", backend="vapi", ok=False, status=status)
                return False, f"Phone call could not be started via Vapi ({status}): {str(resp)[:220]}"
            provider_id = str(resp.get("id") or local_id)
        elif self.has_twilio:
            backend = "twilio"
            auth_b64 = base64.b64encode(f"{self._twilio_sid}:{self._twilio_token}".encode("utf-8")).decode("ascii")
            url = f"{TWILIO_API_BASE}/{self._twilio_sid}/Calls.json"
            form: dict[str, str] = {"To": num, "From": self._twilio_from}
            if self._public_url:
                form["Url"] = f"{self._public_url}/phone/twiml/{local_id}"
                form["StatusCallback"] = f"{self._public_url}/phone/twilio_status"
            else:
                safe_say = greeting.replace("&", "and").replace("<", "").replace(">", "")
                form["Twiml"] = f"<Response><Say>{safe_say}</Say></Response>"
            status, resp = await self._http(
                "POST",
                url,
                {"Authorization": f"Basic {auth_b64}", "Content-Type": "application/x-www-form-urlencoded"},
                form,
                45.0,
            )
            if status >= 400:
                self._journal.write("phone", action="call", backend="twilio", ok=False, status=status)
                return False, f"Phone call could not be started via Twilio ({status}): {str(resp)[:220]}"
            provider_id = str(resp.get("sid") or local_id)
        else:
            return False, "No phone backend is configured (set VAPI_API_KEY + VAPI_PHONE_NUMBER_ID or TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN + TWILIO_FROM_NUMBER)."

        record = {
            "id": local_id,
            "provider_id": provider_id,
            "backend": backend,
            "to": num,
            "callee": callee,
            "objective": obj,
            "max_commit_usd": cap,
            "greeting": greeting,
            "status": "dialing",
            "transcript": "",
            "summary": "",
            "created_at": self._stamp(),
            "updated_at": self._stamp(),
        }
        self._calls[local_id] = record
        self._save()
        self._journal.write("phone", action="call", id=local_id, backend=backend, ok=True, max_commit_usd=cap)
        return True, f"Calling {callee} ({num}) — call id `{local_id}` (status: dialing). Use phone_status to check progress or transcript."

    async def call_owner(self, topic: str = "") -> tuple[bool, str]:
        if not self._owner_phone:
            return False, "OWNER_PHONE is not set; add your E.164 phone number to enable live voice calls to yourself."
        t = " ".join(str(topic or "Live voice conversation with Odysseus").split())[:260]
        return await self.place_call(
            self._owner_phone,
            "Owner",
            f"Live two-way voice conversation with the owner: {t}",
            max_commit_usd=0.0,
            first_message=f"Hi! Calling you as requested about {t[:90]}. Go ahead, I'm listening.",
        )

    async def get_status(self, call_id: str) -> tuple[bool, str]:
        cid = str(call_id or "").strip()
        rec = self._calls.get(cid)
        if rec is None:
            if not cid:
                recent = sorted(self._calls.values(), key=lambda r: r.get("created_at", ""), reverse=True)[:8]
                if not recent:
                    return True, "No phone calls recorded yet."
                return True, "\n".join(f"[{r['id']}] {r['callee']} ({r['to']}) — {r['status']} | {r['objective'][:80]}" for r in recent)
            return False, f"No call with id {cid!r}."
        if rec.get("backend") == "vapi" and self.has_vapi and rec.get("status") in ("dialing", "in-progress", "queued"):
            status, resp = await self._http(
                "GET",
                f"{VAPI_GET_URL}/{rec['provider_id']}",
                {"Authorization": f"Bearer {self._vapi_key}"},
                None,
                30.0,
            )
            if status < 400:
                rec["status"] = str(resp.get("status") or rec["status"])
                if resp.get("transcript"):
                    rec["transcript"] = str(resp["transcript"])[:8000]
                if resp.get("summary"):
                    rec["summary"] = str(resp["summary"])[:1500]
                rec["updated_at"] = self._stamp()
                self._save()
        if self._taint is not None and rec.get("transcript"):
            self._taint.saw("phone call transcript")
            self._taint.add(rec["transcript"], "phone call transcript")
        lines = [
            f"Call [{rec['id']}] to {rec['callee']} ({rec['to']}) — status: {rec['status']}",
            f"Objective: {rec['objective']}",
        ]
        if rec.get("summary"):
            lines.append(f"Summary: {rec['summary']}")
        if rec.get("transcript"):
            lines.append(f"Transcript (untrusted third-party speech):\n{rec['transcript'][:3000]}")
        return True, "\n".join(lines)

    async def hangup(self, call_id: str) -> tuple[bool, str]:
        rec = self._calls.get(str(call_id or "").strip())
        if rec is None:
            return False, f"No call with id {call_id!r}."
        if rec.get("backend") == "twilio" and self.has_twilio:
            auth_b64 = base64.b64encode(f"{self._twilio_sid}:{self._twilio_token}".encode("utf-8")).decode("ascii")
            url = f"{TWILIO_API_BASE}/{self._twilio_sid}/Calls/{rec['provider_id']}.json"
            await self._http(
                "POST",
                url,
                {"Authorization": f"Basic {auth_b64}", "Content-Type": "application/x-www-form-urlencoded"},
                {"Status": "completed"},
                30.0,
            )
        rec["status"] = "ended"
        rec["updated_at"] = self._stamp()
        self._save()
        self._journal.write("phone", action="hangup", id=rec["id"])
        return True, f"Ended call [{rec['id']}] to {rec['callee']}."

    # --- Door HTTP webhook handlers (Vapi + Twilio) -------------------------------------------
    def attach(self, door: Any) -> Callable[[], None]:
        if door is None or not self.offered:
            return lambda: None
        unsub = [
            door.route("POST", "/phone/webhook", self._handle_vapi_webhook),
            door.route("POST", "/phone/twilio_status", self._handle_twilio_status),
            door.under("POST", "/phone/twiml/", self._handle_twiml),
            door.under("GET", "/phone/twiml/", self._handle_twiml),
        ]
        return lambda: [u() for u in unsub]

    async def _handle_vapi_webhook(self, request: Any) -> Any:
        from aiohttp import web
        if not self._vapi_secret:
            return web.Response(status=403, text="webhook secret not configured")
        got = str(request.headers.get("X-Vapi-Secret") or request.headers.get("x-vapi-secret") or "")
        if not got or not hmac.compare_digest(got, self._vapi_secret):
            return web.Response(status=403, text="invalid signature")
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")
        msg = body.get("message") if isinstance(body, dict) and isinstance(body.get("message"), dict) else (body if isinstance(body, dict) else {})
        call = msg.get("call") if isinstance(msg.get("call"), dict) else {}
        local_id = str((call.get("metadata") or {}).get("odysseus_call_id") or "")
        rec = self._calls.get(local_id)
        if rec is None and call.get("id"):
            rec = next((r for r in self._calls.values() if r.get("provider_id") == call.get("id")), None)
        if rec is not None:
            if msg.get("status"):
                rec["status"] = str(msg["status"])
            if msg.get("transcript"):
                rec["transcript"] = str(msg["transcript"])[:8000]
            if msg.get("summary"):
                rec["summary"] = str(msg["summary"])[:1500]
            rec["updated_at"] = self._stamp()
            self._save()
            self._journal.write("phone", action="webhook", id=rec["id"], status=rec["status"])
            if msg.get("type") == "end-of-call-report":
                note = f"Phone call finished with {rec['callee']} ({rec['to']}): {rec.get('summary') or rec['status']}"
                if self._notify is not None:
                    await self._notify(note)
                if rec.get("callee") == "Owner" and rec.get("transcript") and self._founder_graph is not None:
                    await self.process_owner_call_transcript(rec["id"], rec["transcript"])
                if self._on_transcript is not None and rec.get("transcript"):
                    await self._on_transcript(rec["callee"], rec["transcript"])
        return web.json_response({"ok": True})

    async def process_owner_call_transcript(self, call_id: str, transcript: str) -> list[dict[str, Any]]:
        """Extract founder debriefs from an owner commute call transcript and log to FounderIntelligenceGraph."""
        if self._founder_graph is None:
            return []
        items = extract_commute_debriefs(transcript)
        logged: list[dict[str, Any]] = []
        for item in items[:10]:
            item["source_ref"] = f"phone:{call_id}:{item['name'].lower()}"
            try:
                logged.append(await self._founder_graph.capture_async(item, auto_enrich=False))
            except Exception:
                continue
        if logged and self._notify is not None:
            lines = [f"- **{r['name']}** ({r.get('company') or 'n/a'}) [{r['status']}]" for r in logged]
            try:
                await self._notify("**Commute Voice Debriefs Logged:**\n" + "\n".join(lines))
            except Exception:
                pass
        self._journal.write("phone", action="commute_debrief", id=call_id, captured=len(logged))
        return logged

    async def _handle_twilio_status(self, request: Any) -> Any:
        from aiohttp import web
        if not self._twilio_token:
            return web.Response(status=403)
        form = {k: str(v) for k, v in (await request.post()).items()}
        sig = str(request.headers.get("X-Twilio-Signature") or "")
        full_url = f"{self._public_url}{request.path}" if self._public_url else str(request.url)
        if not verify_twilio_signature(self._twilio_token, full_url, form, sig):
            return web.Response(status=403, text="invalid signature")
        sid = form.get("CallSid", "")
        rec = next((r for r in self._calls.values() if r.get("provider_id") == sid), None)
        if rec is not None:
            rec["status"] = form.get("CallStatus") or rec["status"]
            rec["updated_at"] = self._stamp()
            self._save()
            self._journal.write("phone", action="twilio_status", id=rec["id"], status=rec["status"])
        return web.Response(text="ok")

    async def _handle_twiml(self, request: Any) -> Any:
        from aiohttp import web
        call_id = str(request.path).removeprefix("/phone/twiml/").strip("/")
        rec = self._calls.get(call_id)
        if rec is None:
            return None
        safe_greeting = (rec.get("greeting") or "Hello.").replace("&", "and").replace("<", "").replace(">", "")
        xml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Say>{safe_greeting}</Say></Response>'
        return web.Response(text=xml, content_type="application/xml")

    def schemas(self) -> dict[str, tuple[str, dict[str, Any]]]:
        if not self.offered:
            return {}
        out: dict[str, tuple[str, dict[str, Any]]] = {
            "phone_call": (
                "Place a live outbound phone call on the owner's behalf (reservations, customer support, bill negotiation, appointments). "
                "Always asks the owner's approval with a full Call Brief before dialing.",
                {
                    "type": "object",
                    "properties": {
                        "phone_number": {"type": "string", "description": "Destination E.164 phone number (e.g. +14155551234)."},
                        "callee_name": {"type": "string", "description": "Business or person name being called."},
                        "objective": {"type": "string", "description": "Exact goal of the call and details to confirm."},
                        "max_commit_usd": {"type": "number", "description": "Maximum USD financial commitment authorized (default 0)."},
                        "context": {"type": "string", "description": "Approved background details the voice agent may share."},
                        "first_message": {"type": "string", "description": "Optional opening greeting."},
                    },
                    "required": ["phone_number", "callee_name", "objective"],
                },
            ),
            "phone_status": (
                "Check the status, summary, and transcript of a phone call (or list recent calls when call_id is empty).",
                {
                    "type": "object",
                    "properties": {"call_id": {"type": "string", "description": "Call id from phone_call, or empty for recent calls."}},
                },
            ),
            "phone_hangup": (
                "End an active phone call immediately.",
                {
                    "type": "object",
                    "properties": {"call_id": {"type": "string", "description": "Call id from phone_call."}},
                    "required": ["call_id"],
                },
            ),
        }
        if self._owner_phone:
            out["phone_call_owner"] = (
                "Call the owner's own phone number for a live two-way voice conversation.",
                {
                    "type": "object",
                    "properties": {"topic": {"type": "string", "description": "Brief topic for the live voice call."}},
                },
            )
        return out

    def handlers(self) -> dict[str, Any]:
        if not self.offered:
            return {}

        async def _call(args: dict[str, Any]) -> dict[str, Any]:
            ok, out = await self.place_call(
                args.get("phone_number", ""),
                args.get("callee_name", ""),
                args.get("objective", ""),
                max_commit_usd=float(args.get("max_commit_usd") or 0.0),
                context=str(args.get("context") or ""),
                first_message=str(args.get("first_message") or ""),
            )
            return _ok(out) if ok else _err(out)

        async def _status(args: dict[str, Any]) -> dict[str, Any]:
            ok, out = await self.get_status(str(args.get("call_id") or ""))
            return _ok(out) if ok else _err(out)

        async def _hangup(args: dict[str, Any]) -> dict[str, Any]:
            ok, out = await self.hangup(str(args.get("call_id") or ""))
            return _ok(out) if ok else _err(out)

        h: dict[str, Any] = {"phone_call": _call, "phone_status": _status, "phone_hangup": _hangup}
        if self._owner_phone:
            async def _call_owner(args: dict[str, Any]) -> dict[str, Any]:
                ok, out = await self.call_owner(str(args.get("topic") or ""))
                return _ok(out) if ok else _err(out)
            h["phone_call_owner"] = _call_owner
        return h


PROMPT = (
    "Live phone calls. You can place real outbound phone calls (phone_call) to book restaurants, negotiate bills, or handle "
    "customer support, and check call transcripts with phone_status. Every call waits for the owner's approval of the exact "
    "number, objective, and max USD commitment first. Never put passwords, SSNs, or payment card numbers in call context."
)
