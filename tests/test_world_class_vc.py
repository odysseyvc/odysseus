"""Unit tests for the World-Class VC upgrades across Phases 1-4."""
from __future__ import annotations

import asyncio
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from odysseus import rounds, vc_metrics
from odysseus.agent import SYSTEM_PROMPT, VC_TOOLS_PROMPT, conversation_prompt
from odysseus.gate import ALLOW, ASK
from odysseus.journal import Journal, Ledger
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.packs import PackContext
from odysseus.kernel.router import IntentToolRouter
from odysseus.leads import Leads
from odysseus.packs.vc import VCPack
from odysseus.portfolio import FUND_SUMMARY, SHOW, Portfolio
from odysseus.scout_enrich import find_warm_paths_with_attio, push_startup_to_attio
from odysseus.scout_scoring import PEDIGREE_RE, compute_conviction
from odysseus.scout_signals import parse_form_d_xml
from odysseus.sourcing import StartupSourcingEngine, _recent_yc_batches
from odysseus.tools import READS, make_gate


def test_rounds_safe_holder_interest_post_money_pool_and_fund_returner():
    res = rounds.work_out({
        "pre_money": 20_000_000,
        "investment": 5_000_000,
        "holders": [
            {"name": "Founders", "percent": 75.0},
            {"name": "Seed Angel", "percent": 10.0},
        ],
        "pool_target_percent": 15.0,
        "pool_post_money": True,
        "convertibles": [
            {
                "name": "Odysseus Fund",
                "amount": 1_000_000,
                "cap": 10_000_000,
                "interest_rate_percent": 6.0,
                "months": 12,
                "post_money": True,
            },
            {
                "name": "Other SAFE",
                "amount": 500_000,
                "discount_percent": 20.0,
            },
        ],
        "our_holder": "Odysseus Fund",
        "fund_size": 50_000_000,
    })
    assert res["post_money"] == pytest.approx(25_000_000)
    assert any("accrued 6%" in n for n in res["notes"])
    assert any("post-money" in n for n in res["notes"])
    assert res["ours"]["from_conv"] is True
    assert res["ours"]["before"] > 0
    assert res["ours"]["after_without"] > 0
    assert res["ours"]["pro_rata"] > 0
    assert res["ours"]["fund_returner_1x"] > 0
    assert res["ours"]["fund_returner_1x_diluted"] > res["ours"]["fund_returner_1x"]
    rendered = rounds.text(res, "$")
    assert "from converting note/SAFE" in rendered
    assert "1x fund returner" in rendered.lower()


