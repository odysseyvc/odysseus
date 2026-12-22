"""Offline unit tests for Generalist Kernel Phase 1:
1. Universal Bi-Temporal Personal Life & Contact Graph (`LifeGraph`)
2. Pure-generalist operation with `founder_graph=None`
3. Verified DAG Task Planner & Strategy Escalation (`TaskGraphEngine`)
4. Turn-1 routing for `contact_*` and `task_plan_*`
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from odysseus.journal import Journal
from odysseus.kernel.capture_fanout import MultimodalCaptureEngine
from odysseus.kernel.counterfactual import CounterfactualSpatialEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.durable import DurableRunJournal
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.life_graph import LifeGraph
from odysseus.kernel.morning import MorningBriefEngine
from odysseus.kernel.prefetch import SpeculativePrefetcher
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.shadow_twin import ShadowTwinEngine
from odysseus.kernel.task_graph import ESCALATION_LADDER, TaskGraphEngine, next_strategy, validate_dag
from odysseus.kernel.verifier import PostConditionVerifier


class _FakeApps:
    def __init__(self, events=None) -> None:
        self.drafts: list[dict] = []
        self._events = list(events or [])

    async def my_address(self) -> str:
        return "owner@example.com"

    async def busy_between(self, _s, _e):
        return []

    async def events_between(self, _s, _e):
        return list(self._events)

    async def messages_for_code(self, _q, limit=5, *, verbose=False):
        return []

    async def draft_for_code(self, to, subject, body, *, thread_id="", cc=None, account=""):
        rec = {"to": to, "subject": subject, "body": body}
        self.drafts.append(rec)
        return {"ok": True, **rec}


def test_life_graph_bitemporal_alias_merge_and_decay(tmp_path: Path):
    db = UnifiedDB(tmp_path / "lg.db")
    try:
        journal = Journal(tmp_path / "lg.jsonl", echo=False)
        kg = KnowledgeGraph(db, "t1", journal)
        lg = LifeGraph(db, "t1", journal, knowledge=kg)

        # Create contact with city + phone + email
        c1 = lg.upsert_contact({
            "name": "Jordan Patel",
            "email": "jordan@northstar.example",
            "phone": "+1 415 555 0199",
            "organization": "Northstar",
            "city": "San Francisco",
            "relation": "colleague",
            "summary": "Initial architecture sync",
        })
        assert c1["created"] is True

        # Update via phone alias -> resolves to SAME entity & supersedes city bi-temporally
        c1_upd = lg.upsert_contact({
            "name": "Jordan Patel",
            "phone": "415-555-0199",
            "city": "London",
            "summary": "Relocated to London office",
        })
        assert c1_upd["id"] == c1["id"]
        assert c1_upd["created"] is False

        hist = lg.history("jordan@northstar.example")
        assert hist is not None
        assert hist["city"] == "London"
        city_asserts = [a for a in hist["assertions"] if a["predicate"] == "lives_in"]
        assert len(city_asserts) == 2
        assert any(a["object_val"] == "San Francisco" and a["valid_until"] for a in city_asserts)
        assert any(a["object_val"] == "London" and not a["valid_until"] for a in city_asserts)

        # Duplicate merge + lossless unmerge
        c2 = lg.upsert_contact({
            "name": "J. Patel",
            "email": "jpatel@personal.example",
            "city": "London",
            "relation": "friend",
        })
        assert c2["id"] != c1["id"]
        merged = lg.merge_entities(c1["id"], c2["id"])
        assert merged["merge_id"]
        assert len(lg.recall("Patel")) == 1

        lg.unmerge_entity(merged["merge_id"])
        assert len(lg.recall("Patel")) == 2

        # Ambient mail/calendar ingestion skips automated senders
        added_m = lg.ingest_mail_headers([
            {"from": "No Reply <noreply@service.example>", "subject": "Receipt", "threadId": "x1"},
            {"from": "Sam Chen <sam@cobalt.example>", "subject": "Dinner Friday", "threadId": "x2"},
        ])
        assert added_m == 1
        assert lg.recall("Sam Chen")
    finally:
        db.close()


def test_generalist_mode_without_vc_pack(tmp_path: Path):
    db = UnifiedDB(tmp_path / "gen.db")
    try:
        journal = Journal(tmp_path / "gen.jsonl", echo=False)
        lg = LifeGraph(db, "t1", journal)
        kg = KnowledgeGraph(db, "t1", journal)
        due_day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        c = lg.upsert_contact({
            "name": "Hannah Brooks",
            "email": "hannah@verve.example",
            "organization": "Verve Studio",
            "city": "Tokyo",
            "relation": "friend",
            "follow_up_at": due_day,
            "importance_score": 90,
        })
        old_ts = (datetime.now() - timedelta(days=110)).replace(microsecond=0).isoformat()
        with db._lock:
            db._conn.execute("UPDATE life_entities SET last_touched_at = ?, relationship_score = 15.0 WHERE id = ?", (old_ts, c["id"]))
            db._conn.commit()

        events = [{"summary": "Flight SFO -> HND", "start": {"dateTime": "2026-12-26T10:00:00"}, "end": {"dateTime": "2026-12-26T14:00:00"}}]
        apps = _FakeApps(events=events)

        # 1. SpeculativePrefetcher surfaces LifeGraph contact with founder_graph=None
        pre = SpeculativePrefetcher(db, "t1", life_graph=lg, founder_graph=None)
        pr = asyncio.run(pre.prefetch("Remind me to email Hannah Brooks before my flight", timeout_ms=250.0))
        assert "CONTACTS MENTIONED" in pr.block and "Hannah Brooks" in pr.block

        # 2. ShadowTwin recognizes general contact with founder_graph=None
        twin = ShadowTwinEngine(db, "t1", journal, apps=apps, founder_graph=None, life_graph=lg, cooldown_s=0.0)
        res_st = asyncio.run(twin.process_messages([
            {"messageId": "m1", "threadId": "t1", "sender": "Hannah Brooks <hannah@verve.example>", "subject": "Checking in", "messageText": "Hope you are doing well this season."}
        ]))
        assert res_st["staged"] == 1
        assert res_st["drafts"][0]["category"] == "known_contact"

        # 3. CaptureBrainDump populates LifeGraph with founder_graph=None
        cap = MultimodalCaptureEngine(journal, founder_graph=None, life_graph=lg, knowledge=kg, apps=apps)
        res_cap = asyncio.run(cap.fanout_brain_dump("Met Daniel Cho from Atlas Design in London today. Reach daniel@atlas.example. Revisit in 2 weeks."))
        assert res_cap["contact_id"] and not res_cap["founder_id"]
        assert lg.recall("Daniel Cho")

        # 4. Travel Serendipity matches LifeGraph Tokyo contact with founder_graph=None
        cf = CounterfactualSpatialEngine(db, "t1", journal, founder_graph=None, life_graph=lg, apps=apps)
        res_tr = asyncio.run(cf.travel_serendipity_scan(events=events, stage_drafts=True))
        assert any(m["name"] == "Hannah Brooks" for m in res_tr["matches"])

        # 5. MorningBrief includes due LifeGraph follow-ups with founder_graph=None
        mb = MorningBriefEngine(apps, None, None, None, journal, founder_graph=None, life_graph=lg)
        brief = asyncio.run(mb.build_brief())
        assert "Follow-ups due" in brief["text"] and "Hannah Brooks" in brief["text"]
    finally:
        db.close()


def test_task_graph_dag_parallel_verify_escalate_and_resume(tmp_path: Path):
    db = UnifiedDB(tmp_path / "dag.db")
    try:
        journal = Journal(tmp_path / "dag.jsonl", echo=False)
        dur = DurableRunJournal(db, "t1", journal)
        ver = PostConditionVerifier()
        tg = TaskGraphEngine(db, "t1", journal, verifier=ver, durable=dur)

        # Cycle MUST be rejected
        ok_cyc, msg_cyc = validate_dag([
            {"node_id": "a", "depends_on": ["b"]},
            {"node_id": "b", "depends_on": ["a"]},
        ])
        assert ok_cyc is False and "cycle" in msg_cyc.lower()

        # Escalation ladder ordering
        assert ESCALATION_LADDER == ("api", "code", "browser_dom", "browser_vision", "human")
        assert next_strategy("api") == "code"
        assert next_strategy("browser_vision") == "human"
        assert next_strategy("human") is None

        # Post-condition check catches unmet contains:/json_key:
        r_bad = ver.verify_postcondition("web_search", {}, {"content": "hello world"}, expected="json_key:price")
        assert r_bad.ok is False and r_bad.silent_failure is True
        r_ok = ver.verify_postcondition("web_search", {}, {"content": '{"price": 420}'}, expected="json_key:price")
        assert r_ok.ok is True

        # Create parallel diamond DAG: (a || b) -> c
        plan = tg.create_plan("Kyoto Trip", "Compare flights & hotels", [
            {"node_id": "a", "title": "Search flights", "tool_name": "web_search", "expected_postcondition": "json_key:price"},
            {"node_id": "b", "title": "Search hotels", "tool_name": "web_search", "expected_postcondition": "contains:kyoto"},
            {"node_id": "c", "title": "Stage itinerary", "tool_name": "mail_draft", "depends_on": ["a", "b"], "expected_postcondition": "non_empty"},
        ])
        gid = plan["graph_id"]
        seen_runs: dict[str, int] = {}

        async def _exec(node):
            nid = node["node_id"]
            seen_runs[nid] = seen_runs.get(nid, 0) + 1
            if nid == "a" and node["strategy_tier"] == "api":
                # Simulate repeated API failure -> should escalate to `code`!
                return {"content": "rate limit exceeded", "is_error": True}
            if nid == "a":
                return {"content": '{"price": 780}'}
            if nid == "b":
                return {"content": "Found 3 refundable Kyoto hotels."}
            return {"content": "Itinerary draft saved."}

        res = asyncio.run(tg.resume_graph(gid, _exec, max_waves=10))
        assert res["graph_status"] == "done"
        assert seen_runs["b"] == 1  # verified once, NEVER re-run during retries of `a`!
        assert seen_runs["c"] == 1  # ran only after BOTH `a` and `b` verified!
        assert seen_runs["a"] == 3  # 2 api attempts -> escalated to `code` -> verified!
        assert "done" in tg.format_status(gid)

        # Resume again on finished graph executes 0 nodes
        res2 = asyncio.run(tg.resume_graph(gid, _exec))
        assert res2["executed"] == 0 and res2["graph_status"] == "done"
    finally:
        db.close()


def test_turn1_routing_life_and_task_graph():
    router = IntentToolRouter(max_tools=26)
    schemas = [
        {"name": n, "description": n.replace("_", " ")}
        for n in (
            "web_search", "recall", "remember", "schedule", "mail_search", "calendar_list",
            "contact_upsert", "contact_recall", "contact_history", "contact_merge",
            "task_plan_create", "task_plan_status", "task_plan_step",
            "shadow_twin_list", "adversarial_debate", "build_living_microapp",
        )
    ]
    _, d1 = router.route("Update my contact address book for who lives in Tokyo", schemas)
    assert "contact_upsert" in d1.selected_names or "contact_recall" in d1.selected_names
    _, d2 = router.route("Create a multi-step plan with checkpoints in a task graph", schemas)
    assert "task_plan_create" in d2.selected_names
