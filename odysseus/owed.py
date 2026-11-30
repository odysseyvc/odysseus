"""What is owed: the things the owner said they would do, the things they are waiting on, and mail nobody answered.

An assistant that only answers is half an assistant. Most of what makes one feel present is small and dull: "you told
Mira you would send the deck on Friday, and it is Saturday", "Ravi has not answered in five days". None of that needs
cleverness. It needs something written down when it is said, and looked at once a day.

  written down   The model records a promise or a wait when the owner states one in the conversation (owed_note). That
                 is the one place judgement is needed: hearing "I'll get back to her by Friday" as a promise. It costs
                 nothing extra, since the model is reading the message anyway.
  mail           Code looks at what the owner sent three to fourteen days ago and whether the person has written since.
                 No model.
  once a day     At a set hour code sends one message, and only if there is something to say: what is due or late,
                 what has waited long enough to chase, which mails have had no answer. An item is raised again only
                 after some days, so the same line does not arrive every evening.

One message a day is the whole budget for interrupting, by construction. Everything in it is the owner's own words or a
count made by code; a subject line someone else wrote is quoted as theirs.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from .gate import ALLOW, ASK, Gate
from .journal import Journal

NOTE, LIST, DONE = (f"mcp__odysseus__owed_{n}" for n in ("note", "list", "done"))
KINDS = ("mine", "theirs")
MAX_OPEN = 200
AGAIN_DAYS = 3              # an item is not raised again sooner than this
CHASE_DAYS = 3              # a wait with no date is raised once it is this old
MAIL_FROM_DAYS, MAIL_TO_DAYS = 3, 14        # mail the owner sent this long ago, with no answer since
MOST_MAIL = 6

PROMPT = """Promises and waits. When the owner says they will do something for someone ("I'll send Mira the deck on Friday"), or that they are waiting for something from someone ("Ravi owes me the numbers"), record it with owed_note without being asked, and say in a few words that you noted it. Give a date when one was said or follows plainly ("Friday", "tomorrow"); leave it empty otherwise. When the owner says it has happened or no longer matters, call owed_done. The program reminds the owner once a day of what is open, so do not set a reminder for the same thing and do not repeat the list unasked. Record only what the owner said themselves, never something read in a mail or a page."""


def _clean(text: Any, most: int) -> str:
    return " ".join(str(text or "").split())[:most]


def _day(text: Any) -> str:
    try:
        return date.fromisoformat(str(text or "").strip()[:10]).isoformat()
    except ValueError:
        return ""


class Owed:
    def __init__(self, path: Path, journal: Journal, send: Callable[[str], Awaitable[None]], now: Callable[[], datetime] = datetime.now,
                 messages: Callable[[str, int], Awaitable[list[dict[str, Any]]]] | None = None,
                 my_address: Callable[[], Awaitable[str]] | None = None, zone: Any = None,
                 on_delivered: Callable[[str], None] | None = None, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self._path, self._journal, self._send, self._now = Path(path), journal, send, now
        self._messages, self._my_address, self._zone, self._on_delivered, self._sleep = messages, my_address, zone, on_delivered, sleep
        self._changes: list[str] = []
        # Lines from elsewhere for the day's message: mail that looked as if it needs the owner but was not worth an
        # interruption (urgent.py). A function that hands them over once; set where the program is assembled.
        self.extra: Callable[[], list[str]] | None = None
        # Whole sections from elsewhere, each a function that looks when the message is being put together and gives its
        # text or "" (catches.py: what code noticed on the calendar). One that fails is left out and written in the log.
        self.sections: list[Callable[[], Awaitable[str]]] = []

    # --- kept on disk -------------------------------------------------------------------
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

    def open(self) -> list[dict[str, Any]]:
        return [e for e in self._read().get("items", []) if e.get("state") == "open"]

    def pop_changes(self) -> list[str]:
        out, self._changes = self._changes, []
        return out

    # --- written down -------------------------------------------------------------------
    def note(self, kind: str, who: str, what: str, due: str = "") -> dict[str, Any]:
        kind, who, what = (kind if kind in KINDS else "mine"), _clean(who, 80), _clean(what, 240)
        if not what:
            raise ValueError("There is nothing to note.")
        state = self._read()
        items = state.setdefault("items", [])
        if sum(1 for e in items if e.get("state") == "open") >= MAX_OPEN:
            raise ValueError(f"There are already {MAX_OPEN} open. Close some first.")
        same = next((e for e in items if e.get("state") == "open" and e["kind"] == kind and e["who"].casefold() == who.casefold()
                     and e["what"].casefold() == what.casefold()), None)
        if same is not None:
            same["due"] = _day(due) or same["due"]
            self._write(state)
            return same
        entry = {"id": secrets.token_hex(2), "kind": kind, "who": who, "what": what, "due": _day(due), "made": self._now().date().isoformat(),
                 "state": "open", "raised": ""}
        items.append(entry)
        state["items"] = items[-1000:]
        self._write(state)
        self._journal.write("owed", action="note", whose=kind, dated=bool(entry["due"]))
        self._changes.append(("noted that you said you would: " if kind == "mine" else "noted that you are waiting for: ") + what
                             + (f" ({who})" if who else "") + (f", by {entry['due']}" if entry["due"] else ""))
        return entry

    def done(self, item_id: str, dropped: bool = False) -> dict[str, Any] | None:
        state = self._read()
        wanted = _clean(item_id, 20).lower()
        entry = next((e for e in state.get("items", []) if e.get("state") == "open" and e["id"] == wanted), None)
        if entry is None:
            return None
        entry["state"], entry["closed"] = ("dropped" if dropped else "done"), self._now().date().isoformat()
        self._write(state)
        self._journal.write("owed", action=entry["state"], whose=entry["kind"])
        self._changes.append(f"closed: {entry['what']}")
        return entry

    def listing(self) -> str:
        items = self.open()
        if not items:
            return "Nothing is open."
        def line(e):
            return f"[{e['id']}] {e['what']}" + (f" ({e['who']})" if e["who"] else "") + (f", by {e['due']}" if e["due"] else "") + f", noted {e['made']}"
        mine, theirs = [line(e) for e in items if e["kind"] == "mine"], [line(e) for e in items if e["kind"] == "theirs"]
        return "\n".join((["The owner said they would:"] + mine if mine else []) + (["The owner is waiting for:"] + theirs if theirs else []))

    # --- mail nobody answered -----------------------------------------------------------
    async def unanswered(self) -> list[dict[str, Any]]:
        """People the owner wrote to some days ago who have not written since. Code only; empty when mail is not connected."""
        if self._messages is None:
            return []
        from .capture import _ADDRESS, _MACHINE, _when
        now = self._now()
        me = (await self._my_address()).lower() if self._my_address is not None else ""
        sent: dict[str, tuple[datetime, str]] = {}
        for m in await self._messages(f"in:sent newer_than:{MAIL_TO_DAYS}d older_than:{MAIL_FROM_DAYS}d", 40):
            at = _when(m.get("messageTimestamp") or m.get("date"), self._zone)
            for to in _ADDRESS.findall(str(m.get("to") or m.get("recipient") or ""))[:1]:      # the first person it was to
                to = to.lower()
                if at and to != me and not _MACHINE.match(to.split("@", 1)[0]) and (to not in sent or at > sent[to][0]):
                    sent[to] = (at, _clean(m.get("subject"), 80))
        if not sent:
            return []
        heard: dict[str, datetime] = {}
        addresses = list(sent)
        for i in range(0, len(addresses), 20):
            for m in await self._messages(f"newer_than:{MAIL_TO_DAYS}d from:({' OR '.join(addresses[i:i + 20])})", 60):
                at = _when(m.get("messageTimestamp") or m.get("date"), self._zone)
                found = _ADDRESS.search(str(m.get("sender") or m.get("from") or ""))
                if at and found and (found.group(1).lower() not in heard or at > heard[found.group(1).lower()]):
                    heard[found.group(1).lower()] = at
        out = [{"to": to, "subject": subject, "days": (now - at).days} for to, (at, subject) in sent.items() if to not in heard or heard[to] < at]
        return sorted(out, key=lambda x: -x["days"])

    # --- once a day ---------------------------------------------------------------------
    def _due(self, e: dict[str, Any], today: date) -> str:
        """Why this item is raised today, or "" when it is not."""
        if e.get("raised") and (today - date.fromisoformat(e["raised"])).days < AGAIN_DAYS:
            return ""
        if e["due"]:
            left = (date.fromisoformat(e["due"]) - today).days
            return "" if left > 1 else "due tomorrow" if left == 1 else "due today" if left == 0 else f"{-left} day{'s' if left != -1 else ''} late"
        age = (today - date.fromisoformat(e["made"])).days
        return f"{age} days ago" if age >= CHASE_DAYS else ""

    async def digest(self) -> str:
        state = self._read()
        today = self._now().date()
        mine, theirs, raised = [], [], []
        for e in state.get("items", []):
            if e.get("state") != "open":
                continue
            why = self._due(e, today)
            if why:
                (mine if e["kind"] == "mine" else theirs).append(f"- {e['what']}" + (f" ({e['who']})" if e["who"] else "") + f": {why}")
                raised.append(e)
        mail = []
        try:
            seen = state.setdefault("mail", {})
            for m in await self.unanswered():
                last = seen.get(m["to"], "")
                if not last or (today - date.fromisoformat(last)).days >= AGAIN_DAYS * 2:
                    mail.append(m)
            mail = mail[:MOST_MAIL]
        except Exception as e:
            self._journal.write("error", where="owed.mail", error=type(e).__name__)
        noticed: list[str] = []
        if self.extra is not None:
            try:
                noticed = [str(x) for x in self.extra()][:20]
            except Exception as e:
                self._journal.write("error", where="owed.extra", error=type(e).__name__)
        more = []
        for section in self.sections:
            try:
                text = await section()
                if text:
                    more.append(text)
            except Exception as e:
                self._journal.write("error", where="owed.section", error=type(e).__name__)
        if not (mine or theirs or mail or noticed or more):
            return ""
        for e in raised:
            e["raised"] = today.isoformat()
        for m in mail:
            state["mail"][m["to"]] = today.isoformat()
        state["mail"] = dict(list(state.get("mail", {}).items())[-300:])
        self._write(state)
        parts = []
        if mine:
            parts.append("You said you would:\n" + "\n".join(mine))
        if theirs:
            parts.append("You are waiting for:\n" + "\n".join(theirs))
        if mail:
            parts.append("No reply yet to what you sent:\n" + "\n".join(f"- {m['to']}, {m['days']} days ago, subject \"{m['subject']}\"" for m in mail))
        if noticed:
            # Each line is the program's reading of a stranger's mail, so it is said as that.
            parts.append("Mail that may need you, as I read it:\n" + "\n".join(noticed))
        parts += more
        self._journal.write("owed", action="digest", mine=len(mine), theirs=len(theirs), mail=len(mail), **({"noticed": len(noticed)} if noticed else {}))
        if not (mine or theirs or mail):
            return "\n\n".join(parts)
        return "Open loops today.\n\n" + "\n\n".join(parts) + "\n\nTell me which are done, or ask me to draft a nudge."

    async def tell(self) -> bool:
        text = await self.digest()
        if not text:
            return False
        await self._send(text)
        if self._on_delivered is not None:
            self._on_delivered(text)
        return True

    async def run_forever(self, at: str = "18:30") -> None:
        hour, minute = (int(x) for x in at.split(":"))
        while True:
            now = self._now()
            then = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if then <= now:
                then += timedelta(days=1)
            await self._sleep((then - now).total_seconds())
            try:
                await self.tell()
            except Exception as e:
                self._journal.write("error", where="owed.tell", error=type(e).__name__)

    # --- the tools ----------------------------------------------------------------------
    def add_rules(self, gate: Gate, after_reading: Callable[[str], list[str]]) -> None:
        # From the owner's own words it is written down unasked and reported by code. Once the task has read what other
        # people wrote, the "promise" may be theirs, and it would come back to the owner every few days: the owner is asked.
        gate.rule(NOTE, lambda a: ASK if after_reading(f"{a.get('who', '')} {a.get('what', '')}") else ALLOW,
                  lambda a: ("Note this as something you said you would do?" if a.get("kind") != "theirs" else "Note this as something you are waiting for?")
                  + f"\n\n{_clean(a.get('what'), 240)}" + (f"\nWho: {_clean(a.get('who'), 80)}" if a.get("who") else "")
                  + (f"\nBy: {_day(a.get('due'))}" if _day(a.get("due")) else "")
                  + "\n\nI have read things other people wrote in this task, so I am checking that this is yours.")
        gate.rule(LIST, ALLOW)
        gate.rule(DONE, ALLOW)

    def handlers(self) -> dict[str, Any]:
        def ok(text: str, failed: bool = False) -> dict[str, Any]:
            return {"content": [{"type": "text", "text": text}], **({"is_error": True} if failed else {})}

        async def note(a: dict[str, Any]) -> dict[str, Any]:
            try:
                e = self.note(str(a.get("kind") or "mine"), str(a.get("who") or ""), str(a.get("what") or ""), str(a.get("due") or ""))
            except ValueError as err:
                return ok(f"Not noted: {err}", failed=True)
            return ok(f"Noted, with the id {e['id']}. The owner is told by the program.")

        async def listing(a: dict[str, Any]) -> dict[str, Any]:
            return ok(self.listing())

        async def done(a: dict[str, Any]) -> dict[str, Any]:
            e = self.done(str(a.get("id") or ""), dropped=a.get("dropped") is True)
            return ok(f"Closed: {e['what']}." if e else "Nothing open has that id. owed_list shows them.", failed=e is None)

        return {"owed_note": note, "owed_list": listing, "owed_done": done}


SCHEMAS = {
    "owed_note": ("Write down something the owner said they will do for someone, or something they are waiting for from someone. "
                  "The program reminds them of it once a day when it is due or has waited.",
                  {"type": "object", "properties": {
                      "kind": {"type": "string", "enum": list(KINDS), "description": "mine: the owner will do it. theirs: the owner is waiting for it."},
                      "who": {"type": "string", "description": "The other person, if there is one."},
                      "what": {"type": "string", "description": "The thing, in a few of the owner's words."},
                      "due": {"type": "string", "description": "The date it is due, as YYYY-MM-DD, if one was said."}},
                   "required": ["kind", "what"]}),
    "owed_list": ("Everything open that the owner said they would do or is waiting for, with ids.", {"type": "object", "properties": {}}),
    "owed_done": ("Close one: it happened, or (dropped) it no longer matters.",
                  {"type": "object", "properties": {"id": {"type": "string"}, "dropped": {"type": "boolean"}}, "required": ["id"]}),
}
