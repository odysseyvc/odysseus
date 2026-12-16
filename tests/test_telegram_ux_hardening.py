"""Unit and dispatcher regressions for Telegram UX hardening (Phase 1)."""
from __future__ import annotations

import asyncio
import io
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Update

from odysseus import fmt, voice
from odysseus.agent import Outcome
from odysseus.config import Settings
from odysseus.journal import Journal, Ledger
from odysseus.kernel.db import UnifiedDB
from odysseus.kernel.onboarding import OnboardingConcierge
from odysseus.peers import Switchboard
from odysseus.people import House, People
from odysseus.telegram import DEFAULT_COMMANDS, NO_PREVIEW, TelegramChat, build_dispatcher, register_commands

from test_slice import OWNER, call, make, result

ME = 42


def _now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


class RichFakeBot:
    def __init__(self, *, retry_once: bool = False, fail_photo: bool = False):
        self.messages: list[dict] = []
        self.photos: list[dict] = []
        self.documents: list[dict] = []
        self.voices: list[dict] = []
        self.actions: list[str] = []
        self.reactions: list[tuple[int, int, str]] = []
        self.drafts: list[dict] = []
        self.commands: list = []
        self.me_calls = 0
        self._retry_pending = retry_once
        self._fail_photo = fail_photo

    def _maybe_retry(self, method_name: str) -> None:
        if self._retry_pending:
            self._retry_pending = False
            raise TelegramRetryAfter(method=method_name, message="Too Many Requests", retry_after=0)

    async def send_message(self, chat_id, text, **kw):
        self._maybe_retry("sendMessage")
        self.messages.append({"chat_id": chat_id, "text": text, **kw})

    async def send_message_draft(self, chat_id, draft_id, **kw):
        self.drafts.append({"chat_id": chat_id, "draft_id": draft_id, **kw})

    async def send_photo(self, chat_id, photo, **kw):
        self._maybe_retry("sendPhoto")
        if self._fail_photo:
            raise TelegramBadRequest(method="sendPhoto", message="IMAGE_PROCESS_FAILED")
        self.photos.append({"chat_id": chat_id, "photo": photo, **kw})

    async def send_document(self, chat_id, document, **kw):
        self._maybe_retry("sendDocument")
        self.documents.append({"chat_id": chat_id, "document": document, **kw})

    async def send_voice(self, chat_id, voice_file, **kw):
        self._maybe_retry("sendVoice")
        self.voices.append({"chat_id": chat_id, "voice": voice_file, **kw})

    async def send_chat_action(self, chat_id, action, **kw):
        self._maybe_retry("sendChatAction")
        self.actions.append(action)

    async def set_message_reaction(self, chat_id, message_id, reaction=None, **kw):
        self.reactions.append((chat_id, message_id, reaction[0].emoji if reaction else ""))

    async def set_my_commands(self, commands, **kw):
        self.commands = list(commands)

    async def get_me(self):
        self.me_calls += 1
        return NS(id=ME, username="odysseus_bot")

    async def me(self):
        return await self.get_me()


async def test_long_reply_hands_off_reply_md_with_correct_args(tmp_path):
    long_body = "\n\n".join(f"Paragraph {i}: " + ("word " * 120) for i in range(35))
    x = make(tmp_path, [[call(1, text=long_body), result(text=long_body)]])
    bot = RichFakeBot()
    chat = TelegramChat(bot, OWNER, message_id=101)
    await x.conv.handle(OWNER, "write the long brief", chat)
    await x.conv.wait()

    assert len(bot.documents) == 1, "replies > 4 parts should hand off reply.md via send_document"
    doc = bot.documents[0]
    assert doc["document"].filename == "reply.md"
    assert doc["document"].data.decode("utf-8").startswith("Paragraph 0:")
    assert "reply.md" in (doc["caption"] or "")


