"""Acting later: reminders, routines and the loop that runs them.

Two kinds of job:

  reminder   a fixed message, sent at a time. Plain code sends it. No model is
             involved, so it costs nothing and cannot be talked out of it.
  routine    a task for the agent, run at a time with nobody watching. It runs
             on a separate, read-only agent and its result is sent to the owner.

Every run ends as exactly one of three recorded outcomes:

  delivered  something was sent to the owner
  quiet      a routine decided there was nothing worth saying
  failed     it could not be done; the owner is told, so silence never means failure

A reminder that cannot be sent (the network is down, or WhatsApp refuses it because the
owner has not written for 24 hours) is not thrown away. It is tried on the second channel
if there is one, and otherwise again after 1, 5, 15 and 30 minutes, and only then recorded
as failed. A reminder is sent before it is recorded as delivered, so a crash between the
two means it is sent twice, never lost.

Times are local wall-clock times without a zone ("2026-11-18T09:00"), taken from
the same clock that stamps the owner's messages.

A routine may carry one standing permission, a permit: to add rows at the bottom of one
tab of one spreadsheet of the owner's. The owner approves it once, when the routine is set
up, with the spreadsheet, the tab, the columns and the most rows a day in the question.
The routine itself still can only read. It ends its reply with the rows as data, and code
here checks them against the permit and makes the one write. So what the routine read on
the web can change what a row says, and nothing else: not where it goes, not how many,
not whether anything is edited or removed.
"""
from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from .journal import Journal, Ledger, looks_offline
from .storage import atomic_write_json

# "half-hourly" is the standing check: a routine that looks every thirty minutes and says nothing unless there is something
# to say. It is a routine like any other: read-only, held to the day's budget, cancelled with one command.
REPEATS = ("once", "half-hourly", "hourly", "daily", "weekdays", "weekly")
MAX_JOBS = 50
MAX_TEXT = 600
NO_REPLY = "NO_REPLY"       # what a routine answers when there is nothing worth sending
LATE_AFTER = timedelta(minutes=5)
RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=30))
ROWS_A_DAY = 20             # what a permit allows when the owner named no number
MOST_ROWS_A_DAY = 100       # the most a permit may allow
PERMIT_COLUMNS = 12
SAME_ROW_DAYS = 30          # a row whose first cell was added in the last so many days is not added again
PERMIT_FAILS = 3            # after this many runs in a row whose write failed, the permit is switched off and the owner told
ROWS_MARK = "ROWS"
ROWS_PROMPT = """

ROWS FOR THE OWNER'S SPREADSHEET (this part is added by the program). The owner has allowed this routine to add rows to one spreadsheet of theirs. You do not write there yourself: the program does, from your reply. After your message to the owner, write a line that says only ROWS, and after it one JSON object on each line, one for each new row, with exactly these keys: {keys}. The first key is what makes a row itself (a name, a link, an id): the program leaves out a row whose first value it has already added. Values are short plain text. At most {left} more rows can be added today; put the most important first. Give only rows that are new and that the instructions ask for. If there are none, leave the ROWS line out. The program tells the owner what was added, so your message need not list the rows."""


class ScheduleError(Exception):
    """A refusal the model should be told about."""


@dataclass
class Job:
    id: str
    kind: str          # reminder | routine
    text: str          # the reminder's message, or the routine's instructions
    next_run: datetime
    repeat: str
    created: datetime
    until: datetime | None = None             # a repeating reminder only: after this time it is removed, and nothing more is said
    quiet: tuple[str, str] | None = None      # a repeating reminder only: (from, to) as HH:MM; a firing inside these hours is skipped

    def describe(self, limit: int | None = None) -> str:
        when = self.next_run.strftime("%a %d %b %Y, %H:%M")
        every = "" if self.repeat == "once" else f", repeating {self.repeat}"
        every += f" until {self.until:%a %d %b %Y, %H:%M}" if self.until is not None else ""
        every += f", silent from {self.quiet[0]} to {self.quiet[1]}" if self.quiet is not None else ""
        text = self.text if limit is None or len(self.text) <= limit else self.text[:limit].rstrip() + "…"
        return f"[{self.id}] {self.kind} at {when}{every}: {text}"


def in_quiet(t: datetime, quiet: tuple[str, str] | None) -> bool:
    """Whether a time of day falls in the quiet hours: from the first time up to, and not including, the second.
    The second may be the smaller, for hours that run over midnight (23:00 to 07:00)."""
    if quiet is None:
        return False
    at, start, end = t.strftime("%H:%M"), quiet[0], quiet[1]
    return start <= at < end if start < end else (at >= start or at < end)


