"""Direct Google OAuth2 Backend (Gmail + Calendar + Drive) — De-Vendored Core Integration.

Replaces Composio for core Google workspaces with direct, low-latency REST calls backed by
per-tenant OAuth2 tokens stored in `UnifiedDB` (`0o600` SQLite-WAL):
  * Zero middleman processor on the user's private emails & calendar
  * Multi-account aware (`accounts(toolkit)`, `alias`) matching `Apps` & `DriveFiles`
  * One-time CSRF `state` validation on `/callback/google`
  * Automatic OAuth2 token refresh before expiry
  * Real in-place binary Drive overwrites (`GOOGLEDRIVE_UPDATE_FILE_CONTENT`) & multipart uploads,
    fixing the limitation where third-party connectors refused binary Excel/PDF replacements.

`HybridAppBackend(direct, fallback)` routes `GMAIL_*`, `GOOGLECALENDAR_*`, and `GOOGLEDRIVE_*`
directly to Google when connected, while keeping Composio optional as fallback or for long-tail apps.
"""
from __future__ import annotations

import base64
import html
import json
import mimetypes
import secrets
import time
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from ..apps import AppError
from ..journal import Journal
from .db import UnifiedDB

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
DRIVE_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"

DEFAULT_SCOPES = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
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
_GOOGLE_PREFIXES = ("GMAIL_", "GOOGLECALENDAR_", "GOOGLEDRIVE_")
_GOOGLE_TOOLKITS = frozenset({"gmail", "googlecalendar", "googledrive"})


def _b64url_decode(raw: str) -> bytes:
    if not raw:
        return b""
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + pad)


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
        import re
        raw_html = "\n".join(html_parts)
        text = re.sub(r"<[^>]+>", " ", raw_html)
        text = " ".join(html.unescape(text).split())
    return text, attachments


