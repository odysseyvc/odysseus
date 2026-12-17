"""Unit & integration tests for the Evertrace.ai-class Pre-Stealth & Stealth Founder Radar.

Uses strictly fictional people and companies across all fixtures.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from odysseus.founder_graph import FounderIntelligenceGraph
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.stealth_radar import (
    StealthRadarEngine,
    detect_cofounder_clusters,
    parse_academic_spinout_signals,
    parse_cohort_launches,
    parse_crt_sh_certs,
    parse_github_stealth_events,
    parse_mca_incorporations,
    parse_patent_filings,
    parse_registry_signals,
    parse_stealth_career_hits,
    score_stealth_candidate,
)


def _rig(tmp_path: Path, *, exa: object = None, http_client: object = None):
    now_dt = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    clock = lambda: now_dt  # noqa: E731
    db = UnifiedDB(tmp_path / "stealth.db", now=clock)
    journal = Journal(tmp_path / "journal.jsonl")
    kg = KnowledgeGraph(db, "owner-1", journal, now=clock)
    fg = FounderIntelligenceGraph(db, "owner-1", journal, knowledge=kg, now=clock)
    radar = StealthRadarEngine(
        db, "owner-1", journal, founder_graph=fg, knowledge=kg, exa=exa, now=clock, http_client=http_client,
    )
    return db, journal, kg, fg, radar, now_dt


def test_offline_multi_source_harvesters_and_triangulation(tmp_path: Path):
    now_dt = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    # 1. Career move / stealth bio via Exa
    career_hits = [
        SimpleNamespace(
            url="https://www.linkedin.com/in/rohan-mehta-ai/",
            title="Rohan Mehta - Building something new in Stealth | ex-OpenAI",
            snippet="Left OpenAI last month. Exploring what's next in agent compilers. github.com/rohanmehta",
        ),
        SimpleNamespace(
            url="https://technews.example/digest",
            title="Weekly Tech Digest",
            snippet="Ten enterprise software trends.",
        ),
    ]
    c_sigs = parse_stealth_career_hits(career_hits, alumni_orgs=("OpenAI", "DeepMind"), now=now_dt)
    assert len(c_sigs) == 1
    assert c_sigs[0]["person_name"] == "Rohan Mehta"
    assert c_sigs[0]["prior_org"] == "OpenAI"
    assert c_sigs[0]["github_handle"] == "rohanmehta"

    # 2. GitHub behavioral burst & new org + co-founder clustering
    gh_sigs = parse_github_stealth_events(
        "rohanmehta",
        events=[{"type": "PushEvent", "created_at": "2026-12-10T10:00:00Z", "payload": {"commits": [{}, {}, {}]}} for _ in range(5)],
        repos=[
            {"name": "krypton-core", "created_at": "2026-12-01T00:00:00Z", "html_url": "https://github.com/rohanmehta/krypton-core", "homepage": "https://kryptonlabs.example"},
            {"name": "krypton-eval", "created_at": "2026-12-05T00:00:00Z", "html_url": "https://github.com/rohanmehta/krypton-eval"},
        ],
        orgs=[{"login": "krypton-systems"}],
        person_name="Rohan Mehta",
        now=now_dt,
    )
    assert {s["signal_type"] for s in gh_sigs} == {"github_velocity", "cofounder_cluster"}

    clusters = detect_cofounder_clusters({
        "krypton-systems/kernel": [
            {"login": "rohanmehta", "type": "User", "contributions": 28},
            {"login": "kavyanair", "type": "User", "contributions": 19},
            {"login": "dependabot[bot]", "type": "Bot", "contributions": 5},
        ],
    })
    assert len(clusters) == 1 and "kavyanair" in clusters[0]["summary"]

    # 3. Certificate Transparency (`crt.sh`) ignoring CDN/platform domains
    crt_sigs = parse_crt_sh_certs(
        [
            {"id": 101, "common_name": "app.kryptonlabs.example", "not_before": "2026-12-12T00:00:00Z"},
            {"id": 102, "common_name": "krypton.vercel.app", "not_before": "2026-12-12T00:00:00Z"},
        ],
        stem="krypton",
        person_name="Rohan Mehta",
        github_handle="rohanmehta",
        now=now_dt,
    )
    assert len(crt_sigs) == 1 and crt_sigs[0]["domain_hint"] == "kryptonlabs.example"

    # 4. arXiv academic commercialization spinout
    arxiv_sigs = parse_academic_spinout_signals([
        {
            "name": "IonFlux",
            "founders": "Kavya Nair, Vikram Joshi",
            "website": "https://ionflux.example",
            "github_url": "https://github.com/kavyanair/ionflux",
            "arxiv_url": "https://arxiv.org/abs/2612.00123",
            "one_liner": "IonFlux thruster control stack",
        },
        {
            "name": "UniPaper",
            "founders": "Prof. Academic",
            "website": "https://cs.stanford.edu/paper",
            "github_url": "",
            "arxiv_url": "https://arxiv.org/abs/2612.00124",
            "one_liner": "Pure survey paper",
        },
    ], now=now_dt)
    assert len(arxiv_sigs) == 1 and arxiv_sigs[0]["person_name"] == "Kavya Nair"

    # 5. Form D registry mapping
    form_d_xml = """<edgarSubmission><primaryIssuer><entityName>Veloce Bio Inc</entityName></primaryIssuer>
    <relatedPersonsList><relatedPersonInfo><relatedPersonName><firstName>Tara</firstName><lastName>Menon</lastName></relatedPersonName></relatedPersonInfo></relatedPersonsList>
    <offeringData><offeringSalesAmounts><totalOfferingAmount>4500000</totalOfferingAmount></offeringSalesAmounts></offeringData></edgarSubmission>"""
    reg_sigs = parse_registry_signals([("https://sec.gov/Archives/d.xml", form_d_xml)], now=now_dt)
    assert len(reg_sigs) == 1 and "Tara Menon" in reg_sigs[0]["person_name"]

    # 6. Cross-signal triangulation scores multi-signal builder as `stealth_launching`
    combined = c_sigs + gh_sigs + crt_sigs
    scored = score_stealth_candidate(combined)
    assert scored["stealth_score"] >= 85
    assert scored["stage"] == "stealth_launching"
    assert scored["multi_signal"] is True


async def test_stealth_radar_scan_autocapture_dedup_alerts_and_gate(tmp_path: Path):
    class _FakeResp:
        def __init__(self, code: int, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    class _FakeHTTP:
        async def get(self, url: str, headers=None):
            if "/users/rohanmehta/events/public" in url:
                return _FakeResp(200, [{"type": "PushEvent", "created_at": "2026-12-15T08:00:00Z", "payload": {"commits": [{} for _ in range(14)]}}])
            if "/users/rohanmehta/repos" in url:
                return _FakeResp(200, [
                    {"name": "krypton-core", "full_name": "krypton-labs/krypton-core", "created_at": "2026-12-10T00:00:00Z", "html_url": "https://github.com/krypton-labs/krypton-core", "homepage": "https://kryptonlabs.example"},
                    {"name": "krypton-cli", "full_name": "krypton-labs/krypton-cli", "created_at": "2026-12-11T00:00:00Z", "html_url": "https://github.com/krypton-labs/krypton-cli"},
                ])
            if "/users/rohanmehta/orgs" in url:
                return _FakeResp(200, [{"login": "krypton-labs"}])
            if "/contributors" in url:
                return _FakeResp(200, [
                    {"login": "rohanmehta", "type": "User", "contributions": 30},
                    {"login": "kavyanair", "type": "User", "contributions": 22},
                ])
            if "crt.sh" in url:
                return _FakeResp(200, [{"id": 91, "common_name": "kryptonlabs.example", "not_before": "2026-12-14T00:00:00Z"}])
            return _FakeResp(200, [])

    class _FakeExa:
        def search(self, query: str, num_results: int = 8):
            return [
                SimpleNamespace(
                    url="https://www.linkedin.com/in/rohan-mehta-k/",
                    title="Rohan Mehta - Co-founder at Stealth | ex-OpenAI",
                    snippet="Left OpenAI to build AI systems. github.com/rohanmehta",
                )
            ]

    db, _, kg, fg, radar, _ = _rig(tmp_path, exa=_FakeExa(), http_client=_FakeHTTP())
    radar.watch_add("person", "Rohan Mehta", github_handle="rohanmehta", prior_org="OpenAI", domain_hint="kryptonlabs.example")
    assert len(radar.watch_list(kind="person")) == 1

    alerts: list[str] = []

    async def notify(msg: str) -> None:
        alerts.append(msg)

    res1 = await radar.scan(query="krypton", notify_fn=notify)
    assert res1["collected"] >= 4 and res1["alerted"] >= 1 and len(alerts) == 1
    assert "rohanmehta" in alerts[0].lower() or "rohan mehta" in alerts[0].lower()

    # Re-running scan with identical signals must NOT re-alert (zero spam)
    res2 = await radar.scan(query="krypton", notify_fn=notify)
    assert res2["inserted"] == 0 and res2["alerted"] == 0 and len(alerts) == 1

    # High-score stealth candidate auto-captured into FounderIntelligenceGraph & KnowledgeGraph
    founders = fg.recall("", status="watching")
    assert founders
    assert kg.query(founders[0]["canonical_name"], limit=5)

    # Taint & capability gate enforcement
    reg = CapabilityRegistry()
    radar.register_into(reg, tainted_fn=lambda txt: ["PRIVATE_NOTE"] if "secret" in txt.lower() else [])
    reg.audit()
    tools = {spec.name: spec for spec in reg.all()}
    assert set(tools) == {"stealth_watch", "stealth_scan", "stealth_radar_feed", "stealth_outreach_draft"}
    assert tools["stealth_scan"].decide({"query": "robotics"}) == "allow"
    assert tools["stealth_scan"].decide({"query": "secret portfolio"}) == "ask"
    assert "krypton" in (await tools["stealth_radar_feed"].handler({}))["content"][0]["text"].lower()
    assert tools["stealth_watch"].decide({"action": "list"}) == "allow"
    assert tools["stealth_watch"].decide({"action": "discover_alumni", "target": "secret"}) == "ask"

    # Evertrace+ Moat: MCA, Patents, Cohorts, Autonomous Alumni Builder, and Warm Outreach Draft
    mca_sigs = parse_mca_incorporations([
        SimpleNamespace(
            url="https://mca.example/u72900ka2026ptc123456",
            title="Aether Propulsion Private Limited - MCA Incorporation",
            snippet="CIN U72900KA2026PTC123456 incorporated in Bengaluru. Directors: Kabir Malhotra, Sanya Verma.",
        )
    ])
    assert len(mca_sigs) == 1 and mca_sigs[0]["person_name"] == "Kabir Malhotra" and mca_sigs[0]["signal_type"] == "registry_mca"

    pat_sigs = parse_patent_filings([
        SimpleNamespace(
            url="https://patents.example/US12345678",
            title="Hall-effect micro-thruster - Inventor: Sanya Verma",
            snippet="USPTO patent US12345678 for miniaturized electric spacecraft propulsion.",
        )
    ])
    assert len(pat_sigs) == 1 and pat_sigs[0]["person_name"] == "Sanya Verma"

    coh_sigs = parse_cohort_launches([
        SimpleNamespace(
            url="https://cohort.example/yc-w26",
            title="Y Combinator W26 Batch Highlights",
            snippet="Co-founder Siddharth Jain launching CryoCore at github.com/sidjain",
        )
    ])
    assert len(coh_sigs) == 1 and coh_sigs[0]["person_name"] == "Siddharth Jain"

    # Autonomous alumni builder adds Exa builders with GitHub handles
    added_alumni = await radar.discover_alumni_builders(["OpenAI"], limit=5)
    assert added_alumni and any(a["github_handle"] == "rohanmehta" for a in added_alumni)

    # Warm-path + signal-backed outreach draft
    fg.capture({"name": "Arjun Kapur", "company": "OpenAI", "introducer": "Ananya Joshi", "summary": "Ex-team"})
    outreach_txt = (await tools["stealth_outreach_draft"].handler({"founder": "Rohan Mehta"}))["content"][0]["text"]
    assert "Rohan Mehta" in outreach_txt and "Subject:" in outreach_txt
    db.close()
