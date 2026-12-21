"""Unit tests for Track B: warm E2B pause/resume pool, durable async handoffs, and real-time Google push."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import types
from types import SimpleNamespace

import pytest

from odysseus.config import Settings
from odysseus.conversation import Conversation, is_heavy_request
from odysseus.journal import Journal, Ledger
from odysseus.kernel.anticipate import AnticipationEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.durable import DurableRunJournal
from odysseus.kernel.event_bus import EventBus
from odysseus.kernel.google.triggers import GooglePushRenewalDaemon
from odysseus.kernel.proactive import ProactiveDaemon
from odysseus.kernel.providers.base import LLMResponse
from odysseus.kernel.runtime import StatelessAgentRunner
from odysseus.sandbox import E2B


def _settings(tmp_path, **kw):
    defaults = dict(
        telegram_token="t",
        owner_id=1,
        anthropic_api_key="k",
        exa_api_key="e",
        data_dir=tmp_path,
        runtime="stateless",
        tool_routing=False,
        async_heavy_handoff=True,
    )
    defaults.update(kw)
    return Settings(**defaults)


class _FakeBox:
    def __init__(self, sid: str):
        self.sandbox_id = sid
        self.timeouts = []
        self.paused = 0
        self.killed = 0
        self.bg_cmds = []
        self.code_runs = []
        self.files = SimpleNamespace(
            write=self._write,
            list=self._list,
            read=self._read,
        )
        self.commands = SimpleNamespace(run=self._run_cmd)

    async def _write(self, path, data):
        return None

    async def _list(self, path):
        return []

    async def _read(self, path, format="bytes"):
        return b""

    async def _run_cmd(self, cmd, background=False, timeout=0):
        self.bg_cmds.append((cmd, background))
        return SimpleNamespace(stdout="", stderr="")

    async def set_timeout(self, t):
        self.timeouts.append(t)

    async def run_code(self, code, timeout=0):
        self.code_runs.append(code)
        return SimpleNamespace(error=None, logs=SimpleNamespace(stdout=["ok"], stderr=[]), text="", results=[])

    async def pause(self):
        self.paused += 1

    async def kill(self):
        self.killed += 1


def test_e2b_pause_resume_pool_and_throttled_warm(tmp_path, monkeypatch):
    created = []
    connected = []
    clock = {"t": 100.0}

    class _FakeAsyncSandbox:
        @staticmethod
        async def create(**kw):
            box = _FakeBox(f"sbx_{len(created) + 1}")
            created.append((box, kw))
            return box

        @staticmethod
        async def connect(sid, timeout=0, api_key=""):
            box = _FakeBox(sid)
            connected.append((sid, timeout))
            return box

    fake_mod = types.ModuleType("e2b_code_interpreter")
    fake_mod.AsyncSandbox = _FakeAsyncSandbox
    monkeypatch.setitem(sys.modules, "e2b_code_interpreter", fake_mod)

    sf = tmp_path / "offline_sandbox.json"
    sbx1 = E2B("key", template="ody-docs", keep_s=300, clock=lambda: clock["t"], state_file=sf, owner="1")

    # First warm creates air-gapped pause-on-timeout VM, persists id, and runs WARM_CMD
    assert asyncio.run(sbx1.warm()) is True
    assert len(created) == 1
    assert created[0][1]["allow_internet_access"] is False
    assert created[0][1]["lifecycle"] == {"on_timeout": "pause"}
    assert json.loads(sf.read_text(encoding="utf-8"))["id"] == "sbx_1"
    assert created[0][0].bg_cmds

    # Hot warm immediately returns True without recreating
    assert asyncio.run(sbx1.warm()) is True
    assert len(created) == 1

    # Closing pauses instead of killing when state_file is set
    asyncio.run(sbx1.close())
    assert created[0][0].paused == 1
    assert created[0][0].killed == 0

    # New instance after restart reconnects to paused VM and runs CLEAR_CODE before code
    sbx2 = E2B("key", template="ody-docs", keep_s=300, clock=lambda: clock["t"] + 10.0, state_file=sf, owner="1")
    ran = asyncio.run(sbx2.run("print(1)", [], 30))
    assert ran.error == ""
    assert connected and connected[0][0] == "sbx_1"
    assert len(created) == 1

    # Throttle skips rapid warm after close when within 60s
    sbx3 = E2B("key", template="", keep_s=300, clock=lambda: clock["t"], state_file=tmp_path / "s2.json", owner="1")
    assert asyncio.run(sbx3.warm()) is True
    asyncio.run(sbx3.close())
    clock["t"] += 15.0
    assert asyncio.run(sbx3.warm()) is False


def test_runtime_speculative_sandbox_warmer(tmp_path):
    s = _settings(tmp_path)
    j = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "odysseus.db")
    warmed = {"n": 0}

    async def _warm():
        warmed["n"] += 1
        return True

    class _DoneProvider:
        async def complete(self, *, model, system, messages, tools, **kw):
            return LLMResponse(text="Ok.", tool_calls=[], stop_reason="end_turn")

    runner = StatelessAgentRunner(s, j, [], db=db, provider=_DoneProvider(), tenant_id="1", sandbox_warmer=_warm)

    async def _case():
        await runner.run("Say hello", lambda _t: asyncio.sleep(0))
        await asyncio.sleep(0.05)
        assert warmed["n"] == 0
        await runner.run("Generate a polished PDF memo for this startup", lambda _t: asyncio.sleep(0))
        await asyncio.sleep(0.05)
        assert warmed["n"] == 1

    asyncio.run(_case())


def test_is_heavy_request_and_durable_bg_recovery(tmp_path):
    assert is_heavy_request("Build an IC pack for Acme Robotics") is True
    assert is_heavy_request("Go through all my emails for Friday Review") is True
    assert is_heavy_request("Make a PDF summary of this quarter") is True
    assert is_heavy_request("Run founder backfill over the last 6 months") is True
    assert is_heavy_request("/status") is False
    assert is_heavy_request("hi there") is False

    s = _settings(tmp_path)
    j = Journal(tmp_path / "j.jsonl")
    db = UnifiedDB(tmp_path / "odysseus.db")
    durable = DurableRunJournal(db, "1", j)
    ledger = Ledger(j)

    # Simulate an abandoned bg_handoff from prior crash
    stale = durable.start_run("Prepare Friday Review IC pack", kind="bg_handoff")

    class _StubRunner:
        estimate = 0.0
        session_id = None
        compacted = False
        lost_session = False

        async def run(self, *a, **kw):
            return SimpleNamespace(status="done", text="Finished.", cost_usd=0.0, turns=1, first_word_s=0.1, tokens={})

    conv = Conversation(s, j, ledger, _StubRunner(), worker=[_StubRunner()], durable=durable)
    recovered = conv.recover_interrupted_bg()
    assert len(recovered) == 1 and recovered[0]["run_id"] == stale["run_id"]
    assert not [r for r in durable.incomplete_runs() if r["run_id"] == stale["run_id"]]


def test_event_bus_google_pubsub_and_calendar_webhooks(tmp_path):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    db = UnifiedDB(tmp_path / "odysseus.db")
    j = Journal(tmp_path / "j.jsonl")
    bus = EventBus(db, "1", j, secret_token="push-secret-123")
    seen = []

    async def _sub(evt):
        seen.append(evt)

    bus.subscribe(_sub)

    class _FakeDoor:
        def __init__(self):
            self.routes = {}

        def route(self, method, path, handler):
            self.routes[(method, path)] = handler

    door = _FakeDoor()
    bus.attach(door)

    app = web.Application()
    for (method, path), handler in door.routes.items():
        app.router.add_route(method, path, handler)

    async def _run():
        async with TestClient(TestServer(app)) as cli:
            # Unauthorized rejected
            r401 = await cli.post("/webhook/google-push", json={})
            assert r401.status == 401

            # Google Calendar sync handshake
            rsync = await cli.post(
                "/webhook/google-push",
                headers={"X-Goog-Channel-Token": "push-secret-123", "X-Goog-Resource-State": "sync"},
            )
            assert rsync.status == 200
            assert (await rsync.json())["sync"] is True
            assert len(seen) == 0

            # Google Calendar delta event
            rcal = await cli.post(
                "/webhook/google-push",
                headers={
                    "X-Goog-Channel-Token": "push-secret-123",
                    "X-Goog-Resource-State": "exists",
                    "X-Goog-Channel-ID": "ch1",
                    "X-Goog-Message-Number": "42",
                },
            )
            assert rcal.status == 200
            assert seen[-1]["event_type"] == "calendar_delta"

            # Google Cloud Pub/Sub Gmail push
            inner = json.dumps({"emailAddress": "owner@example.test", "historyId": "99001"}).encode("utf-8")
            b64 = base64.urlsafe_b64encode(inner).decode("ascii").rstrip("=")
            rpub = await cli.post(
                "/webhook/google-push?token=push-secret-123",
                json={"message": {"data": b64, "messageId": "m1"}, "subscription": "projects/p/subscriptions/s"},
            )
            assert rpub.status == 200
            body = await rpub.json()
            assert body["accepted"] is True
            assert seen[-1]["event_type"] == "mail_delta"
            assert seen[-1]["payload"]["historyId"] == "99001"
            assert seen[-1]["payload"]["emailAddress"] == "owner@example.test"

    asyncio.run(_run())


def test_proactive_debounced_push_scan_and_renewal_daemon(tmp_path):
    db = UnifiedDB(tmp_path / "odysseus.db")
    j = Journal(tmp_path / "j.jsonl")
    ant = AnticipationEngine(db, "1", j)
    scans = {"n": 0}

    async def _collector():
        scans["n"] += 1
        return {"events": [], "urgent_mail": [], "goals": [], "owed": []}

    pd = ProactiveDaemon(db, "1", ant, j, signal_collector=_collector)
    pd.push_debounce_s = 60.0

    # Bare Gmail push delta triggers debounced scan_once instead of emitting raw mail_delta card
    r1 = asyncio.run(pd.handle_event({"event_type": "mail_delta", "source": "gmail_push", "payload": {"historyId": "1"}}))
    assert r1 == {"triggered_scan": True, "event_type": "mail_delta", "result": r1["result"]}
    assert scans["n"] == 1
    assert pd.list_open_offers() == []

    r2 = asyncio.run(pd.handle_event({"event_type": "calendar_delta", "source": "gcal_push", "payload": {"resource_state": "exists"}}))
    assert r2["debounced"] is True
    assert scans["n"] == 1

    # GooglePushRenewalDaemon registers both Gmail & Calendar watches
    req_log = []

    class _FakeDirect:
        configured = True

        def _list_rows(self):
            return [{"id": "acct1"}]

        def _get_token_for(self, aid):
            return "tok"

        def _req(self, method, url, tok, json=None):
            req_log.append((method, url, json))
            return {"historyId": "123", "id": "cid1", "resourceId": "rid1", "expiration": "9999"}

    daemon = GooglePushRenewalDaemon(
        _FakeDirect(),
        j,
        gmail_topic="projects/p/topics/gmail",
        calendar_webhook_url="https://bot.example.test/webhook/google-push",
        channel_token="push-secret-123",
    )
    res = asyncio.run(daemon.renew_once())
    assert len(res["gmail"]) == 1 and len(res["calendar"]) == 1 and not res["errors"]
    assert any(r.get("kind") == "google_push_renew" and r.get("gmail") == 1 and r.get("calendar") == 1 for r in j.read())
