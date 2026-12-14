"""Unit tests for general-agent hardening fixes:
1. AnticipationEngine suppressed-signal deduplication window
2. Apps mail_cache, events_cache (900s + maxResults=50), mail_read thread->message 404 fallback, onboarding verbose=False, ProactiveDaemon message_id ref
3. OutageAlerter + make_routine_runner / make_triage_runner / make_draft_runner billing/auth outage notifications
4. Inline first-try tool-failure recovery hints in StatelessAgentRunner
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from odysseus import apps as apps_mod
from odysseus.agent import Outcome
from odysseus.config import Settings
from odysseus.gate import ALLOW, Gate
from odysseus.journal import Journal
from odysseus.kernel.anticipate import AnticipationEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.onboarding import collect_live_signals
from odysseus.kernel.proactive import ProactiveDaemon
from odysseus.kernel.registry import READ, CapabilityRegistry
from odysseus.kernel.runtime import (
    LLMProvider,
    LLMResponse,
    StatelessAgentRunner,
    ToolCall,
    _inline_recovery_hint,
)
from odysseus.memory import MemoryStore
from odysseus.routines import OutageAlerter, _bounded


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    kw: dict[str, Any] = {
        "telegram_token": "t",
        "owner_id": 1,
        "exa_api_key": "e",
        "anthropic_api_key": "k",
        "data_dir": tmp_path,
        "stop_grace_s": 0.1,
    }
    kw.update(overrides)
    return Settings(**kw)


# --- 1. AnticipationEngine suppressed-signal storm dedup ---------------------------------------


def test_anticipation_dedup_suppresses_repeated_identical_signals_within_window(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "ant.sqlite")
    try:
        clock = [datetime(2026, 12, 14, 1, 0)]  # quiet hours (23-07)
        eng = AnticipationEngine(db, "t1", journal, daily_cap=5, quiet_hours=(23, 7), now=lambda: clock[0])

        first = eng.evaluate_signal("mail", "Reply", "Waiting", urgency=0.80, fingerprint="mail:fp1")
        assert first["status"] == "suppressed" and first["suppress_reason"] == "quiet_hours" and first["id"]

        for _ in range(9):
            rep = eng.evaluate_signal("mail", "Reply", "Waiting", urgency=0.80, fingerprint="mail:fp1")
            assert rep["status"] == "suppressed" and rep["id"] == ""

        cnt_db = db._conn.execute("SELECT COUNT(*) FROM anticipation_proposals WHERE tenant_id = 't1'").fetchone()[0]
        cnt_j = sum(1 for r in journal.read() if r.get("kind") == "anticipation")
        assert cnt_db == 1 and cnt_j == 1

        # Same fingerprint with a DIFFERENT suppress reason records once
        diff_reason = eng.evaluate_signal("mail", "Low", "Sub", urgency=0.10, fingerprint="mail:fp1")
        # In quiet hours quiet_hours triggers for urg < 0.95; test outside quiet hours -> below_threshold
        clock[0] = datetime(2026, 12, 14, 10, 0)
        low = eng.evaluate_signal("mail", "Low", "Sub", urgency=0.10, fingerprint="mail:fp1")
        assert low["status"] == "suppressed" and "below_threshold" in low["suppress_reason"] and low["id"]
        assert db._conn.execute("SELECT COUNT(*) FROM anticipation_proposals WHERE tenant_id = 't1'").fetchone()[0] == 2

        # After 6h+ dedup window passes, writes again
        clock[0] += timedelta(hours=6, minutes=1)
        again = eng.evaluate_signal("mail", "Low", "Sub", urgency=0.10, fingerprint="mail:fp1")
        assert again["id"] != ""
        assert db._conn.execute("SELECT COUNT(*) FROM anticipation_proposals WHERE tenant_id = 't1'").fetchone()[0] == 3
    finally:
        db.close()


# --- 2. Mail/Calendar caching, onboarding verbose=False, Proactive ref & mail_read fallback -----


class _FakeGoogleBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.messages = [
            {
                "messageId": "msg_abc",
                "threadId": "thr_xyz",
                "sender": "Founder <founder@startup.example>",
                "subject": "URGENT: Deck follow up",
                "messageTimestamp": datetime(2026, 12, 14, 10, 0).isoformat() + "Z",
                "messageText": "Hi! Quick check.",
            }
        ]

    def execute(self, slug: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((slug, dict(arguments)))
        if slug == "GMAIL_FETCH_EMAILS":
            return {"messages": list(self.messages)}
        if slug == "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID":
            if arguments.get("message_id") == "thr_xyz":
                raise apps_mod.AppError('{"error":{"code":404,"message":"Requested entity was not found."}}')
            return {
                "messageId": "msg_abc",
                "threadId": "thr_xyz",
                "sender": "Founder <founder@startup.example>",
                "subject": "URGENT: Deck follow up",
                "messageText": "Actual full body",
            }
        if slug == "GOOGLECALENDAR_EVENTS_LIST":
            return {"items": []}
        return {"id": "ok"}

    def connected(self) -> dict[str, bool]:
        return {"gmail": True, "googlecalendar": True}

    def connect_link(self, toolkit: str) -> str:
        return f"https://connect.example/{toolkit}"


def test_apps_mail_cache_events_ttl_and_thread_to_msg_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mono = [5000.0]
    monkeypatch.setattr(apps_mod.time, "monotonic", lambda: mono[0])

    backend = _FakeGoogleBackend()
    j = Journal(tmp_path / "j.jsonl")
    apps = apps_mod.Apps(backend, j, now=lambda: datetime(2026, 12, 14, 12, 0), tz="Asia/Kolkata")
    assert apps.events_cache_ttl_s == 900.0

    async def _run() -> None:
        # 1. collect_live_signals sends verbose=False and populates mail_cache + _thread_to_msg + message_id
        sig1 = await collect_live_signals(apps, now=lambda: datetime(2026, 12, 14, 12, 0))
        assert sig1["threads"][0]["message_id"] == "msg_abc"
        assert sig1["threads"][0]["thread_id"] == "thr_xyz"
        mail_fetch_calls = [c for c in backend.calls if c[0] == "GMAIL_FETCH_EMAILS"]
        cal_fetch_calls = [c for c in backend.calls if c[0] == "GOOGLECALENDAR_EVENTS_LIST"]
        assert len(mail_fetch_calls) == 1 and mail_fetch_calls[0][1]["verbose"] is False
        assert len(cal_fetch_calls) == 1 and cal_fetch_calls[0][1]["maxResults"] == 50

        # 2. Second scan at +120s (and calendar sub-window at +400s) both hit caches -> 0 backend calls
        mono[0] += 120.0
        await collect_live_signals(apps, now=lambda: datetime(2026, 12, 14, 12, 0))
        assert len([c for c in backend.calls if c[0] == "GMAIL_FETCH_EMAILS"]) == 1
        assert len([c for c in backend.calls if c[0] == "GOOGLECALENDAR_EVENTS_LIST"]) == 1

        # 3. After mail_cache_ttl_s (240s), mail refreshes while calendar (900s) stays cached
        mono[0] += 130.0
        await collect_live_signals(apps, now=lambda: datetime(2026, 12, 14, 12, 0))
        assert len([c for c in backend.calls if c[0] == "GMAIL_FETCH_EMAILS"]) == 2
        assert len([c for c in backend.calls if c[0] == "GOOGLECALENDAR_EVENTS_LIST"]) == 1

        # 4. mail_archive invalidates mail_cache
        h = apps.handlers()
        await h["mail_archive"]({"message_id": "msg_abc"})
        await collect_live_signals(apps, now=lambda: datetime(2026, 12, 14, 12, 0))
        assert len([c for c in backend.calls if c[0] == "GMAIL_FETCH_EMAILS"]) == 3

        # 5. mail_read auto-falls back from thr_xyz -> msg_abc on 404
        res = await h["mail_read"]({"message_id": "thr_xyz"})
        assert not res.get("is_error") and "Actual full body" in res["content"][0]["text"]

        # 6. ProactiveDaemon formats prompt with explicit message_id= when available
        db = UnifiedDB(tmp_path / "pro.sqlite")
        try:
            ant = AnticipationEngine(db, "1", j, now=lambda: datetime(2026, 12, 14, 12, 0))
            daemon = ProactiveDaemon(
                db, "1", ant, j, apps=apps,
                signal_collector=lambda: collect_live_signals(apps, now=lambda: datetime(2026, 12, 14, 12, 0)),
                now=lambda: datetime(2026, 12, 14, 12, 0),
            )
            cands = await daemon.collect_candidates()
            mail_cands = [c for c in cands if c["category"] == "mail"]
            assert mail_cands and "message_id=msg_abc" in mail_cands[0]["action_prompt"]
        finally:
            db.close()

    asyncio.run(_run())


# --- 3. OutageAlerter rate-limited notifications on background billing/auth errors -------------


def test_outage_alerter_throttles_per_detail_and_ignores_transient_errors(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    sent: list[str] = []
    clock = [100.0]

    async def _send(txt: str) -> None:
        sent.append(txt)

    alerter = OutageAlerter(_send, j, cooldown_s=43200.0, clock=lambda: clock[0])

    class _MockRunner:
        timed_out = False
        estimate = 0.0

        def __init__(self, detail: str) -> None:
            self._detail = detail

        async def run(self, _p: str, _on_text: Any) -> Outcome:
            return Outcome("error", detail=self._detail)

        async def reset(self) -> None:
            return None

    async def _run() -> None:
        # Generic error triggers 0 outage alerts
        await _bounded(_MockRunner("RuntimeError"), j, "p", 5.0, "routine", on_outage=alerter.notify)
        assert sent == []

        # Billing error triggers 1 alert, repeated call within 12h is suppressed
        await _bounded(_MockRunner("billing"), j, "p", 5.0, "brief", on_outage=alerter.notify)
        await _bounded(_MockRunner("billing"), j, "p", 5.0, "routine", on_outage=alerter.notify)
        assert len(sent) == 1 and "credit balance is depleted" in sent[0]

        # Independent detail ("auth") still alerts immediately
        await _bounded(_MockRunner("auth"), j, "p", 5.0, "triage", on_outage=alerter.notify)
        assert len(sent) == 2 and "API key was rejected" in sent[1]

        # After cooldown elapses, billing alerts again
        clock[0] += 43205.0
        await _bounded(_MockRunner("billing"), j, "p", 5.0, "routine", on_outage=alerter.notify)
        assert len(sent) == 3

    asyncio.run(_run())
    alert_records = [r for r in j.read() if r.get("kind") == "outage_alert"]
    assert len(alert_records) == 3


# --- 4. Inline first-try tool-failure recovery hints --------------------------------------------


@pytest.mark.parametrize(
    ("tool_name", "err_text", "expected_snippet"),
    [
        ("x_run", '{"detail":"credits depleted","status":402,"title":"Payment Required"}', "Do not retry it"),
        ("app_run", "The provided ID '123' does not correspond to a Google Sheets document.", "not a native Google Sheet"),
        ("run_code", "FileNotFoundError: [Errno 2] No such file or directory: 'deck.pdf'", "kept file IDs via the 'files' parameter"),
        ("attio_find", "Attio's sign-in has lapsed or was withdrawn. Tell the owner to connect again.", "reconnect via /apps"),
    ],
)
def test_inline_recovery_hint_matches_live_errors(tool_name: str, err_text: str, expected_snippet: str):
    hint = _inline_recovery_hint(tool_name, err_text)
    assert expected_snippet in hint


def test_stateless_runner_injects_inline_recovery_hint_on_first_failure(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    gate = Gate(j)
    reg = CapabilityRegistry()

    @reg.capability("x_run", "Run X tool", {"type": "object", "properties": {}}, risk=READ, decide=ALLOW)
    async def x_run(_args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": '{"detail":"credits depleted","status":402}'}], "is_error": True}

    reg.bind(gate, register_rules=True)
    seen_tool_results: list[str] = []

    class _Prov(LLMProvider):
        def __init__(self) -> None:
            self.turn = 0

        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None, cache=True):  # type: ignore[override]
            self.turn += 1
            if self.turn == 1:
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall("t1", "x_run", {})],
                    stop_reason="tool_use",
                    usage={"input_tokens": 50, "output_tokens": 10},
                    raw_content=[{"type": "tool_use", "id": "t1", "name": "x_run", "input": {}}],
                )
            for m in messages:
                if isinstance(m.get("content"), list):
                    for blk in m["content"]:
                        if isinstance(blk, dict) and blk.get("type") == "tool_result":
                            seen_tool_results.append(str(blk.get("content") or ""))
            return LLMResponse(text="X API credits are depleted.", usage={"input_tokens": 60, "output_tokens": 12})

    runner = StatelessAgentRunner(
        _settings(tmp_path), j, reg, gate=gate, persist=False, provider=_Prov(), tenant_id="1"
    )

    async def _run() -> None:
        out = await runner.run("check X mentions", lambda _t: asyncio.sleep(0))
        assert out.status == "done" and "credits" in out.text

    asyncio.run(_run())
    assert seen_tool_results and "[Recovery hint: This external service's API credits are depleted. Do not retry it; tell the owner directly.]" in seen_tool_results[0]