async def test_trust_tier_and_peer_trust_and_at_bot_commands(tmp_path):
    journal = Journal(tmp_path / "journal.jsonl")
    db = UnifiedDB(tmp_path / "odysseus.db")
    onboard = OnboardingConcierge(db, journal, tenant_id=str(OWNER))

    class StubConv:
        def __init__(self):
            self.onboarding = onboard
            self.handled = []

        async def handle(self, user_id, text, chat, **kw):
            cmd = text.strip().split()[0].lower().split("@", 1)[0]
            if cmd in ("/trust", "/tier"):
                parts = text.strip().split(None, 1)
                tier = int(parts[1])
                onboard.update_profile(trust_tier=tier)
                await chat.send(f"Tier set to {tier}")
                return
            self.handled.append(text)
            await chat.send(f"handled:{text}")

    board = Switchboard(state_file=tmp_path / "switchboard.json")
    people = People(tmp_path / "people.json")

    async def build_user(uid):
        return NS(conversation=StubConv(), journal=journal)

    async def link(code):
        return f"https://t.me/odysseus_bot?start={code}"

    house = House(OWNER, people, journal, build_user, link, most=4, board=board, group_file=tmp_path / "group.json")
    house.add(OWNER, await build_user(OWNER))

    sent = []

    class CapChat:
        who = "Owner"

        async def send(self, text):
            sent.append(text)

    await house.handle(OWNER, "/trust", CapChat())
    assert "Nobody else uses this copy" in sent[-1]

    await house.handle(OWNER, "/trust 2", CapChat())
    assert onboard.get_state()["trust"]["tier"] == 2
    assert sent[-1] == "Tier set to 2"

    await house.handle(OWNER, "/tier 3", CapChat())
    assert onboard.get_state()["trust"]["tier"] == 3

    # Real Conversation private command strips @botusername (e.g. /status@odysseus_bot, /help@odysseus_bot)
    x = make(tmp_path / "conv")
    x.conv.onboarding = onboard
    await x.conv.handle(OWNER, "/status@odysseus_bot", x.chat)
    await x.conv.handle(OWNER, "/tier@odysseus_bot 2", x.chat)
    await x.conv.wait()
    assert len(x.clients) == 0, "@bot commands should execute in code, not hit the model"
    assert onboard.get_state()["trust"]["tier"] == 2
    db.close()


async def test_ask_choose_links_use_html_no_preview_and_split_overflow():
    bot = RichFakeBot()
    chat = TelegramChat(bot, OWNER)

    # ask() renders HTML, sets links=False (URL visible), sets NO_PREVIEW
    await chat.ask("**Approve** opening [site](https://a.example/x)?", "ap1", thread=True)
    m = bot.messages[-1]
    assert m["parse_mode"] == "HTML" and m["link_preview_options"] is NO_PREVIEW
    assert "<b>Approve</b>" in m["text"] and "site (https://a.example/x)" in m["text"]

    # choose() splits >4096 bodies and attaches buttons only to the last message, in HTML
    long_choice = "**Morning Brief**\n\n" + "\n\n".join(f"- Item {i}: " + ("text " * 40) for i in range(25))
    await chat.choose(long_choice, "ch1", ["Show calendar", "Dismiss"])
    choice_msgs = bot.messages[1:]
    assert len(choice_msgs) >= 2
    assert all(cm["parse_mode"] == "HTML" and cm["link_preview_options"] is NO_PREVIEW for cm in choice_msgs)
    assert all(len(cm["text"]) <= 4096 for cm in choice_msgs)
    assert "reply_markup" not in choice_msgs[0]
    assert choice_msgs[-1]["reply_markup"].inline_keyboard[0][0].text == "Show calendar"

    # links() uses HTML and NO_PREVIEW
    await chat.links("**Connect** your app", [("Open", "https://auth.example/1")])
    lm = bot.messages[-1]
    assert lm["parse_mode"] == "HTML" and lm["link_preview_options"] is NO_PREVIEW and "<b>Connect</b>" in lm["text"]

    # Dense HTML escaping expansion stays valid HTML (never falls back to plain)
    dense = ("a < b & c > d " * 260).strip()  # ~4160 chars after &lt; / &amp; / &gt; escaping
    before = len(bot.messages)
    await chat.send(dense)
    sent_msgs = bot.messages[before:]
    assert len(sent_msgs) >= 2
    assert all(sm["parse_mode"] == "HTML" and len(sm["text"]) <= 4096 for sm in sent_msgs)


