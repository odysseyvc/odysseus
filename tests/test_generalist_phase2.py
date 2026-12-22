"""Offline unit tests for Generalist Kernel Phase 2:
1. Hybrid Vision-First Browser Grounding + Visual-Diff Loop (`browser_engine.py`)
2. Generalist Cross-Document Truth & Contradiction Auditor (`doc_audit.py`)
3. 4 Universal Generalist Living Micro-Apps (`microapps.py`)
4. Turn-1 routing for Phase 2 capabilities
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.kernel.browser_engine import (
    MAX_VISUAL_HISTORY,
    NativeBrowserEngine,
    PageSnapshot,
    compute_visual_diff,
    parse_vision_coords,
)
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.doc_audit import CrossDocAuditor, reconcile_documents
from odysseus.kernel.microapps import LivingMicroAppEngine, safe_json_embed
from odysseus.kernel.registry import REACH, CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.pages_out import read_html
from odysseus.taint import Taint


def _solid_png(rgb: tuple[int, int, int]) -> bytes:
    from PIL import Image
    img = Image.new("RGB", (64, 64), rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeVisionDriver:
    def __init__(self, img_before: bytes, img_after: bytes) -> None:
        self._before = img_before
        self._after = img_after
        self._clicked = False
        self.human_gate = ""
        self.checkout_gate = ""
        self.coords_called: list[tuple[float, float]] = []

    async def open_page(self, sid, profile_dir, url):
        return PageSnapshot(url=url, title="Demo App", screenshot_png=self._before)

    async def snapshot(self, sid, with_screenshot=False):
        png = self._after if self._clicked else self._before
        return PageSnapshot(
            url="https://app.example.com",
            title="Demo App",
            screenshot_png=png if with_screenshot else b"",
            human_gate=self.human_gate,
            checkout_gate=self.checkout_gate,
            text_excerpt="Seat selector",
        )

    async def click_coords(self, sid, x, y):
        self.coords_called.append((x, y))
        self._clicked = True
        return PageSnapshot(url="https://app.example.com/selected", title="Selected", screenshot_png=self._after, text_excerpt="Seat 12A selected")

    async def close_page(self, sid):
        pass

    async def close_all(self):
        pass


def test_browser_vision_grounding_visual_diff_and_guards(tmp_path: Path):
    png_a = _solid_png((20, 40, 60))
    png_b = _solid_png((200, 210, 220))

    d_same = compute_visual_diff(png_a, png_a)
    assert d_same["changed"] is False and d_same["diff_ratio"] == 0.0
    d_diff = compute_visual_diff(png_a, png_b)
    assert d_diff["changed"] is True and d_diff["diff_ratio"] > 0.1

    assert parse_vision_coords('{"x": 420, "y": 310}') == (420.0, 310.0)
    assert parse_vision_coords("x=9999, y=-5") == (1279.0, 1.0)

    journal = Journal(tmp_path / "b.jsonl", echo=False)
    drv = _FakeVisionDriver(png_a, png_b)
    taint = Taint()

    async def _fake_vision(_png, _prompt):
        return '{"x": 300, "y": 220}'

    eng = NativeBrowserEngine(tmp_path / "profiles", journal, driver=drv, taint=taint, vision_fn=_fake_vision)
    open_res = asyncio.run(eng.open("https://app.example.com"))
    sid = next(iter(eng._active.keys()))

    # 1. Payment commit buttons MUST be refused
    ref_pay = asyncio.run(eng.vision_act(sid, "Pay Now button"))
    assert ref_pay.get("is_error") is True and "checkout_handoff" in ref_pay["content"][0]["text"]

    # 2. Valid grounded click verifies visual diff & records taint
    ok_res = asyncio.run(eng.vision_act(sid, "Seat 12A circle"))
    assert not ok_res.get("is_error")
    assert drv.coords_called == [(300.0, 220.0)]
    assert "UI state changed" in ok_res["content"][0]["text"]
    assert any("browser vision action" in s for s in taint.sources)

    # 3. Ring buffer capped at MAX_VISUAL_HISTORY (5)
    for _ in range(8):
        eng._record_screenshot(sid, png_a)
    assert eng.visual_history_count(sid) == MAX_VISUAL_HISTORY == 5

    # 4. Human CAPTCHA gate pauses without clicking
    drv.human_gate = "recaptcha"
    before_len = len(drv.coords_called)
    gate_res = asyncio.run(eng.vision_act(sid, "Next button"))
    assert "human verification gate" in gate_res["content"][0]["text"].lower()
    assert len(drv.coords_called) == before_len

    # 5. Registry gate invariant: floor=True, never_cover=True, REACH
    reg = CapabilityRegistry()
    eng.register_into(reg)
    sp = reg.get("web_session_vision_act")
    assert sp is not None and sp.risk == REACH and sp.floor is True and sp.never_cover is True


def test_cross_doc_auditor_contradictions_corroboration_and_shelf(tmp_path: Path):
    db = UnifiedDB(tmp_path / "da.db")
    try:
        journal = Journal(tmp_path / "da.jsonl", echo=False)
        shelf = Shelf(tmp_path / "shelf")
        taint = Taint()
        csv_bytes = b"metric,value\nARR,$1,650,000\nMonthly Rent,$4,500\nRenewal Date,2027-02-01\n"
        entry = shelf.add(csv_bytes, "model.csv", "text/csv", len(csv_bytes), source="chat")

        aud = CrossDocAuditor(db, "t1", journal, shelf=shelf, taint=taint)
        rep = aud.audit(
            "Lease & Financials Check",
            documents=[{
                "name": "Deck.pdf",
                "text": "Page 7\nARR: $2.4M\nMonthly Rent: $4,500\nRenewal Date: 2027-01-15\n",
            }],
            file_ids=[entry["id"]],
        )
        assert rep["doc_count"] == 2
        contra_keys = {c["metric"] for c in rep["contradictions"]}
        corrob_keys = {c["metric"] for c in rep["corroborated"]}
        assert "arr" in contra_keys
        assert "renewal_date" in contra_keys
        assert "rent" in corrob_keys
        assert rep["trust_score"] < 80
        assert len(aud.recent_audits()) == 1
        assert any("cross-document audit" in s for s in taint.sources)
    finally:
        db.close()


def test_generalist_living_microapps_all_4_csp_and_xss(tmp_path: Path):
    db = UnifiedDB(tmp_path / "ma.db")
    try:
        journal = Journal(tmp_path / "ma.jsonl", echo=False)
        shelf = Shelf(tmp_path / "shelf")
        aud = CrossDocAuditor(db, "t1", journal, shelf=shelf)
        rep = aud.audit("Check", documents=[
            {"name": "A.txt", "text": "Total: $1,200"},
            {"name": "B.txt", "text": "Total: $1,500"},
        ])
        eng = LivingMicroAppEngine(journal, shelf=shelf, doc_auditor=aud)
        evil = "</script><img src=x onerror=alert(1)>"

        r_cmp = asyncio.run(eng.build("comparison_matrix", "Apartments", {
            "criteria": [{"key": "price", "label": "Price", "weight": 8}],
            "options": [{"name": evil, "scores": {"price": 9}}],
        }, publish_to_canvas=False))
        r_trip = asyncio.run(eng.build("trip_budget_planner", "Lisbon", {"budget_cap": 2800, "nights": 4}, publish_to_canvas=False))
        r_exp = asyncio.run(eng.build("expense_visualizer", "Subscriptions", {"items": [{"name": "Music", "category": "Media", "monthly": 15}]}, publish_to_canvas=False))
        r_aud = asyncio.run(eng.build("document_audit_board", "Audit Board", publish_to_canvas=False))

        for r in (r_cmp, r_trip, r_exp, r_aud):
            assert r["file_id"]
            assert read_html(r["html"])[2] == 0
        assert "</script><img" not in r_cmp["html"]
        assert "\\u003c/script\\u003e" in safe_json_embed({"x": evil})
        assert "total" in r_aud["html"].lower()
    finally:
        db.close()


def test_turn1_routing_phase2():
    rt = IntentToolRouter(max_tools=26)
    schemas = [
        {"name": n, "description": n.replace("_", " ")}
        for n in (
            "web_search", "web_read", "recall", "remember", "schedule", "mail_search", "calendar_list",
            "files_find", "render_pdf", "build_deck", "edit_artifact", "canvas_render", "page_publish",
            "web_session_open", "web_session_act", "web_session_vision_act", "web_session_snapshot",
            "doc_audit_reconcile", "build_living_microapp", "spawn_agents", "clarify", "bundle_propose",
            "contact_upsert", "task_plan_create",
        )
    ]
    _, d1 = rt.route("Reconcile these two documents and find contradictions", schemas)
    assert "doc_audit_reconcile" in d1.selected_names
    _, d2 = rt.route("Build a comparison matrix micro-app for these apartments", schemas)
    assert "build_living_microapp" in d2.selected_names
    _, d3 = rt.route("Open this website in the browser and click the seat map", schemas)
    assert "web_session_vision_act" in d3.selected_names
