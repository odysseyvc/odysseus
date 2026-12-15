"""Native Google OAuth2 + Workspace connectors (Gmail, Calendar, Drive, Sheets, Docs, Triggers)."""
from __future__ import annotations

from .backend import DirectGoogleBackend, HybridAppBackend
from .calendar import dispatch_calendar
from .catalog import (
    CALENDAR_BASE,
    DEFAULT_SCOPES,
    DOCS_BASE,
    DRIVE_BASE,
    DRIVE_UPLOAD_BASE,
    GMAIL_BASE,
    GOOGLE_AUTH_URL,
    GOOGLE_NATIVE_CATALOG,
    GOOGLE_SCHEMA_SQL,
    GOOGLE_TOKEN_URL,
    SHEETS_BASE,
    _GOOGLE_PREFIXES,
    _GOOGLE_TOOLKITS,
    _STATE_TTL_S,
    _TOOLKIT_DISPLAY_NAMES,
    _WORKSPACE_EXPORT_MIME,
    _b64url_decode,
    _calendar_time_obj,
    _doc_end_index,
    _entry,
    _extract_gmail_body_and_attachments,
    _extract_google_doc_text,
    _format_attendees,
    _join_addrs,
    _normalize_gmail_message,
    _normalize_rfc3339,
)
from .gmail import dispatch_gmail, populate_reply_headers, send_or_draft_gmail
from .triggers import DirectGoogleTriggers
from .workspace import dispatch_docs, dispatch_drive, dispatch_sheets, resolve_upload_bytes

__all__ = [
    "CALENDAR_BASE",
    "DEFAULT_SCOPES",
    "DOCS_BASE",
    "DRIVE_BASE",
    "DRIVE_UPLOAD_BASE",
    "DirectGoogleBackend",
    "DirectGoogleTriggers",
    "GMAIL_BASE",
    "GOOGLE_AUTH_URL",
    "GOOGLE_NATIVE_CATALOG",
    "GOOGLE_SCHEMA_SQL",
    "GOOGLE_TOKEN_URL",
    "HybridAppBackend",
    "SHEETS_BASE",
    "dispatch_calendar",
    "dispatch_docs",
    "dispatch_drive",
    "dispatch_gmail",
    "dispatch_sheets",
    "populate_reply_headers",
    "resolve_upload_bytes",
    "send_or_draft_gmail",
]