async def test_send_file_photo_bytes_and_retry_after_and_register_commands():
    bot = RichFakeBot(retry_once=True)
    chat = TelegramChat(bot, OWNER)
    await chat.send_file("chart.png", b"\x89PNG\r\n\x1a\nfake", kind="photo", caption="**Weekly** metrics")
    assert len(bot.photos) == 1
    assert bot.photos[0]["parse_mode"] == "HTML" and "<b>Weekly</b>" in bot.photos[0]["caption"]

    # Fallback to send_document if send_photo fails with TelegramBadRequest
    bot2 = RichFakeBot(fail_photo=True)
    await TelegramChat(bot2, OWNER).send_file("bad.png", b"not-an-image", kind="photo", caption="fallback")
    assert len(bot2.photos) == 0 and len(bot2.documents) == 1

    # register_commands sets BotCommand entries
    await register_commands(bot2)
    assert [c.command for c in bot2.commands] == [c for c, _ in DEFAULT_COMMANDS]


async def test_dispatcher_media_metadata_group_cache_and_on_tap_cleanup(monkeypatch):
    bot = Bot(token=f"{ME}:made-up")
    calls = []

    class Heard:
        def is_owner(self, uid):
            return uid == OWNER

        async def handle(self, uid, text, chat, **kw):
            calls.append(("handle", text, chat._message_id, chat.refers, chat.refers_outside))

        async def handle_file(self, uid, data, name, mime, size, caption, chat, **kw):
            calls.append(("file", name, caption, chat._message_id, chat.refers, chat.refers_outside))

        async def handle_voice(self, uid, data, name, size, seconds, chat):
            calls.append(("voice", name, chat._message_id, chat.refers))

        async def handle_decision(self, uid, aid, approved, thread=False):
            return "Approved."

    async def fake_download(file_id, *a, **kw):
        return io.BytesIO(b"OggSdata")

    monkeypatch.setattr(bot, "download", fake_download)
    dp = build_dispatcher(bot, Heard())
    now = _now()
    try:
        # Forwarded photo with reply should preserve message_id, refers, and forwarded taint caption
        u_photo = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 55,
                "date": now,
                "chat": {"id": OWNER, "type": "private"},
                "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
                "forward_origin": {"type": "hidden_user", "date": now, "sender_user_name": "Founder"},
                "reply_to_message": {
                    "message_id": 10, "date": now,
                    "chat": {"id": OWNER, "type": "private"},
                    "from": {"id": ME, "is_bot": True, "first_name": "Bot"},
                    "text": "Earlier thread",
                },
                "photo": [{"file_id": "f1", "file_unique_id": "u1", "width": 10, "height": 10, "file_size": 8}],
                "caption": "Forwarding this deck slide",
            },
        })
        await dp.feed_update(bot, u_photo)

        # Voice reply preserves message_id & refers
        u_voice = Update.model_validate({
            "update_id": 2,
            "message": {
                "message_id": 56,
                "date": now,
                "chat": {"id": OWNER, "type": "private"},
                "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
                "reply_to_message": {
                    "message_id": 55, "date": now,
                    "chat": {"id": OWNER, "type": "private"},
                    "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
                    "text": "Earlier note",
                },
                "voice": {"file_id": "v1", "file_unique_id": "uv1", "duration": 3, "file_size": 8},
            },
        })
        await dp.feed_update(bot, u_voice)
    finally:
        await bot.session.close()

    assert calls[0][0] == "file" and calls[0][3] == 55
    assert "written by Founder" in calls[0][2] and "Earlier thread" in calls[0][4]
    assert calls[1] == ("voice", "voice.ogg", 56, calls[1][3]) and "Earlier note" in calls[1][3]


