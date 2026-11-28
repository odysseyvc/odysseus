"""What is owed: promises and waits written down when the owner states them, mail nobody answered, one message a day.

Everything here is made up. No test reads a mailbox or calls a model.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from odysseus import owed as owed_mod
from odysseus.gate import ALLOW, ASK, Gate
from odysseus.journal import Journal
from odysseus.owed import Owed

from test_slice import make, say

NOW = datetime(2031, 3, 7, 18, 30)       # a Friday


def rig(tmp_path, mail=None, clock=None):
    sent = []
    clock = clock or [NOW]

    async def send(text):
        sent.append(text)

    async def messages(query, limit):
        asked.append(query)
        return (mail or {}).get("sent" if "in:sent" in query else "in", [])

    async def me():
        return "owner@example.org"
    asked = []
    o = Owed(tmp_path / "owed.json", Journal(tmp_path / "j.jsonl"), send, now=lambda: clock[0], messages=messages if mail is not None else None, my_address=me)
    return o, sent, clock, asked


def test_a_promise_is_kept_with_its_date_and_saying_it_twice_keeps_one(tmp_path):
    o, *_ = rig(tmp_path)
    a = o.note("mine", "Mira Okafor", "send  the deck", "2031-03-07")
    b = o.note("mine", "mira okafor", "Send the deck", "2031-03-10")
    assert a["id"] == b["id"] and len(o.open()) == 1 and o.open()[0]["due"] == "2031-03-10"
    o.note("theirs", "Ravi", "the numbers", "next week sometime")
    assert o.open()[1]["due"] == "", "a date that is not a date is left out, not guessed"
    assert "The owner said they would:" in o.listing() and "The owner is waiting for:" in o.listing()
    assert o.pop_changes()[0] == "noted that you said you would: send the deck (Mira Okafor), by 2031-03-07" and o.pop_changes() == []
    with pytest.raises(ValueError):
        o.note("mine", "", "  ")


async def test_the_day_s_message_says_what_is_due_late_or_has_waited_and_nothing_else(tmp_path):
    o, sent, clock, _ = rig(tmp_path)
    o.note("mine", "Mira", "send the deck", "2031-03-07")            # today
    o.note("mine", "Theo", "intro to the lab", "2031-03-05")         # two days late
    o.note("mine", "", "renew the lease", "2031-03-20")              # far off: not raised
    o.note("theirs", "Ravi", "the numbers")                          # noted today, no date: too new to chase
    clock[0] = NOW - timedelta(days=5)
    o.note("theirs", "Anya", "the signed form")                      # noted five days ago
    clock[0] = NOW
    assert await o.tell() is True
    said = sent[0]
    assert said.startswith("Open loops today.") and "- send the deck (Mira): due today" in said and "- intro to the lab (Theo): 2 days late" in said
    assert "- the signed form (Anya): 5 days ago" in said and "lease" not in said and "numbers" not in said


async def test_the_same_item_is_not_raised_every_day_and_a_closed_one_never_again(tmp_path):
    o, sent, clock, _ = rig(tmp_path)
    late = o.note("mine", "Theo", "intro to the lab", "2031-03-05")
    assert await o.tell() is True
    clock[0] = NOW + timedelta(days=1)
    assert await o.tell() is False and len(sent) == 1, "nothing new to say, so nothing is sent"
    clock[0] = NOW + timedelta(days=3)
    assert await o.tell() is True and "5 days late" in sent[1]
    assert o.done(late["id"])["state"] == "done" and o.done(late["id"]) is None
    clock[0] = NOW + timedelta(days=9)
    assert await o.tell() is False


async def test_mail_the_owner_sent_and_nobody_answered_is_found_by_code(tmp_path):
    def m(to=None, sender=None, days=0, subject="Hello"):
        return {"to": to, "sender": sender, "subject": subject, "messageTimestamp": (NOW - timedelta(days=days)).isoformat()}
    mail = {"sent": [m(to="Mira <mira@corvid.example>", days=6, subject="Deck and next steps"), m(to="ravi@lantern.example", days=5),
                     m(to="no-reply@shop.example", days=4), m(to="owner@example.org", days=4)],
            "in": [m(sender="Ravi <ravi@lantern.example>", days=2), m(sender="mira@corvid.example", days=8)]}
    o, sent, clock, asked = rig(tmp_path, mail)
    found = await o.unanswered()
    assert found == [{"to": "mira@corvid.example", "subject": "Deck and next steps", "days": 6}], "answered since, a machine, and the owner themselves are left out"
    assert asked[0] == "in:sent newer_than:14d older_than:3d"
    assert await o.tell() is True and 'mira@corvid.example, 6 days ago, subject "Deck and next steps"' in sent[0]
    clock[0] = NOW + timedelta(days=2)
    assert await o.tell() is False, "the same unanswered mail is not raised again two days later"


async def test_a_mailbox_that_fails_does_not_stop_the_rest(tmp_path):
    o, sent, *_ = rig(tmp_path, {})

    async def broken(query, limit):
        raise RuntimeError("the mailbox is away")
    o._messages = broken
    o.note("mine", "Mira", "send the deck", "2031-03-07")
    assert await o.tell() is True and "send the deck" in sent[0]


def test_from_the_owner_s_own_words_it_is_noted_unasked_and_after_reading_others_it_asks(tmp_path):
    o, *_ = rig(tmp_path)
    gate, read = Gate(Journal(tmp_path / "g.jsonl")), []
    o.add_rules(gate, lambda text: list(read))
    args = {"kind": "mine", "who": "Mira", "what": "send the deck", "due": "2031-03-07"}
    assert gate.decide(owed_mod.NOTE, args) == ALLOW and gate.decide(owed_mod.LIST, {}) == ALLOW and gate.decide(owed_mod.DONE, {"id": "x"}) == ALLOW
    read.append("a web page")
    assert gate.decide(owed_mod.NOTE, args) == ASK


async def test_what_was_noted_is_listed_under_the_reply_by_code(tmp_path):
    x = make(tmp_path)
    o, *_ = rig(tmp_path)
    x.conv.owed = o
    h = o.handlers()
    out = await h["owed_note"]({"kind": "theirs", "who": "Ravi", "what": "the numbers"})
    assert "Noted, with the id" in out["content"][0]["text"]
    assert (await h["owed_done"]({"id": "nope"})).get("is_error") and (await h["owed_note"]({"kind": "mine", "what": ""})).get("is_error")
    o.pop_changes()
    o.note("mine", "Mira", "send the deck", "2031-03-07")
    # a task's own notes are listed under its reply; whatever was pending before the task began is not
    await say(x, "hello")
    assert not any("Open loops:" in s for s in x.chat.sent)
