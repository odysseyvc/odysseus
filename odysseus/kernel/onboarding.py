"""60-Second Onboarding Concierge, Magic First-5-Minutes Life Sweep, Visible Trust Ladder & /meet/<handle>.

Turns Odysseus from a blank chat box into an immediately delightful consumer product:
  * Guided Onboarding State  tracks zero-to-magic progress (`welcome` -> `connect` -> `sweep` -> `ready`)
                             per tenant in `UnifiedDB`.
  * 60-Second Life Sweep     read-only analysis of inbox threads, upcoming calendar events, recurring
                             charges, and open commitments that surfaces dropped balls, clashes, and
                             bill spikes — and automatically builds the user's first 1-tap Action Bundle.
  * Visible 3-Tier Trust Ladder
        Tier 1 (Co-Pilot):        Every side effect requires a 1-tap Action Bundle approval.
        Tier 2 (Chief of Staff):  Low-risk reversible routines auto-run with quiet Activity Receipts.
        Tier 3 (Autonomous):      Full routine autonomy — while MATHEMATICALLY preserving hard floors
                                  on money, phone calls, external sends, and tainted egress.
  * Viral `/meet/<handle>`   personal scheduling card for humans + Ed25519 A2A agents (sanitized,
                             proposal-only — never auto-mutates calendar without owner approval).
"""
from __future__ import annotations

import html
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable

from ..journal import Journal
from .db import UnifiedDB

