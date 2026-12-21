"""Proactive Anticipation Engine + Adaptive Attention Budgeter (`AnticipationEngine`).

Moves beyond reactive Q&A and noisy fixed crons:
  * World-signal fusion   ingests external & internal signals (flight delays, calendar clashes,
                          price drops, subscription hikes, overdue goals) and prepares concrete,
                          ready-to-execute Action Proposals BEFORE the owner asks.
  * Attention Budgeter    tracks owner approvals vs. dismissals per category in `UnifiedDB` and
                          computes a live precision threshold + daily proactive budget so low-value
                          categories are automatically quieted and high-signal alerts break through.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from typing import Any, Callable

from ..journal import Journal
from .db import UnifiedDB
from .registry import READ, CapabilityRegistry, CapabilitySpec

ANTICIPATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS anticipation_proposals (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    category TEXT NOT NULL,
    urgency REAL NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    suggested_steps_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ant_tenant ON anticipation_proposals(tenant_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS attention_stats (
    tenant_id TEXT NOT NULL,
    category TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    dismissed INTEGER NOT NULL DEFAULT 0,
    snoozed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, category)
);

CREATE TABLE IF NOT EXISTS anticipation_seen (
    tenant_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, fingerprint)
);
"""


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


class AnticipationEngine:
    """Evaluates proactive signals against an adaptive per-category Attention Budgeter."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        daily_cap: int = 5,
        quiet_hours: tuple[int, int] = (23, 7),
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._daily_cap = max(1, int(daily_cap))
        self._quiet_hours = quiet_hours
        self._now = now
        self._suppressed_recent: dict[tuple[str, str], datetime] = {}
        self._suppress_dedup_hours: float = 6.0
        with self._db._lock:
            self._db._conn.executescript(ANTICIPATE_SCHEMA_SQL)
            self._db._conn.commit()
        try:
            self.prune_old()
        except Exception:
            pass

    def prune_old(self, *, max_age_days: int = 14, suppressed_age_days: int = 2) -> int:
        """Delete stale suppressed proposals, aged resolved proposals, and expired dedup entries."""
        now_dt = self._now()
        now_s = self._stamp()
        sup_cutoff = (now_dt - timedelta(days=max(1, int(suppressed_age_days)))).replace(microsecond=0).isoformat()
        res_cutoff = (now_dt - timedelta(days=max(1, int(max_age_days)))).replace(microsecond=0).isoformat()
        with self._db._lock:
            c1 = self._db._conn.execute(
                "DELETE FROM anticipation_proposals WHERE tenant_id = ? AND status = 'suppressed' AND created_at < ?",
                (self._tid, sup_cutoff),
            ).rowcount
            c2 = self._db._conn.execute(
                "DELETE FROM anticipation_proposals WHERE tenant_id = ? AND status IN ('approved', 'dismissed', 'snoozed', 'ignored') AND updated_at < ?",
                (self._tid, res_cutoff),
            ).rowcount
            c3 = self._db._conn.execute(
                "DELETE FROM anticipation_seen WHERE tenant_id = ? AND expires_at < ?",
                (self._tid, now_s),
            ).rowcount
            self._db._conn.commit()
        return max(0, int(c1 or 0)) + max(0, int(c2 or 0)) + max(0, int(c3 or 0))

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _in_quiet_hours(self) -> bool:
        start_h, end_h = self._quiet_hours
        h = self._now().hour
        if start_h > end_h:
            return h >= start_h or h < end_h
        return start_h <= h < end_h

    def category_threshold(self, category: str) -> float:
        """Adaptive urgency threshold (0.45..0.95) derived from owner approve/dismiss history.

        Uses Beta(2 + approved, 2 + dismissed) posterior mean precision:
          - High approval rate -> low threshold (surface proactively)
          - Repeated dismissals -> high threshold (suppress noise unless critical)
        """
        cat = str(category or "general").strip().lower()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT approved, dismissed FROM attention_stats WHERE tenant_id = ? AND category = ?",
                (self._tid, cat),
            ).fetchone()
        app = int(row["approved"]) if row else 0
        dis = int(row["dismissed"]) if row else 0
        precision = (2.0 + app) / (4.0 + app + dis)
        # Map precision [0.1..0.9] -> threshold [0.95..0.45]
        return round(max(0.45, min(0.95, 1.05 - 0.65 * precision)), 3)

    def _sent_today(self) -> int:
        today = self._now().date().isoformat()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT COUNT(*) AS c FROM anticipation_proposals WHERE tenant_id = ? AND status != 'suppressed' AND created_at LIKE ?",
                (self._tid, f"{today}%"),
            ).fetchone()
        return int(row["c"]) if row else 0

    def seen_recently(self, fingerprint: str) -> bool:
        fp = str(fingerprint or "").strip()
        if not fp:
            return False
        now_s = self._stamp()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT expires_at FROM anticipation_seen WHERE tenant_id = ? AND fingerprint = ?",
                (self._tid, fp),
            ).fetchone()
        return row is not None and str(row["expires_at"]) > now_s

    def mark_seen(self, fingerprint: str, proposal_id: str, cooldown_hours: float = 24.0) -> None:
        fp = str(fingerprint or "").strip()[:180]
        if not fp:
            return
        exp = (self._now() + timedelta(hours=max(0.25, float(cooldown_hours)))).replace(microsecond=0).isoformat()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO anticipation_seen(tenant_id, fingerprint, proposal_id, expires_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, fingerprint) DO UPDATE SET proposal_id=excluded.proposal_id, expires_at=excluded.expires_at",
                (self._tid, fp, str(proposal_id or ""), exp),
            )
            self._db._conn.commit()

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM anticipation_proposals WHERE id = ? AND tenant_id = ?",
                (str(proposal_id or "").strip(), self._tid),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["suggested_steps"] = json.loads(d.pop("suggested_steps_json") or "[]")
        return d

    def snooze(self, proposal_id: str, hours: float = 3.0) -> dict[str, Any]:
        res = self.record_feedback(proposal_id, "snoozed")
        exp = (self._now() + timedelta(hours=max(0.25, float(hours)))).replace(microsecond=0).isoformat()
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE anticipation_seen SET expires_at = ? WHERE tenant_id = ? AND proposal_id = ?",
                (exp, self._tid, str(proposal_id or "").strip()),
            )
            self._db._conn.commit()
        return res

    def status_summary(self) -> dict[str, Any]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT category, approved, dismissed, snoozed FROM attention_stats WHERE tenant_id = ? ORDER BY category ASC",
                (self._tid,),
            ).fetchall()
        cats = {
            str(r["category"]): {
                "approved": int(r["approved"]),
                "dismissed": int(r["dismissed"]),
                "snoozed": int(r["snoozed"]),
                "threshold": self.category_threshold(str(r["category"])),
            }
            for r in rows
        }
        return {
            "sent_today": self._sent_today(),
            "daily_cap": self._daily_cap,
            "quiet_hours": self._quiet_hours,
            "in_quiet_hours": self._in_quiet_hours(),
            "categories": cats,
        }

    def evaluate_signal(
        self,
        category: str,
        title: str,
        summary: str,
        *,
        urgency: float = 0.7,
        suggested_steps: list[dict[str, Any]] | None = None,
        fingerprint: str = "",
        cooldown_hours: float = 24.0,
    ) -> dict[str, Any]:
        """Score an incoming world signal against the Attention Budgeter; returns proposal with status pending|suppressed|duplicate."""
        cat = str(category or "general").strip().lower()[:40]
        urg = max(0.0, min(1.0, float(urgency)))
        threshold = self.category_threshold(cat)
        fp = str(fingerprint or "").strip()[:180]
        if fp and self.seen_recently(fp):
            return {
                "id": "",
                "category": cat,
                "urgency": urg,
                "threshold": threshold,
                "title": title[:160],
                "summary": summary[:500],
                "suggested_steps": suggested_steps or [],
                "status": "duplicate",
                "suppress_reason": "duplicate",
            }
        sent = self._sent_today()
        quiet = self._in_quiet_hours() and urg < 0.95

        suppress_reason = ""
        if quiet:
            suppress_reason = "quiet_hours"
        elif sent >= self._daily_cap and urg < 0.95:
            suppress_reason = "daily_cap"
        elif urg < threshold:
            suppress_reason = f"below_threshold({urg:.2f}<{threshold:.2f})"

        if suppress_reason and fp:
            now_dt = self._now()
            last_sup = self._suppressed_recent.get((fp, suppress_reason))
            if last_sup is not None and (now_dt - last_sup) < timedelta(hours=self._suppress_dedup_hours):
                return {
                    "id": "",
                    "category": cat,
                    "urgency": urg,
                    "threshold": threshold,
                    "title": title[:160],
                    "summary": summary[:500],
                    "suggested_steps": suggested_steps or [],
                    "status": "suppressed",
                    "suppress_reason": suppress_reason,
                }
            dedup_cutoff = (now_dt - timedelta(hours=self._suppress_dedup_hours)).replace(microsecond=0).isoformat()
            with self._db._lock:
                existing_sup = self._db._conn.execute(
                    "SELECT id FROM anticipation_proposals "
                    "WHERE tenant_id = ? AND status = 'suppressed' AND category = ? AND title = ? AND created_at >= ? LIMIT 1",
                    (self._tid, cat, title[:160], dedup_cutoff),
                ).fetchone()
            if existing_sup is not None:
                self._suppressed_recent[(fp, suppress_reason)] = now_dt
                return {
                    "id": "",
                    "category": cat,
                    "urgency": urg,
                    "threshold": threshold,
                    "title": title[:160],
                    "summary": summary[:500],
                    "suggested_steps": suggested_steps or [],
                    "status": "suppressed",
                    "suppress_reason": suppress_reason,
                }

        pid = "ant_" + secrets.token_hex(4)
        ts = self._stamp()
        status = "suppressed" if suppress_reason else "pending"
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO anticipation_proposals(id, tenant_id, category, urgency, title, summary, suggested_steps_json, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, self._tid, cat, urg, title[:160], summary[:500], json.dumps(suggested_steps or [], ensure_ascii=False), status, ts, ts),
            )
            self._db._conn.commit()
        if status == "pending" and fp:
            self.mark_seen(fp, pid, cooldown_hours=cooldown_hours)
        elif suppress_reason and fp:
            self._suppressed_recent[(fp, suppress_reason)] = self._now()
            while len(self._suppressed_recent) > 512:
                self._suppressed_recent.pop(next(iter(self._suppressed_recent)))
        self._journal.write("anticipation", id=pid, category=cat, urgency=urg, status=status, reason=suppress_reason)
        return {
            "id": pid,
            "category": cat,
            "urgency": urg,
            "threshold": threshold,
            "title": title[:160],
            "summary": summary[:500],
            "suggested_steps": suggested_steps or [],
            "status": status,
            "suppress_reason": suppress_reason,
        }

    def record_feedback(self, proposal_id: str, verdict: str) -> dict[str, Any]:
        v = str(verdict or "").strip().lower()
        if v not in ("approved", "dismissed", "snoozed"):
            raise ValueError("verdict must be approved, dismissed, or snoozed.")
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT category FROM anticipation_proposals WHERE id = ? AND tenant_id = ?",
                (str(proposal_id or "").strip(), self._tid),
            ).fetchone()
            if row is None:
                raise ValueError(f"No anticipation proposal with id {proposal_id!r}.")
            cat = row["category"]
            self._db._conn.execute(
                "UPDATE anticipation_proposals SET status = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (v, self._stamp(), proposal_id, self._tid),
            )
            self._db._conn.execute(
                "INSERT INTO attention_stats(tenant_id, category, approved, dismissed, snoozed) VALUES (?, ?, 0, 0, 0) "
                "ON CONFLICT(tenant_id, category) DO NOTHING",
                (self._tid, cat),
            )
            self._db._conn.execute(
                f"UPDATE attention_stats SET {v} = {v} + 1 WHERE tenant_id = ? AND category = ?",
                (self._tid, cat),
            )
            self._db._conn.commit()
        new_thresh = self.category_threshold(cat)
        now_dt = self._now()
        cutoff = now_dt - timedelta(hours=self._suppress_dedup_hours)
        self._suppressed_recent = {k: v for k, v in self._suppressed_recent.items() if v > cutoff}
        self._journal.write("anticipation_feedback", id=proposal_id, category=cat, verdict=v, new_threshold=new_thresh)
        return {"id": proposal_id, "category": cat, "verdict": v, "new_threshold": new_thresh}

    def pending_digest(self) -> list[dict[str, Any]]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM anticipation_proposals WHERE tenant_id = ? AND status = 'pending' ORDER BY urgency DESC, created_at DESC LIMIT 10",
                (self._tid,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["suggested_steps"] = json.loads(d.pop("suggested_steps_json") or "[]")
            out.append(d)
        return out

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _digest(args: dict[str, Any]) -> dict[str, Any]:
            items = self.pending_digest()
            if not items:
                return _ok("No pending anticipatory proposals right now.")
            lines = [f"[{p['id']}] ({p['category']}, urgency={p['urgency']:.2f}) {p['title']}: {p['summary']}" for p in items]
            return _ok("\n".join(lines))

        async def _feedback(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = self.record_feedback(str(args.get("proposal_id") or ""), str(args.get("verdict") or ""))
            except ValueError as e:
                return _err(str(e))
            return _ok(f"Recorded `{res['verdict']}` for {res['id']}. Category `{res['category']}` urgency threshold is now {res['new_threshold']:.2f}.")

        registry.register(CapabilitySpec(
            name="anticipation_digest",
            description="List pending proactive anticipatory proposals surfaced by the Attention Budgeter.",
            schema={"type": "object", "properties": {}},
            handler=_digest,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="anticipation_feedback",
            description="Record owner feedback (approved, dismissed, snoozed) on a proactive proposal so the Attention Budgeter adapts its threshold.",
            schema={
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["approved", "dismissed", "snoozed"]},
                },
                "required": ["proposal_id", "verdict"],
            },
            handler=_feedback,
            risk=READ,
        ))
