"""Messaging channel adapters and notification routing for one Assistant."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..config import Settings, imessage_on, vobiz_on
from ..journal import Journal
from ..linq import Linq
from ..linq import attach as attach_linq
from ..linq import make_fetch
from ..routines import OutageAlerter
from ..telegram import TelegramChat
from ..whatsapp import WhatsApp, make_http


class FallbackChat:
    """Delivers outbound notifications via `primary` (e.g. WhatsApp), falling back cleanly to `fallback` (Telegram)."""

    def __init__(self, primary: Any, fallback: Any, journal: Journal):
        self._primary = primary
        self._fallback = fallback
        self._journal = journal
        self.channel = getattr(primary, "channel", "whatsapp")
        self.route = getattr(primary, "route", "whatsapp")

    async def send(self, text: str) -> None:
        try:
            await self._primary.send(text)
        except Exception as e:
            self._journal.write("notify_fallback", primary_route=self.route, error=type(e).__name__)
            await self._fallback.send(text)

    async def send_file(self, name: str, data: bytes | None = None, handle: str = "", kind: str = "document", caption: str = "") -> None:
        try:
            if hasattr(self._primary, "send_file"):
                await self._primary.send_file(name, data=data, handle=handle, kind=kind, caption=caption)
                return
        except Exception as e:
            self._journal.write("notify_fallback", primary_route=self.route, error=type(e).__name__, kind="file")
        if hasattr(self._fallback, "send_file"):
            await self._fallback.send_file(name, data=data, handle=handle, kind=kind, caption=caption)

    async def send_voice(self, data: bytes) -> None:
        try:
            if hasattr(self._primary, "send_voice"):
                await self._primary.send_voice(data)
                return
        except Exception as e:
            self._journal.write("notify_fallback", primary_route=self.route, error=type(e).__name__, kind="voice")
        if hasattr(self._fallback, "send_voice"):
            await self._fallback.send_voice(data)

    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
        try:
            if hasattr(self._primary, "ask"):
                await self._primary.ask(text, approval_id, thread=thread)
                return
        except Exception as e:
            self._journal.write("notify_fallback", primary_route=self.route, error=type(e).__name__, kind="ask")
        if hasattr(self._fallback, "ask"):
            await self._fallback.ask(text, approval_id, thread=thread)


@dataclass
class ChannelsBundle:
    web_app: Any
    whatsapp: Any
    telegram: Any
    vobiz: Any
    by_whatsapp: Any
    on_whatsapp: bool
    notify: Any
    outage_alerter: OutageAlerter
    imessage: Any


def build_channels(
    me: Any,
    settings: Settings,
    shared: Any,
    host: bool,
    journal: Journal,
    conn: Any,
    eng: Any,
    conversation: Any,
    web_app_box: dict[str, Any],
    line_with_a_number: Any,
) -> ChannelsBundle:
    if host and settings.web_token and getattr(getattr(shared, "door", None), "listening", False):
        from ..channels.web_app import WebAppChannel

        def _google_conn() -> dict[str, Any]:
            if conn.direct_google is not None and conn.direct_google.is_connected():
                return {"name": "Gmail & Calendar", "connected": True, "detail": "Google Native"}
            if conn.apps is not None:
                try:
                    if any(conn.apps._b.connected().values()):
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
            onboarding=eng.onboarding_concierge,
            saas=eng.saas_control,
            bundles=eng.action_bundles,
            goals=eng.goals,
            sourcing=eng.sourcing_engine,
            workspace=eng.workspace,
            memory_consolidator=eng.memory_consolidator,
            event_bus=eng.event_bus,
            proactive=getattr(conversation, "proactive", None),
            gate=conn.gate,
            voice_broker=eng.voice_broker,
            receipts=eng.receipts,
            task_graph=eng.task_graph,
            shadow_twin=eng.shadow_twin,
            microapps=eng.microapps,
            companion=eng.companion_bridge,
            web_watchers=eng.web_watchers,
            teach_task=eng.teach_task,
            public_url=settings.public_url,
            connections_provider=lambda: [
                {"name": "Telegram", "connected": True, "detail": "Primary chat channel"},
                _google_conn(),
                {"name": "Built-in browser", "connected": eng.native_browser is not None, "detail": "Persistent browser + takeover"},
                {"name": "Phone Concierge", "connected": bool(eng.phone_concierge and eng.phone_concierge.offered), "detail": "Voice calls"},
                {"name": "Cards & bank data", "connected": bool(eng.finance_desk and eng.finance_desk.offered), "detail": f"Max cap ${settings.max_card_usd:.0f}"},
                {"name": "Local Companion", "connected": bool(eng.companion_bridge and eng.companion_bridge.offered), "detail": f"{len(getattr(eng.companion_bridge, '_devices', {}))} device(s) paired"},
                {"name": "Federated A2A", "connected": eng.a2a_hub is not None, "detail": "Ed25519 /.well-known/agent.json"},
                {"name": "Web Voice & Vision", "connected": True, "detail": "Live Speech + Screen Share"},
            ],
            status_provider=lambda: {
                "runtime": settings.runtime,
                "mode": settings.mode,
                "model": settings.model,
                "spent_usd": round(conn.ledger.spent_today(), 4),
                "open_goals": len(eng.goals.list(include_closed=False)) if eng.goals is not None else 0,
                "devices": len(getattr(eng.companion_bridge, "_devices", {})) if eng.companion_bridge is not None else 0,
                "sourcing_enabled": eng.sourcing_engine is not None,
            },
        )
        me.closers.append(web_app.attach(shared.door))
    else:
        web_app = None

    whatsapp = None
    meta_http = None
    if host and settings.whatsapp_token and settings.whatsapp_phone_id and settings.whatsapp_app_secret and settings.owner_whatsapp:
        http, close_http = make_http(settings.whatsapp_token)
        meta_http = http
        whatsapp = WhatsApp(
            conversation, journal, http, phone_id=settings.whatsapp_phone_id, owner_number=settings.owner_whatsapp,
            app_secret=settings.whatsapp_app_secret, verify_token=settings.whatsapp_verify_token, owner_id=settings.owner_id,
            ids_file=settings.data_dir / "whatsapp.json", groups=lambda: getattr(shared, "groups", None),
            people=lambda: getattr(shared, "house", None), api_health=conn.api_health,
        )
        whatsapp.template, whatsapp.template_lang = settings.wa_template, settings.wa_template_lang
        me.closers.append(close_http)
    else:
        close_http = None  # noqa: F841 (closer attached above when created)

    telegram = conn.own_chat if conn.on_wa else TelegramChat(shared.bot, settings.owner_id)

    vobiz = None
    if host and vobiz_on(settings):
        from ..vobiz import Vobiz
        from ..vobiz import attach as attach_vobiz
        from ..vobiz import make_http as vobiz_http

        vobiz_meta_http = meta_http
        if settings.vobiz_meta_token:
            vobiz_meta_http, close_vobiz_meta = make_http(settings.vobiz_meta_token)
            me.closers.append(close_vobiz_meta)
        elif vobiz_meta_http is None and settings.whatsapp_token:
            vobiz_meta_http, close_meta = make_http(settings.whatsapp_token)
            me.closers.append(close_meta)
        via, close_via = vobiz_http(settings.vobiz_auth_id, settings.vobiz_auth_token)
        vobiz = Vobiz(
            conversation, journal, via, auth_id=settings.vobiz_auth_id, channel_id=settings.vobiz_channel_id,
            number=settings.vobiz_number, owner_number=settings.owner_whatsapp, secret=settings.vobiz_secret,
            owner_id=settings.owner_id, ids_file=settings.data_dir / "whatsapp.json",
            people=lambda: getattr(shared, "house", None), meta_http=vobiz_meta_http, api_health=conn.api_health,
            auto_template=settings.wa_template_auto and not settings.wa_template,
            on_delivery_failed=telegram.send if settings.notify_on == "whatsapp" else None,
        )
        vobiz.template, vobiz.template_lang = settings.wa_template, settings.wa_template_lang
        me.closers += [attach_vobiz(vobiz, shared.door), close_via]

    by_whatsapp = whatsapp or vobiz
    if host:
        shared.wa = line_with_a_number(vobiz, whatsapp) or by_whatsapp

    on_whatsapp = by_whatsapp is not None and settings.notify_on == "whatsapp"
    notify = me.notify = FallbackChat(by_whatsapp.chat(), telegram, journal) if on_whatsapp else telegram
    outage_alerter = OutageAlerter(notify.send, journal)

    imessage = None
    if host and imessage_on(settings):
        linq_http, close_linq = make_http(settings.linq_token)
        linq_fetch, close_fetch = make_fetch()
        imessage = Linq(
            conversation, journal, linq_http, number=settings.linq_number, owner_number=settings.owner_imessage,
            secret=settings.linq_secret, owner_id=settings.owner_id, state_file=settings.data_dir / "linq.json",
            fetch=linq_fetch,
        )
        me.closers += [attach_linq(imessage, shared.door), close_linq, close_fetch]

    return ChannelsBundle(
        web_app=web_app,
        whatsapp=whatsapp,
        telegram=telegram,
        vobiz=vobiz,
        by_whatsapp=by_whatsapp,
        on_whatsapp=on_whatsapp,
        notify=notify,
        outage_alerter=outage_alerter,
        imessage=imessage,
    )
