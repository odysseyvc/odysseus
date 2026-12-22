"""Always-On Structured Web & Life Watchers (`StructuredWebWatcherEngine`).

Monitors flights, hotels, visa slots, apartment listings, prices, or arbitrary
public web pages deterministically (zero LLM tokens per poll) and alerts only
when a structured condition fires:

  * SSRF-hardened        validates URLs via `validate_public_url(...)` on creation
                         AND every poll; dials via `create_ssrf_safe_async_client`
  * Zero-noise alerts    deduplicates repeated alerts on unchanged content hash
                         unless a price drops strictly below the previous price
  * Structured rules     `price_below:<n>`, `price_lte:<n>`, `price_above:<n>`,
                         `price_drop_pct:<p>`, `contains:<text>`,
                         `not_contains:<text>`, and `changed`
  * Safe auto-actions    `notify` (default), `microapp` (offline CSP-clean
                         `comparison_matrix`), or `bundle_draft` (dry-run only;
                         never auto-purchases or sends external messages)
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import html as _html
import json
import re
import secrets
from typing import Any, Awaitable, Callable

from ..gate import ALLOW, ASK
from ..journal import Journal
from ..net_safety import URLSafetyError, create_ssrf_safe_async_client, redirect_target_from_response, validate_public_url
from .db import UnifiedDB
from .registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec

WEB_WATCHERS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS web_watchers (
    watch_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    condition_rule TEXT NOT NULL,
    interval_s INTEGER NOT NULL DEFAULT 14400,
    status TEXT NOT NULL DEFAULT 'active',
    auto_action TEXT NOT NULL DEFAULT 'notify',
    last_price REAL,
    last_hash TEXT NOT NULL DEFAULT '',
    last_excerpt TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT NOT NULL DEFAULT '',
    last_triggered_at TEXT NOT NULL DEFAULT '',
    last_notified_hash TEXT NOT NULL DEFAULT '',
    trigger_count INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ww_tenant_status ON web_watchers(tenant_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS web_watch_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    price REAL,
    content_hash TEXT NOT NULL,
    triggered INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wws_watch_ts ON web_watch_snapshots(watch_id, id DESC);
"""

MAX_RESPONSE_BYTES = 1_500_000
VALID_AUTO_ACTIONS = frozenset({"notify", "microapp", "bundle_draft"})
VALID_COND_PREFIXES = ("price_below:", "price_lte:", "price_above:", "price_drop_pct:", "contains:", "not_contains:")

PROMPT = (
    "Always-on structured web & life watchers. When the owner wants to monitor a flight, hotel, visa slot, listing, "
    "price, or webpage for a change, call `web_watch_create` (rules: `price_below:<n>`, `price_drop_pct:<p>`, "
    "`contains:<text>`, `not_contains:<text>`, `changed`). Use `web_watch_list`, `web_watch_check`, and `web_watch_manage`."
)

_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|noscript)[^>]*>[\s\S]*?</(?:script|style|noscript)>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_PRICE_RE = re.compile(
    r"(?:(?P<sym>\$|₹|€|£)|(?P<code>USD|INR|Rs\.?)\s*)\s*(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)",
    re.I,
)

Fetcher = Callable[[str], Awaitable[tuple[int, str]]]


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def extract_text_from_html(raw: str, *, max_chars: int = 120_000) -> str:
    """Strip scripts/styles/tags, unescape HTML entities, and normalize whitespace."""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", str(raw or ""))
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = _html.unescape(cleaned)
    return " ".join(cleaned.split())[: max(100, int(max_chars or 120_000))]


def extract_price(text: str, *, hint: str = "") -> float | None:
    """Extract the best matching numeric currency price from visible page text."""
    body = str(text or "")
    matches: list[tuple[int, float]] = []
    for m in _PRICE_RE.finditer(body):
        raw_num = m.group("num").replace(",", "")
        try:
            val = float(raw_num)
        except ValueError:
            continue
        if val > 0:
            matches.append((m.start(), val))
    if not matches:
        return None
    clean_hint = str(hint or "").strip().lower()
    if clean_hint:
        pos = body.lower().find(clean_hint)
        if pos >= 0:
            return min(matches, key=lambda pair: abs(pair[0] - pos))[1]
    return matches[0][1]


