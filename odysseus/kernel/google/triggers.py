"""Native polling trigger backend for `Watcher` using Gmail History API & Calendar updatedMin."""
from __future__ import annotations

import asyncio
import secrets
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from ...apps import AppError
from ...journal import Journal
from .backend import DirectGoogleBackend
from .catalog import CALENDAR_BASE, GMAIL_BASE, _normalize_gmail_message


class DirectGoogleTriggers:
    """Native polling trigger backend for `Watcher` using Gmail History API & Calendar `updatedMin`."""

    def __init__(self, direct: DirectGoogleBackend, journal: Journal, poll_interval_s: float = 60.0):
        self._direct = direct
        self._journal = journal
        self._poll_s = max(1.0, float(poll_interval_s))
        self._wanted: set[str] = set()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_event: Callable[[dict[str, Any]], None] | None = None
        self._history_ids: dict[str, str] = {}
        self._cal_since: dict[str, str] = {}
        self._alive_ok = True

    def ensure(self, slugs: tuple[str, ...]) -> None:
        self._wanted.update(slugs)

    def alive(self) -> bool:
        return self._alive_ok and self._thread is not None and self._thread.is_alive()

    def listen(self, on_event: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._on_event = on_event
        self._stop_evt.clear()
        self._alive_ok = True

        def _loop() -> None:
            try:
                while not self._stop_evt.is_set():
                    try:
                        if self._direct.is_connected():
                            self.poll_once()
                    except Exception as e:
                        self._journal.write("error", where="google_direct.triggers", error=type(e).__name__, message=str(e)[:200])
                    self._stop_evt.wait(self._poll_s)
            finally:
                self._alive_ok = False

        t = threading.Thread(target=_loop, name="google-direct-triggers", daemon=True)
        self._thread = t
        t.start()

        def _stop() -> None:
            self._stop_evt.set()
            self._alive_ok = False

        return _stop

    def poll_once(self) -> int:
        if not self._direct.is_connected() or self._on_event is None:
            return 0
        emitted = 0
        rows = self._direct._list_rows()
        want_mail = not self._wanted or "GMAIL_NEW_GMAIL_MESSAGE" in self._wanted
        want_cal = not self._wanted or any(s.startswith("GOOGLECALENDAR_") for s in self._wanted)
        for row in rows:
            aid = str(row["id"])
            if want_mail:
                emitted += self._poll_gmail_account(aid)
            if want_cal:
                emitted += self._poll_calendar_account(aid)
        return emitted

    def _poll_gmail_account(self, aid: str) -> int:
        tok = self._direct._get_token_for(aid)
        if aid not in self._history_ids:
            prof = self._direct._req("GET", f"{GMAIL_BASE}/profile", tok)
            hid = str(prof.get("historyId") or "").strip()
            if hid:
                self._history_ids[aid] = hid
            return 0

        start_hid = self._history_ids[aid]
        try:
            hist = self._direct._req(
                "GET",
                f"{GMAIL_BASE}/history",
                tok,
                params={"startHistoryId": start_hid, "historyTypes": "messageAdded", "labelId": "INBOX"},
            )
        except AppError as e:
            if "(404)" in str(e):
                prof = self._direct._req("GET", f"{GMAIL_BASE}/profile", tok)
                if prof.get("historyId"):
                    self._history_ids[aid] = str(prof["historyId"])
                return 0
            raise

        new_hid = str(hist.get("historyId") or "").strip()
        if new_hid:
            self._history_ids[aid] = new_hid

        emitted = 0
        seen_mids: set[str] = set()
        for record in hist.get("history") or []:
            if not isinstance(record, dict):
                continue
            for added in record.get("messagesAdded") or []:
                msg_stub = (added or {}).get("message") or {}
                mid = str(msg_stub.get("id") or "").strip()
                if not mid or mid in seen_mids:
                    continue
                seen_mids.add(mid)
                raw = self._direct._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": "metadata"})
                norm = _normalize_gmail_message(raw, full=False)
                self._on_event({
                    "id": f"gmail:{aid}:{mid}",
                    "trigger_slug": "GMAIL_NEW_GMAIL_MESSAGE",
                    "payload": {
                        "id": mid,
                        "message_id": mid,
                        "thread_id": norm.get("threadId", ""),
                        "sender": norm.get("sender", ""),
                        "subject": norm.get("subject", ""),
                        "message_text": norm.get("snippet", ""),
                    },
                })
                emitted += 1
        return emitted

    def _poll_calendar_account(self, aid: str) -> int:
        tok = self._direct._get_token_for(aid)
        now_rfc = datetime.fromtimestamp(self._direct._clock(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if aid not in self._cal_since:
            self._cal_since[aid] = now_rfc
            return 0
        since = self._cal_since[aid]
        data = self._direct._req(
            "GET",
            f"{CALENDAR_BASE}/calendars/primary/events",
            tok,
            params={"updatedMin": since, "showDeleted": "true", "singleEvents": "false", "maxResults": 50},
        )
        self._cal_since[aid] = now_rfc
        emitted = 0
        for ev in data.get("items") or []:
            if not isinstance(ev, dict) or not ev.get("id"):
                continue
            status = str(ev.get("status") or "").lower()
            slug = (
                "GOOGLECALENDAR_EVENT_CANCELED_DELETED_TRIGGER"
                if status == "cancelled"
                else "GOOGLECALENDAR_GOOGLE_CALENDAR_EVENT_UPDATED_TRIGGER"
            )
            org = ev.get("organizer") or {}
            st = ev.get("start") or {}
            en = ev.get("end") or {}
            self._on_event({
                "id": f"gcal:{aid}:{ev['id']}:{ev.get('updated') or now_rfc}",
                "trigger_slug": slug,
                "payload": {
                    "id": str(ev["id"]),
                    "summary": str(ev.get("summary") or ""),
                    "start_time": str(st.get("dateTime") or st.get("date") or "") if isinstance(st, dict) else str(st),
                    "end_time": str(en.get("dateTime") or en.get("date") or "") if isinstance(en, dict) else str(en),
                    "organizer_email": str(org.get("email") or "") if isinstance(org, dict) else "",
                },
            })
            emitted += 1
        return emitted

    def _target_accounts(self, account_id: str = "") -> list[str]:
        if account_id:
            return [str(account_id)]
        return [str(r["id"]) for r in self._direct._list_rows() if r.get("id")]

    def register_gmail_watch(
        self,
        topic_name: str,
        *,
        account_id: str = "",
        label_ids: tuple[str, ...] = ("INBOX",),
    ) -> list[dict[str, Any]]:
        """Register Gmail users.watch push notifications via Cloud Pub/Sub."""
        topic = str(topic_name or "").strip()
        if not topic:
            return []
        results: list[dict[str, Any]] = []
        for aid in self._target_accounts(account_id):
            tok = self._direct._get_token_for(aid)
            resp = self._direct._req(
                "POST",
                f"{GMAIL_BASE}/watch",
                tok,
                json={"topicName": topic, "labelIds": list(label_ids)},
            )
            hid = str((resp or {}).get("historyId") or "").strip()
            if hid:
                self._history_ids[aid] = hid
            results.append({
                "account": aid,
                "historyId": hid,
                "expiration": str((resp or {}).get("expiration") or ""),
            })
        return results

    def register_calendar_watch(
        self,
        webhook_url: str,
        channel_token: str,
        *,
        account_id: str = "",
        channel_id: str = "",
    ) -> list[dict[str, Any]]:
        """Register Google Calendar primary events.watch webhook notifications."""
        addr = str(webhook_url or "").strip()
        if not addr:
            return []
        results: list[dict[str, Any]] = []
        for aid in self._target_accounts(account_id):
            tok = self._direct._get_token_for(aid)
            cid = str(channel_id or "").strip() or f"ody-gcal-{secrets.token_hex(8)}"
            resp = self._direct._req(
                "POST",
                f"{CALENDAR_BASE}/calendars/primary/events/watch",
                tok,
                json={
                    "id": cid,
                    "type": "web_hook",
                    "address": addr,
                    "token": str(channel_token or ""),
                },
            )
            results.append({
                "account": aid,
                "channel_id": str((resp or {}).get("id") or cid),
                "resourceId": str((resp or {}).get("resourceId") or ""),
                "expiration": str((resp or {}).get("expiration") or ""),
            })
        return results


class GooglePushRenewalDaemon:
    """Periodically registers/renews Gmail Pub/Sub and Calendar webhook push watches."""

    def __init__(
        self,
        direct: DirectGoogleBackend,
        journal: Journal,
        *,
        gmail_topic: str = "",
        calendar_webhook_url: str = "",
        channel_token: str = "",
        renew_interval_s: int = 86400,
    ):
        self._triggers = DirectGoogleTriggers(direct, journal)
        self._journal = journal
        self._gmail_topic = str(gmail_topic or "").strip()
        self._calendar_webhook_url = str(calendar_webhook_url or "").strip()
        self._channel_token = str(channel_token or "").strip()
        self._interval_s = max(60, int(renew_interval_s or 86400))

    async def renew_once(self) -> dict[str, Any]:
        gmail_res: list[dict[str, Any]] = []
        cal_res: list[dict[str, Any]] = []
        errors: list[str] = []
        if self._gmail_topic:
            try:
                gmail_res = await asyncio.to_thread(self._triggers.register_gmail_watch, self._gmail_topic)
            except Exception as e:
                errors.append(f"gmail:{type(e).__name__}")
        if self._calendar_webhook_url and self._channel_token:
            try:
                cal_res = await asyncio.to_thread(
                    self._triggers.register_calendar_watch,
                    self._calendar_webhook_url,
                    self._channel_token,
                )
            except Exception as e:
                errors.append(f"calendar:{type(e).__name__}")
        self._journal.write(
            "google_push_renew",
            gmail=len(gmail_res),
            calendar=len(cal_res),
            errors=errors,
        )
        return {"gmail": gmail_res, "calendar": cal_res, "errors": errors}

    async def run_forever(self) -> None:
        await asyncio.sleep(min(10, self._interval_s))
        while True:
            try:
                await self.renew_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._journal.write("error", where="google_push_renew", error=type(e).__name__)
            await asyncio.sleep(self._interval_s)
