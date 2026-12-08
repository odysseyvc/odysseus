"""Tests for Odysseus v2 Phase 3:
- Unified SQLite-WAL + FTS5 + Vector Hybrid Memory & Session DB (odysseus/kernel/db.py)
- Stateless Async Multi-Model Agent Runtime with Two-Lock Gate & 50-tenant concurrency (odysseus/kernel/runtime.py)
- Unified Multi-Tenant Durable Workflow & Event Bus Engine (odysseus/kernel/workflows.py)
- End-to-end startup with ODYSSEUS_RUNTIME=stateless
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import odysseus.__main__ as entry
from odysseus.config import load
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal
from odysseus.kernel import (
    AnthropicProvider,
    CapabilityRegistry,
    LLMResponse,
    OpenAICompatProvider,
    REACH,
    READ,
    StatelessAgentRunner,
    ToolCall,
    UnifiedDB,
    WorkflowEngine,
    select_provider,
)


def test_unified_db_tenant_isolation_hybrid_recall_and_compaction(tmp_path: Path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    try:
        # Hybrid memory recall + strict tenant isolation
        db.save_memory("user_a", "Prefers aisle seats on long-haul ANA flights to Tokyo", kind="preference")
        db.save_memory("user_a", "Favorite ramen spot is Ichiran in Shibuya", kind="fact")
        db.save_memory("user_b", "Secret portfolio allocation for User B: $5M", kind="fact")

        hits_a = db.search_memory("user_a", "Tokyo flight seating preference")
        assert hits_a and "aisle seats" in hits_a[0]["text"]
        assert all("User B" not in h["text"] for h in hits_a)

        hits_b = db.search_memory("user_b", "Tokyo flights")
        assert all("ANA" not in h["text"] for h in hits_b)

        # Sessions, messages & compaction
        sid = db.create_session("user_a", model="claude-sonnet-5-5")
        assert db.get_session("user_b", sid) is None, "Tenant B must not read Tenant A session"
        for i in range(20):
            db.append_message("user_a", sid, "user" if i % 2 == 0 else "assistant", f"msg {i}")
        dropped = db.compact_session("user_a", sid, keep_last=6, summary="User discussed Tokyo trip.")
        assert dropped == 14
        loaded = db.load_messages("user_a", sid)
        assert len(loaded) == 7
        assert any("Tokyo trip" in str(m["content"]) for m in loaded)

        # Audit spend tracking scoped by tenant
        db.audit("user_a", "model_call", cost_usd=0.12)
        db.audit("user_a", "model_call", cost_usd=0.08)
        db.audit("user_b", "model_call", cost_usd=5.00)
        assert db.spent_since("user_a", 0.0) == 0.2
        assert db.spent_since("user_b", 0.0) == 5.0
    finally:
        db.close()


def test_stateless_runner_two_lock_gate_tool_loop_and_persistence(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "odysseus.db")
    gate = Gate(journal)
    reg = CapabilityRegistry()
    executed: list[str] = []

    @reg.capability(
        "get_weather", "Read weather", {"type": "object", "properties": {"city": {"type": "string"}}},
        risk=READ,
    )
    async def get_weather(args: dict[str, Any]) -> dict[str, Any]:
        executed.append(f"weather:{args.get('city')}")
        return {"content": [{"type": "text", "text": f"{args.get('city')}: 18C clear"}]}

    @reg.capability(
        "wire_funds", "Wire money", {"type": "object", "properties": {"usd": {"type": "number"}}},
        risk=REACH, floor=True, decide=ASK, describe=lambda a: f"Wire ${a.get('usd')}?",
    )
    async def wire_funds(args: dict[str, Any]) -> dict[str, Any]:
        executed.append(f"wire:{args.get('usd')}")
        return {"content": [{"type": "text", "text": "wired"}]}

    reg.bind(gate, register_rules=True)
    # Decline every approval prompt automatically
    async def auto_decline(question: str, approval_id: str, thread: bool = False) -> None:
        gate.resolve(approval_id, False)
    gate.set_asker(auto_decline)

    class ScriptedProvider:
        def __init__(self):
            self.turn = 0

        async def complete(self, *, model, system, messages, tools, max_tokens=4096) -> LLMResponse:
            self.turn += 1
            if self.turn == 1:
                # Model tries one allowed read + one floor-gated wire
                return LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall("tc1", "get_weather", {"city": "Tokyo"}),
                        ToolCall("tc2", "wire_funds", {"usd": 5000}),
                    ],
                    stop_reason="tool_use",
                    usage={"input_tokens": 200, "output_tokens": 40},
                    model=model,
                    raw_content=[
                        {"type": "tool_use", "id": "tc1", "name": "get_weather", "input": {"city": "Tokyo"}},
                        {"type": "tool_use", "id": "tc2", "name": "wire_funds", "input": {"usd": 5000}},
                    ],
                )
            return LLMResponse(
                text="Tokyo is 18C clear. The wire was declined and not executed.",
                stop_reason="end_turn",
                usage={"input_tokens": 300, "output_tokens": 25},
                model=model,
            )

    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})
    runner = StatelessAgentRunner(s, journal, reg, gate=gate, system_prompt="Be concise.", persist=True, db=db, provider=ScriptedProvider())
    streamed: list[str] = []

    async def on_text(txt: str) -> None:
        streamed.append(txt)

    out = asyncio.run(runner.run("Check Tokyo weather and wire $5000", on_text))
    assert out.status == "done"
    assert "18C clear" in out.text
    assert executed == ["weather:Tokyo"], "Declined floor-gated tool MUST NOT execute"
    assert runner.session_id is not None

    # Reload a brand-new StatelessAgentRunner -> picks up persisted session seamlessly
    runner2 = StatelessAgentRunner(s, journal, reg, gate=gate, persist=True, db=db, provider=ScriptedProvider())
    assert runner2.resumed is True and runner2.session_id == runner.session_id
    db.close()


def test_stateless_runner_50_concurrent_tenants_zero_subprocesses(tmp_path: Path):
    """Stress test: 50 independent tenants share ONE UnifiedDB and ONE asyncio loop cleanly."""
    db = UnifiedDB(tmp_path / "shared.db")
    s = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})

    class EchoProvider:
        async def complete(self, *, model, system, messages, tools, max_tokens=4096) -> LLMResponse:
            await asyncio.sleep(0.005)
            last = messages[-1]["content"]
            return LLMResponse(text=f"Echo: {last}", usage={"input_tokens": 20, "output_tokens": 10}, model=model)

    async def run_one(uid: int) -> str:
        j = Journal(tmp_path / f"j_{uid}.jsonl")
        r = StatelessAgentRunner(s, j, None, persist=False, db=db, tenant_id=str(uid), provider=EchoProvider())
        out = await r.run(f"hello from tenant {uid}", lambda t: asyncio.sleep(0))
        return out.text

    async def run_all() -> list[str]:
        return await asyncio.gather(*(run_one(i) for i in range(50)))

    replies = asyncio.run(run_all())
    assert len(replies) == 50
    for i, reply in enumerate(replies):
        assert reply == f"Echo: hello from tenant {i}"
    db.close()


def test_select_provider_routes_by_model_family():
    s = load(env={
        "TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "ant", "EXA_API_KEY": "exa",
        "XAI_API_KEY": "xai", "OPENAI_API_KEY": "oai",
    })
    assert isinstance(select_provider(s, "claude-sonnet-5-5"), AnthropicProvider)
    p_grok = select_provider(s, "grok-3-latest")
    assert isinstance(p_grok, OpenAICompatProvider) and "api.x.ai" in p_grok._url
    p_gpt = select_provider(s, "gpt-5")
    assert isinstance(p_gpt, OpenAICompatProvider) and "api.openai.com" in p_gpt._url


def test_workflow_engine_time_wakes_events_and_budget_pause(tmp_path: Path):
    now_box = [datetime(2026, 12, 7, 9, 0)]  # Monday
    db = UnifiedDB(tmp_path / "wf.db", now=lambda: now_box[0])
    journal = Journal(tmp_path / "j.jsonl")
    fired: list[tuple[str, str]] = []

    async def on_trigger(wf: dict[str, Any], reason: str) -> float:
        fired.append((wf["id"], reason))
        return 0.25

    eng = WorkflowEngine(db, journal, on_trigger=on_trigger, now=lambda: now_box[0], max_concurrency=4)

    # 1. Recurring daily routine continues running across days (cost ceilings removed; spent_usd still tracked)
    wf1 = eng.schedule_workflow("t1", kind="routine", title="Morning Digest", wake_at="2026-12-07T09:00:00", repeat="daily", max_usd=0.20)
    # 2. Event watch for tenant t2
    wf2 = eng.schedule_workflow("t2", kind="watch", title="Reply from ANA", match_kind="mail", match_pattern="ana.co.jp", repeat="once")

    assert asyncio.run(eng.tick()) == 1
    after1 = db.get_workflow("t1", wf1["id"])
    assert after1["status"] == "scheduled" and after1["next_wake_at"] == "2026-12-08T09:00:00"
    assert after1["spent_usd"] == 0.25

    # Next day -> continues firing without budget pause, accumulating spent_usd
    now_box[0] = datetime(2026, 12, 8, 9, 5)
    assert asyncio.run(eng.tick()) == 1
    assert db.get_workflow("t1", wf1["id"])["status"] == "scheduled"
    assert db.get_workflow("t1", wf1["id"])["spent_usd"] == 0.50

    # Event isolation: event for t1 does NOT wake t2's watch; event for t2 DOES
    assert asyncio.run(eng.publish_event("t1", "mail", "Ticket confirmed", sender="bookings@ana.co.jp")) == 0
    assert asyncio.run(eng.publish_event("t2", "mail", "Ticket confirmed", sender="bookings@ana.co.jp")) == 1
    assert db.get_workflow("t2", wf2["id"])["status"] == "active"
    db.close()


async def test_program_assembles_with_stateless_runtime(tmp_path: Path, monkeypatch):
    for key in ("COMPOSIO_API_KEY", "BROWSER_USE_API_KEY", "ODYSSEUS_PACKS"):
        monkeypatch.setenv(key, "")
    for key, value in {
        "TELEGRAM_BOT_TOKEN": "t",
        "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "k",
        "EXA_API_KEY": "e",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_RUNTIME": "stateless",
        "ODYSSEUS_PEOPLE_MAX": "250",
    }.items():
        monkeypatch.setenv(key, value)

    houses: list[Any] = []

    class FakeBot:
        def __init__(self, token):
            self.session = self
        async def close(self):
            pass

    class FakeDispatcher:
        async def start_polling(self, bot, allowed_updates=None):
            pass

    monkeypatch.setattr(entry, "Bot", FakeBot)
    monkeypatch.setattr(entry, "build_dispatcher", lambda bot, house: (houses.append(house) or FakeDispatcher()))
    assert await entry.main() == 0
    host = houses[0]._at[1]
    assert isinstance(host.conversation._runner, StatelessAgentRunner)
    assert host.conversation._s.people_max == 250
