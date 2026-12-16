"""Core tool handlers, descriptions, and builders shared by `tools.py`.

Kept separate from `tools.py` so `make_gate` and `make_tool_server` remain
short, declarative assembly modules without 400+ lines of handler bodies.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server  # noqa: F401
from claude_agent_sdk import tool as _sdk_tool

from . import anyapp as anyapp_mod
from . import attio as attio_mod
from . import browser as browser_mod
from . import checkins as checkins_mod
from . import history as history_mod
from .gate import Gate
from .journal import Journal
from .kernel.tool_names import (
    CHECKIN_ADD,
    CHECKIN_DONE,
    SCHEDULE_TOOL,
    SEARCH_TOOL,
    WATCH_TOOL,
    _name,
    only_reads,
)
from .memory import MEMORY_NOTE, MemoryError_, MemoryStore
from .schedule import MAX_TEXT, REPEATS, ScheduleError, ScheduleStore, parse_when
from .search import SearchSpec, make_search_handler
from .taint import Taint
from .watch import WatchError, WatchStore

_READING = ToolAnnotations(readOnlyHint=True)


def tool(name: str, description: str, schema: Any, services: Any = ()):
    """The agent library's own way of making a tool, with the label for the ones that only read."""
    return _sdk_tool(name, description, schema, annotations=_READING if only_reads(name, services) else None)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _sent(args: dict[str, Any]) -> str:
    """Everything of a search that goes to the search company."""
    return f"{args.get('query', '')} {args.get('objective', '')}"


def _after_reading(taint: Taint, text: str) -> list[str]:
    """Why a write to Odysseus's own memory or schedule should be put to the owner: what was read in this task that
    other people wrote, plus anything in the text itself that is recognised as coming from the owner's accounts."""
    why = sorted(taint.sources)
    if not why and taint.leaked(text):
        why = ["your mail, calendar or apps (earlier in this conversation)"]
    return why


def _list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def describe_memory(args: dict[str, Any], taint: Taint, what: str = "Save this to what I remember about you?") -> str:
    text = " ".join(str(args.get("text", "")).split())
    if not text:
        raise MemoryError_("There is nothing to save.")
    replaces = f"\n\nIt replaces entry [{args['replaces']}]." if args.get("replaces") else ""
    return (f"{what}\n\n{text}{replaces}\n\nI am asking because during this task I read {_list(_after_reading(taint, text))}, "
            "which other people wrote. What I remember is shown to me in every later conversation.")


def describe_routine(args: dict[str, Any], now=None, with_apps: bool = False, reads: Any = ()) -> str:
    """The question shown to the owner. Built from the tool's real inputs; the model does not write it."""
    length = len(" ".join(str(args.get("text", "")).split()))
    if not length:
        raise ScheduleError("There is nothing to schedule.")
    if length > MAX_TEXT:
        raise ScheduleError(f"Too long: {length} characters, and the limit is {MAX_TEXT}. Shorten the instructions and ask once.")
    when = parse_when(args.get("when", ""), (now or datetime.now)())
    repeat = (args.get("repeat") or "once").strip().lower()
    if repeat not in REPEATS:
        raise ScheduleError("unknown repeat")
    rhythm = {
        "once": "Once",
        "half-hourly": "Every half hour",
        "hourly": "Every hour",
        "daily": "Every day",
        "weekdays": "Every weekday",
        "weekly": "Every week",
    }[repeat]
    first = when.strftime("%a %d %b %Y at %H:%M")
    text = " ".join(str(args.get("text", "")).split())
    writes = ""
    if args.get("writes"):
        from .schedule import describe_writes
        if str(args.get("kind", "routine")).strip().lower() != "routine":
            raise ScheduleError("Only a routine can be allowed to add rows. A reminder is a fixed message.")
        writes = "\n\n" + describe_writes(args["writes"])
    return (f"Set up this routine?\n\n{rhythm}, {'on' if repeat == 'once' else 'starting'} {first}.\n"
            "Each run uses the small model, can only read ("
            + ("your mail and calendar, the web and my notes" if with_apps else "the web and my notes")
            + ("".join(f", {r}" for r in reads))
            + "), and sends you the result.\n\n"
            f"Instructions it will follow:\n{text}{writes}")