def validate_condition_rule(rule: str) -> tuple[bool, str]:
    clean = str(rule or "").strip()
    if not clean:
        return False, "Condition rule cannot be empty."
    low = clean.lower()
    if low == "changed":
        return True, "changed"
    for pfx in VALID_COND_PREFIXES:
        if low.startswith(pfx):
            val = clean[len(pfx):].strip()
            if not val:
                return False, f"Condition `{pfx}` requires a target value."
            if pfx.startswith("price_"):
                try:
                    float(val.replace(",", "").replace("$", "").replace("₹", "").replace("€", "").replace("£", ""))
                except ValueError:
                    return False, f"Condition `{pfx}` requires a numeric value."
            return True, clean
    return False, f"Unsupported condition rule `{clean}`. Use changed, price_below:<n>, price_lte:<n>, price_above:<n>, price_drop_pct:<p>, contains:<text>, or not_contains:<text>."


def evaluate_condition(
    rule: str,
    *,
    text: str,
    price: float | None,
    prev_price: float | None,
    prev_hash: str,
    cur_hash: str,
) -> tuple[bool, str]:
    """Deterministically evaluate a structured watch condition rule."""
    raw = str(rule or "").strip()
    low = raw.lower()
    body_low = str(text or "").lower()

    if low == "changed":
        if prev_hash and cur_hash and cur_hash != prev_hash:
            return True, "Page content changed."
        return False, "No change detected."

    if low.startswith(("price_below:", "price_lte:")):
        if price is None:
            return False, "No price found on page."
        target = float(raw.split(":", 1)[1].strip().replace(",", "").replace("$", "").replace("₹", "").replace("€", "").replace("£", ""))
        hit = price <= target if low.startswith("price_lte:") else price < target
        return hit, (f"Price {price:.2f} hit target {target:.2f}." if hit else f"Price {price:.2f} above target {target:.2f}.")

    if low.startswith("price_above:"):
        if price is None:
            return False, "No price found on page."
        target = float(raw.split(":", 1)[1].strip().replace(",", "").replace("$", "").replace("₹", "").replace("€", "").replace("£", ""))
        hit = price > target
        return hit, (f"Price {price:.2f} exceeded {target:.2f}." if hit else f"Price {price:.2f} below {target:.2f}.")

    if low.startswith("price_drop_pct:"):
        if price is None or prev_price is None or prev_price <= 0:
            return False, "Baseline price required for drop percentage check."
        pct = float(raw.split(":", 1)[1].strip().replace("%", ""))
        drop = ((prev_price - price) / prev_price) * 100.0
        hit = drop >= pct
        return hit, (f"Price dropped {drop:.1f}% ({prev_price:.2f} -> {price:.2f})." if hit else f"Price change {drop:.1f}% below {pct:.1f}%.")

    if low.startswith("contains:"):
        needle = raw.split(":", 1)[1].strip()
        hit = bool(needle) and needle.lower() in body_low
        return hit, (f"Page now contains '{needle}'." if hit else f"'{needle}' not found.")

    if low.startswith("not_contains:"):
        needle = raw.split(":", 1)[1].strip()
        hit = bool(needle) and needle.lower() not in body_low
        return hit, (f"'{needle}' is no longer present." if hit else f"Page still contains '{needle}'.")

    return False, f"Unknown rule: {raw}"


