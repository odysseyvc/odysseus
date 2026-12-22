"""Cross-tenant isolation & multi-user beta readiness suite.

Verifies that all 7 stateful Generalist Kernel engines sharing a single
`UnifiedDB` strictly isolate Tenant A and Tenant B, and verifies all
`SaaSControlPlane` beta controls (resource quotas, token rotation,
suspend/reactivate lifecycle, and secret-free isolation audit snapshots).
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.doc_audit import CrossDocAuditor
from odysseus.kernel.life_graph import LifeGraph
from odysseus.kernel.receipts import ExecutionReceiptLedger
from odysseus.kernel.saas import PLANS, QuotaExceededError, SaaSControlPlane
from odysseus.kernel.shadow_twin import ShadowTwinEngine
from odysseus.kernel.task_graph import TaskGraphEngine
from odysseus.kernel.teach_task import TeachTaskRecorder
from odysseus.kernel.web_watchers import StructuredWebWatcherEngine


class _FakeApps:
    def __init__(self) -> None:
        self.drafts: list[dict] = []

    async def draft_for_code(self, *, to: str, subject: str, body: str, thread_id: str = "", **kwargs) -> dict:
        rec = {"id": f"dr_{len(self.drafts) + 1}", "to": to, "subject": subject, "body": body, "thread_id": thread_id}
        self.drafts.append(rec)
        return {"ok": True, "draft_id": rec["id"]}


def _make_db(tmp_path: Path) -> tuple[UnifiedDB, Journal]:
    db = UnifiedDB(tmp_path / "shared.db")
    journal = Journal(tmp_path / "journal.jsonl")
    return db, journal


def test_cross_tenant_isolation_all_seven_engines(tmp_path: Path) -> None:
    db, journal = _make_db(tmp_path)
    now = lambda: datetime(2026, 12, 22, 10, 0, 0)
    a, b = "tenant_alpha", "tenant_beta"

    # 1. LifeGraph
    lg_a = LifeGraph(db, a, journal, now=now)
    lg_b = LifeGraph(db, b, journal, now=now)
    ent_a = lg_a.upsert_contact({"name": "Elena Vance", "email": "elena@alpha.example", "city": "Tokyo", "organization": "Alpha Lab"})
    ent_b = lg_b.upsert_contact({"name": "Marcus Chen", "email": "marcus@beta.example", "city": "Berlin", "organization": "Beta Corp"})
    id_a = ent_a["entity_id"] if "entity_id" in ent_a else ent_a["id"]
    id_b = ent_b["entity_id"] if "entity_id" in ent_b else ent_b["id"]
    lg_a.assert_fact(id_a, "role", "CTO", source="chat")
    assert all("Elena" not in r.get("canonical_name", "") for r in lg_b.recall("Elena"))
    assert all("Marcus" not in r.get("canonical_name", "") for r in lg_a.recall("Marcus"))
    assert lg_b.history(id_a) is None
    with pytest.raises(ValueError):
        lg_b.merge_entities(id_b, id_a)

    # 2. TaskGraphEngine
    tg_a = TaskGraphEngine(db, a, journal, now=now)
    tg_b = TaskGraphEngine(db, b, journal, now=now)
    g_a = tg_a.create_plan(
        "Alpha Trip",
        "Book Tokyo flights",
        [{"node_id": "n1", "title": "Search flights"}, {"node_id": "n2", "title": "Compare prices", "depends_on": ["n1"]}],
    )
    tg_b.create_plan("Beta Audit", "Check Q4 invoice", [{"node_id": "b1", "title": "Read invoice"}])
    gid_a = g_a["graph_id"]
    assert tg_b.get_graph(gid_a) is None
    assert all(g["graph_id"] != gid_a for g in tg_b.list_graphs())
    assert tg_b.ready_nodes(gid_a) == []
    with pytest.raises((KeyError, ValueError)):
        tg_b.record_node_outcome(gid_a, "n1", {"ok": True})

    # 3. CrossDocAuditor
    da_a = CrossDocAuditor(db, a, journal, now=now)
    da_b = CrossDocAuditor(db, b, journal, now=now)
    da_a.audit(
        "Alpha Lease",
        documents=[
            {"name": "draft1.txt", "text": "Monthly rent: $4,000\nSecurity deposit: $8,000"},
            {"name": "draft2.txt", "text": "Monthly rent: $4,500\nSecurity deposit: $8,000"},
        ],
    )
    da_b.audit(
        "Beta Quote",
        documents=[
            {"name": "q1.txt", "text": "Total amount: $1,200"},
            {"name": "q2.txt", "text": "Total amount: $1,200"},
        ],
    )
    assert [r["title"] for r in da_a.recent_audits()] == ["Alpha Lease"]
    assert [r["title"] for r in da_b.recent_audits()] == ["Beta Quote"]

    # 4. ExecutionReceiptLedger (independent genesis seq=1 chains per tenant)
    rc_a = ExecutionReceiptLedger(db, a, journal, key_file=tmp_path / "rc_a.key", now=now)
    rc_b = ExecutionReceiptLedger(db, b, journal, key_file=tmp_path / "rc_b.key", now=now)
    r_a1 = rc_a.record("mail_draft", {"to": "a@alpha.example"}, "drafted", status="ok", action_summary="Alpha draft")
    r_b1 = rc_b.record("sheet_append", {"tab": "Log"}, "appended", status="ok", action_summary="Beta row")
    assert r_a1["seq"] == 1 and r_a1["prev_hash"] == "GENESIS"
    assert r_b1["seq"] == 1 and r_b1["prev_hash"] == "GENESIS"
    assert [r["receipt_id"] for r in rc_a.list_receipts()] == [r_a1["receipt_id"]]
    assert [r["receipt_id"] for r in rc_b.list_receipts()] == [r_b1["receipt_id"]]
    assert rc_b.verify_receipt(r_a1["receipt_id"])["ok"] is False
    assert rc_a.verify_chain()["ok"] is True
    assert rc_b.verify_chain()["ok"] is True
    bundle_b = rc_b.export_proof_bundle()
    assert all(r["tenant_id"] == b for r in bundle_b["receipts"])

    # 5. StructuredWebWatcherEngine
    async def _fake_fetch(_url: str) -> tuple[int, str]:
        return 200, "<html><body>Airfare $599 available</body></html>"

    ww_a = StructuredWebWatcherEngine(db, a, journal, fetcher=_fake_fetch, now=now)
    ww_b = StructuredWebWatcherEngine(db, b, journal, fetcher=_fake_fetch, now=now)
    wa = ww_a.create_watch("Tokyo Fare", "https://example.com/tokyo", "price_below:650")
    ww_b.create_watch("Berlin Fare", "https://example.com/berlin", "price_below:300")
    assert [w["title"] for w in ww_a.list_watches()] == ["Tokyo Fare"]
    assert [w["title"] for w in ww_b.list_watches()] == ["Berlin Fare"]
    assert ww_b.get_watch(wa["watch_id"]) is None
    with pytest.raises(KeyError):
        ww_b.manage_watch(wa["watch_id"], "delete")
    assert asyncio.run(ww_b.check_watch(wa["watch_id"])).get("ok") is False
    assert ww_a.get_watch(wa["watch_id"]) is not None

    # 6. TeachTaskRecorder
    tt_a = TeachTaskRecorder(db, a, journal, now=now)
    tt_b = TeachTaskRecorder(db, b, journal, now=now)
    da = tt_a.start_demo("Alpha Export", "Export monthly report", steps=[{"kind": "click", "target": "Export CSV"}])
    tt_b.start_demo("Beta Import", "Import invoices", steps=[{"kind": "click", "target": "Upload"}])
    assert [d["name"] for d in tt_a.list_demos()] == ["Alpha Export"]
    assert [d["name"] for d in tt_b.list_demos()] == ["Beta Import"]
    assert tt_b.get_demo(da["demo_id"]) is None
    with pytest.raises(KeyError):
        tt_b.append_step(da["demo_id"], {"kind": "click", "target": "Delete"})
    with pytest.raises(KeyError):
        asyncio.run(tt_b.compile_demo(da["demo_id"]))

    # 7. ShadowTwinEngine
    st_a = ShadowTwinEngine(db, a, journal, apps=_FakeApps(), now=now)
    st_b = ShadowTwinEngine(db, b, journal, apps=_FakeApps(), now=now)
    asyncio.run(
        st_a.process_messages(
            [
                {
                    "id": "m_a1",
                    "threadId": "thr_shared_123",
                    "from": "Founder A <fa@startup-a.example>",
                    "subject": "Raising our pre-seed round — pitch deck",
                    "body": "Hi, we are raising our pre-seed round and attached our deck.",
                }
            ],
            account="alpha@example.com",
        )
    )
    asyncio.run(
        st_b.process_messages(
            [
                {
                    "id": "m_b1",
                    "threadId": "thr_shared_123",
                    "from": "Founder B <fb@startup-b.example>",
                    "subject": "Quick call next week?",
                    "body": "Are you free this week for a 30 min call to discuss scheduling?",
                }
            ],
            account="beta@example.com",
        )
    )
    drafts_a = st_a.list_drafts()
    drafts_b = st_b.list_drafts()
    assert len(drafts_a) == 1 and drafts_a[0]["sender_email"] == "fa@startup-a.example"
    assert len(drafts_b) == 1 and drafts_b[0]["sender_email"] == "fb@startup-b.example"
    assert st_b.dismiss_draft(drafts_a[0]["id"]) is False
    assert st_a.list_drafts()[0]["status"] == "staged"


def test_saas_beta_quotas_lifecycle_rotation_and_audit(tmp_path: Path) -> None:
    db, journal = _make_db(tmp_path)
    now = lambda: datetime(2026, 12, 22, 11, 0, 0)

    # Confirm additive plan quotas exist on every plan
    for plan_name in ("free", "pro", "executive", "byok"):
        for key in ("max_watchers", "max_taught_demos", "max_task_graphs"):
            assert key in PLANS[plan_name] and PLANS[plan_name][key] > 0

    # Selfhost mode never blocks resource quotas
    sh = SaaSControlPlane(db, journal, mode="selfhost", now=now)
    assert sh.check_resource_quota("anyone", "watchers", 9999)["allowed"] is True

    # Managed mode enforces plan limits, token rotation, suspend/reactivate, and secret-free snapshots
    cp = SaaSControlPlane(db, journal, mode="managed", pooled_keys={"anthropic": "sk-pool-secret"}, now=now)
    t_free = cp.signup("alice@example.com", display_name="Alice", plan="free")
    tid = t_free["tenant_id"]
    old_tok = t_free["access_token"]
    raw_byok = "sk-ant-api03-SUPER-SECRET-BYOK-VALUE"

    # Resource quotas
    assert cp.check_resource_quota(tid, "watchers", 4)["remaining"] == 1
    with pytest.raises(QuotaExceededError):
        cp.check_resource_quota(tid, "watchers", 5)
    with pytest.raises(QuotaExceededError):
        cp.check_resource_quota(tid, "taught_demos", 5)
    with pytest.raises(QuotaExceededError):
        cp.check_resource_quota(tid, "task_graphs", 10)
    with pytest.raises(ValueError):
        cp.check_resource_quota(tid, "unknown_resource", 0)

    # BYOK elevates limits and stays strictly hidden from audit snapshot
    cp.set_byok_key(tid, raw_byok)
    assert cp.check_resource_quota(tid, "watchers", 50)["limit"] == PLANS["byok"]["max_watchers"]

    # Populate a couple of tenant-scoped records across engines
    LifeGraph(db, tid, journal, now=now).upsert_contact({"name": "Bob", "email": "bob@example.com"})
    ExecutionReceiptLedger(db, tid, journal, key_file=tmp_path / "rc_alice.key", now=now).record(
        "note_save", {"k": "v"}, "saved", status="ok", action_summary="Saved note"
    )
    snap = cp.audit_isolation_snapshot(tid)
    assert snap["found"] is True
    assert snap["active"] is True
    assert snap["has_byok"] is True
    assert snap["counts"]["life_entities"] == 1
    assert snap["counts"]["execution_receipts"] == 1
    assert snap["limits"]["max_watchers"] == PLANS["byok"]["max_watchers"]
    serialized = json.dumps(snap)
    assert raw_byok not in serialized
    assert "token_hash" not in serialized
    assert old_tok not in serialized
    assert "sk-pool-secret" not in serialized

    # Missing tenant snapshot
    assert cp.audit_isolation_snapshot("ten_missing")["found"] is False

    # Token rotation immediately invalidates old token
    assert cp.authenticate_token(old_tok) is not None
    rot = cp.rotate_token(tid)
    new_tok = rot["access_token"]
    assert new_tok != old_tok
    assert cp.authenticate_token(old_tok) is None
    assert cp.authenticate_token(new_tok)["tenant_id"] == tid
    # Stored strictly as SHA-256 hash
    with db._lock:
        row = db._conn.execute("SELECT token_hash FROM saas_tenants WHERE tenant_id = ?", (tid,)).fetchone()
    assert row["token_hash"] != new_tok and len(row["token_hash"]) == 64

    # Suspend fails closed across auth, turn authorization, key resolution, and resource quotas
    susp = cp.suspend_tenant(tid, reason="beta abuse check")
    assert susp["active"] == 0
    assert cp.authenticate_token(new_tok) is None
    with pytest.raises(QuotaExceededError):
        cp.authorize_request(tid)
    with pytest.raises(QuotaExceededError):
        cp.resolve_provider_key(tid)
    with pytest.raises(QuotaExceededError):
        cp.check_resource_quota(tid, "watchers", 0)

    # Reactivate restores access cleanly
    react = cp.reactivate_tenant(tid)
    assert react["active"] == 1
    assert cp.authenticate_token(new_tok)["tenant_id"] == tid
    assert cp.authorize_request(tid)["allowed"] is True
    assert cp.check_resource_quota(tid, "watchers", 0)["allowed"] is True

    # Unknown tenant errors
    with pytest.raises(KeyError):
        cp.suspend_tenant("ten_missing")
    with pytest.raises(KeyError):
        cp.reactivate_tenant("ten_missing")
    with pytest.raises(KeyError):
        cp.rotate_token("ten_missing")