def describe_search(args: dict[str, Any], taint: Taint) -> str:
    found = taint.leaked(_sent(args))
    shown = f"Query: {str(args.get('query', '')).strip()}\nPurpose: {str(args.get('objective', '')).strip()}"
    if found:
        return ("Search the web with this? It contains details that came from your mail, calendar or apps, and a search is "
                f"sent to a search company.\n\nDetails recognised: {', '.join(found)}\n\n{shown}")
    return ("Search the web with this? I have read your mail, calendar or apps, a search is sent to a search company, and "
            f"{taint.spill(_sent(args)) or 'this one is more than I send unasked'}.\n\n{shown}")


def make_memory_handlers(memory: MemoryStore, journal: Journal, history: Any = None, taint: Any = None) -> dict[str, Any]:
    async def remember(args: dict[str, Any]) -> dict[str, Any]:
        try:
            entry = memory.remember(args.get("text", ""), args.get("replaces") or None)
        except MemoryError_ as e:
            journal.write("tool", name="remember", ok=False, error=str(e))
            return _err(str(e))
        journal.write("tool", name="remember", ok=True, id=entry.id, replaces=args.get("replaces") or None)
        return _ok(f"Saved as [{entry.id}].")

    async def forget(args: dict[str, Any]) -> dict[str, Any]:
        old = memory.forget(str(args.get("id", "")))
        journal.write("tool", name="forget", ok=old is not None, id=args.get("id"))
        return _ok(f'Forgot "{old.text}".') if old else _err(f"There is no entry with id {args.get('id')}.")

    async def note(args: dict[str, Any]) -> dict[str, Any]:
        try:
            memory.note(args.get("text", ""))
        except MemoryError_ as e:
            journal.write("tool", name="note", ok=False, error=str(e))
            return _err(str(e))
        journal.write("tool", name="note", ok=True)
        return _ok("Noted.")

    async def recall(args: dict[str, Any]) -> dict[str, Any]:
        if args.get("sent_days") and history is not None:
            try:
                days = max(1, min(int(args["sent_days"]), 60))
            except (TypeError, ValueError):
                return _err("`sent_days` must be a number of days.")
            rows = history.sent_since(time.time() - days * 86400)
            every = history.sent_since(0, limit=100000)
            journal.write("tool", name="recall", ok=True, sent=len(rows), days=days)
            if taint is not None and rows:
                taint.saw("what scheduled runs sent")
            zone = getattr(history, "zone", None)
            kept_from = (
                f" Messages sent unasked have been kept since {history_mod.when(every[0]['ts'], zone)}; "
                "anything sent before that is in the owner's chat and not here."
                if every else " None has been kept yet: keeping them began with this version."
            )
            if not rows:
                return _ok(f"Nothing sent unasked in the last {days} days is kept here.{kept_from} list_schedule shows when each job last ran.")
            return _ok(history_mod.SENT_NOTE + kept_from + "\n\n" + history_mod.show(rows, zone))
        hits = memory.search(str(args.get("query", "")))
        said = history.search(str(args.get("query", ""))) if history is not None else []
        journal.write("tool", name="recall", ok=True, results=len(hits), **({"earlier": len(said)} if history is not None else {}))
        if not hits and not said:
            return _ok("Nothing in memory or in earlier conversations matches.")
        parts = [MEMORY_NOTE + "\n\n" + "\n".join(f"({source}) {body}" for source, body in hits)] if hits else []
        if said:
            if taint is not None:
                taint.saw("earlier conversations")
            parts.append(history_mod.NOTE + "\n\n" + history_mod.show(said, getattr(history, "zone", None)))
        return _ok("\n\n".join(parts))

    return {"remember": remember, "forget": forget, "note": note, "recall": recall}