def test_vc_metrics_saas_waterfall_fund_math_and_cohorts():
    saas = vc_metrics.compute_saas_metrics({
        "starting_arr": 1_000_000,
        "ending_arr": 2_200_000,
        "new_arr": 1_100_000,
        "expansion_arr": 200_000,
        "contraction_arr": 50_000,
        "churned_arr": 50_000,
        "net_burn": -1_800_000,  # negative burn normalized to positive magnitude
        "gross_margin_pct": 78,
        "revenue": 1_600_000,
        "ai_inference_cogs": 240_000,
        "sales_marketing_spend": 900_000,
        "new_customers": 20,
        "arpa_monthly": 4500,
        "employees": 12,
    })
    assert saas["nrr_pct"] == pytest.approx(110.0, abs=0.1)
    assert saas["grr_pct"] == pytest.approx(90.0, abs=0.1)
    assert saas["burn_multiple"] == pytest.approx(1.5, abs=0.05)
    assert saas["ai_adjusted_gm_pct"] < saas["gross_margin_pct"]
    assert saas["rule_of_40"] != 0
    assert saas["ltv_cac"] > 0
    assert "NRR" in vc_metrics.format_saas_metrics(saas, "$")

    with pytest.raises(vc_metrics.MetricsError):
        vc_metrics.compute_saas_metrics({"period_months": 0})

    wf = vc_metrics.compute_exit_waterfall({
        "exit_values": [15_000_000, 60_000_000, 250_000_000],
        "classes": [
            {"name": "Series B", "ownership_pct": 20, "invested": 12_000_000, "pref_multiple": 1.5, "seniority": 2},
            {"name": "Series A", "ownership_pct": 20, "invested": 5_000_000, "pref_multiple": 1.0, "participating": True, "participation_cap_multiple": 3.0, "seniority": 1},
            {"name": "Common", "ownership_pct": 60},
        ],
    })
    assert wf["overhang_exits"] == [15_000_000.0]
    for sc in wf["scenarios"]:
        assert sum(r["payout"] for r in sc["rows"]) == pytest.approx(sc["exit_value"], rel=1e-4)
    assert "Preference Overhang Alert" in vc_metrics.format_exit_waterfall(wf, "$")

    fm = vc_metrics.compute_fund_math({
        "fund_size": 50_000_000,
        "cheque": 1_500_000,
        "entry_post_money": 15_000_000,
        "future_dilution_pct": 40,
        "follow_on_cheque": 2_000_000,
        "follow_on_post_money": 60_000_000,
        "years_to_exit": 7,
        "exit_values": [100_000_000, 500_000_000, 1_000_000_000],
    })
    assert fm["entry_ownership_pct"] == pytest.approx(10.0, abs=0.05)
    assert fm["return_3x_exit"] > fm["return_1x_exit"] > 0
    assert len(fm["scenarios"]) == 3
    assert "1x Fund Returner" in vc_metrics.format_fund_math(fm, "$")

    coh = vc_metrics.compute_cohort_audit({
        "metric_kind": "revenue",
        "cohorts": [
            {"name": "2024-Q1", "values": [100, 92, 95, 110]},
            {"name": "2024-Q2", "values": [100, 72, 60]},
        ],
    })
    assert "2024-Q1" in coh["smile_cohorts"]
    assert "Cohort Degradation Alert" in coh["degradation_alert"]
    assert "Cohort Retention Audit" in vc_metrics.format_cohort_audit(coh)


