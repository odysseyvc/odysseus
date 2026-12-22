"""Regression tests for Live Production Hardening, Canary Eval & PWA Mission Control v2.

Covers:
1. ShadowTwinEngine.scan_inbox 2-arg `for_each_account(kit, fn)` multi-account fix
2. Vobiz 131049 ecosystem-cap backoff, template-ID caching, 120s fallback dedup & owner re-engagement reset
3. WebAppChannel Mission Control v2 endpoints (`/app/api/mission`, `/app/api/shadow/{id}/dismiss`,
   `/app/api/microapps/launch`, `/app/api/copilot/installer`) including 401 auth and zero-secret-leak installers
4. `evals.live_generalist` dry-run (15/15) and additive `compute_journal_scorecard` counters
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from evals.live_generalist import run_dry as run_live_generalist_dry
from odysseus.channels.web_app import WebAppChannel
from odysseus.companion import CompanionBridge
from odysseus.door import Door
from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.microapps import LivingMicroAppEngine
from odysseus.kernel.realtime_voice import RealtimeVoiceBroker
from odysseus.kernel.receipts import ExecutionReceiptLedger
from odysseus.kernel.scorecard import compute_journal_scorecard, format_journal_scorecard
from odysseus.kernel.shadow_twin import ShadowTwinEngine
from odysseus.kernel.task_graph import TaskGraphEngine
from odysseus.pages_out import read_html
from odysseus.vobiz import Vobiz


def test_shadow_twin_scan_inbox_uses_two_arg_for_each_account(tmp_path: Path):
    db = UnifiedDB(tmp_path / "st_fix.db")
    try:
        j = Journal(tmp_path / "st_fix.jsonl", echo=False)
        kits_seen: list[str] = []
        drafts: list[dict] = []

        class _MultiAcctApps:
            def __init__(self) -> None:
                self._active = "work"

            async def my_address(self) -> str:
                return f"owner@{self._active}.example"

            async def busy_between(self, _s, _e):
                return []

            async def for_each_account(self, kit: str, fn):
                kits_seen.append(kit)
                out = []
                for acct in ({"id": "a1", "name": "work"}, {"id": "a2", "name": "personal"}):
                    self._active = acct["name"]
                    res = await fn(acct)
                    out.append((acct, res, None))
                return out

            async def messages_for_code(self, _q: str, limit: int = 8, *, verbose: bool = False):
                return [{
                    "messageId": f"m_{self._active}",
                    "threadId": f"t_{self._active}",
                    "sender": f"Alex Rivera <alex@{self._active}.example>",
                    "subject": f"Quick question ({self._active})",
                    "messageText": "Could you share your availability next week?",
                }]

            async def draft_for_code(self, to, subject, body, *, thread_id="", cc=None, account=""):
                rec = {"to": to, "subject": subject, "body": body, "account": account}
                drafts.append(rec)
                return {"ok": True, **rec}

        twin = ShadowTwinEngine(db, "t1", j, apps=_MultiAcctApps(), cooldown_s=0.0)
        res = asyncio.run(twin.scan_inbox(limit=8, notify_owner=False))
        assert kits_seen == ["gmail"]
        assert res["checked"] == 2
        assert res["staged"] == 2
        assert {d["account"] for d in drafts} == {"a1", "a2"}
        assert {d["account"] for d in twin.list_drafts(status="staged")} == {"work", "personal"}
    finally:
        db.close()


async def test_vobiz_131049_backoff_dedup_and_reset(tmp_path: Path):
    j = Journal(tmp_path / "v131049.jsonl", echo=False)
    conv = SimpleNamespace(_gate=SimpleNamespace(_timeout_s=60.0), _gate_pending=None)
    calls: list[dict] = []
    tg_msgs: list[str] = []
    now = [1000.0]

    async def http(method, url, body):
        calls.append(body)
        if body.get("type") == "template":
            return 200, {"message_uuid": f"tpl_msg_{len(calls)}"}
        return 200, {"message_uuid": f"txt_msg_{len(calls)}"}

    async def tg_send(text: str) -> None:
        tg_msgs.append(text)

    v = Vobiz(
        conv, j, http, auth_id="a1", channel_id="ch1", number="+15550001111",
        owner_number="+15559990000", secret="sec", owner_id=1,
        on_delivery_failed=tg_send, clock=lambda: now[0],
    )
    v.template = "assistant_update"
    v.template_lang = "en"

    # 1. Send message -> 131047 triggers template reopen and caches tpl_msg_2
    chat = v.chat()
    await chat.send("Important update")
    v._check_async_131047([{"id": "txt_msg_1", "status": "failed", "errors": [{"code": 131047, "title": "Re-engagement message"}]}])
    await asyncio.sleep(0.05)
    assert [c["type"] for c in calls] == ["text", "template", "text"]
    assert "tpl_msg_2" in v._sent_cache

    # 2. Async 131049 on template ID pauses templates 6h and falls back to Telegram
    v._check_async_131047([{"id": "tpl_msg_2", "status": "failed", "errors": [{"code": 131049, "title": "This message was not delivered to maintain healthy ecosystem engagement."}]}])
    await asyncio.sleep(0.05)
    assert tg_msgs == ["Important update"]
    assert v._template_paused_until > now[0] + 5 * 3600
    assert any(r.get("kind") == "wa_131049_recovered" for r in j.read())

    # 3. Duplicate fallback within 120s is suppressed
    await v._deliver_fallback("Important update", event_kind="wa_131047_recovered")
    assert tg_msgs == ["Important update"]

    # 4. Subsequent 131047 during 6h pause skips template and goes straight to Telegram
    before_calls = len(calls)
    await chat.send("Second distinct update")
    v._check_async_131047([{"id": f"txt_msg_{len(calls)}", "status": "failed", "errors": [{"code": 131047, "title": "Re-engagement message"}]}])
    await asyncio.sleep(0.05)
    assert len(calls) == before_calls + 1  # only the initial text send, NO template retry
    assert tg_msgs == ["Important update", "Second distinct update"]

    # 5. Valid owner message resets pause window
    v._person = lambda _m: (1, "15559990000", conv)
    v._late = lambda _m: False
    await v._handle({"id": "in_1", "type": "text", "from": "15559990000", "text": {"body": "hello"}})
    assert v._template_paused_until == 0.0


def test_webapp_mission_control_endpoints_and_installer(tmp_path: Path):
    db = UnifiedDB(tmp_path / "mc.db")
    try:
        j = Journal(tmp_path / "mc.jsonl", echo=False)
        shelf = Shelf(tmp_path / "shelf")
        led = ExecutionReceiptLedger(db, "1", j)
        led.record("mail_draft", {"to": "a@example.com"}, "Draft ok", action_summary="Drafted reply")

        tg = TaskGraphEngine(db, "1", j, receipts=led)
        g = tg.create_plan("Relocate", "Move plan", [
            {"node_id": "a", "title": "Compare cities"},
            {"node_id": "b", "title": "Book flights", "depends_on": ["a"]},
        ])
        tg.record_node_outcome(g["graph_id"], "a", {"content": "done"})

        class _Apps:
            async def my_address(self):
                return "owner@example.com"

            async def busy_between(self, _s, _e):
                return []

            async def draft_for_code(self, to, subject, body, *, thread_id="", cc=None, account=""):
                return {"ok": True, "to": to, "subject": subject, "body": body}

        twin = ShadowTwinEngine(db, "1", j, apps=_Apps(), cooldown_s=0.0)
        asyncio.run(twin.process_messages([{
            "messageId": "m1", "threadId": "t1", "sender": "Sam Lee <sam@acme.example>",
            "subject": "Lunch Thursday?", "messageText": "Want to grab lunch on Thursday?",
        }]))
        drafts = twin.list_drafts(status="staged")
        assert len(drafts) == 1

        ma = LivingMicroAppEngine(j, shelf=shelf)
        vb = RealtimeVoiceBroker(j, gemini_api_key="gm-secret-not-in-installer")
        cb = CompanionBridge("SUPER_SECRET_COMPANION_TOKEN", j)

        class _Conv:
            async def handle(self, *_a, **_kw):
                pass

        async def _run():
            ch = WebAppChannel(
                "webtok", 1, _Conv(), j,
                voice_broker=vb, receipts=led, task_graph=tg, shadow_twin=twin,
                microapps=ma, companion=cb, public_url="https://odysseus.example",
            )
            app = web.Application()
            door = Door()
            unsub = ch.attach(door)
            app.router.add_route("*", "/{tail:.*}", door._handle)
            async with TestClient(TestServer(app)) as cli:
                # 401 fail-closed checks
                assert (await cli.get("/app/api/mission")).status == 401
                assert (await cli.post("/app/api/shadow/x/dismiss")).status == 401
                assert (await cli.post("/app/api/microapps/launch", json={"kind": "comparison_matrix"})).status == 401
                assert (await cli.get("/app/api/copilot/installer?os=windows")).status == 401

                hdr = {"Authorization": "Bearer webtok"}
                r_m = await cli.get("/app/api/mission", headers=hdr)
                assert r_m.status == 200
                dm = await r_m.json()
                assert dm["chain_verification"]["ok"] is True
                assert len(dm["receipts"]) >= 1
                assert dm["task_plans"][0]["verified_count"] == 1
                assert dm["task_plans"][0]["total_count"] == 2
                assert len(dm["shadow_drafts"]) == 1
                assert len(dm["microapp_kinds"]) == 7
                assert "desktop_copilot" in dm["voice_copilot"]

                # Dismiss shadow draft (never sends email)
                did = dm["shadow_drafts"][0]["id"]
                r_dis = await cli.post(f"/app/api/shadow/{did}/dismiss", headers=hdr)
                assert r_dis.status == 200 and (await r_dis.json())["ok"] is True
                assert twin.list_drafts(status="staged") == []

                # Micro-app launcher: valid returns CSP-clean HTML, invalid returns 400
                r_bad = await cli.post("/app/api/microapps/launch", headers=hdr, json={"kind": "bogus"})
                assert r_bad.status == 400
                r_app = await cli.post("/app/api/microapps/launch", headers=hdr, json={"kind": "comparison_matrix", "title": "Monitors"})
                assert r_app.status == 200
                da = await r_app.json()
                assert da["file_id"] and read_html(da["html"])[2] == 0

                # Installer downloads: zero secret leak!
                for os_name, ext in (("windows", "odysseus-copilot.ps1"), ("macos", "odysseus-copilot.command")):
                    r_ins = await cli.get(f"/app/api/copilot/installer?os={os_name}", headers=hdr)
                    assert r_ins.status == 200
                    assert ext in (r_ins.headers.get("Content-Disposition") or "")
                    txt = await r_ins.text()
                    assert "--copilot --hotkey" in txt
                    assert "https://odysseus.example" in txt
                    assert "SUPER_SECRET_COMPANION_TOKEN" not in txt
                    assert "webtok" not in txt
                    assert "gm-secret-not-in-installer" not in txt
            unsub()

        asyncio.run(_run())
    finally:
        db.close()


def test_live_generalist_dry_run_and_scorecard_counters():
    res = run_live_generalist_dry()
    failed = [r for r in res if not r.passed]
    assert len(res) == 15
    assert not failed, f"Canary dry-run failures: {failed}"

    now = time.time()
    sc = compute_journal_scorecard([
        {"ts": now - 10, "kind": "execution_receipt", "status": "verified"},
        {"ts": now - 9, "kind": "realtime_voice", "action": "session_start"},
        {"ts": now - 8, "kind": "wa_131047_recovered", "via": "template"},
        {"ts": now - 7, "kind": "wa_131049_recovered", "via": "fallback"},
        {"ts": now - 6, "kind": "error", "where": "proactive.shadow_twin", "error": "TypeError"},
    ], now_ts=now)
    assert sc["receipts_recorded"] == 1
    assert sc["voice_sessions"] == 1
    assert sc["wa_131047_recovered"] == 1
    assert sc["wa_131049_recovered"] == 1
    assert sc["shadow_twin_errors"] == 1
    formatted = format_journal_scorecard(sc, days=7)
    assert "Generalist & Recovery" in formatted
