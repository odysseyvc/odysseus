"""Tests for Odysseus v2 Craft Upgrades: Today Home API, 1-Tap Saga Undo, /meet Decide, Connections Hub, and Rich WebSocket Cards."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.channels.web_app import WebAppChannel
from odysseus.goals import GoalStore
from odysseus.journal import Journal
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.onboarding import OnboardingConcierge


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


def test_today_api_meet_decide_connections_and_1tap_saga_undo(tmp_path: Path):
    async def _run():
        db = UnifiedDB(tmp_path / "odysseus.db")
        journal = Journal(tmp_path / "journal.jsonl")
        goals = GoalStore(tmp_path / "goals.json", journal)
        goals.create("Plan Kyoto spring trip", "Flights + ryokan + dinner bookings")

        executed: list[tuple[str, dict[str, Any]]] = []

        async def _exec(tool: str, args: dict[str, Any]) -> tuple[bool, str]:
            executed.append((tool, args))
            return True, f"ran {tool}"

        bundles = ActionBundleEngine(db, "1", journal, executor=_exec)
        b = bundles.propose(
            "Book dinner & hold calendar",
            [
                {
                    "tool": "calendar_create",
                    "arguments": {"title": "Dinner at Lupa"},
                    "description": "Hold 8pm dinner slot on calendar",
                    "compensate_tool": "calendar_delete",
                    "compensate_args": {"title": "Dinner at Lupa"},
                },
                {
                    "tool": "card_create",
                    "arguments": {"cap_usd": 150},
                    "summary": "Mint $150 single-use dinner card",
                    "compensate_tool": "card_close",
                    "compensate_args": {"card": "c1"},
                },
            ],
        )
        # Plain-English description preserved as summary!
        assert b["steps"][0]["summary"] == "Hold 8pm dinner slot on calendar"
        assert b["steps"][1]["summary"] == "Mint $150 single-use dinner card"

        ok_exec, _ = await bundles.execute(b["id"], expected_sha256=b["sha256"])
        assert ok_exec is True
        assert [t for t, _ in executed] == ["calendar_create", "card_create"]

        onboarding = OnboardingConcierge(db, journal, tenant_id="1", bundles=bundles, public_url="https://odysseus.example")
        onboarding.update_profile(display_name="Owner", handle="founder", trust_tier=2)
        meet = onboarding.submit_meet_request(
            "founder",
            requester_name="Priya",
            requester_email="priya@example.com",
            proposed_slot="Fri 4pm IST",
            topic="Q2 roadmap",
        )

        app = web.Application()
        door = _MiniDoor(app)
        web_ch = WebAppChannel(
            token="craft-secret-tok",
            owner_id=1,
            conversation=_DummyConv(),
            journal=journal,
            onboarding=onboarding,
            bundles=bundles,
            goals=goals,
            public_url="https://odysseus.example",
            connections_provider=lambda: [
                {"name": "Gmail & Calendar", "connected": True, "detail": "Composio OAuth"},
                {"name": "Local Companion", "connected": False, "detail": "Pair Mac/Windows"},
            ],
        )
        web_ch.attach(door)

        async with TestClient(TestServer(app)) as client:
            # Fail-closed auth checks
            assert (await client.get("/app/api/today")).status == 401
            assert (await client.post(f"/app/api/undo/{b['id']}")).status == 401
            assert (await client.post(f"/app/api/meet/{meet['id']}/decide", json={"approved": True})).status == 401

            headers = {"Authorization": "Bearer craft-secret-tok"}

            # 1. GET /app/api/today returns live Home dashboard data
            r_today = await client.get("/app/api/today", headers=headers)
            assert r_today.status == 200
            td = await r_today.json()
            assert td["trust"]["tier"] == 2
            assert td["meet_url"] == "https://odysseus.example/meet/founder"
            assert len(td["open_goals"]) == 1
            assert len(td["pending_meet_requests"]) == 1
            assert len(td["recent_bundles"]) == 1
            assert td["connections"][0]["name"] == "Gmail & Calendar"
            assert "python -m odysseus.companion" in td["companion_cmd"]

            # 2. Approve incoming /meet request in 1 tap -> disappears from pending
            r_dec = await client.post(f"/app/api/meet/{meet['id']}/decide", headers=headers, json={"approved": True})
            assert r_dec.status == 200
            assert (await r_dec.json())["request"]["status"] == "approved"

            r_today2 = await client.get("/app/api/today", headers=headers)
            assert (await r_today2.json())["pending_meet_requests"] == []

            # 3. 1-Tap Saga Rollback via POST /app/api/undo/{bundle_id} runs compensations in REVERSE order!
            r_undo = await client.post(f"/app/api/undo/{b['id']}", headers=headers)
            assert r_undo.status == 200
            ud = await r_undo.json()
            assert ud["ok"] is True
            assert [t for t, _ in executed[2:]] == ["card_close", "calendar_delete"]
            assert bundles.get(b["id"])["status"] == "rolled_back"

            # Second undo refuses cleanly (already rolled back)
            r_undo2 = await client.post(f"/app/api/undo/{b['id']}", headers=headers)
            assert r_undo2.status == 400

            # 4. Rich WebSocket card broadcasts (receipt, draft_card, slot_picker)
            async with client.ws_connect("/app/ws", headers=headers) as ws:
                await asyncio.sleep(0.05)
                await web_ch.chat().receipt("Dinner booked", "Reserved table for 2", bundle_id=b["id"], reversible=True)
                await web_ch.chat().draft_card("d1", to="maya@acme.io", subject="Q2 Deck", body="Hi Maya, attached.")
                await web_ch.chat().slot_picker("Pick a time with Maya", ["Thu 3pm", "Fri 11am"])

                m1 = await ws.receive_json()
                m2 = await ws.receive_json()
                m3 = await ws.receive_json()
                assert m1["type"] == "receipt" and m1["reversible"] is True
                assert m2["type"] == "draft_card" and m2["to"] == "maya@acme.io"
                assert m3["type"] == "slot_picker" and m3["slots"] == ["Thu 3pm", "Fri 11am"]

        db.close()

    asyncio.run(_run())
