"""Tests for the SOTA Founder Intelligence Graph (`odysseus/founder_graph.py`).

Uses strictly fictional names and companies across every fixture.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from odysseus.founder_graph import FounderIntelligenceGraph
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.prefetch import SpeculativePrefetcher
from odysseus.kernel.registry import CapabilityRegistry


def _rig(tmp_path: Path, *, now_ref: list[datetime] | None = None, exa: object = None, second_call: object = None):
    clock = (lambda: now_ref[0]) if now_ref is not None else datetime.now
    db = UnifiedDB(tmp_path / "unified.db", now=clock)
    journal = Journal(tmp_path / "journal.jsonl")
    kg = KnowledgeGraph(db, "owner-1", journal, now=clock)
    fg = FounderIntelligenceGraph(
        db, "owner-1", journal, knowledge=kg, exa=exa, second_call=second_call, now=clock,
    )
    return db, journal, kg, fg


def test_identifier_dedup_and_idempotent_friday_review_ingestion(tmp_path: Path):
    _, _, kg, fg = _rig(tmp_path)

    # First Friday Review ingest: batch capture
    r1 = fg.capture({
        "name": "Maya Kulkarni",
        "company": "Orbital Grid",
        "email": "maya@orbitalgrid.example",
        "linkedin": "https://www.linkedin.com/in/maya-kulkarni-og/",
        "team_member": "Nikhil",
        "channel": "friday_review_email",
        "verdict": "met",
        "introducer": "Ananya Joshi",
        "summary": "Building solid-state micro-inverters; ex-hardware lead.",
        "source_ref": "thread:friday-review-dec-12#row1",
        "date": "2026-12-12",
    })
    assert r1["created"] is True and r1["interaction_added"] is True
    assert r1["domain"] == "orbitalgrid.example"

    # Identical Friday Review row re-scraped -> ZERO duplicate founder & ZERO duplicate interaction
    r_dup = fg.capture({
        "name": "Maya Kulkarni",
        "company": "Orbital Grid",
        "email": "MAYA@ORBITALGRID.EXAMPLE",
        "team_member": "Nikhil",
        "channel": "friday_review_email",
        "verdict": "met",
        "summary": "Building solid-state micro-inverters; ex-hardware lead.",
        "source_ref": "thread:friday-review-dec-12#row1",
        "date": "2026-12-12",
    })
    assert r_dup["id"] == r1["id"] and r_dup["created"] is False and r_dup["interaction_added"] is False

    # Same founder later sends a chat/WhatsApp debrief using only LinkedIn URL & new email alias -> resolves same entity
    r_chat = fg.capture({
        "name": "M. Kulkarni",
        "linkedin": "https://linkedin.com/in/maya-kulkarni-og",
        "email": "maya.personal@gmail.com",
        "channel": "whatsapp_chat",
        "verdict": "diligence",
        "summary": "Shared v2 deck with Q4 pilot metrics.",
        "date": "2026-12-15",
    })
    assert r_chat["id"] == r1["id"] and r_chat["created"] is False and r_chat["interaction_added"] is True
    hist = fg.history(r1["id"])
    assert hist is not None and len(hist["interactions"]) == 2
    assert any(k["kind"] == "email" and k["value"] == "maya.personal@gmail.com" for k in hist["identifiers"])
    assert fg._sync_kg_edges is not None
    fg._sync_kg_edges([{"sub": "Maya Kulkarni", "pred": "founded", "obj": "Orbital Grid", "note": "test"}])
    assert any(e["object"] == "Orbital Grid" for e in kg.query("Maya Kulkarni"))


async def test_borderline_llm_adjudication_and_zero_false_merge_on_same_first_name(tmp_path: Path):
    calls: list[str] = []

    async def fake_second_call(prompt: str) -> str:
        calls.append(prompt)
        return "YES" if "Kestrel" in prompt else "NO"

    _, _, _, fg = _rig(tmp_path, second_call=fake_second_call)
    a = await fg.capture_async({"name": "Rohan Nair", "company": "Kestrel Robotics", "channel": "email", "summary": "Seed deck"})
    # Spelling variation + same company suffix variant ("Kestrel" vs "Kestrel Robotics") -> borderline or hybrid resolves same ID
    b = await fg.capture_async({"name": "Rohan S. Nair", "company": "Kestrel", "channel": "whatsapp_chat", "summary": "Met for coffee"})
    assert b["id"] == a["id"]

    # Completely different person sharing a common first name at another company must NOT merge
    c = await fg.capture_async({"name": "Rohan Verma", "company": "Basalt Bio", "channel": "email", "summary": "Biotech inbound"})
    assert c["id"] != a["id"] and c["created"] is True


def test_reversible_merge_unmerge_and_bitemporal_career_trajectory(tmp_path: Path):
    now_ref = [datetime(2026, 6, 1, 10, 0, 0)]
    _, _, _, fg = _rig(tmp_path, now_ref=now_ref)

    f1 = fg.capture({
        "name": "Sora Chen",
        "company": "OldSpark AI",
        "status": "passed",
        "prior_companies": ["CloudScale Inc"],
        "summary": "Too early on enterprise pipeline.",
        "date": "2026-06-01",
    })
    now_ref[0] = datetime(2026, 11, 15, 10, 0, 0)
    f2 = fg.capture({
        "name": "Sora Chen",
        "company": "Veloce Compute",
        "domain": "velocecompute.example",
        "status": "diligence",
        "summary": "Second time around with flagship inference compiler.",
        "date": "2026-11-15",
    })
    assert f2["id"] != f1["id"]

    merged = fg.merge_founders(f2["id"], f1["id"], reason="stealth_rebrand")
    assert merged["winner_id"] == f2["id"] and merged["moved_interactions"] == 1
    assert len(fg.recall("Sora Chen")) == 1

    # Full history preserves both companies and interactions
    h = fg.history(f2["id"])
    assert h is not None and len(h["interactions"]) == 2
    assert {a["object_val"] for a in h["assertions"] if a["predicate"] == "current_company"} == {"Veloce Compute", "OldSpark AI"}

    # Reversible unmerge restores loser cleanly
    unm = fg.unmerge_founder(merged["merge_id"])
    assert unm["restored_id"] == f1["id"]
    assert len(fg.recall("Sora Chen")) == 2
    assert len(fg.history(f1["id"])["interactions"]) == 1


def test_affinity_relationship_decay_and_export_rows(tmp_path: Path):
    now_ref = [datetime(2026, 12, 16, 12, 0, 0)]
    _, _, _, fg = _rig(tmp_path, now_ref=now_ref)

    cold = fg.capture({
        "name": "Deepak Hegde",
        "company": "Cobalt Foundry",
        "channel": "scout",
        "verdict": "watching",
        "summary": "Public GitHub trending repo.",
        "date": "2025-06-01",
    })
    warm = fg.capture({
        "name": "Tanya Sethi",
        "company": "Looma Photonics",
        "team_member": "Vikram",
        "channel": "granola",
        "verdict": "diligence",
        "introducer": "Karan Mehta",
        "summary": "Deep 45m technical review on optical interconnects.",
        "revisit_at": "2026-12-10",
        "date": "2026-12-15",
    })
    assert warm["relationship_score"] > cold["relationship_score"]
    assert "Team: Vikram" in warm["warmest_path"] and "Intro: Karan Mehta" in warm["warmest_path"]

    rows = fg.export_rows()
    assert len(rows) == 2 and rows[0]["name"] == "Tanya Sethi"
    due = fg.recall("", revisit_due=True)
    assert [r["canonical_name"] for r in due] == ["Tanya Sethi"]


async def test_waterfall_enrichment_resurfacing_prefetch_and_security_registry(tmp_path: Path):
    now_ref = [datetime(2026, 12, 16, 12, 0, 0)]

    class _FakeExa:
        def search(self, query: str, num_results: int = 5):
            return [
                SimpleNamespace(
                    url="https://www.linkedin.com/in/vikram-bose-q/",
                    title="Vikram Bose - Co-founder at QuantaFab | ex-OpenAI & YC W25",
                    snippet="Launched seed round hardware compiler on GitHub.",
                ),
                SimpleNamespace(
                    url="https://github.com/quantafab",
                    title="QuantaFab GitHub",
                    snippet="Seed robotics stack",
                ),
            ]

    db, journal, _, fg = _rig(tmp_path, now_ref=now_ref, exa=_FakeExa())
    alerts: list[str] = []

    async def notify(msg: str) -> None:
        alerts.append(msg)

    cap = await fg.capture_async({
        "name": "Vikram Bose",
        "company": "QuantaFab",
        "status": "revisit",
        "revisit_at": "2026-12-15",
        "team_member": "Nikhil",
        "summary": "Check back after tape-out.",
        "date": "2026-10-01",
    }, auto_enrich=False)

    enriched = await fg.enrich_founder(cap["id"])
    assert enriched["enriched"] is True and enriched["pedigree_score"] >= 20
    hist = fg.history(cap["id"])
    assert any(i["kind"] == "linkedin" for i in hist["identifiers"])
    assert any(i["kind"] == "github" for i in hist["identifiers"])

    # Due revisit resurfaces once per day
    lines1 = await fg.check_deltas(notify)
    lines2 = await fg.check_deltas(notify)
    assert len(lines1) == 1 and len(alerts) == 1 and "Vikram Bose" in alerts[0]
    assert lines2 == []

    # SpeculativePrefetcher surfaces known founder context automatically when mentioned
    pf = SpeculativePrefetcher(db, "owner-1", founder_graph=fg)
    res = await pf.prefetch("Have we met Vikram Bose before?")
    assert "founders" in res.sources and "QuantaFab" in res.block

    # CapabilityRegistry audit & taint enforcement
    reg = CapabilityRegistry()
    fg.register_into(reg, tainted_fn=lambda txt: ["PRIVATE_PROJECT"] if "secret" in txt.lower() else [])
    reg.audit()
    tools = {spec.name: spec for spec in reg.all()}
    assert set(tools) == {"founder_capture", "founder_recall", "founder_history", "founder_merge", "founder_enrich", "founder_export", "founder_debrief", "founder_backfill"}
    assert tools["founder_enrich"].decide({"founder": "Vikram Bose"}) == "allow"
    assert tools["founder_enrich"].decide({"founder": "secret project"}) == "ask"
    assert isinstance(json.loads((await tools["founder_export"].handler({}))["content"][0]["text"]), list)


async def test_ambient_capture_breakout_watcher_and_tool_server_wiring(tmp_path: Path):
    import odysseus.tools as tools_mod
    from test_slice import FakeSpec

    now_ref = [datetime(2026, 12, 16, 12, 0, 0)]

    class _FakeApps:
        async def my_address(self) -> str:
            return "partner@fund.example"

        async def messages(self, q: str, limit: int = 40):
            return [
                {
                    "id": "m_promo",
                    "from": "Newsletter <digest@substack.example>",
                    "subject": "Weekly Tech Digest",
                    "labelIds": ["CATEGORY_PROMOTIONS"],
                },
                {
                    "id": "m_team",
                    "from": "Colleague <colleague@fund.example>",
                    "subject": "Internal note",
                },
                {
                    "id": "m_founder",
                    "from": "Anika Rao <anika@vortexrobotics.example>",
                    "subject": "Intro + Seed Pitch Deck — Vortex Robotics",
                    "snippet": "Raising a $3M pre-seed for industrial autonomy.",
                    "messageTimestamp": "2026-12-15T10:00:00Z",
                },
            ]

        async def events_between(self, since, until):
            return [
                {
                    "id": "ev_1",
                    "summary": "Founder Sync: Vortex Robotics",
                    "start": {"dateTime": "2026-12-15T15:00:00+05:30"},
                    "attendees": [
                        {"email": "partner@fund.example", "self": True},
                        {"email": "dev@vortexrobotics.example", "displayName": "Dev Sharma"},
                    ],
                }
            ]

    class _FakeExa:
        def search(self, query: str, num_results: int = 5):
            return [
                SimpleNamespace(
                    url="https://novaorbital.example",
                    title="Devika Sen - Launched Nova Orbital seed round",
                    snippet="Seed round closed for orbital propulsion hardware.",
                )
            ]

    db = UnifiedDB(tmp_path / "amb.db", now=lambda: now_ref[0])
    j = Journal(tmp_path / "amb.jsonl")
    kg = KnowledgeGraph(db, "owner-1", j, now=lambda: now_ref[0])
    fg = FounderIntelligenceGraph(
        db, "owner-1", j, knowledge=kg, apps=_FakeApps(), exa=_FakeExa(), now=lambda: now_ref[0],
    )

    stats = await fg.ingest_ambient_sources(days=3)
    assert stats["created"] == 2
    assert await fg.ingest_ambient_sources(days=3) == {"candidates": 2, "created": 0, "interactions": 0}
    assert any(r["canonical_name"] == "Anika Rao" for r in fg.recall("Vortex"))
    assert any(r["canonical_name"] == "Dev Sharma" for r in fg.recall("Dev Sharma"))

    # Anti-portfolio breakout watcher on a stale passed founder
    await fg.capture_async({
        "name": "Devika Sen",
        "company": "Nova Orbital",
        "status": "passed",
        "date": "2026-10-01",
        "summary": "Too early at first meeting.",
    })
    alerts: list[str] = []

    async def notify(msg: str) -> None:
        alerts.append(msg)

    deltas = await fg.check_deltas(notify)
    assert deltas and len(alerts) == 1 and "Breakout Radar" in alerts[0] and "Devika Sen" in alerts[0]
    # Re-running check_deltas does not re-alert
    assert await fg.check_deltas(notify) == [] and len(alerts) == 1

    # Verify make_tool_server exposes both founder_* and stealth_* when passed cleanly
    from odysseus.memory import MemoryStore
    from odysseus.stealth_radar import StealthRadarEngine
    captured = {}

    def _cap(name, tools, **more):
        captured["names"] = {t.name for t in tools}
        return {"name": name}

    orig = tools_mod.create_sdk_mcp_server
    tools_mod.create_sdk_mcp_server = _cap
    try:
        sr = StealthRadarEngine(db, "owner-1", j, founder_graph=fg)
        tools_mod.make_tool_server(FakeSpec(), j, MemoryStore(tmp_path / "m"), founder_graph=fg, stealth_radar=sr)
        assert {"founder_capture", "founder_recall", "founder_debrief", "stealth_watch", "stealth_scan", "stealth_radar_feed", "stealth_outreach_draft"} <= captured["names"]
    finally:
        tools_mod.create_sdk_mcp_server = orig

    # Post-call close-loop debrief captures founder + creates Gmail draft (never sends)
    drafted = []

    class _DraftApps:
        def handlers(self):
            async def _mail_draft(args):
                drafted.append(args)
                return {"content": [{"type": "text", "text": "Draft id dr_1"}]}
            return {"mail_draft": _mail_draft}

    fg._apps = _DraftApps()
    deb = await fg.debrief_founder({
        "name": "Devika Sen",
        "company": "Nova Orbital",
        "status": "revisit",
        "revisit_at": "2027-01-15",
        "summary": "Great propulsion test milestones; reconnect post-Q1.",
        "draft_to": "devika@novaorbital.example",
        "draft_body": "Great speaking today — let's reconnect in January.",
    })
    assert deb["draft_created"] is True and len(drafted) == 1 and drafted[0]["to"] == "devika@novaorbital.example"

    # Pre-meeting Briefer includes Founder Graph + Stealth Radar context in its prompt
    from odysseus.brief import Briefer
    from odysseus.journal import Ledger
    seen_prompts = []

    async def _run_brief(p):
        seen_prompts.append(p)
        return "done", "Who: Devika Sen at Nova Orbital.", 0.01

    br = Briefer(
        lambda s, e: _FakeApps().events_between(s, e),
        _run_brief,
        notify,
        j,
        Ledger(j),
        10.0,
        now=lambda: now_ref[0],
        founder_graph=fg,
        stealth_radar=sr,
    )
    gctx = br._graph_context([{"name": "Devika Sen", "email": "devika@novaorbital.example"}])
    assert "Nova Orbital" in gctx and "revisit" in gctx
    db.close()
