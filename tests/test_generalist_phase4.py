"""Offline unit & integration tests for Generalist Kernel Phase 4:
1. Always-On Structured Web & Life Watchers (`web_watchers.py`)
2. Teach-a-Task Demonstration-to-Skill Recorder (`teach_task.py`)
3. Turn-1 routing & Mission Control v2 API integration
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from odysseus.channels.web_app import WebAppChannel
from odysseus.door import Door
from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.evolve import EvolutionEngine
from odysseus.kernel.microapps import LivingMicroAppEngine
from odysseus.kernel.prompt_builder import domain_guidance
from odysseus.kernel.receipts import ExecutionReceiptLedger
from odysseus.kernel.registry import REACH, CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.skill_compiler import SkillCompiler
from odysseus.kernel.task_graph import TaskGraphEngine
from odysseus.kernel.teach_task import TeachTaskRecorder, extract_parameters, sanitize_demo_step
from odysseus.kernel.web_watchers import (
    StructuredWebWatcherEngine,
    evaluate_condition,
    extract_price,
    extract_text_from_html,
)
from odysseus.net_safety import URLSafetyError
from odysseus.pages_out import read_html
from odysseus.taint import Taint
from odysseus.toolsmith import Toolsmith


def test_web_watchers_ssrf_price_rules_dedup_and_auto_actions(tmp_path: Path):
    db = UnifiedDB(tmp_path / "ww.db")
    try:
        j = Journal(tmp_path / "ww.jsonl", echo=False)
        shelf = Shelf(tmp_path / "shelf")
        ma = LivingMicroAppEngine(j, shelf=shelf)
        bnd = ActionBundleEngine(db, "t1", j)
        rc = ExecutionReceiptLedger(db, "t1", j)
        taint = Taint()
        pages: dict[str, tuple[int, str]] = {}
        alerts: list[str] = []

        async def _fetch(url: str) -> tuple[int, str]:
            return pages[url]

        class _Notify:
            async def send(self, text: str) -> None:
                alerts.append(text)

        ww = StructuredWebWatcherEngine(
            db, "t1", j, fetcher=_fetch, microapps=ma, bundles=bnd, receipts=rc, taint=taint,
        )

        # 1. SSRF fail-closed checks
        for bad_url in (
            "http://127.0.0.1:8080/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/secret",
            "http://db.internal/status",
        ):
            with pytest.raises(URLSafetyError):
                ww.create_watch("Bad", bad_url, "changed")

        # 2. Extractors & rule unit checks
        html = "<html><style>.x{}</style><script>var p='$999'</script><body>Flight Tokyo $1,249.50 Sold Out</body></html>"
        txt = extract_text_from_html(html)
        assert "$999" not in txt and extract_price(txt) == 1249.5
        assert extract_price("Fee ₹1,000 | Laptop ₹64,999", hint="Laptop") == 64999.0
        assert evaluate_condition("price_drop_pct:10", text="", price=80.0, prev_price=100.0, prev_hash="a", cur_hash="b")[0] is True
        assert evaluate_condition("not_contains:sold out", text="Available now", price=None, prev_price=None, prev_hash="a", cur_hash="b")[0] is True
        assert evaluate_condition("changed", text="x", price=None, prev_price=None, prev_hash="h1", cur_hash="h2")[0] is True

        # 3. price_below + microapp + dedup + further price drop re-alert + taint + receipt
        u1 = "https://travel.example/tokyo"
        w1 = ww.create_watch("Tokyo Flight", u1, "price_below:500", auto_action="microapp")
        pages[u1] = (200, "<html><body>Roundtrip Tokyo USD 620</body></html>")
        r1 = asyncio.run(ww.check_watch(w1["watch_id"], notify=_Notify(), mark_taint=True))
        assert r1["triggered"] is False and r1["alerted"] is False and len(alerts) == 0
        assert any("web watcher page" in s for s in taint.sources)

        pages[u1] = (200, "<html><body>Roundtrip Tokyo USD 480</body></html>")
        r2 = asyncio.run(ww.check_watch(w1["watch_id"], notify=_Notify()))
        assert r2["triggered"] is True and r2["alerted"] is True and r2["artifact"]["kind"] == "microapp"
        assert len(alerts) == 1
        assert rc.verify_chain()["ok"] is True and len(rc.list_receipts(limit=5)) == 1

        # Same hash -> deduplicated (no spam)
        r3 = asyncio.run(ww.check_watch(w1["watch_id"], notify=_Notify()))
        assert r3["triggered"] is True and r3["alerted"] is False and len(alerts) == 1

        # Strictly lower price -> re-alerts!
        pages[u1] = (200, "<html><body>Roundtrip Tokyo USD 420</body></html>")
        r4 = asyncio.run(ww.check_watch(w1["watch_id"], notify=_Notify()))
        assert r4["alerted"] is True and len(alerts) == 2

        # 4. bundle_draft stages dry-run bundle (never auto-executes)
        u2 = "https://visa.example/slots"
        w2 = ww.create_watch("Visa Slot", u2, "not_contains:no slots", auto_action="bundle_draft")
        pages[u2] = (200, "<html><body>Open appointments: Monday 10:00</body></html>")
        r5 = asyncio.run(ww.check_watch(w2["watch_id"], notify=_Notify()))
        assert r5["alerted"] is True and r5["artifact"]["kind"] == "bundle_draft"
        b = bnd.get(r5["artifact"]["bundle_id"])
        assert b is not None and b["status"] == "proposed"

        # 5. Lifecycle: pause / resume / delete
        ww.manage_watch(w2["watch_id"], "pause")
        assert ww.list_watches(status="paused")[0]["watch_id"] == w2["watch_id"]
        ww.manage_watch(w2["watch_id"], "resume")
        assert any(w["watch_id"] == w2["watch_id"] for w in ww.list_watches(status="active"))
        ww.manage_watch(w2["watch_id"], "delete")
        assert ww.get_watch(w2["watch_id"]) is None
    finally:
        db.close()


def test_teach_a_task_secret_scrub_handoff_compile_and_dag(tmp_path: Path):
    db = UnifiedDB(tmp_path / "tt.db")
    try:
        j = Journal(tmp_path / "tt.jsonl", echo=False)
        ts = Toolsmith(tmp_path / "tools", j)
        evo = EvolutionEngine(db, "t1", j, regression_runner=lambda: (True, "ok"))
        comp = SkillCompiler(db, "t1", j, toolsmith=ts, evolution=evo)
        tg = TaskGraphEngine(db, "t1", j)
        rc = ExecutionReceiptLedger(db, "t1", j)
        rec = TeachTaskRecorder(db, "t1", j, skill_compiler=comp, task_graph=tg, receipts=rc)

        # 1. Secret scrubbing + checkout handoff detection
        s_pw = sanitize_demo_step({"kind": "type", "field": "password", "target": "Login password", "value": "SuperSecretPass!"})
        assert s_pw["value"] == "[REDACTED_SECRET]"
        s_key = sanitize_demo_step({"kind": "note", "target": "Config", "value": "sk-ant-api03-SECRETKEY1234567890abcd"})
        assert "SECRETKEY1234567890abcd" not in s_key["value"]
        s_pay = sanitize_demo_step({"kind": "click", "target": "Pay Now button", "note": "Complete checkout"})
        assert s_pay["requires_human_handoff"] is True

        # 2. Record demo with {{param}} placeholders & compile via SkillCompiler
        demo = rec.start_demo(
            "Book Hotel Flow",
            "Find and prepare hotel booking",
            steps=[
                {"kind": "goto", "url": "https://hotels.example/search?city={{city}}"},
                {"kind": "type", "field": "password", "target": "Account password", "value": "MyRealPassword123"},
                {"kind": "click", "target": "Select {{room_type}} room", "expected_postcondition": "non_empty"},
                {"kind": "click", "target": "Place Order", "note": "Final payment"},
            ],
        )
        assert demo["parameters"] == ["city", "room_type"]
        assert "MyRealPassword123" not in str(demo)
        assert extract_parameters(demo["steps"]) == ["city", "room_type"]

        res = asyncio.run(rec.compile_demo(demo["demo_id"], sample_args={"city": "Kyoto", "room_type": "King"}))
        assert res["status"] == "compiled"
        assert res["ast_clean"] is True and res["test_passed"] is True
        assert res["human_handoff_steps"] == [4]
        assert res["candidate_id"]
        assert ts.get("book_hotel_flow") is None  # Inactive until owner floor approval!

        # Verify promotion gate invariant
        reg = CapabilityRegistry()
        comp.register_into(reg)
        sp = reg.get("skill_compile_promote")
        assert sp is not None and sp.risk == REACH and sp.floor is True and sp.never_cover is True

        # 3. Materialize into crash-resumable TaskGraph DAG
        g = rec.materialize_task_graph(demo["demo_id"], params={"city": "Kyoto", "room_type": "King"})
        assert len(g["nodes"]) == 4
        assert g["nodes"][3]["strategy_tier"] == "human"
    finally:
        db.close()


def test_turn1_routing_and_mission_control_phase4(tmp_path: Path):
    rt = IntentToolRouter(max_tools=26)
    schemas = [
        {"name": n, "description": n.replace("_", " ")}
        for n in (
            "web_search", "web_read", "recall", "remember", "schedule", "mail_search", "calendar_list",
            "files_find", "render_pdf", "build_deck", "edit_artifact", "canvas_render", "page_publish",
            "web_session_open", "web_session_act", "web_session_vision_act", "doc_audit_reconcile",
            "build_living_microapp", "spawn_agents", "clarify", "bundle_propose", "contact_upsert",
            "task_plan_create", "execution_receipts_list", "voice_copilot_status",
            "web_watch_create", "web_watch_list", "web_watch_check", "web_watch_manage",
            "teach_task_record", "teach_task_compile", "teach_task_list",
        )
    ]
    assert len(schemas) >= 28
    for q, want in (
        ("Set a price watch for this flight URL if it drops below 450", "web_watch_create"),
        ("List my active web watchers", "web_watch_list"),
        ("Teach you a workflow by recording these demonstration steps", "teach_task_record"),
        ("Compile that recorded demonstration into a skill", "teach_task_compile"),
    ):
        _, dec = rt.route(q, schemas)
        assert want in dec.selected_names, (q, dec.selected_names)
        assert domain_guidance(dec.domains).strip()

    db = UnifiedDB(tmp_path / "mc4.db")
    try:
        j = Journal(tmp_path / "mc4.jsonl", echo=False)
        ww = StructuredWebWatcherEngine(db, "1", j)
        ww.create_watch("Hotel", "https://hotels.example/kyoto", "price_below:200")
        rec = TeachTaskRecorder(db, "1", j)
        rec.start_demo("Expense Submit", steps=[{"kind": "click", "target": "Upload"}])

        class _Conv:
            async def handle(self, *_a, **_kw):
                pass

        async def _http():
            ch = WebAppChannel("tok", 1, _Conv(), j, web_watchers=ww, teach_task=rec)
            app = web.Application()
            door = Door()
            ch.attach(door)
            app.router.add_route("*", "/{tail:.*}", door._handle)
            async with TestClient(TestServer(app)) as cli:
                r = await cli.get("/app/api/mission", headers={"Authorization": "Bearer tok"})
                assert r.status == 200
                data = await r.json()
                assert len(data["web_watchers"]) == 1 and data["web_watchers"][0]["title"] == "Hotel"
                assert len(data["taught_skills"]) == 1 and data["taught_skills"][0]["name"] == "Expense Submit"

        asyncio.run(_http())
    finally:
        db.close()
