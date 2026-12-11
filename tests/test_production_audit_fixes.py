"""Unit tests for Production Audit #1 fixes:
- Apps.events_between() covering-window TTL cache + write invalidation
- Actionable billing/auth errors in StatelessAgentRunner & Conversation + tail read on init
- IntentToolRouter cache-order canonical stability & live tool coverage
- Scorecard exclusion of expired approval waits + compute_journal_scorecard / CLI --journal
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from odysseus import apps as apps_mod
from odysseus.apps import Apps
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.gate import Gate
from odysseus.journal import Journal, Ledger
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.runtime import LLMProvider, StatelessAgentRunner
from odysseus.kernel.scorecard import (
    compute_journal_scorecard,
    compute_scorecard,
    format_journal_scorecard,
)
from odysseus.memory import MemoryStore


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_token="t",
        owner_id=1,
        exa_api_key="e",
        anthropic_api_key="k",
        data_dir=tmp_path,
        stop_grace_s=0.1,
    )


class _CalBackend:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.items = items if items is not None else [
            {
                "id": "e1",
                "summary": "Morning Standup",
                "start": {"dateTime": "2026-12-11T10:15:00+05:30"},
                "end": {"dateTime": "2026-12-11T10:45:00+05:30"},
            },
            {
                "id": "e2",
                "summary": "Late Sync",
                "start": {"dateTime": "2026-12-11T15:00:00+05:30"},
                "end": {"dateTime": "2026-12-11T16:00:00+05:30"},
            },
        ]

    def execute(self, slug: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((slug, dict(arguments)))
        if slug == "GOOGLECALENDAR_EVENTS_LIST":
            return {"items": list(self.items)}
        return {"id": "created_1"}

    def connected(self) -> dict[str, bool]:
        return {"gmail": True, "googlecalendar": True}

    def connect_link(self, toolkit: str) -> str:
        return f"https://connect.example/{toolkit}"


# --- 1. Apps.events_between covering-window TTL cache & write invalidation ----------------------


def test_apps_events_between_cache_hit_overlap_ttl_and_write_invalidation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clock = [1000.0]
    monkeypatch.setattr(apps_mod.time, "monotonic", lambda: clock[0])

    backend = _CalBackend()
    journal = Journal(tmp_path / "j.jsonl")
    apps = Apps(backend, journal, now=lambda: datetime(2026, 12, 11, 8, 0), tz="Asia/Kolkata")
    apps.events_cache_ttl_s = 300.0

    async def _run() -> None:
        # Wider window [09:00, 17:00] misses cache and fetches from backend
        all_day = await apps.events_between(datetime(2026, 12, 11, 9, 0), datetime(2026, 12, 11, 17, 0))
        assert [e["id"] for e in all_day] == ["e1", "e2"]
        assert len(backend.calls) == 1

        # Sub-window [10:00, 11:00] hits cache (0 extra calls) and filters down to e1 only
        sub = await apps.events_between(datetime(2026, 12, 11, 10, 0), datetime(2026, 12, 11, 11, 0))
        assert [e["id"] for e in sub] == ["e1"]
        assert len(backend.calls) == 1

        # Non-covered window [17:00, 20:00] misses cache
        await apps.events_between(datetime(2026, 12, 11, 17, 0), datetime(2026, 12, 11, 20, 0))
        assert len(backend.calls) == 2

        # calendar_create invalidates cache immediately
        h = apps.handlers()
        await h["calendar_create"]({"title": "Quick Chat", "start": "2026-12-11T10:00", "duration_minutes": 15})
        assert len(backend.calls) == 3
        await apps.events_between(datetime(2026, 12, 11, 10, 0), datetime(2026, 12, 11, 11, 0))
        assert len(backend.calls) == 4

        # Advancing clock past TTL expires cache
        clock[0] += 301.0
        await apps.events_between(datetime(2026, 12, 11, 10, 0), datetime(2026, 12, 11, 11, 0))
        assert len(backend.calls) == 5

        # _fresh() invalidates cache as well
        await apps._fresh("e1")
        assert apps._events_cache == {}

    asyncio.run(_run())


# --- 2. Billing/Auth actionable error surfacing + tail-only Conversation.__init__ ------------------


class _CaptureChat:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def draft(self, _id: int, _text: str) -> None:
        return None

    async def ask(self, _text: str, _aid: str, thread: bool = False) -> None:
        return None


@pytest.mark.parametrize(
    ("exc_msg", "expected_detail", "expected_phrase"),
    [
        (
            'Anthropic stream HTTP 400: {"type":"error","error":{"type":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API."}}',
            "billing",
            "credit balance is depleted",
        ),
        (
            'Anthropic stream HTTP 401: {"type":"error","error":{"type":"authentication_error","message":"invalid_api_key"}}',
            "auth",
            "API key was rejected",
        ),
    ],
)
def test_billing_and_auth_errors_surface_actionably(
    tmp_path: Path, exc_msg: str, expected_detail: str, expected_phrase: str
):
    class _FailingProvider(LLMProvider):
        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None, cache=True):  # type: ignore[override]
            raise RuntimeError(exc_msg)

    journal = Journal(tmp_path / "journal.jsonl")
    gate = Gate(journal)
    runner = StatelessAgentRunner(
        _settings(tmp_path),
        journal,
        [],
        persist=False,
        gate=gate,
        provider=_FailingProvider(),
        tenant_id="1",
    )
    conv = Conversation(_settings(tmp_path), journal, Ledger(journal), runner, MemoryStore(tmp_path / "memory"), gate=gate)
    chat = _CaptureChat()

    async def _run() -> None:
        await conv.handle(1, "hello", chat)
        await conv.wait()

    asyncio.run(_run())
    assert any(expected_phrase in m for m in chat.sent), f"got sent={chat.sent}"
    end_rows = [r for r in journal.read_tail(50) if r.get("kind") == "task_end"]
    assert end_rows and end_rows[-1].get("detail") == expected_detail


def test_conversation_init_uses_read_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    journal = Journal(tmp_path / "journal.jsonl")
    journal.write("task_end", status="done", cost_usd=0.01)

    called_tail = False
    orig_tail = Journal.read_tail

    def _forbid_full_read(self: Journal):  # type: ignore[no-untyped-def]
        raise AssertionError("Conversation.__init__ should call read_tail, not read()")

    def _spy_tail(self: Journal, limit: int = 1000):  # type: ignore[no-untyped-def]
        nonlocal called_tail
        called_tail = True
        return orig_tail(self, limit)

    monkeypatch.setattr(Journal, "read", _forbid_full_read)
    monkeypatch.setattr(Journal, "read_tail", _spy_tail)

    class _StubRunner:
        session_id = "s1"
        context_tokens = 0
        compacted = False
        stuck_why = ""
        day_room = None
        resumed = False
        estimate = 0.0

        def within(self, _l: Any, _w: Any) -> None:
            return None

    ledger = Ledger.__new__(Ledger)
    Conversation(_settings(tmp_path), journal, ledger, _StubRunner(), MemoryStore(tmp_path / "memory"))
    assert called_tail is True


# --- 3. IntentToolRouter canonical cache order & live tool coverage ------------------------------


def _make_catalog(extra: list[str] | None = None) -> list[dict[str, Any]]:
    names = [
        "web_search", "web_search_many", "web_read", "recall", "remember", "note", "schedule",
        "skill_read", "session_search", "tool_result_read", "bundle_propose", "bundle_execute",
        "canvas_render", "clarify", "run_code", "drive_put", "kept_file", "template",
        "app_find", "app_run", "app_run_many", "x_find", "x_run", "mail_search", "mail_read",
        "calendar_list", "attio_find", "attio_run", "page_check", "checkin_list", "list_schedule",
        "rule_keep",
    ]
    if extra:
        names.extend(extra)
    return [{"name": n, "description": f"Tool {n}", "schema": {"type": "object"}} for n in dict.fromkeys(names)]


def test_router_covers_live_tools_and_preserves_canonical_order():
    router = IntentToolRouter(threshold=10, max_tools=24)
    catalog = _make_catalog()

    # Core tools always present even on unmatched prompt
    scoped_core, _dec0 = router.route("hi", catalog)
    core_names = [s["name"] for s in scoped_core]
    assert {"skill_read", "session_search", "tool_result_read"}.issubset(set(core_names))

    # Python/file prompt includes run_code
    scoped_code, _ = router.route("run a python script on the csv file", catalog)
    assert "run_code" in {s["name"] for s in scoped_code}

    # App/sheet prompt includes app_find / app_run
    scoped_app, _ = router.route("check the google sheet via connected app integration", catalog)
    assert {"app_find", "app_run"}.issubset({s["name"] for s in scoped_app})

    # X research prompt includes x_find / x_run
    scoped_x, _ = router.route("compare trending posts on x.com today", catalog)
    assert {"x_find", "x_run"}.issubset({s["name"] for s in scoped_x})

    # Cache-order invariance: Turn 1 and Turn 2 with same unlocked + history tools keep identical order
    unlocked_a = {"x_find", "run_code"}
    hist_a = [{"role": "assistant", "content": [{"type": "tool_use", "name": "app_run"}]}]
    s1, _ = router.route("hello", catalog, unlocked=unlocked_a, history_messages=hist_a)
    s2, _ = router.route("hello", catalog, unlocked={"app_run", "run_code"}, history_messages=[{"role": "assistant", "content": [{"type": "tool_use", "name": "x_find"}]}])
    names1 = [s["name"] for s in s1]
    names2 = [s["name"] for s in s2]
    assert names1 == names2
    # All non-meta tools before find_capability are canonically sorted
    assert names1[:-1] == sorted(names1[:-1])


# --- 4. Scorecard expired-approval exclusion & journal scorecard --------------------------------


def test_scorecard_excludes_expired_waits_and_summarizes_journal(tmp_path: Path):
    obs = [
        {
            "name": "mcp__odysseus__run_code",
            "type": "TOOL",
            "startTime": "2026-12-11T00:00:00Z",
            "endTime": "2026-12-11T00:30:01Z",
            "output": "The owner did not answer in time. It was not done.",
        },
        {
            "name": "mcp__odysseus__web_search",
            "type": "TOOL",
            "startTime": "2026-12-11T00:00:00Z",
            "endTime": "2026-12-11T00:00:02Z",
            "output": "ok",
        },
    ]
    report = compute_scorecard(obs)
    assert report["approval_expired_count"] == 1
    assert [r["tool"] for r in report["slowest_tools"]] == ["web_search"]

    now = time.time()
    records = [
        {"ts": now - 60, "kind": "task_end", "status": "done", "cost_usd": 0.25, "seconds": 12.0, "first_word_s": 2.4},
        {"ts": now - 30, "kind": "task_end", "status": "done", "cost_usd": 0.15, "seconds": 4.0, "first_word_s": 1.1},
        {"ts": now - 50, "kind": "model_call", "tokens_in": 100, "tokens_cache_read": 900, "tokens_cache_write": 0},
        {"ts": now - 40, "kind": "tool", "name": "mail_search", "ok": True},
        {"ts": now - 35, "kind": "gate", "verdict": "asked", "tool": "mail_send"},
        {"ts": now - 34, "kind": "gate", "verdict": "approved", "tool": "mail_send"},
    ]
    jrep = compute_journal_scorecard(records, days=7, now_ts=now)
    assert jrep["total_tasks"] == 2
    assert jrep["cost_usd"] == 0.4
    assert jrep["p50_s"] == 4.0 and jrep["p90_s"] == 12.0
    assert jrep["cache_hit_pct"] == 90.0
    assert jrep["gate_asked"] == 1 and jrep["gate_approved"] == 1
    text = format_journal_scorecard(jrep, days=7)
    assert "90.0%" in text and "mail_search" in text

    jpath = tmp_path / "j.jsonl"
    jpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "scripts/trace_scorecard.py", "--journal", str(jpath), "--days", "7"],
        capture_output=True, text=True, check=True,
    )
    assert "Prompt cache hit: **90.0%**" in proc.stdout
