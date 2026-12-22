"""Native Web Chat & Installable PWA Channel served on Odysseus's Door (`/app`, `/app/ws`).

Provides a zero-build, mobile-first dark-mode Progressive Web App with:
  * Living "Today at a Glance" Home Screen (next actions, pending /meet requests, open goals, 1-tap bundles)
  * Real-time streaming assistant replies over WebSocket (`/app/ws`) with XSS-safe Markdown rendering
  * Native interactive cards: Two-Lock Approval Cards, Editable Email Draft Cards, Time-Slot Picker Cards,
    and Action Receipts with live 1-tap Undo (Saga Rollback)
  * Collapsible Live Execution Trace inside active replies
  * Command Palette (`Ctrl+K` / `Cmd+K`) + Connections Hub drawer + Trust Ladder + 60s Life Sweep
  * Full-Duplex Voice Orb overlay (WebRTC Realtime / Browser Speech) + Live Screen/Camera Vision preview
  * Hardened fail-closed auth: requires `ODYSSEUS_WEB_TOKEN` via `POST /app/auth` (sets
    `HttpOnly; SameSite=Strict` session cookie) or `Authorization: Bearer <token>` header;
    never passes tokens in URL query strings or logs.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from ..journal import Journal

COOKIE_NAME = "odysseus_web_sid"
SESSION_TTL_S = 86400 * 7
MAX_SESSIONS = 32

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'"
    ),
}

PWA_MANIFEST = {
    "name": "Odysseus",
    "short_name": "Odysseus",
    "start_url": "/app",
    "display": "standalone",
    "background_color": "#0b0e14",
    "theme_color": "#0b0e14",
    "description": "Personal AI OS with deterministic Two-Lock approvals",
}

WEB_HTML = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")


class WebChatSession:
    """Implements the Odysseus `Chat` + `ChannelAdapter` interface over active Web PWA WebSockets."""

    name = "web"
    supports_buttons = True
    supports_files = True

    def __init__(self, sockets: set[Any], journal: Journal):
        self._sockets = sockets
        self._journal = journal

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        dead = []
        for ws in list(self._sockets):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._sockets.discard(ws)

    async def send(self, text: str) -> None:
        await self._broadcast({"type": "message", "text": str(text)})

    async def draft(self, draft_id: int, text: str) -> None:
        await self._broadcast({"type": "draft", "draft_id": int(draft_id), "text": str(text)})

    async def step(self, label: str, done: bool = False) -> None:
        await self._broadcast({"type": "step", "label": str(label)[:140], "done": bool(done)})

    async def receipt(self, title: str, summary: str, *, bundle_id: str = "", reversible: bool = False) -> None:
        await self._broadcast({
            "type": "receipt",
            "title": str(title)[:120],
            "summary": str(summary)[:400],
            "bundle_id": str(bundle_id)[:64],
            "reversible": bool(reversible),
        })

    async def draft_card(self, draft_id: str, *, to: str, subject: str, body: str) -> None:
        await self._broadcast({
            "type": "draft_card",
            "draft_id": str(draft_id)[:64],
            "to": str(to)[:200],
            "subject": str(subject)[:200],
            "body": str(body)[:4000],
        })

    async def slot_picker(self, title: str, slots: list[str]) -> None:
        await self._broadcast({
            "type": "slot_picker",
            "title": str(title)[:120],
            "slots": [str(s)[:80] for s in (slots or [])[:8]],
        })

    async def canvas(self, title: str, html: str) -> None:
        await self._broadcast({"type": "canvas", "title": str(title)[:120], "html": str(html)[:500_000]})

    async def takeover(self, session_id: str, url: str, reason: str, png_bytes: bytes = b"", *, live_view_url: str = "") -> None:
        await self._broadcast({
            "type": "takeover",
            "session_id": str(session_id),
            "url": str(url)[:400],
            "reason": str(reason)[:120],
            "image_b64": base64.b64encode(png_bytes).decode("ascii") if png_bytes else "",
            "live_view_url": str(live_view_url or "")[:400],
        })

    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
        await self._broadcast({"type": "ask", "approval_id": str(approval_id), "text": str(text), "thread": bool(thread)})

    async def send_file(self, name: str, data: bytes, caption: str = "") -> None:
        await self._broadcast({
            "type": "file",
            "name": name,
            "bytes": len(data),
            "caption": caption,
            "b64": base64.b64encode(data).decode("ascii") if len(data) <= 2 * 1024 * 1024 else "",
        })

    async def inbox_update(self, summary: dict[str, Any] | None = None) -> None:
        await self._broadcast({"type": "inbox_update", "summary": summary or {}})


class WebAppChannel:
    """Serves `/app` PWA, `/app/auth`, `/app/api/*`, `/meet/*`, `/saas/*`, and `/app/ws` behind Odysseus's Door."""

    def __init__(
        self,
        token: str,
        owner_id: int,
        conversation: Any,
        journal: Journal,
        *,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        openai_api_key: str = "",
        xai_api_key: str = "",
        voice_token_minter: Callable[[str], Any] | None = None,
        onboarding: Any = None,
        saas: Any = None,
        bundles: Any = None,
        goals: Any = None,
        sourcing: Any = None,
        workspace: Any = None,
        memory_consolidator: Any = None,
        event_bus: Any = None,
        proactive: Any = None,
        gate: Any = None,
        voice_broker: Any = None,
        receipts: Any = None,
        task_graph: Any = None,
        shadow_twin: Any = None,
        microapps: Any = None,
        companion: Any = None,
        web_watchers: Any = None,
        teach_task: Any = None,
        connections_provider: Callable[[], list[dict[str, Any]]] | None = None,
        public_url: str = "",
        clock: Callable[[], float] = time.time,
    ):
        self._token = str(token or "").strip()
        self._owner_id = int(owner_id)
        self._conversation = conversation
        self._journal = journal
        self._status_provider = status_provider
        self._openai_key = openai_api_key.strip()
        self._xai_key = xai_api_key.strip()
        self._voice_minter = voice_token_minter
        self._onboarding = onboarding
        self._saas = saas
        self._bundles = bundles
        self._goals = goals
        self._sourcing = sourcing
        self._workspace = workspace
        self._memory_consolidator = memory_consolidator
        self._event_bus = event_bus
        self._proactive = proactive
        self._gate = gate
        self._voice_broker = voice_broker
        self._receipts = receipts
        self._task_graph = task_graph
        self._shadow_twin = shadow_twin
        self._microapps = microapps
        self._companion = companion
        self._web_watchers = web_watchers
        self._teach_task = teach_task
        self._connections_provider = connections_provider
        self._public_url = str(public_url or "").rstrip("/")
        self._clock = clock
        self._sessions: dict[str, float] = {}     # sha256(session_cookie) -> expires_at
        self._sockets: set[Any] = set()
        self._chat = WebChatSession(self._sockets, journal)
        self._tasks: set[asyncio.Task] = set()

    @property
    def offered(self) -> bool:
        return bool(self._token)

    def chat(self) -> WebChatSession:
        return self._chat

    def _hash(self, val: str) -> str:
        return hashlib.sha256(val.encode("utf-8")).hexdigest()

    def _issue_session(self) -> str:
        now = self._clock()
        self._sessions = {k: exp for k, exp in self._sessions.items() if exp > now}
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=self._sessions.get)
            self._sessions.pop(oldest, None)
        sid = secrets.token_urlsafe(32)
        self._sessions[self._hash(sid)] = now + SESSION_TTL_S
        return sid

    def is_authenticated(self, request: Any) -> bool:
        if not self._token:
            return False
        auth = str(request.headers.get("Authorization") or "")
        if auth.startswith("Bearer "):
            if hmac.compare_digest(auth[7:].strip(), self._token):
                return True
        cookie = str(request.cookies.get(COOKIE_NAME) or "")
        if cookie:
            exp = self._sessions.get(self._hash(cookie), 0.0)
            if exp > self._clock():
                return True
        return False

    def attach(self, door: Any) -> Callable[[], None]:
        if door is None or not self.offered:
            return lambda: None
        unsub = [
            door.route("GET", "/app", self._handle_index),
            door.route("GET", "/app/manifest.json", self._handle_manifest),
            door.route("POST", "/app/auth", self._handle_auth),
            door.route("GET", "/app/api/status", self._handle_status),
            door.route("GET", "/app/api/today", self._handle_today),
            door.route("GET", "/app/api/inbox", self._handle_inbox),
            door.route("GET", "/app/api/workspace/files", self._handle_workspace_files),
            door.route("GET", "/app/api/receipts", self._handle_receipts),
            door.route("GET", "/app/api/mission", self._handle_mission),
            door.under("POST", "/app/api/shadow/", self._handle_shadow_dismiss) if hasattr(door, "under") else door.route("POST", "/app/api/shadow/{draft_id}/dismiss", self._handle_shadow_dismiss),
            door.route("POST", "/app/api/microapps/launch", self._handle_microapp_launch),
            door.route("GET", "/app/api/copilot/installer", self._handle_copilot_installer),
            door.route("POST", "/app/api/undo/{bundle_id}", self._handle_undo),
            door.route("POST", "/app/api/voice/session", self._handle_voice_session),
            door.route("GET", "/app/ws", self._handle_ws),
        ]
        if self._onboarding is not None:
            unsub.extend([
                door.route("GET", "/app/api/onboarding", self._handle_onboarding_get),
                door.route("POST", "/app/api/onboarding/sweep", self._handle_onboarding_sweep),
                door.route("POST", "/app/api/trust", self._handle_trust_update),
                door.route("POST", "/app/api/meet/{req_id}/decide", self._handle_meet_decide),
                door.route("GET", "/meet/{handle}", self._handle_meet_page),
                door.route("POST", "/meet/{handle}/request", self._handle_meet_request),
            ])
        if self._saas is not None:
            unsub.extend([
                door.route("POST", "/saas/signup", self._handle_saas_signup),
                door.route("POST", "/app/api/beta/signup", self._handle_saas_signup),
                door.route("GET", "/app/api/billing", self._handle_billing),
                door.route("GET", "/app/api/beta/usage", self._handle_beta_usage),
                door.route("POST", "/app/api/beta/token/rotate", self._handle_beta_rotate_token),
                door.route("POST", "/webhooks/stripe", self._handle_stripe_webhook),
            ])
            if hasattr(door, "under"):
                unsub.extend([
                    door.under("POST", "/app/api/admin/tenants/", self._handle_admin_tenant_post),
                    door.under("GET", "/app/api/admin/tenants/", self._handle_admin_tenant_audit),
                ])
            else:
                unsub.extend([
                    door.route("POST", "/app/api/admin/tenants/{tenant_id}/suspend", self._handle_admin_tenant_post),
                    door.route("POST", "/app/api/admin/tenants/{tenant_id}/reactivate", self._handle_admin_tenant_post),
                    door.route("GET", "/app/api/admin/tenants/{tenant_id}/audit", self._handle_admin_tenant_audit),
                ])
        if self._sourcing is not None:
            from ..scout_web import ScoutWeb
            unsub.extend(ScoutWeb(self._sourcing, auth_check=self.is_authenticated, journal=self._journal).attach(door))
        return lambda: [u() for u in unsub]

    async def _handle_index(self, request: Any) -> Any:
        from aiohttp import web
        return web.Response(text=WEB_HTML, content_type="text/html", headers=dict(SECURITY_HEADERS))

    async def _handle_manifest(self, request: Any) -> Any:
        from aiohttp import web
        return web.json_response(PWA_MANIFEST, headers={"Cache-Control": "no-store"})

    async def _handle_auth(self, request: Any) -> Any:
        from aiohttp import web
        if not self._token:
            return web.Response(status=403, text="web app disabled")
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")
        given = str((body or {}).get("token") or "").strip()
        if not given or not hmac.compare_digest(given, self._token):
            self._journal.write("web_app", action="auth", ok=False)
            return web.Response(status=401, text="unauthorized")
        sid = self._issue_session()
        resp = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        secure = str(request.headers.get("X-Forwarded-Proto") or request.scheme).lower() == "https"
        resp.set_cookie(COOKIE_NAME, sid, max_age=SESSION_TTL_S, httponly=True, samesite="Strict", secure=secure, path="/app")
        self._journal.write("web_app", action="auth", ok=True)
        return resp

    async def _handle_status(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        info = self._status_provider() if self._status_provider is not None else {}
        return web.json_response(info, headers={"Cache-Control": "no-store"})

    async def _handle_today(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        state = self._onboarding.get_state() if self._onboarding is not None else {"trust": {"tier": 1, "name": "Co-Pilot"}, "meet_url": ""}
        meet_reqs = [
            r for r in (self._onboarding.list_meet_requests(limit=15) if self._onboarding is not None else [])
            if r.get("status") == "pending"
        ]
        open_goals = self._goals.list(include_closed=False) if (self._goals is not None and hasattr(self._goals, "list")) else []
        recent_bundles = self._bundles.list_recent(limit=6) if (self._bundles is not None and hasattr(self._bundles, "list_recent")) else []
        connections = self._connections_provider() if self._connections_provider is not None else [
            {"name": "Web PWA & Voice", "connected": True, "detail": "Live WebSocket + Canvas"},
            {"name": "Federated A2A", "connected": True, "detail": "Ed25519 /.well-known/agent.json"},
            {"name": "Gmail & Calendar", "connected": False, "detail": "Not connected yet"},
            {"name": "Local Companion", "connected": False, "detail": "Mac / Windows desktop bridge"},
        ]
        base_url = self._public_url or "https://your-odysseus-domain"
        return web.json_response(
            {
                "trust": state.get("trust"),
                "meet_url": state.get("meet_url", ""),
                "pending_meet_requests": meet_reqs,
                "open_goals": open_goals,
                "recent_bundles": recent_bundles,
                "connections": connections,
                "companion_cmd": f"python -m odysseus.companion --url {base_url} --token $ODYSSEUS_COMPANION_TOKEN",
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_inbox(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        live_brief = (
            self._memory_consolidator.get_live_brief()
            if self._memory_consolidator is not None and hasattr(self._memory_consolidator, "get_live_brief")
            else ""
        )
        pending_approvals = []
        if self._gate is not None and hasattr(self._gate, "pending"):
            for item in (self._gate.pending() or ()):
                pending_approvals.append({
                    "id": str(getattr(item, "id", "")),
                    "text": str(getattr(item, "text", ""))[:300],
                })
        open_goals = self._goals.list(include_closed=False) if (self._goals is not None and hasattr(self._goals, "list")) else []
        proactive_obj = self._proactive or getattr(self._conversation, "proactive", None)
        proactive_offers = (
            proactive_obj.list_open_offers(limit=8)
            if proactive_obj is not None and hasattr(proactive_obj, "list_open_offers")
            else []
        )
        recent_events = (
            self._event_bus.recent_events(limit=8)
            if self._event_bus is not None and hasattr(self._event_bus, "recent_events")
            else []
        )
        return web.json_response(
            {
                "live_brief": live_brief,
                "pending_approvals": pending_approvals,
                "open_goals": open_goals,
                "proactive_offers": proactive_offers,
                "recent_events": recent_events,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_workspace_files(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._workspace is None or not hasattr(self._workspace, "list_files"):
            return web.json_response({"files": []}, headers={"Cache-Control": "no-store"})
        subdir = str(request.query.get("subdir") or "").strip()
        try:
            files = self._workspace.list_files(subdir=subdir)
        except Exception:
            return web.json_response({"error": "invalid_subdir"}, status=400, headers={"Cache-Control": "no-store"})
        return web.json_response({"files": files}, headers={"Cache-Control": "no-store"})

    async def _handle_receipts(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._receipts is None:
            return web.json_response({"receipts": [], "chain_verification": {"ok": True, "checked": 0}}, headers={"Cache-Control": "no-store"})
        try:
            lim = max(1, min(100, int(request.query.get("limit") or 25)))
        except ValueError:
            lim = 25
        items = self._receipts.list_receipts(limit=lim)
        chain = self._receipts.verify_chain(limit=max(lim, 200))
        return web.json_response({"receipts": items, "chain_verification": chain}, headers={"Cache-Control": "no-store"})

    async def _handle_mission(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        receipts = self._receipts.list_receipts(limit=15) if self._receipts is not None else []
        chain = self._receipts.verify_chain(limit=200) if self._receipts is not None else {"ok": True, "checked": 0, "head_hash": "GENESIS"}
        task_plans: list[dict[str, Any]] = []
        if self._task_graph is not None and hasattr(self._task_graph, "list_graphs"):
            for g in self._task_graph.list_graphs(limit=10):
                gid = str(g.get("graph_id") or "")
                full = self._task_graph.get_graph(gid) if (gid and hasattr(self._task_graph, "get_graph")) else None
                nodes = (full or {}).get("nodes") or []
                task_plans.append({
                    "graph_id": gid,
                    "title": str(g.get("title") or ""),
                    "status": str(g.get("status") or ""),
                    "verified_count": sum(1 for n in nodes if n.get("status") == "verified"),
                    "escalated_count": sum(1 for n in nodes if n.get("status") == "escalated"),
                    "total_count": len(nodes),
                })
        shadow_drafts = (
            self._shadow_twin.list_drafts(status="staged", limit=10)
            if self._shadow_twin is not None and hasattr(self._shadow_twin, "list_drafts")
            else []
        )
        microapp_kinds = [
            {"kind": "comparison_matrix", "label": "Comparison Matrix", "hint": "Weighted side-by-side decision tool"},
            {"kind": "trip_budget_planner", "label": "Trip Budget Planner", "hint": "Flights, lodging & daily budget"},
            {"kind": "expense_visualizer", "label": "Expense Visualizer", "hint": "Recurring spend & category breakdown"},
            {"kind": "document_audit_board", "label": "Document Audit Board", "hint": "Cross-doc contradictions & trust score"},
            {"kind": "cap_table_lab", "label": "Cap Table Lab", "hint": "Dilution, SAFE & option pool simulator"},
            {"kind": "deal_radar_board", "label": "Deal Radar Board", "hint": "Filterable founder & stealth radar"},
            {"kind": "partner_prep_brief", "label": "Partner Prep Brief", "hint": "Bull/Bear debate & kill questions"},
        ]
        if self._voice_broker is not None and hasattr(self._voice_broker, "status_snapshot"):
            voice_copilot = self._voice_broker.status_snapshot(companion=self._companion)
        else:
            voice_copilot = {
                "active_sessions": 0,
                "available_providers": ["duplex_ws"],
                "total_barge_ins": 0,
                "desktop_copilot": (
                    self._companion.hotkey_stats()
                    if self._companion is not None and hasattr(self._companion, "hotkey_stats")
                    else {"connected_devices": 0, "device_names": [], "recent_hotkey_invocations": 0}
                ),
            }
        web_watchers = (
            self._web_watchers.list_watches(limit=15)
            if self._web_watchers is not None and hasattr(self._web_watchers, "list_watches")
            else []
        )
        taught_skills = (
            self._teach_task.list_demos(limit=15)
            if self._teach_task is not None and hasattr(self._teach_task, "list_demos")
            else []
        )
        beta_quota = (
            {
                "mode": self._saas.mode,
                "billing": self._saas.billing_summary(str(self._owner_id)),
                "isolation": self._saas.audit_isolation_snapshot(str(self._owner_id)),
            }
            if self._saas is not None
            else {"mode": "selfhost", "billing": None, "isolation": None}
        )
        return web.json_response(
            {
                "receipts": receipts,
                "chain_verification": chain,
                "task_plans": task_plans,
                "shadow_drafts": shadow_drafts,
                "web_watchers": web_watchers,
                "taught_skills": taught_skills,
                "microapp_kinds": microapp_kinds,
                "voice_copilot": voice_copilot,
                "beta_quota": beta_quota,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_shadow_dismiss(self, request: Any) -> Any:
        from aiohttp import web
        prefix = "/app/api/shadow/"
        suffix = "/dismiss"
        path = str(request.path or "")
        if not (path.startswith(prefix) and path.endswith(suffix)):
            return None
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._shadow_twin is None or not hasattr(self._shadow_twin, "dismiss_draft"):
            return web.json_response({"ok": False, "error": "shadow_twin_disabled"}, status=404, headers={"Cache-Control": "no-store"})
        did = str(request.match_info.get("draft_id") or "").strip() if hasattr(request, "match_info") else ""
        if not did:
            did = path[len(prefix):-len(suffix)].strip("/")
        if not did or "/" in did:
            return web.json_response({"ok": False, "error": "missing_draft_id"}, status=400, headers={"Cache-Control": "no-store"})
        ok = bool(self._shadow_twin.dismiss_draft(did))
        return web.json_response({"ok": ok, "draft_id": did}, status=200 if ok else 404, headers={"Cache-Control": "no-store"})

    async def _handle_microapp_launch(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._microapps is None:
            return web.json_response({"error": "microapps_disabled"}, status=404, headers={"Cache-Control": "no-store"})
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400, headers={"Cache-Control": "no-store"})
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid_payload"}, status=400, headers={"Cache-Control": "no-store"})
        from ..kernel.microapps import SUPPORTED_KINDS
        kind = str(body.get("kind") or "").strip()
        if kind not in SUPPORTED_KINDS:
            return web.json_response({"error": f"unsupported_kind: {kind}"}, status=400, headers={"Cache-Control": "no-store"})
        title = str(body.get("title") or kind.replace("_", " ").title()).strip()[:120]
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        res = await self._microapps.build(kind, title, data, publish_to_canvas=False)
        return web.json_response(
            {"file_id": res.get("file_id", ""), "title": title, "kind": kind, "html": res.get("html", "")},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_copilot_installer(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        target_os = str(request.query.get("os") or "windows").strip().lower()
        base_url = (self._public_url or "https://your-odysseus-domain").replace('"', "").replace("'", "")
        if target_os in ("mac", "macos", "darwin"):
            filename = "odysseus-copilot.command"
            script = (
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'ODYSSEUS_URL="${{ODYSSEUS_PUBLIC_URL:-{base_url}}}"\n'
                'if [ -z "${ODYSSEUS_COMPANION_TOKEN:-}" ]; then\n'
                '  read -r -s -p "Enter ODYSSEUS_COMPANION_TOKEN: " ODYSSEUS_COMPANION_TOKEN\n'
                "  echo\n"
                "fi\n"
                'export ODYSSEUS_COMPANION_TOKEN\n'
                'exec python3 -m odysseus.companion --url "$ODYSSEUS_URL" --copilot --hotkey "<ctrl>+<shift>+o"\n'
            )
            ctype = "application/x-sh"
        else:
            filename = "odysseus-copilot.ps1"
            script = (
                "$ErrorActionPreference = 'Stop'\n"
                f"$url = if ($env:ODYSSEUS_PUBLIC_URL) {{ $env:ODYSSEUS_PUBLIC_URL }} else {{ '{base_url}' }}\n"
                "if (-not $env:ODYSSEUS_COMPANION_TOKEN) {\n"
                "  $sec = Read-Host -AsSecureString 'Enter ODYSSEUS_COMPANION_TOKEN'\n"
                "  $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)\n"
                "  try { $env:ODYSSEUS_COMPANION_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }\n"
                "}\n"
                'python -m odysseus.companion --url $url --copilot --hotkey "<ctrl>+<shift>+o"\n'
            )
            ctype = "text/plain"
        return web.Response(
            text=script,
            content_type=ctype,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    async def _handle_undo(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._bundles is None or not hasattr(self._bundles, "rollback"):
            return web.json_response({"ok": False, "message": "Action bundles are not enabled."}, status=404)
        bid = str(request.match_info.get("bundle_id") or "")
        ok, msg = await self._bundles.rollback(bid)
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400, headers={"Cache-Control": "no-store"})

    async def _handle_meet_decide(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        rid = str(request.match_info.get("req_id") or "")
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        try:
            updated = self._onboarding.decide_meet_request(rid, bool((body or {}).get("approved")))
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        return web.json_response({"request": updated}, headers={"Cache-Control": "no-store"})

    async def _handle_voice_session(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._voice_minter is not None:
            minted = await self._voice_minter("openai" if self._openai_key else "xai")
            return web.json_response(minted, headers={"Cache-Control": "no-store"})
        if self._voice_broker is not None:
            try:
                body = await request.json()
            except Exception:
                body = {}
            pref = str((body or {}).get("provider") or "auto") if isinstance(body, dict) else "auto"
            voice = str((body or {}).get("voice") or "verse") if isinstance(body, dict) else "verse"
            minted = await self._voice_broker.create_session(preferred_provider=pref, voice=voice)
            return web.json_response(minted, headers={"Cache-Control": "no-store"})
        if self._openai_key:
            try:
                import httpx
                async with httpx.AsyncClient(timeout=15.0) as client:
                    r = await client.post(
                        "https://api.openai.com/v1/realtime/sessions",
                        headers={"Authorization": f"Bearer {self._openai_key}", "Content-Type": "application/json"},
                        json={"model": "gpt-4o-realtime-preview", "voice": "verse"},
                    )
                    if r.status_code < 400:
                        data = r.json()
                        secret = (data.get("client_secret") or {}).get("value") or ""
                        if secret:
                            return web.json_response(
                                {"mode": "webrtc_realtime", "provider": "openai", "ephemeral_token": secret, "realtime_ready": True},
                                headers={"Cache-Control": "no-store"},
                            )
            except Exception as e:
                self._journal.write("web_app", action="voice_mint_fallback", error=type(e).__name__)
        return web.json_response(
            {"mode": "browser_speech", "ws_url": "/app/ws", "realtime_ready": True},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_onboarding_get(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        state = self._onboarding.get_state()
        ledger = self._onboarding.activity_ledger(limit=25)
        meet_reqs = self._onboarding.list_meet_requests(limit=10)
        return web.json_response(
            {"state": state, "activity_ledger": ledger, "meet_requests": meet_reqs},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_onboarding_sweep(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        try:
            body = await request.json()
        except Exception:
            body = {}
        signals = (body or {}).get("signals") if isinstance(body, dict) else None
        report = self._onboarding.run_life_sweep(signals=signals)
        return web.json_response(
            {"report": report.to_dict(), "chat_summary": report.format_chat()},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_trust_update(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")
        if not isinstance(body, dict):
            return web.Response(status=400, text="invalid payload")
        try:
            updated = self._onboarding.update_profile(
                display_name=body.get("display_name"),
                handle=body.get("handle"),
                trust_tier=body.get("trust_tier"),
                connected_apps=body.get("connected_apps"),
                approved_habits=body.get("approved_habits"),
                step=body.get("step"),
            )
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"state": updated}, headers={"Cache-Control": "no-store"})

    async def _handle_meet_page(self, request: Any) -> Any:
        from aiohttp import web
        handle = str(request.match_info.get("handle") or "")
        page = self._onboarding.render_meet_html(handle)
        if page is None:
            return web.Response(status=404, text="not found")
        return web.Response(text=page, content_type="text/html", headers=dict(SECURITY_HEADERS))

    async def _handle_meet_request(self, request: Any) -> Any:
        from aiohttp import web
        handle = str(request.match_info.get("handle") or "")
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid payload"}, status=400)
        try:
            res = self._onboarding.submit_meet_request(
                handle,
                requester_name=str(body.get("requester_name") or ""),
                requester_email=str(body.get("requester_email") or ""),
                proposed_slot=str(body.get("proposed_slot") or ""),
                topic=str(body.get("topic") or ""),
            )
        except KeyError:
            return web.json_response({"error": "unknown handle"}, status=404)
        except PermissionError as e:
            return web.json_response({"error": str(e)}, status=429)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(res, status=201, headers={"Cache-Control": "no-store"})

    def _resolve_saas_tenant_token(self, request: Any) -> dict[str, Any] | None:
        if self._saas is None:
            return None
        auth = str(request.headers.get("Authorization") or "")
        if auth.startswith("Bearer "):
            tok = auth[7:].strip()
            if tok:
                return self._saas.authenticate_token(tok)
        return None

    def _resolve_tenant_for_request(self, request: Any) -> str | None:
        if self.is_authenticated(request):
            return str(self._owner_id)
        t = self._resolve_saas_tenant_token(request)
        if t is not None:
            return str(t["tenant_id"])
        return None

    async def _handle_saas_signup(self, request: Any) -> Any:
        from aiohttp import web
        if self._saas is None or self._saas.mode != "managed":
            return web.json_response({"error": "managed signup is disabled on this self-hosted instance"}, status=403)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid payload"}, status=400)
        try:
            created = self._saas.signup(
                str(body.get("email") or ""),
                display_name=str(body.get("display_name") or ""),
                plan="free",
            )
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(created, status=201, headers={"Cache-Control": "no-store"})

    async def _handle_billing(self, request: Any) -> Any:
        from aiohttp import web
        tid = self._resolve_tenant_for_request(request)
        if tid is None:
            return web.Response(status=401, text="unauthorized")
        return web.json_response(self._saas.billing_summary(tid), headers={"Cache-Control": "no-store"})

    async def _handle_beta_usage(self, request: Any) -> Any:
        from aiohttp import web
        if self._saas is None:
            return web.json_response({"error": "saas_disabled"}, status=404, headers={"Cache-Control": "no-store"})
        tid = self._resolve_tenant_for_request(request)
        if tid is None:
            return web.Response(status=401, text="unauthorized")
        return web.json_response(
            {
                "mode": self._saas.mode,
                "tenant_id": tid,
                "billing": self._saas.billing_summary(tid),
                "isolation": self._saas.audit_isolation_snapshot(tid),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_beta_rotate_token(self, request: Any) -> Any:
        from aiohttp import web
        if self._saas is None or self._saas.mode != "managed":
            return web.json_response({"error": "managed mode is disabled on this self-hosted instance"}, status=403, headers={"Cache-Control": "no-store"})
        tenant = self._resolve_saas_tenant_token(request)
        if tenant is None:
            return web.Response(status=401, text="unauthorized")
        try:
            rot = self._saas.rotate_token(str(tenant["tenant_id"]))
        except KeyError:
            return web.json_response({"error": "unknown tenant"}, status=404, headers={"Cache-Control": "no-store"})
        return web.json_response(rot, headers={"Cache-Control": "no-store"})

    async def _handle_admin_tenant_post(self, request: Any) -> Any:
        from aiohttp import web
        prefix = "/app/api/admin/tenants/"
        path = str(request.path or "")
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix):]
        parts = [p for p in rest.split("/") if p]
        if len(parts) != 2 or parts[1] not in ("suspend", "reactivate"):
            return None
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._saas is None:
            return web.json_response({"error": "saas_disabled"}, status=404, headers={"Cache-Control": "no-store"})
        tid = str(request.match_info.get("tenant_id") or "").strip() if hasattr(request, "match_info") else ""
        if not tid:
            tid = parts[0].strip()
        action = parts[1]
        try:
            if action == "suspend":
                reason = ""
                try:
                    body = await request.json()
                    if isinstance(body, dict):
                        reason = str(body.get("reason") or "")
                except Exception:
                    pass
                out = self._saas.suspend_tenant(tid, reason=reason)
            else:
                out = self._saas.reactivate_tenant(tid)
        except KeyError:
            return web.json_response({"error": "unknown tenant"}, status=404, headers={"Cache-Control": "no-store"})
        return web.json_response({"ok": True, "action": action, "tenant": out}, headers={"Cache-Control": "no-store"})

    async def _handle_admin_tenant_audit(self, request: Any) -> Any:
        from aiohttp import web
        prefix = "/app/api/admin/tenants/"
        path = str(request.path or "")
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix):]
        parts = [p for p in rest.split("/") if p]
        if len(parts) != 2 or parts[1] != "audit":
            return None
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._saas is None:
            return web.json_response({"error": "saas_disabled"}, status=404, headers={"Cache-Control": "no-store"})
        tid = str(request.match_info.get("tenant_id") or "").strip() if hasattr(request, "match_info") else ""
        if not tid:
            tid = parts[0].strip()
        snap = self._saas.audit_isolation_snapshot(tid)
        if not snap.get("found"):
            return web.json_response({"error": "unknown tenant"}, status=404, headers={"Cache-Control": "no-store"})
        return web.json_response(snap, headers={"Cache-Control": "no-store"})

    async def _handle_stripe_webhook(self, request: Any) -> Any:
        from aiohttp import web
        raw = await request.read()
        sig = str(request.headers.get("Stripe-Signature") or "")
        try:
            res = self._saas.handle_stripe_webhook(raw, sig)
        except PermissionError as e:
            return web.json_response({"error": str(e)}, status=401)
        except (ValueError, KeyError) as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    async def _handle_ws(self, request: Any) -> Any:
        from aiohttp import WSMsgType, web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        self._sockets.add(ws)
        self._journal.write("web_app", action="connect", clients=len(self._sockets))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                mtype = data.get("type")
                if mtype == "message":
                    text = str(data.get("text") or "").strip()
                    if text:
                        task = asyncio.create_task(self._conversation.handle(self._owner_id, text, self._chat))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                elif mtype == "vision_frame":
                    b64 = str(data.get("image_b64") or "")
                    prompt = str(data.get("prompt") or "Describe what is on screen and help me.").strip()[:1000]
                    if b64:
                        try:
                            raw_img = base64.b64decode(b64)
                        except Exception:
                            raw_img = b""
                        if raw_img and len(raw_img) <= 4 * 1024 * 1024:
                            task = asyncio.create_task(
                                self._conversation.handle(self._owner_id, prompt, self._chat, images=[("image/png", raw_img)])
                            )
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
                elif mtype == "voice_start":
                    if self._voice_broker is not None:
                        pref = str(data.get("provider") or "auto")
                        voice = str(data.get("voice") or "verse")
                        sess = await self._voice_broker.create_session(preferred_provider=pref, voice=voice)
                        await ws.send_json({"type": "voice_state", "state": "listening", "session": sess})
                    else:
                        await ws.send_json({"type": "voice_state", "state": "listening", "session": {"mode": "browser_speech", "barge_in": True}})
                elif mtype == "voice_barge_in":
                    vsid = str(data.get("voice_sid") or "")
                    if self._voice_broker is not None:
                        res = self._voice_broker.handle_barge_in(vsid)
                    else:
                        res = {"ok": True, "voice_sid": vsid, "cancelled_task": False, "state": "listening"}
                    await ws.send_json({"type": "voice_state", **res})
                elif mtype == "voice_audio":
                    vsid = str(data.get("voice_sid") or "")
                    b64 = str(data.get("audio_b64") or "")
                    if self._voice_broker is not None and b64:
                        try:
                            raw_audio = base64.b64decode(b64)
                        except Exception:
                            raw_audio = b""
                        ok, transcript = await self._voice_broker.transcribe_audio_chunk(raw_audio, filename=str(data.get("filename") or "voice.webm"))
                        await ws.send_json({"type": "voice_transcript", "voice_sid": vsid, "ok": ok, "text": transcript})
                        if ok and transcript:
                            self._voice_broker.mark_turn_started(vsid)
                            task = asyncio.create_task(self._conversation.handle(self._owner_id, transcript, self._chat))
                            self._voice_broker.bind_turn_task(vsid, task)
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
                elif mtype == "voice_end":
                    vsid = str(data.get("voice_sid") or "")
                    if self._voice_broker is not None:
                        self._voice_broker.end_session(vsid)
                    await ws.send_json({"type": "voice_state", "voice_sid": vsid, "state": "ended"})
                elif mtype == "decision":
                    aid = str(data.get("approval_id") or "")
                    approved = bool(data.get("approved"))
                    thread = bool(data.get("thread"))
                    if aid:
                        line = await self._conversation.handle_decision(self._owner_id, aid, approved, thread=thread)
                        if line:
                            await ws.send_json({"type": "notice", "text": line})
        finally:
            self._sockets.discard(ws)
            self._journal.write("web_app", action="disconnect", clients=len(self._sockets))
        return ws