def test_portfolio_negative_burn_kpis_and_fund_summary(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    p = Portfolio(tmp_path / "portfolio.json", today=lambda: date(2026, 12, 15))
    h = p.handlers(j)

    asyncio.run(h["portfolio_record"]({
        "company": "Acme AI",
        "period": "2026-10",
        "currency": "USD",
        "figures": {
            "arr": 1_200_000,
            "cash": 2_000_000,
            "burn": -80_000,
            "nrr_pct": 112,
            "invested_usd": 1_000_000,
            "fmv_usd": 2_500_000,
            "realized_usd": 250_000,
        },
    }))
    out2 = asyncio.run(h["portfolio_record"]({
        "company": "Acme AI",
        "period": "2026-11",
        "currency": "USD",
        "figures": {
            "arr": 1_250_000,
            "cash": 1_500_000,
            "burn": -120_000,
            "nrr_pct": 94,
            "grr_pct": 82,
            "burn_multiple": 3.6,
            "cash_raised": 500_000,
            "invested_usd": 1_000_000,
            "fmv_usd": 2_500_000,
            "realized_usd": 250_000,
        },
    }))
    txt2 = out2["content"][0]["text"]
    assert "burn rose" in txt2
    assert "NRR is 94%" in txt2
    assert "GRR is 82%" in txt2
    assert "burn multiple is 3.6x" in txt2
    assert "including raised cash" in txt2

    asyncio.run(h["portfolio_record"]({
        "company": "Beta Bio",
        "period": "2026-11",
        "currency": "USD",
        "figures": {"cash": 400_000, "burn": 100_000, "invested_usd": 1_000_000, "fmv_usd": 500_000},
    }))
    summary = asyncio.run(h["portfolio_fund_summary"]({}))["content"][0]["text"]
    assert "TVPI 1.62x" in summary or "TVPI 1.63x" in summary
    assert "DPI 0.12x" in summary or "DPI 0.13x" in summary
    assert "RVPI 1.50x" in summary
    assert "Beta Bio" in summary


def test_scout_scoring_pedigree_and_stage_aware_penalties():
    assert not PEDIGREE_RE.search("ex-employee working on a blog")
    assert not PEDIGREE_RE.search("ex-libris rare books archive")
    assert PEDIGREE_RE.search("Founding engineer, ex-Stripe")
    assert PEDIGREE_RE.search("2x founder building dev-tools")

    series_b = {
        "name": "ScaleInfra",
        "stage": "Series B",
        "one_liner": "Enterprise Kubernetes observability Series B ($45M raised)",
        "sources": ["exa"],
        "tags": [],
        "metrics": {"github_stars": 2500},
    }
    seed_only = compute_conviction(series_b, all_theses=[{"id": "t1", "name": "AI", "keywords": "observability kubernetes", "stages": "pre-seed, seed", "active": 1}])
    growth_ok = compute_conviction(series_b, all_theses=[{"id": "t2", "name": "Growth", "keywords": "observability kubernetes", "stages": "series b, growth", "active": 1}])
    assert seed_only["noise_penalty"] <= -50
    assert growth_ok["noise_penalty"] == 0
    assert growth_ok["total"] > seed_only["total"]


def test_sourcing_dynamic_batches_and_form_d_xml_parser():
    names = [n for n, _ in _recent_yc_batches(ref_year=2026)]
    assert "YC India" in names
    assert any("W26" in b for b in names)
    assert not any("W24" in b for b in names)

    sample_xml = """<?xml version="1.0"?>
    <edgarSubmission>
      <offeringData>
        <offeringSalesAmounts>
          <totalOfferingAmount>4500000</totalOfferingAmount>
          <totalAmountSold>3200000</totalAmountSold>
          <totalRemaining>1300000</totalRemaining>
        </offeringSalesAmounts>
        <typeOfFiling><dateOfFirstSale><value>2026-11-01</value></dateOfFirstSale></typeOfFiling>
      </offeringData>
      <relatedPersonsList>
        <relatedPersonInfo><relatedPersonName><firstName>Rohan</firstName><lastName>Mehta</lastName></relatedPersonName></relatedPersonInfo>
      </relatedPersonsList>
    </edgarSubmission>"""
    parsed = parse_form_d_xml(sample_xml)
    assert parsed["total_offering_amount"] == 4_500_000.0
    assert parsed["total_amount_sold"] == 3_200_000.0
    assert parsed["date_of_first_sale"] == "2026-11-01"
    assert "Rohan Mehta" in parsed["related_persons"]


def test_scout_enrich_attio_warm_paths_and_dedup(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "kg.db")
    try:
        kg = KnowledgeGraph(db, "owner", j)
        kg.assert_fact("Ananya Rao", "co_authored_with", "Karan Verma", source="arxiv")

        class _FakeBuilder:
            def call(self, tool_name: str, args: dict):
                return {"tool": tool_name, "args": args}

        class _FakeAttio:
            def __init__(self, search_hits: list[dict]):
                self._b = _FakeBuilder()
                self._hits = search_hits
                self.created: list[dict] = []

            async def _call(self, req: dict):
                if req["tool"] == "search-records":
                    return {"records": self._hits}
                if req["tool"] == "create-record":
                    self.created.append(req)
                    return {"id": {"record_id": f"rec_{len(self.created)}"}}
                return {"ok": True}

        attio_warm = _FakeAttio([{
            "attributes": {
                "name": "Orbital Compute",
                "strongest_connection_strength": "Strong",
                "strongest_connection_user": "Partner Maya",
            }
        }])
        paths = asyncio.run(find_warm_paths_with_attio(
            kg, attio_warm, name="Orbital Compute", domain="orbital.ai", founders="Karan Verma",
        ))
        assert any(p["source"] == "attio" and "Partner Maya" in p["contact"] for p in paths)
        assert any("Ananya Rao" in p["contact"] for p in paths)

        eng = StartupSourcingEngine(db, "owner", j, knowledge=kg, attio=attio_warm)
        with db._lock:
            db._conn.execute(
                "INSERT INTO sourcing_startups (id, tenant_id, name, website, domain, one_liner, founders, score, status, first_seen_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("st_1", "owner", "Orbital Compute", "https://orbital.ai", "orbital.ai",
                 "Satellite ML inference", "Karan Verma", 60, "new", "2026-12-15T00:00:00", "2026-12-15T00:00:00"),
            )
            db._conn.commit()
        enriched = asyncio.run(eng.enrich("Orbital Compute", deep_web=False))
        assert enriched and any(p["source"] == "attio" for p in enriched["warm_paths"])

        attio_dup = _FakeAttio([{"id": {"record_id": "rec_existing"}, "attributes": {"name": [{"value": "Orbital Compute"}]}}])
        dup_res = asyncio.run(push_startup_to_attio(eng, attio_dup, "Orbital Compute"))
        assert dup_res["ok"] is True and dup_res["created"] is False
        assert not any(c["args"]["object"] == "companies" for c in attio_dup.created)

        attio_new = _FakeAttio([])
        new_res = asyncio.run(push_startup_to_attio(eng, attio_new, "Orbital Compute"))
        assert new_res["ok"] is True and new_res["created"] is True
        assert any(c["args"]["object"] == "companies" for c in attio_new.created)
        assert any(c["args"]["object"] == "people" for c in attio_new.created)
        asyncio.run(eng.close())
    finally:
        db.close()


