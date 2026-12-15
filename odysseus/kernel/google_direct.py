"""Direct Google OAuth2 Backend (Gmail + Calendar + Drive + Sheets + Docs + Triggers) — Native Core Integration.

Replaces Composio for core Google workspaces with direct, low-latency REST calls backed by
per-tenant OAuth2 tokens stored in `UnifiedDB` (`0o600` SQLite-WAL):
  * Zero middleman processor on the user's private emails, calendar, drive, sheets & docs
  * Multi-account aware (`accounts(toolkit)`, `alias`) matching `Apps`, `AnyApp`, `DriveFiles` & `Watcher`
  * One-time CSRF `state` validation on `/callback/google`
  * Automatic OAuth2 token refresh before expiry
  * Real in-place binary Drive overwrites (`GOOGLEDRIVE_UPDATE_FILE_CONTENT`) & multipart uploads
  * Built-in Google Workspace tool catalog (`find`, `schemas`, `labels`, `lookup`) so `AnyApp`,
    `DriveFiles`, and `batch_rows` run with zero Composio key
  * Native `DirectGoogleTriggers` polling Gmail History & Calendar deltas for `Watcher`

`HybridAppBackend(direct, fallback)` routes `GMAIL_*`, `GOOGLECALENDAR_*`, `GOOGLEDRIVE_*`,
`GOOGLESHEETS_*`, and `GOOGLEDOCS_*` directly to Google when connected, while keeping Composio
strictly optional as fallback for non-Google third-party apps.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import html
import json
import mimetypes
import re
import secrets
import threading
import time
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote as urlquote, urlencode

from ..apps import AppError
from ..journal import Journal
from .db import UnifiedDB

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
DRIVE_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
DOCS_BASE = "https://docs.googleapis.com/v1/documents"

DEFAULT_SCOPES = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/userinfo.email",
)

GOOGLE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS google_tokens (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'main',
    email TEXT NOT NULL DEFAULT '',
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL DEFAULT 0.0,
    scopes TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_google_tokens_tenant ON google_tokens(tenant_id, account_label);

CREATE TABLE IF NOT EXISTS google_oauth_states (
    state TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'main',
    toolkit TEXT NOT NULL DEFAULT 'gmail',
    expires_at REAL NOT NULL
);
"""

_STATE_TTL_S = 900.0
_GOOGLE_PREFIXES = ("GMAIL_", "GOOGLECALENDAR_", "GOOGLEDRIVE_", "GOOGLESHEETS_", "GOOGLEDOCS_")
_GOOGLE_TOOLKITS = frozenset({"gmail", "googlecalendar", "googledrive", "googlesheets", "googledocs"})

_WORKSPACE_EXPORT_MIME = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}

_TOOLKIT_DISPLAY_NAMES = (
    ("googledrive", "Google Drive"),
    ("googlesheets", "Google Sheets"),
    ("googledocs", "Google Docs"),
    ("gmail", "Gmail"),
    ("googlecalendar", "Google Calendar"),
)


def _entry(
    toolkit: str,
    description: str,
    properties: dict[str, Any],
    *,
    required: list[str] | tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    keywords: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "toolkit": toolkit,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
        },
        "labels": list(labels),
        "keywords": tuple(keywords),
    }


