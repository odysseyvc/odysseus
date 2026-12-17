"""Tests for ICPackEngine, Passive Portfolio Extractor, Shared Daemon Snapshot & Morning Brief Hardening.

Uses strictly fictional companies and individuals across every fixture.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from odysseus.apps import Apps
from odysseus.artifacts import ArtifactStudio
from odysseus.files import Shelf
from odysseus.founder_graph import FounderIntelligenceGraph
from odysseus.ic_pack import ICPackEngine, compute_ic_red_flags
from odysseus.journal import Journal
from odysseus.kernel.code_mode import CodeModeBridge
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.morning import MorningBriefEngine
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.workspace import UserWorkspace
from odysseus.portfolio import Portfolio, extract_founder_asks, extract_portfolio_metrics
from odysseus.stealth_radar import StealthRadarEngine


async def test_ic_pack_parallel_diligence_deliverables_and_taint(tmp_path: Path):
    now_dt = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    clock = lambda: now_dt  # noqa: E731
    db = UnifiedDB(tmp_path / "ic.db", now=clock)
    j = Journal(tmp_path / "ic.jsonl")
    fg = FounderIntelligenceGraph(db, "owner-1", j, now=clock)
    sr = StealthRadarEngine(db, "owner-1", j, founder_graph=fg, now=clock)

    await fg.capture_async({
        "name": "Meera Iyer",
        "company": "Helios Grid",
        "domain": "heliosgrid.example",
        "status": "diligence",
        "introducer": "Rohan Bose",
        "summary": "Building grid-scale LFP telemetry; ex-Tesla Energy.",
        "date": "2026-12-10",
    })
    sr.record_signal({
        "person_name": "Meera Iyer",
        "company_hint": "Helios Grid",
        "domain_hint": "heliosgrid.example",
        "prior_org": "Stripe",
        "signal_type": "career_move",
        "title": "Left Stripe to build Helios Grid",
    })

    delivered: list[str] = []

    async def _send_file(entry):
        delivered.append(entry["name"])

    async def _fake_renderer(html: str, *, landscape: bool = False, page_format: str = "A4") -> bytes:
        return b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    shelf = Shelf(tmp_path / "shelf")
    studio = ArtifactStudio(shelf=shelf, send_file=_send_file, renderer=_fake_renderer, journal=j)

    class _FakeExa:
        def search(self, q: str, n: int = 6):
            return [SimpleNamespace(title="Grid Software Market Report", url="https://market.example/grid", snippet="$14B grid software TAM growing 28% YoY.")]

    class _FakeHTTP:
        async def get(self, url: str, headers=None):
            return SimpleNamespace(status_code=200, json=lambda: [{"id": 7, "common_name": "heliosgrid.example", "not_before": "2026-12-01T00:00:00Z"}])

    ic = ICPackEngine(
        founder_graph=fg, stealth_radar=sr, exa=_FakeExa(), artifacts=studio,
        journal=j, http_client=_FakeHTTP(), now=clock,
    )
    out = await ic.build_ic_pack(
        company="Helios Grid",
        domain="heliosgrid.example",
        founders=["Meera Iyer"],
        stage="Seed",
        raise_usd=3_000_000,
        pre_money_usd=12_000_000,
        metrics={"starting_arr": 200_000, "ending_arr": 600_000, "cash": 400_000, "burn": 80_000, "burn_multiple": 3.2},
        deliver_files=True,
    )
    assert out["round"]["dilution_pct"] == 20.0
    assert out["founders_matched"] >= 1 and out["market_hits"] == 1
    assert any("runway" in rf.lower() or "burn multiple" in rf.lower() for rf in out["red_flags"])
    assert len(out["artifacts"]) == 2
    assert any(n.endswith(".pdf") for n in delivered) and any(n.endswith(".pptx") for n in delivered)

    reg = CapabilityRegistry()
    ic.register_into(reg, tainted_fn=lambda txt: ["SECRET_DEAL"] if "secret" in txt.lower() else [])
    reg.audit()
    spec = next(s for s in reg.all() if s.name == "ic_pack_build")
    assert spec.decide({"company": "Helios Grid"}) == "allow"
    assert spec.decide({"company": "secret target"}) == "ask"
    assert compute_ic_red_flags({"nrr_pct": 88.0}, {"dilution_pct": 35.0}, [], [])
    db.close()


def test_passive_portfolio_metric_extractor_and_asks(tmp_path: Path):
    txt = """
    December Investor Update — Aether Compute
    ARR: $1.8M (up 3.2x YoY), NRR: 124%, Gross margin: 78%
    Monthly net burn: $95k | Cash balance: $600k | Runway: 6.3 months
    14 paying customers, headcount: 11

    How you can help: Intro to industrial manufacturing VPs in Pune
    Ask: Warm intro to enterprise security lead
    """
    figs = extract_portfolio_metrics(txt)
    assert figs["arr"] == 1_800_000.0
    assert figs["burn"] == 95_000.0
    assert figs["cash"] == 600_000.0
    assert figs["runway_months"] == 6.3
    assert figs["nrr_pct"] == 124.0
    assert figs["headcount"] == 11.0
    asks = extract_founder_asks(txt)
    assert len(asks) == 2 and "Pune" in asks[0]

    port = Portfolio(tmp_path / "portfolio.json", today=lambda: datetime(2026, 12, 17).date())
    res = port.passive_ingest_update("Aether Compute", "2026-12", txt, sender="founders@aethercompute.example")
    assert res["recorded"] is True
    assert any("runway" in f.lower() for f in res["flags"])


async def test_shared_events_snapshot_morning_vc_pulse_and_thread_staging(tmp_path: Path):
    calls: list[tuple[str, dict]] = []

    class _Backend:
        def execute(self, slug: str, args: dict):
            calls.append((slug, dict(args)))
            if slug == "GOOGLECALENDAR_EVENTS_LIST":
                return {"items": [{"id": "e1", "summary": "Partner Sync", "start": {"dateTime": "2026-12-17T11:00:00+05:30"}, "end": {"dateTime": "2026-12-17T11:30:00+05:30"}}]}
            if slug == "GMAIL_FETCH_EMAILS":
                return {"messages": [{"messageId": "m1", "threadId": "th_99", "sender": "Tariq Ali <tariq@example.com>", "subject": "Friday Review"}]}
            if slug == "GMAIL_FETCH_MESSAGE_BY_THREAD_ID":
                return {"messages": [
                    {"messageId": "m1", "threadId": "th_99", "sender": "Tariq Ali <tariq@example.com>", "messageText": "Part 1"},
                    {"messageId": "m2", "threadId": "th_99", "sender": "Neha Shah <neha@example.com>", "messageText": "Part 2"},
                ]}
            return {}

        def connected(self):
            return {"gmail": True, "googlecalendar": True}

    j = Journal(tmp_path / "s.jsonl")
    now_dt = datetime(2026, 12, 17, 9, 0)
    apps = Apps(_Backend(), j, now=lambda: now_dt, tz="Asia/Kolkata")
    apps.events_cache_ttl_s = 600.0

    # Two overlapping snapshot calls hit backend once
    await apps.events_snapshot(now_dt)
    await apps.events_between(now_dt, now_dt + timedelta(hours=4))
    assert sum(1 for slug, _ in calls if slug == "GOOGLECALENDAR_EVENTS_LIST") == 1

    # Stage mail batch expands full thread replies cleanly
    db = UnifiedDB(tmp_path / "m.db", now=lambda: now_dt)
    ws = UserWorkspace(tmp_path / "ws", "1", j)
    bridge = CodeModeBridge(j, apps=apps, db=db, tenant_id="1", workspace=ws, token="tok")
    staged = await bridge.stage_mail_batch("Friday Review", include_full_threads=True)
    assert staged["ok"] and staged["threads_expanded"] == 1 and staged["count"] == 2

    # MorningBriefEngine includes Deal Radar bullet when revisit or stealth breakout exists
    fg = FounderIntelligenceGraph(db, "1", j, now=lambda: now_dt)
    fg.capture({"name": "Rohan Bose", "company": "Helios Grid", "status": "revisit", "revisit_at": "2026-12-16"})
    mb = MorningBriefEngine(apps, None, None, None, j, now=lambda: now_dt, tz="Asia/Kolkata", founder_graph=fg)
    brief = await mb.build_brief()
    assert "Deal radar:" in brief["text"] and "Rohan Bose" in brief["text"]
    db.close()