ONBOARDING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS onboarding_state (
    tenant_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    handle TEXT NOT NULL DEFAULT '',
    step TEXT NOT NULL DEFAULT 'welcome',
    trust_tier INTEGER NOT NULL DEFAULT 1,
    connected_json TEXT NOT NULL DEFAULT '[]',
    habits_json TEXT NOT NULL DEFAULT '[]',
    last_sweep_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_onboarding_handle
    ON onboarding_state(handle) WHERE handle != '';

CREATE TABLE IF NOT EXISTS meet_requests (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    handle TEXT NOT NULL,
    requester_name TEXT NOT NULL,
    requester_email TEXT NOT NULL,
    proposed_slot TEXT NOT NULL,
    topic TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_meet_tenant ON meet_requests(tenant_id, created_at DESC);
"""

HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,31}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,120}\.[^@\s]{2,24}$")

HARD_FLOOR_INVARIANTS: tuple[str, ...] = (
    "money_and_virtual_cards",
    "outbound_phone_calls",
    "external_sends_to_new_people",
    "tainted_untrusted_egress",
)

TRUST_TIERS: dict[int, dict[str, Any]] = {
    1: {
        "tier": 1,
        "name": "Co-Pilot",
        "tagline": "Every change is a crisp 1-tap Action Bundle with exact preview & Saga undo.",
        "auto_reversible_routines": False,
        "hard_floors": list(HARD_FLOOR_INVARIANTS),
    },
    2: {
        "tier": 2,
        "name": "Chief of Staff",
        "tagline": "Learns your preferences and quietly handles approved low-risk routines with receipts.",
        "auto_reversible_routines": True,
        "hard_floors": list(HARD_FLOOR_INVARIANTS),
    },
    3: {
        "tier": 3,
        "name": "Autonomous (Hard-Floored)",
        "tagline": "Full daily routine autonomy while hard floors mathematically block unapproved spend, calls, or leaks.",
        "auto_reversible_routines": True,
        "hard_floors": list(HARD_FLOOR_INVARIANTS),
    },
}


@dataclass
class LifeSweepReport:
    dropped_balls: list[dict[str, Any]] = field(default_factory=list)
    calendar_clashes: list[dict[str, Any]] = field(default_factory=list)
    unanswered_invites: list[dict[str, Any]] = field(default_factory=list)
    subscription_alerts: list[dict[str, Any]] = field(default_factory=list)
    proposed_bundle: dict[str, Any] | None = None
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dropped_balls": self.dropped_balls,
            "calendar_clashes": self.calendar_clashes,
            "unanswered_invites": self.unanswered_invites,
            "subscription_alerts": self.subscription_alerts,
            "proposed_bundle": self.proposed_bundle,
            "generated_at": self.generated_at,
            "summary_counts": {
                "dropped_balls": len(self.dropped_balls),
                "calendar_clashes": len(self.calendar_clashes),
                "unanswered_invites": len(self.unanswered_invites),
                "subscription_alerts": len(self.subscription_alerts),
            },
        }

    def format_chat(self) -> str:
        """Crisp Chief-of-Staff briefing for Telegram / WhatsApp / Web chat."""
        lines = ["**60-Second Life Sweep**"]
        if self.dropped_balls:
            lines.append(f"\n**Dropped balls ({len(self.dropped_balls)})**")
            for d in self.dropped_balls[:3]:
                lines.append(f"- {d['who']}: {d['subject']} ({d['age_hours']}h waiting)")
        if self.calendar_clashes:
            lines.append(f"\n**Calendar clashes ({len(self.calendar_clashes)})**")
            for c in self.calendar_clashes[:2]:
                lines.append(f"- {c['event_a']} overlaps {c['event_b']} at {c['when']}")
        if self.unanswered_invites:
            lines.append(f"\n**Unanswered invites ({len(self.unanswered_invites)})**")
            for inv in self.unanswered_invites[:3]:
                lines.append(f"- {inv['title']} ({inv['start']}) from {inv.get('organizer') or 'organizer'}")
        if self.subscription_alerts:
            lines.append(f"\n**Recurring charges to check ({len(self.subscription_alerts)})**")
            for s in self.subscription_alerts[:2]:
                lines.append(f"- {s['merchant']}: ${s['amount_usd']:.2f} ({s['reason']})")
        if not (self.dropped_balls or self.calendar_clashes or self.unanswered_invites or self.subscription_alerts):
            lines.append("\nAll clear — no urgent dropped balls, calendar clashes, unanswered invites, or charge spikes found.")
        if self.proposed_bundle:
            lines.append(f"\n**Ready 1-Tap Bundle:** {self.proposed_bundle.get('title', 'Quick cleanup')} ({len(self.proposed_bundle.get('steps', []))} step(s))")
        return "\n".join(lines)


_AUTO_SENDER_RE = re.compile(
    r"(no-?reply|notifications?@|mailer-daemon|donotreply|"
    r"(?:newsletter|news|digest|daily|weekly|crew|editorial|editors?|updates?|marketing|promo|broadcast|announcements?|events?|webinar|community|substack|bounce)@|"
    r"@(?:[\w.-]+\.)?(?:substack\.com|beehiiv\.com|morningbrew\.com|marketingbrew\.com|techbrew\.com|emergingtechbrew\.com|"
    r"mailchimp\.com|mcsv\.net|convertkit\.com|ck\.page|buttondown\.email|ghost\.io|revue\.email|getrevue\.co|"
    r"hubspotemail\.net|klaviyomail\.com|constantcontact\.com|campaign-archive\.com|lu\.ma|luma-mail\.com|"
    r"eventbrite\.com|medium\.com|quora\.com|linkedin\.com|skimm\.com|axios\.com|stratechery\.com|"
    r"theinformation\.com|bloomberg\.com|nytimes\.com|wsj\.com|ft\.com|economist\.com)\b|"
    r"\b(?:marketing\s+brew|morning\s+brew|tech\s+brew|substack)\b)",
    re.I,
)
_ALERT_SENDER_RE = re.compile(r"\b(alerts?|security|billing|receipts?|statements?|fraud)@", re.I)
_NEWSLETTER_SUBJECT_RE = re.compile(
    r"\b(is\s+going\s+live|going\s+live\s+on|livestream|live\s+stream|new\s+episode|"
    r"podcast:|newsletter|weekly\s+digest|daily\s+digest|weekly\s+roundup|morning\s+brief|"
    r"edition\s*#?\d+|issue\s*#?\d+|webinar|a\s+whisper\s+a\s+day)\b",
    re.I,
)
_NEWSLETTER_SNIPPET_RE = re.compile(
    r"\b(unsubscribe|view\s+(?:this\s+email\s+)?in\s+(?:your\s+)?browser|"
    r"manage\s+(?:your\s+)?(?:preferences|subscriptions?)|update\s+your\s+preferences|"
    r"you\s+are\s+receiving\s+this\s+email\s+because|forwarded\s+this\s+email\?\s*subscribe|"
    r"read\s+in\s+app|open\s+in\s+app)\b",
    re.I,
)
_URGENT_ALERT_RE = re.compile(
    r"\b(urgent|asap|flight|delayed|cancelled|canceled|fraud|unauthorized|"
    r"payment\s+failed|declined|invoice|wire|deadline|expiring|action\s+required)\b",
    re.I,
)
_BULK_HEADER_NAMES = frozenset({
    "list-unsubscribe", "list-unsubscribe-post", "list-id",
    "x-substack-id", "x-mailchimp-id", "x-campaign-id", "feedback-id",
})


def _extract_headers(m: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    raw = m.get("headers") or (m.get("payload") or {}).get("headers")
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[str(k).strip().lower()] = str(v or "").strip()
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"]).strip().lower()] = str(item.get("value") or "").strip()
    return out


def _extract_snippet(m: dict[str, Any]) -> str:
    prev = m.get("preview")
    prev_body = prev.get("body", "") if isinstance(prev, dict) else (prev or "")
    raw = m.get("snippet") or prev_body or m.get("messageText") or m.get("message_text") or m.get("body") or m.get("text") or ""
    return _clean(raw, 320)


def classify_mail_deterministic(m: dict[str, Any]) -> str:
    """Return 'newsletter', 'urgent_alert', or 'candidate' using zero-cost Gmail metadata/patterns."""
    sender = _clean(m.get("sender") or m.get("from") or "", 160)
    subj = _clean(m.get("subject") or "", 200)
    snippet = _extract_snippet(m)
    labels = {str(x).upper() for x in (m.get("labelIds") or m.get("labels") or ())}
    headers = _extract_headers(m)
    urgent = bool(_URGENT_ALERT_RE.search(subj))

    if labels & {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"}:
        return "newsletter"
    if "CATEGORY_UPDATES" in labels:
        return "urgent_alert" if urgent else "newsletter"

    if any(k in headers for k in _BULK_HEADER_NAMES):
        return "urgent_alert" if urgent else "newsletter"
    prec = headers.get("precedence", "").lower()
    auto_sub = headers.get("auto-submitted", "").lower()
    if prec in ("bulk", "list", "junk") or (auto_sub and auto_sub != "no") or headers.get("x-pm-message-stream", "").lower() == "broadcast":
        return "urgent_alert" if urgent else "newsletter"

    if sender and _ALERT_SENDER_RE.search(sender):
        return "urgent_alert" if urgent else "newsletter"
    if sender and _AUTO_SENDER_RE.search(sender):
        return "newsletter"
    if _NEWSLETTER_SUBJECT_RE.search(subj) or (snippet and _NEWSLETTER_SNIPPET_RE.search(snippet)):
        return "urgent_alert" if urgent else "newsletter"
    return "candidate"


def _message_age_hours(m: dict[str, Any], now_dt: datetime) -> int:
    raw_ms = m.get("internalDate")
    if raw_ms is not None and str(raw_ms).isdigit():
        ts_dt = datetime.fromtimestamp(int(raw_ms) / 1000.0)
        return max(0, int((now_dt - ts_dt).total_seconds() // 3600))
    raw_dt = str(m.get("messageTimestamp") or m.get("date") or "").strip()
    if raw_dt:
        try:
            dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00")).replace(tzinfo=None)
            return max(0, int((now_dt - dt).total_seconds() // 3600))
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(raw_dt).replace(tzinfo=None)
            return max(0, int((now_dt - dt).total_seconds() // 3600))
        except Exception:
            pass
    return 0


async def collect_live_signals(
    apps: Any,
    finance: Any = None,
    *,
    now: Callable[[], datetime] = datetime.now,
) -> dict[str, Any]:
    """Strictly read-only live signal collector across Gmail, Google Calendar, and Finance."""
    now_dt = now()
    threads: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    unanswered_invites: list[dict[str, Any]] = []
    subscriptions: list[dict[str, Any]] = []

    if apps is not None:
        # 1. Unread primary inbox threads (skip automated mailers & newsletters)
        try:
            q = "in:inbox is:unread -category:promotions -category:social -category:forums -list:*"
            try:
                msgs = await apps.messages_for_code(q, limit=15, verbose=False)
            except TypeError:
                msgs = await apps.messages_for_code(q, limit=15)
            for m in msgs or []:
                if not isinstance(m, dict):
                    continue
                sender = _clean(m.get("sender") or m.get("from") or "", 120)
                if not sender:
                    continue
                det_kind = classify_mail_deterministic(m)
                if det_kind == "newsletter":
                    continue
                msg_id = str(m.get("messageId") or m.get("message_id") or m.get("id") or "")
                th_id = str(m.get("threadId") or m.get("thread_id") or "")
                threads.append({
                    "id": th_id or msg_id,
                    "message_id": msg_id,
                    "thread_id": th_id,
                    "from": sender,
                    "subject": _clean(m.get("subject") or "Unread thread", 120),
                    "snippet": _extract_snippet(m),
                    "labels": list(m.get("labelIds") or ()),
                    "det_kind": det_kind,
                    "age_hours": _message_age_hours(m, now_dt),
                    "needs_reply": det_kind == "candidate",
                })
        except Exception:
            pass

        # 2. Next 7 days calendar events (clashes + unanswered RSVPs) using shared daemon snapshot cache
        try:
            if hasattr(apps, "events_snapshot"):
                raw_events = await apps.events_snapshot(now_dt, back_days=2, ahead_days=7)
            else:
                raw_events = await apps.events_between(now_dt, now_dt + timedelta(days=7))
            for ev in raw_events or []:
                if not isinstance(ev, dict):
                    continue
                st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date") or ""
                en = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date") or ""
                if not (st and en):
                    continue
                title = _clean(ev.get("summary") or "Untitled event", 80)
                ev_item: dict[str, Any] = {"title": title, "start": str(st), "end": str(en)}
                if ev.get("organizer"):
                    ev_item["organizer"] = ev["organizer"]
                if ev.get("attendees"):
                    ev_item["attendees"] = ev["attendees"]
                events.append(ev_item)
                rsvp = next(
                    (str(a.get("responseStatus") or "") for a in (ev.get("attendees") or [])
                     if isinstance(a, dict) and a.get("self")),
                    "",
                )
                if rsvp == "needsAction":
                    org = ev.get("organizer") or {}
                    unanswered_invites.append({
                        "id": str(ev.get("id") or ""),
                        "title": title,
                        "start": str(st)[:16].replace("T", " "),
                        "organizer": _clean(org.get("displayName") or org.get("email") or "", 80),
                    })
        except Exception:
            pass

    if finance is not None and hasattr(finance, "subscriptions_summary"):
        try:
            sub_fn = finance.subscriptions_summary
            found = await sub_fn() if hasattr(sub_fn, "__call__") and hasattr(sub_fn, "__await__") else sub_fn()
            if isinstance(found, list):
                subscriptions.extend(found[:10])
        except Exception:
            pass

    return {
        "threads": threads,
        "events": events,
        "unanswered_invites": unanswered_invites,
        "subscriptions": subscriptions,
    }


def _clean(val: Any, limit: int = 200) -> str:
    return " ".join(str(val or "").split())[:limit]


class OnboardingConcierge:
    """Manages 60-second onboarding, read-only Life Sweep, Trust Ladder, Activity Ledger, and `/meet/<handle>`."""

    def __init__(
        self,
        db: UnifiedDB,
        journal: Journal,
        *,
        tenant_id: str = "owner",
        bundles: Any = None,
        signal_collector: Callable[[str], dict[str, Any]] | None = None,
        async_signal_collector: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
        public_url: str = "",
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._journal = journal
        self._default_tenant = str(tenant_id)
        self._bundles = bundles
        self._signal_collector = signal_collector
        self._async_signal_collector = async_signal_collector
        self._public_url = str(public_url or "").rstrip("/")
        self._now = now
        self._meet_hits: dict[str, list[float]] = {}   # per-handle rate limit window
        with self._db._lock:
            self._db._conn.executescript(ONBOARDING_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def get_state(self, tenant_id: str | None = None) -> dict[str, Any]:
        tid = str(tenant_id or self._default_tenant)
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM onboarding_state WHERE tenant_id = ?", (tid,)
            ).fetchone()
        if row is None:
            ts = self._stamp()
            with self._db._lock:
                self._db._conn.execute(
                    "INSERT OR IGNORE INTO onboarding_state(tenant_id, updated_at) VALUES (?, ?)",
                    (tid, ts),
                )
                self._db._conn.commit()
            tier = 1
            handle = ""
            display_name = ""
            step = "welcome"
            connected: list[str] = []
            habits: list[str] = []
            last_sweep: dict[str, Any] = {}
        else:
            tier = int(row["trust_tier"] or 1)
            handle = str(row["handle"] or "")
            display_name = str(row["display_name"] or "")
            step = str(row["step"] or "welcome")
            try:
                connected = json.loads(row["connected_json"] or "[]")
            except ValueError:
                connected = []
            try:
                habits = json.loads(row["habits_json"] or "[]")
            except ValueError:
                habits = []
            try:
                last_sweep = json.loads(row["last_sweep_json"] or "{}")
            except ValueError:
                last_sweep = {}

        tier_meta = TRUST_TIERS.get(tier, TRUST_TIERS[1])
        meet_url = f"{self._public_url}/meet/{handle}" if (handle and self._public_url) else (f"/meet/{handle}" if handle else "")
        return {
            "tenant_id": tid,
            "display_name": display_name,
            "handle": handle,
            "meet_url": meet_url,
            "step": step,
            "trust": tier_meta,
            "connected_apps": connected,
            "approved_habits": habits,
            "last_sweep": last_sweep,
        }

    def update_profile(
        self,
        *,
        tenant_id: str | None = None,
        display_name: str | None = None,
        handle: str | None = None,
        trust_tier: int | None = None,
        connected_apps: list[str] | None = None,
        approved_habits: list[str] | None = None,
        step: str | None = None,
    ) -> dict[str, Any]:
        tid = str(tenant_id or self._default_tenant)
        cur = self.get_state(tid)

        new_name = _clean(display_name, 80) if display_name is not None else cur["display_name"]
        new_handle = cur["handle"]
        if handle is not None:
            candidate = handle.strip().lower()
            if candidate and not HANDLE_RE.match(candidate):
                raise ValueError("Handle must be 3-32 lowercase letters, numbers, or hyphens.")
            new_handle = candidate

        new_tier = cur["trust"]["tier"]
        if trust_tier is not None:
            t_int = int(trust_tier)
            if t_int not in TRUST_TIERS:
                raise ValueError("Trust tier must be 1 (Co-Pilot), 2 (Chief of Staff), or 3 (Autonomous).")
            new_tier = t_int

        new_step = step if step in ("welcome", "connect", "sweep", "first_bundle", "ready") else cur["step"]
        new_conn = [str(a)[:40] for a in connected_apps[:20]] if connected_apps is not None else cur["connected_apps"]
        new_habits = [_clean(h, 80) for h in approved_habits[:30]] if approved_habits is not None else cur["approved_habits"]

        with self._db._lock:
            self._db._conn.execute(
                "UPDATE onboarding_state SET display_name = ?, handle = ?, step = ?, trust_tier = ?, "
                "connected_json = ?, habits_json = ?, updated_at = ? WHERE tenant_id = ?",
                (new_name, new_handle, new_step, new_tier, json.dumps(new_conn), json.dumps(new_habits), self._stamp(), tid),
            )
            self._db._conn.commit()
        self._journal.write("onboarding", action="update", tenant=tid, trust_tier=new_tier, handle=new_handle, step=new_step)
        self._db.audit(tid, "trust_tier_change", verdict=f"tier_{new_tier}", meta={"handle": new_handle, "step": new_step})
        return self.get_state(tid)

    # --- 60-Second Read-Only Life Sweep ----------------------------------------------------------

    async def run_life_sweep_async(
        self,
        *,
        tenant_id: str | None = None,
        signals: dict[str, Any] | None = None,
    ) -> LifeSweepReport:
        """Async entry point used by Telegram/WhatsApp `/sweep` to collect live read-only Gmail/Calendar signals."""
        tid = str(tenant_id or self._default_tenant)
        data = signals
        if data is None and self._async_signal_collector is not None:
            data = await self._async_signal_collector(tid)
        return self.run_life_sweep(tenant_id=tid, signals=data)

    def run_life_sweep(
        self,
        *,
        tenant_id: str | None = None,
        signals: dict[str, Any] | None = None,
    ) -> LifeSweepReport:
        """Analyze read-only inbox/calendar/billing signals and build the user's first 1-tap Action Bundle."""
        tid = str(tenant_id or self._default_tenant)
        self.get_state(tid)
        data = signals if signals is not None else (self._signal_collector(tid) if self._signal_collector is not None else {})

        # 1. Dropped balls (threads waiting for owner reply >= 24h)
        dropped: list[dict[str, Any]] = []
        for th in (data.get("threads") or []):
            if not isinstance(th, dict):
                continue
            age_h = int(th.get("age_hours") or 0)
            needs_reply = bool(th.get("needs_reply", True))
            if needs_reply and age_h >= 24:
                dropped.append({
                    "id": _clean(th.get("id") or secrets.token_hex(3), 40),
                    "who": _clean(th.get("from") or "Contact", 80),
                    "subject": _clean(th.get("subject") or "Open thread", 120),
                    "age_hours": age_h,
                })
        dropped.sort(key=lambda x: -x["age_hours"])
        dropped = dropped[:5]

        # 2. Calendar clashes (overlapping start/end ISO strings)
        events = [e for e in (data.get("events") or []) if isinstance(e, dict) and e.get("start") and e.get("end")]
        events.sort(key=lambda e: str(e["start"]))
        clashes: list[dict[str, Any]] = []
        for i in range(len(events) - 1):
            a, b = events[i], events[i + 1]
            if str(a["end"]) > str(b["start"]):
                clashes.append({
                    "event_a": _clean(a.get("title") or "Meeting A", 80),
                    "event_b": _clean(b.get("title") or "Meeting B", 80),
                    "when": _clean(b.get("start"), 40),
                })
        clashes = clashes[:3]

        # 2b. Unanswered calendar invitations (RSVP needsAction)
        unanswered_invites = [
            {
                "id": _clean(inv.get("id") or "", 64),
                "title": _clean(inv.get("title") or "Meeting", 80),
                "start": _clean(inv.get("start") or "", 40),
                "organizer": _clean(inv.get("organizer") or "", 80),
            }
            for inv in (data.get("unanswered_invites") or [])
            if isinstance(inv, dict) and inv.get("title")
        ][:3]

        # 3. Recurring charge / subscription spikes (>= 15% increase or flagged unused)
        sub_alerts: list[dict[str, Any]] = []
        for sub in (data.get("subscriptions") or []):
            if not isinstance(sub, dict):
                continue
            amt = float(sub.get("amount_usd") or 0.0)
            prev = float(sub.get("previous_usd") or amt)
            unused = bool(sub.get("unused", False))
            reason = ""
            if prev > 0 and amt >= prev * 1.15:
                pct = int(round((amt - prev) / prev * 100))
                reason = f"up {pct}% from ${prev:.2f}"
            elif unused and amt > 0:
                reason = "unused in last 60 days"
            if reason:
                sub_alerts.append({
                    "merchant": _clean(sub.get("merchant") or "Subscription", 80),
                    "amount_usd": round(amt, 2),
                    "reason": reason,
                })
        sub_alerts = sub_alerts[:3]

        # 4. Build first 1-tap Action Bundle (read-only proposal — NEVER auto-executed)
        steps: list[dict[str, Any]] = []
        if dropped:
            top = dropped[0]
            steps.append({
                "tool": "mail_draft",
                "arguments": {"to": top["who"], "subject": f"Re: {top['subject']}", "note": "Polite follow-up draft"},
                "summary": f"Draft quick reply to {top['who']} on '{top['subject']}'",
                "description": f"Draft quick reply to {top['who']} on '{top['subject']}'",
            })
        if clashes:
            c0 = clashes[0]
            steps.append({
                "tool": "calendar_propose_move",
                "arguments": {"event": c0["event_b"], "conflict_with": c0["event_a"]},
                "summary": f"Propose clean slot to resolve overlap ({c0['event_a']} / {c0['event_b']})",
                "description": f"Propose clean slot to resolve overlap between {c0['event_a']} and {c0['event_b']}",
            })
        if unanswered_invites and len(steps) < 4:
            inv0 = unanswered_invites[0]
            steps.append({
                "tool": "goal_create",
                "arguments": {"title": f"RSVP to {inv0['title']}", "objective": f"Confirm attendance for {inv0['title']} ({inv0['start']})"},
                "summary": f"Review and RSVP to '{inv0['title']}' ({inv0['start']})",
                "description": f"Review and RSVP to '{inv0['title']}' ({inv0['start']})",
            })
        if sub_alerts:
            s0 = sub_alerts[0]
            steps.append({
                "tool": "goal_create",
                "arguments": {"title": f"Review {s0['merchant']} charge", "objective": f"Audit or cancel {s0['merchant']} (${s0['amount_usd']:.2f}, {s0['reason']})"},
                "summary": f"Track review/cancellation of {s0['merchant']} (${s0['amount_usd']:.2f})",
                "description": f"Track review/cancellation of {s0['merchant']} (${s0['amount_usd']:.2f})",
            })

        proposed_bundle: dict[str, Any] | None = None
        if steps:
            if self._bundles is not None and hasattr(self._bundles, "propose"):
                try:
                    b = self._bundles.propose("First-5-Minutes Cleanup Bundle", steps)
                    proposed_bundle = b
                except Exception:
                    proposed_bundle = {"id": "preview_" + secrets.token_hex(3), "title": "First-5-Minutes Cleanup Bundle", "steps": steps, "status": "proposed"}
            else:
                proposed_bundle = {"id": "preview_" + secrets.token_hex(3), "title": "First-5-Minutes Cleanup Bundle", "steps": steps, "status": "proposed"}

        report = LifeSweepReport(
            dropped_balls=dropped,
            calendar_clashes=clashes,
            unanswered_invites=unanswered_invites,
            subscription_alerts=sub_alerts,
            proposed_bundle=proposed_bundle,
            generated_at=self._stamp(),
        )
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE onboarding_state SET step = ?, last_sweep_json = ?, updated_at = ? WHERE tenant_id = ?",
                ("first_bundle" if proposed_bundle else "ready", json.dumps(report.to_dict()), self._stamp(), tid),
            )
            self._db._conn.commit()
        self._db.audit(tid, "life_sweep", verdict="ok", meta=report.to_dict()["summary_counts"])
        self._journal.write("onboarding", action="life_sweep", tenant=tid, **report.to_dict()["summary_counts"])
        return report

    # --- Activity Ledger (Transparent Trust Receipts) --------------------------------------------

    def activity_ledger(self, tenant_id: str | None = None, *, limit: int = 25) -> list[dict[str, Any]]:
        tid = str(tenant_id or self._default_tenant)
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT id, ts, kind, tool, verdict, cost_usd, meta_json FROM audit_log "
                "WHERE tenant_id = ? ORDER BY ts DESC LIMIT ?",
                (tid, max(1, min(100, int(limit)))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except ValueError:
                meta = {}
            out.append({
                "id": r["id"],
                "ts": float(r["ts"]),
                "kind": r["kind"],
                "tool": r["tool"],
                "verdict": r["verdict"],
                "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                "meta": meta,
            })
        return out

    # --- Viral Personal Agent Link (`/meet/<handle>`) --------------------------------------------

    def lookup_handle(self, handle: str) -> dict[str, Any] | None:
        h = str(handle or "").strip().lower()
        if not HANDLE_RE.match(h):
            return None
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT tenant_id, display_name, handle FROM onboarding_state WHERE handle = ?", (h,)
            ).fetchone()
        return dict(row) if row else None

    def submit_meet_request(
        self,
        handle: str,
        *,
        requester_name: str,
        requester_email: str,
        proposed_slot: str,
        topic: str,
    ) -> dict[str, Any]:
        """Accept a sanitized, rate-limited scheduling proposal for `/meet/<handle>` (never auto-books)."""
        owner = self.lookup_handle(handle)
        if owner is None:
            raise KeyError(f"Unknown handle: {handle}")
        h = owner["handle"]
        now_ts = time.time()
        window = [t for t in self._meet_hits.get(h, []) if now_ts - t < 3600]
        if len(window) >= 15:
            raise PermissionError("Too many scheduling requests right now. Please try again later.")
        window.append(now_ts)
        self._meet_hits[h] = window

        name = _clean(requester_name, 80)
        email = str(requester_email or "").strip().lower()[:160]
        slot = _clean(proposed_slot, 100)
        clean_topic = _clean(topic, 240)
        if not name or not EMAIL_RE.match(email) or not slot:
            raise ValueError("Please provide your name, a valid email address, and a preferred time slot.")

        rid = "meet_" + secrets.token_hex(4)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO meet_requests(id, tenant_id, handle, requester_name, requester_email, proposed_slot, topic, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (rid, owner["tenant_id"], h, name, email, slot, clean_topic, ts),
            )
            self._db._conn.commit()
        self._db.audit(owner["tenant_id"], "meet_request", tool="meet_link", verdict="pending", meta={"id": rid, "from": email})
        return {
            "id": rid,
            "handle": h,
            "status": "pending_owner_approval",
            "message": f"Sent to {owner['display_name'] or h}'s Odysseus assistant for approval.",
        }

    def list_meet_requests(self, tenant_id: str | None = None, *, limit: int = 20) -> list[dict[str, Any]]:
        tid = str(tenant_id or self._default_tenant)
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM meet_requests WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                (tid, max(1, min(100, int(limit)))),
            ).fetchall()
        return [dict(r) for r in rows]

    def decide_meet_request(self, request_id: str, approved: bool, *, tenant_id: str | None = None) -> dict[str, Any]:
        """Approve or decline a pending `/meet/<handle>` scheduling request."""
        tid = str(tenant_id or self._default_tenant)
        rid = str(request_id or "").strip()
        new_status = "approved" if approved else "declined"
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM meet_requests WHERE id = ? AND tenant_id = ?", (rid, tid)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown scheduling request: {rid}")
            self._db._conn.execute(
                "UPDATE meet_requests SET status = ? WHERE id = ? AND tenant_id = ?",
                (new_status, rid, tid),
            )
            self._db._conn.commit()
        self._db.audit(tid, "meet_decision", tool="meet_link", verdict=new_status, meta={"id": rid})
        out = dict(row)
        out["status"] = new_status
        return out

    def render_meet_html(self, handle: str) -> str | None:
        owner = self.lookup_handle(handle)
        if owner is None:
            return None
        display = html.escape(owner["display_name"] or owner["handle"])
        h_esc = html.escape(owner["handle"])
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meet with {display} — Odysseus</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;min-height:100dvh;display:grid;place-items:center;background:#0b0e14;color:#e6edf7;font:15px/1.5 system-ui,-apple-system,sans-serif;padding:16px}}
  .box{{width:min(440px,100%);background:#131924;border:1px solid #243044;border-radius:16px;padding:24px;display:flex;flex-direction:column;gap:12px}}
  h1{{margin:0;font-size:20px}} p{{margin:0;color:#8b9bb4;font-size:14px}}
  code{{white-space:nowrap;background:#0b0e14;padding:1px 5px;border-radius:4px;font-size:13px;color:#cbd5e1}}
  input,textarea{{width:100%;padding:10px 12px;border-radius:8px;border:1px solid #243044;background:#0b0e14;color:#e6edf7;font-size:14px}}
  button{{padding:11px 16px;border:none;border-radius:9px;background:#5b8cff;color:#fff;font-weight:700;cursor:pointer}}
  .badge{{font-size:12px;color:#93c5fd;background:#1c2536;border:1px solid #243044;padding:4px 10px;border-radius:999px;align-self:flex-start}}
  .foot{{font-size:12px;color:#64748b;text-align:center;margin-top:4px}}
</style></head><body>
<div class="box">
  <span class="badge">Odysseus Agent Link · A2A Ready</span>
  <h1>Schedule with {display}</h1>
  <p>Propose a time below—or point your AI assistant at <code>/.well-known/agent.json</code> to negotiate directly.</p>
  <form id="f">
    <div style="display:flex;flex-direction:column;gap:10px">
      <input name="name" placeholder="Your name" required>
      <input name="email" type="email" placeholder="Your email" required>
      <input name="slot" placeholder="Preferred time (e.g. Thu 3pm IST / 10:30am CET)" required>
      <textarea name="topic" rows="2" placeholder="What should we cover?"></textarea>
      <button type="submit">Send Scheduling Request</button>
    </div>
  </form>
  <div id="msg" style="font-size:13px;color:#86efac"></div>
  <div class="foot">Powered by Odysseus · Built for humans &amp; agents</div>
</div>
<script>
document.getElementById('f').onsubmit=async e=>{{
  e.preventDefault(); const fd=new FormData(e.target);
  const r=await fetch('/meet/{h_esc}/request',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{
    requester_name:fd.get('name'),requester_email:fd.get('email'),proposed_slot:fd.get('slot'),topic:fd.get('topic')
  }})}});
  const d=await r.json();
  document.getElementById('msg').textContent=r.ok?d.message:(d.error||'Could not send request.');
}};
</script></body></html>"""
