"""DirectGoogleBackend (OAuth2 + REST + AnyApp catalog) and HybridAppBackend."""
from __future__ import annotations

import html
import re
import secrets
import time
from typing import Any, Callable
from urllib.parse import urlencode

from ...apps import AppError
from ...journal import Journal
from ..db import UnifiedDB
from .calendar import dispatch_calendar
from .catalog import (
    DEFAULT_SCOPES,
    GMAIL_BASE,
    GOOGLE_AUTH_URL,
    GOOGLE_NATIVE_CATALOG,
    GOOGLE_SCHEMA_SQL,
    GOOGLE_TOKEN_URL,
    _GOOGLE_PREFIXES,
    _GOOGLE_TOOLKITS,
    _STATE_TTL_S,
    _TOOLKIT_DISPLAY_NAMES,
)
from .gmail import dispatch_gmail
from .workspace import dispatch_docs, dispatch_drive, dispatch_sheets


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
        return []

    def connected(self) -> dict[str, bool]:
        ok = self.is_connected()
        return {kit: ok for kit in ("gmail", "googlecalendar", "googledrive", "googlesheets", "googledocs")}

    def disconnect(self, account: str = "") -> int:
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
        key = "direct_" + secrets.token_hex(6)
        self._staged_bytes[key] = (data, name, mime)
        return {"name": name, "mimetype": mime, "s3key": key}

    def find(self, task: str) -> dict[str, Any]:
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
            tool_schemas[slug] = {"description": spec["description"], "input_schema": spec["input_schema"]}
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
            return dispatch_gmail(self, slug, args, tok)
        if slug.startswith("GOOGLECALENDAR_"):
            return dispatch_calendar(self, slug, args, tok)
        if slug.startswith("GOOGLEDRIVE_"):
            return dispatch_drive(self, slug, args, tok)
        if slug.startswith("GOOGLESHEETS_"):
            return dispatch_sheets(self, slug, args, tok)
        if slug.startswith("GOOGLEDOCS_"):
            return dispatch_docs(self, slug, args, tok)
        raise AppError(f"Unsupported direct Google action: {slug}")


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