def clean_window(kind: str, repeat: str, when: datetime, now: datetime, until: Any, quiet_from: Any, quiet_to: Any) -> tuple[datetime | None, tuple[str, str] | None]:
    """An end time and quiet hours for a repeating reminder, checked. Raises ScheduleError."""
    until, quiet_from, quiet_to = (" ".join(str(v or "").split()) for v in (until, quiet_from, quiet_to))
    if not (until or quiet_from or quiet_to):
        return None, None
    if kind != "reminder" or repeat == "once":
        raise ScheduleError("`until`, `quiet_from` and `quiet_to` are for a repeating reminder only. Leave them out, or give `repeat`.")
    end = None
    if until:
        try:
            end = datetime.fromisoformat(until).replace(second=0, microsecond=0)
        except ValueError:
            raise ScheduleError("`until` must be a local date and time like 2026-11-19T09:00.") from None
        if end.tzinfo is not None:
            raise ScheduleError("Give `until` as local time with no zone or offset, like 2026-11-19T09:00.")
        if end <= now:
            raise ScheduleError(f"`until` ({end:%Y-%m-%d %H:%M}) is in the past. It is now {now:%Y-%m-%d %H:%M}.")
        if end < when:
            raise ScheduleError("`until` is before the first reminder in `when`, so it would never be sent.")
    quiet = None
    if quiet_from or quiet_to:
        times = []
        for name, value in (("quiet_from", quiet_from), ("quiet_to", quiet_to)):
            m = re.fullmatch(r"(\d{1,2}):(\d\d)", value)
            if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
                raise ScheduleError(f"`{name}` must be a time of day like 23:00. Quiet hours need both `quiet_from` and `quiet_to`.")
            times.append(f"{int(m.group(1)):02d}:{m.group(2)}")
        if times[0] == times[1]:
            raise ScheduleError("Quiet hours from a time to the same time would cover the whole day, and the reminder would never be sent.")
        quiet = (times[0], times[1])
    return end, quiet


def parse_when(value: str, now: datetime) -> datetime:
    try:
        when = datetime.fromisoformat(str(value).strip())
    except ValueError as e:
        raise ScheduleError("`when` must be a local date and time like 2026-11-18T09:00.") from e
    if when.tzinfo is not None:
        raise ScheduleError("Give `when` as local time with no zone or offset, like 2026-11-18T09:00.")
    if when < now - timedelta(minutes=1):
        raise ScheduleError(f"That time ({when:%Y-%m-%d %H:%M}) is in the past. It is now {now:%Y-%m-%d %H:%M}.")
    if when > now + timedelta(days=730):
        raise ScheduleError("That is more than two years away.")
    return when.replace(second=0, microsecond=0)


def clean_writes(writes: Any) -> dict[str, Any]:
    """The one kind of permit there is, checked: rows added to one tab of one spreadsheet. Raises ScheduleError.

    The same check runs when the owner is asked and when the permit is stored, so what was approved is what is kept.
    """
    if not isinstance(writes, dict):
        raise ScheduleError("`writes` must be an object with sheet_id, tab and columns.")
    given = " ".join(str(writes.get("sheet_id") or "").split())
    inside = re.search(r"/d/([A-Za-z0-9_-]+)", given)
    sheet = inside.group(1) if inside else given
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,120}", sheet):
        raise ScheduleError("`writes.sheet_id` must be the spreadsheet's id or its link. Find the spreadsheet first; do not guess an id.")
    tab = " ".join(str(writes.get("tab") or "").split())
    if not tab or len(tab) > 80:
        raise ScheduleError("`writes.tab` must be the name of the tab the rows go in, at most 80 characters.")
    columns = [" ".join(str(c).split())[:40] for c in (writes.get("columns") if isinstance(writes.get("columns"), list) else [])]
    columns = [c for c in columns if c]
    if not columns or len(columns) > PERMIT_COLUMNS or len({c.casefold() for c in columns}) != len(columns):
        raise ScheduleError(f"`writes.columns` must name the columns of a row, in order: between 1 and {PERMIT_COLUMNS}, each different.")
    try:
        per_day = int(writes.get("per_day") or ROWS_A_DAY)
    except (TypeError, ValueError):
        raise ScheduleError("`writes.per_day` must be a number of rows.") from None
    if not 1 <= per_day <= MOST_ROWS_A_DAY:
        raise ScheduleError(f"A routine may add at most {MOST_ROWS_A_DAY} rows a day. Give `writes.per_day` between 1 and {MOST_ROWS_A_DAY}.")
    return {"action": "sheet_append", "target": sheet, "tab": tab, "account": " ".join(str(writes.get("account") or "").split())[:60],
            "columns": columns, "per_day": per_day}


