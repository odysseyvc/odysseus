"""Top-level Assistant assembly broken into connectors, engines, channels, and daemons."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..agent import AgentRunner
from ..closing import make_closer
from ..config import NO_LIMIT, Settings, make_clock
from ..conversation import Conversation
from ..deckview import DeckViewer
from ..files import deliver
from ..journal import Journal
from ..links import Fetcher
from ..ocr import NO_MESSAGE_GENERAL
from ..pages import make_counter, make_page_reader
from ..tools import empty_server, make_tool_server
from .channels import build_channels
from .connectors import build_connectors
from .daemons import start_daemons
from .engines import build_engines


async def assemble_assistant(
    me: Any,
    settings: Settings,
    shared: Any,
    host: bool,
    began: float,
    marks: dict | None = None,
    *,
    firm: bool = False,
    group_firewall: Any = None,
    heard_cls: Any = None,
    line_with_a_number: Any = None,
    unfinished_fn: Any = None,
    restart_notice_fn: Any = None,
    lost_msg: str = "",
) -> Any:
    """Assemble one Assistant instance and start its connectors, engines, channels, and daemons."""
    def mark(name: str) -> None:
        if marks is not None:
            marks[name] = round(time.monotonic() - began, 1)

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    now = make_clock(settings.tz)
    journal = me.journal = Journal(settings.data_dir / "journal.jsonl", echo=host)
    web_app_box: dict[str, Any] = {}

    async def run_command(text: str) -> list[str]:
        house = getattr(shared, "house", None)
        target = house if house is not None and house.is_owner(settings.owner_id) else conn.late["c"]
        heard = heard_cls(getattr(conn.late["c"], "chat_now", None) or conn.own_chat)
        await target.handle(settings.owner_id, text, heard)
        return heard.said

    conn = await build_connectors(me, settings, shared, host, firm, journal, now, mark, run_command)
    eng = build_engines(me, settings, shared, host, firm, journal, now, conn, web_app_box, group_firewall=group_firewall)
    instructions = conn.instructions + eng.instructions_extra

    from .. import said
    from ..kernel.fast_search import HybridFastSearch
    from ..web import Web

    fast_search = (
        HybridFastSearch(serper_api_key=settings.serper_api_key, brave_api_key=settings.brave_api_key)
        if (settings.serper_api_key or settings.brave_api_key) else None
    )

    def research_for(_who: dict) -> Any:
        return Web(
            shared.exa, journal, conn.gate.taint,
            room=lambda: (conn.late["c"].day_wall() if "c" in conn.late else settings.daily_usd) - conn.ledger.spent_today(),
            api_health=conn.api_health,
        )

    def tools_for_a_conversation(who: dict) -> Any:
        return make_tool_server(
            shared.search, journal, conn.memory, conn.schedule,
            gate=conn.gate, apps=conn.apps, browser=conn.browser, anyapp=conn.anyapp, watches=conn.watches,
            on_watch=conn.on_watch, attio=conn.attio, services=conn.services, history=conn.history, checkins=conn.checkins,
            leads=conn.leads, files=conn.shelf, send_file=lambda entry: deliver(conn.shelf, entry, conn.files_go_to()),
            inbox=conn.inbox_tools, code=conn.code_tools, peers=conn.peer_tools, skills=conn.skills,
            portfolio=conn.portfolio, reviewer=conn.reviewer,
            manage=None if firm else (said.handler(run_command, journal, host, later=lambda text: conn.late["c"].after_task.append(text)), said.schema(host)),
            web=research_for(who) if getattr(shared, "exa", None) is not None else None,
            batches=conn.batches, owed=conn.owed, drive=conn.drive, pages_out=conn.published, rules=conn.rules,
            goals=eng.goals, toolsmith=eng.toolsmith, models=eng.model_router, imagine=eng.studio,
            phone=eng.phone_concierge, finance=eng.finance_desk, companion=eng.companion_bridge,
            native_browser=eng.native_browser, swarm=eng.subagent_swarm, knowledge=eng.knowledge_graph,
            canvas_sink=(lambda title, html: web_app_box["web"].chat().canvas(title, html)) if (host and settings.web_token) else None,
            bundles=eng.action_bundles, anticipation=eng.anticipation_engine, evolution=eng.evolution_engine,
            a2a=eng.a2a_hub, places=eng.places_engine, sourcing=eng.sourcing_engine, founder_graph=eng.founder_graph,
            stealth_radar=eng.stealth_radar, ic_pack=eng.ic_pack, partner_digest=eng.partner_digest, reflexion=eng.reflexion_store,
            clarify_broker=eng.clarify_broker, workspace=eng.workspace, artifacts=eng.artifact_studio,
            shadow_twin=eng.shadow_twin, skill_compiler=eng.skill_compiler, debate_engine=eng.debate_engine,
            microapps=eng.microapps, capture_fanout=eng.capture_fanout, counterfactual=eng.counterfactual,
            life_graph=eng.life_graph, task_graph=eng.task_graph, doc_auditor=eng.doc_auditor,
            receipts=eng.receipts, voice_broker=eng.voice_broker,
            web_watchers=eng.web_watchers, teach_task=eng.teach_task,
            group_firewall=(group_firewall, settings.owner_id) if (firm and group_firewall is not None) else None,
            fast_search=fast_search, api_health=conn.api_health,
            pack_bundles=conn.pack_bundles,
            include_round_maths=conn.vc_on, include_vc_metrics=conn.vc_on,
        )

    shared_db = eng.unified_db
    if getattr(settings, "runtime", "stateless") == "stateless" and shared_db is None:
        from ..kernel.db import UnifiedDB
        dense_embed = None
        if getattr(settings, "openai_api_key", "") or getattr(settings, "gemini_api_key", ""):
            from ..kernel.embeddings import DenseEmbedder
            dense_embed = DenseEmbedder(
                openai_api_key=getattr(settings, "openai_api_key", ""),
                gemini_api_key=getattr(settings, "gemini_api_key", ""),
            ).embed_sync
        shared_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now, embedder=dense_embed)
        me.closers.append(shared_db.close)

    def agent_for_a_conversation(**more) -> Any:
        who: dict = {}
        if getattr(settings, "runtime", "stateless") == "stateless":
            from ..kernel.prompt_builder import build_slim_system_prompt
            from ..kernel.runtime import StatelessAgentRunner
            use_slim = bool(getattr(settings, "slim_prompt", True))
            sys_prompt = (
                build_slim_system_prompt(
                    with_apps=conn.apps is not None,
                    with_browser=(conn.browser is not None or eng.native_browser is not None),
                    with_files=conn.ocr is not None,
                    with_workspace=eng.workspace is not None,
                    with_vc=conn.vc_on,
                )
                if use_slim
                else instructions
            )
            who["agent"] = StatelessAgentRunner(
                settings, journal, tools_for_a_conversation(who), gate=conn.gate,
                system_prompt=sys_prompt, db=shared_db, tenant_id=str(settings.owner_id),
                saas=eng.saas_control, tracing=shared.tracing, reflexion=eng.reflexion_store,
                prefetcher=eng.prefetcher, slim_prompt=use_slim, durable=eng.durable_journal,
                verifier=eng.verifier, receipts=eng.receipts, api_health=conn.api_health, knowledge=eng.knowledge_graph,
                sandbox_warmer=(conn.code_runner.warm if getattr(conn, "code_runner", None) is not None else None), **more,
            )
        else:
            who["agent"] = AgentRunner(settings, journal, tools_for_a_conversation(who), gate=conn.gate, system_prompt=instructions, **more)
        return who["agent"]

    runner = agent_for_a_conversation(persist=True)
    workers = [agent_for_a_conversation() for _ in range(settings.background_jobs)]
    mark("runner")
    conn.gate.taint.listeners.append(shared.tracing.hide)

    async def viewer_address() -> str:
        return settings.viewer_email or await conn.apps.my_address()

    pages = make_page_reader(
        settings, journal, empty_server(), model=settings.pages_model or None,
        count=make_counter(settings.anthropic_api_key),
        room=lambda: min(settings.task_usd, conversation.day_wall() - conn.ledger.spent_today()),
    ) if conn.ocr is not None else None
    mark("pages")

    conversation = me.conversation = Conversation(
        settings, journal, conn.ledger, runner, conn.memory, now=now, schedule=conn.schedule, gate=conn.gate, apps=conn.apps,
        browser=conn.browser, ocr=conn.ocr, anyapp=conn.anyapp, tracing=shared.tracing, voice=conn.voice, watches=conn.watches,
        attio=conn.attio, services=conn.services, pages=pages, links=Fetcher() if conn.ocr is not None else None,
        history=conn.history, decisions=conn.decisions, worker=workers, checkins=conn.checkins,
        closer=make_closer(journal, shared.second_call, settings.fast_model or "claude-haiku-5-5"),
        files=conn.shelf, skills=conn.skills, clarify=eng.clarify_broker,
        deckview=DeckViewer(conn.browser._b, conn.apps.messages_for_code, viewer_address, journal, NO_LIMIT)
        if conn.vc_on and conn.browser is not None and conn.apps is not None else None,
        no_file_message=None if conn.vc_on else NO_MESSAGE_GENERAL,
        durable=eng.durable_journal,
    )
    conn.late["c"] = conversation
    conversation.can_raise_day = host
    conversation.computer = conn.machine

    if conn.reading_on and host and settings.reading_repo and settings.reading_token:
        from .. import booknotes
        conversation.reading = booknotes.Desk(
            booknotes.Shelf(booknotes.GitHubFiles(settings.reading_repo, settings.reading_token, settings.reading_branch),
                            journal, state=settings.data_dir / "reading.json"),
            conn.gate, journal,
        )
        mark("reading")

    from ..insight import make_labeller
    conversation.labeller = make_labeller(journal, shared.second_call, settings.background_model)
    conversation._inbox = conn.inbox
    conversation._portfolio = conn.portfolio
    board = getattr(shared, "board", None)
    if board is not None:
        conversation.alone = lambda: not board.colleagues(settings.owner_id)
    conversation.own_chat = conn.own_chat
    conversation.batches = conn.batches
    conversation.owed = conn.owed
    conversation.goals = eng.goals
    conversation.onboarding = eng.onboarding_concierge
    conversation.people_graph = eng.people_graph
    conversation.reflexion = eng.reflexion_store
    conversation.memory_consolidator = eng.memory_consolidator
    conversation.event_bus = eng.event_bus
    conversation.workspace = eng.workspace
    conversation.group_firewall = eng.group_firewall_bridge
    conversation.nightly_evolution = eng.nightly_evolution
    conversation.rules = conn.rules
    conversation.api_health = conn.api_health

    small_model = settings.fast_model or "claude-haiku-5-5"

    async def small_pick(system: str, text: str) -> tuple[str, float]:
        from ..agent import estimate_usd
        said_txt, usage = await shared.second_call(small_model, system, text, 200)
        return said_txt, estimate_usd(small_model, usage)

    conversation.small = small_pick
    if conn.inbox is not None:
        me.tasks.append(asyncio.create_task(conn.inbox.run_forever()))
    mark("conversation")

    if conn.apps is not None:
        conn.apps.reader, conn.apps.fetcher = conversation.reader, Fetcher()

        async def small_reader(system: str, text: str) -> tuple[str, float]:
            from ..agent import estimate_usd
            said_txt, usage = await shared.second_call(small_model, system, text, 6000)
            return said_txt, estimate_usd(small_model, usage)

        conn.apps.small = small_reader
        conn.apps.keep = lambda data, name, mime, text, origin: conversation._keep(data, name, mime, len(data), "", text, source="mail", origin=origin)
    if conn.attio is not None:
        conn.attio.warm()

    chan = build_channels(me, settings, shared, host, journal, conn, eng, conversation, web_app_box, line_with_a_number)
    await start_daemons(
        me, settings, shared, host, firm, journal, now, mark, marks, conn, eng, chan,
        conversation, runner, workers, shared_db, unfinished_fn, restart_notice_fn, lost_msg,
    )
    return me
