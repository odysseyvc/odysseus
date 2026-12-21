"""Unit tests for Track A live production hardening & compounding loop wiring."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import warnings

import pytest

from odysseus.apps import AppError, Apps
from odysseus.config import Settings
from odysseus.journal import Journal
from odysseus.kernel.anticipate import AnticipationEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.evolve import EvolutionEngine
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.nightly_evolution import NightlyEvolutionDaemon
from odysseus.kernel.providers.base import LLMResponse, ToolCall
from odysseus.kernel.runtime import StatelessAgentRunner
from odysseus.mcpapp import McpApp


def _settings(tmp_path):
    return Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        tool_routing=False,
    )


class _FlakyBackend:
    def __init__(self, exc_factory):
        self.exc_factory = exc_factory
        self.calls = []

    def execute(self, slug, args, *rest):
        self.calls.append((slug, dict(args), rest))
        res = self.exc_factory(len(self.calls), slug, args)
        if isinstance(res, BaseException):
            raise res
        if res is not None:
            return res
        return {"messages": []}

    def connected(self):
        return {"gmail": True, "googlecalendar": True}

    def accounts(self, kit):
        return []

    def connect_link(self, kit, *args):
        return "https://example.test/connect"


def test_apps_circuit_breaker_disconnected_and_restricted_scope(tmp_path):
    journal = Journal(tmp_path / "j.jsonl")
    backend = _FlakyBackend(
        lambda n, slug, args: RuntimeError("BadRequestError: 400 No active connection found for toolkit(s) 'googlecalendar' in this session.")
        if slug.startswith("GOOGLECALENDAR")
        else RuntimeError("403 Forbidden: Your Gmail connection uses a restricted scope.")
        if n <= 2
        else None
    )
    apps = Apps(backend, journal)

    # First call hits backend & trips circuit breaker for googlecalendar
    with pytest.raises(AppError, match="No active connection"):
        asyncio.run(apps._call("calendar_list", "GOOGLECALENDAR_EVENTS_LIST", {}))
    assert len(backend.calls) == 1

    # Second call short-circuits without hitting backend or spamming journal errors
    with pytest.raises(AppError, match="paused until reconnect"):
        asyncio.run(apps._call("calendar_list", "GOOGLECALENDAR_EVENTS_LIST", {}))
    assert len(backend.calls) == 1
    err_lines = [r for r in journal.read() if r.get("kind") == "tool" and not r.get("ok")]
    assert len(err_lines) == 1

    # Restricted scope trips gmail cooldown
    with pytest.raises(AppError, match="restricted scope"):
        asyncio.run(apps._call("mail_for_code", "GMAIL_FETCH_EMAILS", {"query": "x"}))
    assert len(backend.calls) == 2
    with pytest.raises(AppError, match="paused until reconnect"):
        asyncio.run(apps._call("mail_for_code", "GMAIL_FETCH_EMAILS", {"query": "x"}))
    assert len(backend.calls) == 2

    # reset_cooldowns clears gmail so the next call executes and succeeds
    apps.reset_cooldowns("gmail")
    res = asyncio.run(apps._call("mail_for_code", "GMAIL_FETCH_EMAILS", {"query": "x"}))
    assert res == {"messages": []}
    assert len(backend.calls) == 3
    # googlecalendar remains paused until reset
    with pytest.raises(AppError, match="paused until reconnect"):
        asyncio.run(apps._call("calendar_list", "GOOGLECALENDAR_EVENTS_LIST", {}))
    assert len(backend.calls) == 3


def test_messages_for_code_auto_retries_413_non_verbose(tmp_path):
    journal = Journal(tmp_path / "j.jsonl")

    def _behavior(n, slug, args):
        if n == 1:
            raise RuntimeError("APIStatusError: 413 The tool response payload is too large.")
        return {"messages": [{"id": "m1", "subject": "Recovered"}]}

    backend = _FlakyBackend(_behavior)
    apps = Apps(backend, journal)
    apps.mail_cache_ttl_s = 0.0

    rows = asyncio.run(apps.messages_for_code("from:example.com", limit=25, verbose=True))
    assert rows == [{"id": "m1", "subject": "Recovered"}]
    assert len(backend.calls) == 2
    assert backend.calls[0][1]["verbose"] is True
    assert backend.calls[1][1]["verbose"] is False
    assert backend.calls[1][1]["max_results"] == 10


def test_mcpapp_402_credit_cooldown_closes_coroutine(tmp_path):
    journal = Journal(tmp_path / "j.jsonl")
    calls = {"n": 0}

    class _OutOfCreditBackend:
        async def list_tools(self):
            return []

        async def call_tool(self, name, args):
            calls["n"] += 1
            raise RuntimeError("402 Payment Required: credits depleted")

    app = McpApp("x", _OutOfCreditBackend(), journal, spec={"title": "X", "url": "https://api.example.test"})

    with pytest.raises(AppError, match="credits depleted"):
        asyncio.run(app._call(app._b.call_tool("search", {})))
    assert calls["n"] == 1

    # Second call pauses immediately and emits no unawaited coroutine warning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(AppError, match="paused until cooldown expires"):
            asyncio.run(app._call(app._b.call_tool("search", {})))
    assert calls["n"] == 1
    assert not [w for w in caught if "was never awaited" in str(w.message)]


def test_anticipation_sqlite_dedup_and_prune_old(tmp_path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "j.jsonl")
    base_now = datetime(2026, 12, 22, 12, 0, 0)
    clock = {"t": base_now}

    ant1 = AnticipationEngine(db, "1", journal, daily_cap=1, now=lambda: clock["t"])
    # Fill daily cap with one pending proposal
    p1 = ant1.evaluate_signal("mail", "Urgent Thread", "Reply needed", urgency=0.8, fingerprint="fp1")
    assert p1["status"] == "pending"

    # Next signal gets suppressed and persisted once
    s1 = ant1.evaluate_signal("mail", "Newsletter Noise", "Skip me", urgency=0.6, fingerprint="fp_noise")
    assert s1["status"] == "suppressed" and s1["id"]

    # Simulate restart with fresh instance: SQLite dedup prevents duplicate suppressed rows
    ant2 = AnticipationEngine(db, "1", journal, daily_cap=1, now=lambda: clock["t"] + timedelta(minutes=10))
    s2 = ant2.evaluate_signal("mail", "Newsletter Noise", "Skip me", urgency=0.6, fingerprint="fp_noise")
    assert s2["status"] == "suppressed" and s2["id"] == ""

    with db._read_conn() as conn:
        sup_count = conn.execute("SELECT COUNT(*) FROM anticipation_proposals WHERE status = 'suppressed'").fetchone()[0]
    assert sup_count == 1

    # Insert an aged resolved proposal and expired dedup entry, advance clock 3 days
    clock["t"] = base_now + timedelta(days=3)
    with db._lock:
        db._conn.execute(
            "INSERT INTO anticipation_proposals(id, tenant_id, category, urgency, title, summary, status, created_at, updated_at) "
            "VALUES ('ant_old', '1', 'mail', 0.7, 'Old', 'Old', 'dismissed', ?, ?)",
            ((base_now - timedelta(days=20)).isoformat(), (base_now - timedelta(days=20)).isoformat()),
        )
        db._conn.commit()
    deleted = ant2.prune_old(max_age_days=14, suppressed_age_days=2)
    assert deleted >= 2  # stale suppressed row + aged dismissed row (+ expired seen entry)

    with db._read_conn() as conn:
        remaining = {r[0]: r[1] for r in conn.execute("SELECT id, status FROM anticipation_proposals").fetchall()}
    assert p1["id"] in remaining
    assert "ant_old" not in remaining
    assert s1["id"] not in remaining


def test_runtime_records_trajectories_and_nightly_promotes_candidate(tmp_path):
    s = _settings(tmp_path)
    journal = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "odysseus.db")
    kg = KnowledgeGraph(db, "1", journal)
    evo = EvolutionEngine(db, "1", journal, regression_runner=lambda: (True, "100%"))

    class _FakeProvider:
        def __init__(self):
            self.step = 0

        async def complete(self, *, model, system, messages, tools, **kw):
            self.step += 1
            if self.step % 2 == 1:
                return LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(id=f"c1_{self.step}", name="mail_search", arguments={"q": "review"}),
                        ToolCall(id=f"c2_{self.step}", name="calendar_list", arguments={"day": "fri"}),
                    ],
                    stop_reason="tool_use",
                )
            return LLMResponse(text="Done summarizing review.", tool_calls=[], stop_reason="end_turn")

    async def _ok_tool(args):
        return {"content": [{"type": "text", "text": "ok"}]}

    tools = [
        {"name": "mail_search", "description": "Search mail", "schema": {"type": "object"}, "handler": _ok_tool},
        {"name": "calendar_list", "description": "List events", "schema": {"type": "object"}, "handler": _ok_tool},
    ]

    runner = StatelessAgentRunner(
        s, journal, tools, db=db, provider=_FakeProvider(), tenant_id="1", knowledge=kg,
    )

    # Run the same 2-tool workflow twice cleanly
    out1 = asyncio.run(runner.run("Prepare friday review summary", lambda _t: asyncio.sleep(0)))
    out2 = asyncio.run(runner.run("Prepare friday review summary", lambda _t: asyncio.sleep(0)))
    assert out1.status == "done" and out2.status == "done"

    with db._read_conn() as conn:
        t_count = conn.execute("SELECT COUNT(*) FROM skill_trajectories WHERE tenant_id = '1'").fetchone()[0]
    assert t_count == 2

    nightly = NightlyEvolutionDaemon(
        db, "1", journal, evolution=evo, knowledge=kg,
    )
    promo = nightly.promote_skill_trajectories(min_runs=2, max_per_run=2)
    assert promo["promoted"] == 1
    assert len(promo["verified_ids"]) == 1

    # Candidate stays verified (awaiting owner approval), never silently applied
    cands = evo.list_candidates()
    assert len(cands) == 1
    assert cands[0]["status"] == "verified"

    # Second run is idempotent for the same pattern
    promo2 = nightly.promote_skill_trajectories(min_runs=2, max_per_run=2)
    assert promo2["promoted"] == 0
