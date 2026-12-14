"""Regression tests for WhatsApp trace audit fixes:
1. Apps mail_each concurrency (EACH_AT_ONCE == 12) + fast model wiring
2. TypedAnswers & Vobiz approval timeout sync with Gate (1800s vs 600s)
3. Vobiz pending_hint short-circuits without queuing spurious conversation turns
4. Vobiz._download logs error on HTTP >= 300
5. Conversation.on_step avoids duplicate 'Reading your mail...' progress bubbles on WhatsApp
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from odysseus import apps as apps_mod
from odysseus import conversation as conversation_mod
from odysseus.agent import Outcome
from odysseus.config import Settings
from odysseus.conversation import Conversation
from odysseus.gate import Gate
from odysseus.journal import Journal, Ledger
from odysseus.memory import MemoryStore
from odysseus.typed import TypedAnswers
from odysseus.vobiz import Vobiz


def _signed(secret: str, event: dict[str, Any]) -> tuple[bytes, str]:
    raw = json.dumps(event).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig


def test_apps_each_at_once_raised():
    assert apps_mod.EACH_AT_ONCE >= 24


def test_typed_answers_and_vobiz_sync_with_gate_timeout(tmp_path: Path):
    now = [1000.0]
    typed = TypedAnswers(lambda: now[0], wait_s=1800.0)
    typed.asked("ap_1", False, "Send invoice email?")
    now[0] += 900.0  # 15 minutes later (past old 600s limit, well inside Gate's 1800s)
    assert typed.answer("yes") == ("ap_1", "y", "Send invoice email?")

    journal = Journal(tmp_path / "j.jsonl")
    gate = Gate(journal, timeout_s=1800.0)

    class _FakeConv:
        def __init__(self) -> None:
            self._gate = gate
            self.texts: list[tuple[int, str]] = []
            self.decisions: list[tuple[int, str, bool, bool]] = []

        async def handle(self, uid: int, text: str, chat: Any) -> None:
            self.texts.append((uid, text))

        async def handle_decision(self, uid: int, aid: str, approved: bool, thread: bool = False) -> str:
            self.decisions.append((uid, aid, approved, thread))
            return "Approved."

    clock = [2000.0]

    async def _http(_method: str, _url: str, _body: Any) -> tuple[int, Any]:
        return 200, {"id": "m_out"}

    conv = _FakeConv()
    vb = Vobiz(
        conv, journal, _http, auth_id="aid", channel_id="cid",
        number="+911111111111", owner_number="+919999999999", secret="sec",
        owner_id=1, clock=lambda: clock[0],
    )
    assert vb._wait_s == 1800.0

    async def _run() -> None:
        await vb.chat().ask("Approve action?", "ap_wa_1")
        clock[0] += 900.0  # 15 minutes later
        ev = {
            "event_type": "message.inbound",
            "payload": {
                "entry": [{
                    "changes": [{
                        "value": {
                            "metadata": {"display_phone_number": "911111111111", "phone_number_id": "pn"},
                            "messages": [{"from": "919999999999", "id": "m1", "type": "text", "text": {"body": "YES"}}],
                        }
                    }]
                }]
            },
        }
        assert vb.receive(*_signed("sec", ev)) == 200
        await vb.wait()

    asyncio.run(_run())
    assert conv.decisions == [(1, "ap_wa_1", True, False)]


def test_vobiz_pending_hint_short_circuits_without_forwarding_and_download_logs_error(tmp_path: Path):
    journal = Journal(tmp_path / "j.jsonl")
    sent_bodies: list[Any] = []

    class _RecordingConv:
        def __init__(self) -> None:
            self._gate = SimpleNamespace(_timeout_s=1800.0)
            self.handled: list[str] = []
            self.decisions: list[Any] = []

        async def handle(self, _uid: int, text: str, _chat: Any) -> None:
            self.handled.append(text)

        async def handle_decision(self, uid: int, aid: str, approved: bool, thread: bool = False) -> str:
            self.decisions.append((uid, aid, approved, thread))
            return "Approved."

    async def _http(method: str, _url: str, body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 404, b""
        sent_bodies.append(body)
        return 200, {"id": "out_1"}

    conv = _RecordingConv()
    vb = Vobiz(
        conv, journal, _http, auth_id="aid", channel_id="cid",
        number="+911111111111", owner_number="+919999999999", secret="sec", owner_id=7,
    )

    async def _run() -> None:
        await vb.chat().ask("Run check?", "ap_2")
        ev = {
            "event_type": "message.inbound",
            "payload": {
                "entry": [{
                    "changes": [{
                        "value": {
                            "metadata": {"display_phone_number": "911111111111", "phone_number_id": "pn"},
                            "messages": [{"from": "919999999999", "id": "m_hint", "type": "text", "text": {"body": "Yes please"}}],
                        }
                    }]
                }]
            },
        }
        assert vb.receive(*_signed("sec", ev)) == 200
        await vb.wait()

        assert conv.decisions == []
        assert conv.handled == [], "'Yes please' during pending approval must not queue a conversation turn"
        assert any("Reply with just YES or NO." in (b.get("text") or {}).get("body", "") for b in sent_bodies)

        vb._line_id = "pn"
        data, sz = await vb._download("bad_media_id")
        assert (data, sz) == (None, 0)

    asyncio.run(_run())
    errs = [r for r in journal.read() if r.get("kind") == "error" and r.get("where") == "vobiz.download"]
    assert errs and errs[-1].get("status") == 404


def test_whatsapp_avoids_duplicate_same_step_progress_bubble(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(conversation_mod, "LONG_CALL_S", 0.04)
    monkeypatch.setattr(conversation_mod, "STILL_EVERY_S", 0.30)

    class _WaMessageChat:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.statuses: list[str] = []

        async def send(self, text: str) -> None:
            self.sent.append(text)

        async def status(self, line: str) -> None:
            self.statuses.append(line)

        async def draft(self, _did: int, _t: str) -> None:
            return None

        async def ask(self, _t: str, _aid: str, thread: bool = False) -> None:
            return None

    class _MailRunner:
        session_id = "s_mail"
        context_tokens = 10
        compacted = False
        stuck_why = ""
        day_room = None
        resumed = False
        estimate = 0.0

        def within(self, _l: Any, _w: Any) -> None:
            return None

        async def forget_session(self) -> None:
            return None

        async def run(self, _p: str, _on_text: Any, _pre: Any = None, *, on_step: Any = None, on_back: Any = None, **_kw: Any) -> Outcome:
            assert on_step is not None and on_back is not None
            await on_step("mail_search", {})
            await on_back()
            await on_step("mail_each", {})
            await asyncio.sleep(0.10)  # longer than LONG_CALL_S=0.04s
            await on_back()
            return Outcome("done", text="All 80 emails checked.")

    journal = Journal(tmp_path / "j.jsonl")
    settings = Settings(telegram_token="t", owner_id=1, exa_api_key="e", anthropic_api_key="k", data_dir=tmp_path, stop_grace_s=0.1)
    conv = Conversation(settings, journal, Ledger(journal), _MailRunner(), MemoryStore(tmp_path / "memory"), gate=Gate(journal))
    chat = _WaMessageChat()

    async def _run() -> None:
        await conv.handle(1, "check my last 80 emails", chat)
        await conv.wait()

    asyncio.run(_run())
    # mail_search sent "Reading your mail..." once; mail_each with the exact same progress line must NOT duplicate it!
    assert chat.statuses == ["Reading your mail..."]
    assert any("All 80 emails checked." in m for m in chat.sent)
