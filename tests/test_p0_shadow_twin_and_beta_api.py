"""Regression tests for P0 live ShadowTwin account-ID fix and P1 Beta API/Quota wiring."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from odysseus.apps import Apps, _ACCOUNT
from odysseus.channels.web_app import WebAppChannel
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.saas import PLANS, QuotaExceededError, SaaSControlPlane
from odysseus.kernel.shadow_twin import ShadowTwinEngine
from odysseus.kernel.task_graph import TaskGraphEngine
from odysseus.kernel.teach_task import TeachTaskRecorder
from odysseus.kernel.web_watchers import StructuredWebWatcherEngine


class _FakeReq:
    def __init__(self, method: str, path: str, *, headers: dict[str, str] | None = None, body: Any = None, match_info: dict[str, str] | None = None):
        self.method = method
        self.path = path
        self.headers = headers or {}
        self.cookies: dict[str, str] = {}
        self.query: dict[str, str] = {}
        self.match_info = match_info or {}
        self._body = body

    async def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _MiniDoor:
    """Stub matching older product sprint tests (no `.under(...)` method)."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = {}

    def route(self, method: str, path: str, handler: Any):
        self.routes[(method, path)] = handler
        return lambda: self.routes.pop((method, path), None)


class _PrefixDoor(_MiniDoor):
    """Stub supporting `.under(...)` prefix routing like the real `Door`."""

    def __init__(self) -> None:
        super().__init__()
        self.prefixes: list[tuple[str, str, Any]] = []

    def under(self, method: str, prefix: str, handler: Any):
        entry = (method, prefix, handler)
        self.prefixes.append(entry)
        return lambda: self.prefixes.remove(entry) if entry in self.prefixes else None

    async def dispatch(self, req: _FakeReq) -> Any:
        exact = self.routes.get((req.method, req.path))
        if exact is not None:
            return await exact(req)
        for method, prefix, handler in self.prefixes:
            if method == req.method and req.path.startswith(prefix):
                res = await handler(req)
                if res is not None:
                    return res
        raise AssertionError(f"No route matched {req.method} {req.path}")


class _FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def accounts(self, kit: str) -> list[dict[str, str]]:
        return [
            {"id": "ca_personal_1", "alias": "alice@personal.example"},
            {"id": "ca_work_2", "alias": "alice@work.example"},
        ]

    def execute(self, slug: str, args: dict[str, Any], account: str = "") -> dict[str, Any]:
        self.calls.append((slug, dict(args), account))
        if slug == "GMAIL_CREATE_EMAIL_DRAFT":
            if account not in ("ca_personal_1", "ca_work_2"):
                raise RuntimeError(f'BadRequestError: 400 No account found matching "{account}"')
            return {"data": {"id": "draft_ok_1"}}
        return {"data": {"messages": []}}


class _FakeShadowApps:
    def __init__(self) -> None:
        self.draft_calls: list[dict[str, Any]] = []

    async def my_address(self) -> str:
        return "owner@work.example"

    async def messages_for_code(self, query: str, limit: int = 8, verbose: bool = False) -> list[dict[str, Any]]:
        acct = _ACCOUNT.get()
        if acct == "ca_work_2":
            return [
                {
                    "id": "m_work_1",
                    "threadId": "t_work_1",
                    "from": "Founder <founder@startup.example>",
                    "subject": "Raising our seed round - pitch deck",
                    "body": "Attached our deck for our seed round.",
                }
            ]
        return []

    async def for_each_account(self, kit: str, fn):
        for acct in (
            {"id": "ca_personal_1", "name": "owner@personal.example"},
            {"id": "ca_work_2", "name": "owner@work.example"},
        ):
            tok = _ACCOUNT.set(acct["id"])
            try:
                await fn(acct)
            finally:
                _ACCOUNT.reset(tok)

    async def draft_for_code(self, **kwargs) -> dict[str, Any]:
        self.draft_calls.append({"active_ctx": _ACCOUNT.get(), **kwargs})
        return {"ok": True}


def test_shadow_twin_scan_uses_account_id_and_preserves_label(tmp_path: Path) -> None:
    db = UnifiedDB(tmp_path / "st.db")
    journal = Journal(tmp_path / "j.jsonl")
    fake_apps = _FakeShadowApps()
    st = ShadowTwinEngine(db, "owner", journal, apps=fake_apps, now=lambda: datetime(2026, 12, 23, 9, 0, 0))

    res = asyncio.run(st.scan_inbox(limit=5, notify_owner=False))
    assert res["staged"] == 1
    assert len(fake_apps.draft_calls) == 1
    call = fake_apps.draft_calls[0]
    assert call["account"] == "ca_work_2"
    assert call["active_ctx"] == "ca_work_2"
    drafts = st.list_drafts(status="staged")
    assert len(drafts) == 1
    assert drafts[0]["account"] == "owner@work.example"


