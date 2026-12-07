"""Tests for the 5 Frontier Breakthroughs:
1. True SSE token-by-token streaming in StatelessAgentRunner / AnthropicProvider
2. Native Persistent Playwright Browser Engine (SSRF block, Accessibility index, Human Takeover, Floor gate)
3. Parallel Specialist Subagent Swarm (concurrent fan-out, read-only isolation, tainting, timeouts)
4. Living Temporal Knowledge Graph (contradiction superseding, history recall) + Auto-Skill Distillation
5. Web PWA Live Voice endpoint, Interactive Canvas pane, Live Step Timeline & Browser Takeover frames
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.channels import WebAppChannel
from odysseus.config import load
from odysseus.door import Door
from odysseus.files import Shelf
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal
from odysseus.kernel import (
    AnthropicProvider,
    BrowserEngineError,
    CapabilityRegistry,
    KnowledgeGraph,
    NativeBrowserEngine,
    PageSnapshot,
    StatelessAgentRunner,
    SubagentSwarm,
    UnifiedDB,
    detect_human_gate,
    validate_public_url,
)
from odysseus.kernel.core_capabilities import build_sota_registry
from odysseus.taint import Taint


# --- 1. True SSE Token-by-Token Streaming --------------------------------------------------------

def test_anthropic_provider_true_sse_token_streaming(tmp_path: Path):
    sse_lines = [
        'event: message_start',
        'data: {"type":"message_start","message":{"id":"m1","model":"claude-sonnet-5-5","usage":{"input_tokens":120}}}',
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hello "}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"world!"}}',
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":12}}',
        'data: {"type":"message_stop"}',
    ]

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            for ln in sse_lines:
                yield ln

    class FakeHttp:
        def stream(self, method: str, url: str, headers: dict, json: dict):
            assert json.get("stream") is True
            return FakeStreamResp()

    prov = AnthropicProvider("sk-test", http_client=FakeHttp())
    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})
    journal = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "db.sqlite")
    runner = StatelessAgentRunner(s, journal, None, db=db, provider=prov)

    deltas: list[str] = []

    async def on_text(partial: str) -> None:
        deltas.append(partial)

    out = asyncio.run(runner.run("Say hi", on_text))
    assert out.status == "done" and out.text == "Hello world!"
    assert deltas == ["Hello ", "Hello world!"], "Must stream token-by-token as deltas arrive"
    assert out.tokens["tokens_in"] == 120 and out.tokens["tokens_out"] == 12
    db.close()


# --- 2. Native Persistent Playwright Browser Engine ----------------------------------------------

def test_native_browser_engine_ssrf_takeover_and_floor_gate(tmp_path: Path):
    # SSRF protection blocks loopback, metadata, and private IPs
    for bad in ("http://127.0.0.1:8080/health", "http://169.254.169.254/latest/meta-data", "http://10.0.0.5/admin", "file:///etc/passwd"):
        with pytest.raises(BrowserEngineError):
            validate_public_url(bad)
    assert detect_human_gate("Security Check", "Please verify you are human via Cloudflare Turnstile")

    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal)
    taint = gate.taint = Taint()
    shelf = Shelf(tmp_path / "files")
    takeovers: list[tuple[str, str, str]] = []

    class FakeDriver:
        async def open_page(self, sid: str, profile_dir: Path, url: str) -> PageSnapshot:
            assert profile_dir.name == "travel"
            return PageSnapshot(
                url=url,
                title="Airline Login",
                elements=[{"idx": 1, "role": "button", "name": "Continue", "selector": "[data-ody-idx='1']"}],
                text_excerpt="Please complete Two-Factor Authentication to continue.",
                screenshot_png=b"\x89PNG\r\n\x1a\nFAKE",
                human_gate="two-factor authentication",
            )

        async def snapshot(self, sid: str, with_screenshot: bool = False) -> PageSnapshot:
            return PageSnapshot(url="https://example.com", title="Flights", text_excerpt="ANA Direct $920")

        async def act(self, sid: str, action: str, target: str, value: str = "") -> PageSnapshot:
            return PageSnapshot(url="https://example.com/results", title="Results", text_excerpt=f"Ran {action} on {target}")

        async def close_page(self, sid: str) -> None:
            pass

        async def close_all(self) -> None:
            pass

    async def on_takeover(sid: str, url: str, reason: str, png: bytes) -> None:
        takeovers.append((sid, url, reason))

    eng = NativeBrowserEngine(tmp_path / "profiles", journal, driver=FakeDriver(), shelf=shelf, taint=taint, on_takeover=on_takeover)
    reg = CapabilityRegistry()
    eng.register_into(reg)
    reg.bind(gate, register_rules=True)

    # Scroll is allowed; mutating click/type is ALWAYS floor-gated!
    assert gate.decide("mcp__odysseus__web_session_act", {"session_id": "w1", "action": "scroll", "target": "down"}) == ALLOW
    assert gate.decide("mcp__odysseus__web_session_act", {"session_id": "w1", "action": "click", "target": "1"}) == ASK
    assert gate.on_floor("mcp__odysseus__web_session_act", {})

    res = asyncio.run(eng.open("https://example.com/login", profile="travel"))
    assert not res.get("is_error")
    text = res["content"][0]["text"]
    assert "HUMAN TAKEOVER REQUIRED" in text and "two-factor authentication" in text
    assert len(takeovers) == 1
    assert "live browser page" in taint.sources


# --- 3. Parallel Specialist Subagent Swarm -------------------------------------------------------

def test_parallel_specialist_swarm_runs_concurrently_and_taints(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    taint = Taint()
    started_at: list[float] = []

    async def worker(role: str, prompt: str, model: str) -> tuple[bool, str, float]:
        import time
        started_at.append(time.monotonic())
        await asyncio.sleep(0.05)
        if "slow" in role.lower():
            await asyncio.sleep(10.0)
        return True, f"[{role}/{model}] Found best option for: {prompt[:40]}", 0.02

    swarm = SubagentSwarm(journal, worker, taint=taint, timeout_s=5.0)
    res = asyncio.run(swarm.spawn([
        {"role": "Flights", "prompt": "Find nonstop flights SFO to HND", "model": "claude"},
        {"role": "Hotels", "prompt": "Compare Park Hyatt vs Aman Tokyo", "model": "gemini"},
        {"role": "Local X Gems", "prompt": "Trending ramen spots in Kyoto on X", "model": "grok"},
    ]))
    assert not res.get("is_error")
    body = res["content"][0]["text"]
    assert "Completed 3/3 specialists" in body
    assert "[Flights | claude | OK" in body
    assert "[Local X Gems | grok | OK" in body
    # All 3 started concurrently (within 30ms of each other)
    assert max(started_at) - min(started_at) < 0.04
    assert "parallel subagent swarm results" in taint.sources


# --- 4. Living Temporal Knowledge Graph + Auto-Skill Distillation --------------------------------

def test_temporal_knowledge_graph_superseding_and_skill_distillation(tmp_path: Path):
    now_box = [datetime(2026, 11, 1, 10, 0)]
    db = UnifiedDB(tmp_path / "kg.db", now=lambda: now_box[0])
    journal = Journal(tmp_path / "j.jsonl")
    kg = KnowledgeGraph(db, "owner_1", journal, now=lambda: now_box[0])

    # Initial preference
    kg.assert_fact("Owner", "prefers_dentist", "Dr. Lee")
    now_box[0] = datetime(2026, 12, 7, 10, 0)
    # New preference automatically supersedes older active edge
    res = kg.assert_fact("Owner", "prefers_dentist", "Dr. Patel")
    assert len(res["superseded"]) == 1

    current = kg.query("dentist", include_history=False)
    assert any(e["object"] == "Dr. Patel" for e in current)
    assert all(e["object"] != "Dr. Lee" for e in current)

    history = kg.query("dentist", include_history=True)
    assert {e["object"] for e in history if e["predicate"] == "prefers_dentist"} == {"Dr. Lee", "Dr. Patel"}

    # Auto-skill distillation triggers on 2nd repeated successful multi-step trajectory
    c1 = kg.record_trajectory("Audit monthly subscriptions", ["finance_subscriptions", "mail_search"], "Listed savings")
    assert c1 is None
    c2 = kg.record_trajectory("Audit monthly subscriptions", ["finance_subscriptions", "mail_search"], "Listed $240/yr savings")
    assert c2 is not None and c2["name"] == "audit-monthly-subscriptions"
    assert "finance_subscriptions" in c2["body"]
    db.close()


# --- 5. Web PWA Live Voice, Interactive Canvas, Timeline & Takeover ------------------------------

async def test_web_pwa_voice_canvas_timeline_and_takeover(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    door = Door()

    class FakeConv:
        async def handle(self, uid: int, text: str, chat: Any) -> None:
            await chat.step("Spawning 3 travel specialists...")
            await chat.canvas("Kyoto Comparison", "<h1>Kyoto Hotels</h1><table><tr><td>Park Hyatt</td></tr></table>")
            await chat.takeover("web_abc", "https://resy.com/login", "two-factor authentication", b"\x89PNG")
            await chat.step("", done=True)
            await chat.send("Rendered your Kyoto comparison in the Canvas pane.")

        async def handle_decision(self, uid: int, aid: str, approved: bool, thread: bool = False) -> str:
            return "Approved"

    web_chan = WebAppChannel("tok-frontier", owner_id=1, conversation=FakeConv(), journal=journal)
    web_chan.attach(door)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", door._handle)

    async with TestClient(TestServer(app)) as client:
        # Unauthenticated voice session refused
        assert (await client.post("/app/api/voice/session")).status == 401
        assert (await client.post("/app/auth", json={"token": "tok-frontier"})).status == 200
        rv = await client.post("/app/api/voice/session")
        assert rv.status == 200 and (await rv.json())["realtime_ready"] is True

        async with client.ws_connect("/app/ws") as ws:
            await ws.send_json({"type": "message", "text": "Plan Kyoto"})
            frames = [await ws.receive_json() for _ in range(5)]
            assert [f["type"] for f in frames] == ["step", "canvas", "takeover", "step", "message"]
            assert frames[1]["title"] == "Kyoto Comparison" and "Park Hyatt" in frames[1]["html"]
            assert frames[2]["session_id"] == "web_abc" and frames[2]["reason"] == "two-factor authentication"
            assert frames[3]["done"] is True


def test_build_sota_registry_includes_all_frontier_tools(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal)
    db = UnifiedDB(tmp_path / "db.sqlite")
    reg = build_sota_registry(
        native_browser=NativeBrowserEngine(tmp_path / "p", journal),
        swarm=SubagentSwarm(journal, lambda r, p, m: asyncio.sleep(0, result=(True, "ok", 0.0))),
        knowledge=KnowledgeGraph(db, "1", journal),
        canvas_sink=lambda t, h: asyncio.sleep(0),
    )
    reg.bind(gate, register_rules=True)
    names = {s.name for s in reg.all()}
    assert {"web_session_open", "web_session_snapshot", "web_session_act", "web_session_close",
            "spawn_agents", "kg_assert", "kg_query", "canvas_render"} <= names
    db.close()


def test_a_thinking_block_is_replayed_with_its_text_and_signature_on_the_next_message(tmp_path: Path):
    sse_lines = [
        'data: {"type":"message_start","message":{"id":"m1","model":"claude-opus-5-5","usage":{"input_tokens":10}}}',
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking"}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Let me "}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"see."}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig-abc"}}',
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}',
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Hi."}}',
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}',
    ]
    sent: list[dict] = []

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            for ln in sse_lines:
                yield ln

    class FakeHttp:
        def stream(self, method: str, url: str, headers: dict, json: dict):
            sent.append(json)
            return FakeStreamResp()

    prov = AnthropicProvider("sk-test", http_client=FakeHttp())
    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})
    db = UnifiedDB(tmp_path / "db.sqlite")
    runner = StatelessAgentRunner(s, Journal(tmp_path / "j.jsonl"), None, db=db, provider=prov, persist=True)

    async def on_text(partial: str) -> None:
        return None

    async def two() -> None:
        assert (await runner.run("first", on_text)).status == "done"
        assert (await runner.run("second", on_text)).status == "done"
    asyncio.run(two())
    earlier = [m for m in sent[1]["messages"] if m["role"] == "assistant"][0]["content"]
    assert earlier[0] == {"type": "thinking", "thinking": "Let me see.", "signature": "sig-abc"}, "replayed whole, or the API refuses the next request"
    assert earlier[1] == {"type": "text", "text": "Hi."}
    db.close()


def test_the_runtime_finds_the_tools_of_the_real_tool_server_and_can_call_one(tmp_path: Path):
    from claude_agent_sdk import create_sdk_mcp_server, tool

    @tool("ping", "Says pong.", {"type": "object", "properties": {"x": {"type": "string"}}})
    async def ping(a):
        return {"content": [{"type": "text", "text": "pong " + str(a.get("x"))}]}

    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})
    db = UnifiedDB(tmp_path / "db.sqlite")
    runner = StatelessAgentRunner(s, Journal(tmp_path / "j.jsonl"), create_sdk_mcp_server("odysseus", tools=[ping]), db=db,
                                  provider=AnthropicProvider("sk-test", http_client=object()))

    async def go():
        await runner._resolve_sdk_tools()
        return await runner._tool_handlers["ping"]({"x": "1"})
    out = asyncio.run(go())
    assert [t["name"] for t in runner._tool_schemas] == ["ping"] and runner._tool_schemas[0]["schema"]["properties"] == {"x": {"type": "string"}}
    assert out == {"content": [{"type": "text", "text": "pong 1"}]}, "with no tools found, the first live run could do nothing"
    db.close()


# --- The stateless runtime: a conversation that can always be sent again ---------------------------------------------

def _settings(tmp_path: Path):
    return load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})


class _Scripted:
    """A model that answers from a list, and records what it was sent."""
    def __init__(self, answers):
        self.answers, self.sent = list(answers), []

    async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
        from odysseus.kernel.runtime import LLMResponse, ToolCall
        self.sent.append({"system": system, "messages": [dict(m) for m in messages], "tools": [t["name"] for t in tools], "max_tokens": max_tokens})
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        if callable(a):
            a = await a()
        calls = [ToolCall(id=i, name=n, arguments=arg) for i, n, arg in a.get("calls", [])]
        raw = ([{"type": "thinking", "thinking": "hm", "signature": "s"}] if a.get("thinks") else []) + ([{"type": "text", "text": a["text"]}] if a.get("text") else []) \
            + [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in calls]
        return LLMResponse(text=a.get("text", ""), tool_calls=calls, stop_reason=a.get("stop", "tool_use" if calls else "end_turn"),
                           usage={"input_tokens": a.get("tokens", 10), "output_tokens": 5}, model="claude-opus-5-5", raw_content=raw)


def _runner(tmp_path: Path, answers, tools=None, **settings):
    import dataclasses
    from odysseus.kernel.runtime import sound                      # noqa: F401  (imported so a rename fails here, loudly)
    s = dataclasses.replace(_settings(tmp_path), **settings) if settings else _settings(tmp_path)
    db = UnifiedDB(tmp_path / "db.sqlite")
    model = _Scripted(answers)
    schemas = [{"name": n, "description": n, "schema": {"type": "object"}, "handler": h} for n, h in (tools or {}).items()]
    runner = StatelessAgentRunner(s, Journal(tmp_path / "j.jsonl"), None, db=db, provider=model, persist=True)
    runner._tool_schemas = [{k: v for k, v in t.items() if k != "handler"} for t in schemas]
    runner._tool_handlers = {t["name"]: t["handler"] for t in schemas}
    return runner, model, db


async def _quiet(_partial: str) -> None:
    return None


def test_a_saved_conversation_cut_anywhere_is_put_into_a_form_that_can_be_sent():
    from odysseus.kernel.runtime import NOT_FINISHED, sound
    use = lambda i: {"type": "tool_use", "id": i, "name": "look", "input": {}}                     # noqa: E731
    res = lambda i: {"type": "tool_result", "tool_use_id": i, "content": "ok"}                     # noqa: E731
    # The front was trimmed to a result whose step is gone: what happened live. It starts at what the owner said next.
    assert sound([{"role": "user", "content": [res("a")]}, {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
                  {"role": "user", "content": "next"}]) == [{"role": "user", "content": "next"}]
    # A step was asked for and the task ended before it came back: the missing result is filled in, in order.
    got = sound([{"role": "user", "content": "go"}, {"role": "assistant", "content": [use("a"), use("b")]}, {"role": "user", "content": [res("b")]},
                 {"role": "user", "content": "and then?"}])
    assert len(got) == 3 and got[2]["content"] == [{"type": "tool_result", "tool_use_id": "a", "content": NOT_FINISHED, "is_error": True}, res("b"),
                                                   {"type": "text", "text": "and then?"}], "and what the owner said next joins the same turn"
    # The same when it is the last thing saved, and when the owner spoke before any result was saved.
    assert sound([{"role": "user", "content": "go"}, {"role": "assistant", "content": [use("a")]}])[-1]["content"][0]["tool_use_id"] == "a"
    got = sound([{"role": "user", "content": "go"}, {"role": "assistant", "content": [use("a")]}, {"role": "user", "content": "stop that"}])
    assert got[2]["content"][0]["content"] == NOT_FINISHED and got[2]["content"][1] == {"type": "text", "text": "stop that"}
    # A result with no step before it is dropped, and what was said beside it is kept. A sound conversation is unchanged.
    assert sound([{"role": "user", "content": "go"}, {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                  {"role": "user", "content": [res("zz"), {"type": "text", "text": "hello"}]}])[-1]["content"] == [{"type": "text", "text": "hello"}]
    whole = [{"role": "user", "content": "go"}, {"role": "assistant", "content": [use("a")]}, {"role": "user", "content": [res("a")]},
             {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}]
    assert sound(whole) == whole


def test_a_conversation_saved_in_a_broken_state_is_repaired_before_it_is_sent_and_saved_repaired(tmp_path: Path):
    runner, model, db = _runner(tmp_path, [{"text": "First."}, {"text": "Second."}])

    async def go():
        assert (await runner.run("one", _quiet)).status == "done"
        # What the old trimming left behind: the conversation now begins with a result whose step is gone.
        db.replace_messages(runner._tenant_id, runner.session_id, [
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "gone", "content": "x"}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "text", "text": "Earlier."}]},
            {"role": "user", "content": "kept"}, {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "text", "text": "Yes."}]}])
        return await runner.run("two", _quiet)
    out = asyncio.run(go())
    assert out.status == "done" and out.text == "Second."
    assert model.sent[1]["messages"] == [{"role": "user", "content": "kept"}, {"role": "assistant", "content": [{"type": "text", "text": "Yes."}]},
                                         {"role": "user", "content": "two"}], "starts at what the owner said, and without reasoning tied to what was removed"
    assert db.load_messages(runner._tenant_id, runner.session_id)[0] == {"role": "user", "content": "kept"}, "saved repaired, so it is repaired once"
    db.close()


def test_stop_leaves_every_step_with_an_answer_and_abandons_a_call_to_the_model_at_once(tmp_path: Path):
    ran: list[str] = []
    holder: dict = {}

    async def first(_a):
        ran.append("first")
        await holder["runner"].stop()                       # the owner says stop while the first step is under way
        return {"content": [{"type": "text", "text": "one"}]}

    async def second(_a):
        ran.append("second")
        return {"content": [{"type": "text", "text": "two"}]}

    async def never():
        await asyncio.sleep(30)

    runner, model, db = _runner(tmp_path, [{"calls": [("a", "first", {}), ("b", "second", {})]}, {"text": "After."}, never],
                                tools={"first": first, "second": second})
    holder["runner"] = runner

    async def go():
        out = await runner.run("go", _quiet)
        nxt = await runner.run("again", _quiet)
        task = asyncio.ensure_future(runner.run("long", _quiet))
        await asyncio.sleep(0.05)
        began = time.monotonic()
        assert await runner.stop() is True
        return out, nxt, await task, time.monotonic() - began
    out, nxt, long, took = asyncio.run(go())
    assert out.status == "stopped" and ran == ["first"], "the step under way came back; the next one was not started"
    results = [r for r in model.sent[1]["messages"][2]["content"] if r["type"] == "tool_result"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"] and results[1]["is_error"] is True, "both steps have an answer, so the conversation can be sent again"
    assert nxt.status == "done" and nxt.text == "After."
    assert long.status == "stopped" and took < 2, "a call to the model that is under way is abandoned, not waited for"
    db.close()


def test_a_reply_cut_off_at_its_length_limit_is_carried_on_and_a_half_arrived_step_is_not_run(tmp_path: Path):
    from odysseus.kernel.runtime import CUT_OFF
    runner, model, db = _runner(tmp_path, [{"text": "Part one,", "stop": "max_tokens"}, {"text": " part two."}])
    out = asyncio.run(runner.run("write it", _quiet))
    assert out.status == "done" and out.text == "Part one, part two.", "the owner gets the whole reply"
    assert model.sent[1]["messages"][-1] == {"role": "user", "content": CUT_OFF} and model.sent[0]["max_tokens"] == 32_000
    db.close()

    # In the stream reader: a step whose details stopped half way is left out, where it used to be run with no details at all.
    lines = ['data: {"type":"message_start","message":{"id":"m","model":"claude-opus-5-5","usage":{"input_tokens":1}}}',
             'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"write","input":{}}}',
             'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"text\\": \\"half of"}}',
             'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":9}}']
    resp = asyncio.run(AnthropicProvider("sk-test", http_client=_lines_http([lines])).complete(model="m", system="s", messages=[{"role": "user", "content": "x"}], tools=[], on_delta=_quiet))
    assert resp.tool_calls == [] and resp.raw_content == [] and resp.stop_reason == "max_tokens"


def _lines_http(replies, sent=None):
    """An http client whose stream() answers with these replies in turn: a list of lines, or a status code."""
    replies = list(replies)

    class Resp:
        def __init__(self, r):
            self.status_code = r if isinstance(r, int) else 200
            self._lines = [] if isinstance(r, int) else r

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aread(self):
            return b"busy"

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class Http:
        def stream(self, method, url, headers, json):
            if sent is not None:
                sent.append(json)
            return Resp(replies.pop(0))
    return Http()


def test_a_busy_service_is_tried_again_and_an_error_inside_the_stream_is_not_the_end_of_a_reply():
    good = ['data: {"type":"message_start","message":{"id":"m","model":"claude-opus-5-5","usage":{"input_tokens":1}}}',
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Here."}}',
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}']
    broke = good[:2] + ['data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}']
    sent: list[dict] = []
    prov = AnthropicProvider("sk-test", http_client=_lines_http([529, broke, good], sent), retry_pause_s=0)
    resp = asyncio.run(prov.complete(model="claude-opus-5-5", system="s", messages=[{"role": "user", "content": "x"}], tools=[], on_delta=_quiet))
    assert resp.text == "Here." and len(sent) == 3, "busy once, cut off once inside the stream, then answered"
    assert sent[0]["messages"] == [{"role": "user", "content": [{"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}]}], "the end of the conversation is marked for the cheaper re-reading"
    # Three failures on the model, then the fallback model is tried.
    sent.clear()
    prov = AnthropicProvider("sk-test", fallback_model="claude-sonnet-5-5", http_client=_lines_http([529, 529, 529, good], sent), retry_pause_s=0)
    asyncio.run(prov.complete(model="claude-opus-5-5", system="s", messages=[{"role": "user", "content": "x"}], tools=[], on_delta=_quiet))
    assert [p["model"] for p in sent] == ["claude-opus-5-5"] * 3 + ["claude-sonnet-5-5"]


def test_a_long_conversation_becomes_notes_written_by_the_model_and_is_not_cut(tmp_path: Path):
    from odysseus.kernel.runtime import CONDENSED

    async def look(_a):
        return {"content": [{"type": "text", "text": "found it"}]}
    runner, model, db = _runner(tmp_path, [{"text": "Small.", "tokens": 100},
                                           {"calls": [("a", "look", {})], "thinks": True, "tokens": 100}, {"text": "Big.", "thinks": True, "tokens": 200_000},
                                           {"text": "The owner asked for X; it was found."}, {"text": "Next."}], tools={"look": look})

    async def go():
        a = await runner.run("one", _quiet)
        assert runner.compacted is False and len(db.load_messages(runner._tenant_id, runner.session_id)) == 2, "a small conversation is left alone"
        b = await runner.run("two", _quiet)
        return a, b, await runner.run("three", _quiet)
    a, b, c = asyncio.run(go())
    assert (a.text, b.text, c.text) == ("Small.", "Big.", "Next.") and runner.compacted is True
    asked = model.sent[3]
    assert asked["tools"] == [] and "OWNER: one" in asked["messages"][0]["content"] and "ASSISTANT: Small." in asked["messages"][0]["content"]
    sent = model.sent[4]["messages"]
    assert len(sent) == 1 and sent[0]["content"][1] == {"type": "text", "text": "three"}, "notes, then the new message, and nothing replayed"
    notes = sent[0]["content"][0]["text"]
    assert notes.startswith(CONDENSED + "The owner asked for X; it was found.") and "OWNER: two" in notes and "RESULT: found it" in notes and "ASSISTANT: Big." in notes, "the last exchange rides along word for word"
    assert [e["kind"] for e in _events(tmp_path) if e["kind"] == "compact"] == ["compact"]
    db.close()


def _events(tmp_path: Path):
    import json as _json
    return [_json.loads(ln) for ln in (tmp_path / "j.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_reasoning_refused_by_the_models_maker_is_dropped_once_and_the_task_goes_on(tmp_path: Path):
    runner, model, db = _runner(tmp_path, [{"text": "One.", "thinks": True},
                                           RuntimeError('Anthropic stream HTTP 400: messages.1.content.0: Invalid `signature` in `thinking` block.'),
                                           {"text": "Two."}])

    async def go():
        await runner.run("one", _quiet)
        return await runner.run("two", _quiet)
    out = asyncio.run(go())
    assert out.status == "done" and out.text == "Two."
    assert model.sent[2]["messages"][1]["content"] == [{"type": "text", "text": "One."}]
    assert "repaired" in [e["kind"] for e in _events(tmp_path)]
    db.close()
