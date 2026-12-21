"""Offline unit tests for Frontier Capabilities 1-4:
Shadow Twin, Skill Compiler, Adversarial Debate Engine, and Living Micro-Apps.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.debate import AdversarialDebateEngine
from odysseus.kernel.evolve import EvolutionEngine
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.microapps import LivingMicroAppEngine, safe_json_embed
from odysseus.kernel.registry import REACH, CapabilityRegistry
from odysseus.kernel.shadow_twin import ShadowTwinEngine, classify_high_signal_email
from odysseus.kernel.skill_compiler import SkillCompiler, validate_compiled_code, verify_compiled_in_sandbox
from odysseus.pages_out import read_html
from odysseus.taint import Taint
from odysseus.toolsmith import Toolsmith


class _FakeApps:
    def __init__(self) -> None:
        self.drafts: list[dict] = []
        self.sent: list[dict] = []

    async def my_address(self) -> str:
        return "owner@example.com"

    async def busy_between(self, start, end):
        return []

    async def draft_for_code(self, to, subject, body, *, thread_id="", cc=None, account=""):
        rec = {"to": to, "subject": subject, "body": body, "thread_id": thread_id, "account": account}
        self.drafts.append(rec)
        return {"ok": True, **rec}

    async def send_for_code(self, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})
        raise AssertionError("ShadowTwin must NEVER send emails externally!")


def _setup(tmp_path: Path):
    db = UnifiedDB(tmp_path / "test.db")
    journal = Journal(tmp_path / "journal.jsonl", echo=False)
    return db, journal


def test_shadow_twin_filters_bulk_and_stages_draft_only(tmp_path: Path):
    db, journal = _setup(tmp_path)
    try:
        apps = _FakeApps()
        notified: list[str] = []
        with db._lock:
            db._conn.execute(
                "CREATE TABLE IF NOT EXISTS correction_traces ("
                "id TEXT PRIMARY KEY, tenant_id TEXT, category TEXT, lesson TEXT, context TEXT, created_at TEXT)"
            )
            db._conn.execute(
                "INSERT INTO correction_traces VALUES ('c1', 't1', 'owner-voice', 'Keep email drafts noticeably shorter and skip formal greetings.', '', '2026-12-01T00:00:00')"
            )
            db._conn.commit()

        twin = ShadowTwinEngine(db, "t1", journal, apps=apps, notify=notified.append, cooldown_s=0.0)
        messages = [
            {
                "messageId": "m1",
                "threadId": "th1",
                "sender": "Daily Digest <noreply@digest.example.com>",
                "subject": "Weekly Digest: Top Stories",
                "messageText": "Click here to unsubscribe from this newsletter.",
            },
            {
                "messageId": "m2",
                "threadId": "th2",
                "sender": "Alex Rivera <alex@novagrid.example.io>",
                "subject": "Seed round pitch deck — NovaGrid",
                "messageText": "Hi! We are raising our seed round for NovaGrid and attached our pitch deck. Would love to share more.",
            },
            {
                "messageId": "m3",
                "threadId": "th3",
                "sender": "Maya Lin <maya@cobalt.example.com>",
                "subject": "Quick call next week?",
                "messageText": "Are you free for a 20 min call this week to catch up?",
            },
        ]
        # Pure classifier sanity
        assert classify_high_signal_email(messages[0])[0] is False
        ok1, cat1, _ = classify_high_signal_email(messages[1])
        assert ok1 is True and cat1 == "founder_pitch"
        ok2, cat2, _ = classify_high_signal_email(messages[2])
        assert ok2 is True and cat2 == "scheduling"

        res = asyncio.run(twin.process_messages(messages, notify_owner=True))
        assert res["staged"] == 2
        assert res["skipped"] == 1
        assert len(apps.drafts) == 2
        assert len(apps.sent) == 0
        assert len(notified) == 2
        # Deduplication: re-running same threads stages 0 new drafts
        res2 = asyncio.run(twin.process_messages(messages, notify_owner=True))
        assert res2["staged"] == 0
        assert res2["skipped"] == 3
        # List & dismiss
        listed = twin.list_drafts()
        assert len(listed) == 2
        assert twin.dismiss_draft(listed[0]["id"]) is True
        assert len(twin.list_drafts()) == 1
    finally:
        db.close()


def test_skill_compiler_safety_trajectory_and_floor_promotion(tmp_path: Path):
    db, journal = _setup(tmp_path)
    try:
        kg = KnowledgeGraph(db, "t1", journal)
        ts = Toolsmith(tmp_path / "custom_tools", journal)
        evo = EvolutionEngine(db, "t1", journal, regression_runner=lambda: (True, "10/10"))
        comp = SkillCompiler(db, "t1", journal, toolsmith=ts, evolution=evo, knowledge=kg)

        # Unsafe code must be rejected statically
        bad_codes = [
            "import os\ndef run(args): return os.listdir('.')",
            "import subprocess\ndef run(args): return subprocess.check_output(['ls'])",
            "def run(args): return eval(args['x'])",
            "def run(args): return open('/etc/passwd').read()",
        ]
        for code in bad_codes:
            ok_ast, issues = validate_compiled_code(code)
            assert ok_ast is False and issues

        # Clean deterministic tool passes AST & offline sandbox self-test
        good_code = (
            "import statistics\n"
            "def run(args: dict) -> dict:\n"
            "    vals = [float(x) for x in args.get('values', [])]\n"
            "    return {'mean': round(statistics.mean(vals), 2) if vals else 0.0, 'count': len(vals)}\n"
        )
        ok_test, out = verify_compiled_in_sandbox(good_code, {"values": [10, 20, 30]})
        assert ok_test is True and "20.0" in out

        cand = asyncio.run(comp.compile_candidate("metric_avg", "Average numeric values", good_code, test_args={"values": [2, 4]}))
        assert cand["status"] == "verified"
        assert cand["ast_clean"] is True
        assert cand["test_passed"] is True
        assert cand["eval_score"] == "10/10"

        # Registry promotion gate MUST be floor=True, REACH, ASK
        reg = CapabilityRegistry()
        comp.register_into(reg)
        spec = reg.get("skill_compile_promote")
        assert spec is not None
        assert spec.risk == REACH and spec.floor is True and spec.never_cover is True

        # Promote registers into Toolsmith with verified SHA-256
        ok_p, msg = comp.promote_candidate(cand["id"])
        assert ok_p is True and "metric_avg" in msg
        assert ts.get("metric_avg") is not None

        # Recurring trajectory (>=3 runs) compiles cleanly
        for _ in range(3):
            kg.record_trajectory("Normalize lead list", ["mail_search", "founder_capture"], "done")
        batch = asyncio.run(comp.compile_from_trajectories(min_runs=3, max_per_run=2))
        assert batch["eligible"] >= 1
        assert batch["compiled"] >= 1
    finally:
        db.close()


def test_adversarial_debate_parallel_audit_and_kill_questions(tmp_path: Path):
    db, journal = _setup(tmp_path)
    try:
        taint = Taint()
        calls: list[str] = []

        async def _fake_llm(model, sys_p, user_p, max_tok):
            calls.append(sys_p[:24])
            await asyncio.sleep(0.01)
            if "Bull" in sys_p:
                return ("Strong wedge with 3x faster deployment and sticky API integration.", SimpleNamespace())
            if "Bear" in sys_p:
                return ("Single enterprise customer accounts for 65% of ARR; incumbent bundling risk.", SimpleNamespace())
            if "Auditor" in sys_p:
                return (
                    '[{"claim": "ARR reached $1.2M", "status": "Verified", "note": "Backed by Stripe export."},'
                    ' {"claim": "Zero churn in 2026", "status": "Contradicted", "note": "1 logo churned in Q2."}]',
                    SimpleNamespace(),
                )
            return ("", SimpleNamespace())

        eng = AdversarialDebateEngine(db, "t1", journal, second_call=_fake_llm, model="fake-model", taint=taint)
        rep = asyncio.run(eng.debate(
            "OrbitForge AI",
            thesis="ARR reached $1.2M with zero churn in 2026.",
            evidence="Stripe export shows $1.2M ARR; Q2 board deck notes 1 logo churned.",
            domain="venture",
        ))
        assert len(calls) == 3
        assert len(rep["kill_questions"]) == 5
        statuses = {c["status"] for c in rep["claims_audit"]}
        assert "Verified" in statuses and "Contradicted" in statuses
        assert "Kill Risk" in rep["verdict"]
        assert len(eng.recent_reports()) == 1

        reg = CapabilityRegistry()
        eng.register_into(reg)
        spec = reg.get("adversarial_debate")
        assert spec is not None and "subject" in spec.taint_egress_fields and spec.taint_ingress
    finally:
        db.close()


def test_living_microapps_zero_external_resources_and_xss_safe(tmp_path: Path):
    db, journal = _setup(tmp_path)
    try:
        shelf = Shelf(tmp_path / "files")
        canvas_calls: list[str] = []

        async def _canvas(title: str, html_doc: str):
            canvas_calls.append(title)

        engine = LivingMicroAppEngine(journal, shelf=shelf, canvas_sink=_canvas)

        # 1. Cap-Table Lab
        res_cap = asyncio.run(engine.build("cap_table_lab", "Seed Sim", {"pre_money_m": 12, "round_size_m": 3}))
        assert res_cap["file_id"]
        assert read_html(res_cap["html"])[2] == 0
        assert "pre_money_m" in res_cap["html"]

        # 2. Deal Radar Board with XSS payload
        evil = "</script><img src=x onerror=alert(1)>"
        escaped = safe_json_embed({"x": evil})
        assert "</script>" not in escaped and "\\u003c/script\\u003e" in escaped
        res_radar = asyncio.run(engine.build("deal_radar_board", "Radar", [
            {"name": evil, "company": "TestCo", "status": "diligence", "stealth_score": 88, "pedigree_score": 70, "momentum_score": 90}
        ]))
        assert "</script><img" not in res_radar["html"]
        assert read_html(res_radar["html"])[2] == 0

        # 3. Partner Prep Brief
        res_prep = asyncio.run(engine.build("partner_prep_brief", "Monday IC", {
            "deals": [{"canonical_name": "Priya Nair", "current_company": "OrbitForge", "status": "diligence", "pedigree_score": 80, "momentum_score": 85}],
            "debates": [{"subject": "OrbitForge", "verdict": "High-Conviction Advance", "bull_score": 78, "bear_score": 38, "claims_audit": [{"claim": "Demo live", "status": "Verified"}], "kill_questions": ["Q1?", "Q2?", "Q3?", "Q4?", "Q5?"]}],
        }))
        assert res_prep["file_id"]
        assert read_html(res_prep["html"])[2] == 0
        assert len(canvas_calls) == 3
    finally:
        db.close()
