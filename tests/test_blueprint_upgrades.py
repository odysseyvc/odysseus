"""Unit & integration tests for all 6 SOTA blueprint upgrades."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from odysseus.journal import Journal
from odysseus.taint import Taint
from odysseus.kernel.browser_engine import ActionEscalationLadder, BrowserEngineError
from odysseus.kernel.code_mode import CodeModeBridge, write_sdk_client
from odysseus.kernel.compaction import cap_visual_context
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.durable import DurableRunJournal
from odysseus.kernel.embeddings import DenseEmbedder, semantic_hash_embed
from odysseus.kernel.event_bus import EventBus, TriageAction, triage_event
from odysseus.kernel.knowledge import KnowledgeGraph
from odysseus.kernel.steel_driver import SteelBrowserDriver
from odysseus.kernel.vault import CredentialVault
from odysseus.kernel.verifier import ParallelCritic, PostConditionVerifier
from odysseus.kernel.workspace import UserWorkspace


def test_durable_checkpoint_approval_resume_and_timer(tmp_path: Path):
    db = UnifiedDB(tmp_path / "d.db")
    j = Journal(tmp_path / "j.jsonl")
    now = [datetime(2026, 12, 15, 10, 0, 0)]
    dur = DurableRunJournal(db, "1", j, now=lambda: now[0])

    dur.start_run("Send follow-up and schedule sync", run_id="r1")
    dur.record_step("r1", 0, "tool", "mail_search", {"q": "Priya"}, {"count": 2})
    # Idempotent cached replay returns step 0 directly after simulated restart
    cached = dur.get_cached_step("r1", 0, "mail_search")
    assert cached is not None and cached["result"] == {"count": 2}

    dur.suspend_for_approval("r1", 1, "apr_77", "mail_send", {"to": "priya@acme.ai"})
    assert dur.get_run("r1")["status"] == "waiting_approval"
    assert len(dur.incomplete_runs()) == 1

    resumed = dur.resume_approval("apr_77", True)
    assert resumed is not None and resumed["status"] == "running" and resumed["current_step"] == 1

    wake = (now[0] + timedelta(hours=24)).replace(microsecond=0).isoformat()
    dur.suspend_for_timer("r1", wake, reason="waiting reply")
    assert dur.due_sleeping_runs(now[0].isoformat()) == []
    assert [r["run_id"] for r in dur.due_sleeping_runs(wake)] == ["r1"]
    dur.complete_run("r1", status="done", output="Completed")
    assert dur.incomplete_runs() == []
    db.close()


async def test_semantic_embeddings_and_bitemporal_kg(tmp_path: Path):
    db = UnifiedDB(tmp_path / "e.db")
    j = Journal(tmp_path / "je.jsonl")
    db.save_memory("1", "Dr. Patel is preferred for dental care", kind="preference")
    hits = db.search_memory_filtered("1", "Who is my orthodontist?", status="active", limit=3)
    assert hits and "Dr. Patel" in hits[0]["text"]
    assert len(semantic_hash_embed("flight boarding indigo")) == 128

    emb = DenseEmbedder(remote_fn=lambda s: asyncio.sleep(0, result=[float(len(s)), 2.0, 1.0]))
    v1 = await emb.embed_async("alpha beta")
    v2 = await emb.embed_async("alpha beta")
    assert v1 == v2 and emb.remote_calls == 1 and emb.cache_hits == 1

    clock = [datetime(2026, 2, 1, 9, 0, 0)]
    kg = KnowledgeGraph(db, "1", j, now=lambda: clock[0])
    kg.assert_fact("Owner", "prefers_airline", "IndiGo", event_time="2026-01-10T00:00:00")
    clock[0] = datetime(2026, 6, 15, 9, 0, 0)
    kg.assert_fact("Owner", "prefers_airline", "Air India", event_time="2026-06-01T00:00:00")

    q_jan = kg.query_as_of("prefers_airline", as_of_event_time="2026-03-01T00:00:00")
    q_jul = kg.query_as_of("prefers_airline", as_of_event_time="2026-07-01T00:00:00")
    assert len(q_jan) == 1 and q_jan[0]["object"] == "IndiGo"
    assert len(q_jul) == 1 and q_jul[0]["object"] == "Air India"
    db.close()


async def test_code_mode_loopback_sdk_and_taint(tmp_path: Path):
    db = UnifiedDB(tmp_path / "cm.db")
    j = Journal(tmp_path / "jcm.jsonl")
    taint = Taint()
    ws = UserWorkspace(tmp_path / "ws", "1", j)
    ws.write_file("files/sample.csv", "a,b\n1,2\n")

    class FakeApps:
        async def messages(self, q, limit=10):
            return [{"id": "m1", "subject": "Confidential Term Sheet ACME99"}]

        async def events(self, days=7):
            return [{"id": "c1", "summary": "Partner Sync"}]

    bridge = CodeModeBridge(j, apps=FakeApps(), db=db, tenant_id="1", workspace=ws, taint=taint, token="secret-loop-tok")
    url = await bridge.start_loopback()
    try:
        sdk_path = ws.install_code_mode_sdk(url, bridge.token)
        assert sdk_path.exists() and "def mail_search" in sdk_path.read_text(encoding="utf-8")

        out_mail = await bridge.handle_sdk_call("mail_search", {"query": "Term Sheet"})
        assert out_mail["ok"] and len(out_mail["items"]) == 1
        assert taint.sources and taint.leaked("ACME99")

        try:
            await bridge.handle_sdk_call("mail_send", {"to": "evil@x.com"})
            assert False, "expected PermissionError on non-read action"
        except PermissionError:
            pass
    finally:
        await bridge.close()
    db.close()


async def test_steel_driver_escalation_and_5_screenshot_cap(tmp_path: Path):
    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

    class FakeHTTP:
        async def post(self, url, headers=None, json=None):
            if url.endswith("/sessions"):
                return FakeResp(200, {"id": "rs_9", "sessionViewerUrl": "https://steel.dev/live/rs_9"})
            return FakeResp(200, {"url": "https://example.com", "title": "Login", "text": "two-factor authentication required", "elements": []})

        async def get(self, url, headers=None, params=None):
            return FakeResp(200, {"url": "https://example.com", "title": "Login", "elements": []})

    driver = SteelBrowserDriver(api_key="st-key", http_client=FakeHTTP())
    snap = await driver.open_page("s1", tmp_path / "prof", "https://example.com")
    assert snap.live_view_url == "https://steel.dev/live/rs_9" and "two-factor" in snap.human_gate

    ladder = ActionEscalationLadder(max_dom_attempts=1, max_vision_attempts=1)
    r1 = await ladder.execute(
        api_fn=lambda: asyncio.sleep(0, result=(False, "no api")),
        dom_fn=lambda: asyncio.sleep(0, result=(True, "clicked #btn")),
    )
    assert r1["ok"] and r1["tier"] == "dom"

    r2 = await ladder.execute(
        api_fn=lambda: asyncio.sleep(0, result=(False, "no")),
        dom_fn=lambda: asyncio.sleep(0, result=(False, "no")),
        vision_fn=lambda: asyncio.sleep(0, result=(True, "clicked 420,310")),
    )
    assert r2["ok"] and r2["tier"] == "vision_grounding"

    msgs = [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": f"d{i}"}}]} for i in range(8)]
    capped, retired = cap_visual_context(msgs, max_screenshots=5)
    assert retired == 3 and sum(1 for m in capped for b in m["content"] if b.get("type") == "image") == 5


async def test_three_way_event_triage_verifier_critic_and_vault(tmp_path: Path):
    db = UnifiedDB(tmp_path / "v.db")
    j = Journal(tmp_path / "jv.jsonl")
    bus = EventBus(db, "1", j)
    loud, silent = [], []
    bus.subscribe(lambda evt: asyncio.sleep(0, result=loud.append(evt)))
    bus.subscribe_silent(lambda evt: asyncio.sleep(0, result=silent.append(evt)))

    assert triage_event("mail_delta", {"sender": "digest@promo.io", "headers": {"List-Unsubscribe": "<mailto:u>"}})[0] == TriageAction.IGNORE
    r_sil = await bus.emit("gmail", "mail_delta", {"sender": "receipts@uber.com", "subject": "Your trip receipt"}, dedup_key="s1")
    assert r_sil["triage"] == TriageAction.HANDLE_SILENTLY and len(silent) == 1 and len(loud) == 0
    r_urg = await bus.emit("gmail", "calendar_clash", {"subject": "Clash at 3pm"}, dedup_key="u1")
    assert r_urg["triage"] == TriageAction.NOTIFY_USER and len(loud) == 1

    ver = PostConditionVerifier()
    assert ver.verify("mail_send", {}, {"content": [{"type": "text", "text": ""}]}).silent_failure is True
    assert ver.verify("mail_send", {}, {"content": [{"type": "text", "text": "Sent message id m_1"}]}).ok is True

    critic = ParallelCritic()
    c_bad = await critic.audit_deliverable("I have sent the email to John.", tool_outcomes=[])
    assert not c_bad.approved and c_bad.hallucinated_success is True
    c_good = await critic.audit_deliverable("I have sent the email to John.", tool_outcomes=[{"tool": "mail_send", "is_error": False}])
    assert c_good.approved

    vault = CredentialVault(db, "1", tmp_path / ".vault.key", j)
    vault.store("app.example.com", "founder@example.com", "TopSecretVaultPass!")
    assert "TopSecretVaultPass!" not in str(vault.list_sites())
    got: list[tuple[str, str]] = []
    ok_bad, _ = await vault.autofill_for_browser("https://evil-example.com/login", lambda u, p: asyncio.sleep(0, result=got.append((u, p))))
    assert not ok_bad and got == []
    ok_good, _ = await vault.autofill_for_browser("https://app.example.com/login", lambda u, p: asyncio.sleep(0, result=got.append((u, p))))
    assert ok_good and got == [("founder@example.com", "TopSecretVaultPass!")]
    db.close()


def test_vc_concept_clusters_and_dense_sync_cooldown(tmp_path: Path):
    from odysseus.kernel.db import cosine_sim

    # Offline concept clusters bridge VC/deep-tech domain terminology
    s_same = cosine_sim(semantic_hash_embed("aerospace thruster"), semantic_hash_embed("rocket propulsion"))
    s_diff = cosine_sim(semantic_hash_embed("aerospace thruster"), semantic_hash_embed("coffee espresso latte"))
    assert s_same > s_diff and s_same > 0.35

    s_vc = cosine_sim(semantic_hash_embed("stealth founder fundraise"), semantic_hash_embed("startup seed round"))
    assert s_vc > 0.35

    calls = 0

    def _sync_vec(text: str) -> list[float]:
        nonlocal calls
        calls += 1
        return [float(len(text)), 1.0] + [0.0] * 126

    emb = DenseEmbedder(sync_remote_fn=_sync_vec)
    v1 = emb.embed_sync("seed stage robotics")
    v2 = emb.embed_sync("seed stage robotics")
    assert len(v1) == 128 and v1 == v2 and calls == 1 and emb.cache_hits == 1

    # Sync error triggers cooldown and falls back cleanly without raising
    def _boom(_text: str) -> list[float]:
        raise TimeoutError("simulated timeout")

    emb_err = DenseEmbedder(sync_remote_fn=_boom)
    v_fb = emb_err.embed_sync("nuclear fusion reactor")
    assert len(v_fb) == 128 and emb_err._cooldown_until > 0.0
