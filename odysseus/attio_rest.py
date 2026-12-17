"""Direct Attio REST v2 Backend & Hybrid (REST-first with MCP fallback) Adapter.

Replaces slow MCP session negotiation and opaque `-32603` proxy hops on standard CRM
reads/writes when a REST-scoped token or `ATTIO_API_KEY` is present, while seamlessly
falling back to `McpBackend` whenever an OAuth token is MCP-only or a specialized MCP
tool (e.g. `semantic-search-*`, `run-basic-report`) is requested.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from .apps import AppError
from .kernel.http_pool import get_shared_http_client

ATTIO_API_BASE = "https://api.attio.com/v2"


class RestScopeUnsupported(Exception):
    """Raised when the token lacks Attio REST scopes (401/403) or endpoint is unavailable."""


def _scalar_to_text(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    if (
        not s
        or s in ("null", "true", "false")
        or any(ch in s for ch in ('"', "\n", "\r", ":", "{", "}", "[", "]", ","))
        or s[0].isspace()
        or s[-1].isspace()
    ):
        return json.dumps(s, ensure_ascii=False)
    return s


def to_attio_text(obj: Any, indent: int = 0) -> str:
    """Format JSON/Python structures into Attio's compact indented text shape for `attio_layout.parse`."""
    pad = " " * indent
    lines: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, list):
                lines.append(f"{pad}{k}[{len(v)}]:")
                for item in v:
                    if isinstance(item, dict) and item:
                        first_done = False
                        for ik, iv in item.items():
                            prefix = f"{pad}  - " if not first_done else f"{pad}    "
                            first_done = True
                            if isinstance(iv, (dict, list)):
                                if isinstance(iv, list):
                                    lines.append(f"{prefix}{ik}[{len(iv)}]:")
                                    sub = to_attio_text({"_": iv}, indent + 4).splitlines()[1:]
                                    lines.extend(sub)
                                else:
                                    lines.append(f"{prefix}{ik}:")
                                    lines.append(to_attio_text(iv, indent + 6))
                            else:
                                lines.append(f"{prefix}{ik}: {_scalar_to_text(iv)}")
                    elif isinstance(item, dict):
                        lines.append(f"{pad}  - {{}}")
                    else:
                        lines.append(f"{pad}  - {_scalar_to_text(item)}")
            elif isinstance(v, dict):
                lines.append(f"{pad}{k}:")
                sub = to_attio_text(v, indent + 2)
                if sub:
                    lines.append(sub)
            else:
                lines.append(f"{pad}{k}: {_scalar_to_text(v)}")
    elif isinstance(obj, list):
        return to_attio_text({"items": obj}, indent=indent)
    else:
        return f"{pad}{_scalar_to_text(obj)}"
    return "\n".join(line for line in lines if line != "")


_READ_LABELS = {"read_only_hint": True, "destructive_hint": False, "open_world_hint": False}
_ADD_LABELS = {"read_only_hint": False, "destructive_hint": False, "open_world_hint": False}

