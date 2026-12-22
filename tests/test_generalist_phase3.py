"""Offline unit tests for Generalist Kernel Phase 3:
1. Verifiable Proof-of-Execution Receipts (`receipts.py`) + runtime emission
2. Realtime Bidirectional Voice Broker (`realtime_voice.py`) + WebAppChannel endpoints
3. 1-Hotkey Desktop Co-Pilot (`companion.py`) + mandatory Taint + rate limit
4. Turn-1 routing for Phase 3 capabilities
5. 100-Task Generalist Golden Eval Harness (`evals.generalist_100`)
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from evals.generalist_100 import run_all as run_generalist_100
from odysseus.channels.web_app import WebAppChannel
from odysseus.companion import CompanionBridge, HOTKEY_MAX_IMAGE_BYTES, build_hotkey_payload
from odysseus.config import Settings
from odysseus.door import Door
from odysseus.journal import Journal
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.prompt_builder import domain_guidance
from odysseus.kernel.realtime_voice import MAX_AUDIO_BYTES, RealtimeVoiceBroker, split_spoken_sentences
from odysseus.kernel.receipts import ExecutionReceiptLedger, format_receipt_line
from odysseus.kernel.registry import CapabilityRegistry
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner, ToolCall
from odysseus.kernel.task_graph import TaskGraphEngine
from odysseus.taint import Taint


def test_execution_receipts_chain_tamper_redaction_and_integrations(tmp_path: Path):
    db = UnifiedDB(tmp_path / "rc.db")
    try:
        j = Journal(tmp_path / "rc.jsonl", echo=False)
        led = ExecutionReceiptLedger(db, "t1", j, key_file=tmp_path / ".receipts.key")

        r1 = led.record(
            "mail_draft",
            {"to": "a@example.com", "key": "sk-ant-api03-SECRETTOKEN1234567890abcd"},
            "Draft saved",
            action_summary="Drafted mail using sk-ant-api03-SECRETTOKEN1234567890abcd",
        )
        r2 = led.record("calendar_create", {"title": "Sync"}, "Created event id=ev1", action_summary="Booked sync")
        assert r1["seq"] == 1 and r1["prev_hash"] == "GENESIS"
        assert r2["seq"] == 2 and r2["prev_hash"] == r1["receipt_hash"]
        assert "SECRETTOKEN1234567890abcd" not in r1["action_summary"]
        assert "Verified" in format_receipt_line(r2)
        assert led.verify_receipt(r2["receipt_id"])["ok"] is True
        assert led.verify_chain()["ok"] is True

        bundle = led.export_proof_bundle()
        assert bundle["chain_verification"]["ok"] is True and len(bundle["receipts"]) == 2

        # TaskGraph emits receipt on verified node
        tg = TaskGraphEngine(db, "t1", j, receipts=led)
        g = tg.create_plan("Demo", "Goal", [{"node_id": "n1", "title": "Check", "tool_name": "web_search"}])
        tg.record_node_outcome(g["graph_id"], "n1", {"content": "all good"})
        assert any(r["graph_id"] == g["graph_id"] for r in led.list_receipts(limit=10))

        # ActionBundle emits receipts on execution & saga rollback
        async def _exec(tool: str, _args: dict) -> tuple[bool, str]:
            return (tool != "fail_step"), ("ok" if tool != "fail_step" else "boom")

        bnd = ActionBundleEngine(db, "t1", j, executor=_exec, receipts=led)
        b = bnd.propose("Bundle", [
            {"tool": "step_a", "summary": "A", "arguments": {}, "compensate_tool": "undo_a"},
            {"tool": "fail_step", "summary": "B", "arguments": {}},
        ])
        ok, _ = asyncio.run(bnd.execute(b["id"]))
        assert not ok
        assert any(r["status"] == "rolled_back" for r in led.list_receipts(limit=15))

        # Tamper detection on modified payload
        with db._lock:
            db._conn.execute(
                "UPDATE execution_receipts SET action_summary = 'TAMPERED' WHERE receipt_id = ?",
                (r1["receipt_id"],),
            )
            db._conn.commit()
        v = led.verify_chain()
        assert v["ok"] is False and v["reason"] == "payload_hash_mismatch"

        reg = CapabilityRegistry()
        led.register_into(reg)
        assert reg.get("execution_receipts_list") is not None
        assert reg.get("execution_receipt_verify") is not None
    finally:
        db.close()


def test_stateless_runner_emits_receipt_for_mutation_tool(tmp_path: Path):
    db = UnifiedDB(tmp_path / "run.db")
    try:
        j = Journal(tmp_path / "run.jsonl", echo=False)
        led = ExecutionReceiptLedger(db, "t1", j)
        settings = Settings(telegram_token="", exa_api_key="", data_dir=tmp_path, owner_id=1, anthropic_api_key="test")

        class _FakeProvider:
            def __init__(self) -> None:
                self.n = 0

            async def complete(self, *_args, **_kwargs):
                self.n += 1
                if self.n == 1:
                    return LLMResponse(
                        text="",
                        tool_calls=[ToolCall(id="tc1", name="mail_draft", arguments={"to": "x@example.com"})],
                        usage={"input_tokens": 10, "output_tokens": 5},
                    )
                return LLMResponse(text="Draft created.", tool_calls=[], usage={"input_tokens": 10, "output_tokens": 5})

        async def _mail_draft(_args: dict) -> dict:
            return {"content": [{"type": "text", "text": "Draft created id=d1"}]}

        runner = StatelessAgentRunner(
            settings,
            j,
            [{"name": "mail_draft", "description": "draft mail", "schema": {"type": "object"}, "handler": _mail_draft}],
            db=db,
            provider=_FakeProvider(),
            tenant_id="1",
            receipts=led,
        )
        async def _on_text(_t: str) -> None:
            return None

        asyncio.run(runner.run("draft an email", _on_text))
        items = led.list_receipts(limit=5)
        assert len(items) == 1 and items[0]["tool_name"] == "mail_draft" and items[0]["status"] == "verified"
    finally:
        db.close()


def test_realtime_voice_broker_and_webapp_endpoints(tmp_path: Path):
    db = UnifiedDB(tmp_path / "wv.db")
    try:
        j = Journal(tmp_path / "wv.jsonl", echo=False)
        led = ExecutionReceiptLedger(db, "1", j)
        led.record("mail_draft", {"to": "p@example.com"}, "ok")

        async def _mock_openai(url: str, headers: dict, body: dict):
            assert "realtime/sessions" in url
            assert body["turn_detection"]["type"] == "server_vad"
            return 200, {"client_secret": {"value": "ek_ephemeral_test"}}

        vb = RealtimeVoiceBroker(
            j,
            openai_api_key="sk-raw-openai-NEVER-RETURN",
            gemini_api_key="gm-raw-NEVER-RETURN",
            xai_api_key="xa-raw-NEVER-RETURN",
            http_post=_mock_openai,
            signing_secret="sign-secret",
        )

        # OpenAI returns ephemeral secret, NEVER raw key
        s_oai = asyncio.run(vb.create_session(preferred_provider="openai"))
        assert s_oai["mode"] == "webrtc_realtime" and s_oai["ephemeral_token"] == "ek_ephemeral_test"
        assert "sk-raw-openai-NEVER-RETURN" not in json.dumps(s_oai)

        # Gemini & xAI return signed relay tokens, NEVER raw keys
        s_gem = asyncio.run(vb.create_session(preferred_provider="gemini"))
        assert s_gem["mode"] == "duplex_ws_relay" and "gm-raw-NEVER-RETURN" not in json.dumps(s_gem)
        assert vb.verify_relay_token(s_gem["relay_token"]) is not None

        s_xai = asyncio.run(vb.create_session(preferred_provider="xai"))
        assert s_xai["mode"] == "duplex_ws_relay" and "xa-raw-NEVER-RETURN" not in json.dumps(s_xai)

        # Sentence splitting & oversized audio guard
        chunks = split_spoken_sentences("First **line**. See https://example.com!\n```py\n1+1\n```\nSecond line.")
        assert len(chunks) >= 2 and "First line." in chunks and "Second line." in chunks and "https" not in " ".join(chunks)
        ok_big, msg_big = asyncio.run(vb.transcribe_audio_chunk(b"a" * (MAX_AUDIO_BYTES + 1)))
        assert not ok_big and "maximum" in msg_big.lower()

        # Barge-in cancels active task
        async def _barge_test():
            sess = await vb.create_session(preferred_provider="duplex_ws")
            t = asyncio.create_task(asyncio.sleep(10))
            vb.bind_turn_task(sess["voice_sid"], t)
            res = vb.handle_barge_in(sess["voice_sid"])
            await asyncio.sleep(0)
            return res, t.cancelled()

        bi_res, cancelled = asyncio.run(_barge_test())
        assert bi_res["cancelled_task"] is True and cancelled is True

        # WebAppChannel endpoints: /app/api/receipts, /app/api/voice/session, WS voice_barge_in
        class _DummyConv:
            async def handle(self, *_a, **_kw):
                pass

        async def _http_test():
            ch = WebAppChannel("webtok", 1, _DummyConv(), j, voice_broker=vb, receipts=led)
            from aiohttp import web
            app = web.Application()
            door = Door()
            unsub = ch.attach(door)
            app.router.add_route("*", "/{tail:.*}", door._handle)
            async with TestClient(TestServer(app)) as cli:
                hdr = {"Authorization": "Bearer webtok"}
                r_rcpt = await cli.get("/app/api/receipts", headers=hdr)
                assert r_rcpt.status == 200
                data_rcpt = await r_rcpt.json()
                assert data_rcpt["chain_verification"]["ok"] is True and len(data_rcpt["receipts"]) == 1

                r_unauth = await cli.get("/app/api/receipts")
                assert r_unauth.status == 401

                r_voice = await cli.post("/app/api/voice/session", headers=hdr, json={"provider": "gemini"})
                assert r_voice.status == 200
                data_v = await r_voice.json()
                assert data_v["provider"] == "gemini" and "gm-raw-NEVER-RETURN" not in json.dumps(data_v)

                async with cli.ws_connect("/app/ws", headers=hdr) as ws:
                    await ws.send_json({"type": "voice_start", "provider": "duplex_ws"})
                    m1 = await ws.receive_json()
                    assert m1["type"] == "voice_state" and m1["state"] == "listening"
                    vsid = m1["session"]["voice_sid"]
                    await ws.send_json({"type": "voice_barge_in", "voice_sid": vsid})
                    m2 = await ws.receive_json()
                    assert m2["type"] == "voice_state" and m2["ok"] is True
            unsub()

        asyncio.run(_http_test())
    finally:
        db.close()


def test_companion_hotkey_taint_size_and_rate_limit(tmp_path: Path):
    j = Journal(tmp_path / "cp.jsonl", echo=False)
    taint = Taint()
    seen: list[dict] = []

    async def _on_hk(ev: dict) -> str:
        seen.append(ev)
        return "Got it."

    cb = CompanionBridge("tok", j, taint=taint, on_hotkey_invoke=_on_hk)
    pkt = build_hotkey_payload("What is this error?", include_clipboard=False, include_screenshot=False, device="dev1")
    pkt["context"] = {"frontmost_app": "Terminal", "window_title": "build.log", "clipboard": "traceback text"}

    res = asyncio.run(cb.handle_hotkey_invoke("dev1", pkt))
    assert res["ok"] is True and res["reply"] == "Got it."
    assert any("desktop hotkey context" in s for s in taint.sources)
    assert len(seen) == 1

    # Oversized screenshot rejected fail-closed
    too_big = base64.b64encode(b"x" * (HOTKEY_MAX_IMAGE_BYTES + 10)).decode("ascii")
    res_big = asyncio.run(cb.handle_hotkey_invoke("dev1", {"prompt": "big", "image_b64": too_big}))
    assert res_big["ok"] is False and res_big["error"] == "screenshot_too_large"

    # Rate limit after 10/min per device (1 valid + 1 oversized already counted = 2 used; 8 more allowed)
    for _ in range(8):
        r = asyncio.run(cb.handle_hotkey_invoke("dev1", {"prompt": "ok"}))
        assert r["ok"] is True
    res_rl = asyncio.run(cb.handle_hotkey_invoke("dev1", {"prompt": "over"}))
    assert res_rl["ok"] is False and res_rl["error"] == "rate_limited"


def test_turn1_routing_phase3():
    rt = IntentToolRouter(max_tools=26)
    schemas = [
        {"name": n, "description": n.replace("_", " ")}
        for n in (
            "web_search", "web_read", "recall", "remember", "schedule", "mail_search", "calendar_list",
            "files_find", "render_pdf", "build_deck", "edit_artifact", "canvas_render", "page_publish",
            "web_session_open", "web_session_act", "web_session_vision_act", "doc_audit_reconcile",
            "build_living_microapp", "spawn_agents", "clarify", "bundle_propose", "contact_upsert",
            "contact_recall", "task_plan_create", "execution_receipts_list", "execution_receipt_verify",
            "voice_copilot_status",
        )
    ]
    assert len(schemas) >= 26
    for prompt, want in (
        ("Show my proof-of-execution receipts", "execution_receipts_list"),
        ("Verify tamper-evident receipt chain", "execution_receipt_verify"),
        ("Check my realtime voice co-pilot status", "voice_copilot_status"),
    ):
        _, dec = rt.route(prompt, schemas)
        assert want in dec.selected_names, (prompt, dec.selected_names)
        assert domain_guidance(dec.domains).strip()


def test_generalist_100_golden_eval_harness():
    results = run_generalist_100()
    failed = [r for r in results if not r.passed]
    assert len(results) == 100
    assert not failed, f"Generalist 100 failures: {failed[:5]}"
