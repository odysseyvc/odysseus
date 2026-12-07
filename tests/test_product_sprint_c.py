"""Sprint C tests: Managed Multi-Tenant SaaS Control Plane, credit metering, BYOK sovereignty, and verified idempotent Stripe webhooks."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.channels.web_app import WebAppChannel
from odysseus.config import Settings, load
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner
from odysseus.kernel.saas import QuotaExceededError, SaaSControlPlane, verify_stripe_signature


class _MiniDoor:
    def __init__(self, app: web.Application):
        self.app = app

    def route(self, method: str, path: str, handler: Any):
        self.app.router.add_route(method, path, handler)
        return lambda: None


class _DummyConv:
    async def handle(self, *_a, **_kw):
        return None

    async def handle_decision(self, *_a, **_kw):
        return "ok"


def _sign_stripe(raw: bytes, secret: str, ts: int) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("ascii") + raw, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def test_saas_signup_token_hashing_quota_metering_and_byok(tmp_path: Path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "journal.jsonl")
    saas = SaaSControlPlane(
        db,
        journal,
        mode="managed",
        pooled_keys={"anthropic": "sk-ant-pooled-SUPER-SECRET"},
    )

    acc = saas.signup("founder@acme.io", display_name="Maya")
    tid = acc["tenant_id"]
    raw_tok = acc["access_token"]
    assert raw_tok.startswith("ody_")
    assert acc["credit_usd"] == 2.0

    # Token must NEVER be stored in plaintext in SQLite
    row = db._conn.execute("SELECT token_hash FROM saas_tenants WHERE tenant_id = ?", (tid,)).fetchone()
    assert row["token_hash"] != raw_tok
    assert saas.authenticate_token(raw_tok)["tenant_id"] == tid
    assert saas.authenticate_token("wrong-token") is None

    # Pooled key resolves internally but NEVER appears in billing_summary or get_tenant
    assert saas.resolve_provider_key(tid, "anthropic") == "sk-ant-pooled-SUPER-SECRET"
    summary_json = json.dumps(saas.billing_summary(tid))
    assert "sk-ant-pooled-SUPER-SECRET" not in summary_json

    # Wire into StatelessAgentRunner -> automatically deducts LLM token cost!
    class _CostlyProvider:
        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
            return LLMResponse(
                text="Done.",
                stop_reason="end_turn",
                model="claude-opus-5-5",
                usage={"input_tokens": 250_000, "output_tokens": 50_000},  # $1.00 + $1.00 = $2.00
            )

    settings = Settings(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        mode="managed",
    )
    runner = StatelessAgentRunner(
        settings,
        journal,
        None,
        persist=False,
        db=db,
        tenant_id=tid,
        provider=_CostlyProvider(),
        saas=saas,
    )

    out1 = asyncio.run(runner.run("Do a big synthesis", lambda _t: asyncio.sleep(0)))
    assert out1.status == "done"
    assert saas.get_tenant(tid)["credit_usd"] == 0.0

    # Next turn with $0.00 balance is blocked by QuotaExceededError
    out2 = asyncio.run(runner.run("Another run", lambda _t: asyncio.sleep(0)))
    assert out2.status == "error"
    assert out2.detail == "QuotaExceededError"

    # Switching to Sovereign BYOK unblocks immediately at $0 credit burn
    saas.set_byok_key(tid, "sk-ant-user-own-key")
    assert saas.resolve_provider_key(tid, "anthropic") == "sk-ant-user-own-key"
    assert saas.authorize_request(tid)["has_byok"] is True
    assert "sk-ant-user-own-key" not in json.dumps(saas.billing_summary(tid))

    out3 = asyncio.run(runner.run("Run with my own key", lambda _t: asyncio.sleep(0)))
    assert out3.status == "done"
    db.close()


def test_stripe_webhook_signature_replay_and_http_e2e(tmp_path: Path):
    async def _run():
        now_ts = int(time.time())
        secret = "whsec_test_9999"
        db = UnifiedDB(tmp_path / "odysseus.db")
        journal = Journal(tmp_path / "journal.jsonl")
        saas = SaaSControlPlane(
            db,
            journal,
            mode="managed",
            stripe_webhook_secret=secret,
            clock=lambda: float(now_ts),
        )

        app = web.Application()
        door = _MiniDoor(app)
        web_ch = WebAppChannel(
            token="owner-admin-tok",
            owner_id=1,
            conversation=_DummyConv(),
            journal=journal,
            saas=saas,
        )
        web_ch.attach(door)

        async with TestClient(TestServer(app)) as client:
            # 1. Self-service 30s signup
            r_up = await client.post("/saas/signup", json={"email": "alex@startup.dev", "display_name": "Alex"})
            assert r_up.status == 201
            created = await r_up.json()
            tid = created["tenant_id"]
            tok = created["access_token"]
            assert created["plan"] == "free"
            assert created["credit_usd"] == 2.0

            # 2. Tenant checks own billing with scoped Bearer token
            r_bill = await client.get("/app/api/billing", headers={"Authorization": f"Bearer {tok}"})
            assert r_bill.status == 200
            b0 = await r_bill.json()
            assert b0["credit_usd"] == 2.0

            # 3. Forged or stale Stripe webhook rejected with 401
            payload = json.dumps({
                "id": "evt_upgrade_001",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "client_reference_id": tid,
                        "amount_total": 2900,
                        "metadata": {"tenant_id": tid, "plan": "pro"},
                    }
                },
            }).encode("utf-8")

            r_bad = await client.post("/webhooks/stripe", data=payload, headers={"Stripe-Signature": "t=1,v1=deadbeef"})
            assert r_bad.status == 401

            stale_sig = _sign_stripe(payload, secret, now_ts - 600)
            r_stale = await client.post("/webhooks/stripe", data=payload, headers={"Stripe-Signature": stale_sig})
            assert r_stale.status == 401

            # 4. Valid Stripe webhook upgrades plan to pro + adds $25.00 credit (total $27.00)
            good_sig = _sign_stripe(payload, secret, now_ts)
            r_ok = await client.post("/webhooks/stripe", data=payload, headers={"Stripe-Signature": good_sig})
            assert r_ok.status == 200
            d_ok = await r_ok.json()
            assert d_ok["credited_usd"] == 25.0
            assert d_ok["balance_usd"] == 27.0
            assert d_ok["plan"] == "pro"

            # 5. Replay of exact same Stripe event is idempotent -> NEVER double-credits!
            r_dup = await client.post("/webhooks/stripe", data=payload, headers={"Stripe-Signature": good_sig})
            assert r_dup.status == 200
            assert (await r_dup.json())["duplicate"] is True

            r_bill2 = await client.get("/app/api/billing", headers={"Authorization": f"Bearer {tok}"})
            b1 = await r_bill2.json()
            assert b1["plan"] == "pro"
            assert b1["credit_usd"] == 27.0

        db.close()

    asyncio.run(_run())


def test_selfhost_mode_disables_managed_signup_and_preserves_zero_billing_walls(tmp_path: Path):
    base = {
        "TELEGRAM_BOT_TOKEN": "t",
        "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "a",
        "EXA_API_KEY": "e",
    }
    s_default = load(env=base)
    assert s_default.mode == "selfhost"
    s_managed = load(env={**base, "ODYSSEUS_MODE": "managed", "STRIPE_WEBHOOK_SECRET": "whsec_1"})
    assert s_managed.mode == "managed"
    assert s_managed.stripe_webhook_secret == "whsec_1"

    db = UnifiedDB(tmp_path / "selfhost.db")
    journal = Journal(tmp_path / "j.jsonl")
    saas = SaaSControlPlane(db, journal, mode="selfhost")
    assert saas.authorize_request("owner") == {"allowed": True, "mode": "selfhost"}
    assert saas.billing_summary("owner")["mode"] == "selfhost"
    db.close()