def make_schedule_handlers(schedule: ScheduleStore, journal: Journal) -> dict[str, Any]:
    async def add(args: dict[str, Any]) -> dict[str, Any]:
        try:
            job = schedule.add(
                str(args.get("kind", "")), args.get("text", ""), args.get("when", ""), args.get("repeat") or "once",
                **({"writes": args["writes"]} if args.get("writes") else {}),
                **{k: args[k] for k in ("until", "quiet_from", "quiet_to") if args.get(k)},
            )
        except ScheduleError as e:
            journal.write("tool", name="schedule", ok=False, error=str(e))
            return _err(str(e))
        journal.write(
            "tool", name="schedule", ok=True, id=job.id, job_kind=job.kind,
            when=job.next_run.isoformat(), repeat=job.repeat,
            **({"writes": True} if args.get("writes") else {}),
        )
        return _ok(
            "Scheduled: " + job.describe()
            + (" It may add rows to the spreadsheet as approved; the program does the writing and tells the owner after each run."
               if args.get("writes") else "")
        )

    async def listing(args: dict[str, Any]) -> dict[str, Any]:
        journal.write("tool", name="list_schedule", ok=True)
        return _ok(schedule.listing())

    async def cancel(args: dict[str, Any]) -> dict[str, Any]:
        job = schedule.cancel(str(args.get("id", "")))
        journal.write("tool", name="cancel_schedule", ok=job is not None, id=args.get("id"))
        return _ok("Cancelled: " + job.describe()) if job else _err(f"There is no scheduled job with id {args.get('id')}.")

    return {"schedule": add, "list_schedule": listing, "cancel_schedule": cancel}


def build_memory_and_search(
    spec: SearchSpec,
    journal: Journal,
    memory: MemoryStore,
    gate: Gate | None,
    history: Any,
    read_only: bool,
    taint_readers: list[Any],
    vouch: Any,
    tool_fn: Any = None,
    fast_search: Any = None,
    api_health: Any = None,
) -> tuple[Any, Any, list[Any]]:
    """Build web_search, recall, and interactive memory tools."""
    t = tool_fn or tool
    m = make_memory_handlers(memory, journal, None if read_only else history, getattr(gate, "taint", None))
    search_handler = make_search_handler(spec, journal, fast_search=fast_search, api_health=api_health)
    if gate is not None:
        taint = getattr(gate, "taint", None)
        if taint is not None:
            found = search_handler

            async def search_handler(args: dict[str, Any]) -> dict[str, Any]:
                if not taint.leaked(_sent(args)) and not taint.spill(_sent(args)):
                    taint.spent(_sent(args))
                taint.saw("web search results")
                out = await found(args)
                if not out.get("is_error"):
                    taint.found(" ".join(str(c.get("text", "")) for c in out.get("content", []) if isinstance(c, dict)))
                return out

            def with_source(name: str, handler):
                async def wrapped(args: dict[str, Any]) -> dict[str, Any]:
                    if taint.sources:
                        journal.write("provenance", name=name, after_reading=sorted(taint.sources))
                    return await handler(args)
                return wrapped

            m["remember"], m["note"] = with_source("remember", m["remember"]), with_source("note", m["note"])
        m["remember"] = gate.guarded(_name("remember"), m["remember"])
        m["note"] = gate.guarded(_name("note"), m["note"])
        search_handler = gate.guarded(SEARCH_TOOL, search_handler)
    elif taint_readers:
        plain = search_handler

        async def search_handler(args: dict[str, Any]) -> dict[str, Any]:
            taint = next((r.taint for r in taint_readers if getattr(r, "taint", None) is not None), None)
            if taint is not None and taint.leaked(_sent(args)) and not (vouch is not None and await vouch.lookup(SEARCH_TOOL, describe_search(args, taint))):
                journal.write("tool", name="web_search", ok=False, error="carries details from the accounts")
                return _err("Not searched: the query contains details from the owner's mail, calendar or other accounts, and nobody is here "
                            "to approve sending them.")
            if taint is not None and taint.spill(_sent(args)):
                journal.write("tool", name="web_search", ok=False, error="over the allowance for unasked searches")
                return _err("Not searched: this search, or the searches of the last hour, carry more than may be sent without the owner "
                            "seeing it, and nobody is here to approve it. Search with fewer words, or leave it for the owner.")
            if taint is not None:
                taint.spent(_sent(args))
            return await plain(args)

    search = t("web_search", spec.description, spec.input_schema)(search_handler)
    recall = t(
        "recall",
        "Search your saved notes and entries, and what was said in earlier conversations, by keyword, for when the owner "
        "refers to something that is not in view. With `sent_days`: every message routines and reminders sent in that many days.",
        {"type": "object", "properties": {"query": {"type": "string"}, "sent_days": {"type": "integer"}}, "required": ["query"]},
    )(m["recall"])
    interactive_memory = [
        search,
        t(
            "remember",
            "Save one lasting fact or preference about the owner, such as a dietary rule, a home city or how they like "
            "replies written. One fact per call, as a short sentence.",
            {"type": "object",
             "properties": {"text": {"type": "string", "description": "The fact, as one short sentence."},
                            "replaces": {"type": "string", "description": "Id of the saved entry this one changes, e.g. a1b2: the old one is then replaced, not kept alongside."}},
             "required": ["text"]},
        )(m["remember"]),
        t("forget", "Remove one saved entry by its id, when the owner says it is no longer true or asks you to forget it.",
          {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]})(m["forget"]),
        t(
            "note",
            "Write a dated note about something that happened or is in progress, such as a decision made or a task left half done.",
            {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        )(m["note"]),
        recall,
    ]
    return search, recall, interactive_memory


