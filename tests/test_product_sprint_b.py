"""Sprint B tests: 60-Second Onboarding, Life Sweep Magic First 5 Minutes, 3-Tier Trust Ladder, and viral /meet/<handle>."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.channels.web_app import WebAppChannel
from odysseus.journal import Journal
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.onboarding import HARD_FLOOR_INVARIANTS, OnboardingConcierge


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


def test_life_sweep_detects_loops_clashes_subs_and_proposes_first_bundle(tmp_path: Path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "journal.jsonl")
    bundles = ActionBundleEngine(db, "owner", journal)
    concierge = OnboardingConcierge(db, journal, tenant_id="owner", bundles=bundles, public_url="https://odysseus.example")

    signals = {
        "threads": [
            {"id": "th1", "from": "Maya Lin", "subject": "Q2 partner deck", "age_hours": 42, "needs_reply": True},
            {"id": "th2", "from": "Recent Ping", "subject": "Quick hi", "age_hours": 3, "needs_reply": True},
            {"id": "th3", "from": "Alex Chen", "subject": "Kyoto hotel confirmation", "age_hours": 28, "needs_reply": True},
        ],
        "events": [
            {"title": "Board Prep", "start": "2026-12-08T14:00:00", "end": "2026-12-08T15:00:00"},
            {"title": "Dentist", "start": "2026-12-08T14:30:00", "end": "2026-12-08T15:15:00"},
            {"title": "Dinner", "start": "2026-12-08T19:00:00", "end": "2026-12-08T20:30:00"},
        ],
        "subscriptions": [
            {"merchant": "CloudSuite Pro", "amount_usd": 49.0, "previous_usd": 35.0},
            {"merchant": "OldGym", "amount_usd": 79.0, "previous_usd": 79.0, "unused": True},
            {"merchant": "Spotify", "amount_usd": 11.99, "previous_usd": 11.99},
        ],
    }

    report = concierge.run_life_sweep(signals=signals)
    assert len(report.dropped_balls) == 2
    assert report.dropped_balls[0]["who"] == "Maya Lin"
    assert len(report.calendar_clashes) == 1
    assert report.calendar_clashes[0]["event_a"] == "Board Prep"
    assert len(report.subscription_alerts) == 2
    assert report.proposed_bundle is not None
    assert len(report.proposed_bundle["steps"]) == 3
    assert report.proposed_bundle["status"] == "proposed"

    chat_text = report.format_chat()
    assert "Maya Lin" in chat_text
    assert "Board Prep" in chat_text
    assert "CloudSuite Pro" in chat_text
    assert "1-Tap Bundle" in chat_text

    state = concierge.get_state()
    assert state["step"] == "first_bundle"
    assert state["last_sweep"]["summary_counts"]["dropped_balls"] == 2
    db.close()


def test_trust_ladder_invariants_and_handle_validation(tmp_path: Path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "journal.jsonl")
    concierge = OnboardingConcierge(db, journal, tenant_id="owner", public_url="https://odysseus.example")

    s1 = concierge.get_state()
    assert s1["trust"]["tier"] == 1
    assert s1["trust"]["name"] == "Co-Pilot"

    s3 = concierge.update_profile(display_name="Debar <script>alert(1)</script>", handle="debar-co", trust_tier=3)
    assert s3["trust"]["tier"] == 3
    # Hard floors MUST remain intact even at Tier 3!
    assert tuple(s3["trust"]["hard_floors"]) == HARD_FLOOR_INVARIANTS
    assert s3["meet_url"] == "https://odysseus.example/meet/debar-co"

    # XSS escaped in public /meet/<handle> HTML
    page = concierge.render_meet_html("debar-co")
    assert page is not None
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page

    with pytest.raises(ValueError):
        concierge.update_profile(trust_tier=99)
    with pytest.raises(ValueError):
        concierge.update_profile(handle="BAD HANDLE!!")

    ledger = concierge.activity_ledger()
    assert any(item["kind"] == "trust_tier_change" for item in ledger)
    db.close()


def test_web_app_onboarding_trust_and_public_meet_endpoints(tmp_path: Path):
    async def _run():
        db = UnifiedDB(tmp_path / "odysseus.db")
        journal = Journal(tmp_path / "journal.jsonl")
        concierge = OnboardingConcierge(db, journal, tenant_id="owner", public_url="https://odysseus.example")
        concierge.update_profile(display_name="Alex Founder", handle="alex-f", trust_tier=1)

        app = web.Application()
        door = _MiniDoor(app)
        web_ch = WebAppChannel(
            token="secret-web-token-123",
            owner_id=1,
            conversation=_DummyConv(),
            journal=journal,
            onboarding=concierge,
        )
        web_ch.attach(door)

        async with TestClient(TestServer(app)) as client:
            # 1. Fail-closed auth on owner onboarding/trust APIs
            r_unauth = await client.get("/app/api/onboarding")
            assert r_unauth.status == 401
            r_unauth2 = await client.post("/app/api/onboarding/sweep", json={})
            assert r_unauth2.status == 401
            r_unauth3 = await client.post("/app/api/trust", json={"trust_tier": 2})
            assert r_unauth3.status == 401

            headers = {"Authorization": "Bearer secret-web-token-123"}

            # 2. Authenticated Life Sweep + Trust Ladder update
            r_sw = await client.post(
                "/app/api/onboarding/sweep",
                headers=headers,
                json={"signals": {"threads": [{"id": "t1", "from": "Sam", "subject": "Contract", "age_hours": 36}]}},
            )
            assert r_sw.status == 200
            sw_data = await r_sw.json()
            assert sw_data["report"]["summary_counts"]["dropped_balls"] == 1

            r_tr = await client.post("/app/api/trust", headers=headers, json={"trust_tier": 2})
            assert r_tr.status == 200
            assert (await r_tr.json())["state"]["trust"]["tier"] == 2

            # 3. Public viral /meet/alex-f page works WITHOUT owner token
            r_meet = await client.get("/meet/alex-f")
            assert r_meet.status == 200
            html_body = await r_meet.text()
            assert "Schedule with Alex Founder" in html_body
            assert "/.well-known/agent.json" in html_body

            # Unknown handle -> 404
            r_404 = await client.get("/meet/does-not-exist")
            assert r_404.status == 404

            # Public scheduling proposal -> 201 pending approval
            r_req = await client.post(
                "/meet/alex-f/request",
                json={
                    "requester_name": "Priya",
                    "requester_email": "priya@example.com",
                    "proposed_slot": "Thu 4pm IST",
                    "topic": "Product partnership",
                },
            )
            assert r_req.status == 201
            req_data = await r_req.json()
            assert req_data["status"] == "pending_owner_approval"

            # Invalid email rejected with 400
            r_bad = await client.post(
                "/meet/alex-f/request",
                json={"requester_name": "Priya", "requester_email": "not-an-email", "proposed_slot": "Thu"},
            )
            assert r_bad.status == 400

            # Owner sees the incoming request + activity ledger in /app/api/onboarding
            r_onb = await client.get("/app/api/onboarding", headers=headers)
            assert r_onb.status == 200
            onb = await r_onb.json()
            assert len(onb["meet_requests"]) == 1
            assert onb["meet_requests"][0]["requester_email"] == "priya@example.com"
            assert len(onb["activity_ledger"]) >= 2

        db.close()

    asyncio.run(_run())
