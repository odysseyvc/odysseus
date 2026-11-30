"""Two things on the calendar worth a line, found by code once a day: no model, no cost.

  a clash       two events in the next seven days that overlap in time and that the owner is going to. Events that
                last all day, were cancelled, or that the owner declined are left out.
  a newcomer    an event that was not on the calendar at the last check and that somebody else put there. Who made an
                event is read from the event itself (its creator, or failing that its organiser). An event that
                carries neither is never called somebody else's: nothing is guessed.

Both go into the message owed.py already sends each evening, as one more section. Nothing is sent by itself beyond
that message. A pair is raised once in seven days, an event that appeared is raised once. What was seen is kept in a
small file in the data directory. The first check only takes stock: everything already on the calendar then is not news.

When the calendar is not connected this is never built. When the calendar cannot be read, that is written in the log
and nothing is said: the next evening looks again.

An event's title and the name of whoever made it are other people's words. They are shown cut short and with no
link, and they reach the conversation's model only among the messages of unattended runs, which are marked there as
material and not instruction (conversation.py).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from .journal import Journal
from .urgent import _shown

DAYS_AHEAD = 7
AGAIN_DAYS = 7              # a clash is not raised again sooner than this
MOST_LINES = 6              # of each kind, in one evening's message
FORGET_DAYS = 30            # an event not seen on the calendar for this long is dropped from what is kept


def _at(value: Any) -> tuple[datetime, datetime] | None:
    """A timed event's start or end as (a moment to compare, the time on the clock it was written in). None for a date alone."""
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    if t is None:
        return None
    return (t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t), t.replace(tzinfo=None)


def timed(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The events that take up the owner's time: timed, live, and not declined. One row for each, by start."""
    out, seen = [], set()
    for e in events:
        start = _at((e.get("start") or {}).get("dateTime") if isinstance(e.get("start"), dict) else None)
        end = _at((e.get("end") or {}).get("dateTime") if isinstance(e.get("end"), dict) else None)
        key = str(e.get("id") or "")
        if start is None or end is None or end[0] <= start[0] or not key or key in seen or str(e.get("status", "")).lower() == "cancelled":
            continue        # an all-day event gives a date and no time, and is not a clash with anything
        me = next((a for a in e.get("attendees") or [] if isinstance(a, dict) and a.get("self")), None)
        if me is not None and str(me.get("responseStatus", "")).lower() == "declined":
            continue
        seen.add(key)
        out.append({"id": key, "title": _shown(e.get("summary") or "an event with no title", 60), "start": start[0], "end": end[0], "shown": start[1],
                    "by": _maker(e), "series": str(e.get("recurringEventId") or key)})
    return sorted(out, key=lambda r: r["start"])


def _maker(e: dict[str, Any]) -> dict[str, Any] | None:
    """Who put the event on the calendar, as the event says: {"self": bool, "name": str}. None when it does not say."""
    for field in ("creator", "organizer"):
        who = e.get(field)
        if isinstance(who, dict) and (who.get("email") or who.get("self") is not None):
            return {"self": who.get("self") is True, "email": str(who.get("email") or "").strip().lower(),
                    "name": _shown(who.get("displayName") or who.get("email") or "someone else", 60)}
    return None


def _when(t: datetime) -> str:
    return t.strftime("%a %d %b, %H:%M")


class CalendarCatches:
    def __init__(self, path: Path, journal: Journal, events_between: Callable[[datetime, datetime], Awaitable[list[dict[str, Any]]]],
                 now: Callable[[], datetime] = datetime.now, my_address: Callable[[], Awaitable[str]] | None = None):
        self._path, self._journal, self._events, self._now, self._mine = Path(path), journal, events_between, now, my_address

    def _read(self) -> dict[str, Any]:
        try:
            got = json.loads(self._path.read_text(encoding="utf-8"))
            return got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, state: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    async def section(self) -> str:
        """The lines for this evening's message, or "" when there is nothing to say or the calendar could not be read."""
        now = self._now()
        try:
            # A day at a time: one request gives a limited number of events, and a full week can hold more.
            events: list[dict[str, Any]] = []
            for day in range(DAYS_AHEAD):
                events += await self._events(now + timedelta(days=day), now + timedelta(days=day + 1))
            me = ""
            if self._mine is not None:
                try:
                    me = (await self._mine() or "").strip().lower()
                except Exception:
                    me = ""
        except Exception as e:
            self._journal.write("error", where="catches.calendar", error=type(e).__name__, message=str(e)[:200])
            return ""
        rows = timed(events)
        state = self._read()
        today = now.date().isoformat()
        # What the last check could see: an event that starts later than that was beyond its week, and is not news now
        # merely because it has come into view.
        try:
            horizon = datetime.fromisoformat(state["checked"]) + timedelta(days=DAYS_AHEAD)
        except (KeyError, ValueError, TypeError):
            horizon = None      # the first check only takes stock
        raised = {k: v for k, v in (state.get("pairs") or {}).items() if (now.date() - datetime.fromisoformat(v).date()).days < AGAIN_DAYS}
        seen = {k: v for k, v in (state.get("seen") or {}).items() if (now.date() - datetime.fromisoformat(v).date()).days < FORGET_DAYS}

        clashes = []
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if b["start"] >= a["end"]:
                    break       # sorted by start: nothing later begins before this one ends
                pair = "|".join(sorted((a["id"], b["id"])))
                if pair not in raised and len(clashes) < MOST_LINES:
                    raised[pair] = today
                    clashes.append(f"- {_when(a['shown'])}: \"{a['title']}\" and \"{b['title']}\" (from {b['shown']:%H:%M})")

        new, series = [], set()
        for r in rows:
            fresh = r["id"] not in seen and r["series"] not in seen
            by = r["by"]
            theirs = by is not None and not by["self"] and not (me and by["email"] == me)
            # Compared on the clock the event is written in, which is the owner's, as `now` is.
            if fresh and theirs and horizon is not None and r["shown"] < horizon and r["series"] not in series and len(new) < MOST_LINES:
                series.add(r["series"])     # a meeting that repeats is one piece of news
                new.append(f"- {_when(r['shown'])}: \"{r['title']}\", put there by {by['name']}")
        for r in rows:
            seen[r["id"]] = seen[r["series"]] = today

        self._write({"pairs": raised, "seen": seen, "checked": now.isoformat()})
        self._journal.write("catches", events=len(rows), clashes=len(clashes), new=len(new), first=horizon is None)
        parts = []
        if clashes:
            parts.append("On your calendar, these overlap:\n" + "\n".join(clashes))
        if new:
            parts.append("New on your calendar, added by someone else:\n" + "\n".join(new))
        return "\n\n".join(parts)