def build_schedule_tools(schedule: ScheduleStore, journal: Journal, gate: Gate | None, tool_fn: Any = None) -> list[Any]:
    t = tool_fn or tool
    s = make_schedule_handlers(schedule, journal)
    if gate is not None:
        s["schedule"] = gate.guarded(SCHEDULE_TOOL, s["schedule"])
    return [
        t(
            "schedule",
            "Schedule something for later. kind=reminder sends the owner a fixed message at that time, exactly as "
            "written in `text`; use it for 'remind me to ...'. Write a reminder's `text` as the thing to be reminded of, in the owner's "
            "own words and language, with nothing added that they did not say, and without the word Reminder: it is added when it is sent. kind=routine runs you at that time with nobody "
            "watching, able only to read (the web, your memory, and whichever of the owner's mail, calendar, sheets, documents, files, Attio and other services are connected), and sends the owner what you produce; `text` is "
            "then the instructions for that run, written so they make sense with no other context. If a routine "
            "should speak only when something is true, say so in its instructions. A routine that repeats is shown, at every run, the last three messages it "
            "sent the owner. So a watch needs no state of its own: write its instructions to report what is new since what it last sent, and to stay "
            "silent otherwise; never tell the owner a watch cannot remember what it has already reported. Work out `when` from the time "
            "stamped on the owner's message. A repeating reminder can end and can keep silent hours: for 'every hour until 9 tomorrow "
            "morning, except between 3 and 9', set ONE reminder with repeat=hourly, `until` at 9 tomorrow, quiet_from=03:00 and "
            "quiet_to=09:00. Never set a row of one-off reminders for that. Bare hours given for the silent part of a reminder that "
            "runs through a night are the hours of that night: there, 3 and 9 are 03:00 and 09:00, not 15:00. Before you answer, "
            "count the times it will come under what you set; if that is far fewer than the owner's words imply, you misread the hours.",
            {"type": "object",
             "properties": {
                 "kind": {"type": "string", "enum": ["reminder", "routine"]},
                 "text": {"type": "string", "maxLength": MAX_TEXT, "description": f"The reminder's message, or the routine's instructions. At most {MAX_TEXT} characters: longer is refused."},
                 "when": {"type": "string", "description": "Local date and time of the first run, like 2026-11-18T09:00. No zone."},
                 "repeat": {"type": "string", "enum": list(REPEATS), "description": "Default once."},
                 "until": {"type": "string", "description": "Only for a repeating reminder: the local date and time of the last one, like 2026-11-19T09:00. After it nothing more is sent."},
                 "quiet_from": {"type": "string", "description": "Only for a repeating reminder: the start of hours to keep silent, as HH:MM, like 23:00. Needs quiet_to. A reminder that falls inside them is skipped, not sent later."},
                 "quiet_to": {"type": "string", "description": "The end of the silent hours, as HH:MM, like 07:00. It may be earlier than quiet_from, for hours that run over midnight. A reminder at exactly this time is sent."},
                 "writes": {"type": "object",
                            "description": "Only for a routine the owner wants to add rows to a spreadsheet of theirs by itself, such as "
                                           "'every day add the new ones to my sheet'. The owner is always asked, with the spreadsheet, "
                                           "the tab, the columns and the limit shown. The routine still only reads: the program adds the "
                                           "rows it reports, at the bottom of that tab and nowhere else. Find the spreadsheet's id and "
                                           "its columns first; never guess them.",
                            "properties": {"sheet_id": {"type": "string", "description": "The spreadsheet's id or link."},
                                           "tab": {"type": "string", "description": "The tab's name, exactly."},
                                           "columns": {"type": "array", "items": {"type": "string"}, "description": "The columns of a row, in the sheet's order. The first is what tells one row from another."},
                                           "per_day": {"type": "integer", "description": "The most rows a day. Default 20, at most 100."},
                                           "account": {"type": "string", "description": "Only when the owner has more than one account: which one, by its name."}},
                            "required": ["sheet_id", "tab", "columns"]}},
             "required": ["kind", "text", "when"]},
        )(s["schedule"]),
        t("list_schedule", "List everything currently scheduled, with ids.", {"type": "object", "properties": {}})(s["list_schedule"]),
        t("cancel_schedule", "Cancel one scheduled job by its id.",
          {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]})(s["cancel_schedule"]),
    ]


