"""Unit & integration tests for Zero-Downtime Failover, 131047 Recovery, Backfill, Partner Digest, Commute Voice & Regression Miner.

Uses strictly fictional people and companies across all fixtures.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from odysseus.artifacts import ArtifactStudio
from odysseus.config import Settings
from odysseus.files import Shelf
from odysseus.founder_graph import FounderIntelligenceGraph, extract_friday_review_founders
from odysseus.journal import Journal
from odysseus.kernel.api_health import ApiHealthMonitor
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.providers.failover import FallbackLLMProvider, select_provider_chain
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.runtime import LLMResponse
from odysseus.kernel.scorecard import format_regression_report, mine_regression_cases
from odysseus.partner_digest import PartnerDigestEngine
from odysseus.phone import PhoneConcierge, extract_commute_debriefs
from odysseus.portfolio import Portfolio
from odysseus.stealth_radar import StealthRadarEngine
from odysseus.vobiz import Vobiz


async def test_cross_provider_failover_cools_401_logs_and_reports_health(tmp_path: Path):
    j = Journal(tmp_path / "fail.jsonl")
    ah = ApiHealthMonitor(tmp_path / "ah.json", j, lambda _m: asyncio.sleep(0))
    primary_calls = 0

    class _DeadAnthropic:
        async def complete(self, **kw):
            nonlocal primary_calls
            primary_calls += 1
            raise RuntimeError('Anthropic stream HTTP 401: {"error":{"type":"authentication_error","message":"invalid x-api-key"}}')

    class _HealthyOpenAI:
        async def complete(self, **kw):
            return LLMResponse(text=f"Served by {kw['model']}", stop_reason="end_turn")

    chain = FallbackLLMProvider(
        [("anthropic:claude-opus-5-5", _DeadAnthropic(), "claude-opus-5-5"), ("openai:gpt-4o", _HealthyOpenAI(), "gpt-4o")],
        journal=j,
        api_health=ah,
    )
    r1 = await chain.complete(model="claude-opus-5-5", system="sys", messages=[{"role": "user", "content": "hi"}], tools=[])
    r2 = await chain.complete(model="claude-opus-5-5", system="sys", messages=[{"role": "user", "content": "hi2"}], tools=[])
    assert r1.text == "Served by gpt-4o" and r2.text == "Served by gpt-4o"
    # Second turn skips cooled primary route immediately (primary_calls stayed 1!)
    assert primary_calls == 1
    assert any(r.get("kind") == "llm_failover" and r.get("reason") == "auth" for r in j.read())
    await ah.wait()
    assert any(svc == "anthropic" and info.get("status") == "auth_expired" for svc, info in ah.degraded())

    s = Settings(
        telegram_token="t", owner_id=1, anthropic_api_key="a", exa_api_key="e",
        openai_api_key="o", gemini_api_key="g",
    )
    built = select_provider_chain(s, s.model, journal=j, api_health=ah)
    assert isinstance(built, FallbackLLMProvider) and len(built._routes) == 3


async def test_vobiz_async_131047_template_reopen_and_telegram_fallback(tmp_path: Path):
    j = Journal(tmp_path / "v131047.jsonl")
    conv = SimpleNamespace(_gate=SimpleNamespace(_timeout_s=60.0), _gate_pending=None)
    calls: list[dict] = []
    tg_msgs: list[str] = []

    async def http(method, url, body):
        calls.append(body or {})
        if body and body.get("type") == "template":
            return 201, {"id": "tpl_1"}
        if body and body.get("type") == "text":
            return 201, {"id": f"wa_msg_{len(calls)}"}
        return 200, {}

    async def tg_send(text: str) -> None:
        tg_msgs.append(text)

    v = Vobiz(
        conv, j, http,
        auth_id="MA1", channel_id="ch1", number="15550001111", owner_number="15550002222",
        secret="sec", owner_id=1, on_delivery_failed=tg_send,
    )
    v.template = "assistant_update"
    chat = v.chat()
    await chat.send("Breakout alert: Rohan Mehta")
    assert len(calls) == 1 and "wa_msg_1" in v._sent_cache

    # Case A: Async Meta webhook reports 131047 -> opens template + resends
    v._check_async_131047([{"id": "wa_msg_1", "status": "failed", "errors": [{"code": 131047, "title": "Re-engagement message"}]}])
    await asyncio.sleep(0.05)
    assert [c["type"] for c in calls] == ["text", "template", "text"]
    assert any(r.get("kind") == "wa_131047_recovered" and r.get("via") == "template" for r in j.read())

    # Case B: Even the retried text drops with 131047 -> fails over cleanly to Telegram without infinite loop
    v._check_async_131047([{"id": "wa_msg_3", "status": "failed", "errors": [{"code": 131047, "title": "Re-engagement message"}]}])
    await asyncio.sleep(0.05)
    assert tg_msgs == ["Breakout alert: Rohan Mehta"]
    assert any(r.get("kind") == "wa_131047_recovered" and r.get("via") == "fallback" for r in j.read())


async def test_historical_founder_backfill_and_friday_parser(tmp_path: Path):
    review_body = """
    - Maya Kulkarni (Orbital Grid) - Met; building inverters | intro by Ananya Joshi
    Nikhil | Devika Sen | Nova Orbital | Diligence; orbital propulsion
    1. Aarav Nair (Helios Robotics) - Revisit; autonomous welding
    """
    rows = extract_friday_review_founders(review_body, source_ref="fr_1", default_date="2026-11-20")
    assert len(rows) == 3 and rows[0]["introducer"] == "Ananya Joshi" and rows[1]["status"] == "diligence"

    class _FakeApps:
        async def my_address(self) -> str:
            return "partner@fund.example"

        async def messages_for_code(self, q: str, limit: int = 100, *, verbose: bool = True):
            return [{
                "messageId": "m_fr1",
                "sender": "Partner <colleague@fund.example>",
                "subject": "Friday Review — Nov 20",
                "messageText": review_body,
                "messageTimestamp": "2026-11-20T18:00:00Z",
            }]

        async def events_between(self, s, e):
            return [{
                "id": f"ev_{s.strftime('%Y%m%d')}",
                "summary": "Founder Pitch: Kinetix AI",
                "start": {"dateTime": s.isoformat()},
                "attendees": [{"email": "tara@kinetix.example", "displayName": "Tara Menon"}],
            }]

    now_dt = datetime(2026, 12, 17, 15, 0)
    db = UnifiedDB(tmp_path / "bf.db", now=lambda: now_dt)
    j = Journal(tmp_path / "bf.jsonl")
    fg = FounderIntelligenceGraph(db, "1", j, apps=_FakeApps(), now=lambda: now_dt)

    stats = await fg.backfill_history(days=60, include_attio=False)
    assert stats["created"] >= 4 and stats["interactions"] >= 4
    stats2 = await fg.backfill_history(days=60, include_attio=False)
    assert stats2["mails_scanned"] == 1
    assert stats2["calendar_events"] == 2
    assert stats2["attio_records"] == 0
    assert stats2["created"] == 0
    assert stats2["interactions"] == 0
    assert stats2["errors"] == []
    db.close()


async def test_partner_digest_friday_sunday_commute_voice_and_regression_miner(tmp_path: Path):
    # Friday 18:15 digest
    fri_dt = [datetime(2026, 12, 18, 18, 15)]
    db = UnifiedDB(tmp_path / "pd.db", now=lambda: fri_dt[0])
    j = Journal(tmp_path / "pd.jsonl")
    fg = FounderIntelligenceGraph(db, "1", j, now=lambda: fri_dt[0])
    sr = StealthRadarEngine(db, "1", j, founder_graph=fg, now=lambda: fri_dt[0])
    port = Portfolio(tmp_path / "port.json", today=lambda: fri_dt[0].date())
    port.record("Aether Compute", "2026-12", {"cash": 300_000, "burn": 75_000})

    fg.capture({"name": "Rohan Mehta", "company": "Krypton Labs", "verdict": "diligence", "summary": "Strong compiler wedge", "date": "2026-12-16"})
    sr.record_signal({"person_name": "Kavya Nair", "prior_org": "OpenAI", "signal_type": "career_move", "strength": 30, "title": "Left OpenAI"})
    sr.record_signal({"person_name": "Kavya Nair", "prior_org": "OpenAI", "signal_type": "github_velocity", "strength": 30, "title": "Repo burst"})

    delivered: list[str] = []

    async def _send_file(entry):
        delivered.append(entry["name"])

    async def _fake_pdf(html: str, *, landscape: bool = False, page_format: str = "A4") -> bytes:
        return b"%PDF-1.4\n%%EOF\n"

    studio = ArtifactStudio(shelf=Shelf(tmp_path / "shelf"), send_file=_send_file, renderer=_fake_pdf, journal=j)

    class _CalApps:
        async def events_between(self, s, e):
            return [{"id": "nxt1", "summary": "IC Sync: Rohan Mehta", "start": {"dateTime": "2026-12-22T11:00:00"}, "attendees": [{"email": "rohan@kryptonlabs.example", "displayName": "Rohan Mehta"}]}]

    pd_eng = PartnerDigestEngine(
        db, "1", j, founder_graph=fg, stealth_radar=sr, portfolio=port, apps=_CalApps(), artifacts=studio, now=lambda: fri_dt[0],
    )
    msgs: list[str] = []

    async def notify(t: str) -> None:
        msgs.append(t)

    # Triggers Friday Review once per ISO week
    assert await pd_eng.tick(notify) == ["friday_review"]
    assert await pd_eng.tick(notify) == []
    assert "Rohan Mehta" in msgs[0]

    # Triggers Sunday Partner Prep + PDF once per ISO week
    fri_dt[0] = datetime(2026, 12, 20, 19, 30)
    assert await pd_eng.tick(notify) == ["sunday_prep"]
    assert await pd_eng.tick(notify) == []
    assert len(msgs) == 2 and "Kavya Nair" in msgs[1] and "Aether Compute" in msgs[1] and "IC Sync" in msgs[1]
    assert any(n.endswith(".pdf") for n in delivered)

    reg = CapabilityRegistry()
    pd_eng.register_into(reg)
    reg.audit()
    assert any(s.name == "partner_digest_run" for s in reg.all())

    # Commute Voice multi-founder extraction & auto-capture
    tr = (
        "First call was with Devika Sen at Nova Orbital — moving to diligence on their thruster unit.\n"
        "Next meeting was Siddharth Jain from CryoCore — pass for now, revisit 2027-02-01."
    )
    debs = extract_commute_debriefs(tr)
    assert len(debs) == 2 and debs[0]["status"] == "diligence" and debs[1]["revisit_at"] == "2027-02-01"
    pc = PhoneConcierge(tmp_path / "calls.json", j, founder_graph=fg, notify=notify)
    logged = await pc.process_owner_call_transcript("call_9", tr)
    assert len(logged) == 2 and any(r["canonical_name"] == "Siddharth Jain" for r in fg.recall("CryoCore"))

    # Telemetry Regression Miner
    now_ts = 1_700_000_000.0
    sample_journal = [
        {"ts": now_ts - 60, "kind": "task_end", "seconds": 45.2, "via": "whatsapp"},
        {"ts": now_ts - 50, "kind": "error", "where": "stateless.run", "message": "HTTP 401"},
        {"ts": now_ts - 40, "kind": "wa_status", "status": "failed", "code": 131047, "why": "Re-engagement"},
    ]
    mined = mine_regression_cases(sample_journal, days=1, now_ts=now_ts)
    assert {c["category"] for c in mined} == {"slow_task", "runtime_error", "wa_delivery_drop"}
    rep = format_regression_report(mined, days=1)
    assert "131047" in rep and "stateless.run" in rep
    db.close()
