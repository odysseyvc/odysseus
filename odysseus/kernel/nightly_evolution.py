"""Nightly Self-Improvement & Compounding Loop (`NightlyEvolutionDaemon`).

Closes the daily adaptation loop inside Odysseus across 5 compounding loops:
  1. Draft-vs-Sent Voice Learner    diffs staged Gmail drafts against final sent emails to extract owner style edits
  2. Implicit Correction Detector   captures fast (<180s) follow-up corrections ("too long", "wrong thread", "no, I meant...")
  3. Proactive Engagement Feedback  expires unacted proactive cards (>24h open) and calibrates Attention Budgeter stats
  4. Deal-Conversion Backtesting    re-weights StealthRadar signal types from actual Founder Graph funnel conversions
  5. Nightly Sleep-Cycle Daemon     consolidates repeated Reflexion lessons (>=2 hits) into verified Upgrade Candidates
                                    (gated by static safety + 100% regression eval pass, never bypassing Gate floors)
                                    and tracks a 7-day Compounding Health Scorecard
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from difflib import SequenceMatcher
import hashlib
import json
import re
import secrets
from typing import Any, Callable
from zoneinfo import ZoneInfo

from ..journal import Journal
from .db import UnifiedDB
from .reflexion import sanitize_lesson
from .scorecard import compute_journal_scorecard

NIGHTLY_EVOLUTION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS draft_voice_snapshots (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    to_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    draft_body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    compared_at TEXT NOT NULL DEFAULT '',
    edit_distance REAL,
    style_notes_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_dvs_tenant_pending ON draft_voice_snapshots(tenant_id, compared_at, created_at DESC);

CREATE TABLE IF NOT EXISTS daily_health_metrics (
    day TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    ttft_p50 REAL NOT NULL DEFAULT 0.0,
    total_p50 REAL NOT NULL DEFAULT 0.0,
    total_p90 REAL NOT NULL DEFAULT 0.0,
    delivery_pct REAL NOT NULL DEFAULT 100.0,
    approvals_per_task REAL NOT NULL DEFAULT 0.0,
    proactive_engagement_pct REAL,
    draft_edit_distance REAL,
    reflexion_promoted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, day)
);

CREATE TABLE IF NOT EXISTS nightly_runs (
    tenant_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, run_date)
);
"""

_FORMAL_GREET_RE = re.compile(r"\b(dear\b|hope this finds you well|best regards|warm regards|sincerely|kindly revert)\b", re.I)
_BULLET_LINE_RE = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])\s+", re.M)

_BARE_REPLY_RE = re.compile(r"^(?:yes|no|ok|okay|y|n|sure|thanks|thank you|cool|great|done|stop|approve|decline)[.! ]*$", re.I)
_TOO_LONG_RE = re.compile(r"\b(too\s+long|too\s+verbose|way\s+too\s+much|shorter|keep\s+it\s+(?:brief|short)|too\s+many\s+words)\b", re.I)
_WRONG_MAIL_RE = re.compile(r"\b(wrong\s+(?:thread|email|mail|account|inbox)|different\s+(?:inbox|account|mailbox)|other\s+(?:mailbox|account|inbox))\b", re.I)
_MISMATCH_RE = re.compile(r"(?:\bno,?\s*i\s+meant\b|\bactually\s+i\s+meant\b|\bnot\s+that\s+one\b|\bi\s+asked\s+for\b|\byou\s+missed\b)", re.I)
_NOISE_RE = re.compile(r"\b(stop\s+sending|don'?t\s+alert|too\s+noisy|not\s+useful|skip\s+(?:these|those)\s+alerts)\b", re.I)


def _scrub(text: str) -> str:
    try:
        from ..apps import hide_secrets
        return hide_secrets(str(text or ""))
    except Exception:
        return str(text or "")


def _clean_line(text: str, limit: int = 220) -> str:
    return " ".join(_scrub(text).split())[:limit]


