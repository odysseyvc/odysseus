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
import re  # noqa: E402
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

from aiogram import Bot  # noqa: E402
from exa_py import Exa

from .agent import AgentRunner, conversation_prompt
from .anyapp import AnyApp
from .attio import Attio, FileTokens, McpBackend
from .connect import Connector
from .mcpapp import connected as connected_services
from .apps import Apps, ComposioBackend
from .browser import Browser, BrowserUseBackend
from .capture import MATERIAL as CAPTURE_MATERIAL
from .capture import Capture
from .closing import make_closer
from .checkins import CheckinLoop, Checkins
from .decisions import Decisions, PassWatch
from .door import Door
from .files import Shelf, deliver
from .mailbox import MATERIAL as INBOX_MATERIAL
from .mailbox import AgentMail, Mailbox
from .leads import Leads
from .linq import Linq
from .linq import attach as attach_linq
from .linq import make_fetch
from dataclasses import replace
from types import SimpleNamespace

from .config import ConfigError, NO_LIMIT, Settings, imessage_on, limited, load, make_clock, vobiz_on, whatsapp_group_on
from .conversation import Conversation
from .history import History
from .journal import Journal, Ledger
from .memory import MemoryStore
from .deckview import DeckViewer
from .links import Fetcher
from .ocr import LocalFirstOcr, MistralOcr
from .pages import make_page_reader
from .people import House, People
from .review import OUTGOING, anthropic_call, make_escalator, make_judge, make_second_reader
from .routines import OutageAlerter, make_routine_runner, make_triage_runner
from .schedule import Scheduler, ScheduleStore
from .telegram import TelegramChat, build_dispatcher
from .tools import empty_server, make_gate, make_tool_server
from .tracing import Tracing
from .voice import MistralVoice
from .watch import ComposioTriggers, Watcher, WatchStore
from .whatsapp import WhatsApp, attach, make_http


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
    """Build and start one person's assistant from their settings: `owner_id` is who they are and `data_dir` is their
    folder. `shared` holds what there is one of in the process: the bot, the tracing client, the keys' clients.

    The host's agents are connected at once, so the first message is not slow. An invited person's are connected by
    their first message: each connected agent is a process of its own, and most people are not talking at any moment.
    """
    def mark(name: str) -> None:
        if marks is not None:
            marks[name] = round(time.monotonic() - _BEGAN, 1)
    me = Assistant()
    bot, tracing, second_call, search = shared.bot, shared.tracing, shared.second_call, shared.search
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    now = make_clock(settings.tz)     # one clock for message stamps, memory dates and the schedule
    journal = me.journal = Journal(settings.data_dir / "journal.jsonl", echo=host)   # the host's summary lines also go to the machine's log
    ledger = me.ledger = Ledger(journal, tz=settings.tz)      # "today" ends at the person's midnight
    memory = MemoryStore(settings.data_dir / "memory", now=now)
    schedule = ScheduleStore(settings.data_dir / "schedule.db", now=now)

    # Mail and calendar exist only if a connector key or direct Google OAuth is set. The owner's Telegram id names their connections.
    unified_db = getattr(shared, "db", None)
    connector = ComposioBackend(settings.composio_api_key, f"odysseus-{settings.owner_id}") if settings.composio_api_key else None
    if connector is not None:
        # Every call through the connector leaves its name, how it ended and the connector's id for it. No contents.
        connector.note = lambda slug, ended, log: journal.write("connector", action=slug[:80], ended=ended[:20], log=log[:60])
    app_backend: Any = connector
    direct_google = None
    if not firm and settings.google_client_id and settings.google_client_secret:
        from .kernel.db import UnifiedDB
        from .kernel.google_direct import DirectGoogleBackend, HybridAppBackend

        if unified_db is None:
            unified_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now)
            me.closers.append(unified_db.close)
        redirect_uri = (settings.public_url.rstrip("/") + "/callback/google") if settings.public_url else ""
        direct_google = DirectGoogleBackend(
            unified_db,
            str(settings.owner_id),
            journal,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            redirect_uri=redirect_uri,
        )
        direct_google.note = lambda slug, ended, log: journal.write("connector", action=slug[:80], ended=ended[:20], log=log[:60])
        me.closers.append(direct_google.close)
        if getattr(getattr(shared, "door", None), "listening", False):
            me.closers.append(direct_google.attach(shared.door))
        app_backend = HybridAppBackend(direct_google, fallback=connector)
    if unified_db is None and (not firm or getattr(settings, "runtime", "sdk") == "stateless"):
        from .kernel.db import UnifiedDB
        unified_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now)
        me.closers.append(unified_db.close)
    apps = me.apps = Apps(app_backend, journal, now, settings.tz, state_file=settings.data_dir / "mail_index.json") if app_backend is not None else None
    # Every other app in the native Google Workspace or optional connector catalogue. What this person's tasks use there is
    # remembered between conversations in a file of their own (used.py): `settings.data_dir` is this person's folder, so one
    # person's list is never another's.
    from .used import Used
    anyapp = AnyApp(app_backend, journal, used=Used(settings.data_dir / "used.json", now=now)) if app_backend is not None else None
    from .packs.reading import reading_enabled
    from .packs.vc import vc_enabled
    vc_on = vc_enabled(settings)
    reading_on = reading_enabled(settings)

    # Attio (VC pack or explicitly shared group database). Never loaded in pure horizontal OS mode unless opted in.
    attio = None
    if vc_on or settings.attio_file is not None:
        attio_tokens = FileTokens(settings.attio_file or settings.data_dir / "attio.json")
        attio = Attio(McpBackend(attio_tokens), journal) if attio_tokens.signed_in() else None
    services = connected_services(settings.data_dir, journal)       # other services with a server of their own, once signed in to
    mark("services")
    browser = Browser(BrowserUseBackend(settings.browser_use_api_key, settings.data_dir / "browser.json", proxy_country=settings.browser_proxy_country),
                      journal, settings.task_usd, sites_file=settings.data_dir / "browser_sites.json", site_acts=settings.browser_site_acts) \
        if settings.browser_use_api_key else None
    cloud_ocr = MistralOcr(settings.mistral_api_key) if settings.mistral_api_key else None
    ocr = LocalFirstOcr(cloud_ocr) if settings.local_ocr else cloud_ocr
    voice = MistralVoice(settings.mistral_api_key, settings.voice_model) if settings.mistral_api_key else None     # same key: it also listens
    # Watches: being told when something happens in mail or calendar (Google Native polling or Composio triggers).
    watches = WatchStore(settings.data_dir / "watches.db", now=now) if (direct_google is not None or connector is not None) else None
    box: dict = {}       # the watcher is built further down, once there is somewhere to send its messages

    async def on_watch():
        await asyncio.to_thread(box["watcher"].activate)
        await asyncio.to_thread(box["watcher"].start, asyncio.get_running_loop())
    # The owner's standing rules about what they are not asked about (rules.py), and the judge that can spare a question
    # for an act the owner named or ruled on (gate.py). ODYSSEUS_AUTHORITY=off leaves both out: everything is asked as before.
    from .rules import Rules
    rules = Rules(settings.data_dir / "rules.json", journal) if settings.authority else None
    # The judge spares the owner a question, so a wrong "yes" from it costs more than a second of waiting does. It gets
    # the main model unless the owner names another.
    judge_model = settings.judge_model or settings.model
    judge = make_judge(journal, second_call, judge_model) if settings.authority else None
    gate = make_gate(journal, now, with_apps=apps is not None, browser=browser, rules=rules,
                     authority=judge,
                     browser_ask_signed_in=settings.browser_ask_signed_in, anyapp=anyapp, apps=apps, with_watches=watches is not None,
                     taint_file=settings.data_dir / "taint.bin", attio=attio, services=services,
                     auto_small=not settings.ask_every_change,
                     sandbox_internet=bool(settings.e2b_api_key and settings.computer and settings.computer_internet),
                     escalate=None if settings.review_model.lower() == "off" else
                     make_escalator(journal, second_call, settings.review_model or settings.background_model),
                     deferred_file=settings.data_dir / "deferred_approvals.json")
    history = History(settings.data_dir / "history.jsonl", zone=__import__("zoneinfo").ZoneInfo(settings.tz) if settings.tz else None)
    decisions = Decisions(settings.data_dir / "decisions.jsonl") if vc_on else None
    checkins = Checkins(settings.data_dir / "checkins.json", today=lambda: now().date()) if vc_on else None
    from .skills import CONCIERGE_PLAYBOOKS, PLAYBOOKS, SkillStore
    skills = SkillStore(
        settings.data_dir / "skills",
        now=now,
        builtin=(CONCIERGE_PLAYBOOKS if not firm else None),
        extra_builtins=(PLAYBOOKS,) if vc_on else (),
    )
    portfolio = None
    if vc_on:
        from .portfolio import Portfolio
        portfolio = Portfolio(settings.data_dir / "portfolio.json", today=lambda: now().date())
    shelf = Shelf(settings.data_dir / "files", now=now)       # what the owner sends is kept, to be handed back when asked for (files.py)
    # This person's own chat: where a kept file, a reminder and a report go, and nowhere else. A person who joined on
    # WhatsApp has no Telegram chat; theirs is their thread on the host's WhatsApp number.
    from .people import wa_number
    on_wa = wa_number(settings.owner_id) if getattr(shared, "wa", None) is not None else ""
    own_chat = shared.wa.chat(on_wa) if on_wa else TelegramChat(bot, settings.owner_id)
    # A sign-in to the firm's database or to another service with a server of its own that has lapsed or been refused is
    # told of once, by code, where a call fails on it (lapsed.Direct): not each morning by whatever a routine makes of it.
    from .lapsed import Direct
    sign_ins = Direct(settings.data_dir / "lapsed_direct.json", journal, own_chat.send)
    for reached in (attio, *services):
        if reached is not None:
            reached.sign_ins = sign_ins
    # An email address of the assistant's own (mailbox.py), if there is a key. It is made when the person sends /address.
    late: dict = {}          # the conversation, once it exists: the mailbox and its tools are made before it

    def files_go_to() -> Any:
        """Where a file asked for in a conversation is sent: the chat it was asked in, when that chat can take files;
        otherwise this person's own chat. A deck asked for on WhatsApp used to arrive on Telegram."""
        asked_in = getattr(late.get("c"), "chat_now", None)
        return asked_in if asked_in is not None and hasattr(asked_in, "send_file") else own_chat
    inbox = inbox_tools = None
    if settings.agentmail_api_key:
        async def own_addresses() -> set:
            mine = set(settings.owner_emails) if host else set()
            if apps is not None:
                try:
                    mine.add(await apps.my_address())
                except Exception as e:
                    journal.write("error", where="mailbox.owner_address", error=type(e).__name__)
            return mine
        inbox = Mailbox(AgentMail(settings.agentmail_api_key), settings.data_dir / "mailbox.json", journal, own_addresses,
                        run=lambda prompt: late["c"].handle(settings.owner_id, prompt, own_chat, material=INBOX_MATERIAL, background=True),
                        offer=lambda question, prompt: late["c"].offer_task(own_chat, question, prompt, INBOX_MATERIAL),
                        tell=own_chat.send, label=f"odysseus-{settings.owner_id}")
    if apps is not None and settings.review_model.lower() != "off":
        # What reaches other people is read once more before the owner is asked. The reader can add a warning; it cannot approve.
        gate.set_second_reader(make_second_reader(journal, second_call,
                                                  settings.review_model or settings.background_model, gate.taint), OUTGOING)
    mark("gate")
    instructions = conversation_prompt(apps is not None, browser is not None, settings.browser_ask_signed_in,
                                       with_files=ocr is not None, with_anyapp=anyapp is not None,
                                       with_watches=watches is not None, with_attio=attio is not None,
                                       with_vc=vc_on) + "".join(s.prompt() for s in services)

    # Who to ask a contact about (leads.py): part of the opt-in VC pack (`ODYSSEUS_PACKS=vc`).
    leads = leads_runner = None
    if vc_on and settings.suggest_people:
        async def already_known(name: str) -> bool:
            if attio is None:
                return False
            from .attio_layout import parse
            from .attio_intake import _norm, _texts
            found = parse(await attio._call(attio._b.call("search-records", {"object": "people", "query": name, "limit": 5})))
            return any(isinstance(hit, dict) and _norm(name) in {_norm(t) for t in _texts(hit.get("attributes") or hit)}
                       for hit in found.get("results") or found.get("records") or [])
        # On the main model: in a trial on one public founder the small model named long-standing colleagues and the main one named
        # early founders the person had backed, which is the answer wanted, for about seven cents against under one.
        leads_runner = make_routine_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True), memory, now, program_tasks=True,
                                           model=settings.model, db=unified_db, tracing=tracing)
        leads = Leads(leads_runner, journal, ledger, settings.daily_usd, known=already_known, state_file=settings.data_dir / "leads.json")

    if inbox is not None:
        inbox_tools = inbox.handlers(lambda: late["c"].reader, Fetcher(), gate.taint,
                                     lambda data, name, mime, text, origin: late["c"]._keep(data, name, mime, len(data), "", text, source="mail", origin=origin))

    # Code, run on a hardened local Docker container (zero vendor cost) or E2B (sandbox.py).
    code_tools = None
    machine = None
    from .kernel.local_sandbox import LocalDockerSandbox
    use_docker = settings.sandbox_mode == "docker" or (
        settings.sandbox_mode == "auto" and not settings.e2b_api_key and LocalDockerSandbox.is_available()
    )
    if use_docker and LocalDockerSandbox.is_available():
        machine = LocalDockerSandbox(image=settings.docker_sandbox_image)
    elif settings.e2b_api_key and settings.sandbox_mode != "docker":
        from .sandbox import E2B, Computer
        # Each person's own computer, which stays (sandbox.Computer), unless the owner's settings ask for the machine
        # that is thrown away. It is put to sleep, not destroyed, when this person's assistant closes.
        machine = (Computer(settings.e2b_api_key, settings.sandbox_template, state_file=settings.data_dir / "computer.json",
                            owner=str(settings.owner_id), internet=settings.computer_internet)
                   if settings.computer else E2B(settings.e2b_api_key, settings.sandbox_template))
        me.closers.append(machine.close)        # a machine kept ready for the next run is destroyed when this person's assistant closes
    if machine is not None:
        from .sandbox import CodeRunner
        code_runner = CodeRunner(machine, journal, ledger, lambda: late["c"].day_wall() if "c" in late else settings.daily_usd, gate.taint)

        def look_in_on(job_id: str, minutes: int) -> None:
            # A job started in the background is looked in on by code until it ends or its time is up, and what it printed is
            # then handed to the assistant as a task of its own, which reports to the owner. Nobody has to ask.
            async def watch() -> None:
                state, tail = "running", ""
                for _ in range(minutes * 2 + 4):
                    await asyncio.sleep(30)
                    try:
                        state, tail = await machine.job(job_id)
                    except Exception:
                        continue
                    if state != "running":
                        break
                journal.write("job", id=job_id, state=state)
                try:
                    await late["c"].handle(settings.owner_id,
                                           f"[From the program, not the owner: the job you started in the background (id {job_id}) is now {state}. "
                                           f"The end of what it printed follows. Tell the owner what came of it, and send any file they are owed.]\n\n{tail[-4000:]}",
                                           own_chat, material="the output of a job on your computer", background=True)
                except Exception as e:
                    journal.write("error", where="job.report", error=type(e).__name__)
            me.tasks.append(asyncio.create_task(watch()))
        code_runner.on_job = look_in_on if getattr(machine, "lasting", False) else None
        if settings.review_model.lower() != "off":
            # Before a document goes, its pages are read once more against what the owner asked, by a model that did not write it (pagecheck.py).
            from .pagecheck import make_page_checker
            code_runner.checker = make_page_checker(journal, settings.anthropic_api_key, settings.pages_check_model or settings.background_model)
            code_runner.request = lambda: gate.request
        code_tools = code_runner.handlers(shelf, lambda entry: deliver(shelf, entry, files_go_to()))

    # Asking a colleague's assistant (peers.py): this person's desk at the switchboard, and the tool that uses it.
    peer_tools = drafter = None
    board = getattr(shared, "board", None)
    if board is not None:
        from .peers import Desk, Trust
        from .peers import MATERIAL as PEER_MATERIAL
        from .routines import make_draft_runner
        # Drafting an answer to a colleague's question: an agent of its own that can read this person's records and
        # nothing else. It becomes a process only when a question arrives.
        drafter = make_draft_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True, apps=apps, attio=attio,
                                                                         services=services),
                                    memory, now, with_apps=apps is not None, services=services, attio=attio, db=unified_db, tracing=tracing)

        async def receive(text: str, private: str = "") -> None:
            # A colleague's answer, or word that none is coming. It goes to this person's chat as written by code around
            # the colleague's approved text, and the model is shown it later as other people's writing (record_delivery).
            if private:
                gate.taint.add(private, PEER_MATERIAL)
            await own_chat.send(text)
            late["c"].record_delivery(text)
        board.register(Desk(settings.owner_id, shared.name_of(settings.owner_id), Trust(settings.data_dir / "trust.json"), journal,
                            busy=apps.busy_between if apps is not None else None, tell=own_chat.send,
                            spent=ledger.spent_today, daily_usd=settings.daily_usd, receive=receive, draft=drafter, ask_owner=own_chat.ask,
                            files=shelf, hand_over=lambda entry: deliver(shelf, entry, own_chat)))
        from .gate import ASK as _ASK
        from .peers import COLLEAGUE_FILE, describe_file
        gate.rule(COLLEAGUE_FILE, _ASK, lambda a: describe_file(a, shelf), floor=True)      # the question names the file
        peer_tools = board.handlers(settings.owner_id, now, settings.tz)
        me.closers.append(drafter.runner.close)

    # The weekly look at the pipeline (pipeline.py): opt-in VC pack (`ODYSSEUS_PACKS=vc`).
    reviewer = None
    if vc_on and attio is not None:
        from zoneinfo import ZoneInfo
        from .pipeline import Reviewer
        printer = None
        if settings.e2b_api_key and settings.sandbox_template:
            from .sandbox import E2B
            printer = E2B(settings.e2b_api_key, settings.sandbox_template, keep_s=0)       # once a week: nothing follows it closely
        reviewer = Reviewer(attio, journal, now=now, state_file=settings.data_dir / "pipeline.json",
                            messages=apps.messages_for_code if apps is not None else None, zone=ZoneInfo(settings.tz) if settings.tz else None,
                            printer=printer, send_file=lambda name, data, caption: own_chat.send_file(name, data=data, caption=caption),
                            at=settings.pipeline_review_at)

    async def run_command(text: str) -> list[str]:
        # A thing the program does itself, asked for in words (said.py): carried out exactly as the typed command was,
        # by whatever stands in front of this person's conversation, and answered in the chat the task was asked in.
        house = getattr(shared, "house", None)
        target = house if house is not None and house.is_owner(settings.owner_id) else late["c"]
        heard = Heard(getattr(late["c"], "chat_now", None) or own_chat)
        await target.handle(settings.owner_id, text, heard)
        return heard.said
    from . import said
    from .web import Web

    # Long jobs over a list (batch.py): code walks the list, and each item is one run of the small model that can read the
    # web and nothing else. Three such readers, so three items are worked on at a time. Their cost is the job's own, approved
    # by the owner as a ceiling, and is kept apart from the day's allowance.
    from . import batch as batch_mod
    from .batch import Batches
    item_readers = [make_routine_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True), memory, now, program_tasks=True, db=unified_db, tracing=tracing)
                    for _ in range(8)]

    async def batch_file(data: bytes, name: str) -> None:
        entry = shelf.add(data, name, "text/csv", len(data), source="a long job")
        if entry is not None:
            await deliver(shelf, entry, files_go_to())

    async def batch_rows(sheet: dict, rows: list) -> None:
        if app_backend is None or anyapp is None:
            raise RuntimeError("no spreadsheet is connected")
        slug = "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND"
        account = await anyapp._which_account(slug, sheet.get("account") or "", "change")
        await asyncio.wait_for(asyncio.to_thread(app_backend.execute, slug, {"spreadsheetId": sheet["id"], "range": sheet.get("tab") or "Sheet1",
                                                                             "values": rows, "valueInputOption": "RAW",
                                                                             "insertDataOption": "INSERT_ROWS"}, *account), 90)
    batches = Batches(settings.data_dir / "batches", item_readers, journal, lambda text: me.notify.send(text), now=now, send_file=batch_file,
                      append=batch_rows, on_delivered=lambda text: late["c"].record_delivery(text),
                      ledger=ledger, daily_usd=(lambda: late["c"].day_wall() if "c" in late else settings.daily_usd) if limited(settings.daily_usd) else None)
    batches.shelf = shelf
    batches.add_rules(gate)
    me.closers += [r.runner.close for r in item_readers]
    instructions += "\n\n" + batch_mod.prompt(limited(settings.task_usd))

    # A kept file put into a folder of the owner's Google Drive (drive.py): a receipt beside its row, a deck the owner wants
    # kept. Uses Google Native or optional connector, and it reaches nobody, so under auto-small it runs and is reported.
    drive = None
    if app_backend is not None and anyapp is not None:
        from . import drive as drive_mod
        drive = drive_mod.DriveFiles(app_backend, journal, shelf, anyapp)
        drive.auto = not settings.ask_every_change
        drive.add_rules(gate)
        instructions += "\n\n" + drive_mod.PROMPT

    # A kept HTML file published at a link the owner can hand on, and replaced in place later (pages_out.py). Only where
    # the program has a public address and its door is open; the owner is asked before every publishing and every change.
    published = None
    if settings.public_url and getattr(getattr(shared, "door", None), "listening", False):
        from . import pages_out as pages_out_mod
        published = pages_out_mod.Published(settings.data_dir / "pages_out", journal, shelf, settings.public_url, now=now)
        published.add_rules(gate)
        me.closers.append(published.open(shared.door))
        instructions += "\n\n" + pages_out_mod.PROMPT

    # What is owed (owed.py): promises and waits the owner states, mail nobody answered, and one message a day about them.
    from . import owed as owed_mod
    from .tools import _after_reading
    owed = owed_mod.Owed(settings.data_dir / "owed.json", journal, lambda text: me.notify.send(text), now=now,
                         messages=apps.messages_for_code if apps is not None else None,
                         my_address=apps.my_address if apps is not None else None, zone=__import__('zoneinfo').ZoneInfo(settings.tz) if settings.tz else None,
                         on_delivered=lambda text: late["c"].record_delivery(text))
    owed.add_rules(gate, lambda text: _after_reading(gate.taint, text))
    instructions += "\n\n" + owed_mod.PROMPT

    # Sprint 1-3 + Frontier Engines (Goals, Toolsmith, Multi-Model, Imagine, Phone, Finance, Companion,
    # Native Persistent Playwright Browser, Parallel Specialist Swarm, Temporal Knowledge Graph).
    goals = toolsmith = model_router = studio = phone_concierge = finance_desk = companion_bridge = None
    native_browser = subagent_swarm = knowledge_graph = people_graph = reflexion_store = group_firewall_bridge = None
    action_bundles = anticipation_engine = evolution_engine = a2a_hub = places_engine = sourcing_engine = None
    onboarding_concierge = saas_control = None
    web_app_box: dict[str, Any] = {}
    if not firm:
        if unified_db is None:
            from .kernel.db import UnifiedDB
            unified_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now)
            me.closers.append(unified_db.close)

        from .kernel import browser_engine as browser_eng_mod
        from .kernel import evolve as evo_mod
        from .kernel import group_firewall as grp_fw_mod
        from .kernel import knowledge as kg_mod
        from .kernel import people_graph as pg_mod
        from .kernel import reflexion as refl_mod
        from .kernel import swarm as swarm_mod

        knowledge_graph = kg_mod.KnowledgeGraph(unified_db, str(settings.owner_id), journal, now=now)
        people_graph = pg_mod.PeopleGraphIndexer(knowledge_graph)
        evolution_engine = evo_mod.EvolutionEngine(unified_db, str(settings.owner_id), journal, skill_store=skills, now=now)
        reflexion_store = refl_mod.ReflexionStore(unified_db, str(settings.owner_id), journal, evolution=evolution_engine, now=now)
        group_firewall_bridge = grp_fw_mod.GroupFirewallBridge(unified_db, str(settings.owner_id), journal, owner_chat=own_chat, now=now)
        instructions += "\n\n" + kg_mod.PROMPT

        async def _on_browser_takeover(sid: str, url: str, reason: str, png: bytes) -> None:
            wa = web_app_box.get("web")
            if wa is not None:
                await wa.chat().takeover(sid, url, reason, png)
            if me.notify is not None:
                await me.notify.send(f"Browser session `{sid}` paused for human verification ({reason}) on {url}.")

        async def _on_checkout_handoff(payload: dict[str, Any], png: bytes) -> None:
            wa = web_app_box.get("web")
            sid = str(payload.get("session_id") or "")
            url = str(payload.get("url") or "")
            reason = str(payload.get("reason") or "checkout ready")
            amt = str(payload.get("amount") or "").strip()
            merchant = str(payload.get("merchant") or "Checkout").strip()
            if wa is not None:
                await wa.chat().takeover(sid, url, f"checkout: {reason}" + (f" ({amt})" if amt else ""), png)
            target_chat = files_go_to()
            shelf_id = str(payload.get("shelf_id") or "")
            if png and target_chat is not None:
                entry = shelf.get(shelf_id) if shelf_id else None
                if entry is None:
                    entry = shelf.add(png, f"checkout_{sid}.png", "image/png", len(png), source="browser_checkout", origin=url[:120])
                if entry is not None:
                    try:
                        await deliver(shelf, entry, target_chat)
                    except Exception as e:
                        journal.write("error", where="checkout_handoff.deliver", error=type(e).__name__)
            amt_line = f"\nAmount: {amt}" if amt else ""
            msg = (
                f"Checkout ready for your approval ({merchant}){amt_line}\n"
                f"Reason: {reason}\n"
                f"Link: {url}\n\n"
                'Complete payment directly using the link above (reply "paid" when done so I can capture the receipt), '
                "or ask me to create a single-use virtual card."
            )
            if target_chat is not None:
                try:
                    await target_chat.send(msg)
                    return
                except Exception as e:
                    journal.write("error", where="checkout_handoff.send", error=type(e).__name__)
            if me.notify is not None:
                await me.notify.send(msg)

        native_browser = browser_eng_mod.NativeBrowserEngine(
            settings.data_dir / "browser_profiles",
            journal,
            shelf=shelf,
            taint=gate.taint,
            on_takeover=_on_browser_takeover,
            on_checkout_handoff=_on_checkout_handoff,
            reflexion=reflexion_store,
        )
        me.closers.append(native_browser.close_all)
        instructions += "\n\n" + browser_eng_mod.PROMPT

        from . import goals as goals_mod

        async def _on_goal_wake(goal: dict, reason: str) -> None:
            notice = f"Goal ready to continue [{goal['id']}] {goal['title']}: {reason}"
            if me.notify is not None:
                await me.notify.send(notice)
            conv = late.get("c")
            if conv is not None:
                conv.record_delivery(notice)
                if not conv.busy:
                    summary = goals.format_summary(goal, detailed=True)
                    prompt = (
                        f"[From the program, not the owner: your persistent goal woke automatically ({reason}). "
                        "Inspect the goal state below, advance any safe next step you can, and pause cleanly if an "
                        "approval or owner decision is needed. Report concisely to the owner.]\n\n"
                        + summary
                    )
                    me.tasks.append(asyncio.create_task(
                        conv.handle(settings.owner_id, prompt, own_chat, material="a woken goal event", background=True)
                    ))
        goals = goals_mod.GoalStore(settings.data_dir / "goals.json", journal, now=now, on_wake=_on_goal_wake)
        if inbox is not None:
            inbox._on_arrived = lambda m: goals.notify_event(
                "mail",
                f"{m.get('subject', '')} {m.get('preview', '')} {m.get('text', '')}",
                sender=str(m.get("from") or ""),
            )
        instructions += "\n\n" + goals_mod.PROMPT

        from . import toolsmith as toolsmith_mod
        sandbox_runner = locals().get("code_runner")
        toolsmith = toolsmith_mod.Toolsmith(
            settings.data_dir / "custom_tools",
            journal,
            runner=sandbox_runner.run_snippet if sandbox_runner is not None else None,
            taint=gate.taint,
            now=now,
        )
        instructions += "\n\n" + toolsmith_mod.PROMPT

        # Sprint 2: Multi-Model Frontier Specialist Router (models.py) & Multimodal Creation Studio (imagine.py).
        from . import models as models_mod
        room_fn = lambda: (late["c"].day_wall() if "c" in late else settings.daily_usd) - ledger.spent_today()
        model_router = models_mod.ModelRouter(
            journal,
            xai_api_key=settings.xai_api_key,
            gemini_api_key=settings.gemini_api_key,
            openai_api_key=settings.openai_api_key,
            grok_model=settings.grok_model,
            gemini_model=settings.gemini_model,
            openai_model=settings.openai_model,
            shelf=shelf,
            taint=gate.taint,
            room=room_fn,
        )
        if model_router.offered:
            instructions += "\n\n" + models_mod.PROMPT

        from . import imagine as imagine_mod
        studio = imagine_mod.ImagineStudio(
            journal,
            shelf,
            send_file=lambda item: deliver(shelf, item, files_go_to()),
            xai_api_key=settings.xai_api_key,
            gemini_api_key=settings.gemini_api_key,
            openai_api_key=settings.openai_api_key,
            taint=gate.taint,
            room=room_fn,
        )
        if studio.offered:
            instructions += "\n\n" + imagine_mod.PROMPT

        # Sprint 3: Phone Concierge (phone.py), Scoped Virtual Cards & Plaid (finance.py), Local Companion (companion.py).
        if host:
            from . import phone as phone_mod
            phone_concierge = phone_mod.PhoneConcierge(
                settings.data_dir / "calls.json",
                journal,
                vapi_api_key=settings.vapi_api_key,
                vapi_phone_id=settings.vapi_phone_id,
                vapi_webhook_secret=settings.vapi_webhook_secret,
                twilio_account_sid=settings.twilio_account_sid,
                twilio_auth_token=settings.twilio_auth_token,
                twilio_from_number=settings.twilio_from_number,
                owner_phone=settings.owner_phone,
                public_url=settings.public_url,
                voice_provider=settings.voice_provider,
                taint=gate.taint,
                notify=lambda text: me.notify.send(text) if me.notify is not None else asyncio.sleep(0),
                on_transcript=lambda callee, tr: goals.notify_event("phone", tr, sender=callee) if goals is not None else asyncio.sleep(0),
                now=now,
            )
            if phone_concierge.offered:
                if getattr(getattr(shared, "door", None), "listening", False):
                    me.closers.append(phone_concierge.attach(shared.door))
                instructions += "\n\n" + phone_mod.PROMPT

            from . import finance as finance_mod
            finance_desk = finance_mod.FinanceDesk(
                settings.data_dir / "finance.json",
                journal,
                stripe_issuing_key=settings.stripe_issuing_key,
                stripe_cardholder_id=settings.stripe_cardholder_id,
                privacy_api_key=settings.privacy_api_key,
                max_card_usd=settings.max_card_usd,
                plaid_client_id=settings.plaid_client_id,
                plaid_secret=settings.plaid_secret,
                plaid_access_token=settings.plaid_access_token,
                plaid_env=settings.plaid_env,
                taint=gate.taint,
                now=now,
            )
            if finance_desk.offered:
                instructions += "\n\n" + finance_mod.PROMPT

            from . import companion as companion_mod
            companion_bridge = companion_mod.CompanionBridge(
                settings.companion_token,
                journal,
                shelf=shelf,
                taint=gate.taint,
            )
            if companion_bridge.offered:
                if getattr(getattr(shared, "door", None), "listening", False):
                    me.closers.append(companion_bridge.attach(shared.door))
                instructions += "\n\n" + companion_mod.PROMPT

        async def _swarm_worker(role: str, prompt: str, model_hint: str) -> tuple[bool, str, float]:
            mh = (model_hint or "auto").lower()
            if mh == "grok" and model_router is not None and "xai" in model_router.providers:
                ok, txt = await model_router.ask_grok(prompt, mode="x_live")
                return ok, txt, 0.03
            if mh in ("gemini", "openai") and model_router is not None and mh in model_router.providers:
                ok, txt = await model_router.ask_specialist(mh, prompt)
                return ok, txt, 0.02
            from .agent import estimate_usd
            sys_p = f"You are a focused read-only specialist ({role}). Return concise, factual, source-grounded findings."
            said, usage = await second_call(settings.background_model, sys_p, prompt, 2500)
            return True, said, estimate_usd(settings.background_model, usage)

        subagent_swarm = swarm_mod.SubagentSwarm(journal, _swarm_worker, taint=gate.taint)
        instructions += "\n\n" + swarm_mod.PROMPT

        from .kernel import a2a as a2a_mod
        from .kernel import anticipate as ant_mod
        from .kernel import bundles as bnd_mod
        from .kernel import onboarding as onb_mod
        from .kernel import saas as saas_mod

        anticipation_engine = ant_mod.AnticipationEngine(
            unified_db,
            str(settings.owner_id),
            journal,
            daily_cap=settings.proactive_daily_cap,
            now=now,
        )
        action_bundles = bnd_mod.ActionBundleEngine(unified_db, str(settings.owner_id), journal, now=now)
        onboarding_concierge = onb_mod.OnboardingConcierge(
            unified_db, journal, tenant_id=str(settings.owner_id), bundles=action_bundles,
            async_signal_collector=lambda _tid: onb_mod.collect_live_signals(apps, finance_desk, now=now),
            public_url=settings.public_url, now=now,
        )
        saas_control = saas_mod.SaaSControlPlane(
            unified_db,
            journal,
            mode=settings.mode,
            pooled_keys={
                "anthropic": settings.anthropic_api_key,
                "xai": settings.xai_api_key,
                "openai": settings.openai_api_key,
                "gemini": settings.gemini_api_key,
            },
            stripe_webhook_secret=settings.stripe_webhook_secret,
            now=now,
        )
        instructions += "\n\n" + bnd_mod.PROMPT

        if host:
            a2a_hub = a2a_mod.A2AHub(
                settings.data_dir / "a2a_ed25519.pem",
                journal,
                public_url=settings.public_url,
            )
            if getattr(getattr(shared, "door", None), "listening", False):
                me.closers.append(a2a_hub.attach(shared.door))
            instructions += "\n\n" + a2a_mod.PROMPT

        from .kernel import places as places_mod

        places_engine = places_mod.PlacesEngine(
            journal,
            google_maps_api_key=settings.google_maps_api_key,
        )
        me.closers.append(places_engine.close)

        if vc_on:
            from . import sourcing as sourcing_mod

            async def _sourcing_known_company(name: str, domain: str) -> bool:
                if attio is None:
                    return False
                from .attio_layout import parse
                from .attio_intake import _norm, _texts
                q = name or domain
                if not q:
                    return False
                found = parse(await attio._call(attio._b.call("search-records", {"object": "companies", "query": q, "limit": 5})))
                want_n = _norm(name)
                want_d = (domain or "").strip().lower()
                for hit in found.get("results") or found.get("records") or []:
                    if not isinstance(hit, dict):
                        continue
                    texts = _texts(hit.get("attributes") or hit)
                    if want_n and want_n in {_norm(t) for t in texts}:
                        return True
                    if want_d and any(want_d in str(t).lower() for t in texts):
                        return True
                return False

            sourcing_engine = sourcing_mod.StartupSourcingEngine(
                unified_db,
                str(settings.owner_id),
                journal,
                exa=getattr(shared, "exa", None),
                known_check=_sourcing_known_company if attio is not None else None,
                now=now,
                at=settings.sourcing_at,
                tz=settings.tz,
                default_limit=settings.sourcing_count,
                github_token=settings.github_token,
                knowledge=knowledge_graph,
                attio=attio,
                second_call=second_call,
                sources=settings.sourcing_sources,
                canvas_sink=(lambda title, html: web_app_box["web"].chat().canvas(title, html)) if (host and settings.web_token) else None,
            )
            me.closers.append(sourcing_engine.close)
            instructions += "\n\n" + sourcing_mod.PROMPT

        # Bind Lock 1 rules declaratively via the v2 Two-Lock Security Kernel (audited at startup).
        from .kernel.clarify import ClarifyBroker
        from .kernel.core_capabilities import build_sota_registry
        clarify_broker = ClarifyBroker()
        sota_registry = build_sota_registry(
            goals=goals, toolsmith=toolsmith, models=model_router, imagine=studio,
            phone=phone_concierge, finance=finance_desk, companion=companion_bridge,
            native_browser=native_browser, swarm=subagent_swarm, knowledge=knowledge_graph,
            canvas_sink=(lambda title, html: web_app_box["web"].chat().canvas(title, html)) if (host and settings.web_token) else None,
            bundles=action_bundles, anticipation=anticipation_engine, evolution=evolution_engine, a2a=a2a_hub,
            places=places_engine,
            sourcing=sourcing_engine,
            reflexion=reflexion_store,
            clarify_broker=clarify_broker,
            tainted_fn=lambda text: _after_reading(gate.taint, text),
        )
        # Wire bundle executor directly to registered capability handlers so approved bundles execute cleanly.
        reg_handlers = {spec.name: spec.handler for spec in sota_registry.all()}

        async def _exec_bundle_step(tname: str, targs: dict) -> tuple[bool, str]:
            fn = reg_handlers.get(tname)
            if fn is None:
                return False, f"Tool {tname!r} is not available in the bundle executor."
            out = await fn(targs)
            txt = "\n".join(str(c.get("text", "")) for c in (out.get("content") or []) if isinstance(c, dict))
            return (not bool(out.get("is_error"))), txt
        action_bundles._executor = _exec_bundle_step
        sota_registry.bind(gate, register_rules=True)
    elif group_firewall is not None:
        from .kernel.core_capabilities import build_sota_registry
        from .kernel.group_firewall import GROUP_FIREWALL_PROMPT

        fw_registry = build_sota_registry(group_firewall=(group_firewall, settings.owner_id))
        fw_registry.bind(gate, register_rules=True)
        instructions += "\n\n" + GROUP_FIREWALL_PROMPT

    def research_for(who: dict):
        # For an owner who has set a figure for a day, a research run is refused when what is left of the day cannot
        # cover it (web.py). With none set, what is left is without end and no run is refused.
        return Web(shared.exa, journal, gate.taint,
                   room=lambda: (late["c"].day_wall() if "c" in late else settings.daily_usd) - ledger.spent_today())

    def tools_for_a_conversation(who: dict):
        return make_tool_server(search, journal, memory, schedule, gate=gate, apps=apps, browser=browser, anyapp=anyapp, watches=watches,
                                on_watch=on_watch, attio=attio, services=services, history=history, checkins=checkins, leads=leads,
                                files=shelf, send_file=lambda entry: deliver(shelf, entry, files_go_to()), inbox=inbox_tools, code=code_tools,
                                peers=peer_tools, skills=skills, portfolio=portfolio, reviewer=reviewer,
                                manage=None if firm else (said.handler(run_command, journal, host, later=lambda text: late["c"].after_task.append(text)), said.schema(host)),
                                web=research_for(who) if getattr(shared, "exa", None) is not None else None,
                                batches=batches, owed=owed, drive=drive, pages_out=published, rules=rules,
                                goals=goals, toolsmith=toolsmith, models=model_router, imagine=studio,
                                phone=phone_concierge, finance=finance_desk, companion=companion_bridge,
                                native_browser=native_browser, swarm=subagent_swarm, knowledge=knowledge_graph,
                                canvas_sink=(lambda title, html: web_app_box["web"].chat().canvas(title, html)) if (host and settings.web_token) else None,
                                bundles=action_bundles, anticipation=anticipation_engine, evolution=evolution_engine, a2a=a2a_hub,
                                places=places_engine, sourcing=sourcing_engine, reflexion=reflexion_store,
                                clarify_broker=locals().get("clarify_broker"),
                                group_firewall=(group_firewall, settings.owner_id) if (firm and group_firewall is not None) else None,
                                include_round_maths=vc_on, include_vc_metrics=vc_on)

    shared_db = unified_db
    if getattr(settings, "runtime", "sdk") == "stateless" and shared_db is None:
        from .kernel.db import UnifiedDB
        shared_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now)
        me.closers.append(shared_db.close)

    def agent_for_a_conversation(**more):
        who: dict = {}
        if getattr(settings, "runtime", "sdk") == "stateless":
            from .kernel.runtime import StatelessAgentRunner
            who["agent"] = StatelessAgentRunner(
                settings, journal, tools_for_a_conversation(who), gate=gate,
                system_prompt=instructions, db=shared_db, tenant_id=str(settings.owner_id),
                saas=saas_control, tracing=tracing, reflexion=reflexion_store, **more,
            )
        else:
            who["agent"] = AgentRunner(settings, journal, tools_for_a_conversation(who), gate=gate, system_prompt=instructions, **more)
        return who["agent"]
    runner = agent_for_a_conversation(persist=True)
    # More agents with the same tools, the same instructions and the same gate, each for one job at a time in the background:
    # a deck sent by itself, a document read from a link, a filing approved from a question. They keep no conversation.
    workers = [agent_for_a_conversation() for _ in range(settings.background_jobs)]
    mark("runner")
    gate.taint.listeners.append(tracing.hide)      # what is read from mail, calendar and apps is kept out of the traces
    async def viewer_address() -> str:
        # The address given to a site that asks who is viewing: the one in the settings, or the connected mailbox's own.
        return settings.viewer_email or await apps.my_address()
    # A short PDF's pages are looked at in a run of their own, with no tools; only its notes reach the conversation.
    from .pages import make_counter
    pages = make_page_reader(settings, journal, empty_server(), model=settings.pages_model or None,
                             count=make_counter(settings.anthropic_api_key),      # counted first, free; see pages.py
                             room=lambda: min(settings.task_usd, conversation.day_wall() - ledger.spent_today())) if ocr is not None else None
    mark("pages")
    conversation = me.conversation = Conversation(settings, journal, ledger, runner, memory, now=now, schedule=schedule, gate=gate, apps=apps,
                                browser=browser, ocr=ocr, anyapp=anyapp, tracing=tracing, voice=voice, watches=watches, attio=attio, services=services,
                                pages=pages, links=Fetcher() if ocr is not None else None, history=history, decisions=decisions, worker=workers, checkins=checkins,
                                closer=make_closer(journal, second_call, settings.fast_model or "claude-haiku-5-5"), files=shelf, skills=skills,
                                clarify=locals().get("clarify_broker"),
                                deckview=DeckViewer(browser._b, apps.messages_for_code, viewer_address, journal, NO_LIMIT)
                                if vc_on and browser is not None and apps is not None else None)
    late["c"] = conversation
    conversation.can_raise_day = host
    conversation.computer = locals().get("machine")        # this person's own computer, if there is one: shown and wiped by their word
    # Reading notes, filed by code into the owner's website repository (opt-in `ODYSSEUS_PACKS=reading`).
    if reading_on and host and settings.reading_repo and settings.reading_token:
        from . import booknotes
        conversation.reading = booknotes.Desk(booknotes.Shelf(booknotes.GitHubFiles(settings.reading_repo, settings.reading_token, settings.reading_branch),
                                                              journal, state=settings.data_dir / "reading.json"), gate, journal)
        mark("reading")
    # After every exchange, a line of labels and measurements in this person's own journal (insight.py): what was asked for
    # and how it went, never the words. It is what the host's /insights counts.
    from .insight import make_labeller
    conversation.labeller = make_labeller(journal, second_call, settings.background_model)
    conversation._inbox = inbox
    conversation._portfolio = portfolio
    if board is not None:
        conversation.alone = lambda: not board.colleagues(settings.owner_id)
    conversation.own_chat = own_chat        # where work offered before a restart reports, once approved
    conversation.batches = batches
    conversation.owed = owed
    conversation.goals = goals
    conversation.onboarding = onboarding_concierge
    conversation.people_graph = people_graph
    conversation.reflexion = reflexion_store
    conversation.group_firewall = group_firewall_bridge
    conversation.rules = rules

    small_model = settings.fast_model or "claude-haiku-5-5"

    async def small_pick(system: str, text: str) -> tuple[str, float]:
        # One plain call to the small model for the reaction on a message (react.py): a few tokens back.
        from .agent import estimate_usd
        said, usage = await second_call(small_model, system, text, 200)
        return said, estimate_usd(small_model, usage)
    conversation.small = small_pick
    if inbox is not None:
        me.tasks.append(asyncio.create_task(inbox.run_forever()))
    mark("conversation")
    if apps is not None:
        apps.reader, apps.fetcher = conversation.reader, Fetcher()      # so that a file attached to an email is read as any file is

        async def small_reader(system: str, text: str) -> tuple[str, float]:
            # One plain call to the small model, with no tools: it reads one message and says what it found (apps.mail_each).
            from .agent import estimate_usd
            said, usage = await second_call(small_model, system, text, 6000)      # a long review names many people
            return said, estimate_usd(small_model, usage)
        apps.small = small_reader
        apps.keep = lambda data, name, mime, text, origin: conversation._keep(data, name, mime, len(data), "", text, source="mail", origin=origin)
    if attio is not None:
        attio.warm()        # read the workspace's layout now, so the first question about the firm does not wait for it

    if host and settings.web_token and getattr(getattr(shared, "door", None), "listening", False):
        from .channels.web_app import WebAppChannel
        def _google_conn() -> dict[str, Any]:
            if direct_google is not None and direct_google.is_connected():
                return {"name": "Gmail & Calendar", "connected": True, "detail": "Google Native"}
            if apps is not None:
                try:
                    if any(apps._b.connected().values()):
                        return {"name": "Gmail & Calendar", "connected": True, "detail": "Composio"}
                except Exception:
                    pass
            return {"name": "Gmail & Calendar", "connected": False, "detail": "Not connected yet"}

        web_app = web_app_box["web"] = WebAppChannel(
            settings.web_token,
            settings.owner_id,
            conversation,
            journal,
            openai_api_key=settings.openai_api_key,
            xai_api_key=settings.xai_api_key,
            onboarding=onboarding_concierge,
            saas=saas_control,
            bundles=action_bundles,
            goals=goals,
            sourcing=sourcing_engine,
            public_url=settings.public_url,
            connections_provider=lambda: [
                {"name": "Telegram", "connected": True, "detail": "Primary chat channel"},
                _google_conn(),
                {"name": "Built-in browser", "connected": native_browser is not None, "detail": "Persistent browser + takeover"},
                {"name": "Phone Concierge", "connected": bool(phone_concierge and phone_concierge.offered), "detail": "Voice calls"},
                {"name": "Cards & bank data", "connected": bool(finance_desk and finance_desk.offered), "detail": f"Max cap ${settings.max_card_usd:.0f}"},
                {"name": "Local Companion", "connected": bool(companion_bridge and companion_bridge.offered), "detail": f"{len(getattr(companion_bridge, '_devices', {}))} device(s) paired"},
                {"name": "Federated A2A", "connected": a2a_hub is not None, "detail": "Ed25519 /.well-known/agent.json"},
                {"name": "Web Voice & Vision", "connected": True, "detail": "Live Speech + Screen Share"},
            ],
            status_provider=lambda: {
                "runtime": settings.runtime,
                "mode": settings.mode,
                "model": settings.model,
                "spent_usd": round(ledger.spent_today(), 4),
                "open_goals": len(goals.list(include_closed=False)) if goals is not None else 0,
                "devices": len(getattr(companion_bridge, "_devices", {})) if companion_bridge is not None else 0,
                "sourcing_enabled": sourcing_engine is not None,
            },
        )
        me.closers.append(web_app.attach(shared.door))

    # Optional: WhatsApp as a second channel. It needs a door (a port Meta can reach), which Telegram does not.
    whatsapp = None
    if host and settings.whatsapp_token and settings.whatsapp_phone_id and settings.whatsapp_app_secret and settings.owner_whatsapp:
        http, close_http = make_http(settings.whatsapp_token)
        whatsapp = WhatsApp(conversation, journal, http, phone_id=settings.whatsapp_phone_id, owner_number=settings.owner_whatsapp,
                            app_secret=settings.whatsapp_app_secret, verify_token=settings.whatsapp_verify_token, owner_id=settings.owner_id,
                            ids_file=settings.data_dir / "whatsapp.json", groups=lambda: getattr(shared, "groups", None),
                            people=lambda: getattr(shared, "house", None))
        whatsapp.template, whatsapp.template_lang = settings.wa_template, settings.wa_template_lang
    # Reminders and routines go to one place: Telegram, unless the owner chose WhatsApp and it is set up. A person who
    # joined on WhatsApp is reached there, since they have nowhere else.
    telegram = own_chat if on_wa else TelegramChat(bot, settings.owner_id)
    # Optional: WhatsApp by a second route, through Vobiz and a number rented from it (vobiz.py). It cannot send
    # buttons, so its approval questions are asked and answered in words (typed.py).
    vobiz = None
    if host and vobiz_on(settings):
        from .vobiz import Vobiz
        from .vobiz import attach as attach_vobiz
        from .vobiz import make_http as vobiz_http
        via, close_via = vobiz_http(settings.vobiz_auth_id, settings.vobiz_auth_token)
        vobiz = Vobiz(conversation, journal, via, auth_id=settings.vobiz_auth_id, channel_id=settings.vobiz_channel_id,
                      number=settings.vobiz_number, owner_number=settings.owner_whatsapp, secret=settings.vobiz_secret,
                      owner_id=settings.owner_id, ids_file=settings.data_dir / "whatsapp.json",
                      people=lambda: getattr(shared, "house", None))
        vobiz.template, vobiz.template_lang = settings.wa_template, settings.wa_template_lang
        me.closers += [attach_vobiz(vobiz, shared.door), close_via]
    by_whatsapp = whatsapp or vobiz         # the direct route if it is set up, else the one through Vobiz
    if host:
        # The WhatsApp number invited people join on and are answered on: the route that knows its own number. With
        # both routes set up, the direct one came first and knows no number, so an invitation asked for on WhatsApp was
        # answered "there is no WhatsApp number here" while one was in use.
        shared.wa = line_with_a_number(vobiz, whatsapp) or by_whatsapp
    on_whatsapp = by_whatsapp is not None and settings.notify_on == "whatsapp"
    notify = me.notify = by_whatsapp.chat() if on_whatsapp else telegram
    outage_alerter = OutageAlerter(notify.send, journal)
    # Optional: iMessage as a third channel, through Linq (linq.py). It only answers: reminders stay where they are.
    # A question it cannot put as a poll is asked and answered in words (typed.py).
    imessage = None
    if host and imessage_on(settings):
        linq_http, close_linq = make_http(settings.linq_token)
        linq_fetch, close_fetch = make_fetch()
        imessage = Linq(conversation, journal, linq_http, number=settings.linq_number, owner_number=settings.owner_imessage,
                        secret=settings.linq_secret, owner_id=settings.owner_id, state_file=settings.data_dir / "linq.json",
                        fetch=linq_fetch)
        me.closers += [attach_linq(imessage, shared.door), close_linq, close_fetch]

    # Routines run on their own agent, which can only read. In a private chat the chat id is the user's id.
    reads_too = (("pipeline_review",) if reviewer is not None else ()) + (("portfolio_show",) if portfolio is not None else ())
    # The owner's own sheets, documents and files, to read and never to change (anyapp.Unattended). Each agent has its own
    # count of reads.
    routine_files = anyapp.unattended() if anyapp is not None else None
    # A routine's lookup that carries details from the accounts is refused, unless the same judge says the routine's own
    # instructions asked for it (gate.RoutineAuthority). Only this agent has it: the brief before a meeting and every
    # other unattended run carry no instructions of the owner's, and are refused as before. With the judge off, so is this.
    from .gate import RoutineAuthority
    vouch = RoutineAuthority(journal, judge)
    run_routine = make_routine_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True, apps=apps, attio=attio,
                                                                           services=services, portfolio=portfolio, reviewer=reviewer,
                                                                           own_files=routine_files, vouch=vouch, browser=browser),
                                      memory, now, with_apps=apps is not None, services=services, attio=attio, extra_tools=reads_too,
                                      own_files=routine_files, vouch=vouch, browser=browser, db=shared_db, tracing=tracing,
                                      on_outage=outage_alerter.notify)
    scheduler = Scheduler(schedule, notify, journal, ledger, settings.daily_usd,
                          run_routine, now=now, on_delivered=conversation.record_delivery,
                          fallback=telegram if on_whatsapp else None, history_file=settings.data_dir / "routine_history.json",     # WhatsApp refuses messages outside its 24-hour window
                          append=batch_rows)      # for a routine the owner allowed to add rows to one spreadsheet (schedule.py)

    # A brief before each meeting with someone outside the firm (brief.py). It is written by the main model on a
    # read-only agent of its own, so that it never waits behind a routine and is worth reading.
    briefer = brief_runner = None
    if apps is not None and settings.meeting_briefs:
        from .brief import SUGGEST_AGAIN_DAYS, Briefer
        from .search import make_search_handler
        brief_files = anyapp.unattended() if anyapp is not None else None
        brief_runner = make_routine_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True, apps=apps, attio=attio,
                                                                                services=services, own_files=brief_files),
                                           memory, now, with_apps=True, services=services, attio=attio, model=settings.model,
                                           program_tasks=True, own_files=brief_files, db=shared_db, tracing=tracing,
                                           on_outage=outage_alerter.notify)
        briefer = Briefer(apps.events_between, brief_runner, notify.send, journal, ledger, settings.daily_usd, now=now,
                          state_file=settings.data_dir / "briefed.json", search=make_search_handler(search, journal), taint=gate.taint,
                          on_delivered=conversation.record_delivery,
                          suggest=(lambda name, company: leads.find(name, company, reuse_days=SUGGEST_AGAIN_DAYS)) if leads is not None else None,
                          zone=__import__("zoneinfo").ZoneInfo(settings.tz) if settings.tz else None)

    mark("jobs")
    watcher = triage = None
    if watches is not None:
        # Its own read-only agent, so that a check of an incoming email never waits behind a routine or the conversation.
        triage = make_triage_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True, apps=apps, mail_only=True), now, db=shared_db, tracing=tracing, on_outage=outage_alerter.notify)
        # Mail that needs the owner soon, noticed without a watch (urgent.py): one more fixed question in the same check.
        # What it keeps for later goes into the evening's message (owed.py).
        from .urgent import Urgent
        urgent = Urgent(settings.data_dir / "urgent.json", journal, now, settings.urgent_per_day, settings.urgent_within_days,
                        my_address=apps.my_address) if apps is not None else None
        if urgent is not None and urgent.on:
            owed.extra = urgent.evening
        trigger_backend: Any
        if direct_google is not None:
            from .kernel.google_direct import DirectGoogleTriggers
            trigger_backend = DirectGoogleTriggers(direct_google, journal)
        else:
            trigger_backend = ComposioTriggers(settings.composio_api_key, f"odysseus-{settings.owner_id}")
        watcher = box["watcher"] = Watcher(watches, trigger_backend, triage, notify,
                                           journal, ledger, settings.daily_usd, now=now, on_delivered=conversation.record_delivery,
                                           on_read=lambda text: gate.taint.add(text, source=None), urgent=urgent,
                                           on_event_hook=(lambda about, text, sender: goals.notify_event(about, text, sender=sender)) if goals is not None else None)
        # While anything is being watched, keep the stream of events open: try again every minute if it cannot be
        # opened, and tell the owner if it stays closed.
        me.tasks.append(asyncio.create_task(watcher.keep_listening(asyncio.get_running_loop())))

    interrupted = unfinished(journal)      # read before this run of the program writes anything
    journal_before = journal.read()[-400:]  # and the last stretch of it, to see what the interrupted task had done
    mark("built")
    # Connect the agent loops now, so the first message, and the first job in the background, are not slow.
    if host:
        await asyncio.gather(runner.start(), *(w.start() for w in workers))
    mark("loop")
    from . import resume
    again = resume.message(settings.data_dir / "in_flight.json", journal_before, time.time()) if interrupted is not None and interrupted.get("preview") is not None else None
    resume.done(settings.data_dir / "in_flight.json")       # whatever is decided, the file has served
    if again is not None:
        # The program was stopped in the middle of a message that had changed nothing yet. It is picked up again, in
        # the chat it came from, and the owner is told so in one line. Before this, they were told to send it again.
        back = {"vobiz": vobiz, "whatsapp": whatsapp, "imessage": imessage}.get(again["via"])
        chat_back = back.chat() if back is not None and host else own_chat
        journal.write("resumed", via=again["via"], age_s=round(time.time() - again["at"]))
        conversation.picked_up = again["text"]

        async def pick_up() -> None:
            try:
                await chat_back.send(resume.NOTICE)
                await conversation.handle(settings.owner_id, again["text"], chat_back)
            except Exception as e:
                journal.write("error", where="restart.resume", error=type(e).__name__)
        me.tasks.append(asyncio.create_task(pick_up()))
    elif interrupted is not None:
        # A task was running when the program last stopped. Say so: before this, it vanished without a word.
        try:
            await notify.send(restart_notice(interrupted, runner.resumed))
        except Exception as e:
            journal.write("error", where="restart.notice", error=type(e).__name__)
    elif runner.lost_session:
        # Nothing was interrupted, but the saved conversation could not be picked up. That was silent before.
        try:
            await notify.send(LOST_CONVERSATION)
        except Exception as e:
            journal.write("error", where="restart.notice", error=type(e).__name__)
    journal.write("start", model=settings.model, background_model=settings.background_model, apps=apps is not None, browser=browser is not None,
                  files=ocr is not None, voice=voice is not None, watches=watches is not None, briefs=briefer is not None, tracing=tracing.on, whatsapp=whatsapp is not None, vobiz=vobiz is not None, imessage=imessage is not None, host=host, boot=marks or {})
    if whatsapp is not None:
        me.closers += [attach(whatsapp, shared.door), close_http]
    me.tasks.append(asyncio.create_task(scheduler.run_forever()))
    if goals is not None:
        me.tasks.append(asyncio.create_task(goals.run_forever()))
    if apps is not None:
        # Two events that overlap, and an event somebody else put on the calendar, found by code and said in the same
        # evening message (catches.py). Nothing is read when the calendar is not connected.
        from .catches import CalendarCatches
        owed.sections.append(CalendarCatches(settings.data_dir / "catches.json", journal, apps.events_between, now, apps.my_address).section)
    if re.fullmatch(r"\d\d:\d\d", settings.open_loops_at):
        me.tasks.append(asyncio.create_task(owed.run_forever(settings.open_loops_at)))
    batches.resume_all()                # a long job that was running when the program stopped carries on from where it was
    me.closers.append(batches.close)
    if connector is not None:
        # A sign-in that has expired is told of once, before a task fails on it (lapsed.py). No model is called.
        from .lapsed import Lapsed
        me.tasks.append(asyncio.create_task(Lapsed(connector.expired, connector.accounts, settings.data_dir / "lapsed.json", journal,
                                                   own_chat.send).run_forever()))
    if not firm:
        from .kernel.morning import MorningBriefEngine
        morning_brief = MorningBriefEngine(
            apps,
            finance_desk,
            goals,
            owed,
            journal,
            now=now,
            at=settings.morning_brief_at,
            tz=settings.tz,
            people_graph=people_graph,
        )
        conversation.morning = morning_brief
        if re.fullmatch(r"\d\d:\d\d", settings.morning_brief_at):
            me.tasks.append(asyncio.create_task(morning_brief.run_forever(own_chat)))
        from .kernel.proactive import ProactiveDaemon
        proactive_daemon = ProactiveDaemon(
            unified_db,
            str(settings.owner_id),
            anticipation_engine,
            journal,
            apps=apps,
            finance=finance_desk,
            goals=goals,
            owed=owed,
            bundles=action_bundles,
            people_graph=people_graph,
            second_call=second_call,
            triage_model=settings.fast_model or settings.background_model,
            interval_s=settings.proactive_interval_s or 900,
            tz=settings.tz,
            now=now,
            on_delivered=conversation.record_delivery,
        )
        conversation.proactive = proactive_daemon
        if settings.proactive_interval_s > 0:
            me.tasks.append(asyncio.create_task(proactive_daemon.run_forever(own_chat)))
    if sourcing_engine is not None:
        conversation.sourcing = sourcing_engine
        if re.fullmatch(r"\d\d:\d\d", settings.sourcing_at):
            me.tasks.append(asyncio.create_task(sourcing_engine.run_forever(own_chat)))
    if briefer is not None:
        me.tasks.append(asyncio.create_task(briefer.run_forever()))
    # Each morning: three of the owner's own past notes from their site (opt-in `ODYSSEUS_PACKS=reading`).
    if reading_on and host and settings.reading_repo and settings.reading_token and re.fullmatch(r"\d\d:\d\d", settings.review_at):
        from .booknotes import GitHubFiles
        from .resurface import Review
        review = Review(GitHubFiles(settings.reading_repo, settings.reading_token, settings.reading_branch), telegram.send_html, journal,
                        state_file=settings.data_dir / "review.json", at=settings.review_at, studio=settings.reading_studio,
                        on_delivered=conversation.record_delivery)
        me.tasks.append(asyncio.create_task(review.run_forever()))
    # Opt-in VC pack background loops (`ODYSSEUS_PACKS=vc`): passwatch, checkins, capture, pipeline, portfolio updates.
    watch_runner = None
    if vc_on and decisions is not None:
        watch_runner = make_routine_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True, include_round_maths=False), memory, now, program_tasks=True, db=shared_db, tracing=tracing, on_outage=outage_alerter.notify)
        passwatch = PassWatch(decisions, watch_runner, notify.send, journal, ledger, settings.daily_usd, now=now,
                              state_file=settings.data_dir / "passwatch.json", on_delivered=conversation.record_delivery)
        me.tasks.append(asyncio.create_task(passwatch.run_forever()))
    if vc_on and checkins is not None and re.fullmatch(r"\d\d:\d\d", settings.checkins_at):
        async def note_on_person(item: dict, text: str) -> bool:
            if attio is None or not item.get("email"):
                return False
            rid = (await attio.intake._existing("people", {"email_addresses": [item["email"]]}))[0]
            if rid is None:
                return False
            await attio._call(attio._b.call("create-note", {"parent_object": "people", "parent_record_id": rid,
                                                           "title": f"Check-in, {now().strftime('%d %b %Y')}", "content": text}))
            return True
        async def people_to_ask_about(item: dict) -> list:
            company = item["email"].rsplit("@", 1)[-1] if item.get("email") else ""
            from .brief import PUBLIC_MAIL
            return await leads.find(item["name"], "" if company in PUBLIC_MAIL else company, item.get("suggested") or [])
        me.tasks.append(asyncio.create_task(CheckinLoop(checkins, telegram, journal, now=now, at=settings.checkins_at,
                                                   suggest=people_to_ask_about if leads is not None else None,
                                                   send_mail=apps.send_for_code if apps is not None else None,
                                                   messages=apps.messages_for_code if apps is not None else None, note=note_on_person,
                                                   on_delivered=conversation.record_delivery).run_forever()))
    if vc_on and apps is not None and attio is not None and re.fullmatch(r"\d\d:\d\d", settings.capture_at):
        async def in_database(email: str) -> bool:
            return (await attio.intake._existing("people", {"email_addresses": [email]}))[0] is not None

        async def propose(question: str, prompt: str) -> None:
            await conversation.offer_task(notify, question, prompt, CAPTURE_MATERIAL)
        from zoneinfo import ZoneInfo
        capture = Capture(apps.events_between, apps.messages_for_code, apps.my_address, in_database, propose, journal, now=now,
                          state_file=settings.data_dir / "captured.json", at=settings.capture_at, zone=ZoneInfo(settings.tz) if settings.tz else None)
        me.tasks.append(asyncio.create_task(capture.run_forever()))
    if vc_on and reviewer is not None and settings.pipeline_review_at != "off":
        me.tasks.append(asyncio.create_task(reviewer.run_forever(notify.send, conversation.record_delivery)))
    if vc_on and portfolio is not None and apps is not None and re.fullmatch(r"\d\d:\d\d", settings.updates_at):
        from zoneinfo import ZoneInfo
        from .portfolio import MATERIAL as UPDATE_MATERIAL
        from .portfolio import UpdateLoop, portfolio_domains

        async def company_domains() -> set:
            return await portfolio_domains(attio) if attio is not None else set()
        updates = UpdateLoop(portfolio, apps.messages_for_code, company_domains,
                             lambda prompt: conversation.handle(settings.owner_id, prompt, own_chat, material=UPDATE_MATERIAL, background=True),
                             journal, now=now, state_file=settings.data_dir / "updates.json", at=settings.updates_at,
                             zone=ZoneInfo(settings.tz) if settings.tz else None)
        me.tasks.append(asyncio.create_task(updates.run_forever()))
    # Connecting a service from the chat (connect.py).
    conversation._connector = Connector(settings.data_dir, journal, also=(("Attio",) if vc_on else ()), restart=lambda: shared.rebuild(settings.owner_id),
                                        remote=not host, public_url=settings.public_url if shared.door.listening else "", door=shared.door)
    if brief_runner is not None:
        me.closers.append(brief_runner.runner.close)
    if leads_runner is not None:
        me.closers.append(leads_runner.runner.close)
    if watch_runner is not None:
        me.closers.append(watch_runner.runner.close)
    me.closers += [runner.close, *(w.close for w in workers), run_routine.runner.close]
    me.gate = gate
    me.agents = [runner, *workers, run_routine.runner, *(r.runner for r in item_readers),
                 *(r.runner for r in (watch_runner, brief_runner, leads_runner, triage, drafter) if r is not None)]
    # All of this is for an owner who has set a figure for a day (config.py); with none set, nothing is held to anything.
    # Every agent this person has, attended or not, is held to the day's budget while it works and is counted by the
    # others while it runs: a routine, a brief or a draft for a colleague can no longer take the day past its limit.
    # What a day is expected to cost is a wall for unattended work and a mark for the owner's own requests, which may
    # go on to several times it (conversation.day_wall): a long job the owner asked for is not refused at the mark.
    for agent in me.agents:
        agent.within(ledger, conversation.day_wall if agent is runner or agent in workers else settings.daily_usd)
    if watcher is not None:
        me.closers += [watcher.stop, triage.runner.close]
    return me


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
                               settings.companion_token, settings.web_token, settings.github_token),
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
    try:
        # Populate Telegram's slash command menu and start long polling.
        from .telegram import register_commands
        await register_commands(bot)
        await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query", "stopped_message_generation"])
    finally:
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
    sys.exit(asyncio.run(main()))