async def test_on_tap_caption_and_overflow_fallback():
    bot = Bot(token=f"{ME}:made-up")
    edited = []

    class FakeHeard:
        async def handle_decision(self, uid, aid, approved, thread=False):
            return "Approved."

    dp = build_dispatcher(bot, FakeHeard())
    cb_handler = dp.callback_query.handlers[0].callback

    # 1. Caption-only photo message uses edit_caption rather than "None\n\nApproved."
    class CapMsg:
        text = None
        caption = "Checkout screenshot ₹8,450"
        chat = NS(id=OWNER, type="private")

        async def edit_caption(self, **kw):
            edited.append(("caption", kw))

        async def edit_reply_markup(self, **kw):
            edited.append(("markup", kw))

    class Cb1:
        data = "ap:a1:y"
        from_user = NS(id=OWNER)
        message = CapMsg()

        async def answer(self, text=None):
            edited.append(("toast", text))

    await cb_handler(Cb1())
    assert ("caption", {"caption": "Checkout screenshot ₹8,450\n\nApproved.", "parse_mode": None, "reply_markup": None}) in edited

    # 2. >4096 message clears markup rather than leaving stale buttons
    edited.clear()

    class LongMsg:
        text = "x" * 4092
        caption = None
        chat = NS(id=OWNER, type="private")

        async def edit_text(self, *a, **kw):
            raise AssertionError("should not call edit_text when updated > 4096")

        async def edit_reply_markup(self, **kw):
            edited.append(("markup", kw))

    class Cb2:
        data = "ap:a2:n"
        from_user = NS(id=OWNER)
        message = LongMsg()

        async def answer(self, text=None):
            pass

    await cb_handler(Cb2())
    await bot.session.close()
    assert edited == [("markup", {"reply_markup": None})]


async def test_settle_streaming_and_speakable_url_cleanup_and_typing_keepalive(tmp_path):
    assert fmt.settle("Wait ~~removed") == "Wait removed"
    assert fmt.settle("See [the report](https://example.com/a") == "See the report"
    assert voice.speakable("See [the report](https://example.com/a) now.") == "See the report now."
    assert voice.speakable(fmt.plain("See [the report](https://example.com/a) now.")) == "See the report now."
    assert "()" not in voice.speakable("Open [link](https://x.com/y)!")

    # Verify typing() runs immediately and stops cleanly when task completes
    x = make(tmp_path)
    typing_calls = []

    async def fake_typing():
        typing_calls.append("typing")

    x.chat.typing = fake_typing
    await x.conv.handle(OWNER, "hi", x.chat)
    await x.conv.wait()
    await asyncio.sleep(0.05)
    assert len(typing_calls) >= 1


async def test_gate_authority_dictated_message_uses_second_tools_without_attribute_error(tmp_path):
    from odysseus.gate import ALLOW, ASK, Gate

    j = Journal(tmp_path / "gate_j.jsonl")
    g = Gate(j)
    asked: list[str] = []

    async def msg_check(args, _said):
        return {"people": [args["to"]], "subject": args.get("subject", "")}

    g.rule(
        "mail_send",
        ASK,
        describe=lambda a: f"Send email to {a['to']}?",
        floor=True,
        message=msg_check,
    )

    async def fake_judge(said, rules, text, read, **more):
        return {"dictated": "yes"}

    clean_calls: list[str] = []

    async def fake_second(tool, args, text, req):
        return ""

    async def fake_clean(tool, args, text, req):
        clean_calls.append(tool)
        return True

    fake_second.clean = fake_clean
    g.set_authority(fake_judge)
    g.set_second_reader(fake_second, tools=("mail_send",))
    g.begin_task("main", lambda ap: asyncio.sleep(0, result=asked.append(ap.id)), request="Email Mira hi", said=["Email Mira hi"])
    ok = await g._authority("mail_send", {"to": "mira@example.com", "subject": "Hi"})
    assert ok is True and clean_calls == ["mail_send"] and not asked
    errs = [r for r in j.read() if r.get("kind") == "error"]
    assert not errs, f"Unexpected gate error: {errs}"

