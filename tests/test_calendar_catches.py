"""What code notices on the calendar once a day: events that overlap, and an event somebody else put there.

The calendar is a list the test writes. No model is involved anywhere in this.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from odysseus.catches import CalendarCatches, timed
from odysseus.journal import Journal
from odysseus.owed import Owed

NOW = datetime(2031, 3, 7, 18, 30)       # a Friday
ME = {"email": "owner@example.org", "self": True}
PRIYA = {"email": "priya@example.com", "displayName": "Priya Nair"}


def ev(eid, title, day, start, end, by=ME, mine="accepted", **more):
    """A timed event on a day of March 2031, as the calendar gives it."""
    return {"id": eid, "summary": title, "status": "confirmed", "creator": by, "organizer": by,
            "start": {"dateTime": f"2031-03-{day:02d}T{start}:00+05:30"}, "end": {"dateTime": f"2031-03-{day:02d}T{end}:00+05:30"},
            "attendees": [{**ME, "responseStatus": mine}, {"email": "sam@example.org", "responseStatus": "accepted"}], **more}


def all_day(eid, title, day):
    return {"id": eid, "summary": title, "status": "confirmed", "creator": ME, "start": {"date": f"2031-03-{day:02d}"}, "end": {"date": f"2031-03-{day + 1:02d}"}}


def rig(tmp_path, events=(), fails=False):
    clock, calendar, asked, sent = [NOW], list(events), [], []
    journal = Journal(tmp_path / "journal.jsonl")

    async def events_between(start, end):
        asked.append((start, end))
        if fails:
            raise TimeoutError("the calendar did not answer")
        day = lambda e: datetime.fromisoformat((e["start"].get("dateTime") or e["start"]["date"])[:10])
        return [e for e in calendar if start.date() <= day(e).date() < end.date() or start.date() == day(e).date()]

    async def me():
        return "owner@example.org"

    async def send(text):
        sent.append(text)
    catches = CalendarCatches(tmp_path / "catches.json", journal, events_between, lambda: clock[0], me)
    owed = Owed(tmp_path / "owed.json", journal, send, now=lambda: clock[0])
    owed.sections.append(catches.section)
    return SimpleNamespace(clock=clock, calendar=calendar, asked=asked, sent=sent, journal=journal, catches=catches, owed=owed)


async def test_an_overlap_is_listed_once_and_not_again_the_next_day(tmp_path):
    x = rig(tmp_path, [ev("a", "Board call", 10, "10:00", "11:00"), ev("b", "Dentist", 10, "10:30", "11:15"), ev("c", "Lunch", 10, "13:00", "14:00"),
                       ev("d", "Review", 11, "11:00", "12:00"), ev("e", "Stand-up", 11, "12:00", "12:15")])
    assert await x.owed.tell() is True
    assert x.sent == ["On your calendar, these overlap:\n- Mon 10 Mar, 10:00: \"Board call\" and \"Dentist\" (from 10:30)"], \
        "one pair once; events that only touch end to start are not a clash"
    assert len(x.asked) == 7 and x.asked[0] == (NOW, NOW + timedelta(days=1)) and x.asked[-1][1] == NOW + timedelta(days=7)
    x.clock[0] += timedelta(days=1)
    assert await x.owed.tell() is False and len(x.sent) == 1, "the same pair is not raised the next day"
    x.calendar.append(ev("f", "Call with Theo https://meet.example/x", 10, "10:45", "11:30"))
    x.clock[0] += timedelta(days=1)
    await x.owed.tell()
    assert x.sent[1].count("\n- ") == 2 and "\"Board call\" and \"Call with Theo [link removed]\"" in x.sent[1] and "\"Dentist\" and" in x.sent[1], \
        "a new clash with either is said; the old pair is not said again"
    assert "http" not in x.sent[1]
    # Beside the other things the evening message says, it is one more section of the same message.
    x.owed.note("mine", "Mira", "send the deck", "2031-03-09")
    x.calendar.append(ev("g", "Gym", 12, "07:00", "08:00"))
    x.calendar.append(ev("h", "Breakfast", 12, "07:30", "08:30"))
    await x.owed.tell()
    assert x.sent[2].startswith("Open loops today.\n\nYou said you would:") and "On your calendar, these overlap:\n- Wed 12 Mar, 07:00" in x.sent[2]
    assert len(x.sent) == 3


async def test_all_day_and_declined_events_are_ignored(tmp_path):
    events = [ev("a", "Board call", 10, "10:00", "11:00"), all_day("b", "Offsite", 10), ev("c", "Webinar", 10, "10:00", "11:00", mine="declined"),
              ev("d", "Cancelled sync", 10, "10:15", "10:45", status="cancelled"), ev("e", "Maybe", 10, "10:30", "11:30", mine="tentative")]
    assert [r["id"] for r in timed(events)] == ["a", "e"]
    x = rig(tmp_path, events)
    await x.owed.tell()
    assert x.sent == ["On your calendar, these overlap:\n- Mon 10 Mar, 10:00: \"Board call\" and \"Maybe\" (from 10:30)"], \
        "an invitation not yet answered still takes the hour; one declined, cancelled or all day does not"


async def test_a_new_event_from_someone_else_is_listed_once(tmp_path):
    x = rig(tmp_path, [ev("old", "Weekly with Priya", 10, "15:00", "15:30", by=PRIYA)])
    assert await x.owed.tell() is False, "the first check takes stock: what was already there is not news"
    x.calendar += [ev("n1", "Intro: Acme and you", 11, "16:00", "16:30", by=PRIYA), ev("n2", "My own block", 11, "09:00", "09:30"),
                   ev("n3", "No maker given", 12, "09:00", "09:30", by=None), ev("n4", "By my other address", 12, "11:00", "11:30", by={"email": "Owner@Example.org"}),
                   ev("n5", "Series", 12, "14:00", "14:30", by={"email": "ops@example.com"}, recurringEventId="s1"),
                   ev("n6", "Series", 13, "14:00", "14:30", by={"email": "ops@example.com"}, recurringEventId="s1")]
    x.clock[0] += timedelta(days=1)
    assert await x.owed.tell() is True
    assert x.sent == ["New on your calendar, added by someone else:\n- Tue 11 Mar, 16:00: \"Intro: Acme and you\", put there by Priya Nair\n"
                      "- Wed 12 Mar, 14:00: \"Series\", put there by ops@example.com"], \
        "the owner's own, one that does not say who made it, and the later ones of a repeating meeting are left out"
    x.clock[0] += timedelta(days=1)
    assert await x.owed.tell() is False, "said once"
    # An event that was beyond the week at the last check and has only now come into view is not news either.
    x.calendar.append(ev("far", "Quarterly", 17, "10:00", "11:00", by=PRIYA))
    x.clock[0] += timedelta(days=1)
    assert await x.owed.tell() is False and len(x.sent) == 1


async def test_nothing_to_say_means_no_section_and_no_message_by_itself(tmp_path):
    x = rig(tmp_path, [ev("a", "Board call", 10, "10:00", "11:00"), ev("b", "Lunch", 10, "13:00", "14:00")])
    assert await x.catches.section() == "" and await x.owed.tell() is False and x.sent == []
    empty = rig(tmp_path / "empty")
    assert await empty.owed.tell() is False and empty.sent == []
    # A calendar that cannot be read is written in the log and nothing is said; the rest of the message still goes.
    down = rig(tmp_path / "down", [ev("a", "x", 10, "10:00", "11:00"), ev("b", "y", 10, "10:00", "11:00")], fails=True)
    assert await down.owed.tell() is False and down.sent == []
    errors = [r for r in down.journal.read() if r.get("kind") == "error"]
    assert len(errors) == 1 and errors[0]["where"] == "catches.calendar" and len(down.asked) == 1
    down.owed.note("mine", "Mira", "send the deck", "2031-03-07")
    assert await down.owed.tell() is True and "overlap" not in down.sent[0]
    # Not connected: the check is never built, so the evening message is as it always was and nothing is read.
    plain = Owed(tmp_path / "plain.json", Journal(tmp_path / "p.jsonl"), None, now=lambda: NOW)
    assert plain.sections == [] and await plain.digest() == ""
