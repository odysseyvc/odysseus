"""Offline unit tests for Frontier Capabilities 5-7:
Multimodal Zero-Friction Capture, Counterfactual & Spatial Intelligence, and A2A Federated Mesh.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

from odysseus.companion import CompanionBridge
from odysseus.decisions import Decisions
from odysseus.founder_graph import FounderIntelligenceGraph
from odysseus.journal import Journal
from odysseus.kernel.a2a import A2AHub, sanitize_mesh_fact
from odysseus.kernel.capture_fanout import MultimodalCaptureEngine, parse_brain_dump, parse_photo_intel
from odysseus.kernel.counterfactual import CounterfactualSpatialEngine, extract_travel_destinations
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.registry import REACH, CapabilityRegistry
from odysseus.schedule import ScheduleStore
from odysseus.stealth_radar import StealthRadarEngine
from odysseus.taint import Taint


class _FakeApps:
    def __init__(self) -> None:
        self.drafts: list[dict] = []

    async def draft_for_code(self, to, subject, body, *, thread_id="", cc=None, account=""):
        rec = {"to": to, "subject": subject, "body": body}
        self.drafts.append(rec)
        return {"ok": True, **rec}


def _setup(tmp_path: Path):
    db = UnifiedDB(tmp_path / "test.db")
    journal = Journal(tmp_path / "journal.jsonl", echo=False)
    return db, journal


def test_multimodal_capture_brain_dump_photo_and_laptop_context(tmp_path: Path):
    db, journal = _setup(tmp_path)
    try:
        kg = KnowledgeGraph(db, "t1", journal)
        fg = FounderIntelligenceGraph(db, "t1", journal, knowledge=kg)
        sched = ScheduleStore(tmp_path / "schedule.db")
        apps = _FakeApps()
        taint = Taint()

        fixed_now = datetime(2026, 12, 22, 10, 0)
        cap = MultimodalCaptureEngine(
            journal,
            founder_graph=fg,
            knowledge=kg,
            schedule=sched,
            apps=apps,
            taint=taint,
            now=lambda: fixed_now,
        )

        # 1. Voice-note brain dump fan-out
        dump = (
            "Met Priya Nair from OrbitForge AI in Bengaluru today. Intro from Vikram Rao. "
            "Reach priya@orbitforge.ai. Strong tech team — revisit in 3 months."
        )
        parsed = parse_brain_dump(dump, now=fixed_now)
        assert parsed["person_name"] == "Priya Nair"
        assert "OrbitForge" in parsed["company"]
        assert parsed["city"] == "Bengaluru"
        assert parsed["email"] == "priya@orbitforge.ai"
        assert parsed["revisit_date"] == (fixed_now + timedelta(days=90)).strftime("%Y-%m-%d")

        res_dump = asyncio.run(cap.fanout_brain_dump(dump, stage_draft=True, schedule_reminder=True))
        assert res_dump["founder_id"]
        assert res_dump["reminder_id"]
        assert res_dump["draft_staged"] is True
        assert len(apps.drafts) == 1
        assert fg.recall("OrbitForge", limit=2)

        # 2. Photo-to-Graph OCR intel
        badge_ocr = (
            "Arjun Mehta\n"
            "CTO, NovaScale Robotics\n"
            "arjun@novascale.ai\n"
            "https://linkedin.com/in/arjun-mehta-example\n"
            "San Francisco"
        )
        contacts = parse_photo_intel(badge_ocr)
        assert len(contacts) == 1
        assert contacts[0]["name"] == "Arjun Mehta"
        assert contacts[0]["email"] == "arjun@novascale.ai"

        res_photo = asyncio.run(cap.ingest_photo_intel(badge_ocr, stage_draft=True))
        assert len(res_photo["contacts"]) == 1
        assert res_photo["drafts_staged"] == 1

        # 3. Live laptop context (disconnected graceful message + connected RPC with taint)
        res_disc = asyncio.run(cap.capture_laptop_context())
        assert res_disc["connected"] is False

        class _FakeBridge:
            offered = True

            async def rpc(self, method, params, device=""):
                return True, {"device": "laptop-1", "os": "macOS", "frontmost_app": "Keynote", "clipboard": "OrbitForge slide 3"}

        cap._companion = _FakeBridge()
        res_conn = asyncio.run(cap.capture_laptop_context(include_clipboard=True))
        assert res_conn["connected"] is True
        assert res_conn["frontmost_app"] == "Keynote"
        assert any("laptop companion context" in s for s in taint.sources)
    finally:
        db.close()


def test_counterfactual_anti_portfolio_and_travel_serendipity(tmp_path: Path):
    db, journal = _setup(tmp_path)
    try:
        dec = Decisions(tmp_path / "decisions.jsonl")
        dec.add("AlphaGrid", "pass", "pass", reason="Too early", domain="alphagrid.example")
        dec.event("AlphaGrid", "Raised $12M Series A led by TopFund in Nov 2026.")
        dec.add("BetaLabs", "pass", "pass", reason="Market", domain="betalabs.example")

        fg = FounderIntelligenceGraph(db, "t1", journal)
        sr = StealthRadarEngine(db, "t1", journal, founder_graph=fg)

        # Capture a neglected high-conviction founder in Bengaluru
        cap_res = fg.capture({
            "name": "Rohan Kapoor",
            "company": "HeliosCompute",
            "email": "rohan@helioscompute.example",
            "status": "watching",
            "tags": ["Bengaluru"],
            "summary": "Ex-DeepMind infra builder working on inference.",
        })
        cap_id = cap_res.get("founder_id") or cap_res.get("id")
        if not cap_id and isinstance(cap_res.get("founder"), dict):
            cap_id = cap_res["founder"].get("id")
        assert cap_id, f"unexpected capture return: {cap_res}"
        old_ts = (datetime.now() - timedelta(days=140)).replace(microsecond=0).isoformat()
        with db._lock:
            db._conn.execute(
                "UPDATE founder_entities SET pedigree_score = 85, momentum_score = 70, relationship_score = 18.0, last_touched_at = ? WHERE id = ?",
                (old_ts, cap_id),
            )
            db._conn.commit()

        apps = _FakeApps()
        engine = CounterfactualSpatialEngine(
            db, "t1", journal, decisions=dec, founder_graph=fg, stealth_radar=sr, apps=apps
        )

        # Anti-Portfolio Time Machine
        audit = engine.anti_portfolio_audit(days=365, recalibrate=True)
        assert audit["total_passed"] == 2
        assert audit["breakout_misses"] == 1
        assert audit["top_blindspot_reason"] == "Too early"
        assert audit["recalibrated"] is True

        # Travel destination extraction + serendipity scan
        events = [
            {"summary": "Flight SFO -> BLR", "start": {"dateTime": "2026-12-25T09:00:00"}},
            {"summary": "Team standup", "start": {"dateTime": "2026-12-23T10:00:00"}},
        ]
        dests = extract_travel_destinations(events)
        assert len(dests) == 1 and dests[0]["city"] == "Bengaluru"

        scan = asyncio.run(engine.travel_serendipity_scan(events=events, stage_drafts=True))
        assert len(scan["matches"]) == 1
        assert scan["matches"][0]["name"] == "Rohan Kapoor"
        assert scan["drafts_staged"] == 1
        assert len(apps.drafts) == 1
    finally:
        db.close()


def test_a2a_federated_mesh_intros_and_pinned_sync(tmp_path: Path):
    db_a, journal_a = _setup(tmp_path / "a")
    db_b, journal_b = _setup(tmp_path / "b")
    try:
        apps_b = _FakeApps()
        notified_b: list[str] = []

        # Route HTTP between peer A and peer B in memory
        async def _http_a(method, url, headers, body=None, timeout=30.0):
            return await peer_b.handle_inbound_envelope(body)

        async def _http_b(method, url, headers, body=None, timeout=30.0):
            return await peer_a.handle_inbound_envelope(body)

        peer_a = A2AHub(tmp_path / "a.pem", journal_a, public_url="https://agent-a.example.com", db=db_a, tenant_id="ta", http=_http_a)
        peer_b = A2AHub(tmp_path / "b.pem", journal_b, public_url="https://agent-b.example.com", db=db_b, tenant_id="tb", apps=apps_b, notify=notified_b.append, http=_http_b)

        # Agent card advertises mesh & double opt-in without leaking private data
        card = peer_b.agent_card()
        assert card["mesh_capable"] is True and card["double_opt_in_intros"] is True

        # 1. Double-opt-in warm intro request creates pending_owner row on B without leaking anything
        ok_req, msg_req = asyncio.run(peer_a.request_intro(
            "https://agent-b.example.com",
            "Elena Vance",
            target_company="QuantumDock",
            requester_name="Partner A",
            context_pitch="Building industrial robotics simulation.",
        ))
        assert ok_req is True
        inbound_reqs = peer_b.list_intro_requests(status="pending_owner")
        assert len(inbound_reqs) == 1
        assert len(notified_b) == 1
        rid = inbound_reqs[0]["id"]

        # Owner on B approves -> sends signed response & stages double-opt-in Gmail draft (never sends)
        ok_resp, _ = asyncio.run(peer_b.respond_intro(rid, "approved", note="Happy to connect.", stage_draft=True, intro_email="elena@quantumdock.example"))
        assert ok_resp is True
        assert len(apps_b.drafts) == 1

        # 2. Unpinned mesh.sync MUST be rejected with 403
        untrusted_env = peer_a.sign_envelope("mesh.sync", {"facts": [{"entity_name": "SecretCo", "email": "leak@x.com"}]})
        st_deny, body_deny = asyncio.run(peer_b.handle_inbound_envelope(untrusted_env))
        assert st_deny == 403 and body_deny["error"] == "untrusted_mesh_peer"

        # 3. Privacy scrubber drops emails/notes/tokens
        scrubbed = sanitize_mesh_fact({
            "entity_name": "VectorForge",
            "domain": "vectorforge.ai",
            "stage": "diligence",
            "email": "founder@vectorforge.ai",
            "private_note": "Never share this!",
            "api_token": "sk-secret123",
            "summary": "Public launch with strong GitHub stars",
        })
        assert scrubbed["entity_name"] == "VectorForge"
        assert "email" not in scrubbed and "private_note" not in scrubbed and "api_token" not in scrubbed

        # 4. After pinning A's Ed25519 key on B, mesh.sync succeeds
        peer_b.trust_peer("https://agent-a.example.com", peer_a.public_key_b64, label="Partner A", trust_level="firm_mesh")
        ok_sync, msg_sync = asyncio.run(peer_a.sync_mesh_facts(
            "https://agent-b.example.com",
            facts=[{"entity_name": "VectorForge", "domain": "vectorforge.ai", "stage": "diligence", "email": "strip@me.com", "summary": "Strong velocity"}],
        ))
        assert ok_sync is True and "1 sanitized" in msg_sync
        facts_on_b = peer_b.list_mesh_facts()
        assert len(facts_on_b) == 1 and facts_on_b[0]["entity_name"] == "VectorForge"
        assert "strip@me.com" not in str(facts_on_b[0])

        # 5. All outbound/trust A2A tools MUST be floor=True, never_cover=True, risk=REACH
        reg = CapabilityRegistry()
        peer_a.register_into(reg)
        for tool_name in ("a2a_negotiate", "a2a_request_intro", "a2a_respond_intro", "a2a_peer_trust", "a2a_mesh_sync"):
            sp = reg.get(tool_name)
            assert sp is not None, f"missing {tool_name}"
            assert sp.risk == REACH and sp.floor is True and sp.never_cover is True
    finally:
        db_a.close()
        db_b.close()
