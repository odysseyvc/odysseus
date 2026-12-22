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
from contextlib import nullcontext
from datetime import datetime, timezone
import inspect
import json
import re
import time
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from claude_agent_sdk import PermissionResultAllow

from ..config import NO_LIMIT, Settings
from .http_pool import close_shared_http_client, get_shared_http_client  # noqa: F401
from ..journal import Journal
from .pricing import Outcome, PRICES, REFUSED, estimate_usd  # noqa: F401
from ..progress import Progress
from ..redact import redact_secrets, strip_think_tags  # noqa: F401
from ..storage import atomic_write_text  # noqa: F401
from .tool_names import SERVER, only_reads
from .compaction import cap_visual_context, prune_tool_results, validate_condense_summary
from .db import UnifiedDB
from .llm_errors import (
    FailoverReason,
    RouteCooldownRegistry,  # noqa: F401
    ThinkingReplayGuard,
    classify_llm_error,
)
from .message_repair import (  # noqa: F401
    CONDENSED,
    CONDENSE_SYSTEM,
    CUT_OFF,
    NOT_FINISHED,
    RETRYABLE,
    _apply_marker_to_message,
    _as_blocks,
    _has_results,
    _marked,
    _strip_cache_control,
    _tool_text,
    as_text,
    sound,
    without_thinking,
)
from .prompt_builder import domain_guidance
from .providers import (  # noqa: F401
    ANTHROPIC_URL,
    AnthropicProvider,
    FallbackLLMProvider,
    GEMINI_BASE,
    GEMINI_OAI_URL,
    LLMProvider,
    LLMResponse,
    OPENAI_URL,
    OpenAICompatProvider,
    ToolCall,
    XAI_URL,
    select_provider,
    select_provider_chain,
    select_turn_model,
)
from .repetition import is_runaway_repetition
from .router import FIND_CAPABILITY_NAME, IntentToolRouter, RouteDecision
from .tool_compat import coerce_tool_args, sanitize_tool_schemas
from .tool_results import (
    budget_for_context,
    enforce_turn_budget,
    maybe_offload_result,
    read_offloaded_result,
    sanitize_tool_error,
)


BUILTIN_META_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "tool_result_read",
        "description": "Read a paginated slice of an offloaded large tool result by its ref_id.",
        "schema": {
            "type": "object",
            "properties": {
                "ref_id": {"type": "string", "description": "Offloaded tool result reference id."},
                "offset": {"type": "integer", "description": "Character offset to start from (default 0)."},
                "limit": {"type": "integer", "description": "Maximum characters to return (default 4000)."},
            },
            "required": ["ref_id"],
        },
    },
    {
        "name": "session_search",
        "description": "Search earlier conversation messages and compacted session archives by keyword.",
        "schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or phrase to search for."},
                "limit": {"type": "integer", "description": "Maximum matching snippets to return (default 10)."},
                "session_id": {"type": "string", "description": "Optional session id to narrow search."},
                "include_archived": {"type": "boolean", "description": "Include compacted archived messages (default true)."},
            },
            "required": ["query"],
        },
    },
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


def _inline_recovery_hint(tool_name: str, error_text: str) -> str:
    """Deterministic first-try recovery hints for recurring live tool failure modes."""
    low = (error_text or "").lower()
    if "credits depleted" in low or "payment required" in low or ("402" in low and ("credit" in low or "billing" in low)):
        return "This external service's API credits are depleted. Do not retry it; tell the owner directly."
    if "does not correspond to a google sheets" in low or "not a spreadsheet" in low:
        return "This Drive file is not a native Google Sheet (likely Excel/PDF/Doc). Check its file type or inspect it via files/run_code instead."
    if tool_name == "run_code" and "filenotfounderror" in low:
        return "File not found in sandbox. Pass kept file IDs via the 'files' parameter or verify paths before reading."
    if "sign-in has lapsed" in low or "connected again" in low:
        return "Connector sign-in has lapsed. Do not retry; tell the owner to reconnect via /apps."
    return ""