def test_leads_respects_daily_budget(tmp_path: Path):
    j = Journal(tmp_path / "j.jsonl")
    ledger = Ledger(j)
    ledger.add(10.0)
    called = []

    async def _runner(*_a, **_kw):
        called.append(True)
        return NS(text="should not run", cost=0.0, turns=1, tools=())

    leads = Leads(_runner, j, ledger, daily_usd=2.0, state_file=tmp_path / "leads.json")
    assert asyncio.run(leads.find("Ada Lovelace", "Analytical Engine")) == []
    assert called == []


def test_phase4_vc_wiring_router_and_prompt(tmp_path: Path):
    for name in ("vc_saas_metrics", "vc_exit_waterfall", "vc_fund_math", "vc_cohort_audit", "portfolio_fund_summary"):
        assert name in READS

    j = Journal(tmp_path / "j.jsonl")
    gate = make_gate(j)
    for name in ("vc_saas_metrics", "vc_exit_waterfall", "vc_fund_math", "vc_cohort_audit", "portfolio_fund_summary", "round_maths"):
        assert gate.decide(f"mcp__odysseus__{name}", {}) == ALLOW
    gate.rule("mcp__odysseus__mail_send", ASK, lambda a: f"Send to {a.get('to')}?", floor=True)
    assert gate.decide("mcp__odysseus__mail_send", {"to": "founder@co.ai"}) == ASK
    assert gate.on_floor("mcp__odysseus__mail_send", {"to": "founder@co.ai"})

    reg = VCPack().setup(PackContext(settings=None, journal=j, ledger=None, gate=gate, shelf=None, now=date.today, host=False, firm=False)).registry
    for name in ("round_maths", "vc_saas_metrics", "vc_exit_waterfall", "vc_fund_math", "vc_cohort_audit"):
        assert reg.get(name) is not None

    router = IntentToolRouter(threshold=4, max_tools=12)
    catalog = [
        {"name": "web_search"},
        {"name": "remember"},
        {"name": "round_maths"},
        {"name": "vc_saas_metrics"},
        {"name": "vc_exit_waterfall"},
        {"name": "vc_fund_math"},
        {"name": "vc_cohort_audit"},
        {"name": "portfolio_fund_summary"},
        {"name": "image_generate"},
        {"name": "places_search"},
    ]
    selected, dec = router.route("Run an exit waterfall, check NRR burn multiple, and prepare LP update TVPI", catalog)
    for expected in ("vc_saas_metrics", "vc_exit_waterfall", "portfolio_fund_summary"):
        assert expected in dec.selected_names
        assert any(t["name"] == expected for t in selected)

    assert "never fill gaps from memory" in SYSTEM_PROMPT
    assert "vc_saas_metrics" not in conversation_prompt(False)
    assert VC_TOOLS_PROMPT.strip() in conversation_prompt(False, with_vc=True)

    assert SHOW == "mcp__odysseus__portfolio_show"
    assert FUND_SUMMARY == "mcp__odysseus__portfolio_fund_summary"
