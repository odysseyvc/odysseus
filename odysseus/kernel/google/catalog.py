"""Google Workspace native catalog, constants, SQLite schema, and payload normalization helpers."""
from __future__ import annotations

import base64
import html
import re
from typing import Any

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
