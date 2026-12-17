"""Tier-2 Code Mode Typed Workspace SDK & Read-Only Loopback IPC Bridge.

Allows scripts inside `UserWorkspace` (`files/odysseus_sdk.py`) to query and batch-filter
large payloads (mail headers/snippets, calendar events, hybrid memories, workspace files)
over an authenticated, strictly read-only loopback bridge without stuffing hundreds of
tool schemas or raw megabytes into the LLM context window.

Every mail/calendar read through the bridge automatically marks `Taint` provenance.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hmac
import json
from pathlib import Path
import secrets
from typing import Any

from ..journal import Journal
from ..storage import atomic_write_text

READ_ONLY_ACTIONS = frozenset({"mail_search", "mail_thread", "calendar_list", "memory_search", "workspace_ls"})

_SDK_TEMPLATE = '''"""Auto-generated read-only Tier-2 Code Mode SDK for Odysseus UserWorkspace."""
from __future__ import annotations

import json
import urllib.request
from typing import Any

_BRIDGE_URL = {bridge_url!r}
_TOKEN = {token!r}


def _call(action: str, payload: dict[str, Any] | None = None) -> Any:
    req = urllib.request.Request(
        f"{{_BRIDGE_URL}}/sdk/{{action}}",
        data=json.dumps(payload or {{}}).encode("utf-8"),
        headers={{
            "Content-Type": "application/json",
            "X-Odysseus-SDK-Token": _TOKEN,
        }},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def mail_search(query: str, limit: int = 20) -> list[dict[str, Any]]:
    return _call("mail_search", {{"query": query, "limit": limit}}).get("items", [])


def mail_thread(thread_id: str) -> list[dict[str, Any]]:
    return _call("mail_thread", {{"thread_id": thread_id}}).get("items", [])


def calendar_list(days: int = 7) -> list[dict[str, Any]]:
    return _call("calendar_list", {{"days": days}}).get("items", [])


def memory_search(query: str, limit: int = 8) -> list[dict[str, Any]]:
    return _call("memory_search", {{"query": query, "limit": limit}}).get("items", [])


def workspace_files(subdir: str = "") -> list[dict[str, Any]]:
    return _call("workspace_ls", {{"subdir": subdir}}).get("items", [])
'''


def write_sdk_client(workspace_root: Path, bridge_url: str, token: str) -> Path:
    """Write the zero-dependency typed read-only `odysseus_sdk.py` helper inside `<workspace>/files/`."""
    dest = Path(workspace_root).resolve() / "files" / "odysseus_sdk.py"
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dest, _SDK_TEMPLATE.format(bridge_url=str(bridge_url).rstrip("/"), token=str(token)))
    return dest


class CodeModeBridge:
    """Strictly read-only loopback IPC bridge backing Tier-2 Code Mode workspace scripts."""

    def __init__(
        self,
        journal: Journal,
        *,
        apps: Any = None,
        db: Any = None,
        tenant_id: str = "1",
        workspace: Any = None,
        taint: Any = None,
        token: str = "",
    ):
        self._journal = journal
        self._apps = apps
        self._db = db
        self._tid = str(tenant_id)
        self._workspace = workspace
        self._taint = taint
        self.token = (token or secrets.token_urlsafe(24)).strip()
        self._server: Any = None
        self.url: str = ""

    def _authorized(self, given: str) -> bool:
        return bool(self.token and given and hmac.compare_digest(given.strip(), self.token))

    async def handle_sdk_call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in READ_ONLY_ACTIONS:
            raise PermissionError(f"Code Mode SDK allows only read-only actions ({sorted(READ_ONLY_ACTIONS)}); got {action!r}.")
        args = payload if isinstance(payload, dict) else {}

        if act == "workspace_ls":
            items = self._workspace.list_files(subdir=str(args.get("subdir") or "")) if self._workspace is not None else []
            return {"ok": True, "items": items}

        if act == "memory_search":
            if self._db is None:
                return {"ok": True, "items": []}
            hits = self._db.search_memory_filtered(
                self._tid,
                str(args.get("query") or ""),
                status="active",
                limit=max(1, min(30, int(args.get("limit") or 8))),
            )
            return {"ok": True, "items": hits}

        if act == "mail_search":
            if self._apps is None:
                return {"ok": True, "items": []}
            lim = max(1, min(50, int(args.get("limit") or 20)))
            q = str(args.get("query") or "")
            if hasattr(self._apps, "messages_for_code"):
                items = await self._apps.messages_for_code(q, limit=lim, verbose=True)
            elif hasattr(self._apps, "messages"):
                items = await self._apps.messages(q, limit=lim)
            else:
                items = []
            if self._taint is not None and items:
                self._taint.saw("code_mode mail_search")
                self._taint.add(json.dumps(items, ensure_ascii=False, default=str)[:4000], "code_mode mail")
            self._journal.write("code_mode", action="mail_search", count=len(items))
            return {"ok": True, "items": items}

        if act == "mail_thread":
            if self._apps is None:
                return {"ok": True, "items": []}
            tid = str(args.get("thread_id") or "").strip()
            if not tid:
                return {"ok": True, "items": []}
            if hasattr(self._apps, "_fetch_thread"):
                items = await self._apps._fetch_thread(tid)
            elif hasattr(self._apps, "read_thread"):
                items = await self._apps.read_thread(tid)
            else:
                items = []
            if self._taint is not None and items:
                self._taint.saw("code_mode mail_thread")
                self._taint.add(json.dumps(items, ensure_ascii=False, default=str)[:4000], "code_mode mail")
            self._journal.write("code_mode", action="mail_thread", count=len(items))
            return {"ok": True, "items": items}

        if act == "calendar_list":
            if self._apps is None:
                return {"ok": True, "items": []}
            days = max(1, min(30, int(args.get("days") or 7)))
            if hasattr(self._apps, "events_between"):
                now_dt = datetime.now()
                items = await self._apps.events_between(now_dt, now_dt + timedelta(days=days))
            elif hasattr(self._apps, "events"):
                items = await self._apps.events(days=days)
            else:
                items = []
            if self._taint is not None and items:
                self._taint.saw("code_mode calendar_list")
                self._taint.add(json.dumps(items, ensure_ascii=False, default=str)[:4000], "code_mode calendar")
            self._journal.write("code_mode", action="calendar_list", count=len(items))
            return {"ok": True, "items": items}

        return {"ok": False, "items": []}

    async def stage_mail_batch(
        self,
        query: str,
        *,
        limit: int = 30,
        filename: str = "mail_batch.json",
        include_full_threads: bool = True,
    ) -> dict[str, Any]:
        """Fetch matching full mail records (and full multi-reply threads when available) into workspace `files/` + Shelf."""
        q = str(query or "").strip()
        lim = max(1, min(50, int(limit or 30)))
        if self._apps is None:
            return {"ok": False, "error": "Mail app backend is not connected.", "count": 0}
        if hasattr(self._apps, "messages_for_code"):
            items = await self._apps.messages_for_code(q, limit=lim, verbose=True)
        elif hasattr(self._apps, "messages"):
            items = await self._apps.messages(q, limit=lim)
        else:
            items = []

        threads_expanded = 0
        if include_full_threads and items and hasattr(self._apps, "_fetch_thread"):
            unique_tids = list(dict.fromkeys(
                str(m.get("threadId") or "").strip()
                for m in items if isinstance(m, dict) and str(m.get("threadId") or "").strip()
            ))[:25]
            if unique_tids:
                fetched = await asyncio.gather(*(self._apps._fetch_thread(tid) for tid in unique_tids), return_exceptions=True)
                by_msg_id: dict[str, dict[str, Any]] = {}
                for tid_msgs in fetched:
                    if not isinstance(tid_msgs, list):
                        continue
                    threads_expanded += 1
                    for tm in tid_msgs:
                        if isinstance(tm, dict):
                            mid = str(tm.get("messageId") or tm.get("id") or "")
                            if mid:
                                by_msg_id[mid] = tm
                if by_msg_id:
                    seen_ids: set[str] = set()
                    merged: list[dict[str, Any]] = []
                    for m in items:
                        if isinstance(m, dict):
                            mid = str(m.get("messageId") or m.get("id") or "")
                            if mid:
                                seen_ids.add(mid)
                            merged.append(m)
                    for mid, tm in by_msg_id.items():
                        if mid not in seen_ids:
                            seen_ids.add(mid)
                            merged.append(tm)
                    items = merged

        raw_name = Path(str(filename or "mail_batch.json").replace("\\", "/")).name or "mail_batch.json"
        if not raw_name.endswith(".json"):
            raw_name = raw_name + ".json"
        payload_bytes = json.dumps(items, ensure_ascii=False, indent=2, default=str).encode("utf-8")

        ws_rel = f"files/{raw_name}"
        if self._workspace is not None:
            self._workspace.write_file(ws_rel, payload_bytes)
        shelf_id = ""
        shelf = getattr(self._workspace, "_shelf", None) if self._workspace is not None else None
        if shelf is not None:
            try:
                entry = shelf.add(payload_bytes, raw_name, "application/json", len(payload_bytes), source="code_mode_mail", origin=q[:80])
                if entry and entry.get("id"):
                    shelf_id = str(entry["id"])
            except Exception:
                pass
        if self._taint is not None and items:
            self._taint.saw("code_mode stage_mail_batch")
            self._taint.add(payload_bytes.decode("utf-8", errors="replace")[:4000], "code_mode mail")
        self._journal.write("code_mode", action="stage_mail_batch", count=len(items), bytes=len(payload_bytes), threads_expanded=threads_expanded)
        senders = list(dict.fromkeys(
            str(m.get("sender") or m.get("from") or "").strip()[:60]
            for m in items[:15] if isinstance(m, dict) and (m.get("sender") or m.get("from"))
        ))[:6]
        return {
            "ok": True,
            "count": len(items),
            "threads_expanded": threads_expanded,
            "bytes": len(payload_bytes),
            "workspace_path": ws_rel,
            "shelf_id": shelf_id,
            "senders": senders,
        }

    async def start_loopback(self, host: str = "127.0.0.1", port: int = 0) -> str:
        from aiohttp import web

        app = web.Application()

        async def _route(request: web.Request) -> web.Response:
            if not self._authorized(str(request.headers.get("X-Odysseus-SDK-Token") or "")):
                return web.json_response({"error": "unauthorized"}, status=401)
            action = str(request.match_info.get("action") or "")
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                res = await self.handle_sdk_call(action, body)
            except PermissionError as e:
                return web.json_response({"error": str(e)}, status=403)
            except Exception as e:
                return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)
            return web.json_response(res)

        app.router.add_post("/sdk/{action}", _route)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        sock_port = site._server.sockets[0].getsockname()[1]
        self._server = runner
        self.url = f"http://{host}:{sock_port}"
        if self._workspace is not None:
            write_sdk_client(self._workspace.root, self.url, self.token)
        return self.url

    async def close(self) -> None:
        if self._server is not None:
            await self._server.cleanup()
            self._server = None
