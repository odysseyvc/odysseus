"""Push-First Event Bus & Deterministic Noise Filter for Odysseus.

Turns proactive behavior from slow polling into instant event-driven reaction:
  * Fast deterministic pre-filter (<5 ms, zero LLM cost) drops newsletters, marketing blasts,
    `List-Unsubscribe`, and automated `no-reply` noise before touching an LLM
  * Persists deduplicated events in `UnifiedDB.events`
  * Exposes authenticated `POST /webhook/google-push` on `Door` (`X-Odysseus-Push-Token`)
  * Dispatches high-signal events immediately to `ProactiveDaemon.handle_event`, `GoalStore`, etc.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import re
import time
from typing import Any, Awaitable, Callable

from ..journal import Journal
from .db import UnifiedDB

_AUTOMATED_SENDER_RE = re.compile(
    r"(no-?reply|donotreply|mailer-daemon|newsletter|marketing|digest|notifications?@|promotions?@|news@|updates@)",
    re.I,
)
_PROMO_SUBJECT_RE = re.compile(
    r"\b(unsubscribe|weekly\s+digest|daily\s+briefing|newsletter|edition\s+#\d+|promo|%?\s*off\s+today|"
    r"sale\s+ends|curated\s+for\s+you|marketing\s+brew|morning\s+brew)\b",
    re.I,
)
_HIGH_PRIORITY_RE = re.compile(
    r"\b(flight|boarding|delayed|cancelled|reschedul|clash|conflict|urgent|asap|action\s+required|"
    r"payment\s+failed|declined|invoice\s+due|term\s+sheet|wire|delivery|arriving\s+today|"
    r"security\s+alert|verification\s+code)\b",
    re.I,
)


class TriageAction:
    IGNORE = "IGNORE"
    HANDLE_SILENTLY = "HANDLE_SILENTLY"
    NOTIFY_USER = "NOTIFY_USER"


_SILENT_SUBJECT_RE = re.compile(
    r"\b(order\s+confirm(?:ed|ation)?|receipts?|booking\s+confirm(?:ed|ation)?|itinerary|calendar\s+prep|fyi|auto-?archive|statement\s+ready)\b",
    re.I,
)


def triage_event(event_type: str, payload: dict[str, Any]) -> tuple[str, int, str]:
    """3-way deterministic event triage returning `(TriageAction, priority, reason)` in <1ms."""
    etype = str(event_type or "").strip().lower()
    if etype in ("calendar_clash", "goal_wake", "billing_outage", "takeover", "payment_alert"):
        return TriageAction.NOTIFY_USER, 9, etype

    headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
    sender = str(payload.get("sender") or payload.get("from") or "").strip()
    subject = str(payload.get("subject") or payload.get("title") or "").strip()
    snippet = str(payload.get("snippet") or payload.get("text") or "").strip()
    labels = {str(x).lower() for x in (payload.get("labels") or payload.get("labelIds") or ())}

    if "category_promotions" in labels or "category_social" in labels or "spam" in labels:
        return TriageAction.IGNORE, 1, "promo_label"
    if headers.get("List-Unsubscribe") or headers.get("list-unsubscribe"):
        return TriageAction.IGNORE, 1, "list_unsubscribe"

    combined = f"{subject} {snippet}"
    if _HIGH_PRIORITY_RE.search(combined):
        return TriageAction.NOTIFY_USER, 8, "urgent_keyword"
    if etype in ("receipt_ingest", "meeting_prep", "file_index") or _SILENT_SUBJECT_RE.search(combined):
        return TriageAction.HANDLE_SILENTLY, 6, "silent_maintenance"
    if sender and _AUTOMATED_SENDER_RE.search(sender):
        return TriageAction.IGNORE, 1, "automated_sender"
    if subject and _PROMO_SUBJECT_RE.search(subject):
        return TriageAction.IGNORE, 1, "newsletter_subject"

    if etype.startswith("mail") and payload.get("thread_reply_expected"):
        return TriageAction.NOTIFY_USER, 7, "reply_expected"
    if etype.startswith("calendar"):
        return TriageAction.NOTIFY_USER, 7, "calendar_change"
    return TriageAction.NOTIFY_USER, 5, "standard"


def classify_event_signal(event_type: str, payload: dict[str, Any]) -> tuple[bool, int, str]:
    """Deterministically filter noise and assign priority (1-10) in <5ms with zero LLM calls."""
    action, prio, reason = triage_event(event_type, payload)
    return (action != TriageAction.IGNORE), prio, reason


Subscriber = Callable[[dict[str, Any]], Awaitable[Any]]


class EventBus:
    """Durable multi-tenant event bus uniting Gmail/Calendar push hooks & internal signals."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        secret_token: str = "",
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._secret = (secret_token or "").strip()
        self._subscribers: list[Subscriber] = []
        self._silent_subscribers: list[Subscriber] = []
        self._recent: list[dict[str, Any]] = []

    def subscribe(self, handler: Subscriber) -> None:
        if handler not in self._subscribers:
            self._subscribers.append(handler)

    def subscribe_silent(self, handler: Subscriber) -> None:
        """Register a background worker for `HANDLE_SILENTLY` events (never pings user chat)."""
        if handler not in self._silent_subscribers:
            self._silent_subscribers.append(handler)

    def recent_events(self, limit: int = 12) -> list[dict[str, Any]]:
        return list(self._recent[-max(1, int(limit)) :])

    async def emit(
        self,
        source: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        dedup_key: str = "",
        priority: int | None = None,
        dispatch_now: bool = True,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        action, auto_prio, reason = triage_event(event_type, body)
        if action == TriageAction.IGNORE:
            self._journal.write("event_filtered", source=source[:32], event_type=event_type[:48], reason=reason)
            return {"accepted": False, "triage": action, "filtered": True, "reason": reason, "duplicate": False}

        prio = int(priority) if priority is not None else auto_prio
        body["_triage"] = action
        evt = self._db.publish_event(self._tid, source, event_type, body, dedup_key=dedup_key, priority=prio)
        if evt is None:
            return {"accepted": False, "triage": action, "filtered": False, "reason": "duplicate", "duplicate": True}

        self._recent.append(evt)
        if len(self._recent) > 40:
            self._recent = self._recent[-40:]
        self._journal.write("event_emit", id=evt["id"], triage=action, source=source[:32], event_type=event_type[:48], priority=prio)

        if dispatch_now and (self._subscribers or self._silent_subscribers):
            await self._dispatch_one(evt)
        return {"accepted": True, "triage": action, "filtered": False, "duplicate": False, "event": evt}

    async def _dispatch_one(self, evt: dict[str, Any]) -> None:
        payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
        triage = str(payload.get("_triage") or TriageAction.NOTIFY_USER)
        targets = self._silent_subscribers if triage == TriageAction.HANDLE_SILENTLY else self._subscribers
        if targets:
            results = await asyncio.gather(*(sub(evt) for sub in targets), return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    self._journal.write("error", where="event_bus.dispatch", error=type(res).__name__, message=str(res)[:200])
        self._db.ack_event(self._tid, evt["id"], status="done")

    async def dispatch_pending(self, *, limit: int = 20) -> int:
        pending = self._db.poll_events(self._tid, status="pending", limit=limit)
        for evt in pending:
            await self._dispatch_one(evt)
        return len(pending)

    def _authorized(self, token: str) -> bool:
        if not self._secret:
            return False
        return bool(token) and hmac.compare_digest(token.strip(), self._secret)

    def attach(self, door: Any) -> Callable[[], Awaitable[None]]:
        """Mount authenticated `POST /webhook/google-push` endpoint on `Door`."""
        from aiohttp import web

        async def google_push(request: web.Request) -> web.Response:
            token = (
                request.headers.get("X-Odysseus-Push-Token", "")
                or request.headers.get("X-Goog-Channel-Token", "")
                or request.query.get("token", "")
            )
            if not self._authorized(token):
                return web.json_response({"error": "unauthorized"}, status=401)

            gcal_state = request.headers.get("X-Goog-Resource-State", "").strip().lower()
            if gcal_state:
                if gcal_state == "sync":
                    return web.json_response({"ok": True, "sync": True})
                channel_id = request.headers.get("X-Goog-Channel-ID", "")[:120]
                resource_id = request.headers.get("X-Goog-Resource-ID", "")[:120]
                msg_num = request.headers.get("X-Goog-Message-Number", "")[:40]
                dkey = f"gcal:{channel_id}:{msg_num}" if (channel_id or msg_num) else ""
                res = await self.emit(
                    "gcal_push",
                    "calendar_delta",
                    {
                        "resource_state": gcal_state,
                        "channel_id": channel_id,
                        "resource_id": resource_id,
                        "message_number": msg_num,
                    },
                    dedup_key=dkey,
                    dispatch_now=True,
                )
                return web.json_response({"ok": True, **res})

            try:
                data = await request.json()
            except Exception:
                return web.json_response({"error": "invalid_json"}, status=400)
            if not isinstance(data, dict):
                return web.json_response({"error": "invalid_payload"}, status=400)

            msg = data.get("message")
            if isinstance(msg, dict) and "data" in msg:
                raw_b64 = str(msg.get("data") or "").strip()
                inner: dict[str, Any] = {}
                if raw_b64:
                    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
                    try:
                        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
                        parsed = json.loads(decoded.decode("utf-8"))
                        if isinstance(parsed, dict):
                            inner = parsed
                    except Exception:
                        try:
                            decoded = base64.b64decode(padded.encode("ascii"))
                            parsed = json.loads(decoded.decode("utf-8"))
                            if isinstance(parsed, dict):
                                inner = parsed
                        except Exception:
                            inner = {}
                email = str(inner.get("emailAddress") or "")[:160]
                history_id = str(inner.get("historyId") or "")[:80]
                msg_id = str(msg.get("messageId") or msg.get("message_id") or "")[:80]
                dkey = f"gmail:{email}:{history_id or msg_id}" if (email or history_id or msg_id) else ""
                res = await self.emit(
                    "gmail_push",
                    "mail_delta",
                    {
                        "emailAddress": email,
                        "historyId": history_id,
                        "messageId": msg_id,
                        "subscription": str(data.get("subscription") or "")[:160],
                    },
                    dedup_key=dkey,
                    dispatch_now=True,
                )
                return web.json_response({"ok": True, **res})

            source = str(data.get("source") or "google_push")[:40]
            etype = str(data.get("event_type") or "mail_delta")[:60]
            dkey = str(data.get("dedup_key") or data.get("history_id") or "")[:160]
            res = await self.emit(source, etype, data, dedup_key=dkey, dispatch_now=True)
            return web.json_response({"ok": True, **res})

        door.route("POST", "/webhook/google-push", google_push)

        async def _close() -> None:
            return None

        return _close
