"""Persistent multi-day Goal & Project Engine.

A task in a conversation lasts minutes; a real project (planning a trip, negotiating a bill, closing a filing,
shipping a mini-app) spans days, waits on external emails or calendar dates, and survives restarts.

What holds, by code and not by instruction:
  * atomic persistence  all goal state is saved crash-safely (0o600) in `data_dir/goals.json`.
  * event & time wakes  a waiting goal wakes automatically when its timer arrives or when an arriving email or watch
                        matches its wait condition (sender or keywords), notifying the owner or resuming cleanly.
  * dependency order    steps can declare dependencies; a step cannot be marked done before its prerequisites finish
                        unless explicitly skipped.
  * taint-gated writes  creating or mutating goals runs unasked from the owner's own words, and asks for approval once
                        the task has read untrusted outside material (mail, web, files) so planted text cannot hijack
                        long-running autonomous plans.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from .gate import ALLOW, ASK, Gate
from .journal import Journal
from .storage import atomic_write_json

GOAL_CREATE = "mcp__odysseus__goal_create"
GOAL_UPDATE = "mcp__odysseus__goal_update"
GOAL_STEP = "mcp__odysseus__goal_step"
GOAL_LIST = "mcp__odysseus__goal_list"
GOAL_GET = "mcp__odysseus__goal_get"

GUARDED = {
    "goal_create": GOAL_CREATE,
    "goal_update": GOAL_UPDATE,
    "goal_step": GOAL_STEP,
}

MAX_GOALS = 100
MAX_STEPS = 40
MAX_HISTORY = 40
GOAL_STATUSES = frozenset({"active", "waiting", "paused", "completed", "cancelled"})
STEP_STATUSES = frozenset({"pending", "in_progress", "waiting", "done", "skipped", "failed"})
WAIT_KINDS = frozenset({"", "reply", "watch", "time", "approval", "manual"})


class GoalError(Exception):
    pass


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _clean(text: Any, limit: int = 400) -> str:
    return " ".join(str(text or "").split())[:limit]


def _parse_iso(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=None)
    except ValueError:
        return None


def describe_goal_write(args: dict[str, Any], action: str, sources: list[str]) -> str:
    why = ", ".join(sources) if sources else "outside material"
    title = _clean(args.get("title") or args.get("id") or "goal", 120)
    extra = ""
    if args.get("objective"):
        extra += f"\nObjective: {_clean(args['objective'], 260)}"
    if args.get("steps") and isinstance(args["steps"], list):
        preview = "; ".join(_clean(s.get("title") if isinstance(s, dict) else s, 60) for s in args["steps"][:6])
        extra += f"\nSteps: {preview}"
    if args.get("status"):
        extra += f"\nStatus: {_clean(args['status'], 40)}"
    if args.get("note"):
        extra += f"\nNote: {_clean(args['note'], 200)}"
    return (
        f"{action} ({title})?{extra}\n\n"
        f"I am asking because during this task I read {why}, which other people wrote. "
        "Goals persist across days and can wake automatically."
    )


class GoalStore:
    """Crash-safe persistent store for multi-step, multi-day goals."""

    def __init__(self, path: Path, journal: Journal, now: Callable[[], datetime] = datetime.now,
                 on_wake: Callable[[dict[str, Any], str], Awaitable[None]] | None = None):
        self._path = Path(path)
        self._journal = journal
        self._now = now
        self._on_wake = on_wake
        self._goals: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._goals = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self._goals = {}

    def _save(self) -> None:
        atomic_write_json(self._path, self._goals, indent=2)

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _log(self, goal: dict[str, Any], event: str) -> None:
        hist = goal.setdefault("history", [])
        hist.append({"at": self._stamp(), "event": _clean(event, 240)})
        if len(hist) > MAX_HISTORY:
            del hist[:-MAX_HISTORY]

    def create(self, title: str, objective: str, steps: list[Any] | None = None, *,
               due_at: str = "", max_usd: float | None = None) -> dict[str, Any]:
        title = _clean(title, 140)
        objective = _clean(objective, 1000)
        if not title or not objective:
            raise GoalError("A goal needs both a title and an objective.")
        active_count = sum(1 for g in self._goals.values() if g.get("status") not in ("completed", "cancelled"))
        if active_count >= MAX_GOALS:
            raise GoalError(f"At most {MAX_GOALS} open goals can be tracked at once. Complete or cancel older goals first.")
        if due_at and _parse_iso(due_at) is None:
            raise GoalError("due_at must be an ISO date or datetime like 2026-12-20 or 2026-12-20T15:00.")
        parsed_steps: list[dict[str, Any]] = []
        for idx, raw in enumerate((steps or [])[:MAX_STEPS], start=1):
            if isinstance(raw, dict):
                stitle = _clean(raw.get("title") or raw.get("step") or "", 180)
                sid = _clean(raw.get("id") or f"s{idx}", 24)
                deps = [_clean(d, 24) for d in (raw.get("depends_on") or []) if _clean(d, 24)]
            else:
                stitle, sid, deps = _clean(raw, 180), f"s{idx}", []
            if stitle:
                parsed_steps.append({
                    "id": sid,
                    "title": stitle,
                    "status": "pending",
                    "depends_on": deps,
                    "note": "",
                    "updated_at": self._stamp(),
                })
        gid = secrets.token_hex(4)
        while gid in self._goals:
            gid = secrets.token_hex(4)
        now_s = self._stamp()
        budget = float(max_usd) if max_usd is not None and float(max_usd) > 0 else None
        goal: dict[str, Any] = {
            "id": gid,
            "title": title,
            "objective": objective,
            "status": "active",
            "created_at": now_s,
            "updated_at": now_s,
            "due_at": due_at.strip(),
            "max_usd": budget,
            "spent_usd": 0.0,
            "steps": parsed_steps,
            "wait": None,
            "history": [],
        }
        self._log(goal, f"Created goal with {len(parsed_steps)} step(s).")
        self._goals[gid] = goal
        self._save()
        self._journal.write("goal", action="create", id=gid, steps=len(parsed_steps))
        return goal

    def get(self, goal_id: str) -> dict[str, Any] | None:
        return self._goals.get(str(goal_id or "").strip())

    def list(self, include_closed: bool = False) -> list[dict[str, Any]]:
        out = [
            g for g in self._goals.values()
            if include_closed or g.get("status") not in ("completed", "cancelled")
        ]
        out.sort(key=lambda g: g.get("updated_at", ""), reverse=True)
        return out

    def update(self, goal_id: str, *, status: str = "", wait_kind: str = "", wait_detail: str = "",
               wake_at: str = "", match_sender: str = "", add_steps: list[Any] | None = None,
               note: str = "", spent_usd_delta: float = 0.0) -> dict[str, Any]:
        goal = self.get(goal_id)
        if goal is None:
            raise GoalError(f"No goal with id {goal_id!r}.")
        if status:
            st = status.strip().lower()
            if st not in GOAL_STATUSES:
                raise GoalError(f"Unknown status {status!r}. Use one of: {', '.join(sorted(GOAL_STATUSES))}.")
            goal["status"] = st
            if st in ("active", "completed", "cancelled"):
                goal["wait"] = None
            self._log(goal, f"Status changed to {st}.")
        if wait_kind or wait_detail or wake_at or match_sender:
            wk = (wait_kind or ("time" if wake_at else "reply" if match_sender else "manual")).strip().lower()
            if wk not in WAIT_KINDS:
                raise GoalError(f"Unknown wait_kind {wk!r}.")
            if wake_at and _parse_iso(wake_at) is None:
                raise GoalError("wake_at must be an ISO datetime like 2026-12-10T09:00.")
            goal["wait"] = {
                "kind": wk,
                "detail": _clean(wait_detail, 240),
                "wake_at": wake_at.strip(),
                "match_sender": _clean(match_sender, 120).lower(),
            }
            if goal["status"] == "active":
                goal["status"] = "waiting"
            self._log(goal, f"Waiting ({wk}): {_clean(wait_detail or wake_at or match_sender, 140)}")
        if add_steps:
            existing_ids = {s["id"] for s in goal["steps"]}
            for raw in add_steps:
                if len(goal["steps"]) >= MAX_STEPS:
                    break
                if isinstance(raw, dict):
                    stitle = _clean(raw.get("title") or raw.get("step") or "", 180)
                    sid = _clean(raw.get("id") or f"s{len(goal['steps']) + 1}", 24)
                    deps = [_clean(d, 24) for d in (raw.get("depends_on") or []) if _clean(d, 24)]
                else:
                    stitle, sid, deps = _clean(raw, 180), f"s{len(goal['steps']) + 1}", []
                while sid in existing_ids:
                    sid = f"s{len(existing_ids) + 1}"
                if stitle:
                    existing_ids.add(sid)
                    goal["steps"].append({
                        "id": sid, "title": stitle, "status": "pending",
                        "depends_on": deps, "note": "", "updated_at": self._stamp(),
                    })
            self._log(goal, f"Added {len(add_steps)} step(s).")
        if spent_usd_delta:
            goal["spent_usd"] = round(float(goal.get("spent_usd") or 0.0) + float(spent_usd_delta), 5)
        if note:
            self._log(goal, note)
        goal["updated_at"] = self._stamp()
        self._save()
        self._journal.write("goal", action="update", id=goal["id"], status=goal["status"])
        return goal

    def set_step(self, goal_id: str, step_id: str, status: str, note: str = "") -> dict[str, Any]:
        goal = self.get(goal_id)
        if goal is None:
            raise GoalError(f"No goal with id {goal_id!r}.")
        st = str(status or "").strip().lower()
        if st not in STEP_STATUSES:
            raise GoalError(f"Unknown step status {status!r}. Use one of: {', '.join(sorted(STEP_STATUSES))}.")
        steps_by_id = {s["id"]: s for s in goal.get("steps", [])}
        step = steps_by_id.get(str(step_id or "").strip())
        if step is None:
            raise GoalError(f"No step {step_id!r} on goal {goal_id!r}.")
        if st in ("in_progress", "done"):
            unmet = [
                d for d in step.get("depends_on") or []
                if d in steps_by_id and steps_by_id[d]["status"] not in ("done", "skipped")
            ]
            if unmet:
                raise GoalError(f"Step {step_id} depends on unfinished step(s): {', '.join(unmet)}.")
        step["status"] = st
        if note:
            step["note"] = _clean(note, 300)
        step["updated_at"] = self._stamp()
        self._log(goal, f"Step {step['id']} ({step['title'][:60]}) -> {st}" + (f": {_clean(note, 100)}" if note else ""))
        # Auto-complete goal if all steps are done/skipped
        if goal["steps"] and all(s["status"] in ("done", "skipped") for s in goal["steps"]):
            goal["status"] = "completed"
            goal["wait"] = None
            self._log(goal, "All steps complete; goal marked completed.")
        goal["updated_at"] = self._stamp()
        self._save()
        self._journal.write("goal", action="step", id=goal["id"], step=step["id"], status=st)
        return goal

    def check_due_wakes(self) -> list[tuple[dict[str, Any], str]]:
        """Transition any waiting goals whose wake_at has arrived back to active."""
        now = self._now()
        woken: list[tuple[dict[str, Any], str]] = []
        changed = False
        for goal in self._goals.values():
            if goal.get("status") != "waiting":
                continue
            wait = goal.get("wait") or {}
            wake_dt = _parse_iso(wait.get("wake_at", ""))
            if wake_dt is not None and wake_dt <= now:
                reason = f"scheduled wake reached ({wait.get('detail') or wait.get('wake_at')})"
                goal["status"] = "active"
                goal["wait"] = None
                goal["updated_at"] = self._stamp()
                self._log(goal, f"Auto-woken: {reason}")
                woken.append((goal, reason))
                changed = True
        if changed:
            self._save()
            for g, r in woken:
                self._journal.write("goal", action="wake", id=g["id"], reason=r[:120])
        return woken

    def match_event(self, kind: str, text: str, sender: str = "") -> list[tuple[dict[str, Any], str]]:
        """Wake waiting goals that match an arriving email, watch event, or reply."""
        hay = (text or "").lower()
        snd = (sender or "").lower()
        woken: list[tuple[dict[str, Any], str]] = []
        changed = False
        for goal in self._goals.values():
            if goal.get("status") != "waiting":
                continue
            wait = goal.get("wait") or {}
            wkind = wait.get("kind", "")
            if wkind not in ("reply", "watch"):
                continue
            ms = (wait.get("match_sender") or "").strip().lower()
            detail = (wait.get("detail") or "").strip().lower()
            matched = False
            if ms and ms in snd:
                matched = True
            elif ms and ms in hay:
                matched = True
            elif detail and not ms:
                tokens = [t for t in detail.split() if len(t) >= 4]
                if tokens and sum(1 for t in tokens if t in hay) >= max(1, min(2, len(tokens))):
                    matched = True
            if matched:
                reason = f"matched incoming {kind} event" + (f" from {sender}" if sender else "")
                goal["status"] = "active"
                goal["wait"] = None
                goal["updated_at"] = self._stamp()
                self._log(goal, f"Auto-woken: {reason}")
                woken.append((goal, reason))
                changed = True
        if changed:
            self._save()
            for g, r in woken:
                self._journal.write("goal", action="wake_event", id=g["id"], event_kind=kind)
        return woken

    async def notify_event(self, kind: str, text: str, sender: str = "") -> int:
        woken = self.match_event(kind, text, sender)
        if self._on_wake is not None:
            for goal, reason in woken:
                try:
                    await self._on_wake(goal, reason)
                except Exception as e:
                    self._journal.write("error", where="goals.wake", id=goal["id"], error=type(e).__name__)
        return len(woken)

    async def run_forever(self, interval_s: float = 60.0) -> None:
        while True:
            try:
                woken = self.check_due_wakes()
                if self._on_wake is not None:
                    for goal, reason in woken:
                        try:
                            await self._on_wake(goal, reason)
                        except Exception as e:
                            self._journal.write("error", where="goals.loop", id=goal["id"], error=type(e).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._journal.write("error", where="goals.tick", error=type(e).__name__)
            await asyncio.sleep(interval_s)

    def format_summary(self, goal: dict[str, Any], detailed: bool = False) -> str:
        steps = goal.get("steps") or []
        done = sum(1 for s in steps if s.get("status") in ("done", "skipped"))
        in_prog = next((s.get("title", "") for s in steps if s.get("status") == "in_progress"), "")
        head = f"[{goal['id']}] {goal['title']} — {goal['status']} ({done}/{len(steps)} steps)"
        if in_prog:
            head += f" | now: {in_prog[:60]}"
        if goal.get("due_at"):
            head += f" | due {goal['due_at']}"
        if goal.get("max_usd"):
            head += f" | budget ${goal.get('spent_usd', 0):.2f}/${goal['max_usd']:.2f}"
        lines = [head]
        if goal.get("wait"):
            w = goal["wait"]
            lines.append(f"  Waiting ({w.get('kind')}): {w.get('detail') or w.get('wake_at') or w.get('match_sender')}")
        if detailed:
            lines.append(f"  Objective: {goal.get('objective')}")
            for s in steps:
                deps = f" [after {', '.join(s['depends_on'])}]" if s.get("depends_on") else ""
                note = f" — {s['note']}" if s.get("note") else ""
                lines.append(f"  - ({s['id']}) [{s['status']}] {s['title']}{deps}{note}")
            if goal.get("history"):
                lines.append("  Recent log:")
                for h in goal["history"][-8:]:
                    lines.append(f"    {h['at']}: {h['event']}")
        return "\n".join(lines)

    def context_block(self) -> str:
        """Compact active/waiting goals block for injection into conversation context."""
        open_goals = self.list(include_closed=False)[:8]
        if not open_goals:
            return ""
        return "ACTIVE GOALS:\n" + "\n".join(self.format_summary(g, detailed=False) for g in open_goals)

    def add_rules(self, gate: Gate, tainted: Callable[[str], list[str]]) -> None:
        gate.rule(GOAL_LIST, ALLOW)
        gate.rule(GOAL_GET, ALLOW)
        gate.rule(
            GOAL_CREATE,
            lambda a: ASK if tainted(f"{a.get('title', '')} {a.get('objective', '')} {a.get('steps', '')}") else ALLOW,
            lambda a: describe_goal_write(a, "Create persistent multi-day goal", tainted(f"{a.get('title', '')} {a.get('objective', '')}")),
        )
        gate.rule(
            GOAL_UPDATE,
            lambda a: ASK if tainted(f"{a.get('wait_detail', '')} {a.get('note', '')} {a.get('add_steps', '')}") else ALLOW,
            lambda a: describe_goal_write(a, "Update persistent goal", tainted(f"{a.get('wait_detail', '')} {a.get('note', '')}")),
        )
        gate.rule(
            GOAL_STEP,
            lambda a: ASK if tainted(f"{a.get('note', '')}") else ALLOW,
            lambda a: describe_goal_write(a, "Update goal step", tainted(f"{a.get('note', '')}")),
        )

    def handlers(self) -> dict[str, Any]:
        async def goal_create(args: dict[str, Any]) -> dict[str, Any]:
            try:
                g = self.create(
                    args.get("title", ""),
                    args.get("objective", ""),
                    args.get("steps"),
                    due_at=str(args.get("due_at") or ""),
                    max_usd=args.get("max_usd"),
                )
            except (GoalError, ValueError, TypeError) as e:
                return _err(str(e))
            return _ok("Created goal:\n" + self.format_summary(g, detailed=True))

        async def goal_update(args: dict[str, Any]) -> dict[str, Any]:
            try:
                g = self.update(
                    str(args.get("id", "")),
                    status=str(args.get("status") or ""),
                    wait_kind=str(args.get("wait_kind") or ""),
                    wait_detail=str(args.get("wait_detail") or ""),
                    wake_at=str(args.get("wake_at") or ""),
                    match_sender=str(args.get("match_sender") or ""),
                    add_steps=args.get("add_steps"),
                    note=str(args.get("note") or ""),
                )
            except (GoalError, ValueError, TypeError) as e:
                return _err(str(e))
            return _ok("Updated goal:\n" + self.format_summary(g, detailed=True))

        async def goal_step(args: dict[str, Any]) -> dict[str, Any]:
            try:
                g = self.set_step(
                    str(args.get("id", "")),
                    str(args.get("step_id", "")),
                    str(args.get("status", "")),
                    str(args.get("note") or ""),
                )
            except GoalError as e:
                return _err(str(e))
            return _ok("Updated step:\n" + self.format_summary(g, detailed=True))

        async def goal_list(args: dict[str, Any]) -> dict[str, Any]:
            items = self.list(include_closed=bool(args.get("include_closed")))
            if not items:
                return _ok("No goals are currently tracked.")
            return _ok("\n".join(self.format_summary(g, detailed=False) for g in items))

        async def goal_get(args: dict[str, Any]) -> dict[str, Any]:
            g = self.get(str(args.get("id", "")))
            if g is None:
                return _err(f"No goal with id {args.get('id')!r}.")
            return _ok(self.format_summary(g, detailed=True))

        return {
            "goal_create": goal_create,
            "goal_update": goal_update,
            "goal_step": goal_step,
            "goal_list": goal_list,
            "goal_get": goal_get,
        }


SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "goal_create": (
        "Create a persistent multi-step, multi-day goal that survives restarts and can wait on emails, calendar dates, or watches "
        "(e.g., planning a trip, negotiating a bill, closing a deal, launching a site). Break the objective into concrete ordered steps.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short name of the goal."},
                "objective": {"type": "string", "description": "Clear definition of done and constraints."},
                "steps": {
                    "type": "array",
                    "description": "Ordered list of step titles or objects {id, title, depends_on}.",
                    "items": {"oneOf": [{"type": "string"}, {"type": "object"}]},
                },
                "due_at": {"type": "string", "description": "Optional ISO date or datetime deadline."},
                "max_usd": {"type": "number", "description": "Optional hard USD spending cap for this goal."},
            },
            "required": ["title", "objective"],
        },
    ),
    "goal_update": (
        "Update a persistent goal's status, wait trigger (wake_at time or match_sender for an arriving reply), new steps, or progress note.",
        {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Goal id."},
                "status": {"type": "string", "enum": ["active", "waiting", "paused", "completed", "cancelled"]},
                "wait_kind": {"type": "string", "enum": ["reply", "watch", "time", "approval", "manual"]},
                "wait_detail": {"type": "string", "description": "What this goal is waiting for."},
                "wake_at": {"type": "string", "description": "ISO datetime to automatically wake the goal."},
                "match_sender": {"type": "string", "description": "Email/sender substring that wakes this goal when a reply arrives."},
                "add_steps": {"type": "array", "items": {"oneOf": [{"type": "string"}, {"type": "object"}]}},
                "note": {"type": "string", "description": "Progress note to record."},
            },
            "required": ["id"],
        },
    ),
    "goal_step": (
        "Update the status of one step in a persistent goal (pending, in_progress, waiting, done, skipped, failed).",
        {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Goal id."},
                "step_id": {"type": "string", "description": "Step id (e.g. s1)."},
                "status": {"type": "string", "enum": ["pending", "in_progress", "waiting", "done", "skipped", "failed"]},
                "note": {"type": "string", "description": "Outcome or blocker note."},
            },
            "required": ["id", "step_id", "status"],
        },
    ),
    "goal_list": (
        "List open (or all) persistent multi-day goals with step progress and blockers.",
        {
            "type": "object",
            "properties": {
                "include_closed": {"type": "boolean", "description": "Also include completed and cancelled goals."},
            },
        },
    ),
    "goal_get": (
        "Inspect the full step plan, wait triggers, and milestone log of one persistent goal.",
        {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Goal id."}},
            "required": ["id"],
        },
    ),
}

PROMPT = (
    "Multi-day goals. When the owner gives you a broad project or errand that spans multiple steps, days, or external waits "
    "(planning a trip, negotiating a bill, coordinating bookings, launching an app), create a persistent goal with goal_create "
    "so progress is tracked across restarts. Advance steps with goal_step, and when waiting on a reply or future date, set a wait "
    "trigger with goal_update so the goal wakes automatically when it is time to continue."
)
