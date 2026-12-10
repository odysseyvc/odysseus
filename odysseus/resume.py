"""Picking a message up again after the program was stopped in the middle of it.

A new version goes out by stopping the program and starting it again. Whatever it was doing at that moment is lost.
For a long time the owner was told so at the next start ("I was restarted while working on ...; send it again"), which
is honest and still makes the owner do the work twice. With several versions going out in a day, and the owner using
the assistant meanwhile, it happened to a real request.

So the message being worked on is kept in one small file until its task ends, and at the next start it is run again,
by code, when all of these hold:

  it changed nothing   every tool the interrupted task had used was one that only reads. A task that had already sent,
                       filed, saved or scheduled something is never run again by code: the second run would do it
                       twice. That task is announced, as before, and the owner decides.
  it is recent         the program was down for minutes, not hours. An old instruction is not run as if just given.
  it was words         a message the owner typed. A file, a picture or a voice note is not kept here.
  once                 a message picked up once is not picked up again. If it stopped the program twice, running it
                       a third time is how a program gets stuck restarting.

Whether a tool only reads is decided here from the journal's own records, by name and by what the tool recorded of
itself, and anything not recognised counts as a change.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .storage import atomic_write_json

RECENT_S = 15 * 60
NOTICE = "I was restarted in the middle of your last message. Nothing had been changed yet, so I'm picking it up again now."
# Tools that only read, by the name their journal record carries. Anything else is a change unless its record says "read".
READS = frozenset({
    "web_search", "web_search_many", "web_read", "research", "batch_list", "owed_list", "recall", "mail_search", "mail_read", "mail_each", "mail_attachment", "calendar_list", "calendar_busy", "mail_profile", "mail_for_code",
    "attio_find", "app_find", "files_find", "list_schedule", "list_watches", "checkin_list", "skill_read", "template", "see_pages", "page_check",
    "times_find", "job_check", "inbox_list", "inbox_read", "portfolio_show", "who_to_ask_about", "pipeline_review", "round_maths", "review", "close",
    "authority", "rule_list"})       # the judge of what may run unasked is a call that only reads (review.make_judge)


def keep(path: Path, text: str, via: str, again: bool = False) -> bool:
    """Write down the message now being worked on atomically. True if it was written."""
    try:
        atomic_write_json(path, {"text": text, "via": via, "at": time.time(), "again": bool(again)}, mode=0o600)
        return True
    except OSError:
        return False


def record_boot(path: Path, now: float | None = None, *, max_keep: int = 12) -> list[float]:
    """Append the current boot timestamp atomically so chained restart loops can be detected."""
    ts = float(time.time() if now is None else now)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        stamps = [float(x) for x in existing if isinstance(x, (int, float))] if isinstance(existing, list) else []
    except (OSError, ValueError):
        stamps = []
    stamps.append(ts)
    stamps = sorted(stamps)[-max(2, max_keep):]
    try:
        atomic_write_json(path, stamps, mode=0o600)
    except OSError:
        pass
    return stamps


def restart_loop_tripped(
    path: Path,
    *,
    max_gap_s: float = 300.0,
    max_restarts: int = 3,
    now: float | None = None,
) -> bool:
    """Return True if consecutive boot gaps stay <= `max_gap_s` for at least `max_restarts` boots."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        stamps = sorted(float(x) for x in raw if isinstance(x, (int, float))) if isinstance(raw, list) else []
    except (OSError, ValueError):
        return False
    if len(stamps) < max_restarts:
        return False
    ref = float(time.time() if now is None else now)
    if ref - stamps[-1] > max_gap_s:
        return False
    chain = 1
    for i in range(len(stamps) - 1, 0, -1):
        if stamps[i] - stamps[i - 1] <= max_gap_s:
            chain += 1
            if chain >= max_restarts:
                return True
        else:
            break
    return chain >= max_restarts


def done(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def only_read(records: list[dict[str, Any]]) -> bool:
    """Did the task that was running when these records end use nothing but tools that read?"""
    start = max((i for i, r in enumerate(records) if r.get("kind") == "task_start" and not r.get("background")), default=None)
    if start is None:
        return False
    for r in records[start + 1:]:
        kind = r.get("kind")
        if kind == "gate" and r.get("verdict") in ("approved", "unasked", "standing", "widened to the thread", "authorised"):
            return False                            # something was let through that is not a plain read
        if kind != "tool":
            continue
        if r.get("ok") is False:
            continue                                # it did not happen
        name = str(r.get("name", ""))
        if name in READS or r.get("action") == "read" or r.get("by") == "code":
            continue
        if name == "manage":
            from . import said
            if said.kind(str(r.get("what", ""))) == said.SHOW:
                continue
        if name.endswith("_find"):
            continue
        return False
    return True


def message(path: Path, records: list[dict[str, Any]], now: float, *, boots_path: Path | None = None) -> dict[str, Any] | None:
    """The message to pick up again, or None. `records` is the journal as the stopped program left it."""
    if boots_path is not None and restart_loop_tripped(boots_path, now=now):
        return None
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(kept, dict) or not str(kept.get("text") or "").strip() or kept.get("again"):
        return None
    try:
        age = now - float(kept.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if not 0 <= age <= RECENT_S or not only_read(records):
        return None
    return {"text": str(kept["text"]), "via": str(kept.get("via") or "telegram"), "at": float(kept["at"])}
