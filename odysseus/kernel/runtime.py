"""Stateless Async Multi-Model Agent Runtime (Zero Subprocesses Per User).

Replaces the subprocess-per-user `ClaudeSDKClient` model (which capped one server at ~10-20 users)
with a pure-async, pooled-HTTP multi-model agent loop backed by `UnifiedDB` (`odysseus/kernel/db.py`):

  * Zero idle processes  1,000+ tenants share one asyncio loop and one pooled HTTP transport
  * Multi-model native   routes seamlessly to Anthropic Claude, xAI Grok, Google Gemini, or OpenAI
                         based on model name, with automatic fallback on 429/5xx
  * Drop-in parity       implements the exact `AgentRunner` contract (`start`, `run`, `stop`,
                         `reset`, `park`, `forget_session`, `within`, `Outcome`) so `Conversation`
                         works without rewriting callers
  * Two-Lock Gate        enforces `gate.permission()` before every tool call and executes read-only
                         tool batches concurrently via `asyncio.gather`
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from claude_agent_sdk import PermissionResultAllow

from ..agent import Outcome, PRICES, REFUSED, estimate_usd
from ..config import Settings
from ..journal import Journal
from ..progress import Progress
from ..search import SERVER
from ..tools import only_reads
from .db import UnifiedDB
from .router import FIND_CAPABILITY_NAME, IntentToolRouter, RouteDecision

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
XAI_URL = "https://api.x.ai/v1/chat/completions"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


@dataclass
class ToolCall:
    id: str
    name: str          # short tool name (without mcp__odysseus__ prefix)
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = "end_turn"
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""
    raw_content: Any = None     # provider-native assistant content blocks for multi-turn replay


class LLMProvider(Protocol):
    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse: ...


def _tool_text(out: dict[str, Any]) -> str:
    parts = [
        str(c.get("text", ""))
        for c in (out.get("content") or [])
        if isinstance(c, dict) and c.get("type") == "text"
    ]
    return "\n".join(parts).strip() or "(empty)"


class AnthropicProvider:
    """Direct async Anthropic Messages API with ephemeral prompt caching & automatic fallback."""

    def __init__(self, api_key: str, fallback_model: str = "", cache_1h: bool = False, http_client: Any = None):
        self._api_key = api_key
        self._fallback = fallback_model
        self._cache_1h = cache_1h
        self._client = http_client

    async def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _post(self, model: str, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], max_tokens: int) -> tuple[int, dict[str, Any]]:
        cache_ctl: dict[str, Any] = {"type": "ephemeral"}
        if self._cache_1h:
            cache_ctl["ttl"] = "1h"
        sys_blocks = [{"type": "text", "text": system, "cache_control": cache_ctl}] if system else []
        api_tools = [
            {"name": t["name"], "description": t["description"], "input_schema": t["schema"]}
            for t in tools
        ]
        if api_tools:
            api_tools[-1]["cache_control"] = cache_ctl
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": sys_blocks,
            "messages": messages,
        }
        if api_tools:
            payload["tools"] = api_tools
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        client = await self._http()
        r = await client.post(ANTHROPIC_URL, headers=headers, json=payload)
        try:
            data = r.json()
        except ValueError:
            data = {"error": {"message": r.text[:400]}}
        return r.status_code, data if isinstance(data, dict) else {}

    async def _stream_post(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        on_delta: Callable[[str], Awaitable[None]],
    ) -> tuple[int, LLMResponse | None, str]:
        """True Server-Sent Events (SSE) token-by-token streaming against Anthropic Messages API."""
        cache_ctl: dict[str, Any] = {"type": "ephemeral"}
        if self._cache_1h:
            cache_ctl["ttl"] = "1h"
        sys_blocks = [{"type": "text", "text": system, "cache_control": cache_ctl}] if system else []
        api_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in tools]
        if api_tools:
            api_tools[-1]["cache_control"] = cache_ctl
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": sys_blocks,
            "messages": messages,
            "stream": True,
        }
        if api_tools:
            payload["tools"] = api_tools
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        client = await self._http()
        full_text = ""
        blocks: dict[int, dict[str, Any]] = {}
        tool_json_buf: dict[int, str] = {}
        usage: dict[str, int] = {}
        stop_reason = "end_turn"
        used_model = model

        async with client.stream("POST", ANTHROPIC_URL, headers=headers, json=payload) as r:
            if r.status_code >= 400:
                body = (await r.aread()).decode("utf-8", errors="replace")[:300]
                return r.status_code, None, body
            async for raw_line in r.aiter_lines():
                line = raw_line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data_s = line[5:].strip()
                if not data_s or data_s == "[DONE]":
                    continue
                try:
                    ev = json.loads(data_s)
                except ValueError:
                    continue
                etype = ev.get("type")
                if etype == "message_start":
                    msg = ev.get("message") or {}
                    used_model = str(msg.get("model") or used_model)
                    for k, v in (msg.get("usage") or {}).items():
                        if isinstance(v, (int, float)):
                            usage[k] = int(v)
                elif etype == "content_block_start":
                    idx = int(ev.get("index") or 0)
                    cb = ev.get("content_block") or {}
                    blocks[idx] = dict(cb)
                    if cb.get("type") == "tool_use":
                        tool_json_buf[idx] = ""
                elif etype == "content_block_delta":
                    idx = int(ev.get("index") or 0)
                    delta = ev.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta":
                        chunk = str(delta.get("text") or "")
                        if chunk:
                            full_text += chunk
                            blocks.setdefault(idx, {"type": "text", "text": ""})
                            blocks[idx]["text"] = blocks[idx].get("text", "") + chunk
                            await on_delta(full_text)
                    elif dtype == "input_json_delta":
                        tool_json_buf[idx] = tool_json_buf.get(idx, "") + str(delta.get("partial_json") or "")
                    elif dtype == "thinking_delta":
                        b = blocks.setdefault(idx, {"type": "thinking"})
                        b["thinking"] = str(b.get("thinking") or "") + str(delta.get("thinking") or "")
                    elif dtype == "signature_delta":
                        b = blocks.setdefault(idx, {"type": "thinking"})
                        b["signature"] = str(b.get("signature") or "") + str(delta.get("signature") or "")
                elif etype == "message_delta":
                    d = ev.get("delta") or {}
                    if d.get("stop_reason"):
                        stop_reason = str(d["stop_reason"])
                    for k, v in (ev.get("usage") or {}).items():
                        if isinstance(v, (int, float)):
                            usage[k] = max(usage.get(k, 0), int(v))

        raw_content: list[dict[str, Any]] = []
        calls: list[ToolCall] = []
        for idx in sorted(blocks):
            b = blocks[idx]
            if b.get("type") == "tool_use":
                try:
                    parsed = json.loads(tool_json_buf.get(idx, "") or "{}")
                except ValueError:
                    parsed = {}
                b["input"] = parsed if isinstance(parsed, dict) else {}
                calls.append(ToolCall(id=str(b.get("id") or ""), name=str(b.get("name") or ""), arguments=b["input"]))
            elif b.get("type") == "thinking":
                # A thinking block goes back to the API exactly as it came, with its text and its signature. Without them
                # the next request of the conversation was refused: "each thinking block must contain thinking". Seen live
                # on the second message of the first conversation this runtime ever had.
                b.setdefault("thinking", "")
                if not b.get("signature"):
                    continue        # a block that cannot be verified is left out; the API accepts a turn without it
            raw_content.append(b)
        return 200, LLMResponse(
            text=full_text.strip(),
            tool_calls=calls,
            stop_reason=stop_reason,
            usage=usage,
            model=used_model,
            raw_content=raw_content,
        ), ""

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        if on_delta is not None and hasattr(await self._http(), "stream"):
            status, streamed, err_body = await self._stream_post(model, system, messages, tools, max_tokens, on_delta)
            if status in (429, 500, 502, 503, 529) and self._fallback and self._fallback != model:
                status, streamed, err_body = await self._stream_post(self._fallback, system, messages, tools, max_tokens, on_delta)
            if status < 400 and streamed is not None:
                return streamed
            raise RuntimeError(f"Anthropic stream HTTP {status}: {err_body[:240]}")

        status, data = await self._post(model, system, messages, tools, max_tokens)
        used_model = model
        if status in (429, 500, 502, 503, 529) and self._fallback and self._fallback != model:
            status, data = await self._post(self._fallback, system, messages, tools, max_tokens)
            used_model = self._fallback
        if status >= 400:
            err = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else str(data)
            raise RuntimeError(f"Anthropic HTTP {status}: {str(err)[:240]}")
        content = data.get("content") or []
        texts: list[str] = []
        calls: list[ToolCall] = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                texts.append(str(b.get("text") or ""))
            elif b.get("type") == "tool_use":
                calls.append(ToolCall(
                    id=str(b.get("id") or ""),
                    name=str(b.get("name") or ""),
                    arguments=b.get("input") if isinstance(b.get("input"), dict) else {},
                ))
        return LLMResponse(
            text="\n".join(texts).strip(),
            tool_calls=calls,
            stop_reason=str(data.get("stop_reason") or "end_turn"),
            usage={k: int(v or 0) for k, v in (data.get("usage") or {}).items() if isinstance(v, (int, float))},
            model=str(data.get("model") or used_model),
            raw_content=content,
        )


class OpenAICompatProvider:
    """Direct async provider for OpenAI (`gpt-*`, `o3*`) and xAI (`grok-*`) chat completions with tools."""

    def __init__(self, api_key: str, base_url: str = OPENAI_URL, http_client: Any = None):
        self._api_key = api_key
        self._url = base_url
        self._client = http_client

    async def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def _to_oai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})
        for m in messages:
            role, content = m.get("role", "user"), m.get("content")
            if isinstance(content, str):
                out.append({"role": role, "content": content})
            elif isinstance(content, list):
                # Translate Anthropic-shaped tool_use / tool_result / text blocks cleanly
                if role == "assistant":
                    txt = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
                    tcs = [
                        {"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                        for b in content if isinstance(b, dict) and b.get("type") == "tool_use"
                    ]
                    msg_obj: dict[str, Any] = {"role": "assistant", "content": txt or None}
                    if tcs:
                        msg_obj["tool_calls"] = tcs
                    out.append(msg_obj)
                else:
                    tool_results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
                    if tool_results:
                        for tr in tool_results:
                            out.append({"role": "tool", "tool_call_id": tr.get("tool_use_id", ""), "content": str(tr.get("content") or "")})
                    else:
                        txt = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
                        out.append({"role": "user", "content": txt})
        return out

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": model,
            "messages": self._to_oai_messages(system, messages),
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["schema"]}}
                for t in tools
            ]
        client = await self._http()
        r = await client.post(
            self._url,
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        try:
            data = r.json()
        except ValueError:
            data = {"error": r.text[:400]}
        if r.status_code >= 400:
            raise RuntimeError(f"OpenAI-compat HTTP {r.status_code}: {str(data)[:240]}")
        msg = ((data.get("choices") or [{}])[0]).get("message") or {}
        text = str(msg.get("content") or "").strip()
        calls: list[ToolCall] = []
        raw_blocks: list[dict[str, Any]] = []
        if text:
            raw_blocks.append({"type": "text", "text": text})
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            tc_id, name = str(tc.get("id") or ""), str(fn.get("name") or "")
            calls.append(ToolCall(id=tc_id, name=name, arguments=args if isinstance(args, dict) else {}))
            raw_blocks.append({"type": "tool_use", "id": tc_id, "name": name, "input": args if isinstance(args, dict) else {}})
        u = data.get("usage") or {}
        return LLMResponse(
            text=text,
            tool_calls=calls,
            stop_reason="tool_use" if calls else "end_turn",
            usage={"input_tokens": int(u.get("prompt_tokens") or 0), "output_tokens": int(u.get("completion_tokens") or 0)},
            model=str(data.get("model") or model),
            raw_content=raw_blocks,
        )


def select_provider(settings: Settings, model: str) -> LLMProvider:
    """Choose the direct async LLM provider by model family prefix."""
    m = (model or settings.model).strip().lower()
    if m.startswith("grok-") and getattr(settings, "xai_api_key", ""):
        return OpenAICompatProvider(settings.xai_api_key, base_url=XAI_URL)
    if (m.startswith("gpt-") or m.startswith(("o1", "o3", "o4"))) and getattr(settings, "openai_api_key", ""):
        return OpenAICompatProvider(settings.openai_api_key, base_url=OPENAI_URL)
    return AnthropicProvider(
        settings.anthropic_api_key,
        fallback_model=getattr(settings, "fallback_model", ""),
        cache_1h=bool(getattr(settings, "cache_1h", False)),
    )


def extract_tool_map(tool_source: Any) -> tuple[list[dict[str, Any]], dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]]:
    """Extract tool schemas + async handlers from either a v2 `CapabilityRegistry`, a plain dict, or an SDK MCP server."""
    schemas: list[dict[str, Any]] = []
    handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {}

    if tool_source is None:
        return schemas, handlers

    # Case 1: v2 CapabilityRegistry
    if hasattr(tool_source, "all") and hasattr(tool_source, "bind"):
        for spec in tool_source.all():
            schemas.append({"name": spec.name, "description": spec.description, "schema": spec.schema})
            handlers[spec.name] = spec.handler
        return schemas, handlers

    # Case 2: plain list of dicts {name, description, schema, handler}
    if isinstance(tool_source, list):
        for item in tool_source:
            if isinstance(item, dict) and item.get("name") and callable(item.get("handler")):
                schemas.append({"name": item["name"], "description": item.get("description", ""), "schema": item.get("schema") or {"type": "object"}})
                handlers[item["name"]] = item["handler"]
        return schemas, handlers

    # Case 3: claude_agent_sdk McpSdkServerConfig (`{"type": "sdk", "instance": Server}`)
    server = tool_source.get("instance") if isinstance(tool_source, dict) else getattr(tool_source, "instance", None)
    if server is not None:
        # Introspect closure or registered tool handlers if available (SDK stores call_tool & list_tools handlers)
        req_handlers = getattr(server, "request_handlers", {}) or {}
        list_fn = call_fn = None
        for k, fn in req_handlers.items():
            kname = getattr(k, "__name__", str(k))
            if "ListTools" in kname:
                list_fn = fn
            elif "CallTool" in kname:
                call_fn = fn
        if list_fn is not None and call_fn is not None:
            schemas.append({"__sdk_list__": list_fn, "__sdk_call__": call_fn})  # lazy async resolution in runner
            return schemas, handlers
        # The tool server of the library version in use keeps its handlers elsewhere, by method name, each as an entry
        # with the handler and the type of its parameters. The lookup above found nothing there, and the first live run
        # of this runtime had no tools at all: it answered every request with "I couldn't look that up just now".
        entries = getattr(server, "_request_handlers", {}) or {}
        lister, caller = entries.get("tools/list"), entries.get("tools/call")
        if lister is not None and caller is not None and hasattr(lister, "handler") and hasattr(caller, "handler"):
            schemas.append({"__sdk_list__": None, "__sdk_call__": None, "__sdk_entries__": (lister, caller)})
    return schemas, handlers


class StatelessAgentRunner:
    """Zero-subprocess drop-in replacement for `AgentRunner` backed by `UnifiedDB` and direct async LLM APIs."""

    def __init__(
        self,
        settings: Settings,
        journal: Journal,
        tool_server: Any,
        *,
        gate: Any = None,
        system_prompt: str = "",
        model: str | None = None,
        persist: bool = False,
        db: UnifiedDB | None = None,
        provider: LLMProvider | None = None,
        tenant_id: str | None = None,
        allowed_tools: frozenset[str] | None = None,
        router: IntentToolRouter | None = None,
        saas: Any = None,
        **_ignored: Any,
    ):
        self._s = settings
        self._journal = journal
        self._tool_source = tool_server
        self._gate = gate
        self._system_prompt = system_prompt
        self._model = model or settings.model
        self._persist = persist
        self._tenant_id = str(tenant_id or settings.owner_id)
        self._db = db or UnifiedDB(settings.data_dir / "odysseus.db")
        self._owns_db = db is None
        self._provider = provider or select_provider(settings, self._model)
        self._allowed = allowed_tools
        self._router = router if router is not None else (IntentToolRouter() if getattr(settings, "tool_routing", True) else None)
        self._saas = saas
        self._run_lock = asyncio.Lock()

        # AgentRunner-compatible public attributes
        self.session_id: str | None = None
        self.context_tokens: int = 0
        self.lost_session: bool = False
        self.compacted: bool = False
        self.stuck_why: str = ""
        self.last_route: RouteDecision | None = None
        self.day_room: Callable[[], float] | None = None
        self._resumed: bool = False
        self._blank: bool = True
        self._running: bool = False
        self._stopped: bool = False
        self._calls: dict[str, float] = {}
        self._sdk_list_fn: Any = None
        self._sdk_call_fn: Any = None
        self._sdk_entries: Any = None
        self._tool_schemas: list[dict[str, Any]] = []
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {}
        self._init_tools()
        if self._persist:
            self._load_last_session()

    def _init_tools(self) -> None:
        schemas, handlers = extract_tool_map(self._tool_source)
        if schemas and "__sdk_list__" in schemas[0]:
            self._sdk_list_fn = schemas[0]["__sdk_list__"]
            self._sdk_call_fn = schemas[0]["__sdk_call__"]
            self._sdk_entries = schemas[0].get("__sdk_entries__")
            self._tool_schemas = []
            self._tool_handlers = {}
        else:
            self._tool_schemas = schemas
            self._tool_handlers = handlers

    async def _resolve_sdk_tools(self) -> None:
        if not self._tool_schemas and self._sdk_entries is not None:
            lister, caller = self._sdk_entries
            listed = await lister.handler(None, lister.params_type())
            for t in getattr(listed, "tools", []) or []:
                tname = str(getattr(t, "name", ""))
                if not tname:
                    continue
                self._tool_schemas.append({
                    "name": tname,
                    "description": str(getattr(t, "description", "") or ""),
                    "schema": getattr(t, "inputSchema", None) or getattr(t, "input_schema", None) or {"type": "object"},
                })

                async def _call(args: dict[str, Any], _n: str = tname) -> dict[str, Any]:
                    res = await caller.handler(None, caller.params_type(name=_n, arguments=args))
                    blocks = [{"type": "text", "text": str(getattr(c, "text", ""))} for c in (getattr(res, "content", None) or [])]
                    failed = bool(getattr(res, "isError", False) or getattr(res, "is_error", False))
                    return {"content": blocks, **({"is_error": True} if failed else {})}
                self._tool_handlers[tname] = _call
            return
        if self._tool_schemas or self._sdk_list_fn is None:
            return
        from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest
        listed = await self._sdk_list_fn(ListToolsRequest())
        root = getattr(listed, "root", listed)
        tools_list = getattr(root, "tools", []) or []
        for t in tools_list:
            tname = str(getattr(t, "name", ""))
            if not tname:
                continue
            self._tool_schemas.append({
                "name": tname,
                "description": str(getattr(t, "description", "") or ""),
                "schema": getattr(t, "inputSchema", {"type": "object"}) or {"type": "object"},
            })

            async def _invoke(args: dict[str, Any], _n: str = tname) -> dict[str, Any]:
                res = await self._sdk_call_fn(CallToolRequest(params=CallToolRequestParams(name=_n, arguments=args)))
                rroot = getattr(res, "root", res)
                blocks = [
                    {"type": "text", "text": str(getattr(c, "text", ""))}
                    for c in (getattr(rroot, "content", None) or [])
                ]
                return {"content": blocks, **({"is_error": True} if getattr(rroot, "isError", False) else {})}
            self._tool_handlers[tname] = _invoke

    def _load_last_session(self) -> None:
        session_file = self._s.data_dir / "stateless_session.txt"
        try:
            sid = session_file.read_text(encoding="utf-8").strip()
            if sid and self._db.get_session(self._tenant_id, sid) is not None:
                self.session_id = sid
                self._resumed = True
                self._blank = False
        except OSError:
            pass

    def _save_session(self) -> None:
        if not self._persist:
            return
        session_file = self._s.data_dir / "stateless_session.txt"
        try:
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.write_text(self.session_id or "", encoding="utf-8")
        except OSError:
            pass

    @property
    def resumed(self) -> bool:
        return self._resumed

    @property
    def estimate(self) -> float:
        return sum(self._calls.values())

    def within(self, ledger: Any, wall: Any) -> None:
        self.day_room = lambda: (wall() if callable(wall) else wall) - ledger.spent_today()

    async def start(self) -> None:
        # Stateless: zero subprocess boot cost! Just lazily resolve SDK tool list if needed.
        await self._resolve_sdk_tools()

    async def reset(self) -> None:
        self._running = False

    async def close(self) -> None:
        self._running = False
        close_fn = getattr(self._provider, "close", None)
        if callable(close_fn):
            await close_fn()
        if self._owns_db:
            self._db.close()

    async def park(self) -> bool:
        # Stateless runner holds zero OS processes, so parking is a no-op!
        return False

    async def forget_session(self) -> None:
        self.session_id = None
        self.context_tokens = 0
        self._blank = True
        self._resumed = False
        self._save_session()

    async def stop(self) -> bool:
        if not self._running:
            return False
        self._stopped = True
        return True

    async def _execute_one_tool(
        self,
        tc: ToolCall,
        on_step: Any,
        on_back: Any,
        *,
        unlocked: set[str] | None = None,
    ) -> dict[str, Any]:
        # Pure read-only dynamic capability discovery meta-tool (promotes tools into next turn's schema list;
        # every unlocked tool still passes full Lock 1 Gate + Lock 2 Guarded checks when invoked).
        if tc.name == FIND_CAPABILITY_NAME and self._router is not None:
            q = str(tc.arguments.get("query") or "")
            dom = str(tc.arguments.get("domain") or "")
            matches = self._router.find_capabilities(q, self._tool_schemas, domain=dom, limit=8)
            names = [str(m["name"]) for m in matches]
            if unlocked is not None:
                unlocked.update(names)
            self._journal.write("capability_unlock", query=q[:120], domain=dom[:40], unlocked=names)
            if not matches:
                msg = f"No additional capabilities matched {q!r}."
            else:
                lines = [f"- {m['name']}: {str(m.get('description', ''))[:140]}" for m in matches]
                msg = "Unlocked capabilities (now callable on your next step):\n" + "\n".join(lines)
            return {"type": "tool_result", "tool_use_id": tc.id, "content": msg}

        full_name = f"mcp__{SERVER}__{tc.name}"
        self._journal.write("tool_request", name=full_name, input=tc.arguments)
        if on_step is not None:
            try:
                await on_step(full_name, tc.arguments)
            except Exception:
                pass

        # Lock 1: Gate permission check (identical semantics to ClaudeSDKClient can_use_tool)
        if self._gate is not None:
            decision = await self._gate.permission(full_name, tc.arguments)
            if not isinstance(decision, PermissionResultAllow):
                reason = getattr(decision, "message", "Action was not approved.")
                if on_back is not None:
                    try:
                        await on_back()
                    except Exception:
                        pass
                return {"type": "tool_result", "tool_use_id": tc.id, "content": f"Denied: {reason}", "is_error": True}

        handler = self._tool_handlers.get(tc.name)
        if handler is None:
            out = {"content": [{"type": "text", "text": f"Unknown tool: {tc.name}"}], "is_error": True}
        else:
            try:
                out = await handler(tc.arguments)
            except Exception as e:
                out = {"content": [{"type": "text", "text": f"Tool error ({type(e).__name__}): {e}"}], "is_error": True}

        if on_back is not None:
            try:
                await on_back()
            except Exception:
                pass
        return {
            "type": "tool_result",
            "tool_use_id": tc.id,
            "content": _tool_text(out),
            **({"is_error": True} if out.get("is_error") else {}),
        }

    async def run(
        self,
        prompt: str,
        on_text: Callable[[str], Awaitable[None]],
        preamble: Callable[[bool], str] | None = None,
        images: list[tuple[str, bytes]] | None = None,
        on_step: Any = None,
        on_back: Any = None,
    ) -> Outcome:
        async with self._run_lock:
            return await self._run_locked(prompt, on_text, preamble=preamble, images=images, on_step=on_step, on_back=on_back)

    async def _run_locked(
        self,
        prompt: str,
        on_text: Callable[[str], Awaitable[None]],
        preamble: Callable[[bool], str] | None = None,
        images: list[tuple[str, bytes]] | None = None,
        on_step: Any = None,
        on_back: Any = None,
    ) -> Outcome:
        await self._resolve_sdk_tools()
        self._stopped = False
        self._running = True
        self.stuck_why = ""
        self._calls = {}
        progress = Progress()
        began, first_word = time.monotonic(), None
        totals = {"tokens_in": 0, "tokens_out": 0, "tokens_cache_read": 0, "tokens_cache_write": 0}

        if self.session_id is None:
            self.session_id = self._db.create_session(self._tenant_id, self._model)
            self._blank = True
            self._save_session()

        raw_prompt = prompt
        if preamble is not None:
            prompt = preamble(self._blank) + prompt
            self._blank = False

        unlocked: set[str] = set()
        self.last_route = None

        if images:
            user_content: Any = [
                {
                    "type": "document" if mime == "application/pdf" else "image",
                    "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(data).decode("ascii")},
                }
                for mime, data in images
            ] + [{"type": "text", "text": prompt}]
        else:
            user_content = prompt

        messages = self._db.load_messages(self._tenant_id, self.session_id) if self._persist else []
        messages.append({"role": "user", "content": user_content})
        if self._persist:
            self._db.append_message(self._tenant_id, self.session_id, "user", user_content)

        last_text = ""
        limit_hit: str | None = None
        refused = False
        stretch = max(1.0, float(getattr(self._s, "task_stretch", 1.0) or 1.0))
        max_steps = int(self._s.max_turns * stretch)

        try:
            if self._saas is not None:
                self._saas.authorize_request(self._tenant_id)
            for turn in range(1, max_steps + 1):
                if self._stopped:
                    break
                streamed_any = False

                async def _on_stream_delta(partial: str) -> None:
                    nonlocal first_word, last_text, streamed_any
                    if first_word is None:
                        first_word = round(time.monotonic() - began, 2)
                    last_text = partial
                    streamed_any = True
                    await on_text(partial)

                active_tools = self._tool_schemas
                if self._router is not None:
                    active_tools, route_dec = self._router.route(raw_prompt, self._tool_schemas, unlocked=unlocked)
                    self.last_route = route_dec
                    if turn == 1 and route_dec.routed:
                        self._journal.write(
                            "tool_route",
                            domains=route_dec.domains,
                            selected=len(route_dec.selected_names),
                            total=route_dec.total_available,
                            saved=route_dec.saved_tools,
                            est_tokens_saved=route_dec.estimated_tokens_saved,
                        )

                import inspect
                sig = inspect.signature(self._provider.complete)
                extra_kw = {"on_delta": _on_stream_delta} if "on_delta" in sig.parameters else {}
                resp = await self._provider.complete(
                    model=self._model,
                    system=self._system_prompt,
                    messages=messages,
                    tools=active_tools,
                    **extra_kw,
                )
                call_cost = estimate_usd(resp.model if resp.model in PRICES else self._model, resp.usage)
                self._calls[f"t{turn}"] = call_cost
                totals["tokens_in"] += int(resp.usage.get("input_tokens") or 0)
                totals["tokens_out"] += int(resp.usage.get("output_tokens") or 0)
                totals["tokens_cache_read"] += int(resp.usage.get("cache_read_input_tokens") or 0)
                totals["tokens_cache_write"] += int(resp.usage.get("cache_creation_input_tokens") or 0)
                self.context_tokens = (
                    int(resp.usage.get("input_tokens") or 0)
                    + int(resp.usage.get("cache_read_input_tokens") or 0)
                    + int(resp.usage.get("cache_creation_input_tokens") or 0)
                )
                self._journal.write(
                    "model_call",
                    n=turn,
                    first=(turn == 1),
                    model=resp.model or self._model,
                    estimated_usd=round(call_cost, 6),
                    **{k: int(resp.usage.get(orig) or 0) for k, orig in (
                        ("tokens_in", "input_tokens"),
                        ("tokens_out", "output_tokens"),
                        ("tokens_cache_read", "cache_read_input_tokens"),
                        ("tokens_cache_write", "cache_creation_input_tokens"),
                    )},
                )
                self._db.audit(self._tenant_id, "model_call", cost_usd=call_cost, meta={"model": resp.model, "turn": turn})
                if self._saas is not None:
                    self._saas.debit_usage(self._tenant_id, call_cost, reason="model_call", ref_id=f"{self.session_id}:t{turn}")

                if resp.text and not streamed_any:
                    if first_word is None:
                        first_word = round(time.monotonic() - began, 2)
                    last_text = resp.text
                    await on_text(resp.text)

                assistant_content = resp.raw_content if resp.raw_content is not None else resp.text
                messages.append({"role": "assistant", "content": assistant_content})
                if self._persist:
                    self._db.append_message(self._tenant_id, self.session_id, "assistant", assistant_content, tokens=int(resp.usage.get("output_tokens") or 0))
                    self._db.update_session(self._tenant_id, self.session_id, context_tokens=self.context_tokens, cost_delta=call_cost)

                if resp.stop_reason == "refusal":
                    refused = True
                    break

                if not resp.tool_calls:
                    break

                for tc in resp.tool_calls:
                    progress.asked(f"mcp__{SERVER}__{tc.name}", tc.arguments)

                # Execute pure read-only batches concurrently; run mutating/gated calls sequentially
                all_reads = len(resp.tool_calls) > 1 and all(
                    tc.name == FIND_CAPABILITY_NAME or only_reads(tc.name) for tc in resp.tool_calls
                )
                if all_reads:
                    results = await asyncio.gather(*(self._execute_one_tool(tc, on_step, on_back, unlocked=unlocked) for tc in resp.tool_calls))
                else:
                    results = []
                    for tc in resp.tool_calls:
                        if self._stopped:
                            break
                        results.append(await self._execute_one_tool(tc, on_step, on_back, unlocked=unlocked))

                for r in results:
                    progress.came_back(bool(r.get("is_error")))

                messages.append({"role": "user", "content": results})
                if self._persist:
                    self._db.append_message(self._tenant_id, self.session_id, "user", results)

                spent = sum(self._calls.values())
                self.stuck_why = progress.stuck()
                if self.stuck_why:
                    limit_hit = "stuck"
                    break
                if spent >= self._s.task_usd * stretch:
                    limit_hit = "budget"
                    break
                if self.day_room is not None and spent >= self.day_room():
                    limit_hit = "day_budget"
                    break
            else:
                limit_hit = "turn_limit"
        except Exception as e:
            spent = round(sum(self._calls.values()), 5)
            self._journal.write("error", where="stateless.run", error=type(e).__name__, message=str(e)[:400])
            return Outcome("stopped" if self._stopped else "error", text=last_text, cost_usd=spent, turns=len(self._calls), detail=type(e).__name__)
        finally:
            self._running = False

        # Auto-compact long persisted sessions when context grows past threshold
        if self._persist and self.context_tokens > getattr(self._s, "fresh_above_tokens", 40000):
            dropped = self._db.compact_session(self._tenant_id, self.session_id, keep_last=16)
            if dropped > 0:
                self._blank = True
                self.compacted = True
                self._journal.write("compact", dropped_messages=dropped)

        status = "stopped" if self._stopped else (limit_hit or "done")
        text = last_text or (REFUSED if refused else "")
        return Outcome(status, text=text, cost_usd=round(sum(self._calls.values()), 6), turns=len(self._calls), first_word_s=first_word, tokens=totals)
