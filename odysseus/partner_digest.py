"""Auto-Generated Weekly Friday Review & Sunday Night Partner Prep Engine (`PartnerDigestEngine`).

Turns Founder Intelligence Graph interactions, Stealth Radar breakouts, Portfolio health
flags, and upcoming week calendar meetings into:
  1. Friday Evening Weekly Deal & Founder Review (grouped by verdict/status)
  2. Sunday Night Partner Prep Digest + 1-page Executive PDF (via Artifact Studio)

Run history is stored idempotently in `UnifiedDB` SQLite (`partner_digest_runs`).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import secrets
from typing import Any, Callable

from .brief import PUBLIC_MAIL, _domain
from .journal import Journal
from .kernel.db import UnifiedDB
from .kernel.registry import READ, CapabilityRegistry, CapabilitySpec

PARTNER_DIGEST_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS partner_digest_runs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    iso_week TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, kind, iso_week)
);
"""

PROMPT = """[Weekly Deal Review & Partner Prep]
Use `partner_digest_run` to compile this week's Friday Review of founder interactions (`kind="friday_review"`) or the Sunday Partner Prep briefing (`kind="sunday_prep"`, optional PDF attachment) combining Founder Graph, Pre-Stealth Radar, Portfolio flags, and next week's external meetings."""


def _clean(val: Any, limit: int = 220) -> str:
    return " ".join(str(val or "").split())[:limit]


