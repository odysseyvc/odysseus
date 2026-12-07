"""Sprint A tests: Intent-Scoped Tool Router, mid-run find_capability expansion with Two-Lock Gate preservation, and UnifiedBrain."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from odysseus.config import Settings, load
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.goals import GoalStore
from odysseus.journal import Journal
from odysseus.kernel.brain import CHIEF_OF_STAFF_VOICE, GOLDEN_JOBS, UnifiedBrain
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.registry import CHANGE, REACH, READ, CapabilityRegistry, CapabilitySpec
from odysseus.kernel.router import FIND_CAPABILITY_NAME, IntentToolRouter
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner, ToolCall


def _fake_catalog() -> list[dict[str, Any]]:
    names = [
        ("web_search", "Search the public web"),
        ("web_read", "Read a webpage"),
        ("recall", "Recall past memories"),
        ("remember", "Save a lasting fact"),
        ("note", "Save an ephemeral note"),
        ("schedule", "Schedule a reminder or routine"),
        ("bundle_propose", "Propose an atomic multi-step action bundle"),
        ("bundle_execute", "Execute an approved action bundle"),
        ("canvas_render", "Render an interactive HTML canvas"),
        ("mail_search", "Search Gmail inbox"),
        ("mail_read", "Read an email thread"),
        ("mail_send", "Send an email"),
        ("mail_draft", "Draft an email reply"),
        ("calendar_list", "List calendar events"),
        ("calendar_create", "Create a calendar invite"),
        ("calendar_move", "Reschedule a calendar event"),
        ("browse", "Legacy cloud browser"),
        ("browser_open", "Open a URL in native persistent Playwright browser"),
        ("browser_act", "Click or type in native browser"),
        ("browser_snapshot", "Read numbered DOM elements"),
        ("phone_call", "Place a live outbound phone call"),
        ("phone_status", "Check live call status"),
        ("phone_hangup", "End an active phone call"),
        ("card_create", "Mint a capped single-use virtual card"),
        ("card_close", "Close a virtual card"),
        ("card_list", "List active virtual cards"),
        ("finance_balances", "Read bank balances"),
        ("finance_subscriptions", "List recurring subscriptions"),
        ("goal_create", "Create a multi-day goal"),
        ("goal_list", "List open goals"),
        ("goal_update", "Update a goal"),
        ("kg_upsert", "Upsert entity relation in temporal knowledge graph"),
        ("kg_query", "Query temporal knowledge graph"),
        ("spawn_agents", "Run parallel read-only specialist swarm"),
        ("ask_grok", "Real-time X and breaking news via Grok"),
        ("a2a_negotiate", "Negotiate with another agent via signed A2A"),
        ("device_status", "Check local Mac/Windows companion status"),
        ("device_act", "Run action on local desktop"),
        ("image_generate", "Generate an image"),
        ("video_generate", "Generate a short video"),
        ("attio_find", "Find records in Attio CRM"),
        ("round_maths", "Compute VC cap table dilution"),
    ]
    return [
        {"name": n, "description": d, "schema": {"type": "object", "properties": {}}}
        for n, d in names
    ]


def test_router_passes_small_catalog_untouched():
    router = IntentToolRouter(threshold=16, max_tools=16)
    small = _fake_catalog()[:8]
    scoped, dec = router.route("check my email", small)
    assert not dec.routed
    assert len(scoped) == 8
    assert dec.saved_tools == 0


def test_router_scopes_large_catalog_precisely_and_dedups_legacy_browser():
    router = IntentToolRouter(threshold=16, max_tools=16)
    catalog = _fake_catalog()
    assert len(catalog) == 42

    # Mail query -> includes mail_* + core, excludes phone/finance/crm/legacy browse
    scoped, dec = router.route("Check my unread Gmail threads from Sarah and draft a reply", catalog)
    names = {t["name"] for t in scoped}
    assert dec.routed
    assert "mail" in dec.domains
    assert {"mail_search", "mail_read", "mail_draft", FIND_CAPABILITY_NAME}.issubset(names)
    assert "phone_call" not in names
    assert "card_create" not in names
    assert "attio_find" not in names
    assert len(dec.selected_names) <= 16
    assert dec.saved_tools >= 26
    assert dec.estimated_tokens_saved >= 3000

    # Browser query -> prefers canonical browser_open over legacy browse
    scoped_b, dec_b = router.route("Open https://resy.com and reserve a table for two at 8pm", catalog)
    names_b = {t["name"] for t in scoped_b}
    assert "browser" in dec_b.domains
    assert "browser_open" in names_b
    assert "browse" not in names_b
    assert "browse" in dec_b.suppressed_duplicates


def test_stateless_runner_dynamic_find_capability_unlock_respects_two_lock_gate(tmp_path: Path):
    """Model starts with scoped tools, unlocks `phone_call` via `find_capability`, and Gate STILL asks/blocks."""
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "journal.jsonl")
    settings = Settings(
        telegram_token="tok",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        tool_routing=True,
    )

    called: list[str] = []

    async def _ok(args: dict[str, Any]) -> dict[str, Any]:
        called.append(str(args))
        return {"content": [{"type": "text", "text": "ok"}]}

    reg = CapabilityRegistry()
    # Populate 22 tools so routing activates (> 16)
    for item in _fake_catalog()[:25]:
        name = item["name"]
        if name == "phone_call":
            reg.register(CapabilitySpec(
                name=name,
                description=item["description"],
                schema=item["schema"],
                handler=_ok,
                risk=REACH,
                floor=True,
                never_cover=True,
                decide=ASK,
                describe=lambda a: f"Call {a.get('to', '')}?",
            ))
        else:
            reg.register(CapabilitySpec(
                name=name,
                description=item["description"],
                schema=item["schema"],
                handler=_ok,
                risk=READ,
            ))

    asked_prompts: list[str] = []
    gate = Gate(journal)
    reg.bind(gate, register_rules=True)

    async def _ask_deny(approval: Any) -> None:
        asked_prompts.append(approval.text)
        gate.resolve(approval.id, False)

    gate.set_asker(_ask_deny)

    seen_tool_lists: list[set[str]] = []

    class _ScriptedProvider:
        def __init__(self) -> None:
            self.step = 0

        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
            self.step += 1
            seen_tool_lists.append({t["name"] for t in tools})
            if self.step == 1:
                # Initially prompt was about email, so phone_call is NOT in active tools -> call find_capability
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall(id="c1", name=FIND_CAPABILITY_NAME, arguments={"query": "make phone call"})],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": "c1", "name": FIND_CAPABILITY_NAME, "input": {"query": "make phone call"}}],
                )
            if self.step == 2:
                # Now phone_call should be unlocked! Try calling it -> must hit Two-Lock Gate and be denied
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall(id="c2", name="phone_call", arguments={"to": "+14155550199"})],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": "c2", "name": "phone_call", "input": {"to": "+14155550199"}}],
                )
            return LLMResponse(text="Understood, I did not place the call.", stop_reason="end_turn")

    runner = StatelessAgentRunner(
        settings,
        journal,
        reg,
        gate=gate,
        system_prompt="Chief of Staff",
        persist=True,
        db=db,
        provider=_ScriptedProvider(),
    )

    replies: list[str] = []

    async def _on_text(t: str) -> None:
        replies.append(t)

    outcome = asyncio.run(runner.run("Check my unread Gmail messages", _on_text))
    assert outcome.status == "done"
    # Step 1: phone_call was routed out; find_capability was present
    assert "phone_call" not in seen_tool_lists[0]
    assert FIND_CAPABILITY_NAME in seen_tool_lists[0]
    # Step 2: phone_call was dynamically promoted into the active tool list
    assert "phone_call" in seen_tool_lists[1]
    # Two-Lock Gate MUST have intercepted phone_call and prevented execution!
    assert len(asked_prompts) == 1
    assert "+14155550199" in asked_prompts[0]
    assert called == []
    assert runner.last_route is not None and runner.last_route.routed
    db.close()


def test_unified_brain_memory_commitments_and_golden_scorecard(tmp_path: Path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "journal.jsonl")
    kg = KnowledgeGraph(db, "u1", journal)
    goals = GoalStore(tmp_path / "goals.json", journal)
    brain = UnifiedBrain(db, tenant_id="u1", knowledge=kg, goals=goals)

    # 1. Unified remember + recall across UnifiedDB and KnowledgeGraph
    res = brain.remember(
        "Owner prefers aisle seats on international flights",
        subject="Owner",
        predicate="prefers_seat",
        obj="aisle seat on international flights",
    )
    assert res["memory_id"].startswith("mem_")
    hits = brain.recall("aisle")
    sources = {h.source for h in hits}
    assert "memory" in sources
    assert "knowledge_graph" in sources

    # 2. Unified commitments across Workflows + Goals
    db.upsert_workflow("u1", kind="reminder", title="Renew passport before June", workflow_id="wf_1", next_wake_at="2026-12-20T09:00:00")
    goals.create("Book Kyoto spring trip", "Flights + ryokan + dinner reservations")
    commitments = brain.active_commitments()
    titles = {c["title"] for c in commitments}
    assert "Renew passport before June" in titles
    assert "Book Kyoto spring trip" in titles

    # 3. Golden-Job Reliability Scorecard
    brain.record_job_outcome("inbox_triage", success=True, latency_s=1.8, tools_used=2)
    brain.record_job_outcome("inbox_triage", success=True, latency_s=2.2, tools_used=3)
    brain.record_job_outcome("booking_errands", success=False, latency_s=14.0, tools_used=5, note="sold out")
    card = brain.golden_scorecard()
    assert card["total_runs"] == 3
    assert card["overall_success_rate"] == pytest.approx(0.667, abs=0.01)
    assert card["jobs"]["inbox_triage"]["success_rate"] == 1.0
    assert card["jobs"]["inbox_triage"]["avg_latency_s"] == 2.0
    assert card["jobs"]["booking_errands"]["success_rate"] == 0.0
    assert len(GOLDEN_JOBS) == 8
    assert "Chief of Staff" in CHIEF_OF_STAFF_VOICE
    db.close()


def test_config_tool_routing_toggle():
    base_env = {
        "TELEGRAM_BOT_TOKEN": "t",
        "OWNER_TELEGRAM_ID": "123",
        "ANTHROPIC_API_KEY": "a",
        "EXA_API_KEY": "e",
    }
    # Off unless asked for: a list of tools that changes between messages undoes the model's saved reading of its
    # instructions and the tie between its reasoning and the tools it was produced with.
    assert load(env=base_env).tool_routing is False
    assert load(env={**base_env, "ODYSSEUS_TOOL_ROUTING": "on"}).tool_routing is True
    assert load(env={**base_env, "ODYSSEUS_TOOL_ROUTING": "off"}).tool_routing is False
