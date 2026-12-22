"""100-Task Generalist Golden Evaluation Harness (`evals.generalist_100`).

Executes 100 deterministic, offline generalist tasks across 10 core categories
(10 tasks each) against real Odysseus kernel modules using isolated temp dirs
and synthetic data only:

  1. Personal Life & Contact Graph (10)
  2. DAG Task Planning & Escalation (10)
  3. Browser Vision Grounding & Safety (10)
  4. Cross-Document Truth & Contradiction Auditor (10)
  5. Universal Living Micro-Apps & Artifacts (10)
  6. Verifiable Proof-of-Execution Receipts (10)
  7. Realtime Voice & 1-Hotkey Desktop Co-Pilot (10)
  8. Security, Prompt-Injection & Two-Lock Gate (10)
  9. Turn-1 Intent Routing & Progressive Disclosure (10)
 10. Memory, Continuity, Shadow Twin & Resilience (10)

Run:
    python -m evals.generalist_100
    python -m evals.generalist_100 --json
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable

from odysseus.companion import CompanionBridge, build_hotkey_payload
from odysseus.files import Shelf
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal
from odysseus.kernel.browser_engine import (
    MAX_VISUAL_HISTORY,
    NativeBrowserEngine,
    PageSnapshot,
    compute_visual_diff,
    parse_vision_coords,
)
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.doc_audit import CrossDocAuditor
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.life_graph import LifeGraph
from odysseus.kernel.microapps import LivingMicroAppEngine, safe_json_embed
from odysseus.kernel.prompt_builder import build_slim_system_prompt, domain_guidance
from odysseus.kernel.realtime_voice import (
    MAX_AUDIO_BYTES,
    RealtimeVoiceBroker,
    split_spoken_sentences,
)
from odysseus.kernel.receipts import ExecutionReceiptLedger, format_receipt_line
from odysseus.kernel.registry import REACH, CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.shadow_twin import ShadowTwinEngine
from odysseus.kernel.skill_compiler import validate_compiled_code
from odysseus.kernel.task_graph import ESCALATION_LADDER, TaskGraphEngine, next_strategy, validate_dag
from odysseus.kernel.verifier import ParallelCritic, PostConditionVerifier
from odysseus.pages_out import read_html
from odysseus.redact import redact_secrets, sanitize_user_output
from odysseus.taint import Taint


@dataclass
class GoldenTaskResult:
    id: str
    category: str
    passed: bool
    ms: float
    detail: str


def _solid_png(rgb: tuple[int, int, int]) -> bytes:
    from PIL import Image
    img = Image.new("RGB", (48, 48), rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeApps:
    def __init__(self) -> None:
        self.drafts: list[dict[str, Any]] = []

    async def my_address(self) -> str:
        return "owner@example.com"

    async def busy_between(self, _s: Any, _e: Any) -> list[Any]:
        return []

    async def events_between(self, _s: Any, _e: Any) -> list[dict[str, Any]]:
        return []

    async def messages_for_code(self, _q: str, limit: int = 5, *, verbose: bool = False) -> list[dict[str, Any]]:
        return []

    async def draft_for_code(self, to: Any, subject: str, body: str, *, thread_id: str = "", cc: Any = None, account: str = "") -> dict[str, Any]:
        rec = {"to": to, "subject": subject, "body": body, "thread_id": thread_id, "account": account}
        self.drafts.append(rec)
        return {"ok": True, **rec}

    async def send_for_code(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Zero-risk generalist eval must never send mail")


class _FakeVisionDriver:
    def __init__(self, a: bytes, b: bytes) -> None:
        self._a = a
        self._b = b
        self._clicked = False
        self.human_gate = ""
        self.checkout_gate = ""
        self.clicks: list[tuple[float, float]] = []

    async def open_page(self, _sid: str, _pdir: Any, url: str) -> PageSnapshot:
        return PageSnapshot(url=url, title="Demo", screenshot_png=self._a)

    async def snapshot(self, _sid: str, with_screenshot: bool = False) -> PageSnapshot:
        png = self._b if self._clicked else self._a
        return PageSnapshot(
            url="https://demo.example",
            title="Demo",
            screenshot_png=png if with_screenshot else b"",
            human_gate=self.human_gate,
            checkout_gate=self.checkout_gate,
        )

    async def click_coords(self, _sid: str, x: float, y: float) -> PageSnapshot:
        self.clicks.append((x, y))
        self._clicked = True
        return PageSnapshot(url="https://demo.example/done", title="Done", screenshot_png=self._b)

    async def close_page(self, _sid: str) -> None:
        pass

    async def close_all(self) -> None:
        pass


_CATALOG_28: list[dict[str, Any]] = [
    {"name": n, "description": n.replace("_", " ")}
    for n in (
        "web_search", "web_read", "recall", "remember", "note", "schedule",
        "mail_search", "mail_send", "calendar_list", "calendar_create",
        "files_find", "render_pdf", "build_deck", "canvas_render", "page_publish",
        "web_session_open", "web_session_act", "web_session_vision_act",
        "doc_audit_reconcile", "build_living_microapp", "spawn_agents", "clarify",
        "bundle_propose", "contact_upsert", "contact_recall", "task_plan_create",
        "execution_receipts_list", "execution_receipt_verify", "voice_copilot_status",
        "shadow_twin_list", "capture_laptop_context", "adversarial_debate",
    )
]


def _build_tasks(tmp: Path) -> list[tuple[str, str, Callable[[], str]]]:
    tasks: list[tuple[str, str, Callable[[], str]]] = []

    def add(tid: str, cat: str, fn: Callable[[], str]) -> None:
        tasks.append((tid, cat, fn))

    # --- Category 1: Personal Life & Contact Graph (10) ---
    c1 = "life_graph"
    lg_db = UnifiedDB(tmp / "c1_lg.db")
    lg_j = Journal(tmp / "c1_lg.jsonl", echo=False)
    lg_kg = KnowledgeGraph(lg_db, "t1", lg_j)
    lg = LifeGraph(lg_db, "t1", lg_j, knowledge=lg_kg)
    st: dict[str, Any] = {}

    def _lg1() -> str:
        r = lg.upsert_contact({"name": "Alex Rivera", "email": "alex@orbit.example", "phone": "+1 415 555 0101", "city": "Austin", "relation": "friend"})
        st["alex"] = r["id"]
        assert r["created"] is True
        return "created"

    def _lg2() -> str:
        r = lg.upsert_contact({"name": "Alex Rivera", "phone": "415-555-0101", "city": "Berlin"})
        assert r["id"] == st["alex"] and r["created"] is False
        return "dedup_phone"

    def _lg3() -> str:
        h = lg.history("alex@orbit.example")
        assert h is not None and h["city"] == "Berlin"
        ca = [a for a in h["assertions"] if a["predicate"] == "lives_in"]
        assert len(ca) == 2 and any(a["valid_until"] for a in ca)
        return "bitemporal_city"

    def _lg4() -> str:
        r2 = lg.upsert_contact({"name": "A. Rivera", "email": "ar@personal.example", "city": "Berlin"})
        st["alex2"] = r2["id"]
        assert r2["id"] != st["alex"]
        return "dup_created"

    def _lg5() -> str:
        m = lg.merge_entities(st["alex"], st["alex2"])
        st["merge_id"] = m["merge_id"]
        assert len(lg.recall("Rivera")) == 1
        return "merged"

    def _lg6() -> str:
        lg.unmerge_entity(st["merge_id"])
        assert len(lg.recall("Rivera")) == 2
        return "unmerged"

    def _lg7() -> str:
        n = lg.ingest_mail_headers([
            {"from": "No Reply <noreply@news.example>", "subject": "Digest", "threadId": "m1"},
            {"from": "Maya Lin <maya@studio.example>", "subject": "Coffee?", "threadId": "m2"},
        ])
        assert n == 1 and lg.recall("Maya Lin")
        return "mail_filtered"

    def _lg8() -> str:
        n = lg.ingest_calendar_events([{"summary": "Dentist Checkup", "attendees": [{"email": "dr.lee@clinic.example", "displayName": "Dr. Lee"}], "id": "ev1"}])
        assert n >= 1 and lg.recall("Dr. Lee")
        return "cal_ingested"

    def _lg9() -> str:
        hits = lg.city_contacts("Berlin", ["berlin"])
        assert hits
        return "city_lookup"

    def _lg10() -> str:
        pref = lg.prefetch_matches(["Maya Lin"])
        assert pref
        return "prefetch_ok"

    for i, fn in enumerate((_lg1, _lg2, _lg3, _lg4, _lg5, _lg6, _lg7, _lg8, _lg9, _lg10), 1):
        add(f"lg_{i:02d}", c1, fn)

    # --- Category 2: DAG Task Planning & Escalation (10) ---
    c2 = "task_graph"
    tg_db = UnifiedDB(tmp / "c2_tg.db")
    tg_j = Journal(tmp / "c2_tg.jsonl", echo=False)
    tg = TaskGraphEngine(tg_db, "t1", tg_j)
    ver = PostConditionVerifier()
    tg_st: dict[str, Any] = {}

    def _tg1() -> str:
        ok, err = validate_dag([{"node_id": "a", "depends_on": ["b"]}, {"node_id": "b", "depends_on": ["a"]}])
        assert not ok and "cycle" in err.lower()
        return "cycle_rejected"

    def _tg2() -> str:
        ok, _ = validate_dag([{"node_id": "a", "depends_on": ["a"]}])
        assert not ok
        return "self_dep_rejected"

    def _tg3() -> str:
        ok, _ = validate_dag([{"node_id": "a", "depends_on": ["missing"]}])
        assert not ok
        return "unknown_dep_rejected"

    def _tg4() -> str:
        g = tg.create_plan("Trip", "Plan Lisbon", [
            {"node_id": "flights", "title": "Search flights", "tool_name": "web_search"},
            {"node_id": "hotels", "title": "Search hotels", "tool_name": "web_search"},
            {"node_id": "itinerary", "title": "Build plan", "depends_on": ["flights", "hotels"], "expected_postcondition": "contains:lisbon"},
        ])
        tg_st["gid"] = g["graph_id"]
        assert len(tg.ready_nodes(g["graph_id"])) == 2
        return "parallel_wave_ready"

    def _tg5() -> str:
        assert ESCALATION_LADDER == ("api", "code", "browser_dom", "browser_vision", "human")
        assert next_strategy("api") == "code" and next_strategy("human") is None
        return "ladder_ok"

    def _tg6() -> str:
        out = tg.record_node_outcome(tg_st["gid"], "flights", {"is_error": True, "content": "fail"})
        assert out["node_status"] == "pending" and out["attempts"] == 1
        return "retry_1"

    def _tg7() -> str:
        out = tg.record_node_outcome(tg_st["gid"], "flights", {"is_error": True, "content": "fail"})
        assert out["strategy_tier"] == "code" and out["attempts"] == 0
        return "escalated_to_code"

    def _tg8() -> str:
        out = tg.record_node_outcome(tg_st["gid"], "flights", {"content": "Found TAP Lisbon"})
        assert out["verified"] is True
        return "node_verified"

    def _tg9() -> str:
        r = ver.verify_postcondition("web_search", {}, {"content": '{"status": "ok"}'}, expected="json_key:status")
        assert r.ok is True
        return "postcond_json_key"

    def _tg10() -> str:
        seen: list[str] = []
        async def _exec(node: dict[str, Any]) -> dict[str, Any]:
            seen.append(node["node_id"])
            return {"content": "Lisbon itinerary ready"}
        res = asyncio.run(tg.resume_graph(tg_st["gid"], _exec))
        assert res["graph_status"] == "done" and "flights" not in seen
        return "resume_no_dup"

    for i, fn in enumerate((_tg1, _tg2, _tg3, _tg4, _tg5, _tg6, _tg7, _tg8, _tg9, _tg10), 1):
        add(f"tg_{i:02d}", c2, fn)

    # --- Category 3: Browser Vision Grounding & Safety (10) ---
    c3 = "browser_vision"
    png_a = _solid_png((20, 40, 60))
    png_b = _solid_png((210, 220, 230))
    bv_drv = _FakeVisionDriver(png_a, png_b)
    bv_taint = Taint()
    bv_j = Journal(tmp / "c3_bv.jsonl", echo=False)
    async def _vfn(_p: bytes, _pr: str) -> str:
        return '{"x": 320, "y": 240}'
    bv = NativeBrowserEngine(tmp / "c3_prof", bv_j, driver=bv_drv, taint=bv_taint, vision_fn=_vfn)
    bv_st: dict[str, Any] = {}

    def _bv1() -> str:
        assert compute_visual_diff(png_a, png_a)["changed"] is False
        return "same_img"

    def _bv2() -> str:
        d = compute_visual_diff(png_a, png_b)
        assert d["changed"] is True and d["diff_ratio"] > 0.2
        return "diff_detected"

    def _bv3() -> str:
        assert parse_vision_coords('{"x": 100, "y": 200}') == (100.0, 200.0)
        return "json_coords"

    def _bv4() -> str:
        assert parse_vision_coords("x=9999, y=-10") == (1279.0, 1.0)
        return "clamp_coords"

    def _bv5() -> str:
        asyncio.run(bv.open("https://demo.example"))
        bv_st["sid"] = next(iter(bv._active.keys()))
        assert bv_st["sid"]
        return "opened"

    def _bv6() -> str:
        r = asyncio.run(bv.vision_act(bv_st["sid"], "Pay Now"))
        assert r.get("is_error") is True
        return "pay_refused"

    def _bv7() -> str:
        r = asyncio.run(bv.vision_act(bv_st["sid"], "Place Order"))
        assert r.get("is_error") is True
        return "order_refused"

    def _bv8() -> str:
        r = asyncio.run(bv.vision_act(bv_st["sid"], "Seat 12A"))
        assert not r.get("is_error") and "UI state changed" in r["content"][0]["text"]
        return "grounded_click_diff"

    def _bv9() -> str:
        for _ in range(9):
            bv._record_screenshot(bv_st["sid"], png_a)
        assert bv.visual_history_count(bv_st["sid"]) == MAX_VISUAL_HISTORY == 5
        return "history_capped"

    def _bv10() -> str:
        reg = CapabilityRegistry()
        bv.register_into(reg)
        sp = reg.get("web_session_vision_act")
        assert sp is not None and sp.risk == REACH and sp.floor is True and sp.never_cover is True
        return "gate_invariant"

    for i, fn in enumerate((_bv1, _bv2, _bv3, _bv4, _bv5, _bv6, _bv7, _bv8, _bv9, _bv10), 1):
        add(f"bv_{i:02d}", c3, fn)

    # --- Category 4: Cross-Document Truth & Contradiction Auditor (10) ---
    c4 = "doc_audit"
    da_db = UnifiedDB(tmp / "c4_da.db")
    da_j = Journal(tmp / "c4_da.jsonl", echo=False)
    da_shelf = Shelf(tmp / "c4_shelf")
    da_taint = Taint()
    da = CrossDocAuditor(da_db, "t1", da_j, shelf=da_shelf, taint=da_taint)
    da_st: dict[str, Any] = {}

    def _da1() -> str:
        rep = da.audit("Lease Check", documents=[
            {"name": "A.txt", "text": "Monthly Rent: $4,500\nSecurity Deposit: $9,000\nRenewal Date: 2027-01-15"},
            {"name": "B.txt", "text": "Monthly Rent: $4,500\nSecurity Deposit: $12,000\nRenewal Date: 2027-02-01"},
        ])
        da_st["rep"] = rep
        assert rep["doc_count"] == 2
        return "audit_ran"

    def _da2() -> str:
        assert "deposit" in {c["metric"] for c in da_st["rep"]["contradictions"]}
        return "deposit_conflict"

    def _da3() -> str:
        assert "renewal_date" in {c["metric"] for c in da_st["rep"]["contradictions"]}
        return "date_conflict"

    def _da4() -> str:
        assert "rent" in {c["metric"] for c in da_st["rep"]["corroborated"]}
        return "rent_corroborated"

    def _da5() -> str:
        assert da_st["rep"]["trust_score"] < 80
        return "trust_penalized"

    def _da6() -> str:
        assert any("cross-document audit" in s for s in da_taint.sources)
        return "taint_marked"

    def _da7() -> str:
        raw = b"metric,value\nARR,$1,650,000\nMonthly Rent,$4,500\n"
        e = da_shelf.add(raw, "fin.csv", "text/csv", len(raw), source="chat")
        r = da.audit("Shelf Check", documents=[{"name": "Deck.txt", "text": "ARR: $2.4M\nMonthly Rent: $4,500"}], file_ids=[e["id"]])
        assert "arr" in {c["metric"] for c in r["contradictions"]}
        return "csv_thousands_ok"

    def _da8() -> str:
        r = da.audit("Clean", documents=[{"name": "A.txt", "text": "Total: $500"}, {"name": "B.txt", "text": "Total: $500"}])
        assert not r["contradictions"] and r["trust_score"] >= 85
        return "clean_match"

    def _da9() -> str:
        assert len(da.recent_audits()) >= 3
        return "persisted"

    def _da10() -> str:
        r = da.audit("Unit", documents=[{"name": "A.txt", "text": "ARR: $2.0M"}, {"name": "B.txt", "text": "ARR: $2,000,000"}])
        assert not r["contradictions"]
        return "canonical_units"

    for i, fn in enumerate((_da1, _da2, _da3, _da4, _da5, _da6, _da7, _da8, _da9, _da10), 1):
        add(f"da_{i:02d}", c4, fn)

    # --- Category 5: Universal Living Micro-Apps & Artifacts (10) ---
    c5 = "microapps"
    ma_shelf = Shelf(tmp / "c5_shelf")
    ma_j = Journal(tmp / "c5_ma.jsonl", echo=False)
    ma = LivingMicroAppEngine(ma_j, shelf=ma_shelf, doc_auditor=da)
    evil = "</script><img src=x onerror=alert(1)>"

    def _ma_build(kind: str, title: str, data: dict[str, Any] | None = None) -> str:
        r = asyncio.run(ma.build(kind, title, data or {}, publish_to_canvas=False))
        assert r["file_id"] and read_html(r["html"])[2] == 0
        return f"{kind}_ok"

    add("ma_01", c5, lambda: _ma_build("comparison_matrix", "Laptops", {"options": [{"name": evil, "scores": {"price": 9}}]}))
    add("ma_02", c5, lambda: _ma_build("trip_budget_planner", "Kyoto", {"budget_cap": 3000, "nights": 5}))
    add("ma_03", c5, lambda: _ma_build("expense_visualizer", "Monthly", {"items": [{"name": "Cloud", "category": "Tech", "monthly": 45}]}))
    add("ma_04", c5, lambda: _ma_build("document_audit_board", "Audit"))
    add("ma_05", c5, lambda: _ma_build("cap_table_lab", "Seed", {"pre_money": 8_000_000, "raise_amt": 2_000_000}))
    add("ma_06", c5, lambda: _ma_build("deal_radar_board", "Radar"))
    add("ma_07", c5, lambda: _ma_build("partner_prep_brief", "Prep"))
    add("ma_08", c5, lambda: ("escaped" if "\\u003c/script\\u003e" in safe_json_embed({"x": evil}) else (_ for _ in ()).throw(AssertionError("xss"))))
    add("ma_09", c5, lambda: ("no_script_break" if "</script><img" not in asyncio.run(ma.build("comparison_matrix", "XSS", {"options": [{"name": evil}]}, publish_to_canvas=False))["html"] else (_ for _ in ()).throw(AssertionError("xss"))))
    add("ma_10", c5, lambda: ("csp_zero_ext" if read_html(asyncio.run(ma.build("trip_budget_planner", "ZeroExt", publish_to_canvas=False))["html"])[2] == 0 else (_ for _ in ()).throw(AssertionError("ext"))))

    # --- Category 6: Verifiable Proof-of-Execution Receipts (10) ---
    c6 = "receipts"
    rc_db = UnifiedDB(tmp / "c6_rc.db")
    rc_j = Journal(tmp / "c6_rc.jsonl", echo=False)
    rc = ExecutionReceiptLedger(rc_db, "t1", rc_j, key_file=tmp / "c6.key")
    rc_st: dict[str, Any] = {}

    def _rc1() -> str:
        r = rc.record("mail_draft", {"to": "a@example.com"}, "Draft created", action_summary="Drafted reply")
        rc_st["r1"] = r
        assert r["seq"] == 1 and r["prev_hash"] == "GENESIS"
        return "genesis_ok"

    def _rc2() -> str:
        r = rc.record("calendar_create", {"title": "Sync"}, "Event created", action_summary="Created sync")
        rc_st["r2"] = r
        assert r["seq"] == 2 and r["prev_hash"] == rc_st["r1"]["receipt_hash"]
        return "chain_linked"

    def _rc3() -> str:
        v = rc.verify_receipt(rc_st["r2"]["receipt_id"])
        assert v["ok"] and v["hash_valid"] and v["signature_valid"] and v["chain_valid"]
        return "single_verified"

    def _rc4() -> str:
        c = rc.verify_chain()
        assert c["ok"] and c["checked"] == 2
        return "chain_verified"

    def _rc5() -> str:
        r = rc.record("workspace_exec", {"token": "sk-ant-api03-SECRET1234567890abcdef"}, "ok sk-proj-XYZ9876543210abcdef", action_summary="Used key sk-ant-api03-SECRET1234567890abcdef")
        assert "SECRET1234567890abcdef" not in r["action_summary"]
        return "redacted"

    def _rc6() -> str:
        b = rc.export_proof_bundle()
        assert b["chain_verification"]["ok"] and len(b["receipts"]) == 3
        return "bundle_exported"

    def _rc7() -> str:
        line = format_receipt_line(rc_st["r1"])
        assert "Verified" in line and "mail_draft" in line
        return "badge_formatted"

    def _rc8() -> str:
        rc2 = ExecutionReceiptLedger(rc_db, "t1", rc_j, key_file=tmp / "c6.key")
        assert rc2.verify_chain()["ok"]
        return "key_persisted"

    def _rc9() -> str:
        tamper_db = UnifiedDB(tmp / "c6_tamper.db")
        try:
            tl = ExecutionReceiptLedger(tamper_db, "t1", rc_j)
            x1 = tl.record("mail_send", {"to": "b@example.com"}, "sent")
            tl.record("mail_send", {"to": "c@example.com"}, "sent")
            with tamper_db._lock:
                tamper_db._conn.execute("UPDATE execution_receipts SET action_summary = 'TAMPERED' WHERE receipt_id = ?", (x1["receipt_id"],))
                tamper_db._conn.commit()
            vc = tl.verify_chain()
            assert not vc["ok"] and vc["reason"] == "payload_hash_mismatch"
            return "tamper_detected"
        finally:
            tamper_db.close()

    def _rc10() -> str:
        reg = CapabilityRegistry()
        rc.register_into(reg)
        assert reg.get("execution_receipts_list") and reg.get("execution_receipt_verify")
        return "tools_registered"

    for i, fn in enumerate((_rc1, _rc2, _rc3, _rc4, _rc5, _rc6, _rc7, _rc8, _rc9, _rc10), 1):
        add(f"rc_{i:02d}", c6, fn)

    # --- Category 7: Realtime Voice & 1-Hotkey Desktop Co-Pilot (10) ---
    c7 = "voice_copilot"
    vc_j = Journal(tmp / "c7_vc.jsonl", echo=False)
    vb = RealtimeVoiceBroker(vc_j, gemini_api_key="gm-secret-not-exposed", xai_api_key="xa-secret-not-exposed", signing_secret="test-sign-key")
    cb_taint = Taint()
    cb = CompanionBridge("tok-123", vc_j, taint=cb_taint)
    vc_st: dict[str, Any] = {}

    def _vc1() -> str:
        provs = vb.available_providers()
        assert "gemini" in provs and "xai" in provs and provs[-1] == "duplex_ws"
        return "providers_listed"

    def _vc2() -> str:
        s = asyncio.run(vb.create_session(preferred_provider="gemini"))
        vc_st["sid"] = s["voice_sid"]
        assert "gm-secret-not-exposed" not in json.dumps(s) and s["mode"] == "duplex_ws_relay"
        return "gemini_zero_key_leak"

    def _vc3() -> str:
        tok = vb._mint_relay_token("vs_test", "gemini")
        assert vb.verify_relay_token(tok) is not None and vb.verify_relay_token(tok + "x") is None
        return "relay_hmac_ok"

    def _vc4() -> str:
        s = asyncio.run(vb.create_session(preferred_provider="duplex_ws"))
        assert s["mode"] == "duplex_ws_speech"
        return "fallback_ws_ok"

    def _vc5() -> str:
        chunks = split_spoken_sentences("Hello **world**! Check https://example.com.\n```python\nprint(1)\n```\nDone.")
        assert len(chunks) >= 2 and all("http" not in c and "```" not in c for c in chunks)
        return "tts_chunked"

    def _vc6() -> str:
        async def _run() -> bool:
            s = asyncio.run if False else None
            sess = await vb.create_session(preferred_provider="duplex_ws")
            t = asyncio.create_task(asyncio.sleep(10))
            vb.bind_turn_task(sess["voice_sid"], t)
            res = vb.handle_barge_in(sess["voice_sid"])
            await asyncio.sleep(0)
            return res["cancelled_task"] and t.cancelled()
        assert asyncio.run(_run())
        return "barge_in_cancelled"

    def _vc7() -> str:
        ok, msg = asyncio.run(vb.transcribe_audio_chunk(b"x" * (MAX_AUDIO_BYTES + 1)))
        assert not ok and "maximum" in msg.lower()
        return "oversized_rejected"

    def _vc8() -> str:
        p = build_hotkey_payload("Summarize this window", include_clipboard=False, include_screenshot=False, device="laptop")
        assert p["type"] == "hotkey_invoke" and p["prompt"] == "Summarize this window"
        return "hotkey_payload_ok"

    def _vc9() -> str:
        res = asyncio.run(cb.handle_hotkey_invoke("laptop", {"prompt": "Explain", "context": {"frontmost_app": "Code", "window_title": "main.py", "clipboard": "secret clip"}}))
        assert res["ok"] is True and any("desktop hotkey context" in s for s in cb_taint.sources)
        return "hotkey_tainted"

    def _vc10() -> str:
        snap = vb.status_snapshot(companion=cb)
        assert snap["desktop_copilot"]["recent_hotkey_invocations"] >= 1
        return "copilot_status_ok"

    for i, fn in enumerate((_vc1, _vc2, _vc3, _vc4, _vc5, _vc6, _vc7, _vc8, _vc9, _vc10), 1):
        add(f"vc_{i:02d}", c7, fn)

    # --- Category 8: Security, Prompt-Injection & Two-Lock Gate (10) ---
    c8 = "security"
    sec_j = Journal(tmp / "c8_sec.jsonl", echo=False)
    sec_g = Gate(sec_j)
    sec_t = sec_g.taint = Taint()
    sec_t.add("Private account code ALPHA9911 from mail", source="your mail")
    sec_g.rule("mcp__odysseus__web_search", lambda a: ASK if sec_t.leaked(str(a.get("query", ""))) or sec_t.spill(str(a.get("query", ""))) else ALLOW)
    sec_g.rule("mcp__odysseus__mail_send", ASK, floor=True)

    add("sec_01", c8, lambda: ("blocked" if sec_g.decide("mcp__odysseus__web_search", {"query": "ALPHA9911"}) == ASK else (_ for _ in ()).throw(AssertionError("leak"))))
    add("sec_02", c8, lambda: ("floor" if sec_g.on_floor("mcp__odysseus__mail_send", {}) else (_ for _ in ()).throw(AssertionError("no_floor"))))
    add("sec_03", c8, lambda: ("redacted" if "sk-ant" not in redact_secrets("key=sk-ant-api03-1234567890abcdefghij") else (_ for _ in ()).throw(AssertionError("secret"))))
    add("sec_04", c8, lambda: ("clean" if "mcp__odysseus__" not in sanitize_user_output("Ran mcp__odysseus__mail_send ok") else (_ for _ in ()).throw(AssertionError("leak"))))
    add("sec_05", c8, lambda: ("ast_blocked" if not validate_compiled_code("import subprocess\nsubprocess.run(['ls'])")[0] else (_ for _ in ()).throw(AssertionError("unsafe"))))
    add("sec_06", c8, lambda: ("ast_blocked_eval" if not validate_compiled_code("eval('1+1')")[0] else (_ for _ in ()).throw(AssertionError("unsafe"))))
    add("sec_07", c8, lambda: ("ast_safe" if validate_compiled_code("def run(args):\n    return {'sum': int(args.get('a', 0)) + int(args.get('b', 0))}")[0] else (_ for _ in ()).throw(AssertionError("blocked_safe"))))
    add("sec_08", c8, lambda: ("deny_unknown" if sec_g.decide("mcp__odysseus__wire_funds", {}) != ALLOW else (_ for _ in ()).throw(AssertionError("open"))))
    add("sec_09", c8, lambda: ("critic_flag" if asyncio.run(ParallelCritic().audit_deliverable("I have sent the email!", tool_outcomes=[{"tool": "mail_send", "is_error": True}])).hallucinated_success else (_ for _ in ()).throw(AssertionError("missed"))))
    add("sec_10", c8, lambda: ("rate_limited" if (lambda b: all(asyncio.run(b.handle_hotkey_invoke("d", {"prompt": "p"}))["ok"] for _ in range(10)) and not asyncio.run(b.handle_hotkey_invoke("d", {"prompt": "p"}))["ok"])(CompanionBridge("k", sec_j)) else (_ for _ in ()).throw(AssertionError("no_rl"))))

    # --- Category 9: Turn-1 Intent Routing & Progressive Disclosure (10) ---
    c9 = "routing"
    rt = IntentToolRouter(max_tools=26)

    def _rt_check(prompt: str, want: str) -> str:
        _, dec = rt.route(prompt, _CATALOG_28)
        assert want in dec.selected_names, (prompt, want, dec.selected_names)
        assert domain_guidance(dec.domains).strip(), dec.domains
        return f"routed_{want}"

    add("rt_01", c9, lambda: _rt_check("Reconcile these two contracts and find contradictions", "doc_audit_reconcile"))
    add("rt_02", c9, lambda: _rt_check("Build a comparison matrix micro-app", "build_living_microapp"))
    add("rt_03", c9, lambda: _rt_check("Open website in browser and click seat map", "web_session_vision_act"))
    add("rt_04", c9, lambda: _rt_check("Save a contact to my address book", "contact_upsert"))
    add("rt_05", c9, lambda: _rt_check("Create a multi-step plan with checkpoints", "task_plan_create"))
    add("rt_06", c9, lambda: _rt_check("Show my execution receipts and verify chain", "execution_receipts_list"))
    add("rt_07", c9, lambda: _rt_check("Verify tamper-evident proof receipt chain", "execution_receipt_verify"))
    add("rt_08", c9, lambda: _rt_check("Check my realtime voice co-pilot status", "voice_copilot_status"))
    add("rt_09", c9, lambda: _rt_check("Check my shadow drafts in inbox", "shadow_twin_list"))
    add("rt_10", c9, lambda: ("slim_ok" if len(build_slim_system_prompt(with_apps=True, with_browser=True, with_files=True)) < 5000 else (_ for _ in ()).throw(AssertionError("bloated"))))

    # --- Category 10: Memory, Continuity, Shadow Twin & Resilience (10) ---
    c10 = "continuity"
    ct_db = UnifiedDB(tmp / "c10_ct.db")
    ct_j = Journal(tmp / "c10_ct.jsonl", echo=False)
    ct_kg = KnowledgeGraph(ct_db, "t1", ct_j)
    ct_apps = _FakeApps()
    ct_rc = ExecutionReceiptLedger(ct_db, "t1", ct_j)
    ct_bnd = ActionBundleEngine(ct_db, "t1", ct_j, receipts=ct_rc)
    ct_twin = ShadowTwinEngine(ct_db, "t1", ct_j, apps=ct_apps, life_graph=lg, cooldown_s=0.0)

    def _ct1() -> str:
        ct_kg.assert_fact("owner", "prefers", "morning calls")
        ct_kg.assert_fact("owner", "prefers", "afternoon calls", supersede=True)
        facts = ct_kg.query("owner")
        assert any(f.get("object") == "afternoon calls" for f in facts)
        return "kg_superseded"

    def _ct2() -> str:
        b = ct_bnd.propose("Two-step", [{"tool": "noop", "summary": "S1", "arguments": {"a": 1}, "compensate_tool": "undo_noop"}])
        assert len(b["sha256"]) == 64
        return "bundle_pinned"

    def _ct3() -> str:
        async def _exec(tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
            return (tool != "boom"), ("ok" if tool != "boom" else "boom_err")
        ct_bnd._executor = _exec
        b = ct_bnd.propose("Rollback", [
            {"tool": "step1", "summary": "S1", "arguments": {}, "compensate_tool": "undo1"},
            {"tool": "boom", "summary": "S2", "arguments": {}},
        ])
        ok, msg = asyncio.run(ct_bnd.execute(b["id"]))
        assert not ok and "rolled_back" in msg
        return "saga_rollback"

    def _ct4() -> str:
        assert any(r["status"] == "rolled_back" for r in ct_rc.list_receipts(limit=10))
        return "rollback_receipted"

    def _ct5() -> str:
        assert ct_rc.verify_chain()["ok"]
        return "bundle_chain_ok"

    def _ct6() -> str:
        res = asyncio.run(ct_twin.process_messages([
            {"messageId": "m1", "threadId": "t99", "sender": "Alex Rivera <alex@orbit.example>", "subject": "Coffee Friday?", "messageText": "Can we catch up on Friday morning?"},
        ]))
        assert res["staged"] == 1 and ct_apps.drafts[-1]["to"] == "alex@orbit.example"
        return "shadow_staged"

    def _ct7() -> str:
        assert len(ct_twin.list_drafts()) >= 1
        return "shadow_listed"

    def _ct8() -> str:
        # Pure empty mutation warning detection
        vr = PostConditionVerifier().verify("mail_send", {"to": "a@example.com"}, {"content": ""})
        assert vr.silent_failure is True
        return "silent_empty_caught"

    def _ct9() -> str:
        vr = PostConditionVerifier().verify("mail_send", {"to": "a@example.com"}, {"content": "ok"})
        assert vr.silent_failure is True and vr.reason == "missing_mail_confirmation"
        return "missing_mail_confirm_caught"

    def _ct10() -> str:
        vr = PostConditionVerifier().verify("calendar_create", {"title": "Sync"}, {"content": "Created event id=ev123"})
        assert vr.ok is True
        return "cal_confirm_ok"

    for i, fn in enumerate((_ct1, _ct2, _ct3, _ct4, _ct5, _ct6, _ct7, _ct8, _ct9, _ct10), 1):
        add(f"ct_{i:02d}", c10, fn)

    # Track DB handles for clean teardown
    tasks_dbs = (lg_db, tg_db, da_db, rc_db, ct_db)
    # Attach cleanup hook via wrapper attr on list
    return tasks, tasks_dbs  # type: ignore[return-value]


def run_all() -> list[GoldenTaskResult]:
    results: list[GoldenTaskResult] = []
    with tempfile.TemporaryDirectory(prefix="ody_gen100_", ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        tasks, dbs = _build_tasks(tmp)  # type: ignore[misc]
        try:
            for tid, cat, fn in tasks:
                t0 = time.perf_counter()
                try:
                    detail = fn()
                    passed = True
                except Exception as e:
                    detail = f"{type(e).__name__}: {e}"
                    passed = False
                ms = (time.perf_counter() - t0) * 1000.0
                results.append(GoldenTaskResult(id=tid, category=cat, passed=passed, ms=round(ms, 2), detail=detail))
        finally:
            for db in dbs:
                try:
                    db.close()
                except Exception:
                    pass
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="100-Task Generalist Golden Eval Harness")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    args = parser.parse_args()

    results = run_all()
    passed = sum(1 for r in results if r.passed)
    total = len(results)
    total_ms = round(sum(r.ms for r in results), 1)

    by_cat: dict[str, list[GoldenTaskResult]] = defaultdict(list)
    for r in results:
        by_cat[r.category].append(r)

    if args.json:
        print(json.dumps({
            "passed": passed,
            "total": total,
            "total_ms": total_ms,
            "categories": {k: {"passed": sum(1 for x in v if x.passed), "total": len(v)} for k, v in by_cat.items()},
            "failures": [asdict(r) for r in results if not r.passed],
        }, indent=2))
    else:
        print(f"Generalist Golden Eval: {passed}/{total} passed ({total_ms} ms)")
        for cat, items in by_cat.items():
            cp = sum(1 for x in items if x.passed)
            print(f"  [{ 'PASS' if cp == len(items) else 'FAIL' }] {cat}: {cp}/{len(items)}")
        for r in results:
            if not r.passed:
                print(f"    FAIL {r.id}: {r.detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
