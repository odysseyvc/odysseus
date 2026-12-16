"""Start Odysseus:  python -m odysseus"""
from __future__ import annotations
from typing import Any

import os  # noqa: E402
import time

_BEGAN = time.monotonic()      # before the heavy imports below, so that start-up can be timed whole
if os.getenv("ODYSSEUS_STARTUP_WATCHDOG_TIMEOUT_S"):
    try:
        _wd_s = float(os.environ["ODYSSEUS_STARTUP_WATCHDOG_TIMEOUT_S"])
        if _wd_s > 0:
            from pathlib import Path as _WdPath
            from . import startup_watchdog as _startup_wd
            _startup_wd.arm(_wd_s, log_path=_WdPath("data") / "logs" / "startup-watchdog.log")
    except Exception:
        pass

import asyncio  # noqa: E402
import sys  # noqa: E402

RESTART = 75      # the exit code by which the child asks to be started again


def supervise() -> int:
    """Run the program as a child process, and start it again whenever it ends asking to be restarted.

    Nothing in the program asks for this today: a newly connected service now rebuilds one person's assistant in
    place (people.py), where it once restarted the whole program. The exit code is kept for whatever next needs a
    clean process.
    """
    import signal
    import subprocess
    env = {**os.environ, "ODYSSEUS_CHILD": "1"}
    current: list[subprocess.Popen | None] = [None]
    stopping = [False]

    def _stop_child(proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=25)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def _on_term(signum: int, frame: object) -> None:
        stopping[0] = True
        _stop_child(current[0])

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_term)

    while not stopping[0]:
        child = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "odysseus"], env=env)
        current[0] = child
        try:
            code = child.wait()
        except KeyboardInterrupt:
            stopping[0] = True
            _stop_child(child)
            return 130
        finally:
            current[0] = None
        if stopping[0]:
            return 0
        if code != RESTART:
            return code
    return 0


# The supervisor only starts the child and waits. It leaves here, before the libraries below are loaded: loading
# them took as long again as the child's own start.
if __name__ == "__main__" and not os.environ.get("ODYSSEUS_CHILD"):
    sys.exit(supervise())

from dataclasses import replace  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from aiogram import Bot  # noqa: E402
from exa_py import Exa  # noqa: E402

from .agent import AgentRunner  # noqa: E402
from .bootstrap import assemble_assistant  # noqa: E402
from .config import ConfigError, Settings, imessage_on, load, vobiz_on, whatsapp_group_on  # noqa: E402
from .door import Door  # noqa: E402
from .journal import Journal  # noqa: E402
from .people import House, People  # noqa: E402
from .review import anthropic_call  # noqa: E402
from .telegram import TelegramChat, build_dispatcher  # noqa: E402
from .tracing import Tracing  # noqa: E402
from .whatsapp import attach, make_http  # noqa: E402


SYNCED = ("onedrive", "dropbox", "google drive", "googledrive", "icloud", "mobile documents")


def synced_folder(path) -> str | None:
    """The name of the file-syncing service this path is inside, if any. The data folder holds mail text and the
    conversation in the clear; inside a synced folder it is also copied to that service."""
    full = str(path.resolve()).lower()
    return next((name for name in SYNCED if name in full), None)


# Work that ends with a "task_end" line of its own and is not the conversation's task: a scheduled routine, a meeting brief,
# a lookup of contacts. Each marks its line with one of these. A line so marked must not be taken for the end of the task
# the owner started. The lookup was once missing from this list, so a task cut off after one was never reported.
SIDE_WORK = ("routine", "brief", "leads")


