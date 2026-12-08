"""Regression tests for slow live traces (`research` timeout/truncation + `web_search_many` routing + Langfuse child spans)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as N
from typing import Any

from claude_agent_sdk import PermissionResultDeny

from odysseus import web
from odysseus.config import Settings
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.registry import READ, CapabilityRegistry, CapabilitySpec
from odysseus.kernel.router import CORE_ALWAYS_ON, IntentToolRouter
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner, ToolCall
from odysseus.tracing import REDACTED, Tracing


class _FakePages:
    def __init__(self, text: str = "1. Skyroot\n2. Agnikul"):
        self.agent = N(runs=N(create=self._create, poll_until_finished=self._poll))
        self.asked: list[dict[str, Any]] = []
        self.waited: dict[str, Any] = {}
        self._text = text

    def _create(self, **kw: Any) -> Any:
        self.asked.append(kw)
        return N(id="run-x")

    def _poll(self, run_id: str, **kw: Any) -> Any:
        self.waited = kw
        return N(
            status="completed",
            stop_reason="schema_satisfied",
            cost_dollars=N(total=0.42),
            output=N(text=self._text, grounding=[]),
        )


async def test_web_research_timeouts_and_36k_limit_with_explicit_cut_marker(tmp_path: Path):
    assert web.RESEARCH_TIMEOUT_S == 240
    assert web.THOROUGH_TIMEOUT_S == 480
    assert web.RESEARCH_TEXT == 36_000

    # 20-item startup write-up (~18k chars) is NOT truncated anymore
    twenty_items = "\n".join(f"{i}. Startup {i}: " + ("detail " * 120) for i in range(1, 21))
    assert 12_000 < len(twenty_items) < 36_000

    exa = _FakePages(text=twenty_items)
    w = web.Web(exa, Journal(tmp_path / "j.jsonl"))

    res_normal = await w.research({"question": "List twenty Indian startups in deep tech with details."})
    assert exa.waited["timeout_ms"] == 240_000
    assert "20. Startup 20:" in res_normal["content"][0]["text"]
    assert "[Cut at" not in res_normal["content"][0]["text"]

    res_thorough = await w.research({"question": "List twenty Indian startups in deep tech with details.", "depth": "thorough"})
    assert exa.waited["timeout_ms"] == 480_000
    assert exa.asked[-1] == {"query": "List twenty Indian startups in deep tech with details.", "effort": "ultra"}
    assert "20. Startup 20:" in res_thorough["content"][0]["text"]

    # Over 36,000 chars triggers an explicit cut marker instead of silent slicing
    oversized = "A" * 40_000
    w_big = web.Web(_FakePages(text=oversized), Journal(tmp_path / "j2.jsonl"))
    res_big = await w_big.research({"question": "Return an oversized deep research report for testing."})
    big_txt = res_big["content"][0]["text"]
    assert f"[Cut at {web.RESEARCH_TEXT} characters: the research output was longer.]" in big_txt

    about, shape = web.SCHEMAS["research"]
    assert "SLOW" in about and "web_search_many" in about and "complete, ranked or exhaustive" in about
    assert "$" not in about and "costs" not in about
    assert shape["properties"]["depth"]["enum"] == ["quick", "normal", "thorough"]


def test_router_always_includes_web_search_many_and_excludes_research_by_default():
    assert "web_search_many" in CORE_ALWAYS_ON
    assert "research" not in CORE_ALWAYS_ON

    router = IntentToolRouter(threshold=16, max_tools=16)
    names = [
        "web_search", "web_search_many", "web_read", "research", "recall", "remember",
        "note", "schedule", "bundle_propose", "bundle_execute", "canvas_render",
        "mail_search", "mail_read", "calendar_list", "browser_open", "phone_call",
        "card_create", "attio_find", "places_nearby",
    ]
    catalog = [{"name": n, "description": n, "schema": {"type": "object"}} for n in names]
    selected, dec = router.route("List top 20 startups we should cover fast", catalog)
    selected_names = [t["name"] for t in selected]
    assert dec.routed
    assert "web_search_many" in selected_names
    assert "research" not in selected_names


class _RecordingSpan:
    def __init__(self, kind: str, name: str, kwargs: dict[str, Any]):
        self.kind = kind
        self.name = name
        self.init_kwargs = kwargs
        self.updates: list[dict[str, Any]] = []
        self.exited = False
        self.exc: Any = None

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)


class _RecordingClient:
    def __init__(self, fail_enter: bool = False, fail_update: bool = False):
        self.spans: list[_RecordingSpan] = []
        self.fail_enter = fail_enter
        self.fail_update = fail_update

    @contextmanager
    def start_as_current_observation(self, *, name: str, as_type: str = "span", **kwargs: Any):
        if self.fail_enter:
            raise RuntimeError("langfuse down")
        span = _RecordingSpan(as_type, name, kwargs)
        if self.fail_update:
            def _boom(**_: Any) -> None:
                raise RuntimeError("update boom")
            span.update = _boom  # type: ignore[method-assign]
        self.spans.append(span)
        try:
            yield span
        except BaseException as exc:
            span.exc = type(exc).__name__
            raise
        finally:
            span.exited = True


def test_tracing_generation_and_tool_helpers_are_safe_and_scrubbed():
    # Off by default -> harmless no-op
    t_off = Tracing()
    with t_off.generation("llm.turn_1", model="claude-opus-5-5", input="hi") as g:
        g.finish(output="ok", usage={"input_tokens": 10, "output_tokens": 5}, cost_usd=0.01)
    with t_off.tool("web_search", input={"query": "x"}) as ts:
        ts.finish(output="done")

    # On -> emits scrubbed generation + tool spans with mapped usage, cost, and TTFT
    client = _RecordingClient()
    t = Tracing()
    t.on = True
    t._client = client
    t._secrets = ("super-secret-xyz",)
    t.hide("Confidential revenue is INR 999 crore per year for Acme.")

    ttft = datetime.now()
    with t.generation("llm.turn_1", model="claude-opus-5-5", input="Check secret super-secret-xyz") as g:
        g.finish(
            output="Confidential revenue is INR 999 crore per year for Acme. + super-secret-xyz",
            model="claude-opus-5-5",
            usage={
                "input_tokens": 100,
                "output_tokens": 25,
                "cache_read_input_tokens": 40,
                "cache_creation_input_tokens": 10,
            },
            cost_usd=0.0123456,
            completion_start_time=ttft,
            metadata={"turn": 1},
        )

    with t.tool("mail_read", input={"id": "m1", "tok": "super-secret-xyz"}) as ts:
        ts.finish(output="Confidential revenue is INR 999 crore per year for Acme.")

    assert len(client.spans) == 2
    gspan, tspan = client.spans
    assert gspan.kind == "generation" and gspan.name == "llm.turn_1" and gspan.exited
    assert "super-secret-xyz" not in str(gspan.init_kwargs["input"])
    assert REDACTED in str(gspan.init_kwargs["input"])
    gupd = gspan.updates[0]
    assert gupd["model"] == "claude-opus-5-5"
    assert gupd["usage_details"] == {
        "input": 100,
        "output": 25,
        "input_cached_tokens": 40,
        "input_cache_creation": 10,
        "total": 175,
    }
    assert gupd["cost_details"] == {"total": 0.012346}
    assert gupd["completion_start_time"] is ttft
    assert "999 crore" not in gupd["output"] and "super-secret-xyz" not in gupd["output"]

    assert tspan.kind == "tool" and tspan.name == "mail_read" and tspan.exited
    assert "super-secret-xyz" not in tspan.init_kwargs["input"]
    assert "999 crore" not in tspan.updates[0]["output"]

    # Client errors inside tracing NEVER break caller
    for bad in (_RecordingClient(fail_enter=True), _RecordingClient(fail_update=True)):
        t_bad = Tracing()
        t_bad.on = True
        t_bad._client = bad
        with t_bad.generation("llm.turn_1", model="m", input="hi") as g:
            g.finish(output="ok", usage={"input_tokens": 1, "output_tokens": 1}, cost_usd=0.0)
        with t_bad.tool("x", input={"a": 1}) as ts:
            ts.finish(output="err", is_error=True, status_message="boom")


async def test_stateless_runner_emits_child_generation_and_tool_spans(tmp_path: Path):
    client = _RecordingClient()
    tracing = Tracing()
    tracing.on = True
    tracing._client = client

    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "j.jsonl")
    settings = Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        tool_routing=False,
    )

    async def ok_tool(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": f"searched {args.get('q')}"}]}

    async def boom_tool(_args: dict[str, Any]) -> dict[str, Any]:
        raise ValueError("bad query")

    reg = CapabilityRegistry()
    reg.register(CapabilitySpec("web_search", "Search", {"type": "object"}, ok_tool, READ))
    reg.register(CapabilitySpec("broken_tool", "Broken", {"type": "object"}, boom_tool, READ))
    reg.register(CapabilitySpec("blocked_tool", "Blocked", {"type": "object"}, ok_tool, READ))

    class _FakeGate:
        async def permission(self, full_name: str, _args: dict[str, Any]):
            if full_name.endswith("__blocked_tool"):
                return PermissionResultDeny(message="owner denied")
            from claude_agent_sdk import PermissionResultAllow
            return PermissionResultAllow()

    turn_n = 0

    class _TwoTurnProvider:
        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
            nonlocal turn_n
            turn_n += 1
            if turn_n == 1:
                return LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(id="tc1", name="web_search", arguments={"q": "startups"}),
                        ToolCall(id="tc2", name="broken_tool", arguments={}),
                        ToolCall(id="tc3", name="blocked_tool", arguments={}),
                    ],
                    stop_reason="tool_use",
                    usage={"input_tokens": 500, "output_tokens": 40, "cache_read_input_tokens": 200},
                    model=model,
                    raw_content=[
                        {"type": "tool_use", "id": "tc1", "name": "web_search", "input": {"q": "startups"}},
                        {"type": "tool_use", "id": "tc2", "name": "broken_tool", "input": {}},
                        {"type": "tool_use", "id": "tc3", "name": "blocked_tool", "input": {}},
                    ],
                )
            if on_delta is not None:
                await on_delta("Here are the startups.")
            return LLMResponse(
                text="Here are the startups.",
                tool_calls=[],
                stop_reason="end_turn",
                usage={"input_tokens": 700, "output_tokens": 30},
                model=model,
                raw_content=[{"type": "text", "text": "Here are the startups."}],
            )

    runner = StatelessAgentRunner(
        settings,
        journal,
        reg,
        gate=_FakeGate(),
        db=db,
        provider=_TwoTurnProvider(),
        persist=False,
        tracing=tracing,
    )
    out = await runner.run("Find top startups", on_text=lambda _t: _noop())
    assert out.status == "done" and out.turns == 2

    gens = [s for s in client.spans if s.kind == "generation"]
    tools = [s for s in client.spans if s.kind == "tool"]
    assert [g.name for g in gens] == ["llm.turn_1", "llm.turn_2"]
    assert all(g.exited and g.updates for g in gens)
    assert gens[0].updates[0]["usage_details"]["input_cached_tokens"] == 200
    assert gens[1].updates[0]["completion_start_time"] is not None

    assert [t.name for t in tools] == ["web_search", "broken_tool", "blocked_tool"]
    assert tools[0].updates[0].get("level") is None
    assert "searched startups" in tools[0].updates[0]["output"]
    assert tools[1].updates[0]["level"] == "ERROR"
    assert "ValueError" in tools[1].updates[0]["output"]
    assert tools[2].updates[0]["level"] == "ERROR"
    assert "Denied: owner denied" in tools[2].updates[0]["output"]


async def _noop() -> None:
    return None
