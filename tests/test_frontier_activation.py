"""Tests for Turn-1 activation, proactive hooks, and the Frontier Eval Suite."""
from __future__ import annotations

import asyncio
from pathlib import Path

from evals.frontier_eval import run_all as run_frontier_eval
from odysseus.journal import Journal
from odysseus.kernel.anticipate import AnticipationEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.proactive import ProactiveDaemon


def test_frontier_eval_suite_all_pass():
    results = run_frontier_eval()
    failed = [r for r in results if not r.passed]
    assert not failed, f"Frontier eval failures: {failed}"
    assert len(results) == 11


def test_proactive_daemon_runs_throttled_shadow_twin_fallback(tmp_path: Path):
    db = UnifiedDB(tmp_path / "proactive.db")
    try:
        journal = Journal(tmp_path / "journal.jsonl", echo=False)
        ant = AnticipationEngine(db, "t1", journal)
        calls: list[dict] = []

        class _FakeTwin:
            async def scan_inbox(self, *, limit: int = 8, notify_owner: bool = False):
                calls.append({"limit": limit, "notify_owner": notify_owner})
                return {"checked": 2, "staged": 1, "skipped": 1, "drafts": []}

        class _NoopChat:
            async def send(self, _text: str) -> None:
                pass

        async def _empty_signals():
            return {"threads": [], "events": [], "unanswered_invites": []}

        daemon = ProactiveDaemon(
            db, "t1", ant, journal,
            shadow_twin=_FakeTwin(),
            signal_collector=_empty_signals,
        )
        res1 = asyncio.run(daemon.scan_once(_NoopChat()))
        assert res1["shadow_staged"] == 1
        assert len(calls) == 1
        assert calls[0]["notify_owner"] is False

        # Immediate second scan must be throttled by shadow_interval_s
        res2 = asyncio.run(daemon.scan_once(_NoopChat()))
        assert res2["shadow_staged"] == 0
        assert len(calls) == 1
    finally:
        db.close()
