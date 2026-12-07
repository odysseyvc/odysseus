"""Tests for WhatsApp-First Core Product Upgrades:
- Native Meta typing indicators/read receipts, interactive list/button pickers, and 24h template re-open
- Vobiz + TypedAnswers non-stalling approval clarification hint ('Yes for Aaryaman')
- Real read-only Life Sweep signal collector (Gmail unread + Calendar clashes + unanswered RSVPs)
- WhatsApp/Telegram-native /sweep, /trust, and /meet commands in Conversation.handle()
- Fast/Deep model-tier routing via select_turn_model & StatelessAgentRunner
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from odysseus.config import Settings, load
from odysseus.conversation import Conversation
from odysseus.journal import Journal, Ledger
from odysseus.kernel.bundles import ActionBundleEngine
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.onboarding import OnboardingConcierge, collect_live_signals
from odysseus.kernel.runtime import LLMResponse, StatelessAgentRunner, ToolCall, select_turn_model
from odysseus.typed import TypedAnswers
from odysseus.vobiz import Vobiz
from odysseus.whatsapp import WhatsApp


def _wa_signed(secret: str, payload: dict[str, Any]) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, sig


def _vobiz_signed(secret: str, payload: dict[str, Any]) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, sig


class _RecordingConv:
    def __init__(self) -> None:
        self.texts: list[tuple[int, str]] = []
        self.decisions: list[tuple[int, str, bool, bool]] = []

    async def handle(self, user_id: int, text: str, chat: Any) -> None:
        self.texts.append((user_id, text))

    async def handle_decision(self, user_id: int, aid: str, approved: bool, thread: bool = False) -> str:
        self.decisions.append((user_id, aid, approved, thread))
        return "Approved." if approved else "Declined."


def test_whatsapp_typing_template_reopen_and_interactive_choose(tmp_path: Path):
    async def _run():
        journal = Journal(tmp_path / "j.jsonl")
        posted: list[tuple[str, str, Any]] = []
        window_open = [False]

        async def _http(method: str, url: str, body: Any) -> tuple[int, Any]:
            posted.append((method, url, body))
            btype = (body or {}).get("type") if isinstance(body, dict) else None
            if btype == "template":
                window_open[0] = True
                return 200, {"messages": [{"id": "wamid.tpl"}]}
            if btype == "text" and not window_open[0] and (body or {}).get("status") != "read":
                return 400, {"error": {"code": 131047, "message": "Re-engagement message outside 24 hour window"}}
            return 200, {"messages": [{"id": "wamid.ok"}]}

        conv = _RecordingConv()
        wa = WhatsApp(
            conv, journal, _http,
            phone_id="pn_1", owner_number="+919999999999",
            app_secret="sec", verify_token="ver", owner_id=7,
        )
        wa.template = "assistant_update"
        wa.template_lang = "en"

        chat = wa.chat()
        chat.heard_id = "wamid.inbound1"
        await chat.mark_typing()
        assert posted[-1][2] == {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": "wamid.inbound1",
            "typing_indicator": {"type": "text"},
        }

        # Closed 24h window -> automatically opens via template, then sends text!
        await chat.send("Your morning sweep is ready.")
        assert window_open[0] is True
        types_sent = [p[2].get("type") for p in posted[-2:]]
        assert types_sent == ["template", "text"]

        # Choose <= 3 -> reply buttons; > 3 -> list menu
        await chat.choose("Pick a slot:", [("opt:1", "Thu 3pm"), ("opt:2", "Fri 11am")])
        assert posted[-1][2]["interactive"]["type"] == "button"

        await chat.choose("Pick a tier:", [(f"opt:{i}", f"Option {i}") for i in range(5)])
        assert posted[-1][2]["interactive"]["type"] == "list"

        # Inbound list_reply with opt: forwards clean choice to conversation
        delivery = {
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "pn_1"},
                        "messages": [{
                            "from": "919999999999",
                            "id": "wamid.lst1",
                            "type": "interactive",
                            "interactive": {
                                "type": "list_reply",
                                "list_reply": {"id": "opt:2", "title": "Fri 11am"},
                            },
                        }],
                    }
                }]
            }]
        }
        status = wa.receive(*_wa_signed("sec", delivery))
        assert status == 200
        await wa.wait()
        assert conv.texts == [(7, "Fri 11am")]

    asyncio.run(_run())


def test_vobiz_pending_hint_clarifies_without_approving_or_stalling(tmp_path: Path):
    async def _run():
        journal = Journal(tmp_path / "j.jsonl")
        sent: list[dict[str, Any]] = []

        async def _http(method: str, url: str, body: Any) -> tuple[int, Any]:
            sent.append(body)
            return 200, {"message_uuid": "msg_1"}

        conv = _RecordingConv()
        vb = Vobiz(
            conv, journal, _http,
            auth_id="aid", channel_id="cid", number="+911111111111",
            owner_number="+919999999999", secret="vsec", owner_id=7,
        )
        await vb.chat().ask("Send calendar invite to Aaryaman?", "ap_01")

        # User sends 'Yes for Aaryaman' -> MUST clarify cleanly without approving or swallowing
        ev = {
            "event_type": "message.inbound",
            "payload": {
                "entry": [{
                    "changes": [{
                        "value": {
                            "metadata": {"display_phone_number": "911111111111", "phone_number_id": "pn"},
                            "messages": [{"from": "919999999999", "id": "m1", "type": "text", "text": {"body": "Yes for Aaryaman"}}],
                        }
                    }]
                }]
            },
        }
        assert vb.receive(*_vobiz_signed("vsec", ev)) == 200
        await vb.wait()
        assert conv.decisions == []
        assert any("Reply with just YES or NO." in (m.get("text") or {}).get("body", "") for m in sent)

        # Exact YES still approves cleanly
        ev["payload"]["entry"][0]["changes"][0]["value"]["messages"][0] = {
            "from": "919999999999", "id": "m2", "type": "text", "text": {"body": "YES"}
        }
        vb.receive(*_vobiz_signed("vsec", ev))
        await vb.wait()
        assert conv.decisions == [(7, "ap_01", True, False)]

    asyncio.run(_run())


def test_collect_live_signals_and_conversation_whatsapp_commands(tmp_path: Path):
    async def _run():
        fixed_now = datetime(2026, 12, 7, 17, 0, 0)
        old_ms = int((fixed_now - timedelta(hours=36)).timestamp() * 1000)

        class _FakeApps:
            async def messages_for_code(self, query: str, limit: int = 15):
                return [
                    {"id": "m1", "from": "noreply@github.com", "subject": "CI failed", "internalDate": str(old_ms)},
                    {"id": "m2", "from": "Maya Lin <maya@vc.com>", "subject": "Term sheet edits", "internalDate": str(old_ms)},
                ]

            async def events_between(self, start: datetime, end: datetime):
                return [
                    {
                        "id": "e1",
                        "summary": "Founder Sync",
                        "start": {"dateTime": "2026-12-08T14:00:00+05:30"},
                        "end": {"dateTime": "2026-12-08T15:00:00+05:30"},
                        "organizer": {"displayName": "Aaryaman", "email": "a@fund.vc"},
                        "attendees": [{"email": "me@fund.vc", "self": True, "responseStatus": "needsAction"}],
                    },
                    {
                        "id": "e2",
                        "summary": "Dentist",
                        "start": {"dateTime": "2026-12-08T14:30:00+05:30"},
                        "end": {"dateTime": "2026-12-08T15:15:00+05:30"},
                    },
                ]

        signals = await collect_live_signals(_FakeApps(), now=lambda: fixed_now)
        # Automated noreply sender filtered out!
        assert len(signals["threads"]) == 1 and signals["threads"][0]["from"] == "Maya Lin <maya@vc.com>"
        assert signals["threads"][0]["age_hours"] >= 35
        assert len(signals["unanswered_invites"]) == 1 and signals["unanswered_invites"][0]["title"] == "Founder Sync"

        journal = Journal(tmp_path / "j.jsonl")
        db = UnifiedDB(tmp_path / "odysseus.db")
        bundles = ActionBundleEngine(db, "7", journal)
        onboarding = OnboardingConcierge(
            db, journal, tenant_id="7", bundles=bundles,
            async_signal_collector=lambda _tid: collect_live_signals(_FakeApps(), now=lambda: fixed_now),
            public_url="https://bot.odysseus.example",
        )

        class _DummyRunner:
            session_id = "s1"
            context_tokens = 0
            lost_session = False
            compacted = False
            stuck_why = ""
            resumed = False
            estimate = 0.0
            def within(self, *_a): pass
            async def stop(self): return False
            async def reset(self): pass
            async def forget_session(self): pass
            async def park(self): return False

        settings = load(env={"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "7", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_DATA_DIR": str(tmp_path)})
        conv = Conversation(settings, journal, Ledger(journal), _DummyRunner(), None, now=lambda: fixed_now)
        conv.onboarding = onboarding

        replies: list[str] = []

        class _FakeChat:
            async def send(self, text: str) -> None:
                replies.append(text)

        chat = _FakeChat()
        await conv.handle(7, "/sweep", chat)
        assert "Maya Lin" in replies[-1] and "Founder Sync" in replies[-1] and "Ready 1-Tap Bundle" in replies[-1]

        await conv.handle(7, "/trust 2", chat)
        assert "Tier 2 — Chief of Staff" in replies[-1]
        assert onboarding.get_state()["trust"]["tier"] == 2

        await conv.handle(7, "/meet debarun", chat)
        assert "https://bot.odysseus.example/meet/debarun" in replies[-1]
        db.close()

    asyncio.run(_run())


def test_fast_deep_model_tier_routing_and_runner_escalation(tmp_path: Path):
    m_hi, t_hi = select_turn_model("Hey", default_model="claude-opus-5-5", fast_model="claude-sonnet-5-5", turn=1)
    assert (m_hi, t_hi) == ("claude-sonnet-5-5", "fast")

    m_follow, t_follow = select_turn_model("Only give me the ones that are Unisex", default_model="claude-opus-5-5", fast_model="claude-sonnet-5-5", turn=1)
    assert (m_follow, t_follow) == ("claude-sonnet-5-5", "fast")

    m_deep, t_deep = select_turn_model("Research 12 mechatronics jobs in India and rank them by pay", default_model="claude-opus-5-5", fast_model="claude-sonnet-5-5", turn=1)
    assert (m_deep, t_deep) == ("claude-opus-5-5", "deep")

    m_img, t_img = select_turn_model("What is this?", default_model="claude-opus-5-5", fast_model="claude-sonnet-5-5", has_images=True, turn=1)
    assert (m_img, t_img) == ("claude-opus-5-5", "deep")

    m_t2, t_t2 = select_turn_model("Hey", default_model="claude-opus-5-5", fast_model="claude-sonnet-5-5", turn=2)
    assert (m_t2, t_t2) == ("claude-opus-5-5", "deep")

    # End-to-end check inside StatelessAgentRunner
    db = UnifiedDB(tmp_path / "odysseus.db")
    journal = Journal(tmp_path / "j.jsonl")
    seen_models: list[str] = []

    class _RecordingProvider:
        def __init__(self) -> None:
            self.n = 0

        async def complete(self, *, model, system, messages, tools, max_tokens=4096, on_delta=None):
            self.n += 1
            seen_models.append(model)
            if self.n == 1:
                return LLMResponse(text="", tool_calls=[ToolCall(id="c1", name="x", arguments={})], stop_reason="tool_use", raw_content=[{"type": "tool_use", "id": "c1", "name": "x", "input": {}}])
            return LLMResponse(text="Done.", stop_reason="end_turn")

    s = load(env={
        "TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1",
        "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_MODEL": "claude-opus-5-5",
        "ODYSSEUS_FAST_MODEL": "claude-sonnet-5-5",
        "ODYSSEUS_RUNTIME": "stateless",
    })
    assert s.fast_model == "claude-sonnet-5-5"
    runner = StatelessAgentRunner(s, journal, None, persist=False, db=db, provider=_RecordingProvider())
    out = asyncio.run(runner.run("What's on my list?", lambda _t: asyncio.sleep(0)))
    assert out.status == "done"
    # Turn 1 uses fast_model; Turn 2 (after tool call) automatically escalates to default_model!
    assert seen_models == ["claude-sonnet-5-5", "claude-opus-5-5"]
    db.close()