def test_apps_draft_for_code_resolves_display_email_and_preserves_ctx(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "j.jsonl")
    backend = _FakeBackend()
    apps = Apps(backend, journal, state_file=tmp_path / "idx.json")

    # Passing display email resolves to ca_work_2
    out = asyncio.run(
        apps.draft_for_code(
            "founder@startup.example",
            "Re: Deck",
            "Thanks for sharing, let's chat Thursday.",
            account="alice@work.example",
        )
    )
    assert out["ok"] is True
    assert out["account"] == "ca_work_2"
    assert backend.calls[-1][2] == "ca_work_2"

    # Unknown label inside an active _ACCOUNT context does NOT clobber the valid ID
    tok = _ACCOUNT.set("ca_personal_1")
    try:
        out2 = asyncio.run(
            apps.draft_for_code(
                "friend@example.com",
                "Catch up",
                "Are you free Friday?",
                account="unknown-label@example.com",
            )
        )
    finally:
        _ACCOUNT.reset(tok)
    assert out2["ok"] is True
    assert out2["account"] == "ca_personal_1"
    assert backend.calls[-1][2] == "ca_personal_1"


def test_engine_resource_quotas_managed_and_selfhost(tmp_path: Path) -> None:
    db = UnifiedDB(tmp_path / "q.db")
    journal = Journal(tmp_path / "j.jsonl")
    now = lambda: datetime(2026, 12, 23, 9, 0, 0)

    # Managed mode enforces plan caps on watchers, taught demos, and task graphs
    saas = SaaSControlPlane(db, journal, mode="managed", now=now)
    t = saas.signup("beta@example.com", display_name="Beta User", plan="free")
    tid = t["tenant_id"]

    ww = StructuredWebWatcherEngine(db, tid, journal, saas=saas, now=now)
    for i in range(PLANS["free"]["max_watchers"]):
        ww.create_watch(f"Watch {i}", f"https://example.com/item-{i}", "changed")
    with pytest.raises(QuotaExceededError):
        ww.create_watch("Overflow", "https://example.com/overflow", "changed")
    reg_ww = CapabilityRegistry()
    ww.register_into(reg_ww)
    ww_res = asyncio.run(reg_ww.get("web_watch_create").handler({"title": "Over", "url": "https://example.com/x", "condition_rule": "changed"}))
    assert ww_res.get("is_error") is True

    tt = TeachTaskRecorder(db, tid, journal, saas=saas, now=now)
    for i in range(PLANS["free"]["max_taught_demos"]):
        tt.start_demo(f"Demo {i}", steps=[{"kind": "click", "target": "Next"}])
    with pytest.raises(QuotaExceededError):
        tt.start_demo("Demo overflow", steps=[{"kind": "click", "target": "Next"}])
    reg_tt = CapabilityRegistry()
    tt.register_into(reg_tt)
    tt_res = asyncio.run(reg_tt.get("teach_task_record").handler({"name": "Over", "steps": [{"kind": "click", "target": "Go"}]}))
    assert tt_res.get("is_error") is True

    tg = TaskGraphEngine(db, tid, journal, saas=saas, now=now)
    for i in range(PLANS["free"]["max_task_graphs"]):
        tg.create_plan(f"Plan {i}", "goal", [{"node_id": "n1", "title": "Step 1"}])
    with pytest.raises(QuotaExceededError):
        tg.create_plan("Plan overflow", "goal", [{"node_id": "n1", "title": "Step 1"}])
    reg_tg = CapabilityRegistry()
    tg.register_into(reg_tg)
    tg_res = asyncio.run(reg_tg.get("task_plan_create").handler({"title": "Over", "nodes": [{"node_id": "n1", "title": "Step 1"}]}))
    assert tg_res.get("is_error") is True

    # Selfhost mode never blocks
    saas_sh = SaaSControlPlane(db, journal, mode="selfhost", now=now)
    ww_sh = StructuredWebWatcherEngine(db, "owner", journal, saas=saas_sh, now=now)
    for i in range(PLANS["free"]["max_watchers"] + 2):
        ww_sh.create_watch(f"SH {i}", f"https://example.com/sh-{i}", "changed")
    assert len(ww_sh.list_watches(limit=20)) == PLANS["free"]["max_watchers"] + 2