class PartnerDigestEngine:
    """Compiles Friday Weekly Founder Reviews and Sunday Night Partner Prep packages."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        founder_graph: Any = None,
        stealth_radar: Any = None,
        portfolio: Any = None,
        apps: Any = None,
        artifacts: Any = None,
        tz: str = "",
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._fg = founder_graph
        self._sr = stealth_radar
        self._portfolio = portfolio
        self._apps = apps
        self._artifacts = artifacts
        self._tz = (tz or "").strip()
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(PARTNER_DIGEST_SCHEMA_SQL)
            self._db._conn.commit()

    def _local_now(self) -> datetime:
        dt = self._now()
        if self._tz and dt.tzinfo is None:
            try:
                from zoneinfo import ZoneInfo
                return dt.replace(tzinfo=ZoneInfo(self._tz))
            except Exception:
                return dt
        return dt

    def _iso_week(self, dt: datetime | None = None) -> str:
        ref = dt or self._local_now()
        iso = ref.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"

    def build_friday_review(self, *, days: int = 7) -> dict[str, Any]:
        """Compile all founders & interactions touched in the last `days` days grouped by verdict."""
        now_dt = self._local_now()
        cutoff = (now_dt - timedelta(days=max(1, int(days or 7)))).strftime("%Y-%m-%d")
        grouped: dict[str, list[dict[str, str]]] = {}
        rows: list[dict[str, Any]] = []
        with self._db._read_conn() as conn:
            try:
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT fi.happened_at, fi.team_member, fi.verdict, fi.introducer, fi.summary, "
                        "fe.canonical_name, fe.current_company, fe.status, fe.revisit_at "
                        "FROM founder_interactions fi "
                        "JOIN founder_entities fe ON fe.id = fi.founder_id AND fe.tenant_id = fi.tenant_id "
                        "WHERE fi.tenant_id = ? AND fe.merged_into = '' AND substr(fi.happened_at, 1, 10) >= ? "
                        "ORDER BY fi.happened_at DESC LIMIT 80",
                        (self._tid, cutoff),
                    ).fetchall()
                ]
            except Exception:
                rows = []

        seen_pairs: set[tuple[str, str]] = set()
        for r in rows:
            fname = str(r.get("canonical_name") or "")
            comp = str(r.get("current_company") or "")
            verdict = str(r.get("verdict") or r.get("status") or "met").lower()
            key = (fname.lower(), verdict)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            grouped.setdefault(verdict, []).append({
                "name": fname,
                "company": comp,
                "team_member": str(r.get("team_member") or ""),
                "introducer": str(r.get("introducer") or ""),
                "revisit_at": str(r.get("revisit_at") or ""),
                "summary": _clean(r.get("summary") or "", 140),
                "date": str(r.get("happened_at") or "")[:10],
            })

        order = ("invested", "diligence", "met", "revisit", "watching", "passed")
        sections: list[str] = [f"**Weekly Deal & Founder Review ({cutoff} .. {now_dt.strftime('%Y-%m-%d')})**"]
        total = 0
        for bucket in order + tuple(k for k in grouped if k not in order):
            items = grouped.get(bucket) or []
            if not items:
                continue
            total += len(items)
            sections.append(f"\n**{bucket.title()} ({len(items)}):**")
            for it in items[:15]:
                comp_s = f" ({it['company']})" if it["company"] else ""
                who_s = f" [{it['team_member']}]" if it["team_member"] else ""
                intro_s = f" | intro: {it['introducer']}" if it["introducer"] else ""
                rev_s = f" | revisit: {it['revisit_at']}" if it["revisit_at"] else ""
                note_s = f" — {it['summary']}" if it["summary"] else ""
                sections.append(f"- **{it['name']}**{comp_s}{who_s}{intro_s}{rev_s}{note_s}")

        if total == 0:
            sections.append("No new founder interactions logged in this window.")
        return {"count": total, "grouped": grouped, "text": "\n".join(sections)}

    async def build_sunday_partner_prep(
        self,
        *,
        days: int = 7,
        deliver_pdf: bool = True,
    ) -> dict[str, Any]:
        """Compile Sunday Night Partner Prep digest + optional 1-page Executive PDF."""
        now_dt = self._local_now()
        friday = await asyncio.to_thread(self.build_friday_review, days=days)

        stealth_hits: list[dict[str, Any]] = []
        if self._sr is not None and hasattr(self._sr, "feed"):
            try:
                stealth_hits = await asyncio.to_thread(self._sr.feed, min_score=45, limit=5)
            except Exception:
                stealth_hits = []

        portfolio_flags: list[str] = []
        if self._portfolio is not None:
            try:
                data = self._portfolio._read()
                for c in sorted(data.values(), key=lambda x: str(x.get("name") or "")):
                    for fl in self._portfolio.pointed_out(c):
                        portfolio_flags.append(f"{c['name']}: {fl}")
            except Exception:
                pass

        upcoming_lines: list[str] = []
        if self._apps is not None:
            try:
                evs = await self._apps.events_between(now_dt, now_dt + timedelta(days=7)) or []
                for ev in evs:
                    if not isinstance(ev, dict) or str(ev.get("status") or "").lower() == "cancelled":
                        continue
                    atts = [a for a in (ev.get("attendees") or []) if isinstance(a, dict) and a.get("email") and not a.get("self")]
                    if not atts:
                        continue
                    st = str((ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date") or "")[:16].replace("T", " ")
                    title = _clean(ev.get("summary") or "External meeting", 70)
                    matched_info = ""
                    if self._fg is not None:
                        for a in atts[:2]:
                            em = str(a.get("email") or "").strip().lower()
                            nm = str(a.get("displayName") or "").strip()
                            dom = _domain(em)
                            h = self._fg.history(em or nm)
                            if h is None and dom and dom not in PUBLIC_MAIL:
                                h = self._fg.history(dom)
                            if h is not None:
                                ent = h["entity"]
                                matched_info = f" -> graph: {ent['canonical_name']} ({ent['status']}, {ent.get('warmest_path') or 'no path'})"
                                break
                    upcoming_lines.append(f"- {st} **{title}**{matched_info}")
                    if len(upcoming_lines) >= 8:
                        break
            except Exception:
                pass

        parts = [f"**Partner Weekly Prep — Week of {now_dt.strftime('%d %b %Y')}**\n"]
        parts.append(friday["text"])
        if stealth_hits:
            parts.append("\n**Top Pre-Stealth Breakouts:**")
            for c in stealth_hits[:5]:
                prior_s = f" (ex-{c['prior_org']})" if c.get("prior_org") else ""
                parts.append(f"- **{c['person_name']}**{prior_s} | score {c['stealth_score']}/100 [{c['stage']}: {', '.join(c['signal_types'])}]")
        if portfolio_flags:
            parts.append("\n**Portfolio Watchlist:**")
            parts.extend(f"- {pf}" for pf in portfolio_flags[:6])
        if upcoming_lines:
            parts.append("\n**Next 7 Days External Meetings:**")
            parts.extend(upcoming_lines)
        full_text = "\n".join(parts)

        pdf_note = ""
        if deliver_pdf and self._artifacts is not None:
            pdf_fn = self._artifacts.handlers().get("render_pdf")
            if pdf_fn is not None:
                try:
                    res = await pdf_fn({
                        "title": f"Partner Weekly Prep — {now_dt.strftime('%d %b %Y')}",
                        "subtitle": f"{friday['count']} founder interactions | {len(stealth_hits)} stealth leads | {len(upcoming_lines)} upcoming meetings",
                        "markdown": full_text,
                        "theme": "executive",
                        "deliver": True,
                    })
                    pdf_note = "\n".join(c["text"] for c in res.get("content") or [] if isinstance(c, dict))
                except Exception:
                    pdf_note = ""

        self._journal.write(
            "partner_digest",
            digest="sunday_prep",
            founders=friday["count"],
            stealth=len(stealth_hits),
            portfolio_flags=len(portfolio_flags),
            upcoming=len(upcoming_lines),
            pdf=bool(pdf_note),
        )
        return {
            "text": full_text,
            "pdf_result": pdf_note,
            "founders_count": friday["count"],
            "stealth_count": len(stealth_hits),
            "portfolio_flags": len(portfolio_flags),
            "upcoming_meetings": len(upcoming_lines),
        }

    def _claim_weekly_slot(self, kind: str, iso_week: str, summary: str) -> bool:
        with self._db._lock:
            cur = self._db._conn.execute(
                "INSERT OR IGNORE INTO partner_digest_runs(id, tenant_id, kind, iso_week, summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("pdr_" + secrets.token_hex(4), self._tid, kind, iso_week, summary[:200], self._now().isoformat()),
            )
            self._db._conn.commit()
            return cur.rowcount > 0

    async def tick(self, notify_fn: Any = None) -> list[str]:
        """Deliver Friday Weekly Review (Fri >=18:00) and Sunday Partner Prep (Sun >=19:00) once per ISO week."""
        now_dt = self._local_now()
        hhmm = now_dt.strftime("%H:%M")
        week = self._iso_week(now_dt)
        sender = getattr(notify_fn, "send", notify_fn)
        sent: list[str] = []

        if now_dt.weekday() == 4 and hhmm >= "18:00":
            res = await asyncio.to_thread(self.build_friday_review, days=7)
            if res["count"] > 0 and self._claim_weekly_slot("friday_review", week, f"{res['count']} founders"):
                if sender is not None:
                    await sender(res["text"])
                sent.append("friday_review")

        if now_dt.weekday() == 6 and hhmm >= "19:00":
            if self._claim_weekly_slot("sunday_prep", week, "scheduled"):
                prep = await self.build_sunday_partner_prep(days=7, deliver_pdf=True)
                if sender is not None:
                    await sender(prep["text"])
                sent.append("sunday_prep")
        return sent

    async def run_forever(self, notify_fn: Any = None, *, every_s: float = 900.0) -> None:
        await asyncio.sleep(360.0)
        while True:
            try:
                await self.tick(notify_fn)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._journal.write("error", where="partner_digest.loop", error=type(e).__name__, message=str(e)[:200])
            await asyncio.sleep(max(60.0, float(every_s)))

    def register_into(self, registry: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        del tainted_fn

        async def _run(args: dict[str, Any]) -> dict[str, Any]:
            kind = str(args.get("kind") or "sunday_prep").strip().lower()
            days = max(1, min(30, int(args.get("days") or 7)))
            if kind == "friday_review":
                out = await asyncio.to_thread(self.build_friday_review, days=days)
                return {"content": [{"type": "text", "text": out["text"]}]}
            out = await self.build_sunday_partner_prep(days=days, deliver_pdf=bool(args.get("deliver_pdf", True)))
            txt = out["text"] + (f"\n\nPDF: {out['pdf_result']}" if out.get("pdf_result") else "")
            return {"content": [{"type": "text", "text": txt}]}

        registry.register(CapabilitySpec(
            name="partner_digest_run",
            description="Compile the Weekly Friday Deal Review or Sunday Partner Prep digest (combining Founder Graph, Pre-Stealth Radar, Portfolio flags, upcoming meetings, and optional PDF).",
            schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "description": "friday_review | sunday_prep"},
                    "days": {"type": "integer", "description": "Lookback days (default 7)"},
                    "deliver_pdf": {"type": "boolean", "description": "Generate & deliver 1-page Executive PDF for sunday_prep (default true)"},
                },
            },
            handler=_run,
            risk=READ,
        ))
