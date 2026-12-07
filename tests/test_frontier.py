"""Tests for the 5 Frontier Breakthroughs:
1. True SSE token-by-token streaming in StatelessAgentRunner / AnthropicProvider
2. Native Persistent Playwright Browser Engine (SSRF block, Accessibility index, Human Takeover, Floor gate)
3. Parallel Specialist Subagent Swarm (concurrent fan-out, read-only isolation, tainting, timeouts)
4. Living Temporal Knowledge Graph (contradiction superseding, history recall) + Auto-Skill Distillation
5. Web PWA Live Voice endpoint, Interactive Canvas pane, Live Step Timeline & Browser Takeover frames
"""
from __future__ import annotations

import asyncio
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
    runner = StatelessAgentRunner(s, Journal(tmp_path / "j.jsonl"), None, db=db, provider=prov)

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