def build_checkin_tools(checkins: Any, journal: Journal, gate: Gate | None, tool_fn: Any = None) -> list[Any]:
    t = tool_fn or tool
    async def checkin_add(args: dict[str, Any]) -> dict[str, Any]:
        try:
            item = checkins.add(args)
        except checkins_mod.CheckinError as e:
            journal.write("tool", name="checkin_add", ok=False, error=str(e))
            return _err(str(e))
        journal.write("tool", name="checkin_add", ok=True, id=item["id"], every=item["every"], colleague=bool(item["assignee_email"]))
        return _ok("On the list: " + checkins.line(item))

    async def checkin_list(args: dict[str, Any]) -> dict[str, Any]:
        journal.write("tool", name="checkin_list", ok=True)
        return _ok(checkins.listing())

    async def checkin_remove(args: dict[str, Any]) -> dict[str, Any]:
        item = checkins.remove(str(args.get("who", "")))
        journal.write("tool", name="checkin_remove", ok=item is not None)
        return _ok(f"Removed the check-in with {item['name']}.") if item else _err("No one entry on the list fits that. Use checkin_list to see the ids.")

    async def checkin_done(args: dict[str, Any]) -> dict[str, Any]:
        item = checkins.get(str(args.get("who", "")))
        if item is None:
            journal.write("tool", name="checkin_done", ok=False)
            return _err("No one entry on the list fits that. Use checkin_list to see the ids.")
        already = item.get("done") == checkins._today().isoformat()
        if already:
            checkins.result(item, str(args.get("result", "")), by="the owner")
        else:
            checkins.done(item, str(args.get("result", "")), by="the owner")
        journal.write("tool", name="checkin_done", ok=True, id=item["id"], with_result=bool(str(args.get("result", "")).strip()))
        return _ok(f"Recorded. The next check-in with {item['name']} is due {item['due']}. If {item['name']} has a record in the firm's "
                   "database and something came of the conversation, add it there as a note on that record.")

    if gate is not None:
        checkin_add = gate.guarded(CHECKIN_ADD, checkin_add)
        checkin_done = gate.guarded(CHECKIN_DONE, checkin_done)
    return [
        t(
            "checkin_add",
            "Put a person on the list of people to keep in touch with: someone the owner, or a named colleague, should speak to every so "
            "often. Use it when the owner asks to be reminded to speak to someone regularly, or to have a colleague reminded until they "
            "have done it. When it is due the owner gets a message with buttons; if it is a colleague's job (give assignee and "
            "assignee_email), the colleague is emailed from the owner's mailbox every few days until they reply, their reply is recorded, "
            "and the owner is told. The owner must approve a colleague's entry. Not for a one-off reminder: use schedule for that.",
            {"type": "object",
             "properties": {"name": {"type": "string", "description": "Who the check-in is with."},
                            "email": {"type": "string", "description": "That person's own address, if known. Used to find their record."},
                            "every_days": {"type": "integer", "description": "Days between check-ins, 7 to 365. Monthly is 30. Default 60."},
                            "about": {"type": "string", "description": "The question to put to them, as the question itself, like: Who is the best founder you have met lately? Optional."},
                            "assignee": {"type": "string", "description": "The colleague whose job it is. Leave out if it is the owner's."},
                            "assignee_email": {"type": "string", "description": "That colleague's address. Leave out if it is the owner's job."},
                            "first_due": {"type": "string", "description": "Date of the first one, like 2026-12-01. Default: one interval from today."}},
             "required": ["name"]},
        )(checkin_add),
        t("checkin_list", "List the people to keep in touch with: ids, how often, whose job, when next, and what came of the last one.",
          {"type": "object", "properties": {}})(checkin_list),
        t(
            "checkin_done",
            "Record that a check-in happened, with what came of it in the owner's words. Use it when the owner says they have spoken to "
            "someone on the list. The next one is then due a full interval from today.",
            {"type": "object",
             "properties": {"who": {"type": "string", "description": "The entry's id, or the person's name."},
                            "result": {"type": "string", "description": "What came of it, as the owner told it. Empty if they did not say."}},
             "required": ["who"]},
        )(checkin_done),
        t("checkin_remove", "Take a person off the list of people to keep in touch with, by id or name.",
          {"type": "object", "properties": {"who": {"type": "string"}}, "required": ["who"]})(checkin_remove),
    ]


