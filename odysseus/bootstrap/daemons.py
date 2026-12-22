"""Background daemons, schedulers, watchers, and cold/interrupted resume logic."""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from ..capture import Capture
from ..capture import MATERIAL as CAPTURE_MATERIAL
from ..checkins import CheckinLoop
from ..config import Settings
from ..connect import Connector
from ..decisions import PassWatch
from ..gate import RoutineAuthority
from ..journal import Journal
from ..routines import make_routine_runner, make_triage_runner
from ..schedule import Scheduler
from ..tools import make_tool_server
from ..watch import ComposioTriggers, Watcher
from ..whatsapp import attach


async def start_daemons(
    me: Any,
    settings: Settings,
    shared: Any,
    host: bool,
    firm: bool,
    journal: Journal,
    now: Any,
    mark: Any,
    marks: dict | None,
    conn: Any,
    eng: Any,
    chan: Any,
    conversation: Any,
    runner: Any,
    workers: list[Any],
    shared_db: Any,
    unfinished_fn: Any,
    restart_notice_fn: Any,
    lost_msg: str,
) -> None:
    bot, tracing, search = shared.bot, shared.tracing, shared.search
    notify, telegram, on_whatsapp = chan.notify, chan.telegram, chan.on_whatsapp
    outage_alerter = chan.outage_alerter
    apps, attio, services = conn.apps, conn.attio, conn.services
    portfolio, reviewer = conn.portfolio, conn.reviewer

    reads_too = (("pipeline_review",) if reviewer is not None else ()) + (("portfolio_show",) if portfolio is not None else ())
    routine_files = conn.anyapp.unattended() if conn.anyapp is not None else None
    vouch = RoutineAuthority(journal, conn.judge)
    run_routine = make_routine_runner(
        settings, journal,
        make_tool_server(
            search, journal, conn.memory, read_only=True, apps=apps, attio=attio,
            services=services, portfolio=portfolio, reviewer=reviewer,
            own_files=routine_files, vouch=vouch, browser=conn.browser,
        ),
        conn.memory, now, with_apps=apps is not None, services=services, attio=attio,
        extra_tools=reads_too, own_files=routine_files, vouch=vouch, browser=conn.browser,
        db=shared_db, tracing=tracing, on_outage=outage_alerter.notify,
    )
    scheduler = Scheduler(
        conn.schedule, notify, journal, conn.ledger, settings.daily_usd,
        run_routine, now=now, on_delivered=conversation.record_delivery,
        fallback=telegram if on_whatsapp else None,
        history_file=settings.data_dir / "routine_history.json",
        append=conn.batch_rows,
    )

    briefer = brief_runner = None
    if apps is not None and settings.meeting_briefs:
        from ..brief import SUGGEST_AGAIN_DAYS, Briefer
        from ..search import make_search_handler

        brief_files = conn.anyapp.unattended() if conn.anyapp is not None else None
        brief_runner = make_routine_runner(
            settings, journal,
            make_tool_server(search, journal, conn.memory, read_only=True, apps=apps, attio=attio, services=services, own_files=brief_files),
            conn.memory, now, with_apps=True, services=services, attio=attio, model=settings.model,
            program_tasks=True, own_files=brief_files, db=shared_db, tracing=tracing,
            on_outage=outage_alerter.notify,
        )
        briefer = Briefer(
            apps.events_between, brief_runner, notify.send, journal, conn.ledger, settings.daily_usd, now=now,
            state_file=settings.data_dir / "briefed.json", search=make_search_handler(search, journal), taint=conn.gate.taint,
            on_delivered=conversation.record_delivery,
            suggest=(lambda name, company: conn.leads.find(name, company, reuse_days=SUGGEST_AGAIN_DAYS)) if conn.leads is not None else None,
            zone=__import__("zoneinfo").ZoneInfo(settings.tz) if settings.tz else None,
            founder_graph=eng.founder_graph,
            stealth_radar=eng.stealth_radar,
        )

    mark("jobs")
    watcher = triage = None
    if conn.watches is not None:
        triage = make_triage_runner(
            settings, journal, make_tool_server(search, journal, conn.memory, read_only=True, apps=apps, mail_only=True),
            now, db=shared_db, tracing=tracing, on_outage=outage_alerter.notify,
        )
        from ..urgent import Urgent
        urgent = Urgent(
            settings.data_dir / "urgent.json", journal, now, settings.urgent_per_day, settings.urgent_within_days,
            my_address=apps.my_address,
        ) if apps is not None else None
        if urgent is not None and urgent.on:
            conn.owed.extra = urgent.evening
        trigger_backend: Any
        if conn.direct_google is not None:
            from ..kernel.google_direct import DirectGoogleTriggers
            trigger_backend = DirectGoogleTriggers(conn.direct_google, journal)
        else:
            trigger_backend = ComposioTriggers(settings.composio_api_key, f"odysseus-{settings.owner_id}")
        watcher = conn.watch_box["watcher"] = Watcher(
            conn.watches, trigger_backend, triage, notify,
            journal, conn.ledger, settings.daily_usd, now=now, on_delivered=conversation.record_delivery,
            on_read=lambda text: conn.gate.taint.add(text, source=None), urgent=urgent,
            on_event_hook=(lambda about, text, sender: eng.goals.notify_event(about, text, sender=sender)) if eng.goals is not None else None,
        )
        me.tasks.append(asyncio.create_task(watcher.keep_listening(asyncio.get_running_loop())))

    interrupted = unfinished_fn(journal)
    journal_before = journal.read()[-400:]
    mark("built")
    if host:
        await asyncio.gather(runner.start(), *(w.start() for w in workers))
    mark("loop")

    from .. import resume
    boots_path = settings.data_dir / "boots.json"
    resume.record_boot(boots_path)
    again = resume.message(settings.data_dir / "in_flight.json", journal_before, time.time(), boots_path=boots_path) if interrupted is not None and interrupted.get("preview") is not None else None
    resume.done(settings.data_dir / "in_flight.json")
    if again is not None:
        back = {"vobiz": chan.vobiz, "whatsapp": chan.whatsapp, "imessage": chan.imessage}.get(again["via"])
        chat_back = back.chat() if back is not None and host else conn.own_chat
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
        try:
            await notify.send(restart_notice_fn(interrupted, runner.resumed))
        except Exception as e:
            journal.write("error", where="restart.notice", error=type(e).__name__)
    elif runner.lost_session:
        try:
            await notify.send(lost_msg)
        except Exception as e:
            journal.write("error", where="restart.notice", error=type(e).__name__)

    journal.write(
        "start", model=settings.model, background_model=settings.background_model,
        apps=apps is not None, browser=conn.browser is not None,
        files=conn.ocr is not None, voice=conn.voice is not None, watches=conn.watches is not None,
        briefs=briefer is not None, tracing=tracing.on, whatsapp=chan.whatsapp is not None,
        vobiz=chan.vobiz is not None, imessage=chan.imessage is not None, host=host, boot=marks or {},
    )
    if chan.whatsapp is not None:
        me.closers.append(attach(chan.whatsapp, shared.door))
    me.tasks.append(asyncio.create_task(scheduler.run_forever()))
    if eng.goals is not None:
        me.tasks.append(asyncio.create_task(eng.goals.run_forever()))
    if apps is not None:
        from ..catches import CalendarCatches
        conn.owed.sections.append(CalendarCatches(settings.data_dir / "catches.json", journal, apps.events_between, now, apps.my_address).section)
    if re.fullmatch(r"\d\d:\d\d", settings.open_loops_at):
        me.tasks.append(asyncio.create_task(conn.owed.run_forever(settings.open_loops_at)))
    conn.batches.resume_all()
    me.closers.append(conn.batches.close)
    if conn.connector is not None:
        from ..lapsed import Lapsed
        me.tasks.append(asyncio.create_task(Lapsed(conn.connector.expired, conn.connector.accounts, settings.data_dir / "lapsed.json", journal, conn.own_chat.send).run_forever()))
    if host and getattr(conn, "api_health", None) is not None:
        me.tasks.append(asyncio.create_task(conn.api_health.run_forever(settings)))

    if eng.code_mode_bridge is not None and eng.workspace is not None:
        try:
            await eng.code_mode_bridge.start_loopback()
            me.closers.append(eng.code_mode_bridge.close)
        except Exception as e:
            journal.write("error", where="code_mode.start", error=type(e).__name__)

    if not firm:
        from ..kernel.morning import MorningBriefEngine
        morning_brief = MorningBriefEngine(
            apps, eng.finance_desk, eng.goals, conn.owed, journal,
            now=now, at=settings.morning_brief_at, tz=settings.tz, people_graph=eng.people_graph,
            founder_graph=eng.founder_graph, life_graph=eng.life_graph, stealth_radar=eng.stealth_radar,
            shadow_twin=eng.shadow_twin, counterfactual=eng.counterfactual,
        )
        conversation.morning = morning_brief
        if re.fullmatch(r"\d\d:\d\d", settings.morning_brief_at):
            me.tasks.append(asyncio.create_task(morning_brief.run_forever(notify)))
        from ..kernel.proactive import ProactiveDaemon
        proactive_daemon = ProactiveDaemon(
            eng.unified_db, str(settings.owner_id), eng.anticipation_engine, journal,
            apps=apps, finance=eng.finance_desk, goals=eng.goals, owed=conn.owed,
            bundles=eng.action_bundles, people_graph=eng.people_graph, second_call=shared.second_call,
            shadow_twin=eng.shadow_twin,
            triage_model=settings.fast_model or settings.background_model,
            interval_s=settings.proactive_interval_s or 900, tz=settings.tz, now=now,
            on_delivered=conversation.record_delivery,
        )
        conversation.proactive = proactive_daemon
        if eng.event_bus is not None:
            eng.event_bus.subscribe(lambda evt: proactive_daemon.handle_event(evt, notify))
        if settings.proactive_interval_s > 0:
            me.tasks.append(asyncio.create_task(proactive_daemon.run_forever(notify)))
    if not firm and getattr(eng, "nightly_evolution", None) is not None:
        me.tasks.append(asyncio.create_task(eng.nightly_evolution.run_forever(notify)))
    if not firm and getattr(eng, "web_watchers", None) is not None:
        me.tasks.append(asyncio.create_task(eng.web_watchers.run_forever(notify)))
    if not firm and settings.google_push_topic and apps is not None:
        raw_b = getattr(apps, "_b", None)
        direct_g = getattr(raw_b, "_direct", raw_b)
        if direct_g is not None and getattr(direct_g, "configured", False) and hasattr(direct_g, "_list_rows"):
            from ..kernel.google.triggers import GooglePushRenewalDaemon
            push_tok = str(getattr(eng.event_bus, "_secret", "") or "")
            cal_url = f"{settings.public_url.rstrip('/')}/webhook/google-push" if settings.public_url else ""
            push_renew = GooglePushRenewalDaemon(
                direct_g,
                journal,
                gmail_topic=settings.google_push_topic,
                calendar_webhook_url=cal_url,
                channel_token=push_tok,
            )
            me.tasks.append(asyncio.create_task(push_renew.run_forever()))

    if eng.sourcing_engine is not None:
        conversation.sourcing = eng.sourcing_engine
        if re.fullmatch(r"\d\d:\d\d", settings.sourcing_at):
            me.tasks.append(asyncio.create_task(eng.sourcing_engine.run_forever(notify)))
    if getattr(eng, "founder_graph", None) is not None:
        if eng.event_bus is not None and hasattr(eng.founder_graph, "handle_push_event"):
            eng.event_bus.subscribe(eng.founder_graph.handle_push_event)
            if hasattr(eng.event_bus, "subscribe_silent"):
                eng.event_bus.subscribe_silent(eng.founder_graph.handle_push_event)
        me.tasks.append(asyncio.create_task(eng.founder_graph.run_forever(notify)))
    if not firm and getattr(eng, "shadow_twin", None) is not None and apps is not None and eng.event_bus is not None:
        if hasattr(eng.event_bus, "subscribe_silent"):
            eng.event_bus.subscribe_silent(eng.shadow_twin.handle_push_event)
        else:
            eng.event_bus.subscribe(eng.shadow_twin.handle_push_event)
    if getattr(eng, "stealth_radar", None) is not None:
        me.tasks.append(asyncio.create_task(eng.stealth_radar.run_forever(notify)))
    if getattr(eng, "partner_digest", None) is not None:
        me.tasks.append(asyncio.create_task(eng.partner_digest.run_forever(notify)))
    if briefer is not None:
        me.tasks.append(asyncio.create_task(briefer.run_forever()))
    if conn.reading_on and host and settings.reading_repo and settings.reading_token and re.fullmatch(r"\d\d:\d\d", settings.review_at):
        from ..booknotes import GitHubFiles
        from ..resurface import Review
        review = Review(
            GitHubFiles(settings.reading_repo, settings.reading_token, settings.reading_branch),
            telegram.send_html, journal, state_file=settings.data_dir / "review.json", at=settings.review_at,
            studio=settings.reading_studio, on_delivered=conversation.record_delivery,
        )
        me.tasks.append(asyncio.create_task(review.run_forever()))

    watch_runner = None
    if conn.vc_on and conn.decisions is not None:
        watch_runner = make_routine_runner(
            settings, journal, make_tool_server(search, journal, conn.memory, read_only=True, include_round_maths=False),
            conn.memory, now, program_tasks=True, db=shared_db, tracing=tracing, on_outage=outage_alerter.notify,
        )
        passwatch = PassWatch(
            conn.decisions, watch_runner, notify.send, journal, conn.ledger, settings.daily_usd, now=now,
            state_file=settings.data_dir / "passwatch.json", on_delivered=conversation.record_delivery,
        )
        me.tasks.append(asyncio.create_task(passwatch.run_forever()))

    if conn.vc_on and conn.checkins is not None and re.fullmatch(r"\d\d:\d\d", settings.checkins_at):
        async def note_on_person(item: dict, text: str) -> bool:
            if attio is None or not item.get("email"):
                return False
            rid = (await attio.intake._existing("people", {"email_addresses": [item["email"]]}))[0]
            if rid is None:
                return False
            await attio._call(attio._b.call("create-note", {
                "parent_object": "people", "parent_record_id": rid,
                "title": f"Check-in, {now().strftime('%d %b %Y')}", "content": text,
            }))
            return True

        async def people_to_ask_about(item: dict) -> list:
            company = item["email"].rsplit("@", 1)[-1] if item.get("email") else ""
            from ..brief import PUBLIC_MAIL
            return await conn.leads.find(item["name"], "" if company in PUBLIC_MAIL else company, item.get("suggested") or [])

        me.tasks.append(asyncio.create_task(CheckinLoop(
            conn.checkins, telegram, journal, now=now, at=settings.checkins_at,
            suggest=people_to_ask_about if conn.leads is not None else None,
            send_mail=apps.send_for_code if apps is not None else None,
            messages=apps.messages_for_code if apps is not None else None,
            note=note_on_person, on_delivered=conversation.record_delivery,
        ).run_forever()))

    if conn.vc_on and apps is not None and attio is not None and re.fullmatch(r"\d\d:\d\d", settings.capture_at):
        async def in_database(email: str) -> bool:
            return (await attio.intake._existing("people", {"email_addresses": [email]}))[0] is not None

        async def propose(question: str, prompt: str) -> None:
            await conversation.offer_task(notify, question, prompt, CAPTURE_MATERIAL)

        from zoneinfo import ZoneInfo
        capture = Capture(
            apps.events_between, apps.messages_for_code, apps.my_address, in_database, propose, journal, now=now,
            state_file=settings.data_dir / "captured.json", at=settings.capture_at, zone=ZoneInfo(settings.tz) if settings.tz else None,
        )
        me.tasks.append(asyncio.create_task(capture.run_forever()))

    if conn.vc_on and reviewer is not None and settings.pipeline_review_at != "off":
        me.tasks.append(asyncio.create_task(reviewer.run_forever(notify.send, conversation.record_delivery)))

    if conn.vc_on and portfolio is not None and apps is not None and re.fullmatch(r"\d\d:\d\d", settings.updates_at):
        from zoneinfo import ZoneInfo
        from ..portfolio import MATERIAL as UPDATE_MATERIAL
        from ..portfolio import UpdateLoop, portfolio_domains

        async def company_domains() -> set:
            return await portfolio_domains(attio) if attio is not None else set()

        updates = UpdateLoop(
            portfolio, apps.messages_for_code, company_domains,
            lambda prompt: conversation.handle(settings.owner_id, prompt, conn.own_chat, material=UPDATE_MATERIAL, background=True),
            journal, now=now, state_file=settings.data_dir / "updates.json", at=settings.updates_at,
            zone=ZoneInfo(settings.tz) if settings.tz else None,
        )
        me.tasks.append(asyncio.create_task(updates.run_forever()))

    conversation._connector = Connector(
        settings.data_dir, journal, also=(("Attio",) if conn.vc_on else ()),
        restart=lambda: shared.rebuild(settings.owner_id),
        remote=not host, public_url=settings.public_url if shared.door.listening else "", door=shared.door,
    )
    if brief_runner is not None:
        me.closers.append(brief_runner.runner.close)
    if conn.leads_runner is not None:
        me.closers.append(conn.leads_runner.runner.close)
    if watch_runner is not None:
        me.closers.append(watch_runner.runner.close)
    me.closers += [runner.close, *(w.close for w in workers), run_routine.runner.close]
    me.gate = conn.gate
    item_active = conn.item_readers.active_runners() if hasattr(conn.item_readers, "active_runners") else [r.runner for r in conn.item_readers]
    if hasattr(conn.item_readers, "set_limits"):
        conn.item_readers.set_limits(conn.ledger, settings.daily_usd)
    me.agents = [
        runner, *workers, run_routine.runner, *item_active,
        *(r.runner for r in (watch_runner, brief_runner, conn.leads_runner, triage, conn.drafter) if r is not None),
    ]
    for agent in me.agents:
        agent.within(conn.ledger, conversation.day_wall if agent is runner or agent in workers else settings.daily_usd)
    if watcher is not None:
        me.closers += [watcher.stop, triage.runner.close]