REST_TOOL_CATALOG: tuple[dict[str, Any], ...] = (
    {"name": "whoami", "title": "Who am I", "labels": _READ_LABELS, "description": "Get workspace and signed-in member identity.", "inputs": {"type": "object", "properties": {}}},
    {"name": "list-objects", "title": "List objects", "labels": _READ_LABELS, "description": "List Attio workspace objects.", "inputs": {"type": "object", "properties": {}}},
    {"name": "list-lists", "title": "List lists", "labels": _READ_LABELS, "description": "List Attio workspace lists/pipelines.", "inputs": {"type": "object", "properties": {}}},
    {"name": "list-workspace-members", "title": "List workspace members", "labels": _READ_LABELS, "description": "List members in the Attio workspace.", "inputs": {"type": "object", "properties": {}}},
    {"name": "list-attribute-definitions", "title": "List attributes", "labels": _READ_LABELS, "description": "List attribute definitions for an object.", "inputs": {"type": "object", "properties": {"object": {"type": "string"}, "limit": {"type": "integer"}, "offset": {"type": "integer"}}, "required": ["object"]}},
    {"name": "list-list-attribute-definitions", "title": "List list attributes", "labels": _READ_LABELS, "description": "List attribute definitions for a list.", "inputs": {"type": "object", "properties": {"list": {"type": "string"}}, "required": ["list"]}},
    {"name": "search-records", "title": "Search records", "labels": _READ_LABELS, "description": "Search companies, people, or deals in Attio.", "inputs": {"type": "object", "properties": {"object": {"type": "string"}, "query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "list-records", "title": "List records", "labels": _READ_LABELS, "description": "List/query records for an Attio object with pagination.", "inputs": {"type": "object", "properties": {"object": {"type": "string"}, "limit": {"type": "integer"}, "offset": {"type": "integer"}}, "required": ["object"]}},
    {"name": "get-record", "title": "Get record", "labels": _READ_LABELS, "description": "Get a single record by object and record_id.", "inputs": {"type": "object", "properties": {"object": {"type": "string"}, "record_id": {"type": "string"}}, "required": ["object", "record_id"]}},
    {"name": "create-record", "title": "Create record", "labels": _ADD_LABELS, "description": "Create a new company, person, or deal record.", "inputs": {"type": "object", "properties": {"object": {"type": "string"}, "values": {"type": "object"}}, "required": ["object", "values"]}},
    {"name": "update-record", "title": "Update record", "labels": {"read_only_hint": False, "destructive_hint": True}, "description": "Update fields on an existing record.", "inputs": {"type": "object", "properties": {"object": {"type": "string"}, "record_id": {"type": "string"}, "values": {"type": "object"}}, "required": ["object", "record_id", "values"]}},
    {"name": "create-note", "title": "Create note", "labels": _ADD_LABELS, "description": "Attach a note to an existing record.", "inputs": {"type": "object", "properties": {"parent_object": {"type": "string"}, "parent_record_id": {"type": "string"}, "title": {"type": "string"}, "content": {"type": "string"}}, "required": ["parent_object", "parent_record_id", "title", "content"]}},
    {"name": "get-note-body", "title": "Get note body", "labels": _READ_LABELS, "description": "Read the full body of a note by note_id.", "inputs": {"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]}},
    {"name": "search-notes-by-metadata", "title": "Search notes", "labels": _READ_LABELS, "description": "List/search notes on a parent object or record.", "inputs": {"type": "object", "properties": {"parent_object": {"type": "string"}, "parent_record_id": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "create-task", "title": "Create task", "labels": _ADD_LABELS, "description": "Create a follow-up task in Attio.", "inputs": {"type": "object", "properties": {"content": {"type": "string"}, "deadline_at": {"type": "string"}, "linked_records": {"type": "array"}}, "required": ["content"]}},
    {"name": "list-tasks", "title": "List tasks", "labels": _READ_LABELS, "description": "List tasks in Attio.", "inputs": {"type": "object", "properties": {"limit": {"type": "integer"}}}},
)

SUPPORTED_REST_TOOLS = frozenset(row["name"] for row in REST_TOOL_CATALOG)


class DirectRestAttioBackend:
    """Direct HTTP/2 Attio REST v2 backend using `ATTIO_API_KEY` or `FileTokens` OAuth bearer token."""

    def __init__(
        self,
        *,
        tokens: Any = None,
        api_key: str = "",
        base_url: str = ATTIO_API_BASE,
        http_client: httpx.AsyncClient | None = None,
    ):
        self._tokens = tokens
        self._api_key = (api_key or "").strip()
        self._base = base_url.rstrip("/")
        self._injected_http = http_client
        self.opened = 0
        self.waited = 0

    def has_credentials(self) -> bool:
        return bool(self._api_key or (self._tokens is not None and self._tokens.signed_in()))

    async def _bearer(self) -> str:
        if self._api_key:
            return self._api_key
        if self._tokens is None:
            raise RestScopeUnsupported("No Attio API key or OAuth tokens configured.")
        from .attio import ATTIO_URL, renew_if_due
        await renew_if_due(self._tokens, ATTIO_URL)
        tok = await self._tokens.get_tokens()
        access = str(getattr(tok, "access_token", "") or "").strip() if tok is not None else ""
        if not access:
            raise RestScopeUnsupported("No Attio access token available.")
        return access

    async def _req(self, method: str, path: str, *, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> dict[str, Any]:
        token = await self._bearer()
        client = self._injected_http or get_shared_http_client()
        url = self._base + path
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        for wait_s in (1.0, 3.0, None):
            resp = await client.request(method, url, params=params, json=body, headers=headers, timeout=25.0)
            if resp.status_code in (401, 403):
                raise RestScopeUnsupported(f"Attio REST returned {resp.status_code}")
            if resp.status_code == 429 and wait_s is not None:
                self.waited += 1
                await asyncio.sleep(wait_s)
                continue
            if resp.status_code >= 400:
                detail = ""
                try:
                    detail = str((resp.json() or {}).get("message") or resp.text or "")[:240]
                except Exception:
                    detail = (resp.text or "")[:240]
                if resp.status_code == 404 and path.startswith(("/self", "/objects/records/search")):
                    raise RestScopeUnsupported(f"Attio REST endpoint unavailable ({resp.status_code})")
                raise AppError(f"Attio refused {method} {path} ({resp.status_code}): {detail}".strip())
            self.opened = max(self.opened, 1)
            return resp.json() if resp.content else {}
        raise AppError("Attio REST rate limit exceeded.")

    async def list_tools(self) -> list[dict[str, Any]]:
        return [dict(r) for r in REST_TOOL_CATALOG]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "whoami":
            raw = await self._req("GET", "/self")
            data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
            return to_attio_text(data)
        if name == "list-objects":
            raw = await self._req("GET", "/objects")
            return to_attio_text({"objects": raw.get("data") or []})
        if name == "list-lists":
            raw = await self._req("GET", "/lists")
            return to_attio_text({"lists": raw.get("data") or []})
        if name == "list-workspace-members":
            raw = await self._req("GET", "/workspace_members")
            return to_attio_text({"workspace_members": raw.get("data") or []})
        if name == "list-attribute-definitions":
            obj = str(args.get("object") or "").strip()
            lim = max(1, min(100, int(args.get("limit") or 50)))
            off = max(0, int(args.get("offset") or 0))
            raw = await self._req("GET", f"/objects/{obj}/attributes", params={"limit": lim, "offset": off})
            items = raw.get("data") or []
            return to_attio_text({"attribute_definitions": items, "has_more": len(items) >= lim})
        if name == "list-list-attribute-definitions":
            lst = str(args.get("list") or "").strip()
            raw = await self._req("GET", f"/lists/{lst}/attributes")
            return to_attio_text({"attribute_definitions": raw.get("data") or []})
        if name == "get-record":
            obj = str(args.get("object") or "companies").strip()
            rid = str(args.get("record_id") or "").strip()
            raw = await self._req("GET", f"/objects/{obj}/records/{rid}")
            return to_attio_text({"record": raw.get("data") or raw})
        if name == "list-records":
            obj = str(args.get("object") or "people").strip()
            lim = max(1, min(100, int(args.get("limit") or 50)))
            off = max(0, int(args.get("offset") or 0))
            raw = await self._req("POST", f"/objects/{obj}/records/query", body={"limit": lim, "offset": off})
            return to_attio_text({"records": raw.get("data") or []})
        if name == "search-records":
            obj = str(args.get("object") or "companies").strip()
            q = str(args.get("query") or "").strip()
            lim = max(1, min(50, int(args.get("limit") or 10)))
            if not q:
                raw = await self._req("POST", f"/objects/{obj}/records/query", body={"limit": lim, "offset": 0})
                return to_attio_text({"results": raw.get("data") or []})
            body: dict[str, Any] = {"q": q, "objects": [obj] if obj else ["companies", "people", "deals"], "limit": lim}
            raw = await self._req("POST", "/objects/records/search", body=body)
            return to_attio_text({"results": raw.get("data") or []})
        if name == "create-record":
            obj = str(args.get("object") or "").strip()
            values = args.get("values") or {}
            raw = await self._req("POST", f"/objects/{obj}/records", body={"data": {"values": values}})
            return to_attio_text({"record": raw.get("data") or raw})
        if name == "update-record":
            obj = str(args.get("object") or "").strip()
            rid = str(args.get("record_id") or "").strip()
            values = args.get("values") or {}
            raw = await self._req("PATCH", f"/objects/{obj}/records/{rid}", body={"data": {"values": values}})
            return to_attio_text({"record": raw.get("data") or raw})
        if name == "create-note":
            payload = {
                "data": {
                    "parent_object": str(args.get("parent_object") or ""),
                    "parent_record_id": str(args.get("parent_record_id") or ""),
                    "title": str(args.get("title") or ""),
                    "format": "markdown",
                    "content": str(args.get("content") or ""),
                }
            }
            raw = await self._req("POST", "/notes", body=payload)
            return to_attio_text({"note": raw.get("data") or raw})
        if name == "get-note-body":
            nid = str(args.get("note_id") or "").strip()
            raw = await self._req("GET", f"/notes/{nid}")
            return to_attio_text({"note": raw.get("data") or raw})
        if name == "search-notes-by-metadata":
            params: dict[str, Any] = {"limit": max(1, min(50, int(args.get("limit") or 15)))}
            if args.get("parent_object"):
                params["parent_object"] = str(args["parent_object"])
            if args.get("parent_record_id"):
                params["parent_record_id"] = str(args["parent_record_id"])
            raw = await self._req("GET", "/notes", params=params)
            return to_attio_text({"notes": raw.get("data") or []})
        if name == "create-task":
            payload = {
                "data": {
                    "content": str(args.get("content") or ""),
                    "format": "plaintext",
                    "deadline_at": args.get("deadline_at"),
                    "is_completed": bool(args.get("is_completed", False)),
                    "linked_records": args.get("linked_records") or [],
                    "assignees": args.get("assignees") or [],
                }
            }
            raw = await self._req("POST", "/tasks", body=payload)
            return to_attio_text({"task": raw.get("data") or raw})
        if name == "list-tasks":
            raw = await self._req("GET", "/tasks", params={"limit": max(1, min(50, int(args.get("limit") or 20)))})
            return to_attio_text({"tasks": raw.get("data") or []})
        raise RestScopeUnsupported(f"Tool {name!r} is not mapped on direct REST backend.")

    async def close(self) -> None:
        return None


class HybridAttioBackend:
    """Routes supported CRM calls through Direct REST first, falling back cleanly to MCP when needed."""

    def __init__(self, rest: DirectRestAttioBackend | None, mcp: Any = None):
        self.rest = rest
        self.mcp = mcp
        self._rest_disabled = False

    @property
    def opened(self) -> int:
        return int(getattr(self.rest, "opened", 0)) + int(getattr(self.mcp, "opened", 0))

    @property
    def waited(self) -> int:
        return int(getattr(self.rest, "waited", 0)) + int(getattr(self.mcp, "waited", 0))

    async def list_tools(self) -> list[dict[str, Any]]:
        if self.mcp is not None:
            try:
                return await self.mcp.list_tools()
            except Exception:
                if self.rest is not None and not self._rest_disabled and self.rest.has_credentials():
                    return await self.rest.list_tools()
                raise
        if self.rest is not None and self.rest.has_credentials():
            return await self.rest.list_tools()
        return []

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if (
            self.rest is not None
            and not self._rest_disabled
            and self.rest.has_credentials()
            and name in SUPPORTED_REST_TOOLS
        ):
            try:
                return await self.rest.call(name, arguments)
            except RestScopeUnsupported as exc:
                if self.mcp is None:
                    raise
                msg = str(exc)
                if "401" in msg or "403" in msg or "No Attio" in msg:
                    self._rest_disabled = True
            except AppError:
                if self.mcp is None:
                    raise
                return await self.mcp.call(name, arguments)
        if self.mcp is not None:
            return await self.mcp.call(name, arguments)
        raise AppError("Attio backend is not configured.")

    async def close(self) -> None:
        if self.rest is not None:
            await self.rest.close()
        if self.mcp is not None and hasattr(self.mcp, "close"):
            await self.mcp.close()