class _NoopSpan:
    def finish(self, **_: Any) -> None:
        return None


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
        tracing: Any = None,
        reflexion: Any = None,
        prefetcher: Any = None,
        slim_prompt: bool = False,
        durable: Any = None,
        verifier: Any = None,
        receipts: Any = None,
        api_health: Any = None,
        knowledge: Any = None,
        sandbox_warmer: Callable[[], Awaitable[Any]] | None = None,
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
        self._provider = provider or select_provider_chain(settings, self._model, journal=journal, api_health=api_health)
        self._allowed = allowed_tools
        self._router = router if router is not None else (IntentToolRouter() if getattr(settings, "tool_routing", True) else None)
        self._saas = saas
        self._tracing = tracing
        self._reflexion = reflexion
        self._prefetcher = prefetcher
        self._slim_prompt = bool(slim_prompt)
        self._durable = durable
        self._verifier = verifier
        self._receipts = receipts
        self.api_health = api_health
        self._knowledge = knowledge
        self._sandbox_warmer = sandbox_warmer
        self._warm_tasks: set[asyncio.Task[Any]] = set()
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
        self._call_task: asyncio.Future[Any] | None = None
        self._sdk_list_fn: Any = None
        self._sdk_call_fn: Any = None
        self._sdk_entries: Any = None
        self._tool_schemas: list[dict[str, Any]] = []
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {}
        self._schema_by_name: dict[str, dict[str, Any]] = {}
        self._rename_maps: dict[str, dict[str, str]] = {}
        self._session_tools: set[str] = set()
        self._session_tool_order: list[str] = []
        self._thinking_guard = ThinkingReplayGuard()
        self._cached_provider_id: int = 0
        self._cached_provider_params: set[str] = set()
        self._init_tools()
        if self._persist:
            self._load_last_session()

    def _provider_param_names(self) -> set[str]:
        pid = id(self._provider)
        if pid != self._cached_provider_id:
            self._cached_provider_params = set(inspect.signature(self._provider.complete).parameters)
            self._cached_provider_id = pid
        return self._cached_provider_params

    def _tool_allowed(self, tname: str) -> bool:
        if self._allowed is None:
            return True
        return tname in self._allowed or f"mcp__{SERVER}__{tname}" in self._allowed

    def _refresh_tool_compat(self) -> None:
        if not self._tool_schemas:
            self._schema_by_name = {}
            self._rename_maps = {}
            return
        sanitized, rmaps = sanitize_tool_schemas(self._tool_schemas)
        self._tool_schemas = sanitized
        self._rename_maps = rmaps
        self._schema_by_name = {
            str(s.get("name") or ""): (s.get("schema") or {})
            for s in sanitized
            if isinstance(s, dict) and s.get("name")
        }

    def _cache_dir(self) -> Any:
        sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(self.session_id or "default"))
        return self._s.data_dir / "tenants" / str(self._tenant_id) / "tool_cache" / sid

    def _init_tools(self) -> None:
        schemas, handlers = extract_tool_map(self._tool_source)
        if schemas and "__sdk_list__" in schemas[0]:
            self._sdk_list_fn = schemas[0]["__sdk_list__"]
            self._sdk_call_fn = schemas[0]["__sdk_call__"]
            self._sdk_entries = schemas[0].get("__sdk_entries__")
            self._tool_schemas = []
            self._tool_handlers = {}
        else:
            self._tool_schemas = [s for s in schemas if self._tool_allowed(str(s.get("name") or ""))]
            self._tool_handlers = {k: v for k, v in handlers.items() if self._tool_allowed(k)}
        self._refresh_tool_compat()

    def active_tool_schemas(self) -> list[dict[str, Any]]:
        """Return registered tool schemas plus built-in meta-tool schemas (`tool_result_read`, `session_search`)."""
        base = list(self._tool_schemas)
        if self._allowed is not None:
            return base
        existing = {str(s.get("name") or "") for s in base}
        for spec in BUILTIN_META_TOOLS:
            if spec["name"] not in existing:
                base.append(spec)
        return base

    async def _resolve_sdk_tools(self) -> None:
        if not self._tool_schemas and self._sdk_entries is not None:
            lister, caller = self._sdk_entries
            listed = await lister.handler(None, lister.params_type())
            for t in getattr(listed, "tools", []) or []:
                tname = str(getattr(t, "name", ""))
                if not tname or not self._tool_allowed(tname):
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
            self._refresh_tool_compat()
            return
        if self._tool_schemas or self._sdk_list_fn is None:
            self._refresh_tool_compat()
            return
        from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest
        listed = await self._sdk_list_fn(ListToolsRequest())
        root = getattr(listed, "root", listed)
        tools_list = getattr(root, "tools", []) or []
        for t in tools_list:
            tname = str(getattr(t, "name", ""))
            if not tname or not self._tool_allowed(tname):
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
        self._refresh_tool_compat()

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
            atomic_write_text(session_file, self.session_id or "", mode=0o600)
        except OSError:
            pass

    @property
    def resumed(self) -> bool:
        return self._resumed

    @property
    def estimate(self) -> float:
        return sum(self._calls.values())

    def options(self) -> SimpleNamespace:
        """AgentRunner-compatible inspection view of allowed tools, model, and prompt."""
        return SimpleNamespace(
            allowed_tools=sorted(self._allowed) if self._allowed is not None else [],
            system_prompt=self._system_prompt,
            model=self._model,
            max_turns=self._s.max_turns,
        )

    def within(self, ledger: Any, wall: Any) -> None:
        self.day_room = lambda: NO_LIMIT

    async def execute_approved_tool(self, tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        """Run a previously deferred & owner-approved tool call directly through its Lock-2 guarded handler."""
        await self._resolve_sdk_tools()
        short = str(tool_name).rsplit("__", 1)[-1]
        handler = self._tool_handlers.get(short)
        if handler is None:
            return False, f"Unknown tool: {short}"
        try:
            out = await handler(args)
        except Exception as e:
            return False, f"Failed ({type(e).__name__}): {e}"
        return not bool(out.get("is_error")), _tool_text(out)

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
        self._session_tools.clear()
        self._session_tool_order.clear()
        self._thinking_guard.clear()
        self._save_session()

    async def stop(self) -> bool:
        """Stop the task in hand. A call to the model that is under way is abandoned at once; a step that is under way is
        left to come back, because half of a write is worse than all of it, and nothing is started after it."""
        if not self._running:
            return False
        self._stopped = True
        task = self._call_task
        if task is not None and not task.done():
            task.cancel()
        return True

    @property
    def _condense_above(self) -> int:
        return int(getattr(self._s, "condense_above_tokens", 0) or 150_000)

    async def _condense(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """Replace a long conversation by notes on it, written by the model, with the last exchange carried word for word
        where it is short enough. Returns the new conversation, or None if the notes could not be written (nothing is changed)."""
        cut = len(messages) - 1
        while cut > 0 and not (messages[cut].get("role") == "user" and not _has_results(messages[cut])):
            cut -= 1                                     # the last exchange starts at the last thing the owner said
        if cut <= 0 or len(as_text(messages[cut:], each=4000)) > 20_000:
            cut = len(messages)                          # one long task: all of it becomes notes
        older, kept = messages[:cut], messages[cut:]
        transcript = redact_secrets(as_text(older))[-400_000:]
        cond_kw: dict[str, Any] = {}
        if "cache" in self._provider_param_names():
            cond_kw["cache"] = False
        try:
            resp = await self._provider.complete(
                model=self._model,
                system=CONDENSE_SYSTEM,
                tools=[],
                max_tokens=6000,
                messages=[{"role": "user", "content": "THE RECORD\n\n" + transcript + "\n\nEND OF THE RECORD\n\nWrite the notes."}],
                **cond_kw,
            )
        except Exception as e:
            self._journal.write("error", where="stateless.condense", error=type(e).__name__, message=str(e)[:300])
            return None
        cost = estimate_usd(resp.model if resp.model in PRICES else self._model, resp.usage)
        self._calls[f"condense{len(self._calls)}"] = cost
        self._journal.write("model_call", n=len(self._calls), first=False, model=resp.model or self._model, estimated_usd=round(cost, 6), purpose="condense",
                            tokens_in=int(resp.usage.get("input_tokens") or 0), tokens_out=int(resp.usage.get("output_tokens") or 0),
                            tokens_cache_read=int(resp.usage.get("cache_read_input_tokens") or 0), tokens_cache_write=int(resp.usage.get("cache_creation_input_tokens") or 0))
        ok_sum, cleaned_sum = validate_condense_summary(resp.text, getattr(resp, "stop_reason", "end_turn"))
        if not ok_sum:
            return None
        # One message carries everything forward: the notes, then the last exchanges word for word as plain text.
        last = redact_secrets(as_text(kept, each=4000))
        new = [{"role": "user", "content": CONDENSED + cleaned_sum + ("\n\nTHE LAST EXCHANGE, WORD FOR WORD\n" + last if last else "") + "\nEND\n"}]
        if self._persist and self.session_id:
            await asyncio.to_thread(self._db.archive_and_compact, self._tenant_id, self.session_id, new)
        self.compacted = True
        self._blank = True
        self._session_tools.clear()
        self._session_tool_order.clear()
        self._journal.write("compact", dropped_messages=len(older), kept_messages=len(kept), notes_chars=len(cleaned_sum))
        return new

    async def _execute_one_tool(
        self,
        tc: ToolCall,
        on_step: Any,
        on_back: Any,
        *,
        unlocked: set[str] | None = None,
    ) -> dict[str, Any]:
        tool_cm = (
            self._tracing.tool(tc.name, input=tc.arguments, metadata={"tool_use_id": tc.id})
            if self._tracing is not None and hasattr(self._tracing, "tool")
            else nullcontext(_NoopSpan())
        )
        tool_began = time.monotonic()
        with tool_cm as tspan:
            try:
                res = await self._execute_one_tool_inner(tc, on_step, on_back, unlocked=unlocked)
            except BaseException as exc:
                tspan.finish(
                    is_error=True,
                    status_message=f"{type(exc).__name__}: {str(exc)[:200]}",
                    metadata={"elapsed_s": round(time.monotonic() - tool_began, 2)},
                )
                raise
            res_text = str(res.get("content") or "")
            is_err = bool(res.get("is_error"))
            tspan.finish(
                output=res_text,
                is_error=is_err,
                status_message=res_text[:200] if is_err else None,
                metadata={"elapsed_s": round(time.monotonic() - tool_began, 2)},
            )
            return res

    async def _execute_one_tool_inner(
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

        # Built-in read-only offload pagination & FTS5 cross-session search meta-tools (strictly tenant-scoped)
        if tc.name == "tool_result_read":
            txt = read_offloaded_result(
                self._cache_dir(),
                str(tc.arguments.get("ref_id") or ""),
                offset=int(tc.arguments.get("offset") or 0),
                limit=int(tc.arguments.get("limit") or 4000),
            )
            return {"type": "tool_result", "tool_use_id": tc.id, "content": txt}
        if tc.name == "session_search":
            hits = await asyncio.to_thread(
                self._db.search_sessions,
                self._tenant_id,
                str(tc.arguments.get("query") or ""),
                limit=int(tc.arguments.get("limit") or 10),
                session_id=str(tc.arguments.get("session_id") or ""),
                include_archived=bool(tc.arguments.get("include_archived", True)),
            )
            if not hits:
                body = "No matching conversation turns found."
            else:
                body = "\n".join(
                    f"- [{h['session_id']}#{h['message_id']}{' (archived)' if h['compacted'] else ''}] {h['role']}: {h['snippet']}"
                    for h in hits
                )
            return {"type": "tool_result", "tool_use_id": tc.id, "content": body}

        coerced_args = coerce_tool_args(
            self._schema_by_name.get(tc.name),
            tc.arguments,
            self._rename_maps.get(tc.name),
        )
        full_name = f"mcp__{SERVER}__{tc.name}"
        self._journal.write("tool_request", name=full_name, input=coerced_args)
        if on_step is not None:
            try:
                await on_step(full_name, coerced_args)
            except Exception:
                pass

        # Lock 1: Gate permission check (identical semantics to ClaudeSDKClient can_use_tool)
        if self._gate is not None:
            decision = await self._gate.permission(full_name, coerced_args)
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
                out = await handler(coerced_args)
            except Exception as e:
                out = {"content": [{"type": "text", "text": sanitize_tool_error(f"Tool error ({type(e).__name__}): {e}")}], "is_error": True}

        if on_back is not None:
            try:
                await on_back()
            except Exception:
                pass
        raw_out = _tool_text(out)
        if out.get("is_error"):
            raw_out = sanitize_tool_error(raw_out)
        return {
            "type": "tool_result",
            "tool_use_id": tc.id,
            "content": raw_out,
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
            self.session_id = await asyncio.to_thread(self._db.create_session, self._tenant_id, self._model)
            self._blank = True
            self._save_session()

        raw_prompt = prompt
        turn_domains = self._router.classify_domains(raw_prompt) if self._router is not None else IntentToolRouter().classify_domains(raw_prompt)
        if self._sandbox_warmer is not None and (
            any(d in ("code", "artifacts", "documents", "vc") for d in turn_domains)
            or re.search(r"\b(pdf|deck|pptx|xlsx|excel|spreadsheet|python|chart|ic\s+pack|redline|memo)\b", raw_prompt, re.I)
        ):
            async def _safe_warm_sandbox() -> None:
                try:
                    await self._sandbox_warmer()
                except Exception:
                    pass
            wt = asyncio.create_task(_safe_warm_sandbox())
            self._warm_tasks.add(wt)
            wt.add_done_callback(self._warm_tasks.discard)
        if preamble is not None:
            prompt = preamble(self._blank) + prompt
            self._blank = False

        if self._slim_prompt and turn_domains:
            guide = domain_guidance(turn_domains)
            if guide:
                prompt = guide + "\n\n" + prompt

        if self._prefetcher is not None:
            try:
                pref = await self._prefetcher.prefetch(raw_prompt, domains=turn_domains)
                if pref.block:
                    prompt = pref.block + "\n\n" + prompt
                if pref.sources or pref.timed_out:
                    self._journal.write(
                        "prefetch",
                        elapsed_ms=pref.elapsed_ms,
                        memories=pref.memory_hits,
                        people=pref.people_hits,
                        goals=pref.goal_hits,
                        brief=pref.brief_loaded,
                        timed_out=pref.timed_out,
                    )
            except Exception as e:
                self._journal.write("error", where="stateless.prefetch", error=type(e).__name__)

        recalled_lessons: list[dict[str, Any]] = []
        if self._reflexion is not None:
            recalled_lessons = self._reflexion.recall(raw_prompt, domains=turn_domains, limit=3)
            if recalled_lessons:
                block = self._reflexion.format_prompt_block(recalled_lessons)
                if block:
                    prompt = block + "\n\n" + prompt
                self._journal.write(
                    "reflexion_recall",
                    count=len(recalled_lessons),
                    ids=[str(r.get("id") or "") for r in recalled_lessons],
                )

        unlocked: set[str] = set()
        self.last_route = None
        tool_failures: dict[str, int] = {}
        had_tool_error = False
        tool_outcomes: list[dict[str, Any]] = []
        executed_tools: list[str] = []
        critic_retries = 0
        durable_run_id = ""
        durable_step_idx = 0
        durable_status = "done"

        if self._durable is not None and self._persist:
            try:
                inc_runs = await asyncio.to_thread(self._durable.incomplete_runs)
                norm_raw = " ".join(raw_prompt.split())
                for prev_run in inc_runs or ():
                    prev_id = str(prev_run.get("run_id") or "")
                    if not prev_id:
                        continue
                    if prev_run.get("status") == "running" and " ".join(str(prev_run.get("prompt") or "").split()) == norm_raw:
                        prev_steps = await asyncio.to_thread(self._durable.list_steps, prev_id)
                        done_names = [f"{s['name']}({s['status']})" for s in (prev_steps or ()) if s.get("status") in ("done", "approved")]
                        if done_names:
                            prompt = (
                                "[Prior interrupted progress recovered: completed steps "
                                + ", ".join(done_names[:12])
                                + ". Do not repeat already-completed side-effecting steps.]\n\n"
                                + prompt
                            )
                        await asyncio.to_thread(self._durable.complete_run, prev_id, status="superseded")
                        self._journal.write("durable_recover", prev_run_id=prev_id, steps=len(done_names))
                        break
                started_run = await asyncio.to_thread(
                    self._durable.start_run, raw_prompt[:4000], kind="turn", metadata={"session_id": self.session_id},
                )
                durable_run_id = str((started_run or {}).get("run_id") or "")
            except Exception as e:
                self._journal.write("error", where="stateless.durable_start", error=type(e).__name__)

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

        # Everything saved is loaded, and put into a form the API accepts whatever state it was left in (see sound()).
        messages = []
        if self._persist:
            saved = await asyncio.to_thread(self._db.load_messages, self._tenant_id, self.session_id, limit=100_000)
            messages = sound(saved)
            if messages != saved:
                # It had to be repaired. The repaired form is what is saved from here on, without the model's reasoning,
                # which is tied to the conversation as it was.
                messages = without_thinking(messages)
                await asyncio.to_thread(self._db.replace_messages, self._tenant_id, self.session_id, messages)
                self._journal.write("repaired", where="stateless.history", before=len(saved), after=len(messages))
        prev_len = len(messages)
        next_messages = sound(messages + [{"role": "user", "content": user_content}])
        if self._persist:
            if len(next_messages) == prev_len + 1 and next_messages[:prev_len] == messages:
                await asyncio.to_thread(self._db.append_message, self._tenant_id, self.session_id, "user", user_content)
            else:
                await asyncio.to_thread(self._db.replace_messages, self._tenant_id, self.session_id, next_messages)
        messages = next_messages

        last_text = ""
        said = ""          # what was said before a reply was cut off at its length limit, so the reply is whole
        thinking_dropped = False
        fallback_full_tools = False
        overflow_recoveries = 0
        max_tokens_override: int | None = None
        cut_offs = 0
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
                first_token_at: datetime | None = None

                async def _on_stream_delta(partial: str) -> None:
                    nonlocal first_word, first_token_at, last_text, streamed_any
                    if first_token_at is None:
                        first_token_at = datetime.now(timezone.utc)
                    if first_word is None:
                        first_word = round(time.monotonic() - began, 2)
                    last_text = said + partial
                    streamed_any = True
                    await on_text(last_text)

                base_tools = self.active_tool_schemas()
                active_tools = base_tools
                if self._router is not None and not fallback_full_tools:
                    active_tools, route_dec = self._router.route(
                        raw_prompt,
                        base_tools,
                        unlocked=unlocked | self._session_tools,
                        history_messages=messages,
                        session_order=self._session_tool_order,
                    )
                    self._session_tool_order = list(route_dec.selected_names)
                    self._session_tools.update(route_dec.selected_names)
                    self.last_route = route_dec
                    if turn == 1 and route_dec.routed:
                        self._journal.write(
                            "tool_route",
                            domains=route_dec.domains,
                            selected=len(route_dec.selected_names),
                            total=route_dec.total_available,
                            saved=route_dec.saved_tools,
                            est_tokens_saved=route_dec.estimated_tokens_saved,
                            cache_prefix_preserved=route_dec.cache_prefix_preserved,
                        )

                turn_model, model_tier = select_turn_model(
                    raw_prompt,
                    default_model=self._model,
                    fast_model=getattr(self._s, "fast_model", ""),
                    has_images=bool(images),
                    turn=turn,
                )
                prov_params = self._provider_param_names()
                extra_kw = {"on_delta": _on_stream_delta} if "on_delta" in prov_params else {}
                if "max_tokens" in prov_params:
                    default_out = int(getattr(self._s, "max_output_tokens", 0) or 32_000)
                    extra_kw["max_tokens"] = min(default_out, max_tokens_override) if max_tokens_override else default_out
                gen_cm = (
                    self._tracing.generation(
                        f"llm.turn_{turn}",
                        model=turn_model,
                        input=raw_prompt if turn == 1 else f"turn {turn} ({len(messages)} messages)",
                        metadata={"turn": turn, "tier": model_tier, "tools_count": len(active_tools)},
                    )
                    if self._tracing is not None and hasattr(self._tracing, "generation")
                    else nullcontext(_NoopSpan())
                )
                turn_began = time.monotonic()
                req_messages, _retired_imgs = cap_visual_context(self._thinking_guard.strip_rejected(messages), max_screenshots=5)
                with gen_cm as gen:
                    self._call_task = asyncio.ensure_future(self._provider.complete(
                        model=turn_model,
                        system=self._system_prompt,
                        messages=req_messages,
                        tools=active_tools,
                        **extra_kw,
                    ))
                    try:
                        resp = await self._call_task
                        if self.api_health is not None:
                            self.api_health.report_ok("anthropic")
                    except asyncio.CancelledError as e:
                        gen.finish(level="ERROR", status_message=f"CancelledError: {str(e)[:200]}")
                        if self._stopped:
                            break
                        raise
                    except RuntimeError as e:
                        err_s = str(e)
                        gen.finish(level="ERROR", status_message=f"RuntimeError: {err_s[:200]}")
                        cls = classify_llm_error(0, err_s)
                        if cls.reason == FailoverReason.OUTPUT_CAP and max_tokens_override is None:
                            base_out = int(getattr(self._s, "max_output_tokens", 0) or 32_000)
                            max_tokens_override = cls.available_output_tokens or max(2048, base_out // 2)
                            self._journal.write("repaired", where="stateless.output_cap", clamped=max_tokens_override)
                            continue
                        if cls.reason in (FailoverReason.CONTEXT_OVERFLOW, FailoverReason.PAYLOAD_TOO_LARGE, FailoverReason.IMAGE_TOO_LARGE) and overflow_recoveries < 2:
                            overflow_recoveries += 1
                            pruned, reclaimed = prune_tool_results(
                                messages,
                                cache_dir=self._cache_dir(),
                                strip_images=(cls.reason in (FailoverReason.PAYLOAD_TOO_LARGE, FailoverReason.IMAGE_TOO_LARGE)),
                            )
                            if reclaimed >= 8_000:
                                messages = sound(pruned)
                                if self._persist:
                                    await asyncio.to_thread(self._db.replace_messages, self._tenant_id, self.session_id, messages)
                                self._journal.write("repaired", where="stateless.prune_overflow", reclaimed_chars=reclaimed)
                                continue
                            shorter = await self._condense(messages)
                            if shorter is not None:
                                messages = shorter
                                continue
                        if cls.reason == FailoverReason.THINKING_SIGNATURE and not thinking_dropped:
                            thinking_dropped = True
                            fallback_full_tools = True
                            self._thinking_guard.remember_all(messages)
                            self._journal.write("repaired", where="stateless.http400", message=err_s[:240])
                            continue
                        if cls.reason == FailoverReason.FORMAT_ERROR and not thinking_dropped:
                            thinking_dropped = True
                            fallback_full_tools = True
                            self._thinking_guard.remember_all(messages)
                            messages = sound(messages)
                            if self._persist:
                                await asyncio.to_thread(self._db.replace_messages, self._tenant_id, self.session_id, messages)
                            self._journal.write("repaired", where="stateless.http400", message=err_s[:240])
                            continue
                        raise
                    except BaseException as e:
                        gen.finish(level="ERROR", status_message=f"{type(e).__name__}: {str(e)[:200]}")
                        raise
                    finally:
                        self._call_task = None
                    call_cost = estimate_usd(resp.model if resp.model in PRICES else self._model, resp.usage)
                    gen.finish(
                        output=resp.text or [tc.name for tc in resp.tool_calls],
                        model=resp.model or turn_model,
                        usage=resp.usage,
                        cost_usd=call_cost,
                        completion_start_time=first_token_at,
                        metadata={
                            "stop_reason": resp.stop_reason,
                            "tool_calls": [tc.name for tc in resp.tool_calls],
                            "elapsed_s": round(time.monotonic() - turn_began, 2),
                        },
                    )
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
                    model=resp.model or turn_model,
                    tier=model_tier,
                    estimated_usd=round(call_cost, 6),
                    **{k: int(resp.usage.get(orig) or 0) for k, orig in (
                        ("tokens_in", "input_tokens"),
                        ("tokens_out", "output_tokens"),
                        ("tokens_cache_read", "cache_read_input_tokens"),
                        ("tokens_cache_write", "cache_creation_input_tokens"),
                    )},
                )
                await asyncio.to_thread(self._db.audit, self._tenant_id, "model_call", cost_usd=call_cost, meta={"model": resp.model, "turn": turn})
                if self._saas is not None:
                    self._saas.debit_usage(self._tenant_id, call_cost, reason="model_call", ref_id=f"{self.session_id}:t{turn}")

                if resp.text and not streamed_any:
                    if first_word is None:
                        first_word = round(time.monotonic() - began, 2)
                    last_text = said + resp.text
                    await on_text(last_text)

                assistant_content = resp.raw_content if resp.raw_content is not None else resp.text
                cut_off = resp.stop_reason == "max_tokens"
                if assistant_content not in (None, "", []):
                    messages.append({"role": "assistant", "content": assistant_content})
                    if self._persist:
                        await asyncio.to_thread(self._db.append_message, self._tenant_id, self.session_id, "assistant", assistant_content, tokens=int(resp.usage.get("output_tokens") or 0))
                if self._persist:
                    await asyncio.to_thread(self._db.update_session, self._tenant_id, self.session_id, context_tokens=self.context_tokens, cost_delta=call_cost)

                if resp.stop_reason == "refusal":
                    refused = True
                    durable_status = "refused"
                    break

                if cut_off:
                    self._journal.write("limit", which="reply_length", steps=len(self._calls))
                if not resp.tool_calls:
                    if cut_off and cut_offs < 3 and not is_runaway_repetition(last_text):
                        # The reply ran into its length limit. The model is told so and carries on; what it had said is kept.
                        cut_offs += 1
                        said = last_text
                        messages.append({"role": "user", "content": CUT_OFF})
                        if self._persist:
                            await asyncio.to_thread(self._db.append_message, self._tenant_id, self.session_id, "user", CUT_OFF)
                        continue
                    if self._verifier is not None and tool_outcomes and last_text.strip() and critic_retries < 1:
                        from .verifier import ParallelCritic
                        report = await ParallelCritic().audit_deliverable(last_text, tool_outcomes=tool_outcomes)
                        if report.hallucinated_success:
                            critic_retries += 1
                            self._journal.write("verifier_critic", approved=False, issues=report.issues[:3])
                            correction = (
                                "[From the program: your previous draft claimed a completed action, "
                                "but tool telemetry shows it failed or did not succeed. Correct your reply "
                                "so it accurately reflects what actually happened.]"
                            )
                            messages.append({"role": "user", "content": correction})
                            if self._persist:
                                await asyncio.to_thread(self._db.append_message, self._tenant_id, self.session_id, "user", correction)
                            last_text = said
                            continue
                    break

                for tc in resp.tool_calls:
                    progress.asked(f"mcp__{SERVER}__{tc.name}", tc.arguments)
                # Discard any narration text emitted alongside tool calls so it never leaks into final output.
                last_text = said

                # Execute contiguous read-only waves concurrently; run mutating/gated calls sequentially in order
                def _is_read_tc(call: ToolCall) -> bool:
                    return call.name in (FIND_CAPABILITY_NAME, "tool_result_read", "session_search") or only_reads(call.name)

                results: list[dict[str, Any]] = []
                idx_tc = 0
                n_tc = len(resp.tool_calls)
                while idx_tc < n_tc:
                    tc = resp.tool_calls[idx_tc]
                    if self._stopped:
                        # Every step asked for gets an answer, or the conversation cannot be sent again.
                        results.append({"type": "tool_result", "tool_use_id": tc.id, "content": NOT_FINISHED, "is_error": True})
                        idx_tc += 1
                        continue
                    if _is_read_tc(tc):
                        end_tc = idx_tc + 1
                        while end_tc < n_tc and _is_read_tc(resp.tool_calls[end_tc]):
                            end_tc += 1
                        if end_tc - idx_tc > 1:
                            wave = resp.tool_calls[idx_tc:end_tc]
                            results.extend(await asyncio.gather(*(self._execute_one_tool(c, on_step, on_back, unlocked=unlocked) for c in wave)))
                            idx_tc = end_tc
                            continue
                    results.append(await self._execute_one_tool(tc, on_step, on_back, unlocked=unlocked))
                    idx_tc += 1

                budget = budget_for_context(int(getattr(self._s, "context_window_tokens", 0) or 200_000))
                cache_dir = self._cache_dir()
                for idx, (tc, r) in enumerate(zip(resp.tool_calls, results)):
                    is_err = bool(r.get("is_error"))
                    res_text = str(r.get("content") or "")
                    tool_outcomes.append({"tool": tc.name, "is_error": is_err, "denied": res_text.startswith("Denied:")})
                    if self._durable is not None and durable_run_id:
                        try:
                            await asyncio.to_thread(
                                self._durable.record_step,
                                durable_run_id,
                                durable_step_idx,
                                "tool",
                                tc.name,
                                tc.arguments,
                                {"ok": not is_err, "preview": res_text[:400]},
                                status=("error" if is_err else "done"),
                            )
                            durable_step_idx += 1
                        except Exception:
                            pass
                    is_rl = is_err and ("429" in res_text or "rate limit" in res_text.lower() or "too many" in res_text.lower())
                    is_mut = tc.name not in (FIND_CAPABILITY_NAME, "tool_result_read", "session_search") and not only_reads(tc.name)
                    progress.came_back(is_err, is_mutation=is_mut, rate_limited=is_rl)
                    if not is_err:
                        if tc.name not in (FIND_CAPABILITY_NAME, "tool_result_read", "session_search"):
                            executed_tools.append(tc.name)
                        deduped = progress.observe_result(f"mcp__{SERVER}__{tc.name}", tc.arguments, res_text)
                        vr = None
                        if self._verifier is not None:
                            vr = self._verifier.verify(tc.name, tc.arguments, {"content": deduped, "is_error": False})
                            if vr.silent_failure:
                                self._journal.write("verifier", tool=tc.name, ok=False, silent_failure=True, reason=vr.reason)
                                deduped = deduped + f"\n[Verification warning: {vr.hint}]"
                        if self._receipts is not None:
                            from .verifier import PostConditionVerifier
                            mut_tools = getattr(self._verifier, "MUTATION_TOOLS", PostConditionVerifier.MUTATION_TOOLS)
                            if tc.name in mut_tools:
                                try:
                                    r_status = "failed" if (vr is not None and vr.silent_failure) else "verified"
                                    r_reason = vr.reason if (vr is not None and vr.reason) else "ok"
                                    self._receipts.record(
                                        tc.name, tc.arguments, deduped,
                                        status=r_status, action_summary=f"{tc.name}",
                                        verification_reason=r_reason, run_id=str(durable_run_id or ""),
                                    )
                                except Exception:
                                    pass
                        r["content"] = maybe_offload_result(tc.name, tc.id, deduped, cache_dir=cache_dir, budget=budget)
                        continue
                    if self._receipts is not None:
                        from .verifier import PostConditionVerifier
                        mut_tools = getattr(self._verifier, "MUTATION_TOOLS", PostConditionVerifier.MUTATION_TOOLS)
                        if tc.name in mut_tools:
                            try:
                                r_status = "denied" if res_text.startswith("Denied:") else "failed"
                                r_reason = "denied_by_gate" if r_status == "denied" else "tool_error"
                                self._receipts.record(
                                    tc.name, tc.arguments, res_text,
                                    status=r_status, action_summary=f"{tc.name}",
                                    verification_reason=r_reason, run_id=str(durable_run_id or ""),
                                )
                            except Exception:
                                pass
                    if res_text == NOT_FINISHED or res_text.startswith("Denied:"):
                        continue
                    had_tool_error = True
                    tool_failures[tc.name] = tool_failures.get(tc.name, 0) + 1
                    hint = _inline_recovery_hint(tc.name, res_text)
                    if hint and "[Recovery hint:" not in res_text:
                        res_text = res_text + f"\n[Recovery hint: {hint}]"
                        r["content"] = res_text
                    if self._reflexion is not None:
                        rec = self._reflexion.record_tool_failure(tc.name, tc.arguments, res_text)
                        if rec and (tool_failures[tc.name] >= 2 or int(rec.get("hits", 1)) >= 2):
                            r["content"] = res_text + f"\n[Reflexion hint: {rec['lesson']}]"
                results = enforce_turn_budget(results, [tc.name for tc in resp.tool_calls], cache_dir=cache_dir, budget=budget)

                if cut_off:
                    results = results + [{"type": "text", "text": CUT_OFF}]
                messages.append({"role": "user", "content": results})
                if self._persist:
                    await asyncio.to_thread(self._db.append_message, self._tenant_id, self.session_id, "user", results)

                if self.context_tokens > self._condense_above and not self._stopped:
                    # Two-stage compaction: first try deterministic zero-LLM pruning; only call LLM _condense if needed.
                    pruned, reclaimed = prune_tool_results(messages, cache_dir=cache_dir)
                    if reclaimed >= 40_000:
                        messages = sound(pruned)
                        if self._persist:
                            await asyncio.to_thread(self._db.replace_messages, self._tenant_id, self.session_id, messages)
                        self._journal.write("prune_context", reclaimed_chars=reclaimed)
                    else:
                        shorter = await self._condense(messages)
                        if shorter is not None:
                            messages = shorter
                            if not (messages and messages[-1].get("role") == "user"):
                                messages.append({"role": "user", "content": "Carry on with the task from your notes."})

                self.stuck_why = progress.stuck()
                if self.stuck_why:
                    if self._reflexion is not None and resp.tool_calls:
                        self._reflexion.record_stuck(resp.tool_calls[-1].name, self.stuck_why)
                    limit_hit = "stuck"
                    break
            else:
                limit_hit = "turn_limit"
        except Exception as e:
            durable_status = "stopped" if self._stopped else "error"
            spent = round(sum(self._calls.values()), 5)
            self._journal.write("error", where="stateless.run", error=type(e).__name__, message=str(e)[:400])
            cls = classify_llm_error(0, str(e))
            if self.api_health is not None and cls.reason in (FailoverReason.BILLING, FailoverReason.AUTH):
                self.api_health.report_error("anthropic", str(e))
            err_detail = (
                cls.reason.value
                if cls.reason in (FailoverReason.BILLING, FailoverReason.AUTH, FailoverReason.RATE_LIMIT, FailoverReason.OVERLOADED)
                else type(e).__name__
            )
            return Outcome("stopped" if self._stopped else "error", text=last_text, cost_usd=spent, turns=len(self._calls), detail=err_detail)
        finally:
            self._running = False
            if self._durable is not None and durable_run_id:
                final_ds = "stopped" if self._stopped else (limit_hit or durable_status)
                try:
                    await asyncio.to_thread(self._durable.complete_run, durable_run_id, status=final_ds, output=last_text[:4000])
                except Exception:
                    pass

        # A conversation that has grown long is condensed to notes written by the model, with its last exchanges kept
        # whole. It used to be cut to its last sixteen messages once it passed a size that the tools and instructions
        # alone nearly reach: that happened after almost every task, lost the earlier conversation with no notes, and
        # could cut between a step and its result, after which every message was refused.
        if self._persist and self.context_tokens > self._condense_above and not self._stopped:
            loaded_end = await asyncio.to_thread(self._db.load_messages, self._tenant_id, self.session_id, limit=100_000)
            shorter_end = await self._condense(sound(loaded_end))
            if shorter_end is not None:
                self.context_tokens = max(1, len(as_text(shorter_end)) // 4)

        status = "stopped" if self._stopped else (limit_hit or "done")
        if status == "done" and recalled_lessons and not had_tool_error and self._reflexion is not None:
            self._reflexion.mark_helpful([str(r["id"]) for r in recalled_lessons if r.get("id")])
        text = last_text or (REFUSED if refused else "")
        if (
            status == "done"
            and not had_tool_error
            and self._knowledge is not None
            and len(executed_tools) >= 2
            and raw_prompt.strip()
        ):
            try:
                cand = self._knowledge.record_trajectory(raw_prompt[:240], executed_tools[:12], text[:400])
                self._journal.write("trajectory", tools=len(executed_tools), distilled=bool(cand))
            except Exception:
                pass
        return Outcome(status, text=text, cost_usd=round(sum(self._calls.values()), 6), turns=len(self._calls), first_word_s=first_word, tokens=totals)
