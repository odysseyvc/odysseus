"""Telling the owner when a sign-in to one of their services has expired, before a task fails on it.

A sign-in lasts until the service ends it: a password change, a permission withdrawn, a token that could not be
renewed. The connector marks such a sign-in as expired. Until now the owner learned of it when a task that needed the
service failed, which for work done unattended (the morning digest, a watch on the inbox) could be days later and in
the middle of something else.

So code asks the connector, at start and a few times a day, which of this person's sign-ins have expired, and tells
the owner once about each, with what to say to sign in again. No model is called.

What is held by code:

  replaced      a service that has been signed in to again under the same name is not reported: the expired entry is
                only the old one left behind.
  once          each expired sign-in is told of once. What has been told is kept in a file, so a restart does not repeat it.
  old news      a sign-in that expired more than OLD_DAYS ago when first seen is recorded and not announced. Without
                this, the first run would announce everything abandoned long ago.
  failure       a check that fails is written in the journal and tried again at the next round. It never stops anything.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

EVERY_S = 6 * 3600
FIRST_AFTER_S = 120
OLD_DAYS = 7
NAMES = {"gmail": "Gmail", "googlecalendar": "Google Calendar", "github": "GitHub", "linkedin": "LinkedIn", "hubspot": "HubSpot"}


def title(slug: str) -> str:
    slug = (slug or "").strip().lower()
    if slug in NAMES:
        return NAMES[slug]
    return "Google " + slug[6:].capitalize() if slug.startswith("google") and len(slug) > 6 else slug.capitalize()


def said(found: list[dict[str, str]]) -> str:
    """The notice, written by code. One line for one sign-in, a short list for several."""
    def one(d: dict[str, str]) -> str:
        return title(d["toolkit"]) + (f" ({d['alias']})" if d.get("alias") else "")
    if len(found) == 1:
        d = found[0]
        return (f"My sign-in to your {one(d)} has expired, so I can't use it until you sign in again. "
                f"Say \"connect {title(d['toolkit'])}\" and I'll send the link.")
    return ("My sign-ins to these have expired, so I can't use them until you sign in again:\n"
            + "\n".join("- " + one(d) for d in found) + "\n\nSay \"connect\" and the name of one, and I'll send the link.")


class Lapsed:
    def __init__(self, expired: Callable[[], list[dict[str, str]]], active: Callable[[str], list[dict[str, str]]], file: Path,
                 journal: Any, send: Callable[[str], Awaitable[None]], now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._expired, self._active, self._file, self._journal, self._send, self._now = expired, active, file, journal, send, now

    def _told(self) -> list[str]:
        try:
            got = json.loads(self._file.read_text(encoding="utf-8"))
            return [str(x) for x in got] if isinstance(got, list) else []
        except (OSError, ValueError):
            return []

    def _old(self, when: str) -> bool:
        try:
            at = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
            return self._now() - (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) > timedelta(days=OLD_DAYS)
        except ValueError:
            return False        # no date that can be read: treated as new, since silence is the worse mistake

    async def check(self) -> list[dict[str, str]]:
        """One round. Returns what the owner was told of."""
        try:
            expired = await asyncio.to_thread(self._expired)
            told, fresh, working = self._told(), [], {}
            for d in expired:
                if d["id"] in told:
                    continue
                kit = d["toolkit"]
                if kit not in working:
                    working[kit] = {a.get("alias", "") for a in await asyncio.to_thread(self._active, kit)}
                told.append(d["id"])
                if d.get("alias", "") in working[kit] or self._old(d.get("when", "")):
                    continue        # signed in again under the same name, or abandoned long ago
                fresh.append(d)
        except Exception as e:
            self._journal.write("error", where="lapsed.check", error=type(e).__name__)
            return []
        if fresh:
            try:
                await self._send(said(fresh))
            except Exception as e:
                # Not delivered: nothing is recorded as told, so the next round says it.
                self._journal.write("error", where="lapsed.send", error=type(e).__name__)
                return []
        if len(told) != len(self._told()):
            try:
                self._file.write_text(json.dumps(told[-500:]), encoding="utf-8")
            except OSError as e:
                self._journal.write("error", where="lapsed.save", error=type(e).__name__)
        self._journal.write("lapsed", expired=len(expired), told=len(fresh))
        return fresh

    async def run_forever(self, first_after_s: float = FIRST_AFTER_S, every_s: float = EVERY_S) -> None:
        await asyncio.sleep(first_after_s)
        while True:
            await self.check()
            await asyncio.sleep(every_s)


def said_direct(slug: str, title: str, reason: str = "auth") -> str:
    """The notice for a service the program signs in to by itself, written by code."""
    if reason == "credits":
        return (f"{title} returned a billing/credits error (HTTP 402), so I can't use it until you top up credits or check billing. "
                "I won't repeat this until it works again.")
    if slug == "attio":
        return ("My sign-in to Attio, the firm's database, has lapsed or been refused, so I can't read or file anything there until you "
                "sign in again. Send /disconnect attio, then /connect attio, and I'll send the link. I won't say this again until it has "
                "worked once more.")
    return (f"My sign-in to {title} has lapsed or been refused, so I can't use it until you sign in again. "
            f"Send /connect {slug} and I'll send the link. I won't say this again until it has worked once more.")


class Direct:
    """The same notice, for a service the program reaches through the service's own server and not through the
    connector (the firm's database, and any other service connected by name: attio.py, mcpapp.py).

    The round above cannot see these: the connector does not hold their sign-ins. Their lapse is learned where a call
    fails (a 401, a 403, a token the service calls invalid or expired), which for a routine is every morning. Until
    5 December 2026 the owner was then told by whatever the routine's model made of the failure, each morning, or not
    at all. So the place that catches the failure calls `lapsed`, and the owner is told once, by code, what to send to
    sign in again. What has been told is kept in a file, so a restart does not repeat it. When a call to the service
    next succeeds, `works` forgets it, so a sign-in that lapses again later is told of again."""

    def __init__(self, file: Path, journal: Any, send: Callable[[str], Awaitable[None]]):
        self._file, self._journal, self._send = file, journal, send
        self._telling: dict[str, asyncio.Task] = {}
        try:
            got = json.loads(file.read_text(encoding="utf-8"))
            self._told: dict[str, str] = {str(k): str(v) for k, v in got.items()} if isinstance(got, dict) else {}
        except (OSError, ValueError):
            self._told = {}

    def _save(self) -> None:
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            self._file.write_text(json.dumps(self._told), encoding="utf-8")
        except OSError as e:
            self._journal.write("error", where="lapsed.save", error=type(e).__name__)

    def lapsed(self, slug: str, title: str, reason: str = "auth") -> None:
        """A call has just failed on this service's sign-in or billing. Tell the owner, unless they have been told already."""
        if slug in self._told or slug in self._telling:
            return
        try:
            self._telling[slug] = asyncio.get_running_loop().create_task(self._tell(slug, title, reason=reason))
        except RuntimeError:        # no loop running: nothing can be sent from here, and the next failure will try again
            pass

    async def _tell(self, slug: str, title: str, reason: str = "auth") -> None:
        try:
            await self._send(said_direct(slug, title, reason=reason))
        except Exception as e:
            # Not delivered: nothing is recorded as told, so the next failure says it.
            self._journal.write("error", where="lapsed.send", error=type(e).__name__)
            return
        finally:
            self._telling.pop(slug, None)
        self._told[slug] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._save()
        self._journal.write("lapsed", service=slug, reason=reason, told=1, direct=True)

    def works(self, slug: str) -> None:
        if slug in self._told:
            del self._told[slug]
            self._save()

    async def wait(self) -> None:
        """Until whatever is being said has been said. For tests and for shutdown."""
        await asyncio.gather(*list(self._telling.values()), return_exceptions=True)