def test_beta_and_admin_http_routes_and_minidoor_compat(tmp_path: Path) -> None:
    db = UnifiedDB(tmp_path / "web.db")
    journal = Journal(tmp_path / "j.jsonl")
    saas = SaaSControlPlane(db, journal, mode="managed", pooled_keys={"anthropic": "sk-pool-secret"})
    owner_tok = "owner-admin-secret"
    app = WebAppChannel(owner_tok, 42, object(), journal, saas=saas)

    # _MiniDoor compatibility (no `.under(...)`)
    mini = _MiniDoor()
    unsub_mini = app.attach(mini)
    assert ("POST", "/app/api/beta/signup") in mini.routes
    assert ("GET", "/app/api/beta/usage") in mini.routes
    assert ("POST", "/app/api/beta/token/rotate") in mini.routes
    assert ("POST", "/app/api/admin/tenants/{tenant_id}/suspend") in mini.routes
    assert ("POST", "/app/api/admin/tenants/{tenant_id}/reactivate") in mini.routes
    assert ("GET", "/app/api/admin/tenants/{tenant_id}/audit") in mini.routes
    unsub_mini()

    # PrefixDoor full end-to-end flow
    door = _PrefixDoor()
    app.attach(door)

    # 1. Signup
    r_up = asyncio.run(door.dispatch(_FakeReq("POST", "/app/api/beta/signup", body={"email": "newbeta@example.com", "display_name": "New Beta"})))
    assert r_up.status == 201
    created = json.loads(r_up.text)
    tid = created["tenant_id"]
    tok1 = created["access_token"]

    # 2. Usage with tenant Bearer token (no secret leakage)
    r_use = asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/beta/usage", headers={"Authorization": f"Bearer {tok1}"})))
    assert r_use.status == 200
    assert "token_hash" not in r_use.text and "sk-pool-secret" not in r_use.text
    usage = json.loads(r_use.text)
    assert usage["tenant_id"] == tid and usage["isolation"]["found"] is True

    # 3. Tenant token MUST get 401 on admin routes
    for m, p in (
        ("GET", f"/app/api/admin/tenants/{tid}/audit"),
        ("POST", f"/app/api/admin/tenants/{tid}/suspend"),
        ("POST", f"/app/api/admin/tenants/{tid}/reactivate"),
    ):
        r_deny = asyncio.run(door.dispatch(_FakeReq(m, p, headers={"Authorization": f"Bearer {tok1}"})))
        assert r_deny.status == 401

    # 4. Token rotation revokes old token immediately
    r_rot = asyncio.run(door.dispatch(_FakeReq("POST", "/app/api/beta/token/rotate", headers={"Authorization": f"Bearer {tok1}"})))
    assert r_rot.status == 200
    tok2 = json.loads(r_rot.text)["access_token"]
    assert tok2 != tok1
    assert asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/beta/usage", headers={"Authorization": f"Bearer {tok1}"}))).status == 401
    assert asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/beta/usage", headers={"Authorization": f"Bearer {tok2}"}))).status == 200

    # 5. Admin suspend -> tenant gets 401 -> admin audit ok -> reactivate -> tenant gets 200
    owner_hdr = {"Authorization": f"Bearer {owner_tok}"}
    r_susp = asyncio.run(door.dispatch(_FakeReq("POST", f"/app/api/admin/tenants/{tid}/suspend", headers=owner_hdr, body={"reason": "check"})))
    assert r_susp.status == 200
    assert asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/beta/usage", headers={"Authorization": f"Bearer {tok2}"}))).status == 401

    r_aud = asyncio.run(door.dispatch(_FakeReq("GET", f"/app/api/admin/tenants/{tid}/audit", headers=owner_hdr)))
    assert r_aud.status == 200
    aud = json.loads(r_aud.text)
    assert aud["active"] is False and "token_hash" not in r_aud.text

    r_react = asyncio.run(door.dispatch(_FakeReq("POST", f"/app/api/admin/tenants/{tid}/reactivate", headers=owner_hdr)))
    assert r_react.status == 200
    assert asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/beta/usage", headers={"Authorization": f"Bearer {tok2}"}))).status == 200

    # 6. Unknown tenant -> 404
    assert asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/admin/tenants/ten_missing/audit", headers=owner_hdr))).status == 404
    assert asyncio.run(door.dispatch(_FakeReq("POST", "/app/api/admin/tenants/ten_missing/suspend", headers=owner_hdr))).status == 404

    # 7. Mission Control payload includes beta_quota without secrets
    r_mis = asyncio.run(door.dispatch(_FakeReq("GET", "/app/api/mission", headers=owner_hdr)))
    assert r_mis.status == 200
    mis = json.loads(r_mis.text)
    assert mis["beta_quota"]["mode"] == "managed"
    assert "token_hash" not in r_mis.text and "sk-pool-secret" not in r_mis.text
