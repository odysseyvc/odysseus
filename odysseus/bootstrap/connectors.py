"""Connector, backend, security-gate, and core capability-tool assembly for one Assistant."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from ..agent import conversation_prompt
from ..anyapp import AnyApp
from ..apps import Apps, ComposioBackend
from ..attio import Attio, FileTokens, McpBackend
from ..browser import Browser, BrowserUseBackend
from ..checkins import Checkins
from ..config import Settings, limited
from ..decisions import Decisions
from ..files import Shelf, deliver
from ..history import History
from ..journal import Journal, Ledger
from ..links import Fetcher
from ..mailbox import AgentMail, Mailbox
from ..mailbox import MATERIAL as INBOX_MATERIAL
from ..mcpapp import connected as connected_services
from ..memory import MemoryStore
from ..ocr import LocalFirstOcr, MistralOcr, ReductoOcr
from ..packs.reading import reading_enabled
from ..packs.vc import vc_enabled
from ..review import OUTGOING, make_escalator, make_judge, make_second_reader
from ..routines import make_routine_runner
from ..schedule import ScheduleStore
from ..telegram import TelegramChat
from ..tools import _after_reading, make_gate, make_tool_server
from ..voice import FastVoiceSTT, MistralVoice
from ..watch import WatchStore


@dataclass
class ConnectorsBundle:
    ledger: Ledger
    memory: MemoryStore
    history: History
    unified_db: Any
    connector: Any
    direct_google: Any
    app_backend: Any
    apps: Apps | None
    anyapp: AnyApp | None
    attio: Attio | None
    services: list[Any]
    browser: Browser | None
    ocr: Any
    voice: Any
    watches: WatchStore | None
    watch_box: dict[str, Any]
    on_watch: Any
    rules: Any
    judge: Any
    gate: Any
    decisions: Decisions | None
    checkins: Checkins | None
    skills: Any
    portfolio: Any
    shelf: Shelf
    on_wa: str
    own_chat: Any
    late: dict[str, Any]
    files_go_to: Any
    inbox: Any
    inbox_tools: Any
    leads: Any
    leads_runner: Any
    machine: Any
    code_runner: Any
    code_tools: Any
    peer_tools: Any
    drafter: Any
    reviewer: Any
    batches: Any
    batch_rows: Any
    item_readers: list[Any]
    drive: Any
    published: Any
    owed: Any
    schedule: ScheduleStore
    instructions: str
    vc_on: bool
    reading_on: bool
    api_health: Any = None
    pack_bundles: tuple[Any, ...] = field(default_factory=tuple)


async def build_connectors(
    me: Any,
    settings: Settings,
    shared: Any,
    host: bool,
    firm: bool,
    journal: Journal,
    now: Any,
    mark: Any,
    run_command: Any,
) -> ConnectorsBundle:
    bot, tracing, second_call, search = shared.bot, shared.tracing, shared.second_call, shared.search
    schedule = ScheduleStore(settings.data_dir / "schedule.db", now=now)
    ledger = me.ledger = Ledger(journal, tz=settings.tz)
    memory = MemoryStore(settings.data_dir / "memory", now=now)

    unified_db = getattr(shared, "db", None)
    dense_embed = None
    if getattr(settings, "openai_api_key", "") or getattr(settings, "gemini_api_key", ""):
        from ..kernel.embeddings import DenseEmbedder
        dense_embed = DenseEmbedder(
            openai_api_key=getattr(settings, "openai_api_key", ""),
            gemini_api_key=getattr(settings, "gemini_api_key", ""),
        ).embed_sync
        if unified_db is not None and getattr(getattr(unified_db, "_embed", None), "__name__", "") == "semantic_hash_embed":
            unified_db._embed = dense_embed
    connector = (
        ComposioBackend(settings.composio_api_key, f"odysseus-{settings.owner_id}")
        if settings.composio_api_key else None
    )
    if connector is not None:
        connector.note = lambda slug, ended, log: journal.write("connector", action=slug[:80], ended=ended[:20], log=log[:60])
    direct_google = None
    app_backend: Any = connector
    if settings.google_client_id and settings.google_client_secret and not firm:
        from ..kernel.db import UnifiedDB
        from ..kernel.google_direct import DirectGoogleBackend, HybridAppBackend

        if unified_db is None:
            unified_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now, embedder=dense_embed)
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

    if host and getattr(getattr(shared, "door", None), "listening", False):
        from ..public_pages import attach_public_pages
        me.closers.append(attach_public_pages(shared.door, public_url=settings.public_url))

    if unified_db is None and (not firm or getattr(settings, "runtime", "sdk") == "stateless"):
        from ..kernel.db import UnifiedDB
        unified_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now, embedder=dense_embed)
        me.closers.append(unified_db.close)

    apps = me.apps = Apps(app_backend, journal, now, settings.tz, state_file=settings.data_dir / "mail_index.json") if app_backend is not None else None
    from ..used import Used
    anyapp = AnyApp(app_backend, journal, used=Used(settings.data_dir / "used.json", now=now)) if app_backend is not None else None

    vc_on = vc_enabled(settings)
    reading_on = reading_enabled(settings)

    attio = None
    if vc_on or settings.attio_file is not None or settings.attio_api_key:
        from ..attio_rest import DirectRestAttioBackend, HybridAttioBackend

        attio_tokens = FileTokens(settings.attio_file or settings.data_dir / "attio.json")
        if attio_tokens.signed_in() or settings.attio_api_key:
            rest_attio = DirectRestAttioBackend(tokens=attio_tokens, api_key=settings.attio_api_key)
            mcp_attio = McpBackend(attio_tokens) if attio_tokens.signed_in() else None
            attio = Attio(HybridAttioBackend(rest_attio, mcp=mcp_attio), journal)
    services = connected_services(settings.data_dir, journal)
    mark("services")

    browser = (
        Browser(
            BrowserUseBackend(settings.browser_use_api_key, settings.data_dir / "browser.json", proxy_country=settings.browser_proxy_country),
            journal, settings.task_usd, sites_file=settings.data_dir / "browser_sites.json", site_acts=settings.browser_site_acts,
        )
        if settings.browser_use_api_key else None
    )
    mistral_ocr = MistralOcr(settings.mistral_api_key) if settings.mistral_api_key else None
    cloud_ocr = ReductoOcr(settings.reducto_api_key, fallback=mistral_ocr) if settings.reducto_api_key else mistral_ocr
    ocr = LocalFirstOcr(cloud_ocr) if settings.local_ocr else cloud_ocr
    mistral_voice = MistralVoice(settings.mistral_api_key, settings.voice_model) if settings.mistral_api_key else None
    if settings.deepgram_api_key or settings.groq_api_key:
        voice = FastVoiceSTT(
            deepgram_api_key=settings.deepgram_api_key,
            groq_api_key=settings.groq_api_key,
            fallback=mistral_voice,
        )
        me.closers.append(voice.close)
    else:
        voice = mistral_voice
    watches = WatchStore(settings.data_dir / "watches.db", now=now) if (direct_google is not None or connector is not None) else None
    watch_box: dict[str, Any] = {}

    async def on_watch():
        await asyncio.to_thread(watch_box["watcher"].activate)
        await asyncio.to_thread(watch_box["watcher"].start, asyncio.get_running_loop())

    from ..rules import Rules
    rules = Rules(settings.data_dir / "rules.json", journal) if settings.authority else None
    judge_model = settings.judge_model or settings.fast_model or settings.model
    judge = make_judge(journal, second_call, judge_model) if settings.authority else None
    has_e2b_internet = bool(settings.e2b_api_key and settings.sandbox_mode != "docker" and settings.computer and settings.computer_internet)
    gate = make_gate(
        journal, now, with_apps=apps is not None, browser=browser, rules=rules,
        authority=judge,
        browser_ask_signed_in=settings.browser_ask_signed_in, anyapp=anyapp, apps=apps, with_watches=watches is not None,
        taint_file=settings.data_dir / "taint.bin", attio=attio, services=services,
        auto_small=not settings.ask_every_change,
        sandbox_internet=has_e2b_internet,
        sandbox_offline=has_e2b_internet,
        escalate=None if settings.review_model.lower() == "off" else make_escalator(journal, second_call, settings.review_model or settings.background_model),
        deferred_file=settings.data_dir / "deferred_approvals.json",
    )
    history = History(settings.data_dir / "history.jsonl", zone=__import__("zoneinfo").ZoneInfo(settings.tz) if settings.tz else None)
    decisions = Decisions(settings.data_dir / "decisions.jsonl") if vc_on else None
    checkins = Checkins(settings.data_dir / "checkins.json", today=lambda: now().date()) if vc_on else None

    from ..skills import CONCIERGE_PLAYBOOKS, PLAYBOOKS, SkillStore
    skills = SkillStore(
        settings.data_dir / "skills",
        now=now,
        builtin=(CONCIERGE_PLAYBOOKS if not firm else None),
        extra_builtins=(PLAYBOOKS,) if vc_on else (),
    )
    portfolio = None
    if vc_on:
        from ..portfolio import Portfolio
        portfolio = Portfolio(settings.data_dir / "portfolio.json", today=lambda: now().date())

    shelf = Shelf(settings.data_dir / "files", now=now)
    from ..people import wa_number
    on_wa = wa_number(settings.owner_id) if getattr(shared, "wa", None) is not None else ""
    own_chat = shared.wa.chat(on_wa) if on_wa else TelegramChat(bot, settings.owner_id)

    api_health = getattr(shared, "api_health", None)
    if api_health is None and host:
        from ..kernel.api_health import ApiHealthMonitor

        async def _health_send(text: str) -> None:
            target = getattr(me, "notify", None) or own_chat
            await target.send(text)

        api_health = ApiHealthMonitor(
            settings.data_dir / "api_health.json",
            journal,
            _health_send,
            fallback_send=TelegramChat(bot, settings.owner_id).send,
        )
        shared.api_health = api_health
    if api_health is not None:
        if hasattr(second_call, "api_health"):
            second_call.api_health = api_health
        if browser is not None:
            browser.api_health = api_health
        if cloud_ocr is not None:
            cloud_ocr.api_health = api_health
        if mistral_ocr is not None:
            mistral_ocr.api_health = api_health
        if mistral_voice is not None:
            mistral_voice.api_health = api_health
        if voice is not None:
            voice.api_health = api_health
        for svc in services:
            svc.api_health = api_health

    from ..lapsed import Direct
    sign_ins = Direct(settings.data_dir / "lapsed_direct.json", journal, own_chat.send)
    for reached in (attio, *services):
        if reached is not None:
            reached.sign_ins = sign_ins

    late: dict[str, Any] = {}

    def files_go_to() -> Any:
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

        inbox = Mailbox(
            AgentMail(settings.agentmail_api_key), settings.data_dir / "mailbox.json", journal, own_addresses,
            run=lambda prompt: late["c"].handle(settings.owner_id, prompt, own_chat, material=INBOX_MATERIAL, background=True),
            offer=lambda question, prompt: late["c"].offer_task(own_chat, question, prompt, INBOX_MATERIAL),
            tell=own_chat.send, label=f"odysseus-{settings.owner_id}",
        )

    if apps is not None and settings.review_model.lower() != "off":
        gate.set_second_reader(make_second_reader(journal, second_call, settings.review_model or settings.background_model, gate.taint), OUTGOING)
    mark("gate")

    instructions = (
        conversation_prompt(
            apps is not None, browser is not None, settings.browser_ask_signed_in,
            with_files=ocr is not None, with_anyapp=anyapp is not None,
            with_watches=watches is not None, with_attio=attio is not None,
            with_vc=vc_on,
        )
        + "".join(s.prompt() for s in services)
    )

    leads = leads_runner = None
    if vc_on and settings.suggest_people:
        from ..leads import Leads

        async def already_known(name: str) -> bool:
            if attio is None:
                return False
            from ..attio_layout import parse
            from ..attio_intake import _norm, _texts
            found = parse(await attio._call(attio._b.call("search-records", {"object": "people", "query": name, "limit": 5})))
            return any(isinstance(hit, dict) and _norm(name) in {_norm(t) for t in _texts(hit.get("attributes") or hit)}
                       for hit in found.get("results") or found.get("records") or [])

        leads_runner = make_routine_runner(
            settings, journal, make_tool_server(search, journal, memory, read_only=True), memory, now,
            program_tasks=True, model=settings.model, db=unified_db, tracing=tracing,
        )
        leads = Leads(leads_runner, journal, ledger, settings.daily_usd, known=already_known, state_file=settings.data_dir / "leads.json")

    if inbox is not None:
        inbox_tools = inbox.handlers(
            lambda: late["c"].reader, Fetcher(), gate.taint,
            lambda data, name, mime, text, origin: late["c"]._keep(data, name, mime, len(data), "", text, source="mail", origin=origin),
        )

    code_tools = code_runner = machine = offline_machine = None
    from ..kernel.local_sandbox import LocalDockerSandbox
    use_docker = settings.sandbox_mode == "docker" or (
        settings.sandbox_mode == "auto" and not settings.e2b_api_key and LocalDockerSandbox.is_available()
    )
    if use_docker and LocalDockerSandbox.is_available():
        machine = LocalDockerSandbox(image=settings.docker_sandbox_image)
    elif settings.e2b_api_key and settings.sandbox_mode != "docker":
        from ..sandbox import Computer, E2B
        if settings.computer:
            machine = Computer(
                settings.e2b_api_key, settings.sandbox_template,
                state_file=settings.data_dir / "computer.json",
                owner=str(settings.owner_id), internet=settings.computer_internet,
            )
            if settings.computer_internet:
                offline_machine = E2B(
                    settings.e2b_api_key, settings.sandbox_template,
                    state_file=settings.data_dir / "offline_sandbox.json",
                    owner=str(settings.owner_id),
                )
                me.closers.append(offline_machine.close)
        else:
            machine = E2B(
                settings.e2b_api_key, settings.sandbox_template,
                state_file=settings.data_dir / "offline_sandbox.json",
                owner=str(settings.owner_id),
            )
        me.closers.append(machine.close)

    if machine is not None:
        from ..sandbox import CodeRunner
        code_runner = CodeRunner(
            machine, journal, ledger, lambda: late["c"].day_wall() if "c" in late else settings.daily_usd,
            gate.taint, offline_backend=offline_machine, api_health=api_health,
        )

        def look_in_on(job_id: str, minutes: int) -> None:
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
                    await late["c"].handle(
                        settings.owner_id,
                        f"[From the program, not the owner: the job you started in the background (id {job_id}) is now {state}. "
                        f"The end of what it printed follows. Tell the owner what came of it, and send any file they are owed.]\n\n{tail[-4000:]}",
                        own_chat, material="the output of a job on your computer", background=True,
                    )
                except Exception as e:
                    journal.write("error", where="job.report", error=type(e).__name__)

            me.tasks.append(asyncio.create_task(watch()))

        code_runner.on_job = look_in_on if getattr(machine, "lasting", False) else None
        if settings.review_model.lower() != "off":
            from ..pagecheck import make_page_checker
            code_runner.checker = make_page_checker(journal, settings.anthropic_api_key, settings.pages_check_model or settings.background_model)
            code_runner.request = lambda: gate.request
        code_tools = code_runner.handlers(shelf, lambda entry: deliver(shelf, entry, files_go_to()))

    peer_tools = drafter = None
    board = getattr(shared, "board", None)
    if board is not None:
        from ..gate import ASK as _ASK
        from ..peers import COLLEAGUE_FILE, Desk, Trust, describe_file
        from ..peers import MATERIAL as PEER_MATERIAL
        from ..routines import make_draft_runner

        drafter = make_draft_runner(
            settings, journal, make_tool_server(search, journal, memory, read_only=True, apps=apps, attio=attio, services=services),
            memory, now, with_apps=apps is not None, services=services, attio=attio, db=unified_db, tracing=tracing,
        )

        async def receive(text: str, private: str = "") -> None:
            if private:
                gate.taint.add(private, PEER_MATERIAL)
            await own_chat.send(text)
            late["c"].record_delivery(text)

        board.register(Desk(
            settings.owner_id, shared.name_of(settings.owner_id), Trust(settings.data_dir / "trust.json"), journal,
            busy=apps.busy_between if apps is not None else None, tell=own_chat.send,
            spent=ledger.spent_today, daily_usd=settings.daily_usd, receive=receive, draft=drafter, ask_owner=own_chat.ask,
            files=shelf, hand_over=lambda entry: deliver(shelf, entry, own_chat),
        ))
        gate.rule(COLLEAGUE_FILE, _ASK, lambda a: describe_file(a, shelf), floor=True)
        peer_tools = board.handlers(settings.owner_id, now, settings.tz)
        me.closers.append(drafter.runner.close)

    reviewer = None
    if vc_on and attio is not None:
        from zoneinfo import ZoneInfo
        from ..pipeline import Reviewer
        printer = None
        if settings.e2b_api_key and settings.sandbox_template:
            from ..sandbox import E2B
            printer = E2B(settings.e2b_api_key, settings.sandbox_template, keep_s=0)
        reviewer = Reviewer(
            attio, journal, now=now, state_file=settings.data_dir / "pipeline.json",
            messages=apps.messages_for_code if apps is not None else None,
            zone=ZoneInfo(settings.tz) if settings.tz else None,
            printer=printer, send_file=lambda name, data, caption: own_chat.send_file(name, data=data, caption=caption),
            at=settings.pipeline_review_at,
        )

    from .. import batch as batch_mod
    from ..batch import Batches
    from .pool import LazyRunnerPool
    item_readers = LazyRunnerPool(
        lambda: make_routine_runner(settings, journal, make_tool_server(search, journal, memory, read_only=True), memory, now, program_tasks=True, db=unified_db, tracing=tracing),
        max_size=8,
    )

    async def batch_file(data: bytes, name: str) -> None:
        entry = shelf.add(data, name, "text/csv", len(data), source="a long job")
        if entry is not None:
            await deliver(shelf, entry, files_go_to())

    async def batch_rows(sheet: dict, rows: list) -> None:
        if app_backend is None or anyapp is None:
            raise RuntimeError("no spreadsheet is connected")
        slug = "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND"
        account = await anyapp._which_account(slug, sheet.get("account") or "", "change")
        await asyncio.wait_for(
            asyncio.to_thread(
                app_backend.execute, slug,
                {"spreadsheetId": sheet["id"], "range": sheet.get("tab") or "Sheet1", "values": rows, "valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                *account,
            ),
            90,
        )

    batches = Batches(
        settings.data_dir / "batches", item_readers, journal, lambda text: me.notify.send(text),
        now=now, send_file=batch_file, append=batch_rows, on_delivered=lambda text: late["c"].record_delivery(text),
        ledger=ledger, daily_usd=(lambda: late["c"].day_wall() if "c" in late else settings.daily_usd) if limited(settings.daily_usd) else None,
    )
    batches.shelf = shelf
    batches.add_rules(gate)
    me.closers.append(item_readers.close_all)
    instructions += "\n\n" + batch_mod.prompt(limited(settings.task_usd))

    drive = None
    if app_backend is not None and anyapp is not None:
        from .. import drive as drive_mod
        drive = drive_mod.DriveFiles(app_backend, journal, shelf, anyapp)
        drive.auto = not settings.ask_every_change
        drive.add_rules(gate)
        instructions += "\n\n" + drive_mod.PROMPT

    published = None
    if settings.public_url and getattr(getattr(shared, "door", None), "listening", False):
        from .. import pages_out as pages_out_mod
        published = pages_out_mod.Published(settings.data_dir / "pages_out", journal, shelf, settings.public_url, now=now)
        published.add_rules(gate)
        me.closers.append(published.open(shared.door))
        instructions += "\n\n" + pages_out_mod.PROMPT

    from .. import owed as owed_mod
    owed = owed_mod.Owed(
        settings.data_dir / "owed.json", journal, lambda text: me.notify.send(text), now=now,
        messages=apps.messages_for_code if apps is not None else None,
        my_address=apps.my_address if apps is not None else None,
        zone=__import__("zoneinfo").ZoneInfo(settings.tz) if settings.tz else None,
        on_delivered=lambda text: late["c"].record_delivery(text),
    )
    owed.add_rules(gate, lambda text: _after_reading(gate.taint, text))
    instructions += "\n\n" + owed_mod.PROMPT

    pack_bundles: list[Any] = []
    if not firm and settings.packs:
        from ..kernel.packs import PackContext
        from ..packs import default_pack_manager

        pack_ctx = PackContext(
            settings=settings,
            journal=journal,
            ledger=ledger,
            gate=gate,
            shelf=shelf,
            now=now,
            host=host,
            firm=firm,
            apps=apps,
            browser=browser,
            anyapp=anyapp,
            connector=connector,
            shared=shared,
            own_chat=own_chat,
            notify=lambda text: me.notify.send(text) if me.notify is not None else None,
            on_delivered=lambda text: late["c"].record_delivery(text) if "c" in late else None,
            late=late,
        )
        for bundle in default_pack_manager().load_all(settings.packs, pack_ctx):
            for ptxt in bundle.prompts:
                if ptxt and ptxt not in instructions:
                    instructions += "\n\n" + ptxt
            if bundle.registry is not None:
                bundle.registry.bind(gate, register_rules=True)
            me.closers.extend(bundle.closers)
            pack_bundles.append(bundle)

    return ConnectorsBundle(
        ledger=ledger, memory=memory, history=history, unified_db=unified_db,
        connector=connector, direct_google=direct_google, app_backend=app_backend, apps=apps,
        anyapp=anyapp, attio=attio, services=services, browser=browser, ocr=ocr, voice=voice,
        watches=watches, watch_box=watch_box, on_watch=on_watch, rules=rules, judge=judge, gate=gate,
        decisions=decisions, checkins=checkins, skills=skills, portfolio=portfolio, shelf=shelf,
        on_wa=on_wa, own_chat=own_chat, late=late, files_go_to=files_go_to,
        inbox=inbox, inbox_tools=inbox_tools, leads=leads, leads_runner=leads_runner,
        machine=machine, code_runner=code_runner, code_tools=code_tools,
        peer_tools=peer_tools, drafter=drafter, reviewer=reviewer,
        batches=batches, batch_rows=batch_rows, item_readers=item_readers,
        drive=drive, published=published, owed=owed, schedule=schedule,
        instructions=instructions, vc_on=vc_on, reading_on=reading_on, api_health=api_health,
        pack_bundles=tuple(pack_bundles),
    )
