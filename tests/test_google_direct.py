"""Comprehensive tests for Google Native OAuth2 + REST connectors (Gmail, Calendar, Drive, Sheets, Docs, Triggers)."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from odysseus.anyapp import AnyApp
from odysseus.apps import AppError, Apps
from odysseus.drive import DriveFiles
from odysseus.files import Shelf
from odysseus.gate import Gate
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.google_direct import (
    DirectGoogleBackend,
    DirectGoogleTriggers,
    HybridAppBackend,
)
from odysseus.watch import describe_event

NOW = datetime(2026, 12, 15, 10, 0)


class _Resp:
    def __init__(self, status_code: int = 200, payload: object = None, text_body: str | None = None):
        self.status_code = status_code
        self._payload = payload
        if text_body is not None:
            self.content = text_body.encode("utf-8")
            self.text = text_body
        elif payload is None:
            self.content = b""
            self.text = ""
        elif isinstance(payload, bytes):
            self.content = payload
            self.text = payload.decode("utf-8", errors="replace")
        else:
            self.text = json.dumps(payload)
            self.content = self.text.encode("utf-8")

    def json(self):
        if isinstance(self._payload, (dict, list)):
            return self._payload
        return json.loads(self.text)


class _MockHTTP:
    def __init__(self, handler):
        self._handler = handler
        self._lock = threading.Lock()
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        with self._lock:
            self.calls.append((method, url, kwargs))
            return self._handler(method, url, kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def close(self):
        pass


def _b64(text: str | bytes) -> str:
    raw = text.encode("utf-8") if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _text(resp: object) -> str:
    if isinstance(resp, dict) and isinstance(resp.get("content"), list):
        return "\n".join(str(c.get("text") or "") for c in resp["content"] if isinstance(c, dict))
    return str(resp)


def _connect(backend: DirectGoogleBackend, mock_http: _MockHTTP, *, alias: str = "main"):
    link = backend.connect_link("gmail", alias=alias)
    qs = parse_qs(urlsplit(link).query)
    state = qs["state"][0]
    assert "https://www.googleapis.com/auth/spreadsheets" in qs["scope"][0]
    assert "https://www.googleapis.com/auth/documents" in qs["scope"][0]
    return backend.handle_callback("auth-code-123", state)


# --- 1. OAuth, Multi-Account, Token Refresh, Disconnect -----------------------------------------

def test_oauth_callback_refresh_multi_account_and_disconnect(tmp_path):
    now_box = [1000.0]

    def handler(method, url, kwargs):
        if url.endswith("/token"):
            grant = (kwargs.get("data") or {}).get("grant_type")
            if grant == "authorization_code":
                return _Resp(200, {"access_token": "tok-1", "refresh_token": "ref-1", "expires_in": 120, "scope": "gmail"})
            return _Resp(200, {"access_token": "tok-2", "expires_in": 3600})
        if url.endswith("/gmail/v1/users/me/profile"):
            auth = (kwargs.get("headers") or {}).get("Authorization")
            email = "founder@acme.io" if auth == "Bearer tok-1" else "personal@gmail.com"
            return _Resp(200, {"emailAddress": email, "historyId": "900"})
        return _Resp(404, {"error": "not found"})

    db = UnifiedDB(tmp_path / "ody.db", now=lambda: NOW)
    j = Journal(tmp_path / "j.jsonl")
    http = _MockHTTP(handler)
    b = DirectGoogleBackend(
        db, "owner1", j,
        client_id="cid", client_secret="csec",
        redirect_uri="https://ody.example/callback/google",
        http_client=http, clock=lambda: now_box[0],
    )
    assert b.configured and not b.is_connected()
    res = _connect(b, http, alias="work")
    assert res["ok"] and res["email"] == "founder@acme.io"
    assert b.is_connected()
    assert b.connected() == {
        "gmail": True, "googlecalendar": True, "googledrive": True,
        "googlesheets": True, "googledocs": True,
    }
    assert b.accounts("googlesheets")[0]["alias"] == "work"

    # Bad state rejected
    with pytest.raises(AppError):
        b.handle_callback("code", "wrong-state")

    # Near-expiry triggers automatic refresh using refresh_token
    now_box[0] = 1100.0
    prof = b.execute("GMAIL_GET_PROFILE", {}, account="work")
    assert prof["emailAddress"] == "personal@gmail.com"
    assert any((c[2].get("data") or {}).get("grant_type") == "refresh_token" for c in http.calls)

    # Disconnect works cleanly
    assert b.disconnect("work") == 1
    assert not b.is_connected()
    b.close()
    db.close()


# --- 2. Gmail: Parallel Fetch, Thread, Reply Headers, Labels, Native Attachment Decode ----------

def test_gmail_full_parity_and_native_attachment(tmp_path):
    sent_payloads: list[dict] = []
    modify_calls: list[tuple[str, dict]] = []

    def handler(method, url, kwargs):
        if url.endswith("/token"):
            return _Resp(200, {"access_token": "tok-g", "refresh_token": "ref-g", "expires_in": 3600})
        if url.endswith("/profile"):
            return _Resp(200, {"emailAddress": "me@firm.vc", "historyId": "42"})
        if url.endswith("/messages") and method == "GET":
            return _Resp(200, {"messages": [{"id": "m1"}, {"id": "m2"}], "nextPageToken": "p2"})
        if url.endswith("/messages/m1"):
            return _Resp(200, {
                "id": "m1", "threadId": "th1", "internalDate": "1734200000000", "labelIds": ["INBOX", "UNREAD"],
                "snippet": "Weekly update attached",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Alice <alice@startup.ai>"},
                        {"name": "To", "value": "me@firm.vc"},
                        {"name": "Subject", "value": "Friday Review"},
                        {"name": "List-Unsubscribe", "value": "<mailto:unsub@startup.ai>"},
                    ],
                    "mimeType": "multipart/mixed",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": _b64("Metrics attached!")}},
                        {"filename": "deck.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att1"}},
                    ],
                },
            })
        if url.endswith("/messages/m2"):
            return _Resp(200, {
                "id": "m2", "threadId": "th1", "internalDate": "1734203600000",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Bob <bob@startup.ai>"},
                        {"name": "Subject", "value": "Re: Friday Review"},
                        {"name": "Message-ID", "value": "<msg-2@startup.ai>"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": _b64("Following up with Q4 numbers.")},
                },
            })
        if url.endswith("/threads/th1"):
            return _Resp(200, {
                "id": "th1",
                "messages": [
                    {
                        "id": "m1", "threadId": "th1", "internalDate": "1734200000000",
                        "payload": {
                            "headers": [{"name": "From", "value": "Alice <alice@startup.ai>"}, {"name": "Subject", "value": "Friday Review"}],
                            "mimeType": "text/plain", "body": {"data": _b64("First note")},
                        },
                    },
                    {
                        "id": "m2", "threadId": "th1", "internalDate": "1734203600000",
                        "payload": {
                            "headers": [{"name": "From", "value": "Bob <bob@startup.ai>"}, {"name": "Subject", "value": "Re: Friday Review"}, {"name": "Message-ID", "value": "<msg-2@startup.ai>"}],
                            "mimeType": "text/plain", "body": {"data": _b64("Second note")},
                        },
                    },
                ],
            })
        if url.endswith("/messages/m1/attachments/att1"):
            return _Resp(200, {"size": 11, "data": _b64(b"%PDF-1.4 ok")})
        if url.endswith("/messages/send"):
            sent_payloads.append(kwargs.get("json") or {})
            return _Resp(200, {"id": "sent-1", "threadId": (kwargs.get("json") or {}).get("threadId", "t-new")})
        if url.endswith("/messages/m1/modify"):
            modify_calls.append((url, kwargs.get("json") or {}))
            return _Resp(200, {"id": "m1", "labelIds": []})
        return _Resp(404, {})

    db = UnifiedDB(tmp_path / "ody.db", now=lambda: NOW)
    j = Journal(tmp_path / "j.jsonl")
    http = _MockHTTP(handler)
    b = DirectGoogleBackend(db, "owner1", j, client_id="cid", client_secret="csec", redirect_uri="https://ody.example/callback/google", http_client=http)
    _connect(b, http)

    # Search preserves order & headers
    listed = b.execute("GMAIL_FETCH_EMAILS", {"query": "Friday Review", "verbose": False})
    assert [m["messageId"] for m in listed["messages"]] == ["m1", "m2"]
    assert listed["messages"][0]["sender"] == "Alice <alice@startup.ai>"
    assert listed["messages"][0]["listUnsubscribe"] == "<mailto:unsub@startup.ai>"
    assert listed["nextPageToken"] == "p2"

    # Full thread fetch returns chronological thread messages
    th = b.execute("GMAIL_FETCH_MESSAGE_BY_THREAD_ID", {"thread_id": "th1"})
    assert len(th["messages"]) == 2
    assert "Second note" in th["messages"][1]["messageText"]

    # Reply populates Subject: Re: ... and In-Reply-To / References automatically
    b.execute("GMAIL_REPLY_TO_THREAD", {
        "thread_id": "th1",
        "recipient_email": "alice@startup.ai",
        "extra_recipients": ["bob@startup.ai"],
        "message_body": "Thanks, reviewed!",
    })
    raw_mime = base64.urlsafe_b64decode(sent_payloads[-1]["raw"] + "===").decode("utf-8")
    assert "To: alice@startup.ai, bob@startup.ai" in raw_mime
    assert "Subject: Re: Friday Review" in raw_mime
    assert "In-Reply-To: <msg-2@startup.ai>" in raw_mime
    assert sent_payloads[-1]["threadId"] == "th1"

    # Archive via GMAIL_ADD_LABEL_TO_EMAIL (what apps.py calls)
    b.execute("GMAIL_ADD_LABEL_TO_EMAIL", {"message_id": "m1", "remove_label_ids": ["INBOX"]})
    assert modify_calls[-1][1]["removeLabelIds"] == ["INBOX"]

    # End-to-end Apps.mail_attachment with native base64url (NO fetcher!)
    fake_reader = SimpleNamespace(ready=True)
    async def _read_doc(content, filename, mime, size, source="mail"):
        return f"Read {filename} ({len(content)} bytes): {content.decode('utf-8')}"
    fake_reader.read = _read_doc
    apps = Apps(b, j, lambda: NOW, tz="Asia/Kolkata", state_file=tmp_path / "idx.json")
    apps.reader = fake_reader
    apps.fetcher = None  # proves no S3 fetch is required for native Google!
    h = apps.handlers()
    att_res = _text(asyncio.run(h["mail_attachment"]({"message_id": "m1", "name": "deck.pdf"})))
    assert "%PDF-1.4 ok" in att_res
    assert "Google Workspace" in apps.status() or "Mail: connected." in apps.status()

    # Connect links deduplicate when both Gmail and Calendar are disconnected
    b.disconnect("main")
    links = apps.connect_links()
    assert len(links) == 1
    assert "Drive, Sheets & Docs" in links[0][0]
    b.close()
    db.close()


# --- 3. Calendar: Translation of apps.py Arguments ------------------------------------------------

def test_calendar_argument_translation(tmp_path):
    captured: list[tuple[str, str, dict]] = []

    def handler(method, url, kwargs):
        if url.endswith("/token"):
            return _Resp(200, {"access_token": "tok-c", "refresh_token": "ref-c", "expires_in": 3600})
        if url.endswith("/profile"):
            return _Resp(200, {"emailAddress": "me@firm.vc"})
        captured.append((method, url, kwargs))
        return _Resp(200, {"id": "ev1", "items": [], "calendars": {}})

    db = UnifiedDB(tmp_path / "ody.db", now=lambda: NOW)
    j = Journal(tmp_path / "j.jsonl")
    http = _MockHTTP(handler)
    b = DirectGoogleBackend(db, "owner1", j, client_id="cid", client_secret="csec", http_client=http)
    _connect(b, http)

    # List calendars
    b.execute("GOOGLECALENDAR_LIST_CALENDARS", {})
    assert captured[-1][1].endswith("/users/me/calendarList")

    # Create event using exact apps.py payload format
    b.execute("GOOGLECALENDAR_CREATE_EVENT", {
        "calendar_id": "primary",
        "summary": "Partner Sync",
        "start_datetime": "2026-12-16T14:00:00",
        "event_duration_hour": 1,
        "event_duration_minutes": 30,
        "timezone": "Asia/Kolkata",
        "create_meeting_room": True,
        "send_updates": "all",
        "attendees": ["founder@startup.ai"],
    })
    _, url, kw = captured[-1]
    assert url.endswith("/calendars/primary/events")
    assert kw["params"] == {"sendUpdates": "all", "conferenceDataVersion": "1"}
    body = kw["json"]
    assert body["start"] == {"dateTime": "2026-12-16T14:00:00", "timeZone": "Asia/Kolkata"}
    assert body["end"] == {"dateTime": "2026-12-16T15:30:00", "timeZone": "Asia/Kolkata"}
    assert body["attendees"] == [{"email": "founder@startup.ai"}]
    assert body["conferenceData"]["createRequest"]["conferenceSolutionKey"]["type"] == "hangoutsMeet"

    # Patch event
    b.execute("GOOGLECALENDAR_PATCH_EVENT", {
        "calendar_id": "primary", "event_id": "ev1",
        "start_time": "2026-12-16T16:00:00", "end_time": "2026-12-16T17:00:00",
        "timezone": "Asia/Kolkata", "send_updates": "all",
    })
    _, url, kw = captured[-1]
    assert url.endswith("/calendars/primary/events/ev1")
    assert kw["json"]["start"] == {"dateTime": "2026-12-16T16:00:00", "timeZone": "Asia/Kolkata"}
    assert kw["params"] == {"sendUpdates": "all"}

    # FreeBusy adds Z for naive datetimes
    b.execute("GOOGLECALENDAR_FREE_BUSY_QUERY", {
        "timeMin": "2026-12-16T00:00:00", "timeMax": "2026-12-17T00:00:00", "items": [{"id": "primary"}],
    })
    assert captured[-1][2]["json"]["timeMin"] == "2026-12-16T00:00:00Z"
    b.close()
    db.close()


# --- 4. Drive, Sheets, Docs + DriveFiles + AnyApp Integration (Zero Composio) -------------------

def test_drive_sheets_docs_and_anyapp_zero_composio(tmp_path):
    calls: list[tuple[str, str, dict]] = []

    def handler(method, url, kwargs):
        if url.endswith("/token"):
            return _Resp(200, {"access_token": "tok-w", "refresh_token": "ref-w", "expires_in": 3600})
        if url.endswith("/profile"):
            return _Resp(200, {"emailAddress": "partner@vc.com"})
        calls.append((method, url, kwargs))
        if url.endswith("/drive/v3/files/folder1234"):
            return _Resp(200, {"id": "folder1234", "name": "Receipts", "mimeType": "application/vnd.google-apps.folder", "trashed": False})
        if url.endswith("/drive/v3/files") and method == "GET":
            return _Resp(200, {"files": [{"id": "f9", "name": "memo.pdf", "mimeType": "application/pdf", "parents": ["folder1234"]}]})
        if "/upload/drive/v3/files" in url and method == "POST":
            return _Resp(200, {"id": "f-up-1", "name": "invoice.pdf", "parents": ["folder1234"], "webViewLink": "https://drive.google.com/file/d/f-up-1/view"})
        if url.endswith("/drive/v3/files") and method == "POST":
            return _Resp(200, {"id": "fld-new", "name": (kwargs.get("json") or {}).get("name", ""), "mimeType": "application/vnd.google-apps.folder"})
        if url.endswith("/drive/v3/files/gdoc1") and method == "GET":
            return _Resp(200, {"id": "gdoc1", "name": "Q4 Plan", "mimeType": "application/vnd.google-apps.document", "size": "0"})
        if url.endswith("/drive/v3/files/gdoc1/export"):
            return _Resp(200, text_body="Hello Q4 Plan")
        if url.endswith("/values/Sheet1:append"):
            return _Resp(200, {"updates": {"updatedRows": 2}})
        if url.endswith("/values/Sheet1!A1:B2") and method == "GET":
            return _Resp(200, {"range": "Sheet1!A1:B2", "values": [["Co", "ARR"], ["Acme", "$2M"]]})
        if url.endswith("/documents") and method == "POST":
            return _Resp(200, {"documentId": "doc-1", "title": "IC Memo"})
        if url.endswith("/documents/doc-1") and method == "GET":
            return _Resp(200, {
                "documentId": "doc-1", "title": "IC Memo", "revisionId": "r1",
                "body": {"content": [{"endIndex": 14, "paragraph": {"elements": [{"textRun": {"content": "Thesis summary\n"}}]}}]},
            })
        if url.endswith("/documents/doc-1:batchUpdate"):
            return _Resp(200, {"documentId": "doc-1", "replies": [{}]})
        return _Resp(200, {})

    db = UnifiedDB(tmp_path / "ody.db", now=lambda: NOW)
    j = Journal(tmp_path / "j.jsonl")
    http = _MockHTTP(handler)
    b = DirectGoogleBackend(db, "owner1", j, client_id="cid", client_secret="csec", http_client=http)
    _connect(b, http)

    # Native catalog discovery via AnyApp (ZERO Composio!)
    anyapp = AnyApp(b, j)
    ah = anyapp.handlers()
    found_sheets = _text(asyncio.run(ah["app_find"]({"task": "append rows to google sheets spreadsheet"})))
    assert "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND" in found_sheets
    assert "[connected]" in found_sheets

    # Run Sheet append through AnyApp under auto_small -> allowed as OWN_APPS change
    gate = Gate(j)
    anyapp.add_rules(gate)
    assert anyapp.decide({"tool": "GOOGLESHEETS_VALUES_GET", "arguments": {}}) == "allow"
    res = _text(asyncio.run(ah["app_run"]({
        "tool": "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND",
        "account": "main",
        "arguments": {"spreadsheetId": "sheet-9", "range": "Sheet1", "values": [["Acme", 100]]},
    })))
    assert "updatedRows" in res

    # Additional Sheets & Drive endpoints
    assert b.execute("GOOGLESHEETS_VALUES_GET", {"spreadsheet_id": "sheet-9", "range": "Sheet1!A1:B2"})["values"][1] == ["Acme", "$2M"]
    b.execute("GOOGLESHEETS_BATCH_GET", {"spreadsheet_id": "sheet-9", "ranges": ["Sheet1!A1:B2"]})
    b.execute("GOOGLESHEETS_VALUES_UPDATE", {"spreadsheet_id": "sheet-9", "range": "Sheet1!A1:B1", "values": [["X", "Y"]]})
    b.execute("GOOGLESHEETS_GET_SPREADSHEET_INFO", {"spreadsheet_id": "sheet-9"})
    b.execute("GOOGLESHEETS_CREATE_GOOGLE_SHEET1", {"title": "Pipeline"})
    assert b.execute("GOOGLEDRIVE_FIND_FILE", {"name": "memo", "folder_id": "folder1234"})["files"][0]["id"] == "f9"
    assert b.execute("GOOGLEDRIVE_CREATE_FOLDER", {"name": "Deals", "parent_id": "folder1234"})["id"] == "fld-new"
    b.execute("GOOGLEDRIVE_UPDATE_FILE_CONTENT", {"fileId": "f-up-1", "data_bytes": b"new-bytes", "name": "invoice.pdf"})

    # Drive upload via DriveFiles end-to-end (shelf -> stage -> upload with folder_to_upload_to)
    shelf = Shelf(tmp_path / "shelf", now=lambda: NOW)
    entry = shelf.add(b"%PDF invoice bytes", "invoice.pdf", "application/pdf", 18, source="chat")
    drive = DriveFiles(b, j, shelf, anyapp)
    dh = drive.handlers()
    put_res = _text(asyncio.run(dh["drive_put"]({"file": entry["id"], "folder": "folder1234", "account": "main"})))
    assert "Done. invoice.pdf is in the Google Drive folder Receipts." in put_res
    assert "https://drive.google.com/file/d/f-up-1/view" in put_res

    # Export Google Doc via Drive & read/append via Docs REST
    dl = b.execute("GOOGLEDRIVE_DOWNLOAD_FILE", {"fileId": "gdoc1"})
    assert dl["content"] == "Hello Q4 Plan"

    created = b.execute("GOOGLEDOCS_CREATE_DOCUMENT", {"title": "IC Memo", "text": "Intro\n"})
    assert created["documentId"] == "doc-1"
    doc_read = b.execute("GOOGLEDOCS_GET_DOCUMENT_BY_ID", {"document_id": "doc-1"})
    assert "Thesis summary" in doc_read["text"]
    b.execute("GOOGLEDOCS_APPEND_TEXT", {"document_id": "doc-1", "text": "Next steps."})
    assert calls[-1][1].endswith("/documents/doc-1:batchUpdate")
    assert calls[-1][2]["json"]["requests"][0]["insertText"]["location"]["index"] == 13
    b.close()
    db.close()


# --- 5. HybridAppBackend Priority & Fallback ----------------------------------------------------

def test_hybrid_backend_prefers_direct_google_and_falls_back(tmp_path):
    def handler(method, url, kwargs):
        if url.endswith("/token"):
            return _Resp(200, {"access_token": "tok-h", "refresh_token": "ref-h", "expires_in": 3600})
        if url.endswith("/profile"):
            return _Resp(200, {"emailAddress": "me@acme.vc", "historyId": "10"})
        return _Resp(200, {})

    db = UnifiedDB(tmp_path / "ody.db", now=lambda: NOW)
    j = Journal(tmp_path / "j.jsonl")
    http = _MockHTTP(handler)
    direct = DirectGoogleBackend(db, "owner1", j, client_id="cid", client_secret="csec", http_client=http)
    _connect(direct, http, alias="work")

    fb_calls = []

    class _Fallback:
        def execute(self, slug, args, *rest):
            fb_calls.append(("execute", slug, args))
            return {"ok": True, "source": "composio"}

        def find(self, task):
            return {
                "results": [{"primary_tool_slugs": ["SLACK_SEND_MESSAGE"], "related_tool_slugs": []}],
                "tool_schemas": {"SLACK_SEND_MESSAGE": {"description": "Send Slack msg", "input_schema": {"type": "object", "properties": {}}}},
                "toolkit_connection_statuses": [{"toolkit": "slack", "is_connected": True}],
            }

        def schemas(self, slugs):
            return {s: {"description": s, "input_schema": {}} for s in slugs}

        def labels(self, slugs):
            return {s: ["createHint"] for s in slugs}

        def lookup(self, name):
            return [("slack", "Slack", True)]

    hybrid = HybridAppBackend(direct, fallback=_Fallback())

    # Google calls go directly to DirectGoogleBackend, NOT fallback
    prof = hybrid.execute("GMAIL_GET_PROFILE", {})
    assert prof["emailAddress"] == "me@acme.vc"
    assert not fb_calls

    # Accounts don't duplicate Google entries when direct is connected
    assert len(hybrid.accounts("gmail")) == 1
    assert hybrid.accounts("slack") == []

    # Non-Google calls route to fallback
    slack_res = hybrid.execute("SLACK_SEND_MESSAGE", {"text": "hi"})
    assert slack_res["source"] == "composio"
    assert fb_calls[0][1] == "SLACK_SEND_MESSAGE"

    # Lookup & schemas merge native Google + fallback seamlessly
    assert any(s == "googlesheets" for s, _, _ in hybrid.lookup("google"))
    assert "GOOGLESHEETS_VALUES_GET" in hybrid.schemas(["GOOGLESHEETS_VALUES_GET"])
    direct.close()
    db.close()


# --- 6. DirectGoogleTriggers Polling (Mail History + Calendar Deltas) ---------------------------

def test_direct_google_triggers_seed_and_emit(tmp_path):
    poll_step = [0]

    def handler(method, url, kwargs):
        if url.endswith("/token"):
            return _Resp(200, {"access_token": "tok-t", "refresh_token": "ref-t", "expires_in": 3600})
        if url.endswith("/profile"):
            return _Resp(200, {"emailAddress": "me@firm.vc", "historyId": "100"})
        if "/gmail/v1/users/me/history" in url:
            if poll_step[0] == 1:
                return _Resp(200, {
                    "historyId": "105",
                    "history": [{"messagesAdded": [{"message": {"id": "msg-new-1"}}]}],
                })
            return _Resp(200, {"historyId": "105", "history": []})
        if url.endswith("/messages/msg-new-1"):
            return _Resp(200, {
                "id": "msg-new-1", "threadId": "th-9", "snippet": "Can we meet tomorrow?",
                "payload": {"headers": [
                    {"name": "From", "value": "Founder <f@newco.ai>"},
                    {"name": "Subject", "value": "Seed round"},
                ]},
            })
        if "/calendar/v3/calendars/primary/events" in url:
            if poll_step[0] == 1:
                return _Resp(200, {"items": [
                    {"id": "ev-del", "status": "cancelled", "summary": "Dentist", "updated": "2026-12-15T10:01:00Z"},
                ]})
            return _Resp(200, {"items": []})
        return _Resp(200, {})

    db = UnifiedDB(tmp_path / "ody.db", now=lambda: NOW)
    j = Journal(tmp_path / "j.jsonl")
    http = _MockHTTP(handler)
    direct = DirectGoogleBackend(db, "owner1", j, client_id="cid", client_secret="csec", http_client=http, clock=lambda: 1700000000.0)
    _connect(direct, http)

    events: list[dict] = []
    trig = DirectGoogleTriggers(direct, j, poll_interval_s=60.0)
    trig.ensure(("GMAIL_NEW_GMAIL_MESSAGE", "GOOGLECALENDAR_EVENT_CANCELED_DELETED_TRIGGER"))
    trig._on_event = events.append

    # Pass 0 seeds historyId & updatedMin without flooding old inbox/calendar items
    assert trig.poll_once() == 0
    assert events == []

    # Pass 1 emits new mail & calendar deletion cleanly shaped for watch.describe_event
    poll_step[0] = 1
    assert trig.poll_once() == 2
    assert len(events) == 2

    mail_ev, cal_ev = events[0], events[1]
    assert mail_ev["trigger_slug"] == "GMAIL_NEW_GMAIL_MESSAGE"
    desc_m = describe_event(mail_ev["trigger_slug"], mail_ev["payload"])
    assert desc_m is not None and desc_m[0] == "mail" and "Founder <f@newco.ai>" in desc_m[1]

    assert cal_ev["trigger_slug"] == "GOOGLECALENDAR_EVENT_CANCELED_DELETED_TRIGGER"
    desc_c = describe_event(cal_ev["trigger_slug"], cal_ev["payload"])
    assert desc_c is not None and desc_c[0] == "calendar" and "Dentist" in desc_c[1]

    direct.close()
    db.close()