def unfinished(journal: Journal) -> dict | None:
    """What was lost when the program last stopped, if anything: a task that had started and not ended, and any
    messages that were waiting behind it."""
    open_task, waiting, behind = None, {}, []
    for r in journal.read():
        if r["kind"] == "start":
            open_task, waiting, behind = None, {}, []       # an earlier restart: whatever was lost then has been reported already
        elif r["kind"] == "task_start" and r.get("background"):
            behind.append(r.get("preview", ""))     # a job in the background has its own beginning and end; there can be several
        elif r["kind"] == "task_end" and r.get("background"):
            if behind:
                behind.pop(0)                       # the lines carry no name for the job, so the one begun first is taken to have ended
        elif r["kind"] == "task_start":
            open_task = {"preview": r.get("preview", ""), "asked": False}
        elif r["kind"] == "task_end" and not any(k in r for k in SIDE_WORK):
            open_task = None
        elif r["kind"] == "queued" and "q" in r:
            waiting[r["q"]] = r.get("preview", "")
        elif r["kind"] == "dequeued":
            waiting.pop(r.get("q"), None)
        elif r["kind"] == "queue_cleared":
            waiting = {}
        elif r["kind"] == "gate" and r.get("verdict") == "asked" and open_task is not None:
            open_task["asked"] = True
        elif r["kind"] == "gate" and r.get("verdict") in ("approved", "declined", "expired", "cancelled", "unasked") and open_task is not None:
            open_task["asked"] = False
    if open_task is None and not waiting and not behind:
        return None
    return {**(open_task or {"preview": None, "asked": False}), "waiting": list(waiting.values()), **({"background": behind[-1]} if behind else {})}


LOST_CONVERSATION = ("I was restarted and could not pick up our earlier conversation, so this is a new one. "
                     "I still have what I remember about you; I do not have what we said before.")


def restart_notice(task: dict, resumed: bool) -> str:
    waiting = task.get("waiting") or []
    if task.get("preview") is None:
        text = "I was restarted."
    else:
        what = f': "{task["preview"]}"' if task.get("preview") else ""
        text = f"I was restarted while I was working on something{what}. It was not finished, and I have not carried on with it by myself."
        if task.get("asked"):
            text += " I had asked for your approval; that question no longer counts, so tapping it will do nothing."
    if waiting:
        n = len(waiting)
        text += (f" {n} message{'s' if n != 1 else ''} you sent {'were' if n != 1 else 'was'} waiting behind it and {'were' if n != 1 else 'was'} lost: "
                 + "; ".join(f'"{w}"' for w in waiting) + ".")
    if task.get("background") is not None:
        text += " A job I was doing in the background was also cut off" + (f': "{task["background"]}"' if task["background"] else "") + "."
    text += " Ask me again if you still want " + ("these" if waiting or task.get("background") is not None else "it") + " done."
    return text + ("" if resumed else " I also no longer have our earlier conversation, only what I remember about you.")


class Assistant:
    """Everything one person has: a conversation, its agents, its gate and budget, and the jobs that run for them unasked.
    The host has one. Each person the host invited has one of their own, built from a folder of their own (people.py)."""

    def __init__(self) -> None:
        self.conversation = self.journal = self.ledger = self.apps = self.notify = None
        self.tasks: list = []
        self.closers: list = []          # called in order when this assistant stops
        self.agents: list = []           # every agent this person has, each a process of its own while connected
        self.gate = None

    async def park(self) -> int:
        """Let go of every agent connection that is doing nothing, if the person is not in the middle of anything.
        How many were let go."""
        if self.conversation is None or self.conversation.busy or (self.gate is not None and self.gate.pending()):
            return 0
        return sum([await a.park() for a in self.agents])

    async def close(self) -> None:
        if self.gate is not None:
            self.gate.cancel_all()
        for t in self.tasks:
            t.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.conversation is not None:
            closing = getattr(self.conversation, "_closing", None)
            if closing is not None and not closing.done():
                closing.cancel()
            try:
                await asyncio.wait_for(self.conversation.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                for t in [getattr(self.conversation, "_task", None), *getattr(self.conversation, "_bg_tasks", ())]:
                    if t is not None and not t.done():
                        t.cancel()
        for c in self.closers:
            try:
                out = c()
                if asyncio.iscoroutine(out):
                    await out
            except Exception as e:
                self.journal.write("error", where="assistant.close", error=type(e).__name__)


async def assemble(settings: Settings, shared: SimpleNamespace, host: bool, marks: dict | None = None, *, firm: bool = False, group_firewall: Any = None) -> Assistant:
    """Build and start one person's assistant from their settings (`odysseus.bootstrap`)."""
    me = Assistant()
    return await assemble_assistant(
        me,
        settings,
        shared,
        host,
        _BEGAN,
        marks=marks,
        firm=firm,
        group_firewall=group_firewall,
        heard_cls=Heard,
        line_with_a_number=line_with_a_number,
        unfinished_fn=unfinished,
        restart_notice_fn=restart_notice,
        lost_msg=LOST_CONVERSATION,
    )


class Heard:
    """A chat that also keeps what was said in it, for one thing the program does itself (said.py): the owner is sent
    everything exactly as before, and the tool can tell the model what that was, with links taken out."""

    def __init__(self, chat: Any):
        self._chat, self.said = chat, []

    async def send(self, text: str) -> None:
        self.said.append(text)
        await self._chat.send(text)

    async def links(self, text: str, links: Any) -> None:
        self.said.append(text)
        await (self._chat.links(text, links) if hasattr(self._chat, "links") else self._chat.send(text + "\n\n" + "\n\n".join(f"{a}:\n{b}" for a, b in links)))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._chat, name)