def describe_writes(writes: Any) -> str:
    """What the owner is shown about a permit before approving it, in the program's words and from the checked inputs."""
    w = clean_writes(writes)
    return ("It may also add rows to a spreadsheet of yours, which is why I am asking.\n"
            f"Spreadsheet: https://docs.google.com/spreadsheets/d/{w['target']}\n"
            f"Tab: {w['tab']}\n"
            f"Columns: {', '.join(w['columns'])}\n"
            f"At most {w['per_day']} row{'s' if w['per_day'] != 1 else ''} a day, added at the bottom as plain text.\n"
            "It cannot edit or delete rows, write anywhere else or send anything. I do not know who else can open that spreadsheet: "
            "anyone who can will see the rows. After every run I tell you what was added. Cancel the routine to stop it.")


def split_rows(text: str) -> tuple[str, list[str]]:
    """A routine's reply as (the message for the owner, the lines after the last line that says only ROWS)."""
    marks = list(re.finditer(rf"(?m)^[ \t*#`]*{ROWS_MARK}[ \t*:`]*$", text or ""))
    if not marks:
        return (text or "").strip(), []
    return text[:marks[-1].start()].strip(), [line.strip() for line in text[marks[-1].end():].splitlines() if line.strip().startswith("{")]


def next_occurrence(after: datetime, repeat: str, now: datetime, quiet: tuple[str, str] | None = None) -> datetime | None:
    """The first time later than `now` on this job's rhythm, or None for a one-off. With quiet hours, the first such
    time outside them: a firing inside them is skipped, not kept for later. None too if the rhythm never leaves them."""
    if repeat == "once":
        return None
    step = {"half-hourly": timedelta(minutes=30), "hourly": timedelta(hours=1), "daily": timedelta(days=1), "weekdays": timedelta(days=1),
            "weekly": timedelta(days=7)}[repeat]
    t = after + step
    while t <= now or (repeat == "weekdays" and t.weekday() >= 5):
        t += step
    for _ in range(400):        # a daily reminder at an hour inside its own quiet hours would otherwise be looked for without end
        if not in_quiet(t, quiet) and not (repeat == "weekdays" and t.weekday() >= 5):
            return t
        t += step
    return None