GOOGLE_NATIVE_CATALOG: dict[str, dict[str, Any]] = {
    # --- Google Drive ---
    "GOOGLEDRIVE_FIND_FILE": _entry(
        "googledrive",
        "Search or list files and folders in Google Drive by name, parent folder_id, or Drive query `q`.",
        {
            "name": {"type": "string", "description": "Substring of the file or folder name to match."},
            "q": {"type": "string", "description": "Raw Google Drive search query (e.g. mimeType = 'application/vnd.google-apps.folder')."},
            "folder_id": {"type": "string", "description": "Restrict results to files directly inside this parent folder id."},
            "pageSize": {"type": "integer", "description": "Maximum items to return (default 50)."},
            "fields": {"type": "string", "description": "Optional Drive fields projection."},
        },
        labels=("readOnlyHint",),
        keywords=("drive", "file", "folder", "search", "find", "list"),
    ),
    "GOOGLEDRIVE_LIST_FILES": _entry(
        "googledrive",
        "List non-trashed files and folders in Google Drive, optionally filtered by folder_id or Drive query.",
        {
            "folder_id": {"type": "string", "description": "Optional parent folder id."},
            "name": {"type": "string", "description": "Optional substring of the file or folder name."},
            "q": {"type": "string", "description": "Optional raw Google Drive query."},
            "pageSize": {"type": "integer", "description": "Maximum items to return (default 50)."},
        },
        labels=("readOnlyHint",),
        keywords=("drive", "list", "files", "folders"),
    ),
    "GOOGLEDRIVE_GET_FILE_METADATA": _entry(
        "googledrive",
        "Get metadata (name, mimeType, parents, webViewLink, trashed) for one Google Drive file or folder.",
        {
            "fileId": {"type": "string", "description": "The Google Drive file or folder id."},
            "fields": {"type": "string", "description": "Optional Drive fields list."},
        },
        required=("fileId",),
        labels=("readOnlyHint",),
        keywords=("drive", "metadata", "info", "file", "folder"),
    ),
    "GOOGLEDRIVE_DOWNLOAD_FILE": _entry(
        "googledrive",
        "Read or export the contents of a Google Drive file (exports Docs/Slides as text and Sheets as CSV).",
        {
            "fileId": {"type": "string", "description": "The Google Drive file id."},
            "exportMimeType": {"type": "string", "description": "Optional export MIME type for Google Docs/Sheets/Slides."},
        },
        required=("fileId",),
        labels=("readOnlyHint",),
        keywords=("drive", "download", "read", "export", "file", "content"),
    ),
    "GOOGLEDRIVE_CREATE_FOLDER": _entry(
        "googledrive",
        "Create a new folder in Google Drive, optionally inside parent_id.",
        {
            "name": {"type": "string", "description": "Name of the new folder."},
            "parent_id": {"type": "string", "description": "Optional parent folder id."},
        },
        required=("name",),
        labels=("createHint",),
        keywords=("drive", "create", "new", "folder", "mkdir"),
    ),
    "GOOGLEDRIVE_UPLOAD_FILE": _entry(
        "googledrive",
        "Upload a kept file into Google Drive (for uploads from Shelf, pass `{'kept_file': '<id>'}` as `file_to_upload`).",
        {
            "file_to_upload": {"type": "object", "description": "Staged file or {'kept_file': '<shelf id>'}."},
            "folder_to_upload_to": {"type": "string", "description": "Destination folder id."},
            "name": {"type": "string", "description": "Optional target filename."},
        },
        required=("file_to_upload",),
        labels=("createHint",),
        keywords=("drive", "upload", "file", "put"),
    ),
    "GOOGLEDRIVE_UPDATE_FILE_CONTENT": _entry(
        "googledrive",
        "Replace the binary content of an existing Google Drive file in-place while keeping its id and link.",
        {
            "fileId": {"type": "string", "description": "Existing Google Drive file id to overwrite."},
            "file_to_upload": {"type": "object", "description": "Staged file or {'kept_file': '<shelf id>'}."},
        },
        required=("fileId", "file_to_upload"),
        labels=("updateHint",),
        keywords=("drive", "update", "replace", "overwrite", "file", "content"),
    ),
    # --- Google Sheets ---
    "GOOGLESHEETS_GET_SPREADSHEET_INFO": _entry(
        "googlesheets",
        "Get a Google Spreadsheet's title and list of worksheet tab names and ids.",
        {
            "spreadsheet_id": {"type": "string", "description": "The Google Sheets spreadsheet id."},
        },
        required=("spreadsheet_id",),
        labels=("readOnlyHint",),
        keywords=("sheets", "spreadsheet", "tabs", "metadata", "info", "list"),
    ),
    "GOOGLESHEETS_VALUES_GET": _entry(
        "googlesheets",
        "Read cell values from a Google Sheet A1 range (e.g. 'Sheet1!A1:D50').",
        {
            "spreadsheet_id": {"type": "string", "description": "The Google Sheets spreadsheet id."},
            "range": {"type": "string", "description": "A1 notation range, e.g. 'Sheet1!A1:Z100'."},
        },
        required=("spreadsheet_id", "range"),
        labels=("readOnlyHint",),
        keywords=("sheets", "spreadsheet", "read", "values", "get", "range", "cells"),
    ),
    "GOOGLESHEETS_BATCH_GET": _entry(
        "googlesheets",
        "Read multiple A1 ranges from one Google Spreadsheet in a single request.",
        {
            "spreadsheet_id": {"type": "string", "description": "The Google Sheets spreadsheet id."},
            "ranges": {"type": "array", "items": {"type": "string"}, "description": "List of A1 notation ranges."},
        },
        required=("spreadsheet_id", "ranges"),
        labels=("readOnlyHint",),
        keywords=("sheets", "spreadsheet", "batch", "read", "ranges"),
    ),
    "GOOGLESHEETS_VALUES_UPDATE": _entry(
        "googlesheets",
        "Write/overwrite values in a Google Sheet range using RAW or USER_ENTERED formatting.",
        {
            "spreadsheet_id": {"type": "string", "description": "The Google Sheets spreadsheet id."},
            "range": {"type": "string", "description": "A1 notation range to update, e.g. 'Sheet1!A2:C4'."},
            "values": {"type": "array", "items": {"type": "array"}, "description": "2D array of rows and cell values."},
            "valueInputOption": {"type": "string", "description": "USER_ENTERED (default) or RAW."},
        },
        required=("spreadsheet_id", "range", "values"),
        labels=("updateHint",),
        keywords=("sheets", "spreadsheet", "update", "write", "edit", "cells", "values"),
    ),
    "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND": _entry(
        "googlesheets",
        "Append new rows to the bottom of a Google Sheet tab.",
        {
            "spreadsheetId": {"type": "string", "description": "The Google Sheets spreadsheet id."},
            "range": {"type": "string", "description": "Tab name or A1 range, e.g. 'Sheet1!A:Z' or 'Sheet1'."},
            "values": {"type": "array", "items": {"type": "array"}, "description": "2D array of rows to append."},
            "valueInputOption": {"type": "string", "description": "USER_ENTERED (default) or RAW."},
            "insertDataOption": {"type": "string", "description": "INSERT_ROWS (default) or OVERWRITE."},
        },
        required=("spreadsheetId", "range", "values"),
        labels=("createHint",),
        keywords=("sheets", "spreadsheet", "append", "add", "row", "rows", "insert"),
    ),
    "GOOGLESHEETS_CREATE_GOOGLE_SHEET1": _entry(
        "googlesheets",
        "Create a new blank Google Spreadsheet with a title.",
        {
            "title": {"type": "string", "description": "Title of the new Google Spreadsheet."},
        },
        required=("title",),
        labels=("createHint",),
        keywords=("sheets", "spreadsheet", "create", "new"),
    ),
    # --- Google Docs ---
    "GOOGLEDOCS_GET_DOCUMENT_BY_ID": _entry(
        "googledocs",
        "Read the title and full extracted plain text of a Google Doc by document_id.",
        {
            "document_id": {"type": "string", "description": "The Google Doc document id."},
        },
        required=("document_id",),
        labels=("readOnlyHint",),
        keywords=("docs", "document", "read", "get", "text"),
    ),
    "GOOGLEDOCS_CREATE_DOCUMENT": _entry(
        "googledocs",
        "Create a new Google Doc with a title and optional initial body text.",
        {
            "title": {"type": "string", "description": "Document title."},
            "text": {"type": "string", "description": "Optional initial body text to insert."},
        },
        required=("title",),
        labels=("createHint",),
        keywords=("docs", "document", "create", "new", "write"),
    ),
    "GOOGLEDOCS_APPEND_TEXT": _entry(
        "googledocs",
        "Append text to the end of an existing Google Doc.",
        {
            "document_id": {"type": "string", "description": "The Google Doc document id."},
            "text": {"type": "string", "description": "Text to append to the document."},
        },
        required=("document_id", "text"),
        labels=("updateHint",),
        keywords=("docs", "document", "append", "write", "edit", "text"),
    ),
    "GOOGLEDOCS_INSERT_TEXT": _entry(
        "googledocs",
        "Insert text into an existing Google Doc at a character index (or end if omitted).",
        {
            "document_id": {"type": "string", "description": "The Google Doc document id."},
            "text": {"type": "string", "description": "Text to insert."},
            "index": {"type": "integer", "description": "Optional 1-based character index; defaults to end of body."},
        },
        required=("document_id", "text"),
        labels=("updateHint",),
        keywords=("docs", "document", "insert", "edit", "text"),
    ),
}


def _b64url_decode(raw: str) -> bytes:
    if not raw:
        return b""
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad)


def _join_addrs(*values: Any) -> str:
    parts: list[str] = []
    for v in values:
        if not v:
            continue
        if isinstance(v, (list, tuple, set)):
            for item in v:
                s = str(item or "").strip()
                if s:
                    parts.append(s)
        else:
            s = str(v).strip()
            if s:
                parts.append(s)
    return ", ".join(parts)