def build_files_tools(files: Any, send_file: Any, journal: Journal, gate: Gate | None, tool_fn: Any = None) -> list[Any]:
    from . import files as files_mod
    t = tool_fn or tool

    async def files_find(args: dict[str, Any]) -> dict[str, Any]:
        found = files.find(str(args.get("query", "")), 5)
        journal.write("tool", name="files_find", ok=True, results=len(found))
        taint_ = getattr(gate, "taint", None)
        if found and taint_ is not None:
            taint_.saw("a file you sent")
            for e in found:
                taint_.add(e.get("text", "")[:files_mod.SHOWN])
        if not found:
            return _ok("No kept file fits that. Kept files are the ones the owner sent you, and attachments and DocSend documents you have "
                       "read, since files began to be kept. If it may be an attachment in their mail that you have not read, say so and offer to look.")
        return _ok(files_mod.NOTE + "\n\n" + "\n".join(files.line(e, opening=True) for e in found)
                   + "\n\nIf one of these is plainly the file meant, send it with files_send. If more than one could be, ask the owner which.")

    async def files_send(args: dict[str, Any]) -> dict[str, Any]:
        entry = files.get(str(args.get("id", "")))
        if entry is None:
            journal.write("tool", name="files_send", ok=False, error="no such id")
            return _err("No kept file has that id. Use files_find to get the id.")
        problem = await send_file(entry)
        journal.write("tool", name="files_send", ok=not problem, id=entry["id"])
        return _err(problem) if problem else _ok(f"Sent {entry['name']} to the owner in this chat. Do not paste its contents; one line saying it is sent is enough.")

    return [
        t(
            "files_find",
            "Search the files kept for the owner so that they can be handed back: decks, documents and pictures they sent you, attachments you "
            "read in their mail, and documents you read from a DocSend link. "
            "Use it when the owner asks for a file back, or asks which files you have. Search by the company, the file's name or what "
            "it is about; an empty query lists the newest.",
            {"type": "object", "properties": {"query": {"type": "string", "description": "A few words: a company, a name, a topic. Empty for the newest files."}}},
        )(files_find),
        t(
            "files_send",
            "Send one kept file back to the owner in this chat, by its id from files_find. It can only go to the owner. To send a file to "
            "anyone else, say that this is not possible yet.",
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        )(files_send),
    ]