class ScheduleStore:
    def __init__(self, path: Path, now: Callable[[], datetime] = datetime.now):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute("create table if not exists jobs (id text primary key, kind text, text text, "
                         "next_run text, repeat text, created text)")
        self._db.execute("create table if not exists runs (job_id text, kind text, due text, ran text, "
                         "outcome text, detail text, cost_usd real)")
        # A routine's standing permission to add rows to one spreadsheet (see the top of this file). It is keyed by the
        # job's id and kept in the same file as the job, so it cannot outlive the routine or come to belong to another.
        self._db.execute("create table if not exists permits (job_id text primary key, action text, target text, tab text, account text, "
                         "columns text, per_day integer, state text, fails integer)")
        self._db.execute("create table if not exists permit_log (job_id text, day text, key text)")
        # A repeating reminder's end time and quiet hours. Beside the job and under its id, so they survive a restart
        # and go when the job goes.
        self._db.execute("create table if not exists windows (job_id text primary key, until text, quiet_from text, quiet_to text)")
        self._pending: list[str] = []     # human-readable changes since the last pop_changes()

    # --- a routine's permit ---------------------------------------------------------------
    def permit(self, job_id: str) -> dict[str, Any] | None:
        r = self._db.execute("select action, target, tab, account, columns, per_day, state, fails from permits where job_id = ?", (job_id,)).fetchone()
        if r is None:
            return None
        import json
        return {"job": job_id, "action": r[0], "target": r[1], "tab": r[2], "account": r[3], "columns": json.loads(r[4]), "per_day": r[5],
                "state": r[6], "fails": r[7]}

    def permit_rows_today(self, job_id: str) -> int:
        return self._db.execute("select count(*) from permit_log where job_id = ? and day = ?", (job_id, self._now().date().isoformat())).fetchone()[0]

    def permit_seen(self, job_id: str) -> set[str]:
        """The first cells of the rows this routine added in the last SAME_ROW_DAYS days."""
        since = (self._now().date() - timedelta(days=SAME_ROW_DAYS)).isoformat()
        self._db.execute("delete from permit_log where day < ?", (since,))
        return {r[0] for r in self._db.execute("select key from permit_log where job_id = ?", (job_id,))}

    def permit_wrote(self, job_id: str, keys: list[str]) -> None:
        day = self._now().date().isoformat()
        self._db.executemany("insert into permit_log values (?,?,?)", [(job_id, day, k) for k in keys])
        self._db.execute("update permits set fails = 0 where job_id = ?", (job_id,))

    def permit_failed(self, job_id: str) -> int:
        """Count one run whose write failed. Returns how many in a row; at PERMIT_FAILS the permit is switched off."""
        self._db.execute("update permits set fails = fails + 1 where job_id = ?", (job_id,))
        fails = self._db.execute("select fails from permits where job_id = ?", (job_id,)).fetchone()[0]
        if fails >= PERMIT_FAILS:
            self._db.execute("update permits set state = 'off' where job_id = ?", (job_id,))
        return fails

    def _forget_permit(self, job_id: str) -> None:
        self._db.execute("delete from permits where job_id = ?", (job_id,))
        self._db.execute("delete from permit_log where job_id = ?", (job_id,))

    def add(self, kind: str, text: str, when: str, repeat: str = "once", writes: Any = None, until: Any = None,
            quiet_from: Any = None, quiet_to: Any = None) -> Job:
        text = " ".join(str(text).split())
        if kind == "reminder":
            # The word is added when the message is sent. A model that writes it too would have the owner read it twice.
            text = re.sub(r"^(?:(?:reminder|\u0930\u093f\u092e\u093e\u0907\u0902\u0921\u0930)\s*[:\-\u2013\u2014]\s*)+", "", text, flags=re.I).strip()
        if kind not in ("reminder", "routine"):
            raise ScheduleError("kind must be reminder or routine.")
        if not text:
            raise ScheduleError("There is nothing to schedule.")
        if len(text) > MAX_TEXT:
            raise ScheduleError(f"Too long: {len(text)} characters, and the limit is {MAX_TEXT}.")
        repeat = (repeat or "once").strip().lower()
        if repeat not in REPEATS:
            raise ScheduleError("repeat must be one of: " + ", ".join(REPEATS) + ".")
        if len(self.jobs()) >= MAX_JOBS:
            raise ScheduleError(f"There are already {MAX_JOBS} scheduled jobs. Cancel one first.")
        permit = None
        if writes:
            if kind != "routine":
                raise ScheduleError("Only a routine can be allowed to add rows. A reminder is a fixed message.")
            permit = clean_writes(writes)
        now = self._now()
        taken = {j.id for j in self.jobs()}
        job_id = secrets.token_hex(2)
        while job_id in taken:       # ids are short so they are easy to type; that makes a clash possible
            job_id = secrets.token_hex(2)
        job = Job(job_id, kind, text, parse_when(when, now), repeat, now)
        job.until, job.quiet = clean_window(kind, repeat, job.next_run, now, until, quiet_from, quiet_to)
        if in_quiet(job.next_run, job.quiet):
            # The first time asked for is inside the quiet hours: it starts at the first repeat after them.
            first = next_occurrence(job.next_run, repeat, job.next_run, job.quiet)
            if first is None:
                raise ScheduleError("Every one of these reminders would fall inside the quiet hours, so none would be sent.")
            job.next_run = first
        if job.until is not None and job.next_run > job.until:
            raise ScheduleError("With these quiet hours the first reminder would come after `until`, so none would be sent.")
        self._db.execute("insert into jobs values (?,?,?,?,?,?)",
                         (job.id, kind, text, job.next_run.isoformat(), repeat, now.isoformat()))
        self._db.execute("delete from windows where job_id = ?", (job.id,))      # ids are reused in time
        if job.until is not None or job.quiet is not None:
            self._db.execute("insert into windows values (?,?,?,?)", (job.id, job.until.isoformat() if job.until else "",
                                                                     job.quiet[0] if job.quiet else "", job.quiet[1] if job.quiet else ""))
        if permit is not None:
            import json
            self._forget_permit(job.id)       # ids are reused in time; nothing left by an earlier job may attach to this one
            self._db.execute("insert into permits values (?,?,?,?,?,?,?,?,?)",
                             (job.id, permit["action"], permit["target"], permit["tab"], permit["account"],
                              json.dumps(permit["columns"], ensure_ascii=False), permit["per_day"], "on", 0))
        self._pending.append("set " + job.describe(limit=140) + (self._permit_words(job.id) if permit is not None else ""))
        return job

    def _permit_words(self, job_id: str) -> str:
        p = self.permit(job_id)
        if p is None:
            return ""
        if p["state"] != "on":
            return " (its adding of rows is switched off)"
        target = str(p["target"] or "").strip()
        if len(target) >= 20 and " " not in target:
            return f" (may add up to {p['per_day']} rows a day to the tab {p['tab']})"
        return f" (may add up to {p['per_day']} rows a day to the tab {p['tab']} of the spreadsheet {target})"

    def jobs(self) -> list[Job]:
        rows = self._db.execute("select id, kind, text, next_run, repeat, created, until, quiet_from, quiet_to from jobs "
                                "left join windows on windows.job_id = jobs.id order by next_run")
        return [Job(r[0], r[1], r[2], datetime.fromisoformat(r[3]), r[4], datetime.fromisoformat(r[5]),
                    datetime.fromisoformat(r[6]) if r[6] else None, (r[7], r[8]) if r[7] and r[8] else None) for r in rows]

    def due(self) -> list[Job]:
        now = self._now()
        return [j for j in self.jobs() if j.next_run <= now]

    def cancel(self, job_id: str, by: str = "model") -> Job | None:
        job = next((j for j in self.jobs() if j.id == job_id.strip("[] ")), None)
        if job is None:
            return None
        self._db.execute("delete from jobs where id = ?", (job.id,))
        self._db.execute("delete from windows where job_id = ?", (job.id,))
        self._forget_permit(job.id)       # the permission ends with the routine
        if by == "model":
            self._pending.append("cancelled " + job.describe(limit=140))
        return job

    def postpone(self, job: Job, until: datetime) -> None:
        """Try this job again later, without recording a run."""
        self._db.execute("update jobs set next_run = ? where id = ?", (until.isoformat(), job.id))

    def finish(self, job: Job, outcome: str, detail: str = "", cost_usd: float = 0.0) -> None:
        """Record one run and move the job on: to its next time, or out of the table."""
        now = self._now()
        self._db.execute("insert into runs values (?,?,?,?,?,?,?)",
                         (job.id, job.kind, job.next_run.isoformat(), now.isoformat(), outcome, detail[:500], cost_usd))
        nxt = next_occurrence(job.next_run, job.repeat, now, job.quiet)
        if nxt is None or (job.until is not None and nxt > job.until):
            # A one-off that has run, or a repeating reminder whose next time would be past its end: removed, in silence.
            self._db.execute("delete from jobs where id = ?", (job.id,))
            self._db.execute("delete from windows where job_id = ?", (job.id,))
            self._forget_permit(job.id)
        else:
            self._db.execute("update jobs set next_run = ? where id = ?", (nxt.isoformat(), job.id))

    def runs(self) -> list[dict[str, Any]]:
        cols = ("job_id", "kind", "due", "ran", "outcome", "detail", "cost_usd")
        return [dict(zip(cols, r)) for r in self._db.execute("select * from runs order by ran")]

    def listing(self) -> str:
        jobs = self.jobs()
        # Each job with its last run. The time shown first is the NEXT run; shown that alone, the model told the owner that
        # routines which had run that morning had "not run yet".
        last: dict[str, tuple[str, str]] = {}
        try:
            for job_id, ran, outcome in self._db.execute("select job_id, ran, outcome from runs order by ran"):
                last[str(job_id)] = (str(ran), str(outcome))
        except Exception:
            last = {}

        def ran(job_id: str) -> str:
            if job_id not in last:
                return ""
            when, outcome = last[job_id]
            return f" (that is its next run; it last ran {when[:16].replace('T', ' ')}: {outcome})"
        return "\n".join(j.describe() + self._permit_words(j.id) + ran(j.id) for j in jobs) if jobs else "(nothing scheduled)"

    def pop_changes(self) -> list[str]:
        out, self._pending = self._pending, []
        return out


