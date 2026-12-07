"""Tests for Odysseus v2 Phase 4:
- Unified Channel Gateway & Router (odysseus/channels/gateway.py)
- Native Web Chat / PWA with fail-closed auth, HttpOnly cookie session, live streaming drafts,
  and interactive Two-Lock Approval Cards over WebSocket (odysseus/channels/web_app.py)
- Multi-tenant host secret isolation in member_settings()
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.__main__ import member_settings
from odysseus.channels import ChannelRouter, InboundEvent, WebAppChannel
from odysseus.config import load
from odysseus.door import Door
from odysseus.journal import Journal


def test_channel_router_dedup_rate_limit_and_group_routing(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    seen_direct: list[tuple[int, str]] = []
    seen_group: list[tuple[int, int, str, str]] = []
    decisions: list[tuple[int, str, bool, bool]] = []

    class FakeHandler:
        async def handle(self, uid: int, text: str, chat: Any) -> None:
            seen_direct.append((uid, text))

        async def handle_group(self, uid: int, cid: int, text: str, chat: Any, addressed: bool = False, guest_name: str = "") -> None:
            seen_group.append((uid, cid, text, guest_name))

        async def handle_decision(self, uid: int, aid: str, approved: bool, thread: bool = False) -> str:
            decisions.append((uid, aid, approved, thread))
            return "Approved"

    now_box = [1000.0]
    router = ChannelRouter(FakeHandler(), journal, rate_limit_per_min=2, clock=lambda: now_box[0])

    assert asyncio.run(router.route(InboundEvent("telegram", "m1", 1, "hi", None))) == "ok"
    assert asyncio.run(router.route(InboundEvent("telegram", "m1", 1, "hi", None))) == "duplicate"
    assert asyncio.run(router.route(InboundEvent("telegram", "m2", 1, "second", None))) == "ok"
    assert asyncio.run(router.route(InboundEvent("telegram", "m3", 1, "third", None))) == "rate_limited"
    assert len(seen_direct) == 2

    # Advance past 1 min window -> rate limit resets; group message routes to handle_group
    now_box[0] = 1070.0
    assert asyncio.run(router.route(InboundEvent("whatsapp", "g1", 99, "dinner?", None, chat_id=-50, addressed=True, guest_name="Sam"))) == "ok"
    assert seen_group == [(99, -50, "dinner?", "Sam")]

    assert asyncio.run(router.route_decision("web", 1, "appr_1", True, thread=True)) == "Approved"
    assert decisions == [(1, "appr_1", True, True)]


async def test_web_app_pwa_auth_status_streaming_and_approval_cards(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    door = Door()
    received_msgs: list[tuple[int, str]] = []
    received_decisions: list[tuple[int, str, bool, bool]] = []

    class FakeConv:
        async def handle(self, uid: int, text: str, chat: Any) -> None:
            received_msgs.append((uid, text))
            await chat.draft(1, "Thinking...")
            await chat.ask("Send email to alice@example.com?", "appr_42", thread=True)
            await chat.send(f"Echo: {text}")

        async def handle_decision(self, uid: int, aid: str, approved: bool, thread: bool = False) -> str:
            received_decisions.append((uid, aid, approved, thread))
            return "Approved (thread)"

    web_chan = WebAppChannel(
        "super-secret-web-token",
        owner_id=42,
        conversation=FakeConv(),
        journal=journal,
        status_provider=lambda: {"runtime": "stateless", "spent_usd": 0.12, "open_goals": 2, "devices": 1},
    )
    web_chan.attach(door)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", door._handle)

    async with TestClient(TestServer(app)) as client:
        # 1. HTML PWA & manifest served with security headers
        r_idx = await client.get("/app")
        assert r_idx.status == 200
        assert "DENY" in r_idx.headers.get("X-Frame-Options", "")
        assert "Content-Security-Policy" in r_idx.headers
        assert "Odysseus" in await r_idx.text()

        r_man = await client.get("/app/manifest.json")
        assert r_man.status == 200 and (await r_man.json())["name"] == "Odysseus"

        # 2. Unauthenticated status & WS fail closed (401)
        assert (await client.get("/app/api/status")).status == 401
        assert (await client.post("/app/auth", json={"token": "wrong"})).status == 401

        # 3. Valid POST /app/auth issues HttpOnly session cookie
        r_auth = await client.post("/app/auth", json={"token": "super-secret-web-token"})
        assert r_auth.status == 200
        assert "odysseus_web_sid" in r_auth.cookies

        # 4. Authenticated /app/api/status returns live metrics
        r_st = await client.get("/app/api/status")
        assert r_st.status == 200
        st = await r_st.json()
        assert st["runtime"] == "stateless" and st["open_goals"] == 2 and st["devices"] == 1

        # 5. Authenticated WebSocket: streaming draft -> interactive approval card -> final reply -> decision
        async with client.ws_connect("/app/ws") as ws:
            await ws.send_json({"type": "message", "text": "Email Alice"})
            frames = [await ws.receive_json(), await ws.receive_json(), await ws.receive_json()]
            types = [f["type"] for f in frames]
            assert types == ["draft", "ask", "message"]
            assert frames[1]["approval_id"] == "appr_42" and frames[1]["thread"] is True
            assert frames[2]["text"] == "Echo: Email Alice"

            await ws.send_json({"type": "decision", "approval_id": "appr_42", "approved": True, "thread": True})
            notice = await ws.receive_json()
            assert notice["type"] == "notice" and "Approved" in notice["text"]

    assert received_msgs == [(42, "Email Alice")]
    assert received_decisions == [(42, "appr_42", True, True)]


def test_member_settings_strips_host_sota_secrets():
    host = load(env={
        "TELEGRAM_BOT_TOKEN": "t",
        "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "ant",
        "EXA_API_KEY": "exa",
        "ODYSSEUS_WEB_TOKEN": "web_secret",
        "ODYSSEUS_COMPANION_TOKEN": "comp_secret",
        "VAPI_API_KEY": "vapi_secret",
        "TWILIO_AUTH_TOKEN": "tw_secret",
        "STRIPE_ISSUING_KEY": "stripe_secret",
        "PRIVACY_API_KEY": "priv_secret",
        "PLAID_SECRET": "plaid_secret",
        "PLAID_ACCESS_TOKEN": "plaid_tok",
    })
    m = member_settings(host, 99)
    assert m.web_token == ""
    assert m.companion_token == ""
    assert m.vapi_api_key == ""
    assert m.twilio_auth_token == ""
    assert m.stripe_issuing_key == ""
    assert m.privacy_api_key == ""
    assert m.plaid_secret == ""
    assert m.plaid_access_token == ""
