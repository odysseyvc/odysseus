"""A repeating reminder with an end time and quiet hours: both kept by code, with no model involved.

Everything here is made up. Time is a clock the test moves.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from claude_agent_sdk import PermissionResultAllow

from odysseus.journal import Journal, Ledger
from odysseus.schedule import ScheduleError, ScheduleStore, Scheduler, in_quiet, next_occurrence
from odysseus.tools import SCHEDULE_TOOL, make_gate, make_schedule_handlers

from test_slice import FakeChat

T0 = datetime(2031, 3, 4, 10, 0)      # a Tuesday
TEXT = "You have a presentation"


def rig(tmp_path, clock=None):
    clock = clock or [T0]
    journal = Journal(tmp_path / "journal.jsonl")
    store = ScheduleStore(tmp_path / "schedule.db", now=lambda: clock[0])
    chat = FakeChat()

    async def no_routine(text):
        raise AssertionError("a reminder never runs a model")
    sched = Scheduler(store, chat, journal, Ledger(journal), 3.0, no_routine, now=lambda: clock[0])
    return SimpleNamespace(clock=clock, store=store, chat=chat, sched=sched, journal=journal, at=[])


async def run(x, until: datetime, step=timedelta(minutes=10)):
    """Let time pass in steps, noting when each message left."""
    while x.clock[0] <= until:
        before = len(x.chat.sent)
        await x.sched.tick()
        x.at += [x.clock[0]] * (len(x.chat.sent) - before)
        x.clock[0] += step
    return x.at


async def test_it_fires_hourly_until_the_end_and_is_then_gone(tmp_path):
    x = rig(tmp_path)
    job = x.store.add("reminder", TEXT, "2031-03-04T11:00", "hourly", until="2031-03-04T14:00")
    assert job.until == datetime(2031, 3, 4, 14, 0) and job.quiet is None
    at = await run(x, T0 + timedelta(hours=8))
    assert at == [datetime(2031, 3, 4, h, 0) for h in (11, 12, 13, 14)], "the one at the end itself is sent, and none after"
    assert x.chat.sent == [f"Reminder: {TEXT}"] * 4, "nothing is said about its ending"
    assert x.store.jobs() == [] and x.store.listing() == "(nothing scheduled)"
    assert [r["outcome"] for r in x.store.runs()] == ["delivered"] * 4


async def test_it_skips_the_quiet_hours_and_resumes_after(tmp_path):
    x = rig(tmp_path)
    x.store.add("reminder", TEXT, "2031-03-04T11:00", "hourly", until="2031-03-05T09:00", quiet_from="3:00", quiet_to="09:00")
    at = await run(x, T0 + timedelta(hours=26))
    assert at[0] == datetime(2031, 3, 4, 11, 0) and at[-2:] == [datetime(2031, 3, 5, 2, 0), datetime(2031, 3, 5, 9, 0)]
    assert len(at) == 17 and not [t for t in at if 3 <= t.hour < 9], "sixteen up to 2 in the morning, none in the quiet hours, one at 9"
    assert x.store.jobs() == [], "and at 9 it ended"
    # Without an end it carries on the next day, silent in the same hours.
    y = rig(tmp_path / "daily")
    y.store.add("reminder", "Stretch", "2031-03-04T11:00", "hourly", quiet_from="12:00", quiet_to="10:30")
    at = await run(y, T0 + timedelta(hours=50))
    assert [(t.day, t.hour) for t in at] == [(4, 11), (5, 11), (6, 11)]
    # A first time inside the quiet hours starts at the first repeat after them.
    late = y.store.add("reminder", "Water", "2031-03-07T04:00", "half-hourly", quiet_from="03:00", quiet_to="06:15")
    assert late.next_run == datetime(2031, 3, 7, 6, 30)


async def test_it_survives_a_restart(tmp_path):
    x = rig(tmp_path)
    job = x.store.add("reminder", TEXT, "2031-03-04T11:00", "hourly", until="2031-03-05T09:00", quiet_from="03:00", quiet_to="09:00")
    await run(x, T0 + timedelta(hours=3))
    again = rig(tmp_path, x.clock)          # the same files, a new program
    kept = again.store.jobs()[0]
    assert (kept.id, kept.until, kept.quiet) == (job.id, datetime(2031, 3, 5, 9, 0), ("03:00", "09:00"))
    # It was not running from 1 in the morning until 5: what came due in the quiet hours is skipped, not sent late.
    await run(again, datetime(2031, 3, 5, 1, 5))
    again.clock[0] = datetime(2031, 3, 5, 5, 0)
    at = await run(again, datetime(2031, 3, 5, 12, 0))
    assert at[-2:] == [datetime(2031, 3, 5, 1, 0), datetime(2031, 3, 5, 9, 0)] and again.store.jobs() == []
    assert all("late because" not in s for s in again.chat.sent)
    # One that comes due after its end, because the program was off, is removed and not sent.
    z = rig(tmp_path / "off")
    z.store.add("reminder", TEXT, "2031-03-04T11:00", "hourly", until="2031-03-04T12:00")
    z.clock[0] = datetime(2031, 3, 4, 18, 0)
    await z.sched.tick()
    assert z.chat.sent == [] and z.store.jobs() == [] and z.store.runs()[-1]["detail"] == "past its end"


async def test_a_window_across_midnight(tmp_path):
    q = ("23:00", "07:00")
    assert in_quiet(datetime(2031, 3, 4, 23, 0), q) and in_quiet(datetime(2031, 3, 5, 0, 30), q) and in_quiet(datetime(2031, 3, 5, 6, 59), q)
    assert not in_quiet(datetime(2031, 3, 5, 7, 0), q) and not in_quiet(datetime(2031, 3, 4, 22, 59), q) and not in_quiet(T0, None)
    assert next_occurrence(datetime(2031, 3, 4, 22, 0), "hourly", datetime(2031, 3, 4, 22, 0), q) == datetime(2031, 3, 5, 7, 0)
    assert next_occurrence(datetime(2031, 3, 4, 2, 0), "daily", T0, q) is None, "a rhythm that never leaves the quiet hours has no next time"
    x = rig(tmp_path)
    x.store.add("reminder", "Drink water", "2031-03-04T20:00", "hourly", quiet_from="23:00", quiet_to="07:00")
    at = await run(x, datetime(2031, 3, 5, 9, 0))
    assert [(t.day, t.hour) for t in at] == [(4, 20), (4, 21), (4, 22), (5, 7), (5, 8), (5, 9)]


async def test_an_until_in_the_past_is_refused(tmp_path):
    x = rig(tmp_path)
    add = lambda **kw: x.store.add(**{"kind": "reminder", "text": TEXT, "when": "2031-03-04T11:00", "repeat": "hourly", **kw})
    for bad in (dict(until="2031-03-04T09:00"), dict(until="2031-03-04T10:30"), dict(until="tomorrow at nine"), dict(until="2031-03-05T09:00+05:30"),
                dict(quiet_from="03:00", quiet_to="03:00"), dict(quiet_from="03:00"), dict(quiet_to="9"), dict(quiet_from="25:00", quiet_to="07:00"),
                dict(repeat="once", until="2031-03-05T09:00"), dict(kind="routine", until="2031-03-05T09:00"),
                dict(kind="routine", quiet_from="03:00", quiet_to="09:00"),
                dict(repeat="daily", when="2031-03-05T04:00", quiet_from="03:00", quiet_to="09:00"),
                dict(when="2031-03-04T11:30", until="2031-03-04T13:00", quiet_from="11:00", quiet_to="14:00")):
        with pytest.raises(ScheduleError):
            add(**bad)
    assert x.store.jobs() == [], "nothing half made"
    # Through the tool it is refused in words the model can act on, and a reminder is still not a question for the owner.
    journal = Journal(tmp_path / "j2.jsonl")
    gate = make_gate(journal, lambda: T0)
    h = make_schedule_handlers(x.store, journal)["schedule"]
    args = {"kind": "reminder", "text": TEXT, "when": "2031-03-04T11:00", "repeat": "hourly", "until": "2031-03-04T09:00"}
    assert isinstance(await gate.permission(SCHEDULE_TOOL, args), PermissionResultAllow)
    out = await h(args)
    assert out["is_error"] and "in the past" in out["content"][0]["text"]
    good = await h({**args, "until": "2031-03-05T09:00", "quiet_from": "03:00", "quiet_to": "09:00"})
    assert "until Wed 05 Mar 2031, 09:00, silent from 03:00 to 09:00" in good["content"][0]["text"]


def test_the_listing_shows_both(tmp_path):
    x = rig(tmp_path)
    job = x.store.add("reminder", TEXT, "2031-03-04T11:00", "hourly", until="2031-03-05T09:00", quiet_from="03:00", quiet_to="09:00")
    line = f"[{job.id}] reminder at Tue 04 Mar 2031, 11:00, repeating hourly until Wed 05 Mar 2031, 09:00, silent from 03:00 to 09:00: {TEXT}"
    assert job.describe() == line and x.store.listing() == line and x.store.pop_changes() == ["set " + line]
    plain = x.store.add("reminder", "Call the dentist", "2031-03-04T12:00", "daily")
    assert plain.describe() == f"[{plain.id}] reminder at Tue 04 Mar 2031, 12:00, repeating daily: Call the dentist", "as it always was"
    assert x.store.cancel(job.id).describe() == line
    assert ScheduleStore(tmp_path / "schedule.db", now=lambda: T0).listing() == plain.describe()
