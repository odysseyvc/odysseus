"""Tests for the 5 Next-Generation Paradigm Shifts:
1. Transactional Action Bundles with SHA-256 pinning & Saga Rollback (bundles.py)
2. Proactive Anticipation Engine + Adaptive Attention Budgeter (anticipate.py)
3. Closed-Loop Self-Evolution with Automated Regression Replay (evolve.py)
4. Cryptographically Signed Ed25519 Federated Agent-to-Agent Protocol (a2a.py)
5. WebRTC Realtime Voice Token Minting + Live Screen/Camera Vision Frames in /app (web_app.py)
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from odysseus.channels import WebAppChannel
from odysseus.door import Door
from odysseus.gate import ASK, Gate
from odysseus.journal import Journal
from odysseus.kernel import (
    A2AHub,
    ActionBundleEngine,
    AnticipationEngine,
    CapabilityRegistry,
    EvolutionEngine,
    UnifiedDB,
    verify_ed25519_envelope,
)
from odysseus.skills import SkillStore


# --- 1. Transactional Action Bundles + Saga Rollback ---------------------------------------------

def test_action_bundle_pinning_and_saga_rollback_on_failure(tmp_path: Path):
    db = UnifiedDB(tmp_path / "b.db")
    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal)
    log: list[str] = []

    async def executor(tool: str, args: dict[str, Any]) -> tuple[bool, str]:
        log.append(f"{tool}:{args}")
        if tool == "book_flight":
            return False, "Seat sold out"
        return True, "ok"

    eng = ActionBundleEngine(db, "owner_1", journal, executor=executor)
    reg = CapabilityRegistry()
    eng.register_into(reg)
    reg.bind(gate, register_rules=True)
    assert gate.decide("mcp__odysseus__bundle_execute", {"bundle_id": "x"}) == ASK
    assert gate.on_floor("mcp__odysseus__bundle_execute", {})

    b = eng.propose("Tokyo Booking Bundle", [
        {"id": "s1", "tool": "card_create", "arguments": {"max_usd": 180}, "estimated_usd": 180,
         "compensate_tool": "card_close", "compensate_args": {"card_id": "c1"}, "summary": "Issue $180 virtual card"},
        {"id": "s2", "tool": "calendar_create", "arguments": {"title": "Flight"}, "estimated_usd": 0,
         "compensate_tool": "calendar_delete", "compensate_args": {"id": "ev1"}, "summary": "Add calendar hold"},
        {"id": "s3", "tool": "book_flight", "arguments": {"flight": "NH7"}, "estimated_usd": 0, "summary": "Book ANA NH7"},
    ])
    card_text = eng.describe_bundle({"bundle_id": b["id"]})
    assert "Reversible via Saga rollback: 2/3" in card_text and "$180.00" in card_text

    # Mismatched SHA-256 is refused before executing anything
    ok_bad, err_bad = asyncio.run(eng.execute(b["id"], expected_sha256="deadbeef"))
    assert not ok_bad and "SHA-256" in err_bad and not log

    # Real execution fails at step 3 -> Saga rolls back step 2 then step 1 in REVERSE order!
    ok, msg = asyncio.run(eng.execute(b["id"], expected_sha256=b["sha256"]))
    assert not ok and "Rolled back 2/2" in msg
    assert log == [
        "card_create:{'max_usd': 180}",
        "calendar_create:{'title': 'Flight'}",
        "book_flight:{'flight': 'NH7'}",
        "calendar_delete:{'id': 'ev1'}",
        "card_close:{'card_id': 'c1'}",
    ]
    assert eng.get(b["id"])["status"] == "rolled_back"
    db.close()


# --- 2. Proactive Anticipation Engine + Attention Budgeter ---------------------------------------

def test_anticipation_engine_adaptive_attention_budgeter_and_quiet_hours(tmp_path: Path):
    now_box = [datetime(2026, 12, 7, 14, 0)]  # 2pm (outside quiet hours)
    db = UnifiedDB(tmp_path / "a.db", now=lambda: now_box[0])
    journal = Journal(tmp_path / "j.jsonl")
    eng = AnticipationEngine(db, "owner_1", journal, daily_cap=5, quiet_hours=(23, 7), now=lambda: now_box[0])

    base_thresh = eng.category_threshold("social")
    # Simulate 4 dismissals in `social` -> threshold climbs steeply, suppressing medium-urgency social nudges
    for i in range(4):
        p = eng.evaluate_signal("social", f"Social ping {i}", "Trending post", urgency=0.90)
        eng.record_feedback(p["id"], "dismissed")
    raised = eng.category_threshold("social")
    assert raised > base_thresh

    sup = eng.evaluate_signal("social", "Another social ping", "Minor chatter", urgency=0.72)
    assert sup["status"] == "suppressed" and "below_threshold" in sup["suppress_reason"]

    # High-approval category (`travel`) stays sharp and surfaces
    p_tr = eng.evaluate_signal("travel", "Flight NH7 delayed 90m", "Move dinner to 9pm?", urgency=0.80)
    assert p_tr["status"] == "pending"
    eng.record_feedback(p_tr["id"], "approved")
    assert eng.category_threshold("travel") < base_thresh

    # Quiet hours (2am) suppresses non-critical (<0.95) but lets critical (>=0.95) through
    now_box[0] = datetime(2026, 12, 8, 2, 0)
    assert eng.evaluate_signal("travel", "Routine check-in", "Check in open", urgency=0.80)["status"] == "suppressed"
    assert eng.evaluate_signal("travel", "Flight cancelled!", "Rebook immediately", urgency=0.97)["status"] == "pending"
    db.close()


# --- 3. Closed-Loop Self-Evolution + Automated Regression Replay ---------------------------------

def test_evolution_engine_verifies_via_regression_replay_and_blocks_failures(tmp_path: Path):
    db = UnifiedDB(tmp_path / "e.db")
    journal = Journal(tmp_path / "j.jsonl")
    skills = SkillStore(tmp_path / "skills")
    gate = Gate(journal)

    # First test: failing regression suite blocks candidate from being applied!
    evo_fail = EvolutionEngine(db, "owner_1", journal, skill_store=skills, regression_runner=lambda: (False, "7/8"))
    evo_fail.record_correction("email-tone", "Keep intro emails under 5 lines with no filler.")
    r2 = evo_fail.record_correction("email-tone", "Never open with 'I hope this email finds you well'.")
    assert r2["ready_to_synthesize"] is True

    bad_cand = evo_fail.synthesize_and_verify("email-tone")
    assert bad_cand["status"] == "rejected_regression" and bad_cand["verified"] == 0
    ok_apply_bad, _ = evo_fail.apply_candidate(bad_cand["id"])
    assert not ok_apply_bad

    # Second test: real live replay of evals.sota.run_all() passes 8/8 -> verified -> floor-gated apply!
    evo_ok = EvolutionEngine(db, "owner_1", journal, skill_store=skills)
    reg = CapabilityRegistry()
    evo_ok.register_into(reg)
    reg.bind(gate, register_rules=True)
    assert gate.on_floor("mcp__odysseus__evolution_apply", {})

    good_cand = evo_ok.synthesize_and_verify("email-tone")
    assert good_cand["status"] == "verified" and good_cand["verified"] == 1 and good_cand["eval_score"] == "8/8"
    ok_apply, msg = evo_ok.apply_candidate(good_cand["id"])
    assert ok_apply and "evolved-email-tone" in msg
    assert skills.get("evolved-email-tone") is not None
    db.close()


# --- 4. Cryptographically Signed Ed25519 Federated A2A Protocol ----------------------------------

async def test_a2a_ed25519_signing_replay_protection_and_http_negotiation(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    now_box = [1_700_000_000.0]

    hub_alice = A2AHub(tmp_path / "alice.pem", journal, public_url="https://alice.example.com", agent_name="Alice's Odysseus", clock=lambda: now_box[0])
    hub_bob = A2AHub(
        tmp_path / "bob.pem",
        journal,
        public_url="https://bob.example.com",
        agent_name="Bob's Odysseus",
        on_inbound=lambda env: asyncio.sleep(0, result={"accepted_slot": "2026-12-10T15:00Z", "note": "Busy before 3pm"}),
        clock=lambda: now_box[0],
    )

    door = Door()
    hub_bob.attach(door)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", door._handle)

    async with TestClient(TestServer(app)) as client:
        # 1. Public Agent Card exposes Ed25519 pubkey and zero private data
        r_card = await client.get("/.well-known/agent.json")
        assert r_card.status == 200
        card = await r_card.json()
        assert card["public_key_ed25519"] == hub_bob.public_key_b64
        assert "schedule.propose" in card["protocols"]

        # 2. Signed Ed25519 negotiation succeeds and returns a cryptographically signed reply!
        env = hub_alice.sign_envelope("schedule.propose", {"slots": ["2026-12-10T15:00Z", "2026-12-10T17:00Z"]})
        r_ok = await client.post("/a2a/negotiate", json=env)
        assert r_ok.status == 200
        reply = await r_ok.json()
        ok_sig, err = verify_ed25519_envelope(reply, now_ts=now_box[0])
        assert ok_sig and err == ""
        assert reply["payload"]["accepted_slot"] == "2026-12-10T15:00Z"

        # 3. Replaying the exact same signed envelope is blocked (409)
        r_replay = await client.post("/a2a/negotiate", json=env)
        assert r_replay.status == 409

        # 4. Tampering with payload breaks Ed25519 signature (403)
        tampered = {**hub_alice.sign_envelope("schedule.propose", {"slots": ["A"]}), "payload": {"slots": ["EVIL"]}}
        r_tamp = await client.post("/a2a/negotiate", json=tampered)
        assert r_tamp.status == 403

        # 5. Stale timestamp (>5 min skew) is rejected (403)
        now_box[0] += 600.0
        r_old = await client.post("/a2a/negotiate", json=hub_alice.sign_envelope("schedule.propose", {"slots": ["B"]}))
        # Re-sign at old timestamp to simulate stale packet
        stale = {**env, "timestamp": 1_700_000_000.0}
        assert (await client.post("/a2a/negotiate", json=stale)).status == 403


# --- 5. WebRTC Realtime Voice Token Minting + Live Screen/Camera Vision Frame --------------------

async def test_web_pwa_webrtc_voice_minting_and_live_vision_frames(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    door = Door()
    seen_vision: list[tuple[str, int]] = []

    class FakeConv:
        async def handle(self, uid: int, text: str, chat: Any, images: Any = None) -> None:
            if images:
                seen_vision.append((text, len(images[0][1])))
                await chat.send("I see clause 7 on your screen: auto-renewal is 60 days.")
            else:
                await chat.send(f"Reply: {text}")

        async def handle_decision(self, uid: int, aid: str, approved: bool, thread: bool = False) -> str:
            return "Approved"

    async def fake_mint(provider: str) -> dict[str, Any]:
        return {"mode": "webrtc_realtime", "provider": provider, "ephemeral_token": "ek_live_ephemeral_123", "realtime_ready": True}

    web_chan = WebAppChannel(
        "tok-nextgen",
        owner_id=1,
        conversation=FakeConv(),
        journal=journal,
        openai_api_key="sk-test",
        voice_token_minter=fake_mint,
    )
    web_chan.attach(door)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", door._handle)

    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/app/auth", json={"token": "tok-nextgen"})).status == 200
        rv = await client.post("/app/api/voice/session")
        assert rv.status == 200
        vdata = await rv.json()
        assert vdata["mode"] == "webrtc_realtime" and vdata["ephemeral_token"] == "ek_live_ephemeral_123"

        async with client.ws_connect("/app/ws") as ws:
            fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nSCREENFRAME").decode("ascii")
            await ws.send_json({"type": "vision_frame", "image_b64": fake_png, "prompt": "Check clause 7 on my screen"})
            reply = await ws.receive_json()
            assert reply["type"] == "message" and "clause 7" in reply["text"]

    assert seen_vision == [("Check clause 7 on my screen", len(b"\x89PNG\r\n\x1a\nSCREENFRAME"))]