class StructuredWebWatcherEngine:
    """SSRF-safe always-on structured price, availability, and page-change monitor."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        fetcher: Fetcher | None = None,
        microapps: Any = None,
        bundles: Any = None,
        receipts: Any = None,
        taint: Any = None,
        saas: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._fetcher = fetcher
        self._microapps = microapps
        self._bundles = bundles
        self._receipts = receipts
        self._taint = taint
        self._saas = saas
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(WEB_WATCHERS_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    async def _default_fetch(self, url: str) -> tuple[int, str]:
        cur = validate_public_url(url, allow_http=True)
        async with create_ssrf_safe_async_client(timeout=15.0, follow_redirects=False) as client:
            for _ in range(3):
                r = await client.get(cur, headers={"User-Agent": "OdysseusWatcher/1.0"})
                if r.status_code in (301, 302, 303, 307, 308):
                    nxt = redirect_target_from_response(r)
                    if not nxt:
                        break
                    cur = validate_public_url(nxt, allow_http=True)
                    continue
                return r.status_code, r.content[:MAX_RESPONSE_BYTES].decode("utf-8", errors="replace")
        return 310, ""

    def create_watch(
        self,
        title: str,
        url: str,
        condition_rule: str,
        *,
        interval_s: int = 14400,
        auto_action: str = "notify",
    ) -> dict[str, Any]:
        clean_title = " ".join(str(title or "").split())[:140]
        if not clean_title:
            raise ValueError("Watcher requires a non-empty title.")
        safe_url = validate_public_url(url, allow_http=True)
        ok_rule, norm_rule = validate_condition_rule(condition_rule)
        if not ok_rule:
            raise ValueError(norm_rule)
        interval = max(300, min(604_800, int(interval_s or 14400)))
        action = str(auto_action or "notify").strip().lower()
        if action not in VALID_AUTO_ACTIONS:
            raise ValueError(f"Unsupported auto_action `{action}`.")
        if self._saas is not None:
            with self._db._read_conn() as conn:
                row = conn.execute("SELECT COUNT(*) FROM web_watchers WHERE tenant_id = ?", (self._tid,)).fetchone()
            self._saas.check_resource_quota(self._tid, "watchers", int(row[0]) if row else 0)
        wid = "ww_" + secrets.token_hex(6)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                """
                INSERT INTO web_watchers (
                    watch_id, tenant_id, title, url, condition_rule, interval_s,
                    status, auto_action, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (wid, self._tid, clean_title, safe_url, norm_rule, interval, action, ts, ts),
            )
            self._db._conn.commit()
        self._journal.write("web_watcher", action="create", watch_id=wid, rule=norm_rule, auto_action=action)
        return self.get_watch(wid) or {"watch_id": wid, "title": clean_title, "url": safe_url, "condition_rule": norm_rule}

    def list_watches(self, *, status: str = "", limit: int = 25) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit or 25)))
        with self._db._read_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM web_watchers WHERE tenant_id = ? AND status = ? ORDER BY updated_at DESC LIMIT ?",
                    (self._tid, str(status).strip().lower(), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM web_watchers WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (self._tid, lim),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_watch(self, watch_id: str) -> dict[str, Any] | None:
        wid = str(watch_id or "").strip()
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM web_watchers WHERE tenant_id = ? AND watch_id = ?",
                (self._tid, wid),
            ).fetchone()
            if row is None:
                return None
            snaps = conn.execute(
                "SELECT price, content_hash, triggered, reason, checked_at FROM web_watch_snapshots "
                "WHERE tenant_id = ? AND watch_id = ? ORDER BY id DESC LIMIT 10",
                (self._tid, wid),
            ).fetchall()
        out = dict(row)
        out["snapshots"] = [dict(s) for s in snaps]
        return out

    def manage_watch(self, watch_id: str, action: str) -> dict[str, Any]:
        wid = str(watch_id or "").strip()
        act = str(action or "").strip().lower()
        ts = self._stamp()
        if act not in ("pause", "resume", "delete"):
            raise ValueError("Action must be pause, resume, or delete.")
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT watch_id FROM web_watchers WHERE tenant_id = ? AND watch_id = ?",
                (self._tid, wid),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown watch `{wid}`.")
            if act == "delete":
                self._db._conn.execute("DELETE FROM web_watch_snapshots WHERE tenant_id = ? AND watch_id = ?", (self._tid, wid))
                self._db._conn.execute("DELETE FROM web_watchers WHERE tenant_id = ? AND watch_id = ?", (self._tid, wid))
            else:
                new_st = "paused" if act == "pause" else "active"
                self._db._conn.execute(
                    "UPDATE web_watchers SET status = ?, updated_at = ? WHERE tenant_id = ? AND watch_id = ?",
                    (new_st, ts, self._tid, wid),
                )
            self._db._conn.commit()
        self._journal.write("web_watcher", action=act, watch_id=wid)
        return {"ok": True, "watch_id": wid, "action": act}

    async def check_watch(
        self,
        watch_id: str,
        *,
        notify: Any = None,
        mark_taint: bool = False,
    ) -> dict[str, Any]:
        w = self.get_watch(watch_id)
        if w is None:
            return {"ok": False, "error": "not_found", "watch_id": watch_id}
        try:
            safe_url = validate_public_url(w["url"], allow_http=True)
        except URLSafetyError as exc:
            self._journal.write("web_watcher", action="ssrf_blocked", watch_id=watch_id, error=str(exc)[:120])
            return {"ok": False, "error": f"ssrf_blocked: {exc}", "watch_id": watch_id}

        fetch_fn = self._fetcher or self._default_fetch
        ts = self._stamp()
        try:
            code, raw = await fetch_fn(safe_url)
        except Exception as exc:
            with self._db._lock:
                self._db._conn.execute(
                    "UPDATE web_watchers SET consecutive_errors = consecutive_errors + 1, last_checked_at = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND watch_id = ?",
                    (ts, ts, self._tid, watch_id),
                )
                self._db._conn.commit()
            self._journal.write("web_watcher", action="fetch_error", watch_id=watch_id, error=type(exc).__name__)
            return {"ok": False, "error": f"fetch_error: {type(exc).__name__}", "watch_id": watch_id}

        if code >= 400:
            with self._db._lock:
                self._db._conn.execute(
                    "UPDATE web_watchers SET consecutive_errors = consecutive_errors + 1, last_checked_at = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND watch_id = ?",
                    (ts, ts, self._tid, watch_id),
                )
                self._db._conn.commit()
            return {"ok": False, "error": f"http_{code}", "watch_id": watch_id}

        text = extract_text_from_html(raw)
        if mark_taint and self._taint is not None:
            self._taint.saw("web watcher page")
            self._taint.add(text[:1500], "web watcher page")

        price = extract_price(text, hint=w["title"])
        cur_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        prev_price = float(w["last_price"]) if w.get("last_price") is not None else None
        prev_hash = str(w.get("last_hash") or "")
        last_notified_hash = str(w.get("last_notified_hash") or "")

        triggered, reason = evaluate_condition(
            w["condition_rule"],
            text=text,
            price=price,
            prev_price=prev_price,
            prev_hash=prev_hash,
            cur_hash=cur_hash,
        )
        strictly_lower = price is not None and prev_price is not None and price < prev_price
        should_alert = triggered and (cur_hash != last_notified_hash or strictly_lower)

        action_artifact: dict[str, Any] = {}
        if should_alert:
            if w["auto_action"] == "microapp" and self._microapps is not None:
                try:
                    ma_res = await self._microapps.build(
                        "comparison_matrix",
                        f"Watch: {w['title']}",
                        {
                            "criteria": [{"key": "price", "label": "Observed Price", "weight": 8}, {"key": "fit", "label": "Condition Match", "weight": 9}],
                            "options": [{"name": w["title"], "scores": {"price": 9 if price is not None else 5, "fit": 10}, "note": f"{reason} ({safe_url})"}],
                        },
                        publish_to_canvas=False,
                    )
                    action_artifact = {"kind": "microapp", "file_id": ma_res.get("file_id", "")}
                except Exception as exc:
                    self._journal.write("error", where="web_watcher.microapp", error=type(exc).__name__)
            elif w["auto_action"] == "bundle_draft" and self._bundles is not None:
                try:
                    bnd = self._bundles.propose(
                        f"Act on watch: {w['title']}",
                        [{"tool": "web_read", "summary": f"Review triggered page ({reason})", "arguments": {"urls": [safe_url]}}],
                    )
                    action_artifact = {"kind": "bundle_draft", "bundle_id": bnd.get("id", "")}
                except Exception as exc:
                    self._journal.write("error", where="web_watcher.bundle", error=type(exc).__name__)

        new_notified_hash = cur_hash if should_alert else last_notified_hash
        with self._db._lock:
            self._db._conn.execute(
                """
                UPDATE web_watchers
                SET last_price = ?, last_hash = ?, last_excerpt = ?, last_checked_at = ?,
                    last_triggered_at = CASE WHEN ? THEN ? ELSE last_triggered_at END,
                    last_notified_hash = ?,
                    trigger_count = trigger_count + CASE WHEN ? THEN 1 ELSE 0 END,
                    consecutive_errors = 0,
                    updated_at = ?
                WHERE tenant_id = ? AND watch_id = ?
                """,
                (price, cur_hash, text[:400], ts, 1 if should_alert else 0, ts, new_notified_hash, 1 if should_alert else 0, ts, self._tid, watch_id),
            )
            self._db._conn.execute(
                """
                INSERT INTO web_watch_snapshots (watch_id, tenant_id, price, content_hash, triggered, reason, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (watch_id, self._tid, price, cur_hash, 1 if should_alert else 0, reason[:240], ts),
            )
            self._db._conn.commit()

        if should_alert and self._receipts is not None:
            try:
                self._receipts.record(
                    "web_watch_trigger",
                    {"watch_id": watch_id, "url": safe_url, "rule": w["condition_rule"]},
                    reason,
                    status="verified",
                    action_summary=f"Watcher triggered: {w['title']}",
                    verification_reason=reason,
                    evidence={"price": price, "hash": cur_hash[:16], **action_artifact},
                )
            except Exception:
                pass

        if should_alert and notify is not None and hasattr(notify, "send"):
            msg = f"Watch triggered — **{w['title']}**\n{reason}\n{safe_url}"
            if action_artifact.get("bundle_id"):
                msg += f"\nDry-run bundle ready for approval."
            elif action_artifact.get("file_id"):
                msg += f"\nAttached updated comparison matrix."
            try:
                await notify.send(msg)
            except Exception as exc:
                self._journal.write("error", where="web_watcher.notify", error=type(exc).__name__)

        self._journal.write("web_watcher", action="check", watch_id=watch_id, triggered=should_alert, price=price)
        return {
            "ok": True,
            "watch_id": watch_id,
            "title": w["title"],
            "price": price,
            "triggered": triggered,
            "alerted": should_alert,
            "reason": reason,
            "artifact": action_artifact,
        }

    async def run_once(self, *, notify: Any = None, force: bool = False) -> dict[str, Any]:
        active = self.list_watches(status="active", limit=50)
        now_dt = self._now()
        due: list[dict[str, Any]] = []
        for w in active:
            if force or not w.get("last_checked_at"):
                due.append(w)
                continue
            try:
                last_dt = datetime.fromisoformat(str(w["last_checked_at"]))
                if (now_dt - last_dt).total_seconds() >= int(w.get("interval_s") or 14400):
                    due.append(w)
            except ValueError:
                due.append(w)
        sem = asyncio.Semaphore(4)

        async def _one(item: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                return await self.check_watch(item["watch_id"], notify=notify)

        results = await asyncio.gather(*(_one(w) for w in due)) if due else []
        alerted = sum(1 for r in results if r.get("alerted"))
        return {"checked": len(results), "alerted": alerted, "results": results}

    async def run_forever(self, notify: Any) -> None:
        while True:
            await asyncio.sleep(60.0)
            try:
                await self.run_once(notify=notify)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._journal.write("error", where="web_watcher.loop", error=type(exc).__name__)

    def register_into(self, reg: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        tcheck = tainted_fn or (lambda _txt: [])

        async def _create(args: dict[str, Any]) -> dict[str, Any]:
            try:
                w = self.create_watch(
                    str(args.get("title") or ""),
                    str(args.get("url") or ""),
                    str(args.get("condition_rule") or "changed"),
                    interval_s=int(args.get("interval_s") or 14400),
                    auto_action=str(args.get("auto_action") or "notify"),
                )
            except (ValueError, URLSafetyError, PermissionError) as exc:
                return _err(str(exc))
            return _ok(json.dumps({"watch_id": w["watch_id"], "title": w["title"], "url": w["url"], "condition_rule": w["condition_rule"], "interval_s": w["interval_s"], "auto_action": w["auto_action"]}, ensure_ascii=False))

        async def _list(args: dict[str, Any]) -> dict[str, Any]:
            items = self.list_watches(status=str(args.get("status") or ""), limit=int(args.get("limit") or 20))
            return _ok(json.dumps({"watches": items}, ensure_ascii=False, default=str))

        async def _check(args: dict[str, Any]) -> dict[str, Any]:
            wid = str(args.get("watch_id") or "").strip()
            if not wid:
                return _err("watch_id is required.")
            res = await self.check_watch(wid, mark_taint=True)
            return _ok(json.dumps(res, ensure_ascii=False)) if res.get("ok") else _err(res.get("error", "failed"))

        async def _manage(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = self.manage_watch(str(args.get("watch_id") or ""), str(args.get("action") or ""))
            except (ValueError, KeyError) as exc:
                return _err(str(exc))
            return _ok(json.dumps(res, ensure_ascii=False))

        reg.register(CapabilitySpec(
            name="web_watch_create",
            description="Create an always-on SSRF-safe structured web/price/availability watcher (price_below:<n>, price_lte:<n>, price_above:<n>, price_drop_pct:<p>, contains:<text>, not_contains:<text>, changed).",
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short label for the watch."},
                    "url": {"type": "string", "description": "Public http/https URL to monitor."},
                    "condition_rule": {"type": "string", "description": "Structured condition (e.g. price_below:450, not_contains:sold out, changed)."},
                    "interval_s": {"type": "integer", "description": "Polling interval in seconds (min 300, default 14400)."},
                    "auto_action": {"type": "string", "enum": sorted(VALID_AUTO_ACTIONS), "description": "notify (default), microapp, or bundle_draft."},
                },
                "required": ["title", "url", "condition_rule"],
            },
            handler=_create,
            risk=CHANGE,
            never_cover=True,
            decide=lambda a: ASK if tcheck(f"{a.get('title', '')} {a.get('url', '')} {a.get('condition_rule', '')}") else ALLOW,
            describe=lambda a: f"Create web watcher `{a.get('title', '')}` on {a.get('url', '')} ({a.get('condition_rule', '')})?",
        ))
        reg.register(CapabilitySpec(
            name="web_watch_list",
            description="List structured web/price/availability watchers and their latest status.",
            schema={"type": "object", "properties": {"status": {"type": "string"}, "limit": {"type": "integer"}}},
            handler=_list,
            risk=READ,
            decide=ALLOW,
        ))
        reg.register(CapabilitySpec(
            name="web_watch_check",
            description="Run an immediate check on one structured web watcher by watch_id.",
            schema={"type": "object", "properties": {"watch_id": {"type": "string"}}, "required": ["watch_id"]},
            handler=_check,
            risk=READ,
            decide=ALLOW,
        ))
        reg.register(CapabilitySpec(
            name="web_watch_manage",
            description="Pause, resume, or delete a structured web watcher.",
            schema={
                "type": "object",
                "properties": {
                    "watch_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["pause", "resume", "delete"]},
                },
                "required": ["watch_id", "action"],
            },
            handler=_manage,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"{str(a.get('action', '')).capitalize()} web watcher `{a.get('watch_id', '')}`?",
        ))
