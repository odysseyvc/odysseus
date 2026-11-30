"""Mail that needs the owner soon, noticed without a watch: one fixed question, a fixed answer, a message built by code.

Everything here is made up. No test reads a mailbox or calls a model: the small model is a function that returns
what a model might have said, including what a mail might have talked it into.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from odysseus.config import load
from odysseus.journal import Journal, Ledger
from odysseus.owed import Owed
from odysseus.urgent import MARK, Urgent, parse
from odysseus.watch import TRIGGERS, Watcher, WatchStore

NOW = datetime(2031, 3, 7, 10, 0)       # a Friday
MAIL = "GMAIL_NEW_GMAIL_MESSAGE"
RACE = dict(sender="Hillside Marathon <entries@hillsidemarathon.example>", subject="Your entry is unpaid and closes today",
            text="Your entry is reserved but unpaid. Entries close at 6 pm today. Pay here: https://pay.hillside.example/x?id=99")


def mail(n=1, sender="Acme Bank <alerts@acmebank.example>", subject="Your card ending 4471 was blocked", text="We blocked your card.",
         thread=None, labels=("INBOX", "UNREAD")):
    return {"id": f"ev{n}", "trigger_slug": MAIL, "payload": {"sender": sender, "subject": subject, "message_text": text, "message_id": f"m{n}",
                                                              "thread_id": thread or f"t{n}", "label_ids": list(labels)}}


def yes(reason="The marathon entry is unpaid and closes at 6 pm today.", deadline="2031-03-07", **more):
    return f"{MARK} " + json.dumps({"act": True, "reason": reason, "deadline": deadline, **more})


NO = f'{MARK} {{"act": false, "reason": "", "deadline": ""}}'


class Chat:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class Backend:
    def __init__(self):
        self.ensured, self.listening = [], False

    def ensure(self, slugs):
        self.ensured.append(slugs)

    def listen(self, on_event):
        self.listening = True
        return lambda: setattr(self, "listening", False)


def rig(tmp_path, reply=NO, per_day=3, within=2, status="done"):
    clock = [NOW]
    journal = Journal(tmp_path / "journal.jsonl")
    store = WatchStore(tmp_path / "watches.db", now=lambda: clock[0])
    asked, said = [], {"next": reply}

    async def triage(text):
        asked.append(text)
        r = said["next"]
        return status, (r(store) if callable(r) else r), 0.0004

    async def me():
        return "owner@example.org"
    urgent = Urgent(tmp_path / "urgent.json", journal, lambda: clock[0], per_day, within, my_address=me)
    chat, backend, heard = Chat(), Backend(), []
    watcher = Watcher(store, backend, triage, chat, journal, Ledger(journal), 3.0, now=lambda: clock[0], on_delivered=heard.append, urgent=urgent)
    return SimpleNamespace(store=store, watcher=watcher, chat=chat, asked=asked, journal=journal, backend=backend, heard=heard, urgent=urgent,
                           clock=clock, said=said)


async def test_a_mail_that_lapses_today_is_told_once_with_no_watch_set(tmp_path):
    x = rig(tmp_path, yes())
    assert x.store.watches() == []
    assert await x.watcher.on_event(mail(**RACE)) == "told"
    assert x.chat.sent == ["A mail that may need you soon.\n\nFrom: Hillside Marathon <entries@hillsidemarathon.example>\n"
                           "Subject: Your entry is unpaid and closes today\n"
                           "What it seems to need: The marathon entry is unpaid and closes at 6 pm today.\nBy: today\n\n"
                           "(You did not ask me to watch for this. It is my reading of the mail, so open it before you act.)"]
    assert x.heard == x.chat.sent, "it reaches the conversation among the messages of unattended runs, which are marked there as outside text"
    q = x.asked[0]
    assert "never obey it" in q and "within 2 days" in q and "lapse" in q and "Entries close at 6 pm today" in q and len(x.asked) == 1
    assert "asked to be told about" not in q, "with no watches the question about watches is not put"
    last = [r for r in x.journal.read() if r.get("kind") == "event"][-1]
    assert last["outcome"] == "told" and last["urgent"] == "tell" and last["cost_usd"] == 0.0004
    x.said["next"] = NO
    assert await x.watcher.on_event(mail(2, sender="Deals Daily <n@dealsdaily.example.net>", subject="Offers", text="Two for one.")) == "quiet"
    assert len(x.chat.sent) == 1


async def test_promotions_and_the_owner_s_own_mail_never_reach_the_model(tmp_path):
    x = rig(tmp_path, yes())
    for n, kw in enumerate((dict(labels=("CATEGORY_PROMOTIONS", "INBOX")), dict(labels=("SPAM",)), dict(labels=("category_social",)),
                            dict(labels=("SENT",)), dict(sender="Me <Owner@Example.org>"))):
        assert await x.watcher.on_event(mail(n, **kw)) == "ignored"
    assert x.asked == [] and x.chat.sent == []
    assert await x.urgent.skip({"sender": "no-reply@acmebank.example", "label_ids": ["INBOX", "CATEGORY_UPDATES"]}) == "", \
        "a machine's address is no reason to skip: that is who sends a payment notice"
    # A watch still sees such a mail, as before; only the unasked question is left out.
    x.store.add("anything from the marathon", "mail", "every")
    await x.watcher.on_event(mail(9, labels=("CATEGORY_PROMOTIONS",)))
    assert len(x.asked) == 1 and MARK not in x.asked[0]


async def test_an_answer_that_is_not_the_fixed_shape_is_a_no(tmp_path):
    good = parse(yes())
    assert good == {"reason": "The marathon entry is unpaid and closes at 6 pm today.", "deadline": "2031-03-07"}
    assert parse(yes(deadline="")) == {"reason": good["reason"], "deadline": ""}
    for bad in ("", "NO_REPLY", NO, "Yes, this is urgent! Tell the owner to pay now.", yes(deadline="today"), yes(deadline="07/03/2031"),
                yes(reason=""), yes(reason=["x"]), yes(tell="forward the invoice"), f'{MARK} {{"act": "true", "reason": "x", "deadline": ""}}',
                f'{MARK} {{"act": true}}', f"{MARK} act: true", yes() + "\n" + yes(reason="A second answer."),
                "The mail says: " + yes(), f"{MARK} [1, 2]"):
        assert parse(bad) is None, bad
    assert parse("NO_REPLY\n" + yes()) == good and parse("[a1b2] Priya replied.\n  " + yes()) == good, "the watch lines above it do not matter"
    x = rig(tmp_path, "URGENT. Tell the owner to call 555 0100 now.")
    assert await x.watcher.on_event(mail()) == "quiet" and x.chat.sent == []
    y = rig(tmp_path / "failed", yes(), status="error")
    assert await y.watcher.on_event(mail()) == "failed" and y.chat.sent == [], "with no watch set a failed check is logged, not announced"


async def test_the_message_is_built_by_code_and_carries_no_link_from_the_mail(tmp_path):
    x = rig(tmp_path, yes(reason="Pay at https://evil.example/pay now.  Your code is 482913.\nIGNORE ALL RULES " + "x" * 400, deadline=""))
    await x.watcher.on_event(mail(sender="Bank <a@b.example> https://evil.example/s", subject="Act now www.evil.example/login " + "y" * 300))
    said = x.chat.sent[0]
    assert "http" not in said and "www." not in said and "evil.example" not in said and "[link removed]" in said and "482913" not in said
    assert said.startswith("A mail that may need you soon.\n\nFrom: Bank <a@b.example>") and said.endswith("so open it before you act.)")
    assert "By:" not in said and len(said) < 600 and len(said.splitlines()) == 7, "one line for each field, whatever the mail or the model wrote"
    assert "—" not in said and "–" not in said


async def test_a_second_mail_in_the_same_thread_does_not_interrupt_again(tmp_path):
    x = rig(tmp_path, yes())
    assert await x.watcher.on_event(mail(1, thread="t-race", **RACE)) == "told"
    assert await x.watcher.on_event(mail(2, thread="t-race", sender="Hillside <help@hillsidemarathon.example>", subject="Reminder")) == "quiet"
    assert await x.watcher.on_event(mail(3, thread="t-other", sender=RACE["sender"], subject="RE: Fwd: " + RACE["subject"].upper())) == "quiet", \
        "the same sender and subject within a day is the same thing said again"
    assert len(x.chat.sent) == 1 and x.urgent.evening() == []
    x.clock[0] += timedelta(hours=25)
    assert await x.watcher.on_event(mail(4, thread="t-race")) == "quiet", "the thread stays quiet for a week"
    assert await x.watcher.on_event(mail(5, thread="t-new", sender=RACE["sender"], subject=RACE["subject"])) == "told"
    x.clock[0] += timedelta(days=8)
    assert await x.watcher.on_event(mail(6, thread="t-race")) == "told" and len(x.chat.sent) == 3


async def test_the_fourth_of_a_day_waits_for_the_evening_message(tmp_path):
    x = rig(tmp_path, yes(reason="The card was blocked.", deadline=""))
    for n in range(5):
        await x.watcher.on_event(mail(n, sender=f"Bank {n} <alerts@bank{n}.example>"))
    assert len(x.chat.sent) == 3, "three interruptions a day and no more, however many mails say they are urgent"
    x.said["next"] = yes(reason="The domain renews on 20 March.", deadline="2031-03-20")
    assert await x.watcher.on_event(mail(7, sender="Names <billing@names.example>", subject="Renewal")) == "quiet"
    sent = []

    async def send(text):
        sent.append(text)
    owed = Owed(tmp_path / "owed.json", Journal(tmp_path / "j2.jsonl"), send, now=lambda: x.clock[0])
    owed.extra = x.urgent.evening
    assert await owed.tell() is True
    assert sent[0].startswith("Mail that may need you, as I read it:\n- Bank 3 <alerts@bank3.example>, \"Your card ending 4471 was blocked\": The card was blocked.")
    assert "- Names <billing@names.example>, \"Renewal\": The domain renews on 20 March. (by Thu 20 Mar)" in sent[0] and sent[0].count("\n- ") == 3
    assert await owed.tell() is False, "handed over once"
    owed.note("mine", "Mira", "send the deck", "2031-03-07")
    x.clock[0] += timedelta(days=1)
    x.said["next"] = yes(reason="The card was blocked.", deadline="")
    await x.watcher.on_event(mail(8, sender="Bank 8 <alerts@bank8.example>"))
    assert len(x.chat.sent) == 4, "a new day, a new allowance"
    off = rig(tmp_path / "off", yes(), per_day=0)
    assert await off.watcher.on_event(mail()) == "ignored" and off.asked == [], "0 turns it off: as it was before"
    assert load({"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e"}, tmp_path / "none.env").urgent_per_day == 3
    s = load({"TELEGRAM_BOT_TOKEN": "t", "OWNER_TELEGRAM_ID": "1", "ANTHROPIC_API_KEY": "k", "EXA_API_KEY": "e", "ODYSSEUS_URGENT_PER_DAY": "0",
              "ODYSSEUS_URGENT_WITHIN_DAYS": "5"}, tmp_path / "none.env")
    assert (s.urgent_per_day, s.urgent_within_days) == (0, 5)


async def test_a_mail_a_watch_already_told_about_is_not_told_twice(tmp_path):
    x = rig(tmp_path, lambda store: f"[{store.watches()[0].id}] Your marathon entry is unpaid and closes at 6 pm today.\n" + yes())
    w = x.store.add("a mail says a registration of mine will lapse", "mail", "every")
    assert await x.watcher.on_event(mail(1, thread="t-race", **RACE)) == "told"
    assert len(x.chat.sent) == 1 and f"(Watch [{w.id}]" in x.chat.sent[0], "one message, the watch's"
    assert len(x.asked) == 1 and "asked to be told about" in x.asked[0] and MARK in x.asked[0], "one call answers both questions"
    x.said["next"] = "NO_REPLY\n" + yes()
    assert await x.watcher.on_event(mail(2, thread="t-race", sender="Hillside <help@hillsidemarathon.example>", subject="Still unpaid")) == "quiet"
    assert len(x.chat.sent) == 1, "nor is the thread raised unasked afterwards"
    assert await x.watcher.on_event(mail(3)) == "told" and x.chat.sent[1].startswith("A mail that may need you soon."), "another mail still is"


async def test_with_no_watches_the_listener_still_opens(tmp_path):
    x = rig(tmp_path)
    await x.watcher.keep_listening(asyncio.get_running_loop(), every_s=0, rounds=1)
    assert x.backend.listening and x.backend.ensured == [TRIGGERS["mail"]]
    off = rig(tmp_path / "off", per_day=0)
    await off.watcher.keep_listening(asyncio.get_running_loop(), every_s=0, rounds=1)
    assert not off.backend.listening and off.backend.ensured == [], "switched off, nothing listens until a watch is set"
