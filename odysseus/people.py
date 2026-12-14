"""More than one person on one running copy: who may speak, how a new person joins, and which assistant hears them.

One person, the host, runs the program and holds the keys. Everyone else arrives by a link the host made:

  the invite     the host sends /invite. Code makes a random code, keeps only its hash, and replies with a link that
                 opens the bot with the code attached. A code works once and for seven days.
  joining        the new person opens the link and taps Start. Telegram sends "/start CODE" from their account. Code
                 checks the hash, records their Telegram id, builds an assistant for them and sends a welcome with
                 the sign-in links for their own mail and calendar. No model is involved in any of this.
  the separation each person gets everything the host has, built again from nothing: a folder of their own for
                 memory, the log, the schedule and connections; their own agents, gate and daily budget; their own
                 sign-ins, named by their Telegram id. Nothing is shared but the keys and the bot. A message is
                 routed by the id Telegram attaches to it, which the sender cannot choose.
  the host       /people lists who is here and what each has spent today. /remove and an id stops a person's
                 assistant. Their folder is left where it is, for the host to keep or delete by hand.

Anyone not on the list, sending anything but a valid code, gets no reply at all, as before.

What this does not give: privacy from the host. The host's machine holds every person's folder in the clear, and the
welcome says so. It is an arrangement for a firm, where the person who runs it is trusted, and not for strangers.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .journal import Journal
from .storage import atomic_write_json

INVITE_DAYS = 7
OPEN_INVITES = 20            # codes not yet used, at most
TRIES = 5                    # wrong codes one stranger may send in an hour before nothing they send is looked at
ALL_TRIES = 60               # and from every stranger together
NAME_MAX = 40

WELCOME = ("You're in. I'm an assistant, and this chat is yours alone: nobody else who uses me can see it or what I "
           "remember about you.\n\n"
           "Message me as you would a colleague. I can search, remember, remind, read the files and decks you send, and, "
           "once you sign in below, read your mail and calendar. Anything that sends, shares, deletes or overwrites waits "
           "for your approval.\n\n"
           "One thing to know: I run on a machine kept by the person who invited you. What you send me and what I read "
           "from your accounts is stored there, and they could read it.\n\n"
           "The assistants of your colleagues here can look up when you are free, to find a time for a meeting. They are "
           "given busy and free times only, never what a meeting is or who it is with. Ask me what colleagues' assistants may ask mine "
           "to see this or turn it off.\n\n"
           "If your firm keeps its contacts and deals in Attio, ask me to connect Attio.\n\n"
           "There are no commands to learn. Say what you want in your own words.")
CONNECT = "To let me read your mail and calendar, sign in to each. Then just send me a message."
NO_ACCOUNTS = "Mail and calendar are not set up on this copy, so there is nothing to sign in to yet."
HOST_HELP = ("As the person who runs me, you can also ask me to invite someone (I make a link for one new person, for the chat you ask in, "
             "or for the other one if you say which), to show who is here, to show how everyone has used their assistant, or to stop "
             "someone's assistant. To give a group chat an assistant of its own, add me to the group and say so there.")


# A person who joins on WhatsApp has no Telegram id. They are known by their number, moved into a range no Telegram id
# reaches (Telegram's are below 2**52), so that the two kinds can never be mistaken for one another and everything
# that is kept by a person's id (their folder, their sign-ins, their budget) works for both.
WA_BASE = 10 ** 17
JOIN = re.compile(r"^\s*join\s+([A-Za-z0-9_\-]{16,40})\s*$", re.I)      # what the WhatsApp invitation link writes for them


def wa_id(number: str) -> int:
    """The id of the person at this WhatsApp number, or 0 if it is not a number."""
    d = "".join(c for c in str(number or "") if c.isdigit())
    return WA_BASE + int(d) if 7 <= len(d) <= 15 else 0


def wa_number(user_id: int) -> str:
    """The WhatsApp number behind an id, or "" for a person who joined on Telegram."""
    return str(user_id - WA_BASE) if isinstance(user_id, int) and user_id > WA_BASE else ""


def wa_link(number: str, code: str) -> str:
    """A link that opens WhatsApp at this number with the joining message already written."""
    return f"https://wa.me/{''.join(c for c in str(number) if c.isdigit())}?text=join%20{code}"


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def clean_name(name: str) -> str:
    """A stranger chose this name. It is shown to the host in lines code writes, and never to a model."""
    return " ".join(re.sub(r"[^\w .'\-]", " ", str(name or "")).split())[:NAME_MAX]


class People:
    """The list of members and unused invites, in one file in the host's folder."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self._path, self._clock = Path(path), clock
        self.members: dict[str, dict[str, Any]] = {}
        self.invites: dict[str, dict[str, Any]] = {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self.members = {str(k): v for k, v in (raw.get("members") or {}).items() if str(k).isdigit() and isinstance(v, dict)}
            self.invites = {str(k): v for k, v in (raw.get("invites") or {}).items() if isinstance(v, dict)}
        except (OSError, ValueError, AttributeError):
            pass

    def _save(self) -> None:
        atomic_write_json(self._path, {"members": self.members, "invites": self.invites}, indent=1)

    def _prune(self) -> None:
        cutoff = self._clock() - INVITE_DAYS * 86400
        self.invites = {h: v for h, v in self.invites.items() if v.get("made", 0) > cutoff}

    def ids(self) -> list[int]:
        return [int(k) for k in self.members]

    def has(self, user_id: int) -> bool:
        return str(user_id) in self.members

    def invite(self, note: str = "") -> str | None:
        """A new code, or None when too many are already waiting. Only its hash is kept."""
        self._prune()
        if len(self.invites) >= OPEN_INVITES:
            return None
        code = secrets.token_urlsafe(16)
        self.invites[_hash(code)] = {"made": round(self._clock()), "note": clean_name(note)}
        self._save()
        return code

    def redeem(self, code: str, user_id: int, name: str = "") -> bool:
        """Use a code once. True if it was a live one; the person is then a member."""
        self._prune()
        found = self.invites.pop(_hash(str(code or "")), None)
        if found is None:
            return False
        self.members[str(user_id)] = {"name": clean_name(name), "note": found.get("note", ""), "joined": round(self._clock())}
        self._save()
        return True

    def remove(self, user_id: int) -> dict[str, Any] | None:
        gone = self.members.pop(str(user_id), None)
        if gone is not None:
            self._save()
        return gone


GROUP_COMMANDS = ("/stop", "/status")
FIRM_ON = ("I am now this group's assistant. Mention me or reply to one of my messages and I will answer here, for everyone to see. "
           "I hear only people who have an assistant of their own with me, and only what is addressed to me. I keep my own notes for this "
           "group and can search the web. I have nobody's mail or calendar, and nothing from anyone's private chat with me. "
           "The host can send /firm attio on to let me read the firm's database here, and /firm off to switch me off.")
FIRM_ATTIO_ON = ("I can now read the firm's database here, signed in as the host. Anything I would add or change there is put to this "
                 "group first, and any member here can approve it. /firm attio off takes this away.")
FIRM_HERE = ("/firm is for a group chat, not for this one. Add me to the group, then send /firm on in the group itself. "
             "Nothing was switched on here." )
FIRM_ATTIO_OFF = "I can no longer reach the firm's database from this group."


class House:
    """Stands where the one conversation stood. Each message goes to the assistant of the person who sent it.

    `assemble(user_id)` builds and starts an assistant for a new member and returns it; `link(code)` turns a code into
    the address to send. An assistant is anything with `.conversation`, `.ledger`, `.apps` and `close()`.
    """

    def __init__(self, host_id: int, people: People, journal: Journal, assemble: Callable[[int], Awaitable[Any]],
                 link: Callable[[str], Awaitable[str]], most: int = 10, clock: Callable[[], float] = time.time, board: Any = None,
                 firm: Callable[[int, bool], Awaitable[Any]] | None = None, group_file: Any = None):
        self._host, self._people, self._journal, self._assemble, self._link = host_id, people, journal, assemble, link
        # The firm's own assistant, in one group chat the host chose (see handle_group). `firm(chat_id, with_attio)` builds it.
        self._firm_build, self._group_file, self._firm = firm, group_file, None
        self._group: dict[str, Any] = {}
        try:
            saved = json.loads(group_file.read_text(encoding="utf-8")) if group_file is not None else {}
            if isinstance(saved, dict) and isinstance(saved.get("id"), int):
                self._group = {"id": saved["id"], "attio": bool(saved.get("attio")), **({"guests": True} if saved.get("guests") else {})}
        except (OSError, ValueError):
            pass
        self._board = board                       # the one way between two people's assistants (peers.py), if there is one
        self.group_firewall: Any = None           # isolated 1:1 owner share bridge (kernel/group_firewall.py)
        self._most, self._clock = most, clock
        self._at: dict[int, Any] = {}             # the assistant of each person who may speak
        self._tries: dict[int, list[float]] = {}
        self._joining: set[int] = set()
        self._rebuilding: dict[int, Any] = {}     # people whose assistant is being built again (a new connection), and the task doing it
        self._locks: dict[int, Any] = {}          # per-user lifecycle lock (rebuild / remove / park)
        self._heard: dict[int, float] = {}        # when each person last sent anything
        self.wa_link: Callable[[str], str] | None = None      # a code as a link that opens the WhatsApp number, if there is one

    def add(self, user_id: int, assistant: Any) -> None:
        self._at[user_id] = assistant

    def is_owner(self, user_id: int) -> bool:
        """Someone whose files may be fetched and whose late messages are reported: anyone with an assistant here."""
        return user_id in self._at

    async def park_idle(self, after_s: float) -> int:
        """Let go of the agent processes of every invited person who has sent nothing for `after_s` seconds. The host's
        stay, so that the host's first message is never slow. How many processes were let go."""
        freed = 0
        for user_id, a in list(self._at.items()):
            if user_id == self._host or user_id in self._rebuilding or self._clock() - self._heard.get(user_id, 0.0) < after_s:
                continue
            n = await a.park()
            if n:
                freed += n
                self._journal.write("member", outcome="parked", user_id=user_id, agents=n)
        return freed

    def _lock_for(self, user_id: int) -> Any:
        import asyncio
        lock = self._locks.get(user_id)
        if lock is None:
            lock = self._locks[user_id] = asyncio.Lock()
        return lock

    def rebuild_soon(self, user_id: int) -> None:
        """Build one person's assistant again, so that it has a service they have just connected. Nobody else is touched."""
        import asyncio
        if user_id in self._at and user_id not in self._rebuilding:
            self._rebuilding[user_id] = asyncio.get_running_loop().create_task(self._rebuild(user_id))

    async def _rebuild(self, user_id: int) -> None:
        import asyncio
        async with self._lock_for(user_id):
            old = self._at.get(user_id)
            try:
                if old is not None:
                    await old.close()
                if user_id != self._host and not self._people.has(user_id):
                    self._at.pop(user_id, None)
                    return
                fresh = await self._assemble(user_id)
                if user_id != self._host and not self._people.has(user_id):
                    # Removed while rebuilding: tear down the freshly built assistant instead of resurrecting the user.
                    if self._board is not None:
                        self._board.remove(user_id)
                    await fresh.close()
                    self._at.pop(user_id, None)
                    return
                self._at[user_id] = fresh
                self._journal.write("member", outcome="rebuilt", user_id=user_id)
            except asyncio.CancelledError:
                self._at.pop(user_id, None)
                raise
            except Exception as e:
                self._at.pop(user_id, None)     # never leave a closed assistant live in self._at
                self._journal.write("error", where="people.rebuild", user_id=user_id, error=type(e).__name__, message=str(e)[:200])
                await self._tell_host(f"The assistant of the person with id {user_id} could not be started again after they connected a service. A restart will fix it.")
            finally:
                self._rebuilding.pop(user_id, None)

    # --- the host's own commands --------------------------------------------------------------------------------
    async def _hosting(self, text: str, chat: Any) -> bool:
        words = text.split()
        command = words[0].lower() if words else ""
        if command == "/invite":
            if len(self._at) >= self._most:
                await chat.send(f"This copy is set to serve at most {self._most} people, and it has that many. Remove someone first, or raise ODYSSEUS_PEOPLE_MAX.")
                return True
            # The invitation is for the chat it was asked in: asked on WhatsApp it opens WhatsApp, asked on Telegram it
            # opens Telegram. The host can name the other one as the first word ("/invite whatsapp Priya").
            where = "whatsapp" if getattr(chat, "channel", "") == "whatsapp" else "telegram"
            if len(words) > 1 and words[1].lower() in ("whatsapp", "telegram"):
                where, words = words[1].lower(), [words[0], *words[2:]]
            if where == "whatsapp" and self.wa_link is None:
                await chat.send("There is no WhatsApp number on this copy to invite anyone to. I can make a Telegram invitation instead.")
                return True
            code = self._people.invite(" ".join(words[1:]))
            if code is None:
                await chat.send(f"There are already {OPEN_INVITES} unused invitations. They lapse after {INVITE_DAYS} days.")
                return True
            self._journal.write("invite", outcome="made", where=where)
            how = ("They open it and send the message it has written for them, as it is.\n\n" + self.wa_link(code) if where == "whatsapp"
                   else "They open it and tap Start.\n\n" + await self._link(code))
            await chat.send("Send this link to one person. It works once, for the first person who uses it, and for "
                            f"{INVITE_DAYS} days. {how}")
            return True
        if command == "/people":
            lines = []
            for uid, a in self._at.items():
                who = "you" if uid == self._host else (self._people.members.get(str(uid), {}).get("name") or "no name given")
                note = self._people.members.get(str(uid), {}).get("note", "")
                lines.append(f"- {who}{f' ({note})' if note else ''}, id {uid}")
            waiting = len(self._people.invites)
            await chat.send("Here now:\n" + "\n".join(lines) + (f"\n\n{waiting} invitation{'s' if waiting != 1 else ''} not yet used." if waiting else "")
                            + "\n\nAsk me to invite someone, or to stop someone's assistant.")
            return True
        if command == "/insights":
            # How everyone used their assistant and where it fell short: labels and numbers from each journal, no words.
            from . import insight
            days = int(words[1]) if len(words) > 1 and words[1].isdigit() and 1 <= int(words[1]) <= 90 else 7
            since, rows = insight.since_days(days), []
            for uid, a in self._at.items():
                who = "You" if uid == self._host else (self._people.members.get(str(uid), {}).get("name") or f"id {uid}")
                rows.append((who, insight.usage(a.journal.read(), since)))
            self._journal.write("command", name="/insights", days=days, people=len(rows))
            await chat.send(insight.digest(rows, days))
            return True
        if command == "/remove":
            import asyncio
            uid = int(words[1]) if len(words) > 1 and words[1].isdigit() else 0
            if uid == self._host or not self._people.has(uid):
                await chat.send("I need the id of the person to stop, from the list of who is here. You cannot remove yourself.")
                return True
            self._people.remove(uid)
            rebuilding = self._rebuilding.get(uid)
            if rebuilding is not None and not rebuilding.done():
                rebuilding.cancel()
                try:
                    await rebuilding
                except BaseException:
                    pass
            async with self._lock_for(uid):
                if self._board is not None:
                    self._board.remove(uid)             # no colleague's assistant can ask theirs anything from now on
                gone = self._at.pop(uid, None)
                if gone is not None:
                    try:
                        await gone.close()
                    except Exception as e:
                        self._journal.write("error", where="people.remove", error=type(e).__name__)
            self._locks.pop(uid, None)
            self._journal.write("member", outcome="removed", user_id=uid)
            await chat.send(f"Removed. Nothing they send will be answered from now on. Their folder (people/{uid} in the data folder) "
                            "and their sign-ins with the connector are still there; delete those yourself if you want them gone.")
            return True
        return False

    # --- someone who is not on the list -------------------------------------------------------------------------
    def _may_try(self, user_id: int) -> bool:
        cutoff = self._clock() - 3600
        self._tries = {u: [t for t in ts if t > cutoff] for u, ts in self._tries.items()}
        self._tries = {u: ts for u, ts in self._tries.items() if ts}
        return len(self._tries.get(user_id, [])) < TRIES and sum(len(ts) for ts in self._tries.values()) < ALL_TRIES

    async def _stranger(self, user_id: int, text: str, chat: Any) -> None:
        words = (text or "").split()
        if len(words) != 2 or words[0].lower() != "/start" or user_id in self._joining or user_id <= 0:
            self._journal.write("dropped", user_id=user_id)
            return
        if not self._may_try(user_id):
            self._journal.write("invite", outcome="refused", user_id=user_id)
            return                                  # already throttled: do not inflate global ALL_TRIES or grow memory
        if len(self._at) + len(self._joining) >= self._most or not self._people.redeem(words[1], user_id, getattr(chat, "who", "")):
            self._tries.setdefault(user_id, []).append(self._clock())
            self._journal.write("invite", outcome="refused", user_id=user_id)
            return                                  # no reply: a wrong code learns nothing, not even that this is such a bot
        self._joining.add(user_id)
        self._journal.write("member", outcome="joined", user_id=user_id)
        try:
            assistant = await self._assemble(user_id)
        except Exception as e:
            self._journal.write("error", where="people.assemble", error=type(e).__name__, message=str(e)[:200])
            await chat.send("You're on the list, but I could not finish setting up. The person who invited you has been told.")
            await self._tell_host(f"Someone used an invitation (id {user_id}) and their assistant could not be set up. The details are in the log. A restart will try again.")
            return
        finally:
            self._joining.discard(user_id)
        self._at[user_id] = assistant
        await chat.send(WELCOME + str(getattr(chat, "welcome_more", "") or ""))
        await self._offer_accounts(assistant, chat)
        name = self._people.members.get(str(user_id), {}).get("name") or "Someone"
        await self._tell_host(f"{name} joined with one of your invitations (id {user_id}).")

    async def _offer_accounts(self, assistant: Any, chat: Any) -> None:
        apps = getattr(assistant, "apps", None)
        if apps is None:
            await chat.send(NO_ACCOUNTS)
            return
        try:
            import asyncio
            links = await asyncio.to_thread(apps.connect_links)
        except Exception as e:
            self._journal.write("error", where="people.links", error=type(e).__name__)
            await chat.send("I could not make the sign-in links for mail and calendar just now. Send /apps to try again.")
            return
        if links and hasattr(chat, "links"):
            await chat.links(CONNECT, links)
        elif links:
            await chat.send(CONNECT + "\n\n" + "\n\n".join(f"{label}:\n{url}" for label, url in links))

    async def _tell_host(self, text: str) -> None:
        host = self._at.get(self._host)
        if host is None:
            return
        try:
            await host.notify.send(text)
        except Exception as e:
            self._journal.write("error", where="people.tell_host", error=type(e).__name__)

    # --- the firm's assistant, in one group -----------------------------------------------------------------------
    #
    # Everything above is one person and one assistant. A group chat is several people, so it gets an assistant of its
    # own: its own folder, memory and budget, no mail and no calendar, and none of any member's records. It is switched
    # on by the host typing /firm on in the group, and there is only ever one such group.
    #
    # Who it hears: people who have an assistant here, and only in messages addressed to it (a mention, a reply to it,
    # or a command). Anyone else in the group, and anything said to the room, is not passed to a model or logged.
    # Its questions are put to the group, and any member here may answer them.

    def _save_group(self) -> None:
        if self._group_file is None:
            return
        try:
            atomic_write_json(self._group_file, self._group)
        except OSError:
            pass

    def group_allows_guests(self, chat_id: int) -> bool:
        return bool(self._group and self._group.get("id") == chat_id and self._group.get("guests"))

    async def start_firm(self) -> bool:
        """At start-up: bring back the group assistant, if the host had switched one on."""
        if not self._group or self._firm_build is None or self._firm is not None:
            return False
        try:
            self._firm = await self._firm_build(self._group["id"], bool(self._group.get("attio")))
            return True
        except Exception as e:
            self._journal.write("error", where="people.firm", error=type(e).__name__, message=str(e)[:200])
            return False

    async def _stop_firm(self) -> None:
        firm, self._firm = self._firm, None
        if firm is not None:
            try:
                await firm.close()
            except Exception as e:
                self._journal.write("error", where="people.firm_close", error=type(e).__name__)

    async def _firm_command(self, chat_id: int, words: list[str], chat: Any) -> None:
        what = " ".join(w.lower() for w in words) or "on"
        if self._firm_build is None:
            await chat.send("A group assistant is not available in this copy.")
            return
        here = bool(self._group) and self._group.get("id") == chat_id
        if what == "off":
            if not here:
                await chat.send("I am not switched on in this group.")
                return
            await self._stop_firm()
            self._group = {}
            self._save_group()
            self._journal.write("firm", outcome="off")
            await chat.send("Off. I will not answer here any more. What I had noted for this group is kept in its folder on the host's machine.")
            return
        if what in ("guests on", "guests off"):
            if not here:
                await chat.send("Send /firm on here first.")
                return
            guests = (what == "guests on")
            if guests:
                self._group["guests"] = True
            else:
                self._group.pop("guests", None)
            self._save_group()
            self._journal.write("firm", outcome=what)
            await chat.send(
                "Guest mode is on in this group: non-members can address me here. They have no access to anyone's private "
                "mail, calendar, memory, or approvals."
                if guests
                else "Guest mode is off: I now answer only listed members in this group."
            )
            return
        if what in ("on", "attio on", "attio off"):
            if self._group and not here:
                await chat.send("I already serve another group. Send /firm off there first: there is one group assistant.")
                return
            if what != "on" and not here:
                await chat.send("Send /firm on here first.")
                return
            attio = (what == "attio on") if what != "on" else bool(self._group.get("attio"))
            guests = bool(self._group.get("guests")) if here else False
            await self._stop_firm()
            self._group = {"id": chat_id, "attio": attio, **({"guests": True} if guests else {})}
            self._save_group()
            if not await self.start_firm():
                await chat.send("I could not start here. The details are in the log.")
                return
            self._journal.write("firm", outcome=what)
            await chat.send(FIRM_ATTIO_ON if what == "attio on" else FIRM_ATTIO_OFF if what == "attio off" else FIRM_ON)
            return
        await chat.send("Send /firm on, /firm off, /firm attio on, /firm attio off, /firm guests on or /firm guests off.")

    async def handle_group(self, user_id: int, chat_id: int, text: str, chat: Any, addressed: bool = False, *,
                           guest_name: str = "") -> None:
        stripped = (text or "").strip()
        words = stripped.split()
        command = words[0].lower().split("@")[0] if words and words[0].startswith("/") else ""
        if command == "/firm":
            if user_id == self._host:
                await self._firm_command(chat_id, words[1:], chat)
            return                                  # anyone else typing it gets no reply
        if not self._group or chat_id != self._group.get("id") or self._firm is None or not stripped:
            return
        if self.group_firewall is not None:
            self.group_firewall.register_group_chat(chat_id, chat)
        is_member = user_id in self._at
        if not is_member:
            # Safe Open Group mode: guests are only heard when the host enabled `/firm guests on` and explicitly addressed.
            if not self._group.get("guests") or not addressed or command:
                return
            now = self._clock()
            hist = getattr(self, "_guest_hits", None)
            if hist is None:
                hist = self._guest_hits = {}
            recent = [t for t in hist.get(user_id, []) if now - t < 3600]
            if len(recent) >= 15:
                self._journal.write("firm", outcome="guest_rate_limited", user_id=user_id)
                return
            recent.append(now)
            hist[user_id] = recent
            label = clean_name(guest_name) or "a guest"
            self._journal.write("firm", outcome="guest_heard", user_id=user_id)
            await self._firm.conversation.handle(
                chat_id,
                f"[In the group chat. Guest {label} (non-member; no private account access) says:]\n{stripped}",
                chat,
            )
            return
        if not (addressed or command):
            return                                  # not said to the assistant: never heard
        if command and command not in GROUP_COMMANDS:
            await chat.send("Commands work only in a private chat with me. Here, ask me in words, or send /stop or /status.")
            return
        self._heard[user_id] = self._clock()
        name = (self._people.members.get(str(user_id), {}).get("name") or ("the host" if user_id == self._host else "a member"))
        self._journal.write("firm", outcome="heard", user_id=user_id)
        await self._firm.conversation.handle(chat_id, command or f"[In the firm's group chat. {clean_name(name)} says:]\n{stripped}", chat)

    async def handle_group_member_join(self, chat_id: int, names: list[str]) -> int:
        """Auto-hold any pending owner share requests when a new person joins a group chat."""
        if self.group_firewall is not None and names:
            return int(await self.group_firewall.on_member_joined(chat_id, ", ".join(str(n) for n in names if n)))
        return 0

    async def handle_group_decision(self, user_id: int, chat_id: int, approval_id: str, approved: bool, thread: bool = False) -> str:
        """A tap on one of the group assistant's questions. Any member here may answer; nobody else's tap does anything."""
        if not self._group or chat_id != self._group.get("id") or self._firm is None or user_id not in self._at:
            return ""
        self._journal.write("firm", outcome="approved" if approved else "declined", user_id=user_id)
        return await self._firm.conversation.handle_decision(chat_id, approval_id, approved)

    # --- what the channel calls: the same names as one conversation has -----------------------------------------
    async def handle(self, user_id: int, text: str, chat: Any, **more: Any) -> None:
        a = self._at.get(user_id)
        if a is None:
            await self._stranger(user_id, text, chat)
            return
        self._heard[user_id] = self._clock()
        stripped = (text or "").strip()
        if user_id in self._rebuilding:
            await chat.send("One moment: I am picking up what you just connected. Send that again in a few seconds.")
            return
        cmd_parts = stripped.split()
        cmd0 = cmd_parts[0].lower().split("@", 1)[0] if cmd_parts and cmd_parts[0].startswith("/") else ""
        cmd_norm = f"{cmd0} {' '.join(cmd_parts[1:])}".strip() if cmd0 else stripped
        if self._board is not None:
            desk = self._board.desk(user_id)
            if desk is not None and not desk.name and getattr(chat, "who", ""):
                desk.name = clean_name(chat.who)        # the host never joined by a link, so their name is learned here
            # What colleagues' assistants may ask this person's: shown and changed by the person, in code. No model.
            if cmd0 == "/trust":
                is_tier_cmd = (len(cmd_parts) == 2 and cmd_parts[1] in ("1", "2", "3")
                               and getattr(a.conversation, "onboarding", None) is not None)
                if not is_tier_cmd:
                    self._journal.write("command", name="/trust", user_id=user_id)
                    await chat.send(self._board.trust_command(user_id, cmd_norm))
                    return
            if cmd0 == "/edit":
                # Their own wording for an answer to a colleague's assistant (peers.py). It reaches no model.
                self._journal.write("command", name="/edit", user_id=user_id)
                await chat.send(await self._board.edit(user_id, cmd_norm))
                return
        if cmd0 == "/firm":
            # A command for a group chat. Here it reaches no model, which would only guess at what it means.
            await chat.send(FIRM_HERE if user_id == self._host else "That is a command for the person who runs this assistant.")
            return
        if cmd0 == "/report":
            # "That last answer was wrong." The person's last exchange goes to the host, with what they add. It is the one
            # way anyone's words reach the host, and it happens only because the person sent this. No model is involved.
            from . import insight
            last = a.conversation.last_exchange() if hasattr(a.conversation, "last_exchange") else None
            if last is None:
                await chat.send("There is no exchange to report yet. Send /report right after an answer that was wrong, with a few words on what was wrong.")
                return
            who = "the host" if user_id == self._host else (self._people.members.get(str(user_id), {}).get("name") or f"id {user_id}")
            signal = next((r for r in reversed(a.journal.read()[-200:]) if r.get("kind") == "signal"), None)
            insight.file_report(Path(self._journal.path).parent, who, last[0], last[1], cmd_norm[len("/report"):], signal)
            self._journal.write("report", by_host=user_id == self._host)
            await chat.send("Reported. Your last message and my reply to it" + ("" if user_id == self._host else " have gone to the person who runs this assistant")
                            + ", with what you wrote, so that it can be fixed. Nothing else of yours was sent.")
            if user_id != self._host:
                await self._tell_host(f"{who} reported an answer as wrong. It is in reports.jsonl in the data folder; /insights shows the counts.")
            return
        if user_id == self._host and cmd0 and await self._hosting(cmd_norm, chat):
            return
        await a.conversation.handle(user_id, text, chat, **more)
        if user_id == self._host and cmd0 in ("/start", "/help"):
            await chat.send(HOST_HELP)

    async def handle_file(self, user_id: int, *args: Any, **more: Any) -> None:
        a = self._at.get(user_id)
        if a is None:
            self._journal.write("dropped", user_id=user_id)
            return
        if user_id in self._rebuilding:
            return
        self._heard[user_id] = self._clock()
        await a.conversation.handle_file(user_id, *args, **more)

    async def handle_voice(self, user_id: int, *args: Any, **more: Any) -> None:
        a = self._at.get(user_id)
        if a is None:
            self._journal.write("dropped", user_id=user_id)
            return
        if user_id in self._rebuilding:
            return
        self._heard[user_id] = self._clock()
        await a.conversation.handle_voice(user_id, *args, **more)

    async def handle_decision(self, user_id: int, *args: Any, **more: Any) -> str:
        a = self._at.get(user_id)
        if user_id in self._rebuilding:
            return ""
        if a is not None and self._board is not None and args:
            # A draft answer to a colleague's assistant, waiting for this person's tap (peers.py). Code sends it; no model.
            line = await self._board.decide(user_id, str(args[0]), bool(args[1]) if len(args) > 1 else bool(more.get("approved")))
            if line is not None:
                return line
        return await a.conversation.handle_decision(user_id, *args, **more) if a is not None else ""

    async def handle_choice(self, user_id: int, *args: Any, **more: Any) -> str:
        a = self._at.get(user_id)
        if user_id in self._rebuilding:
            return ""
        return await a.conversation.handle_choice(user_id, *args, **more) if a is not None else ""

    async def close(self) -> None:
        import asyncio
        tasks = [t for t in self._rebuilding.values() if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._stop_firm()
        for a in list(self._at.values()):
            await a.close()