class Chat(Protocol):
    async def send(self, text: str) -> None: ...


# Runs a routine's instructions on the read-only agent. Returns (status, text, cost_usd).
RunRoutine = Callable[[str], Awaitable[tuple[str, str, float]]]


class Scheduler:
    def __init__(self, store: ScheduleStore, chat: Chat, journal: Journal, ledger: Ledger, daily_usd: float,
                 run_routine: RunRoutine, now: Callable[[], datetime] = datetime.now,
                 on_delivered: Callable[[str], None] | None = None, tick_s: float = 20.0, fallback: Chat | None = None,
                 history_file: Any = None, append: Callable[[dict[str, Any], list[list[str]]], Awaitable[None]] | None = None):
        self._append = append                            # adds rows to a spreadsheet of the owner's, for a routine with a permit
        self._store, self._chat, self._journal, self._ledger = store, chat, journal, ledger
        self._daily_usd, self._run_routine, self._now = daily_usd, run_routine, now
        self._on_delivered = on_delivered or (lambda text: None)
        self._tick_s = tick_s
        self._fallback = fallback                        # a second channel, used when the first refuses a message
        self._unsaid: list[str] = []                     # failures the owner has not been told of yet
        self._unsaid_logged = False
        self._retries: dict[str, tuple[int, datetime]] = {}     # job id -> (tries so far, when it was first due)
        self._history_file = history_file                # what each routine sent the last few times, so it does not repeat itself
        # Retries in hand and failures not yet announced were held in memory only: a restart in the middle of a retry
        # forgot how many tries there had been and when the job was really due, and lost any failure the owner had not
        # yet been told of. They are kept in a small file beside the history, and read back here.
        self._state_file = history_file.with_name("schedule_state.json") if history_file is not None and hasattr(history_file, "with_name") else None
        self._restore()
        try:
            import inspect
            self._takes_previous = len(inspect.signature(run_routine).parameters) >= 2
            # A runner that takes `asked` is told the routine's instructions as they are stored, apart from anything
            # code adds to them for the run, so that a lookup can be judged against the owner's words alone (gate.py).
            self._takes_asked = "asked" in inspect.signature(run_routine).parameters
        except (TypeError, ValueError):
            self._takes_previous = self._takes_asked = False

    def _restore(self) -> None:
        if self._state_file is None:
            return
        try:
            import json
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            self._unsaid = [str(x) for x in data.get("unsaid", [])][-20:]
            self._retries = {str(k): (int(v[0]), datetime.fromisoformat(v[1])) for k, v in (data.get("retries") or {}).items()}
        except (OSError, ValueError, TypeError, IndexError):
            pass

    def _keep(self) -> None:
        if self._state_file is None:
            return
        try:
            atomic_write_json(self._state_file, {"unsaid": self._unsaid[-20:], "retries": {k: [n, due.isoformat()] for k, (n, due) in self._retries.items()}})
        except OSError as e:
            self._journal.write("error", where="scheduler.state", error=type(e).__name__)

    def _sent_before(self, job_id: str) -> tuple[str, ...]:
        try:
            import json
            return tuple(json.loads(self._history_file.read_text(encoding="utf-8")).get(job_id, [])) if self._history_file else ()
        except (OSError, ValueError):
            return ()

    def _remember_sent(self, job_id: str, text: str) -> None:
        if not self._history_file:
            return
        try:
            import json
            try:
                data = json.loads(self._history_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            data[job_id] = (data.get(job_id, []) + [text[:3000]])[-3:]
            atomic_write_json(self._history_file, data)
        except OSError as e:
            self._journal.write("error", where="scheduler.history", error=type(e).__name__)

    async def _send(self, text: str) -> None:
        try:
            await self._chat.send(text)
        except Exception as e:
            if self._fallback is None:
                raise
            self._journal.write("error", where="scheduler.send", error=type(e).__name__, message=str(e)[:200], fallback=True)
            await self._fallback.send(text)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as e:     # the loop must outlive any one bad job
                self._journal.write("error", where="scheduler.tick", error=type(e).__name__, message=str(e)[:300])
            await asyncio.sleep(self._tick_s)

    async def tick(self) -> int:
        """Run every job that is due. Returns how many ran."""
        if self._unsaid:
            await self._say_unsaid()
            self._keep()            # what has now been said is no longer owed after a restart
        due = self._store.due()
        for job in due:
            await self._run(job)
        return len(due)

    async def _run(self, job: Job) -> None:
        tries, due = self._retries.get(job.id, (0, job.next_run))
        late = self._now() - due > LATE_AFTER
        why = "I could not send it then" if tries else "I was not running"
        suffix = f" (This was due at {due:%H:%M on %a %d %b} and is late because {why}.)" if late else ""
        outcome, detail, cost = "failed", "", 0.0
        if job.kind == "reminder" and (job.until is not None or job.quiet is not None):
            # A reminder with an end or quiet hours that comes due outside them (the program was not running, or a
            # message could not be sent until now) is not sent late: after the end it would be about something that is
            # over, and in the quiet hours it would be the very thing the owner asked not to get.
            now = self._now()
            over = job.until is not None and now > job.until + LATE_AFTER
            if over or in_quiet(now, job.quiet):
                self._retries.pop(job.id, None)
                if tries:
                    job.next_run = due
                self._store.finish(job, "quiet", "past its end" if over else "inside its quiet hours")
                self._journal.write("scheduled_run", job=job.id, job_kind=job.kind, outcome="quiet", detail="past its end" if over else "inside its quiet hours")
                self._keep()
                return
        try:
            if job.kind == "reminder":
                await self._send(f"Reminder: {job.text}{suffix}")
                self._on_delivered(f"Reminder: {job.text}")
                outcome = "delivered"
            else:
                outcome, detail, cost = await self._routine(job, suffix)
        except Exception as e:
            outcome, detail = "failed", f"{type(e).__name__}: {e}"
        if outcome == "failed" and job.kind == "routine" and tries < 1 and looks_offline(detail):
            # It could not reach something. Nobody is watching, and a daily routine would otherwise be lost until
            # tomorrow: run it once more in five minutes. Only once, because each run costs.
            self._retries[job.id] = (tries + 1, due)
            self._keep()
            self._store.postpone(job, self._now() + RETRY_AFTER[1])
            self._journal.write("scheduled_run", job=job.id, job_kind=job.kind, outcome="retrying", detail=detail[:200], attempt=tries + 1, cost_usd=cost)
            return
        if outcome == "failed" and job.kind == "reminder" and tries < len(RETRY_AFTER):
            # The message did not leave. Keep the reminder and try again shortly; do not delete it.
            self._retries[job.id] = (tries + 1, due)
            self._keep()
            self._store.postpone(job, self._now() + RETRY_AFTER[tries])
            self._journal.write("scheduled_run", job=job.id, job_kind=job.kind, outcome="retrying", detail=detail[:200], attempt=tries + 1)
            return
        self._retries.pop(job.id, None)
        if tries:       # the job's place in its rhythm is counted from when it was really due
            job.next_run = due
        self._store.finish(job, outcome, detail, cost)
        self._journal.write("scheduled_run", job=job.id, job_kind=job.kind, outcome=outcome, detail=detail[:200],
                            cost_usd=cost, late=late)
        if outcome == "failed":
            self._unsaid.append(f"A scheduled {job.kind} failed and was not carried out: \"{job.text[:120]}\". Reason: {detail or 'unknown'}.")
        self._keep()
        await self._say_unsaid()
        self._keep()

    async def _say_unsaid(self) -> None:
        """Tell the owner of failures they have not heard of yet. Silence must never mean failure, so a notice that
        could not be sent (the same outage that failed the job, usually) is kept and sent when a message next gets out."""
        while self._unsaid:
            try:
                await self._send(self._unsaid[0])
            except Exception as e:
                if not self._unsaid_logged:
                    self._unsaid_logged = True
                    self._journal.write("offline" if looks_offline(e) else "error", where="scheduler.announce", error=type(e).__name__, waiting=len(self._unsaid))
                del self._unsaid[:-20]          # never an unbounded pile
                return
            self._unsaid.pop(0)
            self._unsaid_logged = False

    async def _routine(self, job: Job, suffix: str) -> tuple[str, str, float]:
        permit = self._store.permit(job.id) if hasattr(self._store, "permit") else None
        instructions = job.text
        if permit is not None and permit["state"] == "on":
            # The routine is told the shape of a row by code, at each run, from the permit: never by its own instructions.
            left = max(0, permit["per_day"] - self._store.permit_rows_today(job.id))
            instructions += ROWS_PROMPT.format(keys=", ".join(f'"{c}"' for c in permit["columns"]), left=left)
        if self._takes_asked:
            status, text, cost = await self._run_routine(instructions, self._sent_before(job.id), asked=job.text)
        else:
            status, text, cost = await (self._run_routine(instructions, self._sent_before(job.id)) if self._takes_previous else self._run_routine(instructions))
        self._journal.write("task_end", status=status, cost_usd=cost, routine=job.id)      # the ledger counts this line
        text = (text or "").strip()
        if status != "done":
            took_too_long = status == "error" and getattr(self._run_routine, "runner", None) is not None and getattr(self._run_routine.runner, "timed_out", False)
            return "failed", f"the routine ended as '{status}'" + (": it timed out waiting for a service" if took_too_long else ""), cost
        if not text:
            return "failed", "the routine produced nothing", cost
        if permit is not None and permit["state"] == "on":
            # With a permit the owner hears after every run, also one with nothing to say: a routine that may write and
            # is silent would leave them unable to tell "nothing new" from "stopped working".
            text, lines = split_rows(text)
            said = "" if text.strip(" .\"'`").upper() == NO_REPLY else text
            report = await self._write_rows(job, permit, lines)
            await self._send(f"{said}\n\n{report}".strip() + f"\n\n(Scheduled routine [{job.id}]){suffix}")
            self._on_delivered(f"{said}\n\n{report}".strip())
            if said:
                self._remember_sent(job.id, said)
            return "delivered", "", cost
        if text.strip(" .\"'`").upper() == NO_REPLY:
            return "quiet", "", cost
        await self._send(f"{text}\n\n(Scheduled routine [{job.id}]){suffix}")
        self._on_delivered(text)
        self._remember_sent(job.id, text)
        return "delivered", "", cost

    async def _write_rows(self, job: Job, permit: dict[str, Any], lines: list[str]) -> str:
        """Add the rows a routine gave to the one place its permit names. Returns the line the owner is told.

        Everything about the write is decided here, from the permit: the spreadsheet, the tab, the columns, how many
        today. The routine supplies the words in the cells and nothing else. One write for the run, never repeated.
        """
        from .batch import MAX_VALUE_CHARS, _cell, parse
        tab = permit["tab"]
        seen, rows, keys, already, unreadable = self._store.permit_seen(job.id), [], [], 0, 0
        for line in lines:
            got = parse(line, permit["columns"])
            row = [_cell(got[c])[:MAX_VALUE_CHARS] for c in permit["columns"]] if got is not None else []
            key = " ".join(row[0].split()).casefold() if row else ""
            if not key:
                unreadable += 1         # not a row, or a row with nothing in the cell that says which row it is
            elif key in seen or key in keys:
                already += 1
            else:
                rows.append(row)
                keys.append(key)
        left = max(0, permit["per_day"] - self._store.permit_rows_today(job.id))
        over = max(0, len(rows) - left)
        rows, keys = rows[:left], keys[:left]
        extra = ((f" {already} I had already added." if already else "")
                 + (f" {over} more {'was' if over == 1 else 'were'} left out: the limit of {permit['per_day']} a day was reached." if over else "")
                 + (f" {unreadable} I could not read as a row." if unreadable else ""))
        if not rows:
            self._journal.write("permit_write", job=job.id, target=permit["target"], rows=0, ok=True, already=already, over=over)
            return f"Nothing was added to the tab {tab}." + extra
        try:
            if self._append is None:
                raise RuntimeError("no spreadsheet is connected")
            await self._append({"id": permit["target"], "tab": tab, "account": permit["account"]}, rows)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Not tried again: the spreadsheet may have taken the rows and lost the answer, and a second try would add them twice.
            fails = self._store.permit_failed(job.id)
            self._journal.write("permit_write", job=job.id, target=permit["target"], rows=len(rows), ok=False, error=f"{type(e).__name__}: {str(e)[:120]}", fails=fails)
            off = (f" That is {PERMIT_FAILS} runs in a row, so I have switched this routine's adding of rows off. To have it write again, "
                   "cancel it and set it up again." if fails >= PERMIT_FAILS else "")
            return (f"I could not add {len(rows)} row{'s' if len(rows) != 1 else ''} to the tab {tab} ({type(e).__name__}). I did not try again. "
                    "They may still have arrived, so look at the spreadsheet before the next run." + off)
        self._store.permit_wrote(job.id, keys)
        self._journal.write("permit_write", job=job.id, target=permit["target"], rows=len(rows), ok=True, already=already, over=over)
        return (f"Added {len(rows)} row{'s' if len(rows) != 1 else ''} to the tab {tab}; {left - len(rows)} more can be added today." + extra)