def _normalize_gmail_message(msg: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    payload = msg.get("payload") or {}
    headers = {
        str(h.get("name") or "").lower(): str(h.get("value") or "")
        for h in (payload.get("headers") or [])
        if isinstance(h, dict)
    }
    body_text, attachments = ("", [])
    if full:
        body_text, attachments = _extract_gmail_body_and_attachments(payload)
    out: dict[str, Any] = {
        "messageId": msg.get("id", ""),
        "threadId": msg.get("threadId", ""),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "internalDate": msg.get("internalDate", ""),
        "labelIds": msg.get("labelIds") or [],
        "snippet": msg.get("snippet", ""),
        "messageText": body_text or msg.get("snippet", ""),
    }
    if attachments:
        out["attachmentList"] = attachments
    return out


class DirectGoogleBackend:
    """Direct Google OAuth2 + REST implementation of Odysseus's `AppBackend` contract."""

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
        return {"gmail": ok, "googlecalendar": ok, "googledrive": ok}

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
                    "SELECT * FROM google_tokens WHERE tenant_id = ? AND (id = ? OR lower(account_label) = lower(?)) LIMIT 1",
                    (self._tid, account, account),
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
        # --- Gmail --------------------------------------------------------------------------------
        if slug == "GMAIL_GET_PROFILE":
            return self._req("GET", f"{GMAIL_BASE}/profile", tok)

        if slug == "GMAIL_FETCH_EMAILS":
            params: dict[str, Any] = {"maxResults": int(args.get("max_results") or 20)}
            if args.get("query"):
                params["q"] = str(args["query"])
            if args.get("page_token"):
                params["pageToken"] = str(args["page_token"])
            listing = self._req("GET", f"{GMAIL_BASE}/messages", tok, params=params)
            msgs: list[dict[str, Any]] = []
            want_full = bool(args.get("verbose"))
            for item in (listing.get("messages") or [])[:40]:
                mid = str(item.get("id") or "")
                if not mid:
                    continue
                raw = self._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": "full" if want_full else "metadata"})
                msgs.append(_normalize_gmail_message(raw, full=want_full))
            return {"messages": msgs, "nextPageToken": listing.get("nextPageToken", "")}

        if slug == "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID":
            mid = str(args.get("message_id") or "").strip()
            raw = self._req("GET", f"{GMAIL_BASE}/messages/{mid}", tok, params={"format": str(args.get("format") or "full")})
            return _normalize_gmail_message(raw, full=True)

        if slug in ("GMAIL_SEND_EMAIL", "GMAIL_REPLY_TO_THREAD", "GMAIL_CREATE_EMAIL_DRAFT"):
            msg = EmailMessage()
            to_addr = args.get("recipient_email") or args.get("to") or ""
            if isinstance(to_addr, list):
                to_addr = ", ".join(str(x) for x in to_addr)
            if to_addr:
                msg["To"] = str(to_addr)
            if args.get("cc"):
                cc = args["cc"]
                msg["Cc"] = ", ".join(cc) if isinstance(cc, list) else str(cc)
            if args.get("subject"):
                msg["Subject"] = str(args["subject"])
            body = str(args.get("body") or args.get("message_body") or "")
            if args.get("is_html"):
                msg.set_content(body, subtype="html")
            else:
                msg.set_content(body)
            raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
            payload: dict[str, Any] = {"raw": raw_b64}
            if args.get("thread_id"):
                payload["threadId"] = str(args["thread_id"])
            if slug == "GMAIL_CREATE_EMAIL_DRAFT":
                return self._req("POST", f"{GMAIL_BASE}/drafts", tok, json={"message": payload})
            return self._req("POST", f"{GMAIL_BASE}/messages/send", tok, json=payload)

        if slug == "GMAIL_MODIFY_MESSAGE_LABELS":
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

        # --- Google Calendar ----------------------------------------------------------------------
        if slug == "GOOGLECALENDAR_EVENTS_LIST":
            cal_id = str(args.get("calendarId") or "primary")
            params = {
                k: args[k]
                for k in ("timeMin", "timeMax", "singleEvents", "orderBy", "maxResults", "q")
                if k in args and args[k] is not None
            }
            if "singleEvents" in params and isinstance(params["singleEvents"], bool):
                params["singleEvents"] = "true" if params["singleEvents"] else "false"
            return self._req("GET", f"{CALENDAR_BASE}/calendars/{cal_id}/events", tok, params=params)

        if slug == "GOOGLECALENDAR_CREATE_EVENT":
            cal_id = str(args.pop("calendarId", None) or "primary")
            return self._req("POST", f"{CALENDAR_BASE}/calendars/{cal_id}/events", tok, json=args)

        if slug == "GOOGLECALENDAR_PATCH_EVENT":
            cal_id = str(args.pop("calendarId", None) or "primary")
            eid = str(args.pop("eventId", None) or args.pop("event_id", "")).strip()
            return self._req("PATCH", f"{CALENDAR_BASE}/calendars/{cal_id}/events/{eid}", tok, json=args)

        if slug == "GOOGLECALENDAR_DELETE_EVENT":
            cal_id = str(args.get("calendarId") or "primary")
            eid = str(args.get("eventId") or args.get("event_id") or "").strip()
            return self._req("DELETE", f"{CALENDAR_BASE}/calendars/{cal_id}/events/{eid}", tok)

        if slug == "GOOGLECALENDAR_FREE_BUSY_QUERY":
            return self._req("POST", f"{CALENDAR_BASE}/freeBusy", tok, json=args)

        # --- Google Drive -------------------------------------------------------------------------
        if slug == "GOOGLEDRIVE_GET_FILE_METADATA":
            fid = str(args.get("fileId") or args.get("file_id") or "").strip()
            fields = str(args.get("fields") or "id,name,mimeType,parents,trashed,webViewLink")
            return self._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"fields": fields})

        if slug == "GOOGLEDRIVE_FIND_FILE":
            params: dict[str, Any] = {"pageSize": int(args.get("pageSize") or 50)}
            q_parts: list[str] = ["trashed = false"]
            if args.get("q"):
                q_parts.append(f"({args['q']})")
            if args.get("folder_id"):
                q_parts.append(f"'{args['folder_id']}' in parents")
            params["q"] = " and ".join(q_parts)
            params["fields"] = str(args.get("fields") or "files(id,name,mimeType,webViewLink,modifiedTime)")
            return self._req("GET", f"{DRIVE_BASE}/files", tok, params=params)

        if slug in ("GOOGLEDRIVE_UPLOAD_FILE", "GOOGLEDRIVE_RESUMABLE_UPLOAD", "GOOGLEDRIVE_UPDATE_FILE_CONTENT"):
            raw_bytes, name, mime = self._resolve_upload_bytes(args)
            if slug == "GOOGLEDRIVE_UPDATE_FILE_CONTENT":
                fid = str(args.get("fileId") or args.get("file_id") or "").strip()
                if not fid:
                    raise AppError("GOOGLEDRIVE_UPDATE_FILE_CONTENT requires fileId.")
                return self._req(
                    "PATCH",
                    f"{DRIVE_UPLOAD_BASE}/files/{fid}",
                    tok,
                    params={"uploadType": "media", "fields": "id,name,mimeType,webViewLink"},
                    headers={"Content-Type": mime},
                    content=raw_bytes,
                )
            meta: dict[str, Any] = {"name": name}
            parent = args.get("folder_id") or args.get("parent_id")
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
                params={"uploadType": "multipart", "fields": "id,name,mimeType,webViewLink"},
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                content=body,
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
        s = str(slug or "").upper()
        return s.startswith(_GOOGLE_PREFIXES)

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
        out: list[dict[str, str]] = []
        if toolkit.lower() in _GOOGLE_TOOLKITS and self._direct.is_connected():
            out.extend(self._direct.accounts(toolkit))
        if self._fallback is not None and hasattr(self._fallback, "accounts"):
            try:
                out.extend(self._fallback.accounts(toolkit))
            except Exception:
                pass
        return out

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
        if self._fallback is not None and hasattr(self._fallback, "find"):
            return self._fallback.find(task)
        return {"results": []}

    def schemas(self, slugs: list[str]) -> dict[str, Any]:
        if self._fallback is not None and hasattr(self._fallback, "schemas"):
            return self._fallback.schemas(slugs)
        return {}

    def labels(self, slugs: list[str]) -> dict[str, list[str]]:
        if self._fallback is not None and hasattr(self._fallback, "labels"):
            return self._fallback.labels(slugs)
        return {}

    def lookup(self, name: str) -> list[tuple[str, str, bool]]:
        if self._fallback is not None and hasattr(self._fallback, "lookup"):
            return self._fallback.lookup(name)
        return [("gmail", "Gmail (Direct)", self._direct.is_connected())]