def build_watch_tools(watches: WatchStore, journal: Journal, gate: Gate | None, on_watch: Any, tool_fn: Any = None) -> list[Any]:
    t = tool_fn or tool
    async def watch(args: dict[str, Any]) -> dict[str, Any]:
        try:
            w = watches.add(args.get("text", ""), args.get("about", ""), args.get("repeat") or "once")
        except WatchError as e:
            journal.write("tool", name="watch", ok=False, error=str(e))
            return _err(str(e))
        journal.write("tool", name="watch", ok=True, id=w.id, about=w.about, repeat=w.repeat)
        if on_watch is not None:
            try:
                await on_watch()
            except Exception as e:
                journal.write("error", where="watch.activate", error=type(e).__name__, message=str(e)[:200])
                return _ok("Watching: " + w.describe() + " But the connector could not be told to send events, so it may not fire. Tell the owner.")
        return _ok("Watching: " + w.describe())

    async def list_watches(args: dict[str, Any]) -> dict[str, Any]:
        journal.write("tool", name="list_watches", ok=True)
        return _ok(watches.listing())

    async def cancel_watch(args: dict[str, Any]) -> dict[str, Any]:
        w = watches.cancel(str(args.get("id", "")))
        journal.write("tool", name="cancel_watch", ok=w is not None, id=args.get("id"))
        return _ok("Cancelled: " + w.describe()) if w else _err(f"There is no watch with id {args.get('id')}.")

    if gate is not None:
        watch = gate.guarded(WATCH_TOOL, watch)
    return [
        t(
            "watch",
            "Ask to be told when something happens in the owner's mail or calendar, such as a reply from a named person arriving or a "
            "meeting being moved. `text` says what to tell the owner about. Use `schedule` instead for anything that should happen at a time.",
            {"type": "object",
             "properties": {"text": {"type": "string", "description": "What to tell the owner about, e.g. 'Priya Nair replies about lunch on Friday'."},
                            "about": {"type": "string", "enum": ["mail", "calendar"]},
                            "repeat": {"type": "string", "enum": ["once", "every"], "description": "Default once: tell the owner the first time, then stop."}},
             "required": ["text", "about"]},
        )(watch),
        t("list_watches", "List what is currently being watched for, with ids.", {"type": "object", "properties": {}})(list_watches),
        t("cancel_watch", "Stop watching for one thing, by its id.",
          {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]})(cancel_watch),
    ]


def build_read_only_extras(
    services: Any,
    attio: Any,
    reviewer: Any,
    own_files: Any,
    portfolio: Any,
    browser: Any,
    journal: Journal,
    vouch: Any,
    tool_fn: Any = None,
) -> list[Any]:
    from .mcpapp import unattended
    t = tool_fn or tool

    reading: list[Any] = []
    for service in services:
        h, schemas = service.handlers(), service.schemas()
        h[f"{service.slug}_run"] = unattended(service, h[f"{service.slug}_run"], journal, vouch)
        reading += [t(n, schemas[n][0], schemas[n][1], services)(h[n]) for n in schemas]
    if attio is not None:
        h = attio.handlers()
        h["attio_run"] = unattended(attio, h["attio_run"], journal, vouch)
        reading += [t(n, attio_mod.SCHEMAS[n][0], attio_mod.SCHEMAS[n][1])(h[n]) for n in ("attio_find", "attio_run")]
    if reviewer is not None:
        from . import pipeline as pipeline_mod
        reading.append(t("pipeline_review", pipeline_mod.SCHEMA[0], pipeline_mod.SCHEMA[1])(reviewer.handler(getattr(attio, "taint", None), unattended=True)))
    if own_files is not None:
        h = own_files.handlers()
        reading += [t(n, anyapp_mod.SCHEMAS[n][0], anyapp_mod.SCHEMAS[n][1])(h[n]) for n in ("app_find", "app_run")]
    if portfolio is not None:
        from . import portfolio as portfolio_mod
        ph = portfolio.handlers(journal)
        reading.append(t("portfolio_show", portfolio_mod.SCHEMAS["portfolio_show"][0], portfolio_mod.SCHEMAS["portfolio_show"][1])(ph["portfolio_show"]))
        reading.append(t("portfolio_fund_summary", portfolio_mod.SCHEMAS["portfolio_fund_summary"][0], portfolio_mod.SCHEMAS["portfolio_fund_summary"][1])(ph["portfolio_fund_summary"]))
    if browser is not None and vouch is not None:
        reading.append(t("browse", browser_mod.SCHEMA[0], browser_mod.SCHEMA[1])(browser_mod.unattended(browser, journal, vouch)))
    return reading
