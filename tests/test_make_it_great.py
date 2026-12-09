"""End-to-end tests for all 5 WhatsApp-first upgrades:
1. Resumable 24h approvals (`Gate.claim_deferred` + `StatelessAgentRunner.execute_approved_tool` + Lock-2)
2. Non-blocking async heavy-job handoff (`is_heavy_request` + `async_heavy_handoff`)
3. Zero-subprocess background runners (`routines.py` + `allowed_tools` parity) + Morning Brief + 402 alert
4. Auto People Graph (`PeopleGraphIndexer`) + 1-tap preference rule learning (`detect_owner_rule`)
5. Live Langfuse Trace Scorecard (`compute_scorecard` + `format_scorecard` + `/traces`)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from odysseus.config import Settings, load
from odysseus.conversation import Conversation, is_heavy_request
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.goals import GoalStore
from odysseus.journal import Journal, Ledger
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.morning import MorningBriefEngine
from odysseus.kernel.people_graph import PeopleGraphIndexer, detect_owner_rule
from odysseus.kernel.registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner
from odysseus.kernel.scorecard import compute_scorecard, format_scorecard
from odysseus.lapsed import Direct
from odysseus.memory import MemoryStore
from odysseus.owed import Owed
from odysseus.routines import make_draft_runner, make_routine_runner, make_triage_runner


class _Chat:
    def __init__(self):
        self.sent: list[str] = []
        self.asks: list[tuple[str, str]] = []
        self.choices: list[tuple[str, str, list[str]]] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def draft(self, draft_id: int, text: str) -> None:
        pass

    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
        self.asks.append((text, approval_id))

    async def choose(self, text: str, offer_id: str, options: list[str]) -> None:
        self.choices.append((text, offer_id, list(options)))


def _base_settings(tmp_path: Path, **extra: Any) -> Settings:
    return Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        stop_grace_s=0.1,
        **extra,
    )


async def test_resumable_24h_approval_survives_timeout_and_executes_once_via_lock2(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    deferred_path = tmp_path / "deferred.json"
    executed: list[dict[str, Any]] = []

    gate = Gate(journal, timeout_s=0.05, deferred_file=deferred_path, deferred_ttl_s=86400.0)
    gate.rule("mcp__odysseus__sheet_create", ASK, lambda a: f"Create sheet {a['title']}?")

    async def sheet_create(args: dict[str, Any]) -> dict[str, Any]:
        if not gate.guard("mcp__odysseus__sheet_create", args):
            return {"content": [{"type": "text", "text": "Blocked by Lock-2."}], "is_error": True}
        executed.append(dict(args))
        return {"content": [{"type": "text", "text": f"Created sheet {args['title']}"}]}

    reg = CapabilityRegistry()
    reg.register(CapabilitySpec(
        "sheet_create", "Create Google Sheet", {"type": "object"}, sheet_create, CHANGE,
        describe=lambda a: f"Create sheet {a.get('title', '')}?",
    ))

    s = _base_settings(tmp_path, runtime="stateless", tool_routing=False)
    db = UnifiedDB(tmp_path / "u.db")

    class _NoopProvider:
        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
            return LLMResponse(text="ok", tool_calls=[], stop_reason="end_turn", usage={}, model=model, raw_content=[{"type": "text", "text": "ok"}])

    runner = StatelessAgentRunner(s, journal, reg, gate=gate, db=db, provider=_NoopProvider(), persist=False)
    chat = _Chat()
    conv = Conversation(s, journal, Ledger(journal), runner, MemoryStore(tmp_path / "m"))
    conv.own_chat = chat

    async def asker(approval):
        await chat.ask(approval.text, approval.id)
    gate.set_asker(asker)

    # 1. Approval expires after timeout -> persisted cleanly to deferred.json
    approved, why, approval = await gate.ask("mcp__odysseus__sheet_create", {"title": "Sodium-ion Companies"})
    assert not approved and "24 hours" in why
    assert deferred_path.exists() and len(chat.asks) == 1
    aid = approval.id

    # 2. Simulate process restart: new Gate + Conversation loading same deferred_file
    gate2 = Gate(journal, timeout_s=5.0, deferred_file=deferred_path, deferred_ttl_s=86400.0)
    gate2.rule("mcp__odysseus__sheet_create", ASK, lambda a: f"Create sheet {a['title']}?")
    gate_holder = {"g": gate2}

    async def sheet_create_restarted(args: dict[str, Any]) -> dict[str, Any]:
        if not gate_holder["g"].guard("mcp__odysseus__sheet_create", args):
            return {"content": [{"type": "text", "text": "Blocked by Lock-2."}], "is_error": True}
        executed.append(dict(args))
        return {"content": [{"type": "text", "text": f"Created sheet {args['title']}"}]}

    reg2 = CapabilityRegistry()
    reg2.register(CapabilitySpec(
        "sheet_create", "Create Google Sheet", {"type": "object"}, sheet_create_restarted, CHANGE,
        describe=lambda a: f"Create sheet {a.get('title', '')}?",
    ))
    runner2 = StatelessAgentRunner(s, journal, reg2, gate=gate2, db=db, provider=_NoopProvider(), persist=False)
    chat2 = _Chat()
    conv2 = Conversation(s, journal, Ledger(journal), runner2, MemoryStore(tmp_path / "m"), gate=gate2)
    conv2.own_chat = chat2

    # Owner taps Approve hours later
    reply = await conv2.handle_decision(1, aid, True)
    assert reply == "Approved. Running it now..."
    await asyncio.sleep(0.05)
    assert executed == [{"title": "Sodium-ion Companies"}]
    assert any("Done (from your earlier approval of `sheet_create`): Created sheet Sodium-ion Companies" in m for m in chat2.sent)

    # 3. Second tap on same approval_id is one-time-use and safely ignored
    again = await conv2.handle_decision(1, aid, True)
    assert again == "This request is no longer waiting."
    assert len(executed) == 1
    db.close()


async def test_async_heavy_handoff_keeps_foreground_chat_responsive(tmp_path: Path):
    assert is_heavy_request("Build a spreadsheet of the top 20 sodium-ion battery companies worldwide")
    assert is_heavy_request("Do deep research comparing LFP and sodium-ion batteries")
    assert not is_heavy_request("Check my unread emails")
    assert not is_heavy_request("/morning")

    loaded = load(
        {"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e"},
        env_file=tmp_path / "none.env",
    )
    assert loaded.async_heavy_handoff is True
    assert loaded.morning_brief_at == "08:00"

    gate_hold = asyncio.Event()
    calls: list[tuple[str, bool]] = []

    class _MainRunner:
        session_id = "main"
        context_tokens = 100
        lost_session = False
        compacted = False
        stuck_why = ""
        day_room = None

        async def run(self, prompt, on_text, preamble=None, images=None):
            calls.append(("main", False))
            await on_text("Quick answer!")
            return SimpleNamespace(status="done", text="Quick answer!", cost_usd=0.01, turns=1, detail="", first_word_s=0.1, tokens={})

        async def forget_session(self):
            pass

    class _WorkerRunner:
        session_id = "bg"
        context_tokens = 100
        lost_session = False
        compacted = False
        stuck_why = ""
        day_room = None
        estimate = 0.0

        async def run(self, prompt, on_text, preamble=None, images=None):
            calls.append(("worker", True))
            await gate_hold.wait()
            return SimpleNamespace(status="done", text="Finished 20-company report.", cost_usd=0.05, turns=3, detail="", first_word_s=0.2, tokens={})

        async def forget_session(self):
            pass

        async def reset(self):
            pass

        async def stop(self):
            return True

    s = _base_settings(tmp_path, async_heavy_handoff=True)
    journal = Journal(tmp_path / "j.jsonl")
    conv = Conversation(s, journal, Ledger(journal), _MainRunner(), MemoryStore(tmp_path / "m"), worker=[_WorkerRunner()])
    chat = _Chat()

    await conv.handle(1, "Research and build a spreadsheet of top 20 battery startups", chat)
    await asyncio.sleep(0.02)
    assert any("On it — working on that in the background" in m for m in chat.sent)
    assert not conv.busy, "foreground chat stays unlocked while heavy task runs in background"

    # Quick follow-up message answers immediately while heavy job is still waiting
    await conv.handle(1, "What is 2 + 2?", chat)
    await conv.wait() if gate_hold.is_set() else await asyncio.sleep(0.05)
    assert any("Quick answer!" in m for m in chat.sent)

    gate_hold.set()
    await conv.wait()
    assert any("Finished 20-company report." in m for m in chat.sent)
    assert ("worker", True) in calls and ("main", False) in calls


async def test_stateless_background_runners_enforce_allowed_tools_and_zero_subprocesses(tmp_path: Path):
    s = _base_settings(tmp_path, runtime="stateless", tool_routing=False)
    journal = Journal(tmp_path / "j.jsonl")
    memory = MemoryStore(tmp_path / "m")
    db = UnifiedDB(tmp_path / "bg.db")

    async def _noop_tool(_args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": "ok"}]}

    reg = CapabilityRegistry()
    reg.register(CapabilitySpec("web_search", "Search", {"type": "object"}, _noop_tool, READ))
    reg.register(CapabilitySpec("mail_read", "Read mail", {"type": "object"}, _noop_tool, READ))
    reg.register(CapabilitySpec(
        "mail_send", "Send mail", {"type": "object"}, _noop_tool, CHANGE,
        describe=lambda a: f"Send email to {a.get('to', '')}?",
    ))

    run_routine = make_routine_runner(s, journal, reg, memory, db=db)
    draft = make_draft_runner(s, journal, reg, memory, db=db)
    triage = make_triage_runner(s, journal, reg, db=db)

    assert isinstance(run_routine.runner, StatelessAgentRunner)
    assert isinstance(draft.runner, StatelessAgentRunner)
    assert isinstance(triage.runner, StatelessAgentRunner)

    # Read-only allowed_tools MUST strip mutating mail_send tool
    assert "mail_send" not in run_routine.runner._tool_handlers
    assert "mail_send" not in triage.runner._tool_handlers
    assert "web_search" not in draft.runner._tool_handlers
    assert "mail_send" not in draft.runner._tool_handlers
    assert "mail_read" in triage.runner._tool_handlers
    db.close()


async def test_morning_brief_buttons_and_402_credit_alert(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    now_dt = datetime(2026, 12, 9, 8, 5)
    today_str = now_dt.date().isoformat()

    class _Apps:
        async def messages_for_code(self, q: str, limit: int = 15):
            return [
                {"id": "m1", "sender": "Aaryaman <aaryaman@acme.in>", "subject": "Follow-up on Series A"},
                {"id": "m2", "sender": "noreply@github.com", "subject": "Build passed"},
            ]

        async def events_between(self, a, b):
            return [
                {
                    "id": "e1",
                    "summary": "Founder Sync",
                    "start": {"dateTime": f"{today_str}T11:00:00+05:30"},
                    "end": {"dateTime": f"{today_str}T11:30:00+05:30"},
                    "organizer": {"displayName": "Priya Nair", "email": "priya@lumen.in"},
                    "attendees": [{"self": True, "responseStatus": "needsAction"}],
                }
            ]

    goals = GoalStore(tmp_path / "goals.json", journal)
    goals.create("Close Q4 fund docs", "Finalize legal docs", ["Review redlines"])
    owed = Owed(tmp_path / "owed.json", journal, send=lambda _t: asyncio.sleep(0))
    owed.note("owner", "Rohan", "Send term sheet")

    db = UnifiedDB(tmp_path / "pg.db")
    kg = KnowledgeGraph(db, "owner", journal)
    pg = PeopleGraphIndexer(kg)

    brief_eng = MorningBriefEngine(_Apps(), None, goals, owed, journal, now=lambda: now_dt, at="08:00", people_graph=pg)
    chat = _Chat()

    s = _base_settings(tmp_path, runtime="stateless", tool_routing=False)
    conv = Conversation(s, journal, Ledger(journal), SimpleNamespace(forget_session=lambda: asyncio.sleep(0)), MemoryStore(tmp_path / "m"))
    conv.morning = brief_eng
    conv.own_chat = chat

    await conv.handle(1, "/morning", chat)
    assert len(chat.choices) == 1
    brief_txt, offer_id, btns = chat.choices[0]
    assert "Morning Brief" in brief_txt and "Founder Sync" in brief_txt and "Needs reply (1)" in brief_txt
    assert btns == ["Draft replies", "Prep next call", "Clear noise"]
    # People Graph automatically captured sender + organizer from the Morning Brief pass
    assert "aaryaman@acme.in" in pg.compact_directory_block()
    assert "priya@lumen.in" in pg.compact_directory_block()

    # Tap button 1 ("Prep next call") -> maps cleanly and enqueues follow-up task
    picked = brief_eng.prompt_for_choice(offer_id, 1)
    assert picked is not None and "Founder Sync" in picked[0] and "Founder Sync" in picked[1]

    # HTTP 402 billing/credits alert via Direct.lapsed(..., reason="credits") fires once
    alerts: list[str] = []

    async def _send_alert(t: str) -> None:
        alerts.append(t)

    d = Direct(tmp_path / "lapsed.json", journal, _send_alert)
    d.lapsed("x", "X", reason="credits")
    d.lapsed("x", "X", reason="credits")
    await d.wait()
    assert len(alerts) == 1 and "HTTP 402" in alerts[0] and "/connect" not in alerts[0]
    db.close()


async def test_people_graph_preamble_and_1tap_rule_learning(tmp_path: Path):
    db = UnifiedDB(tmp_path / "kg.db")
    journal = Journal(tmp_path / "j.jsonl")
    kg = KnowledgeGraph(db, "owner", journal)
    pg = PeopleGraphIndexer(kg)

    pg.ingest_mail_headers([
        {"from": "Vikram Rao <vikram@induscap.com>", "subject": "Bridge round"},
        {"from": "no-reply@stripe.com", "subject": "Receipt"},
    ])
    pg.ingest_calendar_events([
        {"summary": "Coffee with Meera", "attendees": [{"displayName": "Meera Sen", "email": "meera@gmail.com"}]},
    ])
    block = pg.compact_directory_block()
    assert "Vikram Rao <vikram@induscap.com> (Induscap)" in block
    assert "Meera Sen <meera@gmail.com>" in block
    assert "stripe.com" not in block

    assert detect_owner_rule("Always keep replies under 3 bullets.") == "Always keep replies under 3 bullets."
    assert detect_owner_rule("Do I have any emails from Vikram?") is None
    assert detect_owner_rule("/status") is None

    s = _base_settings(tmp_path, runtime="stateless", tool_routing=False)
    mem = MemoryStore(tmp_path / "m")

    class _Runner:
        session_id = None
        context_tokens = 0
        lost_session = False
        compacted = False
        stuck_why = ""
        day_room = None

        async def run(self, prompt, on_text, preamble=None, images=None):
            pre = preamble(True) if preamble else ""
            assert "KNOWN PEOPLE" in pre and "vikram@induscap.com" in pre
            await on_text("Got it, under 3 bullets.")
            return SimpleNamespace(status="done", text="Got it, under 3 bullets.", cost_usd=0.01, turns=1, detail="", first_word_s=0.1, tokens={})

        async def forget_session(self):
            pass

    conv = Conversation(s, journal, Ledger(journal), _Runner(), mem)
    conv.people_graph = pg
    chat = _Chat()
    await conv.handle(1, "Always keep replies under 3 bullets.", chat)
    await conv.wait()
    assert any("Save this to memory?" in q and "Always keep replies under 3 bullets." in q for q, _ in chat.asks)
    db.close()


async def test_scorecard_computation_and_traces_command(tmp_path: Path):
    obs = [
        {"name": "task", "type": "AGENT", "startTime": "2026-12-08T10:00:00Z", "endTime": "2026-12-08T10:00:04Z", "output": "ok"},
        {"name": "task", "type": "AGENT", "startTime": "2026-12-08T11:00:00Z", "endTime": "2026-12-08T11:01:40Z", "output": "The approval timed out."},
        {"name": "ClaudeAgentSDK.ClaudeSDKClient.receive_response", "type": "AGENT", "startTime": "2026-12-08T12:00:00Z", "endTime": "2026-12-08T12:00:05Z"},
        {"name": "mcp__odysseus__research", "type": "TOOL", "startTime": "2026-12-08T11:00:01Z", "endTime": "2026-12-08T11:01:31Z", "level": "ERROR", "statusMessage": "TimeoutError: slow"},
    ]
    report = compute_scorecard(obs, [{"name": "status", "stringValue": "error"}])
    assert report["total_tasks"] == 2
    assert report["bg_runs"] == 1
    assert report["p50_s"] == 4.0 and report["p95_s"] == 100.0 and report["max_s"] == 100.0
    assert report["slowest_tools"][0]["tool"] == "research" and report["slowest_tools"][0]["max_s"] == 90.0
    assert report["error_count"] == 2 and report["timeout_count"] == 1 and report["approval_expired_count"] == 1

    rendered = format_scorecard(report, days=7)
    assert "Trace Scorecard (last 7d)" in rendered and "`research`: avg 90.0s" in rendered

    # /traces gracefully reports when Langfuse keys are not set
    s = _base_settings(tmp_path)
    j = Journal(tmp_path / "j.jsonl")
    conv = Conversation(s, j, Ledger(j), SimpleNamespace(), MemoryStore(tmp_path / "m"))
    chat = _Chat()
    await conv.handle(1, "/traces", chat)
    assert "trace logging is not configured yet" in chat.sent[-1]
