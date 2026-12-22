"""End-to-End Frontier Capabilities Eval Suite (`evals.frontier_eval`).

Verifies all 7 frontier capabilities, their Turn-1 intent routing, progressive
domain guidance, security invariants, and proactive activation hooks — 100%
offline inside an isolated temp directory with synthetic data only.

Run:
    python -m evals.frontier_eval
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

from odysseus.decisions import Decisions
from odysseus.files import Shelf
from odysseus.founder_graph import FounderIntelligenceGraph
from odysseus.journal import Journal
from odysseus.kernel.a2a import A2AHub, sanitize_mesh_fact
from odysseus.kernel.capture_fanout import MultimodalCaptureEngine
from odysseus.kernel.counterfactual import CounterfactualSpatialEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.debate import AdversarialDebateEngine
from odysseus.kernel.evolve import EvolutionEngine
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.microapps import LivingMicroAppEngine, safe_json_embed
from odysseus.kernel.morning import MorningBriefEngine
from odysseus.kernel.nightly_evolution import NightlyEvolutionDaemon
from odysseus.kernel.prompt_builder import domain_guidance
from odysseus.kernel.registry import REACH, CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.shadow_twin import ShadowTwinEngine
from odysseus.kernel.skill_compiler import SkillCompiler, validate_compiled_code
from odysseus.pages_out import read_html
from odysseus.schedule import ScheduleStore
from odysseus.stealth_radar import StealthRadarEngine
from odysseus.taint import Taint
from odysseus.toolsmith import Toolsmith


@dataclass
class EvalCase:
    name: str
    passed: bool
    detail: str


class _FakeApps:
    def __init__(self, events: list[dict[str, Any]] | None = None) -> None:
        self.drafts: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self._events = list(events or [])

    async def my_address(self) -> str:
        return "owner@example.com"

    async def busy_between(self, _start: Any, _end: Any) -> list[Any]:
        return []

    async def events_between(self, _start: Any, _end: Any) -> list[dict[str, Any]]:
        return list(self._events)

    async def messages_for_code(self, _q: str, limit: int = 5, *, verbose: bool = False) -> list[dict[str, Any]]:
        return []

    async def draft_for_code(self, to: Any, subject: str, body: str, *, thread_id: str = "", cc: Any = None, account: str = "") -> dict[str, Any]:
        rec = {"to": to, "subject": subject, "body": body, "thread_id": thread_id, "account": account}
        self.drafts.append(rec)
        return {"ok": True, **rec}

    async def send_for_code(self, to: str, subject: str, body: str) -> None:
        self.sent.append({"to": to, "subject": subject, "body": body})
        raise AssertionError("Zero-risk flows must NEVER send email externally")


_FULL_TOOL_CATALOG: tuple[str, ...] = (
    # Core & legacy surfaces
    "web_search", "web_search_many", "web_read", "recall", "remember", "note",
    "schedule", "skill_read", "session_search", "tool_result_read",
    "bundle_propose", "bundle_execute", "canvas_render", "clarify",
    "mail_search", "mail_read", "mail_send", "mail_draft", "mail_archive",
    "calendar_list", "calendar_create", "calendar_change",
    "web_session_open", "web_session_click", "web_session_snapshot",
    "files_find", "render_pdf", "build_deck", "edit_artifact", "page_publish",
    "attio_search", "founder_capture", "founder_recall", "stealth_radar_feed",
    "ic_pack_build", "partner_digest_run", "round_maths", "vc_saas_metrics",
    "spawn_agents", "device_status", "device_context",
    # All 17 frontier capability tools
    "shadow_twin_scan", "shadow_twin_list",
    "skill_compile_list", "skill_compile_build", "skill_compile_promote",
    "adversarial_debate",
    "build_living_microapp",
    "capture_brain_dump", "capture_photo_intel", "capture_laptop_context",
    "anti_portfolio_audit", "travel_serendipity_scan",
    "a2a_discover", "a2a_negotiate", "a2a_intro_list",
    "a2a_request_intro", "a2a_respond_intro", "a2a_peer_trust", "a2a_mesh_sync",
)


def _eval_turn1_routing() -> EvalCase:
    router = IntentToolRouter(max_tools=26)
    prompts: list[tuple[str, set[str]]] = [
        ("Check my shadow drafts from founders", {"shadow_twin_list", "shadow_twin_scan"}),
        ("Compile our repeated workflow into an executable skill", {"skill_compile_build", "skill_compile_list"}),
        ("Run an adversarial bull vs bear debate on OrbitForge AI", {"adversarial_debate"}),
        ("Build an interactive cap table simulator micro-app", {"build_living_microapp"}),
        ("Voice note brain dump: met Priya from OrbitForge", {"capture_brain_dump"}),
        ("Extract contacts from this conference badge photo", {"capture_photo_intel"}),
        ("What app is open on my laptop screen right now?", {"capture_laptop_context"}),
        ("Audit our anti-portfolio passes for thesis drift", {"anti_portfolio_audit"}),
        ("I'm flying to Bengaluru next week, who should I meet?", {"travel_serendipity_scan"}),
        ("Send a double opt-in warm intro request to partner agent", {"a2a_request_intro"}),
    ]
    missing: list[str] = []
    oversized: list[str] = []
    no_tip: list[str] = []
    all_schemas = [{"name": n, "description": n.replace("_", " ")} for n in _FULL_TOOL_CATALOG]
    for text, wanted in prompts:
        _scoped, dec = router.route(text, all_schemas)
        selected = set(dec.selected_names)
        if not (selected & wanted):
            missing.append(f"'{text[:32]}...' missed {sorted(wanted)} (got domains={dec.domains})")
        if len(dec.selected_names) > 26:
            oversized.append(f"'{text[:24]}...'={len(dec.selected_names)}")
        if not domain_guidance(dec.domains):
            no_tip.append(f"'{text[:24]}...' domains={dec.domains}")
    ok = not missing and not oversized and not no_tip
    detail = f"prompts={len(prompts)} missing={missing} oversized={oversized} no_tip={no_tip}"
    return EvalCase("turn1_router_all_7_capabilities", ok, detail)


def _eval_shadow_twin(tmp: Path) -> EvalCase:
    db = UnifiedDB(tmp / "st.db")
    try:
        apps = _FakeApps()
        twin = ShadowTwinEngine(db, "eval", Journal(tmp / "st.jsonl", echo=False), apps=apps, cooldown_s=0.0)
        res = asyncio.run(twin.process_messages([
            {"messageId": "m1", "threadId": "t1", "sender": "Digest <noreply@news.example>", "subject": "Weekly Digest", "messageText": "Unsubscribe here"},
            {"messageId": "m2", "threadId": "t2", "sender": "Alex Rivera <alex@novagrid.example>", "subject": "Seed round pitch deck", "messageText": "Raising our seed round — attached our pitch deck."},
        ]))
        ok = res["staged"] == 1 and res["skipped"] == 1 and len(apps.drafts) == 1 and len(apps.sent) == 0
        return EvalCase("e2e_shadow_twin_zero_risk", ok, f"staged={res['staged']} skipped={res['skipped']} sent={len(apps.sent)}")
    finally:
        db.close()


def _eval_skill_compiler(tmp: Path) -> EvalCase:
    db = UnifiedDB(tmp / "sc.db")
    try:
        journal = Journal(tmp / "sc.jsonl", echo=False)
        ts = Toolsmith(tmp / "tools", journal)
        evo = EvolutionEngine(db, "eval", journal, regression_runner=lambda: (True, "10/10"))
        comp = SkillCompiler(db, "eval", journal, toolsmith=ts, evolution=evo)
        bad_ok, _ = validate_compiled_code("import os\ndef run(args): return os.listdir('.')")
        good_code = "def run(args: dict) -> dict:\n    return {'sum': sum(args.get('nums', []))}\n"
        cand = asyncio.run(comp.compile_candidate("eval_sum", "Sum numbers", good_code, test_args={"nums": [1, 2, 3]}))
        reg = CapabilityRegistry()
        comp.register_into(reg)
        sp = reg.get("skill_compile_promote")
        floor_ok = sp is not None and sp.risk == REACH and sp.floor is True and sp.never_cover is True
        ok_p, _ = comp.promote_candidate(cand["id"])
        ok = (not bad_ok) and cand["status"] == "verified" and floor_ok and ok_p and ts.get("eval_sum") is not None
        return EvalCase("e2e_skill_compiler_safety_and_floor", ok, f"bad_blocked={not bad_ok} status={cand['status']} floor={floor_ok} promoted={ok_p}")
    finally:
        db.close()


def _eval_debate(tmp: Path) -> EvalCase:
    db = UnifiedDB(tmp / "db.db")
    try:
        taint = Taint()
        eng = AdversarialDebateEngine(db, "eval", Journal(tmp / "db.jsonl", echo=False), taint=taint)
        rep = asyncio.run(eng.debate(
            "OrbitForge AI",
            thesis="ARR reached $1.2M with zero churn.",
            evidence="Billing export confirms $1.2M ARR; board notes report a churn contradiction.",
        ))
        reg = CapabilityRegistry()
        eng.register_into(reg)
        sp = reg.get("adversarial_debate")
        statuses = {c["status"] for c in rep["claims_audit"]}
        ok = len(rep["kill_questions"]) == 5 and len(statuses) >= 1 and sp is not None and bool(sp.taint_egress_fields)
        return EvalCase("e2e_adversarial_debate_structure", ok, f"kill_qs={len(rep['kill_questions'])} verdict={rep['verdict']} statuses={sorted(statuses)}")
    finally:
        db.close()


def _eval_microapps(tmp: Path) -> EvalCase:
    shelf = Shelf(tmp / "shelf")
    eng = LivingMicroAppEngine(Journal(tmp / "ma.jsonl", echo=False), shelf=shelf)
    evil = "</script><img src=x onerror=alert(1)>"
    r1 = asyncio.run(eng.build("cap_table_lab", "Cap Sim", {"pre_money_m": 15, "round_size_m": 3}, publish_to_canvas=False))
    r2 = asyncio.run(eng.build("deal_radar_board", "Radar", [{"name": evil, "company": "TestCo", "status": "diligence"}], publish_to_canvas=False))
    r3 = asyncio.run(eng.build("partner_prep_brief", "Prep", {"deals": [], "debates": []}, publish_to_canvas=False))
    outside_ok = all(read_html(r["html"])[2] == 0 for r in (r1, r2, r3))
    xss_ok = "</script><img" not in r2["html"] and "\\u003c/script\\u003e" in safe_json_embed({"x": evil})
    ids_ok = all(bool(r["file_id"]) for r in (r1, r2, r3))
    return EvalCase("e2e_living_microapps_csp_xss", outside_ok and xss_ok and ids_ok, f"outside_ok={outside_ok} xss_ok={xss_ok} ids_ok={ids_ok}")


def _eval_capture(tmp: Path) -> EvalCase:
    db = UnifiedDB(tmp / "cp.db")
    sched = ScheduleStore(tmp / "sched.db")
    try:
        journal = Journal(tmp / "cp.jsonl", echo=False)
        kg = KnowledgeGraph(db, "eval", journal)
        fg = FounderIntelligenceGraph(db, "eval", journal, knowledge=kg)
        apps = _FakeApps()
        taint = Taint()

        class _Bridge:
            offered = True

            async def rpc(self, _m: str, _p: dict[str, Any], device: str = "") -> tuple[bool, dict[str, Any]]:
                return True, {"device": "laptop", "os": "macOS", "frontmost_app": "Keynote", "clipboard": "slide"}

        cap = MultimodalCaptureEngine(journal, founder_graph=fg, knowledge=kg, schedule=sched, apps=apps, companion=_Bridge(), taint=taint)
        d_res = asyncio.run(cap.fanout_brain_dump("Met Priya Nair from OrbitForge AI in Bengaluru today. Reach priya@orbitforge.ai. Revisit in 3 months.", stage_draft=True))
        p_res = asyncio.run(cap.ingest_photo_intel("Arjun Mehta\nCTO, NovaScale\narjun@novascale.ai\nSan Francisco"))
        l_res = asyncio.run(cap.capture_laptop_context(include_clipboard=True))
        ok = bool(d_res["founder_id"]) and bool(d_res["reminder_id"]) and d_res["draft_staged"] and len(p_res["contacts"]) == 1 and l_res["connected"]
        return EvalCase("e2e_multimodal_capture_fanout", ok, f"founder={bool(d_res['founder_id'])} rem={bool(d_res['reminder_id'])} photo={len(p_res['contacts'])} laptop={l_res['connected']}")
    finally:
        if hasattr(sched, "close"):
            sched.close()
        elif hasattr(sched, "_conn"):
            sched._conn.close()
        elif hasattr(sched, "_db"):
            sched._db.close()
        db.close()


def _eval_counterfactual(tmp: Path) -> EvalCase:
    db = UnifiedDB(tmp / "cf.db")
    try:
        journal = Journal(tmp / "cf.jsonl", echo=False)
        dec = Decisions(tmp / "dec.jsonl")
        dec.add("AlphaGrid", "pass", "pass", reason="Too early")
        dec.event("AlphaGrid", "Raised $10M Series A.")
        fg = FounderIntelligenceGraph(db, "eval", journal)
        sr = StealthRadarEngine(db, "eval", journal, founder_graph=fg)
        r = fg.capture({"name": "Rohan Kapoor", "company": "Helios", "status": "watching", "tags": ["Bengaluru"], "summary": "Ex-DeepMind builder"})
        cid = r.get("founder_id") or r.get("id") or (r.get("founder") or {}).get("id")
        old_ts = (datetime.now() - timedelta(days=120)).replace(microsecond=0).isoformat()
        with db._lock:
            db._conn.execute("UPDATE founder_entities SET pedigree_score=80, momentum_score=70, relationship_score=20.0, last_touched_at=? WHERE id=?", (old_ts, cid))
            db._conn.commit()
        cf = CounterfactualSpatialEngine(db, "eval", journal, decisions=dec, founder_graph=fg, stealth_radar=sr)
        aud = cf.anti_portfolio_audit(days=365, recalibrate=True)
        trav = asyncio.run(cf.travel_serendipity_scan(events=[{"summary": "Flight SFO -> BLR", "start": {"dateTime": "2026-12-28T09:00:00"}}]))
        ok = aud["top_blindspot_reason"] == "Too early" and aud["breakout_misses"] == 1 and len(trav["matches"]) == 1
        return EvalCase("e2e_counterfactual_and_travel", ok, f"blindspot={aud['top_blindspot_reason']} misses={aud['breakout_misses']} travel_matches={len(trav['matches'])}")
    finally:
        db.close()


def _eval_a2a(tmp: Path) -> EvalCase:
    dba, db_b = UnifiedDB(tmp / "a.db"), UnifiedDB(tmp / "b.db")
    try:
        ja, jb = Journal(tmp / "a.jsonl", echo=False), Journal(tmp / "b.jsonl", echo=False)

        async def _http_a(_m: str, _u: str, _h: dict[str, str], body: Any = None, _t: float = 30.0) -> tuple[int, dict[str, Any]]:
            return await pb.handle_inbound_envelope(body)

        pa = A2AHub(tmp / "a.pem", ja, public_url="https://a.example.com", db=dba, tenant_id="a", http=_http_a)
        pb = A2AHub(tmp / "b.pem", jb, public_url="https://b.example.com", db=db_b, tenant_id="b")
        ok_req, _ = asyncio.run(pa.request_intro("https://b.example.com", "Elena Vance", target_company="QuantumDock"))
        st_deny, _ = asyncio.run(pb.handle_inbound_envelope(pa.sign_envelope("mesh.sync", {"facts": [{"entity_name": "Secret"}]})))
        pb.trust_peer("https://a.example.com", pa.public_key_b64, label="A", trust_level="firm_mesh")
        ok_sync, _ = asyncio.run(pa.sync_mesh_facts("https://b.example.com", facts=[{"entity_name": "VectorForge", "email": "no@leak.com"}]))
        scrubbed = sanitize_mesh_fact({"entity_name": "X", "email": "a@b.com", "private_note": "secret"})
        reg = CapabilityRegistry()
        pa.register_into(reg)
        floors_ok = all(
            (reg.get(n) is not None and reg.get(n).risk == REACH and reg.get(n).floor is True and reg.get(n).never_cover is True)  # type: ignore[union-attr]
            for n in ("a2a_negotiate", "a2a_request_intro", "a2a_respond_intro", "a2a_peer_trust", "a2a_mesh_sync")
        )
        ok = ok_req and st_deny == 403 and ok_sync and "email" not in scrubbed and "private_note" not in scrubbed and floors_ok
        return EvalCase("e2e_a2a_double_opt_in_and_mesh_firewall", ok, f"req={ok_req} deny={st_deny} sync={ok_sync} floors={floors_ok}")
    finally:
        dba.close()
        db_b.close()


def _eval_proactive_hooks(tmp: Path) -> EvalCase:
    db = UnifiedDB(tmp / "ph.db")
    try:
        journal = Journal(tmp / "ph.jsonl", echo=False)
        events = [{"summary": "Flight SFO -> BLR", "start": {"dateTime": "2026-12-23T09:00:00"}, "end": {"dateTime": "2026-12-23T12:00:00"}}]
        apps = _FakeApps(events=events)
        twin = ShadowTwinEngine(db, "eval", journal, apps=apps, cooldown_s=0.0)
        asyncio.run(twin.process_messages([
            {"messageId": "m9", "threadId": "t9", "sender": "Maya Lin <maya@cobalt.example>", "subject": "Seed deck", "messageText": "Raising our seed round — attached pitch deck."},
        ]))
        fg = FounderIntelligenceGraph(db, "eval", journal)
        fg.capture({"name": "Kiran Patel", "company": "SkyMesh", "status": "watching", "tags": ["Bengaluru"], "summary": "Infra"})
        cf = CounterfactualSpatialEngine(db, "eval", journal, founder_graph=fg)
        brief_eng = MorningBriefEngine(apps, None, None, None, journal, shadow_twin=twin, counterfactual=cf)
        brief = asyncio.run(brief_eng.build_brief())

        evo = EvolutionEngine(db, "eval", journal, regression_runner=lambda: (True, "1/1"))
        comp = SkillCompiler(db, "eval", journal, evolution=evo)
        asyncio.run(comp.compile_candidate("eval_helper", "Helper", "def run(args: dict) -> dict:\n    return {'ok': True}\n"))
        nightly = NightlyEvolutionDaemon(db, "eval", journal, evolution=evo, skill_compiler=comp)
        scorecard = nightly.format_weekly_scorecard()

        ok = (
            brief.get("shadow_drafts_count", 0) >= 1
            and brief.get("travel_matches_count", 0) >= 1
            and "Shadow drafts" in brief["text"]
            and "Travel radar" in brief["text"]
            and "Compiled executable skills awaiting approval: **1**" in scorecard
        )
        return EvalCase(
            "e2e_proactive_activation_hooks",
            ok,
            f"shadow={brief.get('shadow_drafts_count')} travel={brief.get('travel_matches_count')} compiled_in_card={'Compiled' in scorecard}",
        )
    finally:
        db.close()


def _eval_generalist_life_graph_no_vc(tmp: Path) -> EvalCase:
    from odysseus.kernel.life_graph import LifeGraph
    from odysseus.kernel.prefetch import SpeculativePrefetcher
    db = UnifiedDB(tmp / "gen_lg.db")
    try:
        journal = Journal(tmp / "gen_lg.jsonl", echo=False)
        lg = LifeGraph(db, "eval", journal)
        lg.upsert_contact({
            "name": "Elena Morris",
            "email": "elena@studio.example",
            "organization": "Studio One",
            "city": "Tokyo",
            "relation": "friend",
            "importance_score": 85,
        })
        events = [{"summary": "Flight SFO -> HND", "start": {"dateTime": "2026-12-27T09:00:00"}, "end": {"dateTime": "2026-12-27T13:00:00"}}]
        apps = _FakeApps(events=events)
        pre = SpeculativePrefetcher(db, "eval", life_graph=lg, founder_graph=None)
        pr = asyncio.run(pre.prefetch("Check my note from Elena Morris", timeout_ms=1000.0))
        twin = ShadowTwinEngine(db, "eval", journal, apps=apps, founder_graph=None, life_graph=lg, cooldown_s=0.0)
        st = asyncio.run(twin.process_messages([
            {"messageId": "g1", "threadId": "gt1", "sender": "Elena Morris <elena@studio.example>", "subject": "Catch up", "messageText": "Would love to say hello when you land."}
        ]))
        cf = CounterfactualSpatialEngine(db, "eval", journal, founder_graph=None, life_graph=lg, apps=apps)
        tr = asyncio.run(cf.travel_serendipity_scan(events=events))
        ok = "Elena Morris" in pr.block and st["staged"] == 1 and len(tr["matches"]) == 1
        return EvalCase("e2e_generalist_life_graph_no_vc", ok, f"prefetch={'Elena' in pr.block} shadow={st['staged']} travel={len(tr['matches'])}")
    finally:
        db.close()


def _eval_task_graph_escalation(tmp: Path) -> EvalCase:
    from odysseus.kernel.task_graph import TaskGraphEngine
    from odysseus.kernel.verifier import PostConditionVerifier
    db = UnifiedDB(tmp / "tg.db")
    try:
        journal = Journal(tmp / "tg.jsonl", echo=False)
        tg = TaskGraphEngine(db, "eval", journal, verifier=PostConditionVerifier())
        plan = tg.create_plan("Errand", "Verify DAG escalation", [
            {"node_id": "a", "title": "Fetch quote", "tool_name": "web_search", "expected_postcondition": "json_key:total"},
            {"node_id": "b", "title": "Summarize", "depends_on": ["a"], "expected_postcondition": "non_empty"},
        ])
        runs = {"a": 0, "b": 0}

        async def _exec(node: dict[str, Any]) -> dict[str, Any]:
            nid = node["node_id"]
            runs[nid] += 1
            if nid == "a" and node["strategy_tier"] == "api":
                return {"content": "timeout", "is_error": True}
            return {"content": '{"total": 99}' if nid == "a" else "Summary ready"}

        res = asyncio.run(tg.resume_graph(plan["graph_id"], _exec))
        ok = res["graph_status"] == "done" and runs["a"] == 3 and runs["b"] == 1
        return EvalCase("e2e_verified_dag_task_graph_escalation", ok, f"status={res['graph_status']} runs={runs}")
    finally:
        db.close()


def _eval_browser_vision_and_diff(tmp: Path) -> EvalCase:
    import io
    from PIL import Image
    from odysseus.kernel.browser_engine import NativeBrowserEngine, PageSnapshot, compute_visual_diff, parse_vision_coords

    def _mk_png(rgb: tuple[int, int, int]) -> bytes:
        b = io.BytesIO()
        Image.new("RGB", (32, 32), rgb).save(b, format="PNG")
        return b.getvalue()

    p0, p1 = _mk_png((10, 20, 30)), _mk_png((200, 210, 220))
    same = compute_visual_diff(p0, p0)
    diff = compute_visual_diff(p0, p1)
    coords = parse_vision_coords('{"x": 512, "y": 300}')

    class _Drv:
        def __init__(self) -> None:
            self.clicked = False

        async def open_page(self, _s: str, _p: Path, url: str) -> PageSnapshot:
            return PageSnapshot(url=url, title="T", screenshot_png=p0)

        async def snapshot(self, _s: str, with_screenshot: bool = False) -> PageSnapshot:
            return PageSnapshot(url="https://x.example", title="T", screenshot_png=(p1 if self.clicked else p0) if with_screenshot else b"")

        async def click_coords(self, _s: str, _x: float, _y: float) -> PageSnapshot:
            self.clicked = True
            return PageSnapshot(url="https://x.example/2", title="T2", screenshot_png=p1)

        async def close_page(self, _s: str) -> None:
            pass

        async def close_all(self) -> None:
            pass

    async def _v(_png: bytes, _pr: str) -> str:
        return '{"x": 200, "y": 150}'

    eng = NativeBrowserEngine(tmp / "bp", Journal(tmp / "bp.jsonl", echo=False), driver=_Drv(), vision_fn=_v)
    asyncio.run(eng.open("https://x.example"))
    sid = next(iter(eng._active.keys()))
    bad = asyncio.run(eng.vision_act(sid, "Pay Now"))
    good = asyncio.run(eng.vision_act(sid, "Map marker"))
    reg = CapabilityRegistry()
    eng.register_into(reg)
    sp = reg.get("web_session_vision_act")
    ok = (
        not same["changed"]
        and diff["changed"]
        and coords == (512.0, 300.0)
        and bool(bad.get("is_error"))
        and (not good.get("is_error"))
        and sp is not None and sp.risk == REACH and sp.floor is True and sp.never_cover is True
    )
    return EvalCase("e2e_browser_vision_grounding_and_diff", ok, f"diff={diff['diff_ratio']} pay_refused={bool(bad.get('is_error'))}")


def _eval_cross_doc_auditor(tmp: Path) -> EvalCase:
    from odysseus.kernel.doc_audit import CrossDocAuditor
    db = UnifiedDB(tmp / "aud.db")
    try:
        aud = CrossDocAuditor(db, "eval", Journal(tmp / "aud.jsonl", echo=False))
        rep = aud.audit("Check", documents=[
            {"name": "Deck.pdf", "text": "ARR: $2.4M\nRent: $5,000\nRenewal Date: 2027-01-10"},
            {"name": "Model.csv", "text": "ARR: $1,650,000\nRent: $5,000\nRenewal Date: 2027-02-01"},
        ])
        ck = {c["metric"] for c in rep["contradictions"]}
        ok = "arr" in ck and "renewal_date" in ck and any(c["metric"] == "rent" for c in rep["corroborated"])
        return EvalCase("e2e_cross_doc_contradiction_auditor", ok, f"contradictions={sorted(ck)} trust={rep['trust_score']}")
    finally:
        db.close()


def _eval_generalist_microapps_4pack(tmp: Path) -> EvalCase:
    shelf = Shelf(tmp / "m4")
    eng = LivingMicroAppEngine(Journal(tmp / "m4.jsonl", echo=False), shelf=shelf)
    evil = "</script><img src=x onerror=alert(1)>"
    res = [
        asyncio.run(eng.build("comparison_matrix", "Compare", {"options": [{"name": evil, "scores": {"cost": 8}}]}, publish_to_canvas=False)),
        asyncio.run(eng.build("trip_budget_planner", "Trip", {"budget_cap": 2500}, publish_to_canvas=False)),
        asyncio.run(eng.build("expense_visualizer", "Spend", {"items": [{"name": "Cloud", "category": "Tech", "monthly": 20}]}, publish_to_canvas=False)),
        asyncio.run(eng.build("document_audit_board", "Audit", {"trust_score": 60, "contradictions": [], "corroborated": [], "single_source": []}, publish_to_canvas=False)),
    ]
    ok = all(r["file_id"] and read_html(r["html"])[2] == 0 for r in res) and "</script><img" not in res[0]["html"]
    return EvalCase("e2e_generalist_living_microapps_4pack", ok, f"count={len(res)} all_csp_clean={ok}")


def _eval_verifiable_receipts(tmp: Path) -> EvalCase:
    from odysseus.kernel.receipts import ExecutionReceiptLedger
    db = UnifiedDB(tmp / "rcpt_eval.db")
    try:
        j = Journal(tmp / "rcpt_eval.jsonl", echo=False)
        led = ExecutionReceiptLedger(db, "eval", j, key_file=tmp / "rcpt.key")
        r1 = led.record("mail_draft", {"to": "a@example.com"}, "ok sk-ant-api03-SECRET1234567890abcdef", action_summary="Drafted mail")
        led.record("calendar_create", {"title": "Sync"}, "Created event")
        chain_ok = led.verify_chain()["ok"]
        redacted = "SECRET1234567890abcdef" not in r1["action_summary"]
        with db._lock:
            db._conn.execute("UPDATE execution_receipts SET action_summary = 'TAMPERED' WHERE receipt_id = ?", (r1["receipt_id"],))
            db._conn.commit()
        tamper_caught = not led.verify_chain()["ok"]
        ok = chain_ok and redacted and tamper_caught
        return EvalCase("e2e_verifiable_execution_receipts_chain_and_tamper", ok, f"chain_ok={chain_ok} redacted={redacted} tamper_caught={tamper_caught}")
    finally:
        db.close()


def _eval_realtime_voice_and_barge_in(tmp: Path) -> EvalCase:
    from odysseus.kernel.realtime_voice import MAX_AUDIO_BYTES, RealtimeVoiceBroker, split_spoken_sentences
    j = Journal(tmp / "rtv_eval.jsonl", echo=False)
    vb = RealtimeVoiceBroker(j, gemini_api_key="gm-raw-secret-123", signing_secret="eval-sign")

    async def _run() -> tuple[bool, bool, bool, bool]:
        s = await vb.create_session(preferred_provider="gemini")
        no_leak = "gm-raw-secret-123" not in str(s)
        t = asyncio.create_task(asyncio.sleep(10))
        vb.bind_turn_task(s["voice_sid"], t)
        bi = vb.handle_barge_in(s["voice_sid"])
        await asyncio.sleep(0)
        barge_ok = bool(bi["cancelled_task"]) and t.cancelled()
        big_ok, _ = await vb.transcribe_audio_chunk(b"a" * (MAX_AUDIO_BYTES + 1))
        chunks = split_spoken_sentences("Hello! Visit https://example.com.\n```py\nx=1\n```\nReady.")
        chunk_ok = len(chunks) >= 2 and all("http" not in c and "```" not in c for c in chunks)
        return no_leak, barge_ok, (not big_ok), chunk_ok

    no_leak, barge_ok, size_guard, chunk_ok = asyncio.run(_run())
    ok = no_leak and barge_ok and size_guard and chunk_ok
    return EvalCase("e2e_realtime_voice_and_barge_in_safety", ok, f"no_leak={no_leak} barge_ok={barge_ok} size_guard={size_guard}")


def _eval_hotkey_copilot_taint(tmp: Path) -> EvalCase:
    from odysseus.companion import CompanionBridge, build_hotkey_payload
    j = Journal(tmp / "hk_eval.jsonl", echo=False)
    taint = Taint()
    cb = CompanionBridge("tok", j, taint=taint)
    pkt = build_hotkey_payload("Explain", include_clipboard=False, include_screenshot=False, device="laptop")
    res = asyncio.run(cb.handle_hotkey_invoke("laptop", {**pkt, "context": {"frontmost_app": "Editor", "window_title": "notes.md", "clipboard": "untrusted text"}}))
    ok = bool(res.get("ok")) and any("desktop hotkey context" in s for s in taint.sources)
    return EvalCase("e2e_hotkey_desktop_copilot_and_taint_isolation", ok, f"ok={res.get('ok')} tainted={ok}")


def _eval_web_watchers(tmp: Path) -> EvalCase:
    from odysseus.kernel.web_watchers import StructuredWebWatcherEngine
    from odysseus.net_safety import URLSafetyError
    db = UnifiedDB(tmp / "ww_eval.db")
    try:
        j = Journal(tmp / "ww_eval.jsonl", echo=False)
        state = {"html": "<html><body>Price $600</body></html>"}
        async def _fetch(_u: str) -> tuple[int, str]:
            return 200, state["html"]
        ww = StructuredWebWatcherEngine(db, "eval", j, fetcher=_fetch)
        ssrf_blocked = False
        try:
            ww.create_watch("Bad", "http://169.254.169.254/latest/meta-data/", "changed")
        except URLSafetyError:
            ssrf_blocked = True
        w = ww.create_watch("Flight", "https://travel.example/flight", "price_below:500")
        r1 = asyncio.run(ww.check_watch(w["watch_id"]))
        state["html"] = "<html><body>Price $440</body></html>"
        r2 = asyncio.run(ww.check_watch(w["watch_id"]))
        r3 = asyncio.run(ww.check_watch(w["watch_id"]))
        ok = ssrf_blocked and (not r1["alerted"]) and r2["alerted"] and (not r3["alerted"])
        return EvalCase("e2e_structured_web_watchers_ssrf_and_trigger", ok, f"ssrf_blocked={ssrf_blocked} alerted={r2['alerted']} dedup={not r3['alerted']}")
    finally:
        db.close()


def _eval_teach_task(tmp: Path) -> EvalCase:
    from odysseus.kernel.teach_task import TeachTaskRecorder
    db = UnifiedDB(tmp / "tt_eval.db")
    try:
        j = Journal(tmp / "tt_eval.jsonl", echo=False)
        ts = Toolsmith(tmp / "tt_tools", j)
        evo = EvolutionEngine(db, "eval", j, regression_runner=lambda: (True, "ok"))
        comp = SkillCompiler(db, "eval", j, toolsmith=ts, evolution=evo)
        rec = TeachTaskRecorder(db, "eval", j, skill_compiler=comp)
        demo = rec.start_demo("Demo Flow", steps=[
            {"kind": "type", "field": "password", "target": "Pwd", "value": "TOP_SECRET"},
            {"kind": "goto", "url": "https://app.example/{{city}}"},
            {"kind": "click", "target": "Pay Now"},
        ])
        scrubbed = "TOP_SECRET" not in str(demo)
        res = asyncio.run(rec.compile_demo(demo["demo_id"], sample_args={"city": "Tokyo"}))
        ok = scrubbed and res["status"] == "compiled" and res["ast_clean"] and res["human_handoff_steps"] == [3] and ts.get("demo_flow") is None
        return EvalCase("e2e_teach_a_task_demo_to_compiled_skill", ok, f"scrubbed={scrubbed} status={res['status']} handoff={res['human_handoff_steps']}")
    finally:
        db.close()


def run_all() -> list[EvalCase]:
    with tempfile.TemporaryDirectory(prefix="ody_frontier_eval_", ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        return [
            _eval_turn1_routing(),
            _eval_shadow_twin(tmp),
            _eval_skill_compiler(tmp),
            _eval_debate(tmp),
            _eval_microapps(tmp),
            _eval_capture(tmp),
            _eval_counterfactual(tmp),
            _eval_a2a(tmp),
            _eval_proactive_hooks(tmp),
            _eval_generalist_life_graph_no_vc(tmp),
            _eval_task_graph_escalation(tmp),
            _eval_browser_vision_and_diff(tmp),
            _eval_cross_doc_auditor(tmp),
            _eval_generalist_microapps_4pack(tmp),
            _eval_verifiable_receipts(tmp),
            _eval_realtime_voice_and_barge_in(tmp),
            _eval_hotkey_copilot_taint(tmp),
            _eval_web_watchers(tmp),
            _eval_teach_task(tmp),
        ]


def main() -> int:
    results = run_all()
    passed = sum(1 for r in results if r.passed)
    print(f"Frontier Eval: {passed}/{len(results)} passed")
    for r in results:
        tag = "PASS" if r.passed else "FAIL"
        print(f"  [{tag}] {r.name}: {r.detail}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
