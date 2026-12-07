"""Regression tests reproducing real production failures found in Dec 7 live Telegram/WhatsApp traces & VPS journals."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from odysseus.apps import AppError, Apps, format_events
from odysseus.config import Settings
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.registry import READ, CapabilityRegistry, CapabilitySpec
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner, ToolCall, sound


def test_sound_merges_consecutive_user_messages_preventing_400_session_brick():
    """Reproduces Dec 7 live bug: failed turn left an orphan user message, bricking 'Hey' with HTTP 400."""
    broken = [
        {"role": "user", "content": "Find nearest Zolos to ARTGarage"},
        {"role": "assistant", "content": [{"type": "text", "text": "Here are the closest Zolos."}]},
        {"role": "user", "content": "Only give me the ones that are Unisex"},
        {"role": "user", "content": "Hey"},
    ]
    fixed = sound(broken)
    # Strictly alternating user -> assistant -> user (merged)
    assert [m["role"] for m in fixed] == ["user", "assistant", "user"]
    merged_text = " ".join(b.get("text", "") for b in fixed[-1]["content"])
    assert "Only give me the ones that are Unisex" in merged_text
    assert "Hey" in merged_text


def test_router_preserves_historical_tools_and_runner_recovers_from_http_400(tmp_path: Path):
    """Reproduces Dec 7 live bug: follow-up turn without keywords MUST keep Turn-1 tool_use schemas declared."""
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "journal.jsonl")
    settings = Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        tool_routing=True,
    )

    async def _ok(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": "ok"}]}

    reg = CapabilityRegistry()
    # Register 22 tools so IntentToolRouter activates (> 16)
    tool_names = [
        "web_search", "web_read", "recall", "remember", "note", "schedule",
        "bundle_propose", "bundle_execute", "canvas_render",
        "mail_search", "mail_read", "mail_send", "mail_draft",
        "calendar_list", "calendar_create", "browser_open", "browser_act",
        "phone_call", "card_create", "goal_create", "kg_query", "attio_find",
    ]
    for tn in tool_names:
        reg.register(CapabilitySpec(
            name=tn, description=f"Tool {tn}", schema={"type": "object", "properties": {}}, handler=_ok, risk=READ
        ))

    seen_tools_by_call: list[set[str]] = []
    call_idx = 0

    class _StrictAnthropicLikeProvider:
        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
            nonlocal call_idx
            call_idx += 1
            declared = {t["name"] for t in tools}
            seen_tools_by_call.append(declared)

            # Enforce strict Anthropic API rule: every historical tool_use name MUST be in `tools`,
            # AND roles MUST strictly alternate user/assistant!
            for i in range(1, len(messages)):
                if messages[i]["role"] == messages[i - 1]["role"]:
                    raise RuntimeError("Anthropic HTTP 400: consecutive messages with same role")
            for m in messages:
                if isinstance(m.get("content"), list):
                    for b in m["content"]:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            if b["name"] not in declared:
                                raise RuntimeError(f"Anthropic HTTP 400: tool_use references undeclared tool {b['name']}")

            if call_idx == 1:
                # Turn 1 calls browser_open
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall(id="t1", name="browser_open", arguments={})],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": "t1", "name": "browser_open", "input": {}}],
                )
            if call_idx == 2:
                return LLMResponse(text="Found 5 Zolos near ARTGarage.", stop_reason="end_turn")
            if call_idx == 3:
                # Simulate an unexpected 400 on first attempt of Turn 2 -> runner must auto-recover and retry!
                raise RuntimeError("Anthropic stream HTTP 400: invalid thinking signature")
            return LLMResponse(text="Here are the unisex ones: Zolo Platinum City.", stop_reason="end_turn")

    runner = StatelessAgentRunner(
        settings, journal, reg, system_prompt="Be concise.", persist=True, db=db, provider=_StrictAnthropicLikeProvider()
    )

    out1 = asyncio.run(runner.run("Open https://zolostays.com and find nearest Zolos to ARTGarage", lambda _t: asyncio.sleep(0)))
    assert out1.status == "done"

    # Follow-up message with ZERO browser/URL keywords -> MUST still declare `browser_open` AND recover from 400!
    out2 = asyncio.run(runner.run("Only give me the ones that are Unisex", lambda _t: asyncio.sleep(0)))
    assert out2.status == "done"
    assert "Zolo Platinum City" in out2.text
    assert "browser_open" in seen_tools_by_call[2]  # Historical tool preserved!

    # Subsequent "Hey" MUST succeed cleanly too!
    out3 = asyncio.run(runner.run("Hey", lambda _t: asyncio.sleep(0)))
    assert out3.status == "done"
    db.close()


def test_format_events_shows_organizer_creator_and_rsvp_status():
    """Reproduces Dec 7 live trace [33]: calendar_list must expose organizer and owner's RSVP status."""
    payload = {
        "items": [
            {
                "id": "ev1",
                "summary": "Aaryaman <> Debarun Weekly Sync",
                "start": {"dateTime": "2026-12-07T15:00:00+05:30"},
                "end": {"dateTime": "2026-12-07T15:30:00+05:30"},
                "organizer": {"email": "aaryaman@fund.vc", "displayName": "Aaryaman"},
                "attendees": [
                    {"email": "aaryaman@fund.vc", "responseStatus": "accepted"},
                    {"email": "debarun@fund.vc", "self": True, "responseStatus": "needsAction"},
                ],
            },
            {
                "id": "ev2",
                "summary": "Focus Block",
                "start": {"dateTime": "2026-12-07T17:00:00+05:30"},
                "end": {"dateTime": "2026-12-07T18:00:00+05:30"},
                "organizer": {"email": "debarun@fund.vc", "self": True},
            },
        ]
    }
    text = format_events(payload)
    assert "[by Aaryaman]" in text
    assert "[RSVP: needsAction]" in text
    assert "[by you]" in text


def test_apps_call_fails_fast_on_permanent_4xx_and_retries_transient(tmp_path: Path):
    """Permanent 400/404 mail_read errors fail on attempt 1 with helpful hint; transient network errors still retry."""
    journal = Journal(tmp_path / "j.jsonl")

    class _FakeBackend:
        def __init__(self, exc_factory):
            self.calls = 0
            self._exc = exc_factory

        def execute(self, slug, args, *rest):
            self.calls += 1
            err = self._exc(self.calls)
            if err is not None:
                raise err
            return {"ok": True}

    # 1. Permanent 404 on mail_read -> MUST NOT retry 3x!
    b404 = _FakeBackend(lambda _n: RuntimeError('{"error": {"code": 404, "message": "Requested entity was not found."}}'))
    apps404 = Apps(b404, journal)
    apps404.retry_wait_s = 0.0
    with pytest.raises(AppError) as ei:
        asyncio.run(apps404._call("mail_read", "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", {"message_id": "bad"}))
    assert b404.calls == 1
    assert "message_id" in str(ei.value)

    # 2. Transient ConnectionError on calendar_list -> STILL retries and succeeds on attempt 2!
    bnet = _FakeBackend(lambda n: ConnectionError("APIConnectionError: Connection error.") if n == 1 else None)
    apps_net = Apps(bnet, journal)
    apps_net.retry_wait_s = 0.0
    res = asyncio.run(apps_net._call("calendar_list", "GOOGLECALENDAR_EVENTS_LIST", {}))
    assert res == {"ok": True}
    assert bnet.calls == 2