def _normalize_rfc3339(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", text):
        return text
    return text + "Z"


def _extract_gmail_body_and_attachments(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, Any]] = []

    def _walk(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        mime = str(node.get("mimeType") or "").lower()
        filename = str(node.get("filename") or "").strip()
        body = node.get("body") or {}
        att_id = str(body.get("attachmentId") or "").strip()
        data_b64 = str(body.get("data") or "").strip()
        if filename and (att_id or data_b64):
            attachments.append({"filename": filename, "mimeType": mime or "application/octet-stream", "attachmentId": att_id})
        elif mime == "text/plain" and data_b64:
            plain_parts.append(_b64url_decode(data_b64).decode("utf-8", errors="replace"))
        elif mime == "text/html" and data_b64:
            html_parts.append(_b64url_decode(data_b64).decode("utf-8", errors="replace"))
        for child in node.get("parts") or []:
            _walk(child)

    _walk(payload)
    text = "\n".join(plain_parts).strip()
    if not text and html_parts:
        raw_html = "\n".join(html_parts)
        text = re.sub(r"<[^>]+>", " ", raw_html)
        text = " ".join(html.unescape(text).split())
    return text, attachments


def _normalize_gmail_message(msg: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    payload = msg.get("payload") or {}
    raw_headers = [h for h in (payload.get("headers") or []) if isinstance(h, dict)]
    headers = {str(h.get("name") or "").lower(): str(h.get("value") or "") for h in raw_headers}
    body_text, attachments = ("", [])
    if full:
        body_text, attachments = _extract_gmail_body_and_attachments(payload)
    sender_val = headers.get("from", "")
    out: dict[str, Any] = {
        "messageId": msg.get("id", ""),
        "threadId": msg.get("threadId", ""),
        "from": sender_val,
        "sender": sender_val,
        "to": headers.get("to", ""),
        "replyTo": headers.get("reply-to", ""),
        "messageHeaderId": headers.get("message-id", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "internalDate": msg.get("internalDate", ""),
        "labelIds": msg.get("labelIds") or [],
        "snippet": msg.get("snippet", ""),
        "messageText": body_text or msg.get("snippet", ""),
        "listUnsubscribe": headers.get("list-unsubscribe", ""),
        "precedence": headers.get("precedence", ""),
        "autoSubmitted": headers.get("auto-submitted", ""),
        "payload": {"headers": raw_headers},
    }
    if attachments:
        out["attachmentList"] = attachments
    return out


def _extract_google_doc_text(doc: dict[str, Any]) -> str:
    """Flatten Google Docs JSON structuralElements into readable plain text."""
    lines: list[str] = []

    def _read_elements(elements: list[Any]) -> None:
        for el in elements or []:
            if not isinstance(el, dict):
                continue
            para = el.get("paragraph")
            if isinstance(para, dict):
                buf = "".join(
                    str((pe.get("textRun") or {}).get("content") or "")
                    for pe in (para.get("elements") or [])
                    if isinstance(pe, dict)
                )
                if buf:
                    lines.append(buf)
                continue
            tbl = el.get("table")
            if isinstance(tbl, dict):
                for row in tbl.get("tableRows") or []:
                    if not isinstance(row, dict):
                        continue
                    cells: list[str] = []
                    for cell in row.get("tableCells") or []:
                        if not isinstance(cell, dict):
                            continue
                        cell_buf: list[str] = []
                        for cel in cell.get("content") or []:
                            cp = cel.get("paragraph") if isinstance(cel, dict) else None
                            if isinstance(cp, dict):
                                cell_buf.append("".join(
                                    str((pe.get("textRun") or {}).get("content") or "").strip()
                                    for pe in (cp.get("elements") or [])
                                    if isinstance(pe, dict)
                                ))
                        cells.append(" ".join(x for x in cell_buf if x))
                    if any(cells):
                        lines.append(" | ".join(cells) + "\n")

    body = doc.get("body") or {}
    _read_elements(body.get("content") or [])
    return "".join(lines).strip()


def _doc_end_index(doc: dict[str, Any]) -> int:
    content = (doc.get("body") or {}).get("content") or []
    if not content:
        return 1
    end_idx = max(int(el.get("endIndex") or 1) for el in content if isinstance(el, dict))
    return max(1, end_idx - 1)


def _format_attendees(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    for item in items:
        if isinstance(item, dict) and item.get("email"):
            out.append(dict(item))
        elif isinstance(item, str) and item.strip():
            out.append({"email": item.strip()})
    return out


def _calendar_time_obj(raw_dt: str, tz: str | None = None) -> dict[str, str]:
    obj: dict[str, str] = {"dateTime": raw_dt}
    if tz:
        obj["timeZone"] = tz
    return obj


class DirectGoogleBackend:
    """Direct Google OAuth2 + REST implementation of Odysseus's `AppBackend` and `AnyApp` contracts."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str = "",
        http_client: Any = None,
        clock: Callable[[], float] = time.time,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._client_id = str(client_id or "").strip()
        self._client_secret = str(client_secret or "").strip()
        self._redirect_uri = str(redirect_uri or "").strip()
        self._client = http_client
        self._clock = clock
        self._staged_bytes: dict[str, tuple[bytes, str, str]] = {}
        self.note: Callable[[str, str, str], None] | None = None
        with self._db._lock:
            self._db._conn.executescript(GOOGLE_SCHEMA_SQL)
            self._db._conn.commit()

    def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.Client(timeout=30.0)
        return self._client

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    @property
    def configured(self) -> bool:
        return bool(self._client_id and self._client_secret)

    def _list_rows(self) -> list[dict[str, Any]]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM google_tokens WHERE tenant_id = ? ORDER BY updated_at ASC",
                (self._tid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_connected(self) -> bool:
        return len(self._list_rows()) > 0

    def accounts(self, toolkit: str) -> list[dict[str, str]]:
        if toolkit.lower() not in _GOOGLE_TOOLKITS:
            return []
        return [
            {"id": r["id"], "alias": r["account_label"] or r["email"] or "main"}
            for r in self._list_rows()
        ]

    def expired(self) -> list[dict[str, str]]:
        return []   # Direct backend refreshes transparently using refresh_token

    def connected(self) -> dict[str, bool]:
        ok = self.is_connected()
        return {kit: ok for kit in ("gmail", "googlecalendar", "googledrive", "googlesheets", "googledocs")}

    def disconnect(self, account: str = "") -> int:
        """Remove one Google account (by label, email, or id) or all accounts for this tenant."""
        target = str(account or "").strip()
        with self._db._lock:
            if target:
                cur = self._db._conn.execute(
                    "DELETE FROM google_tokens WHERE tenant_id = ? AND (id = ? OR lower(account_label) = lower(?) OR lower(email) = lower(?))",
                    (self._tid, target, target, target),
                )
            else:
                cur = self._db._conn.execute("DELETE FROM google_tokens WHERE tenant_id = ?", (self._tid,))
            self._db._conn.commit()
            return int(cur.rowcount or 0)

    def connect_link(self, toolkit: str = "gmail", alias: str | None = None) -> str:
        if not self.configured:
            raise AppError("Direct Google OAuth requires GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.")
        state = secrets.token_urlsafe(24)
        label = " ".join(str(alias or "main").split())[:40] or "main"
        exp = self._clock() + _STATE_TTL_S
        with self._db._lock:
            self._db._conn.execute("DELETE FROM google_oauth_states WHERE expires_at < ?", (self._clock(),))
            self._db._conn.execute(
                "INSERT INTO google_oauth_states(state, tenant_id, account_label, toolkit, expires_at) VALUES (?, ?, ?, ?, ?)",
                (state, self._tid, label, str(toolkit or "gmail")[:32], exp),
            )
            self._db._conn.commit()
        params = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": " ".join(DEFAULT_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

    def handle_callback(self, code: str, state: str) -> dict[str, Any]:
        """Verify CSRF OAuth state, exchange authorization code, and store tokens in UnifiedDB."""
        st = str(state or "").strip()
        cd = str(code or "").strip()
        if not st or not cd:
            raise AppError("Missing OAuth code or state parameter.")
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT tenant_id, account_label, expires_at FROM google_oauth_states WHERE state = ?",
                (st,),
            ).fetchone()
            if row is not None:
                self._db._conn.execute("DELETE FROM google_oauth_states WHERE state = ?", (st,))
                self._db._conn.commit()
        if row is None or float(row["expires_at"]) < self._clock() or str(row["tenant_id"]) != self._tid:
            raise AppError("Google sign-in state is invalid or expired. Request a fresh link.")

        client = self._http()
        r = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": cd,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "redirect_uri": self._redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if r.status_code >= 400:
            raise AppError(f"Google token exchange failed ({r.status_code}).")
        tok = r.json()
        access_tok = str(tok.get("access_token") or "").strip()
        refresh_tok = str(tok.get("refresh_token") or "").strip()
        expires_in = float(tok.get("expires_in") or 3600)
        if not access_tok:
            raise AppError("Google returned no access token.")

        email = ""
        try:
            pr = client.get(f"{GMAIL_BASE}/profile", headers={"Authorization": f"Bearer {access_tok}"})
            if pr.status_code < 400:
                email = str((pr.json() or {}).get("emailAddress") or "").strip().lower()
        except Exception:
            pass

        label = str(row["account_label"] or "main")
        aid = f"g_{self._tid}_{label}"
        now_ts = self._clock()
        with self._db._lock:
            prev = self._db._conn.execute("SELECT refresh_token FROM google_tokens WHERE id = ?", (aid,)).fetchone()
            kept_refresh = refresh_tok or (str(prev["refresh_token"]) if prev else "")
            self._db._conn.execute(
                "INSERT INTO google_tokens(id, tenant_id, account_label, email, access_token, refresh_token, expires_at, scopes, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET email=excluded.email, access_token=excluded.access_token, "
                "refresh_token=excluded.refresh_token, expires_at=excluded.expires_at, scopes=excluded.scopes, updated_at=excluded.updated_at",
                (aid, self._tid, label, email, access_tok, kept_refresh, now_ts + expires_in, str(tok.get("scope") or ""), now_ts),
            )
            self._db._conn.commit()
        self._journal.write("google_direct", action="connected", account=label, email=bool(email))
        return {"ok": True, "account_id": aid, "account_label": label, "email": email}

    def attach(self, door: Any) -> Callable[[], None]:
        """Mount `/callback/google` on Odysseus's Door for zero-friction 1-click OAuth return."""
        if door is None:
            return lambda: None
        from aiohttp import web

        async def _cb(request: Any) -> Any:
            if request.query.get("error"):
                msg = html.escape(str(request.query.get("error")))
                return web.Response(status=400, text=f"<html><body><h3>Google sign-in cancelled: {msg}</h3></body></html>", content_type="text/html", headers={"Cache-Control": "no-store"})
            try:
                res = self.handle_callback(str(request.query.get("code") or ""), str(request.query.get("state") or ""))
            except AppError as e:
                return web.Response(status=400, text=f"<html><body><h3>{html.escape(str(e))}</h3></body></html>", content_type="text/html", headers={"Cache-Control": "no-store"})
            who = html.escape(res.get("email") or res.get("account_label") or "Google")
            return web.Response(
                text=f"<html><body style='font-family:sans-serif;padding:24px'><h2>Connected to Odysseus</h2><p>Google account <strong>{who}</strong> is ready. You can close this window and return to WhatsApp/Telegram.</p></body></html>",
                content_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

        return door.route("GET", "/callback/google", _cb)

    def _get_token_for(self, account: str | None = None) -> str:
        with self._db._lock:
            if account:
                row = self._db._conn.execute(
                    "SELECT * FROM google_tokens WHERE tenant_id = ? AND (id = ? OR lower(account_label) = lower(?) OR lower(email) = lower(?)) LIMIT 1",
                    (self._tid, account, account, account),
                ).fetchone()
            else:
                row = self._db._conn.execute(
                    "SELECT * FROM google_tokens WHERE tenant_id = ? ORDER BY updated_at ASC LIMIT 1",
                    (self._tid,),
                ).fetchone()
        if row is None:
            raise AppError("Google is not connected yet. Ask me to connect Gmail or Calendar.")
        r = dict(row)
        if float(r["expires_at"]) <= self._clock() + 60.0 and r.get("refresh_token"):
            refreshed = self._refresh_token(r["id"], r["refresh_token"])
            if refreshed:
                return refreshed
        return str(r["access_token"])

    def _refresh_token(self, token_id: str, refresh_token: str) -> str:
        if not self.configured or not refresh_token:
            return ""
        client = self._http()
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code >= 400:
            return ""
        data = resp.json()
        new_tok = str(data.get("access_token") or "").strip()
        exp = float(data.get("expires_in") or 3600)
        if not new_tok:
            return ""
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE google_tokens SET access_token = ?, expires_at = ?, updated_at = ? WHERE id = ?",
                (new_tok, self._clock() + exp, self._clock(), token_id),
            )
            self._db._conn.commit()
        return new_tok

    def _req(self, method: str, url: str, token: str, **kwargs: Any) -> Any:
        client = self._http()
        headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
        r = client.request(method, url, headers=headers, **kwargs)
        if r.status_code >= 400:
            raise AppError(f"Google API error ({r.status_code}): {r.text[:260]}")
        if not r.content:
            return {}
        try:
            return r.json()
        except ValueError:
            return r.content

    def stage(self, slug: str, data: bytes, name: str, mime: str) -> dict[str, str]:
        """Stage bytes locally for immediate multipart upload or binary in-place update without third-party S3."""
        key = "direct_" + secrets.token_hex(6)
        self._staged_bytes[key] = (data, name, mime)
        return {"name": name, "mimetype": mime, "s3key": key}

    # --- AnyApp Native Google Catalog & Discovery -----------------------------------------------

    def find(self, task: str) -> dict[str, Any]:
        """Score native Drive, Sheets, and Docs actions against a natural-language task."""
        tokens = set(re.findall(r"[a-z0-9]+", str(task or "").lower()))
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for slug, spec in GOOGLE_NATIVE_CATALOG.items():
            haystack = " ".join([
                slug.lower().replace("_", " "),
                spec["toolkit"],
                spec["description"].lower(),
                " ".join(spec.get("keywords") or ()),
            ])
            words = set(re.findall(r"[a-z0-9]+", haystack))
            hits = len(tokens & words)
            for kw in spec.get("keywords") or ():
                if kw in tokens:
                    hits += 2
            if spec["toolkit"] in tokens or spec["toolkit"].replace("google", "") in tokens:
                hits += 2
            if hits > 0:
                scored.append((hits, slug, spec))
        scored.sort(key=lambda item: (-item[0], item[1]))
        top = scored[:6]
        is_conn = self.is_connected()
        seen_kits: list[str] = []
        tool_schemas: dict[str, Any] = {}
        primary_slugs: list[str] = []
        for _, slug, spec in top:
            primary_slugs.append(slug)
            tool_schemas[slug] = {
                "description": spec["description"],
                "input_schema": spec["input_schema"],
            }
            if spec["toolkit"] not in seen_kits:
                seen_kits.append(spec["toolkit"])
        return {
            "results": [{"primary_tool_slugs": primary_slugs, "related_tool_slugs": []}] if primary_slugs else [],
            "tool_schemas": tool_schemas,
            "toolkit_connection_statuses": [
                {"toolkit": kit, "is_connected": is_conn, "has_active_connection": is_conn}
                for kit in seen_kits
            ],
        }

    def schemas(self, slugs: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for slug in slugs or ():
            key = str(slug).strip().upper()
            spec = GOOGLE_NATIVE_CATALOG.get(key)
            if spec is not None:
                out[key] = {"description": spec["description"], "input_schema": spec["input_schema"]}
        return out

    def labels(self, slugs: list[str]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for slug in slugs or ():
            key = str(slug).strip().upper()
            spec = GOOGLE_NATIVE_CATALOG.get(key)
            if spec is not None:
                out[key] = list(spec["labels"])
        return out

    def lookup(self, name: str) -> list[tuple[str, str, bool]]:
        q = re.sub(r"[^a-z0-9]", "", str(name or "").lower())
        ok = self.is_connected()
        matches: list[tuple[str, str, bool]] = []
        for slug, display in _TOOLKIT_DISPLAY_NAMES:
            norm_slug = re.sub(r"[^a-z0-9]", "", slug)
            norm_disp = re.sub(r"[^a-z0-9]", "", display.lower())
            if not q or q in norm_slug or q in norm_disp or norm_slug in q:
                matches.append((slug, f"{display} (Direct)", ok))
        return matches

    # --- Action Execution -----------------------------------------------------------------------

    def execute(self, slug: str, arguments: dict[str, Any], account: str | None = None) -> Any:
        tok = self._get_token_for(account)
        args = dict(arguments or {})
        out = self._dispatch(slug, args, tok)
        if self.note is not None:
            try:
                self.note(slug, "completed", "direct")
            except Exception:
                pass
        return out

    def _dispatch(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        if slug.startswith("GMAIL_"):
            return self._dispatch_gmail(slug, args, tok)
        if slug.startswith("GOOGLECALENDAR_"):
            return self._dispatch_calendar(slug, args, tok)
        if slug.startswith("GOOGLEDRIVE_"):
            return self._dispatch_drive(slug, args, tok)
        if slug.startswith("GOOGLESHEETS_"):
            return self._dispatch_sheets(slug, args, tok)
        if slug.startswith("GOOGLEDOCS_"):
            return self._dispatch_docs(slug, args, tok)
        raise AppError(f"Unsupported direct Google action: {slug}")

    # --- Gmail ----------------------------------------------------------------------------------

    def _dispatch_gmail(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        if slug == "GMAIL_GET_PROFILE":
            return self._req("GET", f"{GMAIL_BASE}/profile", tok)

        if slug == "GMAIL_FETCH_EMAILS":
            params: dict[str, Any] = {"maxResults": int(args.get("max_results") or 20)}
            if args.get("query"):
                params["q"] = str(args["query"])
            if args.get("page_token"):
                params["pageToken"] = str(args["page_token"])
            listing = self._req("GET", f"{GMAIL_BASE}/messages", tok, params=params)
            mids = [str(item.get("id") or "") for item in (listing.get("messages") or [])[:40] if item.get("id")]
            want_full = bool(args.get("verbose"))
            fmt = "full" if want_full else "metadata"
            msgs: list[dict[str, Any]] = []
            if mids:
                self._http()  # initialize client before worker threads read self._client
                with ThreadPoolExecutor(max_workers=min(8, len(mids))) as pool:
                    raw_msgs = list(pool.map(lambda mid: self._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": fmt}), mids))
                msgs = [_normalize_gmail_message(raw, full=want_full) for raw in raw_msgs]
            return {"messages": msgs, "nextPageToken": listing.get("nextPageToken", "")}

        if slug == "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID":
            mid = str(args.get("message_id") or "").strip()
            raw = self._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": str(args.get("format") or "full")})
            return _normalize_gmail_message(raw, full=True)

        if slug == "GMAIL_FETCH_MESSAGE_BY_THREAD_ID":
            tid = str(args.get("thread_id") or args.get("threadId") or "").strip()
            if not tid:
                raise AppError("GMAIL_FETCH_MESSAGE_BY_THREAD_ID requires thread_id.")
            raw_thread = self._req("GET", f"{GMAIL_BASE}/threads/{tid}", tok, params={"format": str(args.get("format") or "full")})
            normalized = [_normalize_gmail_message(m, full=True) for m in (raw_thread.get("messages") or []) if isinstance(m, dict)]
            return {"id": str(raw_thread.get("id") or tid), "threadId": str(raw_thread.get("id") or tid), "messages": normalized}

        if slug in ("GMAIL_SEND_EMAIL", "GMAIL_REPLY_TO_THREAD", "GMAIL_CREATE_EMAIL_DRAFT"):
            return self._send_or_draft_gmail(slug, args, tok)

        if slug in ("GMAIL_MODIFY_MESSAGE_LABELS", "GMAIL_ADD_LABEL_TO_EMAIL"):
            mid = str(args.get("message_id") or "").strip()
            body = {
                "addLabelIds": list(args.get("add_label_ids") or []),
                "removeLabelIds": list(args.get("remove_label_ids") or []),
            }
            return self._req("POST", f"{GMAIL_BASE}/messages/{mid}/modify", tok, json=body)

        if slug == "GMAIL_GET_ATTACHMENT":
            mid = str(args.get("message_id") or "").strip()
            aid = str(args.get("attachment_id") or "").strip()
            return self._req("GET", f"{GMAIL_BASE}/messages/{mid}/attachments/{aid}", tok)

        raise AppError(f"Unsupported direct Google action: {slug}")

    def _send_or_draft_gmail(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        msg = EmailMessage()
        to_str = _join_addrs(args.get("recipient_email") or args.get("to"), args.get("extra_recipients"))
        if to_str:
            msg["To"] = to_str
        cc_str = _join_addrs(args.get("cc"))
        if cc_str:
            msg["Cc"] = cc_str
        bcc_str = _join_addrs(args.get("bcc"))
        if bcc_str:
            msg["Bcc"] = bcc_str

        subject = str(args.get("subject") or "").strip()
        tid = str(args.get("thread_id") or args.get("threadId") or "").strip()
        if tid and slug == "GMAIL_REPLY_TO_THREAD":
            subject = self._populate_reply_headers(msg, tid, subject, tok)
        if subject:
            msg["Subject"] = subject

        body = str(args.get("body") or args.get("message_body") or "")
        if args.get("is_html"):
            msg.set_content(body, subtype="html")
        else:
            msg.set_content(body)
        raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        payload: dict[str, Any] = {"raw": raw_b64}
        if tid:
            payload["threadId"] = tid
        if slug == "GMAIL_CREATE_EMAIL_DRAFT":
            return self._req("POST", f"{GMAIL_BASE}/drafts", tok, json={"message": payload})
        return self._req("POST", f"{GMAIL_BASE}/messages/send", tok, json=payload)

    def _populate_reply_headers(self, msg: EmailMessage, tid: str, subject: str, tok: str) -> str:
        try:
            thread = self._req(
                "GET",
                f"{GMAIL_BASE}/threads/{tid}",
                tok,
                params=[
                    ("format", "metadata"),
                    ("metadataHeaders", "Subject"),
                    ("metadataHeaders", "Message-ID"),
                    ("metadataHeaders", "References"),
                ],
            )
            tmsgs = [m for m in (thread.get("messages") or []) if isinstance(m, dict)]
            if not tmsgs:
                return subject
            last_hdrs = {
                str(h.get("name") or "").lower(): str(h.get("value") or "")
                for h in ((tmsgs[-1].get("payload") or {}).get("headers") or [])
                if isinstance(h, dict)
            }
            orig_subj = last_hdrs.get("subject", "").strip()
            if not subject and orig_subj:
                subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
            last_mid = last_hdrs.get("message-id", "").strip()
            if last_mid:
                msg["In-Reply-To"] = last_mid
                refs = last_hdrs.get("references", "").strip()
                msg["References"] = f"{refs} {last_mid}".strip() if refs else last_mid
        except Exception:
            pass
        return subject

    # --- Google Calendar ------------------------------------------------------------------------

    def _dispatch_calendar(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        if slug == "GOOGLECALENDAR_LIST_CALENDARS":
            return self._req("GET", f"{CALENDAR_BASE}/users/me/calendarList", tok)

        if slug == "GOOGLECALENDAR_EVENTS_LIST":
            cal_id = urlquote(str(args.get("calendarId") or args.get("calendar_id") or "primary"), safe="")
            alias_map = (
                ("timeMin", ("timeMin", "time_min")),
                ("timeMax", ("timeMax", "time_max")),
                ("singleEvents", ("singleEvents", "single_events")),
                ("orderBy", ("orderBy", "order_by")),
                ("maxResults", ("maxResults", "max_results")),
                ("q", ("q",)),
                ("showDeleted", ("showDeleted", "show_deleted")),
                ("updatedMin", ("updatedMin", "updated_min")),
                ("pageToken", ("pageToken", "page_token")),
            )
            params: dict[str, Any] = {}
            for target_key, candidates in alias_map:
                for cand in candidates:
                    if cand in args and args[cand] is not None:
                        val = args[cand]
                        if isinstance(val, bool) and target_key in ("singleEvents", "showDeleted"):
                            val = "true" if val else "false"
                        params[target_key] = val
                        break
            return self._req("GET", f"{CALENDAR_BASE}/calendars/{cal_id}/events", tok, params=params)

        if slug == "GOOGLECALENDAR_CREATE_EVENT":
            cal_id = urlquote(str(args.pop("calendarId", None) or args.pop("calendar_id", None) or "primary"), safe="")
            send_updates = args.pop("sendUpdates", None) or args.pop("send_updates", None)
            meet_room = bool(args.pop("create_meeting_room", False))
            tz = str(args.pop("timezone", None) or "").strip() or None
            start_dt_raw = args.pop("start_datetime", None)
            dur_h = int(args.pop("event_duration_hour", 0) or 0)
            dur_m = int(args.pop("event_duration_minutes", 0) or 0)
            if "start" not in args and start_dt_raw is not None:
                s_str = str(start_dt_raw).strip()
                args["start"] = _calendar_time_obj(s_str, tz)
                if "end" not in args:
                    try:
                        parsed_s = datetime.fromisoformat(s_str.replace("Z", "+00:00"))
                        e_dt = parsed_s + timedelta(hours=dur_h, minutes=dur_m)
                        e_str = e_dt.isoformat()
                    except ValueError:
                        e_str = s_str
                    args["end"] = _calendar_time_obj(e_str, tz)
            if "attendees" in args:
                args["attendees"] = _format_attendees(args["attendees"])
            params: dict[str, Any] = {}
            if send_updates:
                params["sendUpdates"] = str(send_updates)
            if meet_room and "conferenceData" not in args:
                args["conferenceData"] = {
                    "createRequest": {
                        "requestId": secrets.token_hex(8),
                        "conferenceSolutionKey": {"type": "hangoutsMeet"},
                    }
                }
                params["conferenceDataVersion"] = "1"
            return self._req("POST", f"{CALENDAR_BASE}/calendars/{cal_id}/events", tok, params=params or None, json=args)

        if slug == "GOOGLECALENDAR_PATCH_EVENT":
            cal_id = urlquote(str(args.pop("calendarId", None) or args.pop("calendar_id", None) or "primary"), safe="")
            eid = urlquote(str(args.pop("eventId", None) or args.pop("event_id", "")).strip(), safe="")
            send_updates = args.pop("sendUpdates", None) or args.pop("send_updates", None)
            tz = str(args.pop("timezone", None) or "").strip() or None
            start_time = args.pop("start_time", None)
            end_time = args.pop("end_time", None)
            if start_time is not None and "start" not in args:
                args["start"] = _calendar_time_obj(str(start_time).strip(), tz)
            if end_time is not None and "end" not in args:
                args["end"] = _calendar_time_obj(str(end_time).strip(), tz)
            if "attendees" in args:
                args["attendees"] = _format_attendees(args["attendees"])
            params = {"sendUpdates": str(send_updates)} if send_updates else None
            return self._req("PATCH", f"{CALENDAR_BASE}/calendars/{cal_id}/events/{eid}", tok, params=params, json=args)

        if slug == "GOOGLECALENDAR_DELETE_EVENT":
            cal_id = urlquote(str(args.get("calendarId") or args.get("calendar_id") or "primary"), safe="")
            eid = urlquote(str(args.get("eventId") or args.get("event_id") or "").strip(), safe="")
            send_updates = args.get("sendUpdates") or args.get("send_updates")
            params = {"sendUpdates": str(send_updates)} if send_updates else None
            return self._req("DELETE", f"{CALENDAR_BASE}/calendars/{cal_id}/events/{eid}", tok, params=params)

        if slug == "GOOGLECALENDAR_FREE_BUSY_QUERY":
            body = dict(args)
            if "timeMin" not in body and "time_min" in body:
                body["timeMin"] = body.pop("time_min")
            if "timeMax" not in body and "time_max" in body:
                body["timeMax"] = body.pop("time_max")
            if body.get("timeMin"):
                body["timeMin"] = _normalize_rfc3339(body["timeMin"])
            if body.get("timeMax"):
                body["timeMax"] = _normalize_rfc3339(body["timeMax"])
            return self._req("POST", f"{CALENDAR_BASE}/freeBusy", tok, json=body)

        raise AppError(f"Unsupported direct Google action: {slug}")

    # --- Google Drive ---------------------------------------------------------------------------

    def _dispatch_drive(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        if slug == "GOOGLEDRIVE_GET_FILE_METADATA":
            fid = str(args.get("fileId") or args.get("file_id") or "").strip()
            fields = str(args.get("fields") or "id,name,mimeType,parents,trashed,webViewLink")
            return self._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"fields": fields})

        if slug in ("GOOGLEDRIVE_FIND_FILE", "GOOGLEDRIVE_LIST_FILES"):
            params: dict[str, Any] = {"pageSize": int(args.get("pageSize") or args.get("page_size") or 50)}
            q_parts: list[str] = ["trashed = false"]
            if args.get("q"):
                q_parts.append(f"({args['q']})")
            if args.get("name"):
                escaped = str(args["name"]).replace("\\", "\\\\").replace("'", "\\'")
                q_parts.append(f"name contains '{escaped}'")
            parent = args.get("folder_id") or args.get("folder_to_upload_to")
            if parent:
                escaped_p = str(parent).replace("'", "")
                q_parts.append(f"'{escaped_p}' in parents")
            params["q"] = " and ".join(q_parts)
            params["fields"] = str(args.get("fields") or "files(id,name,mimeType,parents,webViewLink,modifiedTime)")
            return self._req("GET", f"{DRIVE_BASE}/files", tok, params=params)

        if slug == "GOOGLEDRIVE_CREATE_FOLDER":
            name = str(args.get("name") or "").strip()
            if not name:
                raise AppError("GOOGLEDRIVE_CREATE_FOLDER requires name.")
            body: dict[str, Any] = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
            parent = args.get("parent_id") or args.get("folder_id") or args.get("folder_to_upload_to")
            if parent:
                body["parents"] = [str(parent)]
            return self._req(
                "POST",
                f"{DRIVE_BASE}/files",
                tok,
                params={"fields": "id,name,mimeType,parents,webViewLink"},
                json=body,
            )

        if slug == "GOOGLEDRIVE_DOWNLOAD_FILE":
            fid = str(args.get("fileId") or args.get("file_id") or "").strip()
            if not fid:
                raise AppError("GOOGLEDRIVE_DOWNLOAD_FILE requires fileId.")
            meta = self._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"fields": "id,name,mimeType,size"})
            mime = str(meta.get("mimeType") or "")
            export_mime = str(args.get("exportMimeType") or "") or _WORKSPACE_EXPORT_MIME.get(mime, "")
            if export_mime:
                content = self._req("GET", f"{DRIVE_BASE}/files/{fid}/export", tok, params={"mimeType": export_mime})
            else:
                content = self._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"alt": "media"})
            if isinstance(content, (dict, list)):
                text = json.dumps(content, ensure_ascii=False, indent=2)
                return {"id": fid, "name": meta.get("name", ""), "mimeType": export_mime or mime, "content": text[:200_000]}
            raw_bytes = content.encode("utf-8", errors="replace") if isinstance(content, str) else bytes(content or b"")
            if len(raw_bytes) > 2_000_000:
                raise AppError(f"Drive file {meta.get('name') or fid} is larger than 2 MB ({len(raw_bytes)} bytes).")
            eff_mime = export_mime or mime
            if isinstance(content, str) or eff_mime.startswith("text/") or eff_mime in ("application/json", "application/xml", "text/csv"):
                text = content if isinstance(content, str) else raw_bytes.decode("utf-8", errors="replace")
                return {"id": fid, "name": meta.get("name", ""), "mimeType": eff_mime, "content": text[:200_000]}
            return {
                "id": fid,
                "name": meta.get("name", ""),
                "mimeType": eff_mime,
                "size": len(raw_bytes),
                "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
            }

        if slug in ("GOOGLEDRIVE_UPLOAD_FILE", "GOOGLEDRIVE_RESUMABLE_UPLOAD", "GOOGLEDRIVE_UPDATE_FILE_CONTENT"):
            raw_bytes, name, mime = self._resolve_upload_bytes(args)
            meta_arg = args.get("metadata")
            if isinstance(meta_arg, dict) and meta_arg.get("name"):
                name = str(meta_arg["name"])
            if slug == "GOOGLEDRIVE_UPDATE_FILE_CONTENT":
                fid = str(args.get("fileId") or args.get("file_id") or "").strip()
                if not fid:
                    raise AppError("GOOGLEDRIVE_UPDATE_FILE_CONTENT requires fileId.")
                return self._req(
                    "PATCH",
                    f"{DRIVE_UPLOAD_BASE}/files/{fid}",
                    tok,
                    params={"uploadType": "media", "fields": "id,name,mimeType,parents,webViewLink"},
                    headers={"Content-Type": mime},
                    content=raw_bytes,
                )
            meta: dict[str, Any] = {"name": name}
            parent = args.get("folder_id") or args.get("parent_id") or args.get("folder_to_upload_to")
            if parent:
                meta["parents"] = [str(parent)]
            boundary = "ody_" + secrets.token_hex(8)
            body = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                + json.dumps(meta)
                + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
            ).encode("utf-8") + raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            return self._req(
                "POST",
                f"{DRIVE_UPLOAD_BASE}/files",
                tok,
                params={"uploadType": "multipart", "fields": "id,name,mimeType,parents,webViewLink"},
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                content=body,
            )

        raise AppError(f"Unsupported direct Google action: {slug}")

    # --- Google Sheets --------------------------------------------------------------------------

    def _dispatch_sheets(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        if slug == "GOOGLESHEETS_CREATE_GOOGLE_SHEET1":
            title = str(args.get("title") or "Untitled Spreadsheet").strip()
            return self._req("POST", SHEETS_BASE, tok, json={"properties": {"title": title}})

        sid = str(args.get("spreadsheet_id") or args.get("spreadsheetId") or "").strip()
        if not sid:
            raise AppError(f"{slug} requires spreadsheet_id.")

        if slug == "GOOGLESHEETS_GET_SPREADSHEET_INFO":
            fields = str(args.get("fields") or "spreadsheetId,properties.title,sheets.properties(sheetId,title,index)")
            return self._req("GET", f"{SHEETS_BASE}/{sid}", tok, params={"fields": fields})

        if slug == "GOOGLESHEETS_VALUES_GET":
            rng = str(args.get("range") or args.get("ranges") or "A1:Z100").strip()
            return self._req("GET", f"{SHEETS_BASE}/{sid}/values/{urlquote(rng, safe='!:')}", tok)

        if slug == "GOOGLESHEETS_BATCH_GET":
            raw_ranges = args.get("ranges") or []
            ranges = [str(r) for r in raw_ranges] if isinstance(raw_ranges, (list, tuple)) else [str(raw_ranges)]
            return self._req("GET", f"{SHEETS_BASE}/{sid}/values:batchGet", tok, params=[("ranges", r) for r in ranges])

        if slug == "GOOGLESHEETS_VALUES_UPDATE":
            rng = str(args.get("range") or "").strip()
            if not rng:
                raise AppError("GOOGLESHEETS_VALUES_UPDATE requires range.")
            opt = str(args.get("valueInputOption") or args.get("value_input_option") or "USER_ENTERED")
            return self._req(
                "PUT",
                f"{SHEETS_BASE}/{sid}/values/{urlquote(rng, safe='!:')}",
                tok,
                params={"valueInputOption": opt},
                json={"values": list(args.get("values") or [])},
            )

        if slug == "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND":
            rng = str(args.get("range") or "Sheet1").strip()
            opt = str(args.get("valueInputOption") or args.get("value_input_option") or "USER_ENTERED")
            ins = str(args.get("insertDataOption") or args.get("insert_data_option") or "INSERT_ROWS")
            return self._req(
                "POST",
                f"{SHEETS_BASE}/{sid}/values/{urlquote(rng, safe='!:')}:append",
                tok,
                params={"valueInputOption": opt, "insertDataOption": ins},
                json={"values": list(args.get("values") or [])},
            )

        raise AppError(f"Unsupported direct Google action: {slug}")

    # --- Google Docs ----------------------------------------------------------------------------

    def _dispatch_docs(self, slug: str, args: dict[str, Any], tok: str) -> Any:
        if slug == "GOOGLEDOCS_CREATE_DOCUMENT":
            title = str(args.get("title") or "Untitled Document").strip()
            created = self._req("POST", DOCS_BASE, tok, json={"title": title})
            init_text = str(args.get("text") or "")
            doc_id = str(created.get("documentId") or "").strip()
            if init_text and doc_id:
                self._req(
                    "POST",
                    f"{DOCS_BASE}/{doc_id}:batchUpdate",
                    tok,
                    json={"requests": [{"insertText": {"location": {"index": 1}, "text": init_text}}]},
                )
            return created

        doc_id = str(args.get("document_id") or args.get("documentId") or "").strip()
        if not doc_id:
            raise AppError(f"{slug} requires document_id.")

        if slug == "GOOGLEDOCS_GET_DOCUMENT_BY_ID":
            raw = self._req("GET", f"{DOCS_BASE}/{doc_id}", tok)
            return {
                "documentId": str(raw.get("documentId") or doc_id),
                "title": str(raw.get("title") or ""),
                "revisionId": str(raw.get("revisionId") or ""),
                "text": _extract_google_doc_text(raw),
            }

        if slug in ("GOOGLEDOCS_APPEND_TEXT", "GOOGLEDOCS_INSERT_TEXT"):
            text = str(args.get("text") or "")
            if not text:
                raise AppError(f"{slug} requires non-empty text.")
            if slug == "GOOGLEDOCS_INSERT_TEXT" and args.get("index") is not None:
                idx = max(1, int(args["index"]))
            else:
                doc = self._req("GET", f"{DOCS_BASE}/{doc_id}", tok)
                idx = _doc_end_index(doc)
            return self._req(
                "POST",
                f"{DOCS_BASE}/{doc_id}:batchUpdate",
                tok,
                json={"requests": [{"insertText": {"location": {"index": idx}, "text": text}}]},
            )

        raise AppError(f"Unsupported direct Google action: {slug}")

    def _resolve_upload_bytes(self, args: dict[str, Any]) -> tuple[bytes, str, str]:
        f_upload = args.get("file_to_upload")
        if isinstance(f_upload, dict) and f_upload.get("s3key") in self._staged_bytes:
            return self._staged_bytes.pop(f_upload["s3key"])
        if args.get("data_bytes") is not None:
            raw = bytes(args["data_bytes"])
            name = str(args.get("name") or "file.bin")
            mime = str(args.get("mime") or "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
            return raw, name, mime
        if args.get("path"):
            p = Path(str(args["path"]))
            return p.read_bytes(), p.name, mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        raise AppError("Upload requires staged file bytes or path.")


class HybridAppBackend:
    """Routes core Google slugs directly via `DirectGoogleBackend` when connected, falling back gracefully."""

    def __init__(self, direct: DirectGoogleBackend, fallback: Any = None):
        self._direct = direct
        self._fallback = fallback

    @staticmethod
    def _is_google_slug(slug: str) -> bool:
        return str(slug or "").upper().startswith(_GOOGLE_PREFIXES)

    def execute(self, slug: str, arguments: dict[str, Any], account: str | None = None) -> Any:
        use_direct = self._is_google_slug(slug) and self._direct.is_connected() and (
            account is None or str(account).startswith("g_")
        )
        if use_direct:
            return self._direct.execute(slug, arguments, account)
        if self._fallback is not None:
            return self._fallback.execute(slug, arguments, *([account] if account else []))
        return self._direct.execute(slug, arguments, account)

    def stage(self, slug: str, data: bytes, name: str, mime: str) -> dict[str, str]:
        if self._is_google_slug(slug) and self._direct.is_connected():
            return self._direct.stage(slug, data, name, mime)
        if self._fallback is not None and hasattr(self._fallback, "stage"):
            return self._fallback.stage(slug, data, name, mime)
        return self._direct.stage(slug, data, name, mime)

    def accounts(self, toolkit: str) -> list[dict[str, str]]:
        if toolkit.lower() in _GOOGLE_TOOLKITS and self._direct.is_connected():
            return self._direct.accounts(toolkit)
        if self._fallback is not None and hasattr(self._fallback, "accounts"):
            try:
                return self._fallback.accounts(toolkit)
            except Exception:
                pass
        return []

    def expired(self) -> list[dict[str, str]]:
        if self._fallback is not None and hasattr(self._fallback, "expired"):
            try:
                return self._fallback.expired()
            except Exception:
                pass
        return []

    def connected(self) -> dict[str, bool]:
        base = self._direct.connected()
        if self._fallback is not None and hasattr(self._fallback, "connected"):
            try:
                fb = self._fallback.connected()
                for k, v in fb.items():
                    base[k] = bool(base.get(k) or v)
            except Exception:
                pass
        return base

    def connect_link(self, toolkit: str, alias: str | None = None) -> str:
        if toolkit.lower() in _GOOGLE_TOOLKITS and self._direct.configured:
            return self._direct.connect_link(toolkit, alias=alias)
        if self._fallback is not None and hasattr(self._fallback, "connect_link"):
            return self._fallback.connect_link(toolkit, **({"alias": alias} if alias else {}))
        return self._direct.connect_link(toolkit, alias=alias)

    def find(self, task: str) -> dict[str, Any]:
        native = self._direct.find(task)
        if self._fallback is None or not hasattr(self._fallback, "find"):
            return native
        if self._direct.is_connected() and native.get("results"):
            # Include fallback results for non-Google apps while prioritizing native Google tools first.
            try:
                fb = self._fallback.find(task) or {}
            except Exception:
                return native
            merged_schemas = dict(fb.get("tool_schemas") or {})
            merged_schemas.update(native.get("tool_schemas") or {})
            merged_results = list(native.get("results") or []) + list(fb.get("results") or [])
            merged_statuses = list(native.get("toolkit_connection_statuses") or []) + [
                s for s in (fb.get("toolkit_connection_statuses") or [])
                if str((s or {}).get("toolkit") or "").lower() not in _GOOGLE_TOOLKITS
            ]
            return {
                "results": merged_results,
                "tool_schemas": merged_schemas,
                "toolkit_connection_statuses": merged_statuses,
            }
        return self._fallback.find(task)

    def schemas(self, slugs: list[str]) -> dict[str, Any]:
        out = self._direct.schemas(slugs)
        missing = [s for s in (slugs or ()) if str(s).strip().upper() not in out]
        if missing and self._fallback is not None and hasattr(self._fallback, "schemas"):
            out.update(self._fallback.schemas(missing))
        return out

    def labels(self, slugs: list[str]) -> dict[str, list[str]]:
        out = self._direct.labels(slugs)
        missing = [s for s in (slugs or ()) if str(s).strip().upper() not in out]
        if missing and self._fallback is not None and hasattr(self._fallback, "labels"):
            out.update(self._fallback.labels(missing))
        return out

    def lookup(self, name: str) -> list[tuple[str, str, bool]]:
        out = self._direct.lookup(name)
        seen = {s.lower() for s, _, _ in out}
        if self._fallback is not None and hasattr(self._fallback, "lookup"):
            for item in self._fallback.lookup(name):
                if str(item[0]).lower() not in seen:
                    out.append(item)
        return out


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
        """Run one poll cycle across connected Google accounts. Returns count of emitted events."""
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