def line_with_a_number(*routes: Any) -> Any:
    """The first WhatsApp route that knows the number it serves, or None. An invitation link can only open a known number."""
    return next((r for r in routes if r is not None and getattr(r, "number", "")), None)


def member_settings(settings: Settings, user_id: int) -> Settings:
    """The host's settings as an invited person gets them: their own id, a folder of their own inside the host's, their
    own daily limit, and no WhatsApp (one number serves one person)."""
    member_cap = settings.member_daily_usd or settings.daily_usd
    return replace(settings, owner_id=user_id, data_dir=settings.data_dir / "people" / str(user_id),
                   daily_usd=member_cap,
                   day_stretch=1.0 if settings.member_daily_usd else settings.day_stretch,
                   notify_on="telegram",
                   viewer_email="", owner_emails=(), browser_site_acts=(), browser_ask_signed_in=True,
                   whatsapp_token="", whatsapp_phone_id="", whatsapp_app_secret="", whatsapp_verify_token="", owner_whatsapp="",
                   linq_token="", linq_number="", linq_secret="", owner_imessage="",
                   vobiz_auth_id="", vobiz_auth_token="", vobiz_channel_id="", vobiz_number="", vobiz_secret="",
                   reading_repo="", reading_token="", reading_studio="",
                   web_token="", companion_token="", vapi_api_key="", vapi_phone_id="", vapi_webhook_secret="",
                   twilio_account_sid="", twilio_auth_token="", twilio_from_number="", owner_phone="",
                   stripe_issuing_key="", stripe_cardholder_id="", privacy_api_key="",
                   plaid_client_id="", plaid_secret="", plaid_access_token="")       # host-only channels, phone, bank & web secrets never leak to members


def firm_settings(settings: Settings, chat_id: int, attio: bool) -> Settings:
    """The host's settings as the group's assistant gets them: the group is who it answers, a folder of its own, a
    member's daily limit, and no key for anybody's mail, calendar, apps, mailbox or browser. With `attio`, it reads the
    firm's database through the host's sign-in: one sign-in, in one file, renewed in one place."""
    return replace(member_settings(settings, chat_id), data_dir=settings.data_dir / "people" / "group", composio_api_key="",
                   agentmail_api_key="", browser_use_api_key="", owner_emails=(), attio_file=(settings.data_dir / "attio.json") if attio else None)


