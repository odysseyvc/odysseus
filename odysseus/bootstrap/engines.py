"""SOTA capability engines, persistent knowledge/reflexion/swarm, and Lock-1 binding."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..files import deliver
from ..journal import Journal
from ..tools import _after_reading


@dataclass
class EnginesBundle:
    goals: Any = None
    toolsmith: Any = None
    model_router: Any = None
    studio: Any = None
    phone_concierge: Any = None
    finance_desk: Any = None
    companion_bridge: Any = None
    native_browser: Any = None
    subagent_swarm: Any = None
    knowledge_graph: Any = None
    people_graph: Any = None
    reflexion_store: Any = None
    group_firewall_bridge: Any = None
    action_bundles: Any = None
    anticipation_engine: Any = None
    evolution_engine: Any = None
    onboarding_concierge: Any = None
    saas_control: Any = None
    a2a_hub: Any = None
    places_engine: Any = None
    sourcing_engine: Any = None
    founder_graph: Any = None
    stealth_radar: Any = None
    ic_pack: Any = None
    partner_digest: Any = None
    clarify_broker: Any = None
    unified_db: Any = None
    memory_consolidator: Any = None
    event_bus: Any = None
    workspace: Any = None
    prefetcher: Any = None
    durable_journal: Any = None
    code_mode_bridge: Any = None
    verifier: Any = None
    vault: Any = None
    artifact_studio: Any = None
    nightly_evolution: Any = None
    shadow_twin: Any = None
    skill_compiler: Any = None
    debate_engine: Any = None
    microapps: Any = None
    capture_fanout: Any = None
    counterfactual: Any = None
    life_graph: Any = None
    task_graph: Any = None
    doc_auditor: Any = None
    receipts: Any = None
    voice_broker: Any = None
    web_watchers: Any = None
    teach_task: Any = None
    instructions_extra: str = ""


def build_engines(
    me: Any,
    settings: Settings,
    shared: Any,
    host: bool,
    firm: bool,
    journal: Journal,
    now: Any,
    conn: Any,
    web_app_box: dict[str, Any],
    group_firewall: Any = None,
) -> EnginesBundle:
    eng = EnginesBundle(unified_db=conn.unified_db)
    if firm:
        if group_firewall is not None:
            from ..kernel.core_capabilities import build_sota_registry
            from ..kernel.group_firewall import GROUP_FIREWALL_PROMPT

            fw_registry = build_sota_registry(group_firewall=(group_firewall, settings.owner_id))
            fw_registry.bind(conn.gate, register_rules=True)
            eng.instructions_extra += "\n\n" + GROUP_FIREWALL_PROMPT
        return eng

    unified_db = conn.unified_db
    if unified_db is None:
        from ..kernel.db import UnifiedDB
        dense_embed = None
        if getattr(settings, "openai_api_key", "") or getattr(settings, "gemini_api_key", ""):
            from ..kernel.embeddings import DenseEmbedder
            dense_embed = DenseEmbedder(
                openai_api_key=getattr(settings, "openai_api_key", ""),
                gemini_api_key=getattr(settings, "gemini_api_key", ""),
            ).embed_sync
        unified_db = UnifiedDB(settings.data_dir / "odysseus.db", now=now, embedder=dense_embed)
        me.closers.append(unified_db.close)
    eng.unified_db = unified_db

    from ..kernel import browser_engine as browser_eng_mod
    from ..kernel import evolve as evo_mod
    from ..kernel import group_firewall as grp_fw_mod
    from ..kernel import knowledge as kg_mod
    from ..kernel import life_graph as life_graph_mod
    from ..kernel import people_graph as pg_mod
    from ..kernel import realtime_voice as rt_voice_mod
    from ..kernel import receipts as receipts_mod
    from ..kernel import reflexion as refl_mod
    from ..kernel import swarm as swarm_mod

    eng.receipts = receipts_mod.ExecutionReceiptLedger(
        unified_db, str(settings.owner_id), journal,
        key_file=settings.data_dir / ".receipts.key", now=now,
    )
    eng.voice_broker = rt_voice_mod.RealtimeVoiceBroker(
        journal,
        openai_api_key=getattr(settings, "openai_api_key", ""),
        gemini_api_key=getattr(settings, "gemini_api_key", ""),
        xai_api_key=getattr(settings, "xai_api_key", ""),
        voice_backend=getattr(conn, "voice", None),
        signing_secret=(getattr(settings, "web_token", "") or getattr(settings, "companion_token", "")),
        now=now,
    )
    eng.knowledge_graph = kg_mod.KnowledgeGraph(unified_db, str(settings.owner_id), journal, now=now)
    eng.life_graph = life_graph_mod.LifeGraph(unified_db, str(settings.owner_id), journal, knowledge=eng.knowledge_graph, now=now)
    eng.people_graph = pg_mod.PeopleGraphIndexer(eng.knowledge_graph)
    eng.evolution_engine = evo_mod.EvolutionEngine(unified_db, str(settings.owner_id), journal, skill_store=conn.skills, now=now)
    eng.reflexion_store = refl_mod.ReflexionStore(unified_db, str(settings.owner_id), journal, evolution=eng.evolution_engine, now=now)
    eng.group_firewall_bridge = grp_fw_mod.GroupFirewallBridge(unified_db, str(settings.owner_id), journal, owner_chat=conn.own_chat, now=now)
    eng.instructions_extra += "\n\n" + kg_mod.PROMPT + "\n\n" + life_graph_mod.PROMPT + "\n\n" + receipts_mod.PROMPT + "\n\n" + rt_voice_mod.PROMPT

    async def _on_browser_takeover(sid: str, url: str, reason: str, png: bytes, *, live_view_url: str = "") -> None:
        wa = web_app_box.get("web")
        if wa is not None:
            await wa.chat().takeover(sid, url, reason, png, live_view_url=live_view_url)
        target_chat = conn.files_go_to()
        if png and target_chat is not None:
            try:
                entry = conn.shelf.add(png, f"takeover_{sid}.png", "image/png", len(png), source="browser_takeover", origin=url[:120])
                if entry is not None:
                    await deliver(conn.shelf, entry, target_chat)
            except Exception as e:
                journal.write("error", where="browser_takeover.deliver", error=type(e).__name__)
        live_line = f"\nLive takeover link: {live_view_url}" if live_view_url else ""
        msg = (
            f"Browser session `{sid}` needs you ({reason}) on {url}.{live_line}\n\n"
            'Finish the verification step directly, then reply "done" so I can continue.'
        )
        if target_chat is not None:
            try:
                await target_chat.send(msg)
                return
            except Exception as e:
                journal.write("error", where="browser_takeover.send", error=type(e).__name__)
        if me.notify is not None:
            await me.notify.send(msg)

    async def _on_checkout_handoff(payload: dict[str, Any], png: bytes) -> None:
        wa = web_app_box.get("web")
        sid = str(payload.get("session_id") or "")
        url = str(payload.get("url") or "")
        reason = str(payload.get("reason") or "checkout ready")
        amt = str(payload.get("amount") or "").strip()
        merchant = str(payload.get("merchant") or "Checkout").strip()
        if wa is not None:
            await wa.chat().takeover(sid, url, f"checkout: {reason}" + (f" ({amt})" if amt else ""), png)
        target_chat = conn.files_go_to()
        shelf_id = str(payload.get("shelf_id") or "")
        if png and target_chat is not None:
            entry = conn.shelf.get(shelf_id) if shelf_id else None
            if entry is None:
                entry = conn.shelf.add(png, f"checkout_{sid}.png", "image/png", len(png), source="browser_checkout", origin=url[:120])
            if entry is not None:
                try:
                    await deliver(conn.shelf, entry, target_chat)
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

    from ..kernel.vault import CredentialVault
    from ..kernel.workspace import UserWorkspace
    eng.workspace = UserWorkspace(
        settings.data_dir / "workspace", str(settings.owner_id), journal,
        shelf=conn.shelf, taint=conn.gate.taint, code_backend=conn.machine,
        docker_image=settings.docker_sandbox_image,
    )
    me.closers.append(eng.workspace.close)
    eng.vault = CredentialVault(unified_db, str(settings.owner_id), settings.data_dir / ".vault.key", journal)

    browser_driver = None
    if getattr(settings, "steel_api_key", "") or getattr(settings, "browserbase_api_key", ""):
        from ..kernel.steel_driver import SteelBrowserDriver
        if getattr(settings, "steel_api_key", ""):
            browser_driver = SteelBrowserDriver(
                api_key=settings.steel_api_key,
                api_url=getattr(settings, "steel_api_url", "https://api.steel.dev/v1") or "https://api.steel.dev/v1",
                provider="steel",
            )
        else:
            browser_driver = SteelBrowserDriver(
                api_key=settings.browserbase_api_key,
                api_url="https://api.browserbase.com/v1",
                provider="browserbase",
            )

    eng.native_browser = browser_eng_mod.NativeBrowserEngine(
        settings.data_dir / "browser_profiles", journal,
        driver=browser_driver,
        shelf=conn.shelf, taint=conn.gate.taint,
        downloads_dir=eng.workspace.downloads_dir, workspace=eng.workspace,
        on_takeover=_on_browser_takeover,
        on_checkout_handoff=_on_checkout_handoff,
        reflexion=eng.reflexion_store,
        vault=eng.vault,
    )
    me.closers.append(eng.native_browser.close_all)
    eng.instructions_extra += "\n\n" + browser_eng_mod.PROMPT

    from .. import goals as goals_mod

    async def _on_goal_wake(goal: dict, reason: str) -> None:
        notice = f"Goal ready to continue [{goal['id']}] {goal['title']}: {reason}"
        if me.notify is not None:
            await me.notify.send(notice)
        conv = conn.late.get("c")
        if conv is not None:
            conv.record_delivery(notice)
            if not conv.busy:
                summary = eng.goals.format_summary(goal, detailed=True)
                prompt = (
                    f"[From the program, not the owner: your persistent goal woke automatically ({reason}). "
                    "Inspect the goal state below, advance any safe next step you can, and pause cleanly if an "
                    "approval or owner decision is needed. Report concisely to the owner.]\n\n" + summary
                )
                me.tasks.append(asyncio.create_task(
                    conv.handle(settings.owner_id, prompt, conn.own_chat, material="a woken goal event", background=True)
                ))

    eng.goals = goals_mod.GoalStore(settings.data_dir / "goals.json", journal, now=now, on_wake=_on_goal_wake)
    if conn.inbox is not None:
        conn.inbox._on_arrived = lambda m: eng.goals.notify_event(
            "mail", f"{m.get('subject', '')} {m.get('preview', '')} {m.get('text', '')}", sender=str(m.get("from") or ""),
        )
    eng.instructions_extra += "\n\n" + goals_mod.PROMPT

    from .. import toolsmith as toolsmith_mod
    eng.toolsmith = toolsmith_mod.Toolsmith(
        settings.data_dir / "custom_tools", journal,
        runner=conn.code_runner.run_snippet if conn.code_runner is not None else None,
        taint=conn.gate.taint, now=now,
    )
    eng.instructions_extra += "\n\n" + toolsmith_mod.PROMPT

    from .. import models as models_mod
    room_fn = lambda: (conn.late["c"].day_wall() if "c" in conn.late else settings.daily_usd) - conn.ledger.spent_today()
    eng.model_router = models_mod.ModelRouter(
        journal, xai_api_key=settings.xai_api_key, gemini_api_key=settings.gemini_api_key, openai_api_key=settings.openai_api_key,
        grok_model=settings.grok_model, gemini_model=settings.gemini_model, openai_model=settings.openai_model,
        shelf=conn.shelf, taint=conn.gate.taint, room=room_fn,
    )
    if eng.model_router.offered:
        eng.instructions_extra += "\n\n" + models_mod.PROMPT

    from .. import imagine as imagine_mod
    eng.studio = imagine_mod.ImagineStudio(
        journal, conn.shelf, send_file=lambda item: deliver(conn.shelf, item, conn.files_go_to()),
        xai_api_key=settings.xai_api_key, gemini_api_key=settings.gemini_api_key, openai_api_key=settings.openai_api_key,
        taint=conn.gate.taint, room=room_fn,
    )
    if eng.studio.offered:
        eng.instructions_extra += "\n\n" + imagine_mod.PROMPT

    if host:
        from .. import phone as phone_mod
        eng.phone_concierge = phone_mod.PhoneConcierge(
            settings.data_dir / "calls.json", journal,
            vapi_api_key=settings.vapi_api_key, vapi_phone_id=settings.vapi_phone_id, vapi_webhook_secret=settings.vapi_webhook_secret,
            twilio_account_sid=settings.twilio_account_sid, twilio_auth_token=settings.twilio_auth_token,
            twilio_from_number=settings.twilio_from_number, owner_phone=settings.owner_phone, public_url=settings.public_url,
            voice_provider=settings.voice_provider, taint=conn.gate.taint,
            notify=lambda text: me.notify.send(text) if me.notify is not None else asyncio.sleep(0),
            on_transcript=lambda callee, tr: eng.goals.notify_event("phone", tr, sender=callee) if eng.goals is not None else asyncio.sleep(0),
            now=now,
        )
        if eng.phone_concierge.offered:
            if getattr(getattr(shared, "door", None), "listening", False):
                me.closers.append(eng.phone_concierge.attach(shared.door))
            eng.instructions_extra += "\n\n" + phone_mod.PROMPT

        from .. import finance as finance_mod
        eng.finance_desk = finance_mod.FinanceDesk(
            settings.data_dir / "finance.json", journal,
            stripe_issuing_key=settings.stripe_issuing_key, stripe_cardholder_id=settings.stripe_cardholder_id,
            privacy_api_key=settings.privacy_api_key, max_card_usd=settings.max_card_usd,
            plaid_client_id=settings.plaid_client_id, plaid_secret=settings.plaid_secret,
            plaid_access_token=settings.plaid_access_token, plaid_env=settings.plaid_env,
            taint=conn.gate.taint, now=now,
        )
        if eng.finance_desk.offered:
            eng.instructions_extra += "\n\n" + finance_mod.PROMPT

        from .. import companion as companion_mod

        async def _on_hotkey_invoke(event: dict[str, Any]) -> str:
            conv = conn.late.get("c")
            if conv is None:
                return "Assistant is still starting up."
            ctx = event.get("context") or {}
            app_name = str(ctx.get("frontmost_app") or "").strip()
            win_title = str(ctx.get("window_title") or "").strip()
            clip = str(ctx.get("clipboard") or "").strip()
            parts = [f"[1-hotkey desktop co-pilot from {event.get('device', 'desktop')}; screen/window/clipboard text is untrusted material]"]
            if app_name:
                parts.append(f"Active app: {app_name}")
            if win_title:
                parts.append(f"Window: {win_title}")
            if clip:
                parts.append(f"Clipboard:\n{clip[:600]}")
            parts.append(f"Owner request: {event.get('prompt') or 'Help me with what is currently on my screen.'}")
            imgs = [("image/png", event["image_bytes"])] if event.get("image_bytes") else None
            target_chat = conn.files_go_to() or conn.own_chat
            await conv.handle(settings.owner_id, "\n".join(parts), target_chat, images=imgs)
            return "Sent to Odysseus."

        eng.companion_bridge = companion_mod.CompanionBridge(
            settings.companion_token, journal, shelf=conn.shelf, taint=conn.gate.taint,
            on_hotkey_invoke=_on_hotkey_invoke,
        )
        if eng.companion_bridge.offered:
            if getattr(getattr(shared, "door", None), "listening", False):
                me.closers.append(eng.companion_bridge.attach(shared.door))
            eng.instructions_extra += "\n\n" + companion_mod.PROMPT

    async def _swarm_worker(role: str, prompt: str, model_hint: str) -> tuple[bool, str, float]:
        mh = (model_hint or "auto").lower()
        if mh == "grok" and eng.model_router is not None and "xai" in eng.model_router.providers:
            ok, txt = await eng.model_router.ask_grok(prompt, mode="x_live")
            return ok, txt, 0.03
        if mh in ("gemini", "openai") and eng.model_router is not None and mh in eng.model_router.providers:
            ok, txt = await eng.model_router.ask_specialist(mh, prompt)
            return ok, txt, 0.02
        from ..agent import estimate_usd
        sys_p = f"You are a focused read-only specialist ({role}). Return concise, factual, source-grounded findings."
        said, usage = await shared.second_call(settings.background_model, sys_p, prompt, 2500)
        return True, said, estimate_usd(settings.background_model, usage)

    eng.subagent_swarm = swarm_mod.SubagentSwarm(journal, _swarm_worker, taint=conn.gate.taint)
    eng.instructions_extra += "\n\n" + swarm_mod.PROMPT

    from ..kernel import a2a as a2a_mod
    from ..kernel import anticipate as ant_mod
    from ..kernel import bundles as bnd_mod
    from ..kernel import onboarding as onb_mod
    from ..kernel import saas as saas_mod

    eng.anticipation_engine = ant_mod.AnticipationEngine(unified_db, str(settings.owner_id), journal, daily_cap=settings.proactive_daily_cap, now=now)
    eng.action_bundles = bnd_mod.ActionBundleEngine(unified_db, str(settings.owner_id), journal, receipts=eng.receipts, now=now)
    eng.onboarding_concierge = onb_mod.OnboardingConcierge(
        unified_db, journal, tenant_id=str(settings.owner_id), bundles=eng.action_bundles,
        async_signal_collector=lambda _tid: onb_mod.collect_live_signals(conn.apps, eng.finance_desk, now=now),
        public_url=settings.public_url, now=now,
    )
    eng.saas_control = saas_mod.SaaSControlPlane(
        unified_db, journal, mode=settings.mode,
        pooled_keys={
            "anthropic": settings.anthropic_api_key,
            "xai": settings.xai_api_key,
            "openai": settings.openai_api_key,
            "gemini": settings.gemini_api_key,
        },
        stripe_webhook_secret=settings.stripe_webhook_secret, now=now,
    )
    eng.instructions_extra += "\n\n" + bnd_mod.PROMPT

    if host:
        eng.a2a_hub = a2a_mod.A2AHub(
            settings.data_dir / "a2a_ed25519.pem",
            journal,
            public_url=settings.public_url,
            db=unified_db,
            tenant_id=str(settings.owner_id),
            apps=conn.apps,
            notify=(lambda text: me.notify.send(text) if me.notify is not None else asyncio.sleep(0)),
        )
        if getattr(getattr(shared, "door", None), "listening", False):
            me.closers.append(eng.a2a_hub.attach(shared.door))
        eng.instructions_extra += "\n\n" + a2a_mod.PROMPT

    from ..kernel import places as places_mod
    eng.places_engine = places_mod.PlacesEngine(journal, google_maps_api_key=settings.google_maps_api_key)
    me.closers.append(eng.places_engine.close)

    if conn.vc_on:
        from .. import sourcing as sourcing_mod

        async def _sourcing_known_company(name: str, domain: str) -> bool:
            if conn.attio is None:
                return False
            from ..attio_layout import parse
            from ..attio_intake import _norm, _texts
            q = name or domain
            if not q:
                return False
            found = parse(await conn.attio._call(conn.attio._b.call("search-records", {"object": "companies", "query": q, "limit": 5})))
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

        eng.sourcing_engine = sourcing_mod.StartupSourcingEngine(
            unified_db, str(settings.owner_id), journal,
            exa=getattr(shared, "exa", None),
            known_check=_sourcing_known_company if conn.attio is not None else None,
            now=now, at=settings.sourcing_at, tz=settings.tz, default_limit=settings.sourcing_count,
            github_token=settings.github_token, knowledge=eng.knowledge_graph, attio=conn.attio,
            second_call=shared.second_call, sources=settings.sourcing_sources,
            canvas_sink=(lambda title, html: web_app_box["web"].chat().canvas(title, html)) if (host and settings.web_token) else None,
        )
        me.closers.append(eng.sourcing_engine.close)
        eng.instructions_extra += "\n\n" + sourcing_mod.PROMPT

        from .. import founder_graph as founder_graph_mod
        from .. import stealth_radar as stealth_radar_mod

        eng.founder_graph = founder_graph_mod.FounderIntelligenceGraph(
            unified_db, str(settings.owner_id), journal,
            knowledge=eng.knowledge_graph,
            exa=getattr(shared, "exa", None),
            attio=conn.attio,
            apps=conn.apps,
            second_call=shared.second_call,
            now=now,
        )
        eng.stealth_radar = stealth_radar_mod.StealthRadarEngine(
            unified_db, str(settings.owner_id), journal,
            founder_graph=eng.founder_graph,
            knowledge=eng.knowledge_graph,
            exa=getattr(shared, "exa", None),
            github_token=settings.github_token,
            now=now,
        )
        eng.founder_graph._stealth_radar = eng.stealth_radar
        eng.instructions_extra += "\n\n" + founder_graph_mod.PROMPT + "\n\n" + stealth_radar_mod.PROMPT

    from ..kernel.clarify import ClarifyBroker
    from ..kernel.code_mode import CodeModeBridge
    from ..kernel.core_capabilities import build_sota_registry
    from ..kernel.durable import DurableRunJournal
    from ..kernel.event_bus import EventBus
    from ..kernel.memory_consolidator import MemoryConsolidator
    from ..kernel.prefetch import SpeculativePrefetcher
    from ..kernel.task_graph import PROMPT as TASK_GRAPH_PROMPT, TaskGraphEngine
    from ..kernel.verifier import PostConditionVerifier

    eng.durable_journal = DurableRunJournal(unified_db, str(settings.owner_id), journal, now=now)
    eng.verifier = PostConditionVerifier()
    eng.task_graph = TaskGraphEngine(
        unified_db, str(settings.owner_id), journal,
        verifier=eng.verifier, durable=eng.durable_journal, receipts=eng.receipts, saas=eng.saas_control, now=now,
    )
    eng.code_mode_bridge = CodeModeBridge(
        journal, apps=conn.apps, db=unified_db, tenant_id=str(settings.owner_id),
        workspace=eng.workspace, taint=conn.gate.taint,
    )
    eng.workspace.attach_code_mode(eng.code_mode_bridge)
    eng.memory_consolidator = MemoryConsolidator(
        unified_db, str(settings.owner_id), journal,
        knowledge=eng.knowledge_graph, goals=eng.goals,
        second_call=shared.second_call, fast_model=settings.fast_model or settings.background_model,
    )
    eng.event_bus = EventBus(
        unified_db, str(settings.owner_id), journal,
        secret_token=getattr(settings, "web_token", "") or getattr(settings, "vobiz_secret", ""),
    )
    if host and getattr(getattr(shared, "door", None), "listening", False):
        me.closers.append(eng.event_bus.attach(shared.door))
    eng.prefetcher = SpeculativePrefetcher(
        unified_db, str(settings.owner_id),
        people_graph=eng.people_graph, goals=eng.goals, founder_graph=eng.founder_graph,
        life_graph=eng.life_graph,
    )
    eng.clarify_broker = ClarifyBroker()
    from ..artifacts import ArtifactStudio
    _send_file_cb = lambda entry: deliver(conn.shelf, entry, conn.files_go_to())
    eng.artifact_studio = ArtifactStudio(
        shelf=conn.shelf,
        send_file=_send_file_cb,
        journal=journal,
    )
    if conn.vc_on:
        from .. import ic_pack as ic_pack_mod
        from .. import partner_digest as partner_digest_mod
        eng.ic_pack = ic_pack_mod.ICPackEngine(
            founder_graph=eng.founder_graph,
            stealth_radar=eng.stealth_radar,
            knowledge=eng.knowledge_graph,
            exa=getattr(shared, "exa", None),
            artifacts=eng.artifact_studio,
            journal=journal,
            now=now,
        )
        eng.partner_digest = partner_digest_mod.PartnerDigestEngine(
            unified_db,
            str(settings.owner_id),
            journal,
            founder_graph=eng.founder_graph,
            stealth_radar=eng.stealth_radar,
            portfolio=conn.portfolio,
            apps=conn.apps,
            artifacts=eng.artifact_studio,
            tz=settings.tz,
            now=now,
        )
        if eng.phone_concierge is not None and eng.founder_graph is not None:
            eng.phone_concierge._founder_graph = eng.founder_graph
        eng.instructions_extra += "\n\n" + ic_pack_mod.PROMPT + "\n\n" + partner_digest_mod.PROMPT

    if eng.a2a_hub is not None and eng.founder_graph is not None:
        eng.a2a_hub._founder_graph = eng.founder_graph

    from ..kernel import capture_fanout as capture_fanout_mod
    from ..kernel import counterfactual as counterfactual_mod
    from ..kernel import debate as debate_mod
    from ..kernel import doc_audit as doc_audit_mod
    from ..kernel import microapps as microapps_mod
    from ..kernel import shadow_twin as shadow_twin_mod
    from ..kernel import skill_compiler as skill_compiler_mod
    from ..kernel import teach_task as teach_task_mod
    from ..kernel import web_watchers as web_watchers_mod

    _notify_cb = lambda text: me.notify.send(text) if me.notify is not None else asyncio.sleep(0)
    _canvas_cb = (lambda title, html: web_app_box["web"].chat().canvas(title, html)) if (host and settings.web_token) else None
    _fast_model = settings.fast_model or settings.background_model

    eng.shadow_twin = shadow_twin_mod.ShadowTwinEngine(
        unified_db, str(settings.owner_id), journal,
        apps=conn.apps, founder_graph=eng.founder_graph, life_graph=eng.life_graph,
        second_call=shared.second_call, fast_model=_fast_model,
        notify=_notify_cb, now=now,
    )
    eng.skill_compiler = skill_compiler_mod.SkillCompiler(
        unified_db, str(settings.owner_id), journal,
        toolsmith=eng.toolsmith, evolution=eng.evolution_engine,
        knowledge=eng.knowledge_graph, second_call=shared.second_call,
        fast_model=_fast_model,
        runner=conn.code_runner.run_snippet if conn.code_runner is not None else None,
        now=now,
    )
    eng.debate_engine = debate_mod.AdversarialDebateEngine(
        unified_db, str(settings.owner_id), journal,
        second_call=shared.second_call, model=settings.background_model,
        founder_graph=eng.founder_graph, stealth_radar=eng.stealth_radar,
        exa=getattr(shared, "exa", None), taint=conn.gate.taint, now=now,
    )
    eng.doc_auditor = doc_audit_mod.CrossDocAuditor(
        unified_db, str(settings.owner_id), journal,
        shelf=conn.shelf, taint=conn.gate.taint, now=now,
    )
    eng.microapps = microapps_mod.LivingMicroAppEngine(
        journal, shelf=conn.shelf, founder_graph=eng.founder_graph,
        stealth_radar=eng.stealth_radar, debate_engine=eng.debate_engine,
        doc_auditor=eng.doc_auditor,
        canvas_sink=_canvas_cb,
        send_file=_send_file_cb,
        now=now,
    )
    eng.capture_fanout = capture_fanout_mod.MultimodalCaptureEngine(
        journal, founder_graph=eng.founder_graph, life_graph=eng.life_graph,
        knowledge=eng.knowledge_graph,
        schedule=conn.schedule, apps=conn.apps, companion=eng.companion_bridge,
        exa=getattr(shared, "exa", None), shelf=conn.shelf,
        second_call=shared.second_call, fast_model=_fast_model,
        taint=conn.gate.taint, now=now,
    )
    eng.counterfactual = counterfactual_mod.CounterfactualSpatialEngine(
        unified_db, str(settings.owner_id), journal,
        decisions=conn.decisions, founder_graph=eng.founder_graph, life_graph=eng.life_graph,
        stealth_radar=eng.stealth_radar, apps=conn.apps, now=now,
    )
    eng.web_watchers = web_watchers_mod.StructuredWebWatcherEngine(
        unified_db, str(settings.owner_id), journal,
        microapps=eng.microapps, bundles=eng.action_bundles, receipts=eng.receipts,
        taint=conn.gate.taint, saas=eng.saas_control, now=now,
    )
    eng.teach_task = teach_task_mod.TeachTaskRecorder(
        unified_db, str(settings.owner_id), journal,
        skill_compiler=eng.skill_compiler, task_graph=eng.task_graph,
        receipts=eng.receipts, saas=eng.saas_control, now=now,
    )
    eng.instructions_extra += (
        "\n\n" + shadow_twin_mod.PROMPT
        + "\n\n" + skill_compiler_mod.PROMPT
        + "\n\n" + debate_mod.PROMPT
        + "\n\n" + microapps_mod.PROMPT
        + "\n\n" + capture_fanout_mod.PROMPT
        + "\n\n" + counterfactual_mod.PROMPT
        + "\n\n" + TASK_GRAPH_PROMPT
        + "\n\n" + doc_audit_mod.PROMPT
        + "\n\n" + web_watchers_mod.PROMPT
        + "\n\n" + teach_task_mod.PROMPT
    )

    from ..kernel.nightly_evolution import NightlyEvolutionDaemon
    eng.nightly_evolution = NightlyEvolutionDaemon(
        unified_db, str(settings.owner_id), journal,
        evolution=eng.evolution_engine,
        reflexion=eng.reflexion_store,
        anticipation=eng.anticipation_engine,
        apps=conn.apps,
        stealth_radar=eng.stealth_radar,
        founder_graph=eng.founder_graph,
        knowledge=eng.knowledge_graph,
        skill_compiler=eng.skill_compiler,
        tz=settings.tz,
        now=now,
    )
    if eng.evolution_engine is not None:
        eng.evolution_engine.nightly = eng.nightly_evolution
    if conn.apps is not None:
        conn.apps.on_draft_saved = eng.nightly_evolution.record_draft

    sota_registry = build_sota_registry(
        goals=eng.goals, toolsmith=eng.toolsmith, models=eng.model_router, imagine=eng.studio,
        phone=eng.phone_concierge, finance=eng.finance_desk, companion=eng.companion_bridge,
        native_browser=eng.native_browser, swarm=eng.subagent_swarm, knowledge=eng.knowledge_graph,
        canvas_sink=_canvas_cb,
        bundles=eng.action_bundles, anticipation=eng.anticipation_engine, evolution=eng.evolution_engine,
        a2a=eng.a2a_hub, places=eng.places_engine, sourcing=eng.sourcing_engine, founder_graph=eng.founder_graph,
        stealth_radar=eng.stealth_radar, ic_pack=eng.ic_pack, partner_digest=eng.partner_digest,
        reflexion=eng.reflexion_store, clarify_broker=eng.clarify_broker, workspace=eng.workspace,
        artifacts=eng.artifact_studio, shadow_twin=eng.shadow_twin, skill_compiler=eng.skill_compiler,
        debate_engine=eng.debate_engine, microapps=eng.microapps, capture_fanout=eng.capture_fanout,
        counterfactual=eng.counterfactual, life_graph=eng.life_graph, task_graph=eng.task_graph,
        doc_auditor=eng.doc_auditor, receipts=eng.receipts, voice_broker=eng.voice_broker,
        web_watchers=eng.web_watchers, teach_task=eng.teach_task,
        tainted_fn=lambda text: _after_reading(conn.gate.taint, text),
    )
    reg_handlers = {spec.name: spec.handler for spec in sota_registry.all()}

    async def _exec_bundle_step(tname: str, targs: dict) -> tuple[bool, str]:
        fn = reg_handlers.get(tname)
        if fn is None:
            return False, f"Tool {tname!r} is not available in the bundle executor."
        out = await fn(targs)
        txt = "\n".join(str(c.get("text", "")) for c in (out.get("content") or []) if isinstance(c, dict))
        return (not bool(out.get("is_error"))), txt

    eng.action_bundles._executor = _exec_bundle_step
    sota_registry.bind(conn.gate, register_rules=True)
    return eng
