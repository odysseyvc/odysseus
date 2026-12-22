"""8am WhatsApp Morning Brief Engine with 1-tap action buttons.

Sends a crisp <=5-bullet daily brief (today's meetings, urgent unread threads needing reply,
calendar clashes, active goals, open loops) with 3 interactive 1-tap buttons:
  1. Draft replies
  2. Prep next call
  3. Clear noise
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import secrets
import time
from typing import Any, Callable

from ..journal import Journal
from .onboarding import collect_live_signals


def _short_time(raw: str) -> str:
    s = str(raw or "").strip()
    if "T" in s and len(s) >= 16:
        return s[11:16]
    return s[:16]


class MorningBriefEngine:
    """Builds and delivers a concise WhatsApp Morning Brief with 1-tap follow-up actions."""

    BUTTONS: tuple[str, ...] = ("Draft replies", "Prep next call", "Clear noise")

    def __init__(
        self,
        apps: Any,
        finance: Any,
        goals: Any,
        owed: Any,
        journal: Journal,
        *,
        now: Callable[[], datetime] = datetime.now,
        at: str = "08:00",
        tz: str = "",
        people_graph: Any = None,
        founder_graph: Any = None,
        life_graph: Any = None,
        stealth_radar: Any = None,
        shadow_twin: Any = None,
        counterfactual: Any = None,
    ):
        self._apps = apps
        self._finance = finance
        self._goals = goals
        self._owed = owed
        self._journal = journal
        self._now = now
        self._at = (at or "08:00").strip()
        self._tz = (tz or "").strip()
        self._people_graph = people_graph
        self._founder_graph = founder_graph
        self._life_graph = life_graph
        self._stealth_radar = stealth_radar
        self._shadow_twin = shadow_twin
        self._counterfactual = counterfactual
        self._offers: dict[str, dict[str, Any]] = {}
        self._last_sent_day: str = ""
        self._retry_after_ts: float = 0.0

    def _local_now(self) -> datetime:
        dt = self._now()
        if self._tz and dt.tzinfo is None:
            try:
                from zoneinfo import ZoneInfo
                return dt.replace(tzinfo=ZoneInfo(self._tz))
            except Exception:
                return dt
        return dt

    async def build_brief(self) -> dict[str, Any]:
        """Collect read-only signals across Calendar, Gmail, Goals, and Owed into <=5 crisp bullets."""
        now_dt = self._local_now()
        signals = await collect_live_signals(self._apps, self._finance, now=self._now)
        threads = list(signals.get("threads") or [])
        all_events = list(signals.get("events") or [])
        unanswered = list(signals.get("unanswered_invites") or [])

        # Optionally enrich PeopleGraphIndexer from live signals (best-effort)
        if self._people_graph is not None:
            try:
                if threads and hasattr(self._people_graph, "ingest_mail_headers"):
                    self._people_graph.ingest_mail_headers(threads)
                if all_events and hasattr(self._people_graph, "ingest_calendar_events"):
                    self._people_graph.ingest_calendar_events(all_events)
            except Exception:
                pass

        today_prefix = now_dt.date().isoformat()
        todays_events = [e for e in all_events if str(e.get("start") or "").startswith(today_prefix)]
        # Compute simple overlaps among today's events
        clashes_count = len(unanswered)
        sorted_today = sorted(todays_events, key=lambda e: str(e.get("start") or ""))
        for a, b in zip(sorted_today, sorted_today[1:]):
            if str(a.get("end") or "") > str(b.get("start") or ""):
                clashes_count += 1

        active_goals = []
        if self._goals is not None and hasattr(self._goals, "list"):
            try:
                active_goals = list(self._goals.list(include_closed=False) or [])
            except Exception:
                active_goals = []

        open_loops = []
        if self._owed is not None and hasattr(self._owed, "open"):
            try:
                open_loops = list(self._owed.open() or [])
            except Exception:
                open_loops = []

        bullets: list[str] = []
        if sorted_today:
            summary = ", ".join(f"{_short_time(e['start'])} {e['title']}" for e in sorted_today[:3])
            more = f" (+{len(sorted_today) - 3} more)" if len(sorted_today) > 3 else ""
            bullets.append(f"- **Today ({len(sorted_today)}):** {summary}{more}")
        else:
            bullets.append("- **Calendar:** Clear today.")

        if threads:
            top_mail = ", ".join(f"{t['from'].split('<')[0].strip()} ({t['subject'][:40]})" for t in threads[:2])
            bullets.append(f"- **Needs reply ({len(threads)}):** {top_mail}")

        if clashes_count:
            bullets.append(f"- **Schedule flags ({clashes_count}):** {len(unanswered)} unanswered invite(s), overlaps checked.")

        if active_goals:
            bullets.append(f"- **Active goal:** {active_goals[0].get('title', 'Goal')} ({len(active_goals)} active)")

        if open_loops and len(bullets) < 5:
            bullets.append(f"- **Open loops ({len(open_loops)}):** {open_loops[0].get('what') or open_loops[0].get('who') or 'Pending'}")

        if len(bullets) < 5:
            vc_parts: list[str] = []
            if self._founder_graph is not None and hasattr(self._founder_graph, "recall"):
                try:
                    due = self._founder_graph.recall("", revisit_due=True, limit=2)
                    if due:
                        vc_parts.append(f"{len(due)} founder revisit(s) due ({due[0]['canonical_name']})")
                except Exception:
                    pass
            if self._stealth_radar is not None and hasattr(self._stealth_radar, "feed"):
                try:
                    top_st = self._stealth_radar.feed(min_score=65, limit=2)
                    if top_st:
                        vc_parts.append(f"stealth breakout: {top_st[0]['person_name']} ({top_st[0]['stealth_score']}/100)")
                except Exception:
                    pass
            if vc_parts:
                bullets.append("- **Deal radar:** " + "; ".join(vc_parts))

        shadow_drafts_count = 0
        if self._shadow_twin is not None and hasattr(self._shadow_twin, "list_drafts"):
            try:
                staged = self._shadow_twin.list_drafts(status="staged", limit=3) or []
                shadow_drafts_count = len(staged)
                if staged and len(bullets) < 5:
                    top_sd = staged[0]
                    who = str(top_sd.get("sender_name") or top_sd.get("sender_email") or "Contact").strip()
                    subj = str(top_sd.get("subject") or "").strip()[:42]
                    bullets.append(f"- **Shadow drafts ({len(staged)}):** {who} ({subj}) ready in Gmail Drafts.")
            except Exception:
                pass

        if len(bullets) < 5 and self._life_graph is not None and hasattr(self._life_graph, "recall"):
            try:
                due_l = self._life_graph.recall("", follow_up_due=True, limit=2) or []
                if due_l:
                    bullets.append(f"- **Follow-ups due ({len(due_l)}):** {due_l[0]['canonical_name']}" + (f" ({due_l[0].get('organization')})" if due_l[0].get("organization") else ""))
            except Exception:
                pass

        travel_matches_count = 0
        if self._counterfactual is not None and all_events:
            try:
                from .counterfactual import extract_travel_destinations
                if extract_travel_destinations(all_events):
                    tscan = await self._counterfactual.travel_serendipity_scan(events=all_events, limit=3)
                    tmatches = list((tscan or {}).get("matches") or [])
                    travel_matches_count = len(tmatches)
                    if tmatches and len(bullets) < 5:
                        city = str(tmatches[0].get("city") or "destination")
                        names = ", ".join(str(m.get("name") or "") for m in tmatches[:2] if m.get("name"))
                        bullets.append(f"- **Travel radar ({city}):** catch up with {names}.")
            except Exception:
                pass

        bullets = bullets[:5]
        header = f"**Morning Brief — {now_dt.strftime('%a %d %b')}**"
        next_meeting = sorted_today[0] if sorted_today else None
        return {
            "text": header + "\n" + "\n".join(bullets),
            "next_meeting": next_meeting,
            "unread_count": len(threads),
            "clashes_count": clashes_count,
            "today_events": len(sorted_today),
            "goals_count": len(active_goals),
            "open_loops_count": len(open_loops),
            "shadow_drafts_count": shadow_drafts_count,
            "travel_matches_count": travel_matches_count,
            "date": today_prefix,
        }

    async def send_brief(self, chat: Any) -> str:
        """Build and send today's Morning Brief to `chat` with interactive 1-tap buttons if supported."""
        brief = await self.build_brief()
        offer_id = "mb_" + secrets.token_hex(4)
        self._offers[offer_id] = {
            "next_meeting": brief.get("next_meeting"),
            "unread_count": brief.get("unread_count", 0),
            "created": brief.get("date", ""),
        }
        if len(self._offers) > 20:
            oldest = next(iter(self._offers))
            self._offers.pop(oldest, None)

        if hasattr(chat, "choose"):
            await chat.choose(brief["text"], offer_id, list(self.BUTTONS))
        else:
            await chat.send(brief["text"])
        self._journal.write(
            "morning_brief",
            events=brief["today_events"],
            unread=brief["unread_count"],
            clashes=brief["clashes_count"],
        )
        return brief["text"]

    def prompt_for_choice(self, offer_id: str, index: int) -> tuple[str, str] | None:
        """Resolve a Morning Brief 1-tap button into `(prompt_to_run, ack_label)`."""
        offer = self._offers.pop(offer_id, None)
        if offer is None:
            return None
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return None
        if idx == 0:
            return (
                "Check my primary unread emails that genuinely need a human reply and draft crisp replies for my approval.",
                "Drafting replies for your unread threads...",
            )
        if idx == 1:
            nxt = offer.get("next_meeting")
            title = nxt.get("title") if isinstance(nxt, dict) else ""
            target = f'"{title}"' if title else "my next external meeting today"
            return (
                f"Prep me in 5 crisp bullets for {target}: who is attending, last email thread, open loops, and 1 sharp question.",
                f"Preparing brief for {target}...",
            )
        if idx == 2:
            return (
                "Scan my recent unread automated newsletters, receipts, and notification noise in inbox and propose archiving them.",
                "Scanning inbox noise to archive...",
            )
        return None

    async def run_forever(self, chat: Any, every_s: float = 300.0) -> None:
        """Deliver the Morning Brief once per day at or after `self._at` (HH:MM) with transient retry cooldown."""
        while True:
            try:
                now_dt = self._local_now()
                today = now_dt.date().isoformat()
                now_m = time.monotonic()
                if self._at != "off" and self._last_sent_day != today and now_dt.strftime("%H:%M") >= self._at and now_m >= self._retry_after_ts:
                    await self.send_brief(chat)
                    self._last_sent_day = today
                    self._retry_after_ts = 0.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._retry_after_ts = time.monotonic() + 3600.0
                self._journal.write("error", where="morning_brief.tick", error=type(e).__name__, message=str(e)[:200])
            await asyncio.sleep(max(10.0, float(every_s)))