def detect_implicit_correction(
    user_text: str,
    *,
    seconds_since_last_reply: float | None,
) -> tuple[str, str] | None:
    """Detect high-precision implicit owner corrections sent within 180s of a reply."""
    if seconds_since_last_reply is None or seconds_since_last_reply < 0 or seconds_since_last_reply > 180:
        return None
    raw = str(user_text or "").strip()
    if len(raw) < 8 or raw.startswith("/") or _BARE_REPLY_RE.match(raw):
        return None
    if _TOO_LONG_RE.search(raw):
        return ("reply-style", "Keep responses tighter, scannable, and noticeably more concise.")
    if _WRONG_MAIL_RE.search(raw):
        return ("mail-routing", "Check all connected mailboxes and confirm the exact thread before answering mail queries.")
    if _NOISE_RE.search(raw):
        return ("proactive-noise", "Raise conviction threshold and suppress low-signal proactive notifications.")
    if _MISMATCH_RE.search(raw):
        cleaned = _clean_line(raw, 160)
        return ("task-alignment", f"Owner clarified intent after mismatch: {cleaned}")
    return None


def extract_draft_style_lessons(draft_body: str, sent_body: str) -> tuple[float, list[str]]:
    """Compute normalized edit distance [0..1] and deterministic voice style lessons."""
    d_norm = " ".join(str(draft_body or "").split())
    s_norm = " ".join(str(sent_body or "").split())
    if not d_norm or not s_norm:
        return 0.0, []
    ratio = SequenceMatcher(None, d_norm.lower(), s_norm.lower()).ratio()
    edit_distance = round(max(0.0, min(1.0, 1.0 - ratio)), 3)
    lessons: list[str] = []
    if len(s_norm) <= len(d_norm) * 0.70 and len(d_norm) - len(s_norm) >= 25:
        lessons.append("Keep email drafts noticeably shorter and tighter.")
    if _FORMAL_GREET_RE.search(d_norm) and not _FORMAL_GREET_RE.search(s_norm):
        lessons.append("Skip stiff/formal email greetings and sign-offs; open directly.")
    draft_bullets = len(_BULLET_LINE_RE.findall(str(draft_body or "")))
    sent_bullets = len(_BULLET_LINE_RE.findall(str(sent_body or "")))
    if sent_bullets >= 2 and draft_bullets == 0:
        lessons.append("Prefer crisp bullet points over long paragraphs in email drafts.")
    return edit_distance, lessons