async def main() -> int:
    marks = {"imports": round(time.monotonic() - _BEGAN, 1)}      # seconds since the process began, at each stage of start-up
    try:
        settings = load()
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    service = synced_folder(settings.data_dir)
    if service:
        print(f"Warning: the data folder {settings.data_dir.resolve()} is inside a {service} folder, so your mail text and "
              "conversation are being copied to that service. Set ODYSSEUS_DATA_DIR to a folder that is not synced.", file=sys.stderr)
    # The one port, opened only if something needs it: a public address for sign-ins, or WhatsApp (door.py).
    door = Door()
    if settings.public_url or settings.web_token or settings.companion_token or imessage_on(settings) or vobiz_on(settings) or (settings.whatsapp_token and settings.whatsapp_phone_id and settings.whatsapp_app_secret and settings.owner_whatsapp):
        await door.open(settings.whatsapp_port)
        from . import shortlink
        shortlink.LINKS.open(door, settings.public_url)       # links the owner is sent go out under this address, not a supplier's
    # What there is one of, however many people are served: the bot, the search client, one plain call to the small model
    # (the second reader, and closing a conversation), and the optional record of every task in Langfuse, from which
    # every secret in the settings is removed.
    bot = Bot(settings.telegram_token)
    tracing = Tracing(settings.langfuse_public_key, settings.langfuse_secret_key, settings.langfuse_base_url,
                      secrets=(settings.telegram_token, settings.anthropic_api_key, settings.exa_api_key, settings.composio_api_key,
                               settings.browser_use_api_key, settings.mistral_api_key, settings.agentmail_api_key, settings.e2b_api_key,
                               settings.reading_token, settings.whatsapp_token, settings.whatsapp_app_secret, settings.whatsapp_verify_token,
                               settings.linq_token, settings.linq_secret, settings.vobiz_auth_id, settings.vobiz_auth_token, settings.vobiz_secret,
                               settings.xai_api_key, settings.gemini_api_key, settings.openai_api_key,
                               settings.vapi_api_key, settings.vapi_webhook_secret, settings.twilio_auth_token,
                               settings.stripe_issuing_key, settings.privacy_api_key, settings.plaid_secret, settings.plaid_access_token,
                               settings.companion_token, settings.web_token, settings.github_token,
                               settings.serper_api_key, settings.brave_api_key, settings.deepgram_api_key, settings.groq_api_key,
                               settings.steel_api_key, settings.browserbase_api_key, settings.reducto_api_key),
                      full_content=settings.langfuse_full_content)
    marks["tracing"] = round(time.monotonic() - _BEGAN, 1)
    second_call = anthropic_call(settings.anthropic_api_key)
    # The people the host has invited, each with an assistant of their own (people.py), and the one way between two
    # people's assistants (peers.py). A colleague is found by the name Telegram gave when they joined.
    people = People(settings.data_dir / "people.json")
    from .peers import Switchboard
    from .people import clean_name
    try:
        host_name = clean_name((await bot.get_chat(settings.owner_id)).full_name)
    except Exception:
        host_name = ""         # learned from the host's first message instead (people.py)
    board = Switchboard(state_file=settings.data_dir / "switchboard.json")
    shared = SimpleNamespace(bot=bot, tracing=tracing, second_call=second_call,
                             search=Exa(api_key=settings.exa_api_key).tools.web_search(), exa=Exa(api_key=settings.exa_api_key), door=door, rebuild=lambda user_id: None, board=board,
                             name_of=lambda user_id: host_name if user_id == settings.owner_id else people.members.get(str(user_id), {}).get("name", ""))
    host = await assemble(settings, shared, True, marks)
    if service:
        host.journal.write("warning", where="data_dir", note=f"inside a {service} folder")
    asyncio.get_running_loop().run_in_executor(None, second_call.warm)      # load the reader's library now, off the main path

    async def link(code: str) -> str:
        return f"https://t.me/{(await bot.get_me()).username}?start={code}"
    def build(user_id: int):
        return assemble(settings, shared, True) if user_id == settings.owner_id else assemble(member_settings(settings, user_id), shared, False)
    async def build_firm(chat_id: int, attio: bool):
        # No way to or from any person's assistant: it is not on the switchboard, and connecting a service does not rebuild it.
        apart = SimpleNamespace(**{**vars(shared), "board": None, "rebuild": lambda user_id: None})
        return await assemble(
            firm_settings(settings, chat_id, attio),
            apart,
            False,
            firm=True,
            group_firewall=getattr(host.conversation, "group_firewall", None),
        )
    house = House(settings.owner_id, people, host.journal, build, link, most=settings.people_max, board=board,
                  firm=build_firm, group_file=settings.data_dir / "group.json")
    house.group_firewall = getattr(host.conversation, "group_firewall", None)
    house.add(settings.owner_id, host)
    shared.house = house        # the WhatsApp number asks it who may be heard
    wa_line = getattr(getattr(shared, "wa", None), "number", "")
    if wa_line:
        from .people import wa_link
        house.wa_link = lambda code: wa_link(wa_line, code)
    shared.rebuild = house.rebuild_soon
    for user_id in people.ids()[:settings.people_max - 1]:
        try:
            house.add(user_id, await assemble(member_settings(settings, user_id), shared, False))
        except Exception as e:
            host.journal.write("error", where="people.start", user_id=user_id, error=type(e).__name__, message=str(e)[:200])
    if people.ids():
        host.journal.write("people", serving=len(people.ids()) + 1)
    if await house.start_firm():
        host.journal.write("firm", outcome="started")
    close_groups = None
    if whatsapp_group_on(settings):
        # The group's assistant in a WhatsApp group (whatsapp_group.py). It is reached through the direct route's door,
        # which asks `shared.groups` at each delivery, so it is there whichever copy of the host's assistant is running.
        from .whatsapp_group import WhatsAppGroups, members_from
        group_http, close_groups = make_http(settings.whatsapp_token)
        shared.groups = WhatsAppGroups(house, host.journal, group_http, phone_id=settings.whatsapp_group_phone_id,
                                       owner_number=settings.owner_whatsapp, owner_id=settings.owner_id,
                                       members=members_from(settings.whatsapp_group_members), name=settings.group_name,
                                       tell=TelegramChat(bot, settings.owner_id).send, state_file=settings.data_dir / "whatsapp_group.json")
        host.journal.write("whatsapp_group", outcome="on", serving=bool(shared.groups.group_id))
    waiting = board.resume()        # drafts that were waiting for a colleague's tap when the program last stopped
    if waiting:
        host.journal.write("exchange", resumed=waiting)
    async def park_the_idle() -> None:
        # An invited person who has said nothing for a while keeps their assistant and loses only its processes.
        while settings.park_after_min > 0:
            await asyncio.sleep(60)
            try:
                await house.park_idle(settings.park_after_min * 60)
            except Exception as e:
                host.journal.write("error", where="people.park", error=type(e).__name__)
    parking = asyncio.create_task(park_the_idle())
    dispatcher = build_dispatcher(bot, house)
    try:
        from . import startup_watchdog as _startup_wd
        _startup_wd.disarm()
    except Exception:
        pass
    from .kernel.http_pool import warm_http_pools

    async def _warm_bg() -> None:
        try:
            await warm_http_pools()
        except Exception:
            pass

    warm_task = asyncio.create_task(_warm_bg())
    me_warm = warm_task
    try:
        # Populate Telegram's slash command menu and start long polling.
        from .telegram import register_commands
        await register_commands(bot)
        await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query", "stopped_message_generation"])
    finally:
        if not me_warm.done():
            me_warm.cancel()
        parking.cancel()
        if close_groups is not None:
            await close_groups()
        await house.close()
        await door.close()
        await bot.session.close()
        try:
            await asyncio.wait_for(asyncio.to_thread(tracing.close), timeout=5.0)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    if sys.platform != "win32":
        try:
            import uvloop  # type: ignore[import-not-found]
            uvloop.install()
        except Exception:
            pass
    sys.exit(asyncio.run(main()))