class NightlyEvolutionDaemon:
    """Self-adapting nightly loop turning live usage signals into verified improvements."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        evolution: Any = None,
        reflexion: Any = None,
        anticipation: Any = None,
        apps: Any = None,
        stealth_radar: Any = None,
        founder_graph: Any = None,
        knowledge: Any = None,
        skill_compiler: Any = None,
        tz: str = "",
        at: str = "02:00",
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._evolution = evolution
        self._reflexion = reflexion
        self._anticipation = anticipation
        self._apps = apps
        self._stealth_radar = stealth_radar
        self._founder_graph = founder_graph
        self._knowledge = knowledge
        self._skill_compiler = skill_compiler
        self._tz = (tz or "").strip()
        self._at = at
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(NIGHTLY_EVOLUTION_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _table_exists(self, conn: Any, name: str) -> bool:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None

    # --- 1. Draft-vs-Sent Voice Learner -------------------------------------

    def record_draft(
        self,
        payload: dict[str, Any] | None = None,
        *,
        to: list[str] | str = "",
        subject: str = "",
        body: str = "",
        thread_id: str = "",
        account: str = "",
    ) -> str:
        """Persist a scrubbed snapshot whenever Odysseus saves an email draft."""
        info = payload if isinstance(payload, dict) else {}
        to_val = info.get("to") if info else to
        if isinstance(to_val, (list, tuple)):
            to_str = ", ".join(str(x).strip().lower() for x in to_val if str(x).strip())
        else:
            to_str = str(to_val or "").strip().lower()
        subj = _clean_line(info.get("subject") if info else subject, 180)
        raw_body = _scrub(str((info.get("body") if info else body) or "")).strip()[:4000]
        tid = str((info.get("thread_id") if info else thread_id) or "").strip()[:120]
        acct = str((info.get("account") if info else account) or "").strip()[:80]
        if not raw_body:
            return ""
        sig_seed = f"{self._tid}|{acct}|{to_str}|{subj}|{raw_body[:300]}"
        did = "dvs_" + hashlib.blake2b(sig_seed.encode("utf-8"), digest_size=6).hexdigest()
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "INSERT OR IGNORE INTO draft_voice_snapshots("
                "id, tenant_id, account, to_addr, subject, thread_id, draft_body, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (did, self._tid, acct, to_str[:200], subj, tid, raw_body, ts),
            )
            self._db._conn.commit()
        return did

    async def diff_drafts_vs_sent(self, *, min_age_minutes: int = 30, limit: int = 10) -> dict[str, Any]:
        """Compare aged drafts against sent emails to extract owner voice refinements."""
        if self._apps is None:
            return {"checked": 0, "matched": 0, "avg_edit_distance": None, "lessons": 0}
        cutoff = (self._now() - timedelta(minutes=max(0, int(min_age_minutes)))).replace(microsecond=0).isoformat()
        with self._db._lock:
            rows = [
                dict(r)
                for r in self._db._conn.execute(
                    "SELECT * FROM draft_voice_snapshots "
                    "WHERE tenant_id = ? AND compared_at = '' AND created_at <= ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (self._tid, cutoff, max(1, min(25, int(limit)))),
                ).fetchall()
            ]
        if not rows:
            return {"checked": 0, "matched": 0, "avg_edit_distance": None, "lessons": 0}

        matched = lessons_added = 0
        distances: list[float] = []
        ts_now = self._stamp()
        from ..apps import _ACCOUNT

        for row in rows:
            to_primary = str(row.get("to_addr") or "").split(",")[0].strip()
            subj_words = [w for w in re.findall(r"[A-Za-z0-9]{3,}", str(row.get("subject") or ""))[:3]]
            q_parts = ["in:sent"]
            if to_primary and "@" in to_primary:
                q_parts.append(f"to:{to_primary}")
            elif subj_words:
                q_parts.append(" ".join(subj_words))
            else:
                continue
            q = " ".join(q_parts)
            acct = str(row.get("account") or "").strip()
            tok = _ACCOUNT.set(acct) if acct else None
            try:
                if hasattr(self._apps, "messages_for_code"):
                    sent_items = await self._apps.messages_for_code(q, limit=5, verbose=True) or []
                else:
                    sent_items = await self._apps.messages(q, limit=5) or []
            except Exception as exc:
                self._journal.write("error", where="nightly.draft_diff", error=type(exc).__name__)
                continue
            finally:
                if tok is not None:
                    _ACCOUNT.reset(tok)

            best_msg = None
            target_tid = str(row.get("thread_id") or "").strip()
            for m in sent_items:
                if not isinstance(m, dict):
                    continue
                mtid = str(m.get("threadId") or m.get("thread_id") or "").strip()
                if target_tid and mtid == target_tid:
                    best_msg = m
                    break
                if best_msg is None:
                    best_msg = m

            if best_msg is None:
                continue
            sent_body = str(best_msg.get("messageText") or best_msg.get("body") or best_msg.get("snippet") or "").strip()
            if not sent_body:
                continue

            dist, notes = extract_draft_style_lessons(str(row.get("draft_body") or ""), sent_body)
            matched += 1
            distances.append(dist)
            if notes and self._evolution is not None:
                for note in notes:
                    try:
                        self._evolution.record_correction("owner-voice", note, context=f"draft:{row['id']}")
                        lessons_added += 1
                    except Exception:
                        continue
            with self._db._lock:
                self._db._conn.execute(
                    "UPDATE draft_voice_snapshots SET compared_at = ?, edit_distance = ?, style_notes_json = ? "
                    "WHERE id = ? AND tenant_id = ?",
                    (ts_now, dist, json.dumps(notes), row["id"], self._tid),
                )
                self._db._conn.commit()

        avg_dist = round(sum(distances) / len(distances), 3) if distances else None
        return {"checked": len(rows), "matched": matched, "avg_edit_distance": avg_dist, "lessons": lessons_added}

    # --- 2. Implicit Correction Detector ------------------------------------

    def observe_owner_message(
        self,
        user_text: str,
        *,
        seconds_since_last_reply: float | None,
    ) -> dict[str, Any] | None:
        """Record an implicit owner correction immediately into Reflexion + Evolution."""
        hit = detect_implicit_correction(user_text, seconds_since_last_reply=seconds_since_last_reply)
        if hit is None:
            return None
        category, lesson = hit
        clean = sanitize_lesson(lesson, fallback_tool=category)
        if not clean:
            return None
        mirrored = False
        if self._reflexion is not None:
            try:
                sig = f"owner:{category}:{hashlib.blake2b(clean.encode('utf-8'), digest_size=4).hexdigest()}"
                self._reflexion.record(clean, domain=category, tool="", signature=sig, source="owner_correction")
                mirrored = getattr(self._reflexion, "_evolution", None) is not None
            except Exception as exc:
                self._journal.write("error", where="nightly.implicit_reflexion", error=type(exc).__name__)
        if self._evolution is not None and not mirrored:
            try:
                self._evolution.record_correction(category, clean, context="implicit_followup")
            except Exception as exc:
                self._journal.write("error", where="nightly.implicit_evo", error=type(exc).__name__)
        self._journal.write("nightly_evolution", action="implicit_correction", category=category)
        return {"category": category, "lesson": clean}

    # --- 3. Proactive Engagement Feedback -----------------------------------

    def recalibrate_proactive_attention(self, *, expire_hours: int = 24) -> dict[str, Any]:
        """Mark stale open proactive cards as ignored and compute 7d engagement rate."""
        cutoff = (self._now() - timedelta(hours=max(1, int(expire_hours)))).replace(microsecond=0).isoformat()
        week_cutoff = (self._now() - timedelta(days=7)).replace(microsecond=0).isoformat()
        expired = 0
        with self._db._lock:
            if not self._table_exists(self._db._conn, "proactive_offers"):
                return {"expired_ignored": 0, "approved_7d": 0, "dismissed_7d": 0, "ignored_7d": 0, "engagement_pct": None}
            stale = [
                dict(r)
                for r in self._db._conn.execute(
                    "SELECT offer_id, proposal_id, category FROM proactive_offers "
                    "WHERE tenant_id = ? AND status = 'open' AND created_at <= ?",
                    (self._tid, cutoff),
                ).fetchall()
            ]
            for row in stale:
                self._db._conn.execute(
                    "UPDATE proactive_offers SET status = 'ignored' WHERE offer_id = ? AND tenant_id = ?",
                    (row["offer_id"], self._tid),
                )
                expired += 1
                if self._anticipation is not None and row.get("proposal_id"):
                    try:
                        # Record gentle dismissal signal only if proposal exists
                        self._anticipation.record_feedback(str(row["proposal_id"]), "dismissed")
                    except Exception:
                        pass
            self._db._conn.commit()
            counts = self._db._conn.execute(
                "SELECT status, COUNT(*) AS c FROM proactive_offers "
                "WHERE tenant_id = ? AND created_at >= ? GROUP BY status",
                (self._tid, week_cutoff),
            ).fetchall()

        by_status = {str(r["status"]): int(r["c"]) for r in counts}
        app_n = by_status.get("approved", 0)
        dis_n = by_status.get("dismissed", 0)
        ign_n = by_status.get("ignored", 0)
        denom = app_n + dis_n + ign_n
        pct = round(100.0 * app_n / denom, 1) if denom > 0 else None
        return {
            "expired_ignored": expired,
            "approved_7d": app_n,
            "dismissed_7d": dis_n,
            "ignored_7d": ign_n,
            "engagement_pct": pct,
        }

    # --- 4. Deal-Conversion Backtesting -------------------------------------

    def recalibrate_stealth_weights(self) -> dict[str, Any]:
        """Adjust StealthRadar signal weights toward signals that convert into live VC pipeline."""
        if self._stealth_radar is None or not hasattr(self._stealth_radar, "set_signal_weights"):
            return {"updated": 0, "weights": {}}
        with self._db._read_conn() as conn:
            if not (self._table_exists(conn, "stealth_signals") and self._table_exists(conn, "founder_entities")):
                return {"updated": 0, "weights": self._stealth_radar.get_signal_weights()}
            rows = conn.execute(
                "SELECT s.signal_type, LOWER(s.person_name) AS pname, f.status AS fstatus "
                "FROM stealth_signals s "
                "JOIN founder_entities f ON f.tenant_id = s.tenant_id AND LOWER(f.canonical_name) = LOWER(s.person_name) "
                "WHERE s.tenant_id = ? AND f.merged_into = '' AND f.status IN ('met', 'diligence', 'invested', 'passed')",
                (self._tid,),
            ).fetchall()
        if not rows:
            return {"updated": 0, "weights": self._stealth_radar.get_signal_weights()}

        stats: dict[str, list[int]] = {}
        for r in rows:
            st = str(r["signal_type"] or "").strip()
            fs = str(r["fstatus"] or "").strip().lower()
            bucket = stats.setdefault(st, [0, 0])
            if fs in ("met", "diligence", "invested"):
                bucket[0] += 1
            elif fs == "passed":
                bucket[1] += 1

        from ..stealth_radar import SIGNAL_WEIGHTS
        overrides: dict[str, float] = {}
        for sig_type, (pos, neg) in stats.items():
            if sig_type not in SIGNAL_WEIGHTS:
                continue
            base_w = float(SIGNAL_WEIGHTS[sig_type])
            factor = max(0.75, min(1.35, 1.0 + 0.12 * (pos - neg) / max(2, pos + neg)))
            overrides[sig_type] = round(base_w * factor, 2)
        updated = self._stealth_radar.set_signal_weights(overrides) if overrides else self._stealth_radar.get_signal_weights()
        return {"updated": len(overrides), "weights": updated}

    # --- 5. Reflexion -> Verified Evolution Consolidation -------------------

    def promote_reflexion_lessons(self, *, min_hits: int = 2, max_per_run: int = 3) -> dict[str, Any]:
        """Distill repeated Reflexion lessons (>=2 hits) into verified Upgrade Candidates."""
        if self._evolution is None:
            return {"considered": 0, "promoted": 0, "verified_ids": []}
        with self._db._read_conn() as conn:
            if not self._table_exists(conn, "reflexion_lessons"):
                return {"considered": 0, "promoted": 0, "verified_ids": []}
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT domain, lesson, hits FROM reflexion_lessons "
                    "WHERE tenant_id = ? AND hits >= ? ORDER BY hits DESC, updated_at DESC LIMIT 20",
                    (self._tid, max(2, int(min_hits))),
                ).fetchall()
            ]
        by_domain: dict[str, list[str]] = {}
        for r in rows:
            dom = str(r["domain"] or "general").strip().lower()
            ln = str(r["lesson"] or "").strip()
            if dom and ln:
                by_domain.setdefault(dom, []).append(ln)

        promoted_ids: list[str] = []
        considered = 0
        for dom, lessons in by_domain.items():
            if len(promoted_ids) >= max(1, int(max_per_run)):
                break
            considered += 1
            cat = f"reflexion-{dom}"
            with self._db._read_conn() as conn:
                existing_corr = {
                    str(r["lesson"])
                    for r in conn.execute(
                        "SELECT lesson FROM correction_traces WHERE tenant_id = ? AND category = ?",
                        (self._tid, cat),
                    ).fetchall()
                }
                existing_upg = conn.execute(
                    "SELECT id FROM upgrade_candidates WHERE tenant_id = ? AND category = ? AND status IN ('verified', 'applied')",
                    (self._tid, cat),
                ).fetchone()
            new_lessons = [ln for ln in lessons if ln not in existing_corr]
            if not new_lessons or existing_upg is not None:
                continue
            for ln in new_lessons:
                try:
                    self._evolution.record_correction(cat, ln, context="nightly_reflexion_consolidation")
                except Exception:
                    continue
            try:
                cand = self._evolution.synthesize_and_verify(cat)
                if cand.get("verified"):
                    promoted_ids.append(str(cand["id"]))
            except Exception as exc:
                self._journal.write("error", where="nightly.promote", category=cat, error=type(exc).__name__)
        return {"considered": considered, "promoted": len(promoted_ids), "verified_ids": promoted_ids}

    def promote_skill_trajectories(self, *, min_runs: int = 2, max_per_run: int = 2) -> dict[str, Any]:
        """Distill repeated successful multi-step trajectories into eval-gated Upgrade Candidates."""
        if self._knowledge is None or self._evolution is None:
            return {"considered": 0, "promoted": 0, "verified_ids": []}
        with self._db._read_conn() as conn:
            if not self._table_exists(conn, "skill_trajectories") or not self._table_exists(conn, "upgrade_candidates"):
                return {"considered": 0, "promoted": 0, "verified_ids": []}
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT pattern_key, COUNT(*) AS cnt, MAX(intent) AS intent, MAX(tools_json) AS tools_json, MAX(outcome) AS outcome "
                    "FROM skill_trajectories WHERE tenant_id = ? "
                    "GROUP BY pattern_key HAVING cnt >= ? ORDER BY cnt DESC LIMIT 10",
                    (self._tid, max(2, int(min_runs))),
                ).fetchall()
            ]
        promoted_ids: list[str] = []
        considered = 0
        for row in rows:
            if len(promoted_ids) >= max(1, int(max_per_run)):
                break
            pattern_key = str(row.get("pattern_key") or "")
            if not pattern_key:
                continue
            considered += 1
            cat = f"traj-{hashlib.blake2b(pattern_key.encode('utf-8'), digest_size=4).hexdigest()}"
            with self._db._read_conn() as conn:
                existing = conn.execute(
                    "SELECT id FROM upgrade_candidates WHERE tenant_id = ? AND category = ? AND status IN ('verified', 'applied')",
                    (self._tid, cat),
                ).fetchone()
            if existing is not None:
                continue
            try:
                tools_list = json.loads(row.get("tools_json") or "[]")
                if not isinstance(tools_list, list) or len(tools_list) < 2:
                    continue
                cand = self._knowledge.distill_candidate(
                    str(row.get("intent") or "Repeated workflow"),
                    tools_list,
                    str(row.get("outcome") or "Completed cleanly"),
                )
                if not cand:
                    continue
                ok_evals, score = self._evolution._run_evals()
                uid = "upg_" + secrets.token_hex(4)
                ts = self._stamp()
                status = "verified" if ok_evals else "rejected_regression"
                with self._db._lock:
                    self._db._conn.execute(
                        "INSERT INTO upgrade_candidates(id, tenant_id, category, name, description, body, verified, eval_score, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (uid, self._tid, cat, cand["name"], cand["description"], cand["body"], 1 if ok_evals else 0, score, status, ts, ts),
                    )
                    self._db._conn.commit()
                self._journal.write("evolution", action="verify_trajectory", id=uid, category=cat, verified=ok_evals, eval_score=score)
                if ok_evals:
                    promoted_ids.append(uid)
            except Exception as exc:
                self._journal.write("error", where="nightly.promote_traj", category=cat, error=type(exc).__name__)
        return {"considered": considered, "promoted": len(promoted_ids), "verified_ids": promoted_ids}

    # --- Sleep-Cycle Runner & Weekly Compounding Scorecard ------------------

    def _record_daily_metrics(
        self,
        day: str,
        *,
        proactive_pct: float | None,
        draft_edit_distance: float | None,
        reflexion_promoted: int,
    ) -> dict[str, Any]:
        try:
            records = self._journal.read_tail(4000) if hasattr(self._journal, "read_tail") else self._journal.read()
        except Exception:
            records = []
        sc = compute_journal_scorecard(records, days=1, now_ts=self._now().timestamp() if self._now().tzinfo else None)
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO daily_health_metrics("
                "day, tenant_id, ttft_p50, total_p50, total_p90, delivery_pct, approvals_per_task, "
                "proactive_engagement_pct, draft_edit_distance, reflexion_promoted, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, day) DO UPDATE SET "
                "ttft_p50=excluded.ttft_p50, total_p50=excluded.total_p50, total_p90=excluded.total_p90, "
                "delivery_pct=excluded.delivery_pct, approvals_per_task=excluded.approvals_per_task, "
                "proactive_engagement_pct=excluded.proactive_engagement_pct, "
                "draft_edit_distance=excluded.draft_edit_distance, "
                "reflexion_promoted=excluded.reflexion_promoted, created_at=excluded.created_at",
                (
                    day,
                    self._tid,
                    float(sc.get("ttft_p50_s") or 0.0),
                    float(sc.get("p50_s") or 0.0),
                    float(sc.get("p90_s") or 0.0),
                    float(sc.get("wa_delivery_rate_pct") if sc.get("wa_delivery_rate_pct") is not None else 100.0),
                    float(sc.get("approvals_per_task") or 0.0),
                    proactive_pct,
                    draft_edit_distance,
                    int(reflexion_promoted),
                    self._stamp(),
                ),
            )
            self._db._conn.commit()
        return sc

    def format_weekly_scorecard(self) -> str:
        """Render a concise Compounding Scorecard comparing the last 7d vs prior 7d."""
        now_dt = self._now()
        d7 = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d")
        d14 = (now_dt - timedelta(days=14)).strftime("%Y-%m-%d")
        with self._db._read_conn() as conn:
            cur_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM daily_health_metrics WHERE tenant_id = ? AND day > ? ORDER BY day ASC",
                    (self._tid, d7),
                ).fetchall()
            ]
            prev_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM daily_health_metrics WHERE tenant_id = ? AND day <= ? AND day > ? ORDER BY day ASC",
                    (self._tid, d7, d14),
                ).fetchall()
            ]
            ver_count = 0
            if self._table_exists(conn, "upgrade_candidates"):
                r_upg = conn.execute(
                    "SELECT COUNT(*) AS c FROM upgrade_candidates WHERE tenant_id = ? AND status = 'verified'",
                    (self._tid,),
                ).fetchone()
                ver_count = int(r_upg["c"]) if r_upg else 0
            compiled_ver = 0
            if self._table_exists(conn, "compiled_skill_candidates"):
                r_cmp = conn.execute(
                    "SELECT COUNT(*) AS c FROM compiled_skill_candidates WHERE tenant_id = ? AND status = 'verified'",
                    (self._tid,),
                ).fetchone()
                compiled_ver = int(r_cmp["c"]) if r_cmp else 0

        def _avg(rows: list[dict[str, Any]], key: str) -> float | None:
            vals = [float(r[key]) for r in rows if r.get(key) is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        if not cur_rows:
            cmp_line = f"\n- Compiled executable skills awaiting approval: **{compiled_ver}**" if compiled_ver > 0 else ""
            return (
                "**Compounding Scorecard (last 7d)**\n"
                "- No nightly consolidation snapshots recorded yet.\n"
                f"- Verified upgrades awaiting your approval: **{ver_count}**{cmp_line}"
            )

        ttft = _avg(cur_rows, "ttft_p50") or 0.0
        p90 = _avg(cur_rows, "total_p90") or 0.0
        deliv = _avg(cur_rows, "delivery_pct")
        app_pt = _avg(cur_rows, "approvals_per_task") or 0.0
        eng_pct = _avg(cur_rows, "proactive_engagement_pct")
        draft_d = _avg(cur_rows, "draft_edit_distance")
        promoted_sum = sum(int(r.get("reflexion_promoted") or 0) for r in cur_rows)

        prev_p90 = _avg(prev_rows, "total_p90")
        p90_delta = f" (prev {prev_p90}s)" if prev_p90 is not None else ""
        cmp_suffix = f" | Compiled skills ready: **{compiled_ver}**" if compiled_ver > 0 else ""
        lines = [
            f"**Compounding Scorecard ({len(cur_rows)} day(s) in window)**",
            f"- Latency: TTFT p50 **{ttft}s** | Total p90 **{p90}s**{p90_delta}",
            f"- Reliability & Friction: Delivery **{deliv if deliv is not None else 100.0}%** | Approvals/task **{app_pt}**",
            f"- Learning: **{promoted_sum}** Reflexion skill(s) verified | Verified upgrades ready: **{ver_count}**{cmp_suffix}",
        ]
        extras: list[str] = []
        if eng_pct is not None:
            extras.append(f"Proactive engagement **{eng_pct}%**")
        if draft_d is not None:
            extras.append(f"Draft edit distance **{draft_d}**")
        if extras:
            lines.append("- Adaptation: " + " | ".join(extras))
        return "\n".join(lines)

    async def run_nightly_cycle(
        self,
        *,
        force: bool = False,
        notify_fn: Any = None,
        min_draft_age_minutes: int = 30,
    ) -> dict[str, Any]:
        """Run one complete, idempotent sleep-cycle consolidation pass."""
        now_dt = self._now()
        today_s = now_dt.strftime("%Y-%m-%d")
        if not force:
            with self._db._read_conn() as conn:
                already = conn.execute(
                    "SELECT summary_json FROM nightly_runs WHERE tenant_id = ? AND run_date = ?",
                    (self._tid, today_s),
                ).fetchone()
            if already is not None:
                return {"skipped": True, "run_date": today_s, **json.loads(already["summary_json"] or "{}")}

        draft_res = await self.diff_drafts_vs_sent(min_age_minutes=min_draft_age_minutes)
        promo_res = self.promote_reflexion_lessons()
        traj_res = self.promote_skill_trajectories()
        compile_res: dict[str, Any] = {"eligible": 0, "compiled": 0, "rejected": 0}
        if self._skill_compiler is not None and hasattr(self._skill_compiler, "compile_from_trajectories"):
            try:
                compile_res = await self._skill_compiler.compile_from_trajectories(min_runs=3, max_per_run=2)
            except Exception as exc:
                self._journal.write("error", where="nightly.skill_compiler", error=type(exc).__name__)
        proactive_res = self.recalibrate_proactive_attention()
        pruned = 0
        if self._anticipation is not None and hasattr(self._anticipation, "prune_old"):
            try:
                pruned = int(self._anticipation.prune_old() or 0)
            except Exception:
                pruned = 0
        stealth_res = self.recalibrate_stealth_weights()
        total_promoted = int(promo_res.get("promoted") or 0) + int(traj_res.get("promoted") or 0)
        sc = self._record_daily_metrics(
            today_s,
            proactive_pct=proactive_res.get("engagement_pct"),
            draft_edit_distance=draft_res.get("avg_edit_distance"),
            reflexion_promoted=total_promoted,
        )

        summary = {
            "skipped": False,
            "run_date": today_s,
            "drafts": draft_res,
            "reflexion": promo_res,
            "trajectories": traj_res,
            "skill_compiler": compile_res,
            "proactive": proactive_res,
            "anticipation_pruned": pruned,
            "stealth": {"updated": stealth_res.get("updated", 0)},
            "ttft_p50_s": sc.get("ttft_p50_s", 0.0),
            "p90_s": sc.get("p90_s", 0.0),
        }
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO nightly_runs(tenant_id, run_date, summary_json, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, run_date) DO UPDATE SET summary_json=excluded.summary_json, created_at=excluded.created_at",
                (self._tid, today_s, json.dumps(summary, ensure_ascii=False), self._stamp()),
            )
            self._db._conn.commit()
        self._journal.write(
            "nightly_evolution",
            action="sleep_cycle",
            drafts_matched=draft_res.get("matched", 0),
            promoted=total_promoted,
            trajectories_promoted=int(traj_res.get("promoted") or 0),
            proactive_expired=proactive_res.get("expired_ignored", 0),
            anticipation_pruned=pruned,
            stealth_updated=stealth_res.get("updated", 0),
        )

        sender = getattr(notify_fn, "send", notify_fn)
        if sender is not None and (now_dt.weekday() == 6 or total_promoted > 0):
            try:
                await sender(self.format_weekly_scorecard())
            except Exception as exc:
                self._journal.write("error", where="nightly.notify", error=type(exc).__name__)
        return summary

    def _seconds_until_next_run(self) -> float:
        parts = self._at.split(":")
        hh = int(parts[0]) if len(parts) >= 1 and parts[0].isdigit() else 2
        mm = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        now_dt = self._now()
        if self._tz and now_dt.tzinfo is None:
            try:
                now_dt = now_dt.replace(tzinfo=ZoneInfo(self._tz))
            except Exception:
                pass
        target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now_dt:
            target = target + timedelta(days=1)
        return max(60.0, (target - now_dt).total_seconds())

    async def run_forever(self, notify_fn: Any = None) -> None:
        """Sleep quietly until the nightly 02:00 consolidation slot each day."""
        while True:
            try:
                await asyncio.sleep(self._seconds_until_next_run())
                await self.run_nightly_cycle(notify_fn=notify_fn)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._journal.write("error", where="nightly.loop", error=type(exc).__name__, message=str(exc)[:180])
                await asyncio.sleep(3600.0)
