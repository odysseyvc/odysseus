"""Counterfactual & Spatial Intelligence Engine (`CounterfactualSpatialEngine`).

Two compounding intelligence lenses:
  1. Anti-Portfolio Time Machine & Thesis Drift Detector (`anti_portfolio_audit`):
     Audits passed deals (`Decisions` + `FounderIntelligenceGraph` status='passed')
     against later funding/momentum breakouts, surfaces miss rates by pass reason
     ("Too early", "Valuation", "Market", etc.), and can recalibrate
     `StealthRadarEngine` weights within safe bounds `[0.75x, 1.35x]`.
  2. Travel & Proximity Serendipity Radar (`travel_serendipity_scan`):
     Parses upcoming flights & airport codes (`SFO`, `BLR`, `BOM`, `DEL`, `LHR`,
     `SIN`, etc.) from Calendar events, matches against `FounderIntelligenceGraph`
     city/tag/assertion records (normalizing aliases like `Bangalore` <-> `Bengaluru`),
     and ranks neglected high-conviction founders/contacts for coffee pings.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
import secrets
from typing import Any, Callable

from ..gate import ALLOW
from ..journal import Journal
from .db import UnifiedDB
from .registry import READ, CapabilityRegistry, CapabilitySpec

COUNTERFACTUAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS anti_portfolio_audits (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    days_window INTEGER NOT NULL DEFAULT 365,
    total_passed INTEGER NOT NULL DEFAULT 0,
    breakout_misses INTEGER NOT NULL DEFAULT 0,
    top_blindspot_reason TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_apa_tenant_ts ON anti_portfolio_audits(tenant_id, created_at DESC);
"""

PROMPT = (
    "Counterfactual & spatial intelligence. Use `anti_portfolio_audit` to analyze passed deals for breakout misses, "
    "thesis drift, and blindspot pass reasons (optionally recalibrating StealthRadar weights). Use "
    "`travel_serendipity_scan` to match upcoming travel cities against neglected high-conviction founders nearby."
)

AIRPORT_TO_CITY: dict[str, str] = {
    "SFO": "San Francisco", "SJC": "San Francisco", "OAK": "San Francisco",
    "JFK": "New York", "LGA": "New York", "EWR": "New York",
    "BLR": "Bengaluru", "BOM": "Mumbai", "DEL": "Delhi",
    "HYD": "Hyderabad", "MAA": "Chennai", "PNQ": "Pune",
    "LHR": "London", "LGW": "London", "STN": "London",
    "SIN": "Singapore", "DXB": "Dubai", "BOS": "Boston",
    "SEA": "Seattle", "AUS": "Austin", "LAX": "Los Angeles",
    "CDG": "Paris", "BER": "Berlin", "HND": "Tokyo", "NRT": "Tokyo",
}

CITY_ALIASES: dict[str, list[str]] = {
    "Bengaluru": ["bengaluru", "bangalore", "blr"],
    "Mumbai": ["mumbai", "bombay", "bom"],
    "Delhi": ["delhi", "new delhi", "ncr", "gurgaon", "gurugram", "noida", "del"],
    "Hyderabad": ["hyderabad", "hyd"],
    "Chennai": ["chennai", "madras", "maa"],
    "Pune": ["pune", "pnq"],
    "San Francisco": ["san francisco", "sf", "bay area", "palo alto", "silicon valley", "sfo", "mountain view"],
    "New York": ["new york", "nyc", "manhattan", "brooklyn", "jfk"],
    "London": ["london", "lhr"],
    "Singapore": ["singapore", "sin"],
    "Dubai": ["dubai", "dxb"],
    "Boston": ["boston", "cambridge", "bos"],
    "Seattle": ["seattle", "sea"],
    "Austin": ["austin", "aus"],
    "Los Angeles": ["los angeles", "la", "santa monica", "lax"],
    "Paris": ["paris", "cdg"],
    "Berlin": ["berlin", "ber"],
    "Tokyo": ["tokyo", "hnd", "nrt"],
}

_BREAKOUT_RE = re.compile(
    r"\b(?:raised|series\s+[a-d]|seed\s+round|funding|acquired|acquisition|unicorn|arr|breakout|major\s+customer|partnership|launched)\b",
    re.I,
)
_AIRPORT_CODE_RE = re.compile(r"\b(" + "|".join(AIRPORT_TO_CITY.keys()) + r")\b")
_TRAVEL_CUE_RE = re.compile(r"\b(?:flight|fly|trip|travel|depart|arrive|landing|hotel|airport|->|→)\b", re.I)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def normalize_city(raw: str) -> str:
    low = str(raw or "").strip().lower()
    if not low:
        return ""
    up = raw.strip().upper()
    if up in AIRPORT_TO_CITY:
        return AIRPORT_TO_CITY[up]
    for canonical, aliases in CITY_ALIASES.items():
        if low == canonical.lower() or any(re.search(rf"\b{re.escape(a)}\b", low) for a in aliases):
            return canonical
    return raw.strip().title()


def extract_travel_destinations(events: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Extract deduplicated travel destination cities from calendar events."""
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        title = str(ev.get("summary") or ev.get("title") or "").strip()
        loc = str(ev.get("location") or "").strip()
        start_obj = ev.get("start")
        start_s = str((start_obj.get("dateTime") or start_obj.get("date") or "") if isinstance(start_obj, dict) else start_obj or "")[:16]
        blob = f"{title} {loc}"
        if not blob.strip():
            continue

        # Check explicit flight/airport patterns ("SFO -> BLR" chooses destination BLR)
        codes = _AIRPORT_CODE_RE.findall(blob.upper())
        city = ""
        if codes:
            city = AIRPORT_TO_CITY[codes[-1]]
        elif _TRAVEL_CUE_RE.search(blob) or loc:
            for canonical, aliases in CITY_ALIASES.items():
                if any(re.search(rf"\b{re.escape(a)}\b", blob.lower()) for a in aliases):
                    city = canonical
                    break
        if city and city not in seen:
            seen.add(city)
            found.append({"city": city, "start": start_s, "event_title": title[:90]})
    return found


def _days_since(iso_str: str, ref_now: datetime) -> int:
    s = str(iso_str or "").strip()
    if not s:
        return 365
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None and ref_now.tzinfo is None:
            dt = dt.replace(tzinfo=None)
        elif dt.tzinfo is None and ref_now.tzinfo is not None:
            dt = dt.replace(tzinfo=ref_now.tzinfo)
        return max(0, (ref_now - dt).days)
    except ValueError:
        return 365


class CounterfactualSpatialEngine:
    """Anti-Portfolio Time Machine + Travel & Proximity Serendipity Radar."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        decisions: Any = None,
        founder_graph: Any = None,
        life_graph: Any = None,
        stealth_radar: Any = None,
        apps: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._decisions = decisions
        self._founder_graph = founder_graph
        self._life_graph = life_graph
        self._stealth_radar = stealth_radar
        self._apps = apps
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(COUNTERFACTUAL_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _table_exists(self, conn: Any, name: str) -> bool:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None

    def anti_portfolio_audit(self, *, days: int = 365, recalibrate: bool = False) -> dict[str, Any]:
        passed_records: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        if self._decisions is not None and hasattr(self._decisions, "passed"):
            try:
                for row in self._decisions.passed(days=days) or []:
                    comp = str(row.get("company") or "").strip()
                    if not comp:
                        continue
                    key = comp.lower()
                    seen_keys.add(key)
                    later_text = " ".join(str(x) for x in (row.get("later") or []))
                    is_miss = bool(_BREAKOUT_RE.search(later_text))
                    passed_records.append({
                        "company": comp,
                        "reason": str(row.get("reason") or "Unspecified").strip() or "Unspecified",
                        "is_miss": is_miss,
                        "signal": later_text[:200],
                        "source": "decisions",
                    })
            except Exception as exc:
                self._journal.write("error", where="counterfactual.decisions", error=type(exc).__name__)

        with self._db._read_conn() as conn:
            if self._table_exists(conn, "founder_entities"):
                rows = conn.execute(
                    "SELECT canonical_name, current_company, momentum_score, enrichment_json "
                    "FROM founder_entities WHERE tenant_id = ? AND merged_into = '' AND status = 'passed'",
                    (self._tid,),
                ).fetchall()
                for r in rows:
                    comp = str(r["current_company"] or r["canonical_name"] or "").strip()
                    if not comp:
                        continue
                    key = comp.lower()
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    mom = int(r["momentum_score"] or 0)
                    enr = str(r["enrichment_json"] or "")
                    is_miss = mom >= 40 or bool(_BREAKOUT_RE.search(enr))
                    sig = f"momentum={mom}" + (f" | {enr[:120]}" if _BREAKOUT_RE.search(enr) else "")
                    passed_records.append({
                        "company": comp,
                        "reason": "Unspecified",
                        "is_miss": is_miss,
                        "signal": sig,
                        "source": "founder_graph",
                    })

        by_reason: dict[str, dict[str, Any]] = {}
        misses: list[dict[str, Any]] = []
        for rec in passed_records:
            rsn = rec["reason"]
            bucket = by_reason.setdefault(rsn, {"reason": rsn, "passed_count": 0, "miss_count": 0, "miss_rate_pct": 0.0})
            bucket["passed_count"] += 1
            if rec["is_miss"]:
                bucket["miss_count"] += 1
                misses.append(rec)

        reason_stats: list[dict[str, Any]] = []
        for b in by_reason.values():
            b["miss_rate_pct"] = round(100.0 * b["miss_count"] / max(1, b["passed_count"]), 1)
            reason_stats.append(b)
        reason_stats.sort(key=lambda x: (-x["miss_rate_pct"], -x["miss_count"], x["reason"]))
        top_blindspot = next((x["reason"] for x in reason_stats if x["miss_count"] > 0), "")

        recalibrated_weights: dict[str, float] = {}
        if recalibrate and misses and self._stealth_radar is not None and hasattr(self._stealth_radar, "set_signal_weights"):
            try:
                cur_w = self._stealth_radar.get_signal_weights()
                # Gently boost early breakout signals when passed deals broke out
                from ..stealth_radar import SIGNAL_WEIGHTS
                overrides: dict[str, float] = {}
                for k in ("github_velocity", "cofounder_cluster", "registry_form_d"):
                    if k in SIGNAL_WEIGHTS:
                        base_w = float(SIGNAL_WEIGHTS[k])
                        old_w = float(cur_w.get(k, base_w))
                        overrides[k] = round(max(base_w * 0.75, min(base_w * 1.35, old_w * 1.06)), 2)
                if overrides:
                    recalibrated_weights = self._stealth_radar.set_signal_weights(overrides)
            except Exception as exc:
                self._journal.write("error", where="counterfactual.recalibrate", error=type(exc).__name__)

        report = {
            "days_window": int(days),
            "total_passed": len(passed_records),
            "breakout_misses": len(misses),
            "top_blindspot_reason": top_blindspot,
            "by_reason": reason_stats,
            "misses": misses[:15],
            "recalibrated": bool(recalibrated_weights),
        }
        aid = "apa_" + secrets.token_hex(4)
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO anti_portfolio_audits(id, tenant_id, days_window, total_passed, breakout_misses, top_blindspot_reason, report_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (aid, self._tid, int(days), len(passed_records), len(misses), top_blindspot, json.dumps(report, ensure_ascii=False), self._stamp()),
            )
            self._db._conn.commit()
        self._journal.write("counterfactual", action="anti_portfolio_audit", id=aid, passed=len(passed_records), misses=len(misses))

        lines = [
            f"## Anti-Portfolio Time Machine ({days}d)",
            f"- Passed companies audited: **{len(passed_records)}** | Breakout misses: **{len(misses)}**"
            + (f" | Top blindspot reason: **{top_blindspot}**" if top_blindspot else ""),
        ]
        if reason_stats:
            lines.append("\n### Miss Rate by Pass Reason")
            for s in reason_stats:
                lines.append(f"- **{s['reason']}**: {s['miss_count']}/{s['passed_count']} ({s['miss_rate_pct']}%)")
        if misses:
            lines.append("\n### Breakout Misses")
            for m in misses[:8]:
                lines.append(f"- **{m['company']}** ({m['reason']}): {m['signal'][:120]}")
        if recalibrated_weights:
            lines.append("\nStealthRadar weights gently recalibrated within [0.75x, 1.35x] bounds.")
        report["markdown"] = "\n".join(lines)
        report["id"] = aid
        return report

    async def travel_serendipity_scan(
        self,
        *,
        days: int = 14,
        city: str = "",
        events: list[dict[str, Any]] | None = None,
        stage_drafts: bool = False,
        limit: int = 10,
    ) -> dict[str, Any]:
        destinations: list[dict[str, str]] = []
        if city.strip():
            destinations = [{"city": normalize_city(city), "start": "manual", "event_title": "Manual city query"}]
        elif events is not None:
            destinations = extract_travel_destinations(events)
        elif self._apps is not None and hasattr(self._apps, "events_between"):
            try:
                now_dt = self._now()
                fetched = await self._apps.events_between(now_dt, now_dt + timedelta(days=max(1, int(days)))) or []
                destinations = extract_travel_destinations(fetched)
            except Exception as exc:
                self._journal.write("error", where="counterfactual.calendar", error=type(exc).__name__)

        if not destinations:
            return {
                "destinations": [],
                "matches": [],
                "drafts_staged": 0,
                "markdown": f"No upcoming travel cities detected in the next {days} day(s).",
            }

        ref_now = self._now()
        matches: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        has_founder_tbl = False
        ents: list[dict[str, Any]] = []
        asserts_map: dict[str, str] = {}
        emails_map: dict[str, str] = {}
        with self._db._read_conn() as conn:
            has_founder_tbl = self._table_exists(conn, "founder_entities")
            if has_founder_tbl:
                ents = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM founder_entities WHERE tenant_id = ? AND merged_into = '' AND status != 'passed' LIMIT 500",
                        (self._tid,),
                    ).fetchall()
                ]
                if self._table_exists(conn, "founder_assertions"):
                    for a in conn.execute(
                        "SELECT founder_id, object_val FROM founder_assertions WHERE tenant_id = ? AND valid_until = ''",
                        (self._tid,),
                    ).fetchall():
                        asserts_map[a["founder_id"]] = asserts_map.get(a["founder_id"], "") + " " + str(a["object_val"] or "")
                if self._table_exists(conn, "founder_identifiers"):
                    for ident in conn.execute(
                        "SELECT founder_id, value FROM founder_identifiers WHERE tenant_id = ? AND kind = 'email'",
                        (self._tid,),
                    ).fetchall():
                        emails_map.setdefault(ident["founder_id"], str(ident["value"]))

        if not has_founder_tbl and self._life_graph is None:
            return {
                "destinations": destinations,
                "matches": [],
                "drafts_staged": 0,
                "markdown": "Travel detected, but no contact graph is enabled here.",
            }

        for dest in destinations:
            cname = dest["city"]
            aliases = CITY_ALIASES.get(cname, [cname.lower()])
            for e in ents:
                blob = " ".join([
                    str(e.get("tags_json") or ""),
                    str(e.get("enrichment_json") or ""),
                    asserts_map.get(e["id"], ""),
                ]).lower()
                if not any(re.search(rf"\b{re.escape(al)}\b", blob) for al in aliases):
                    continue
                days_ago = _days_since(str(e.get("last_touched_at") or ""), ref_now)
                ped = int(e.get("pedigree_score") or 0)
                mom = int(e.get("momentum_score") or 0)
                rel = float(e.get("relationship_score") or 0.0)
                serendipity = round(0.45 * (ped + mom) + 0.35 * min(180, days_ago) * 0.5 + 0.2 * max(0.0, 100.0 - rel), 1)
                seen_names.add(str(e["canonical_name"]).strip().lower())
                matches.append({
                    "founder_id": e["id"],
                    "name": e["canonical_name"],
                    "company": e.get("current_company", ""),
                    "city": cname,
                    "status": e.get("status", ""),
                    "days_since_touch": days_ago,
                    "pedigree_score": ped,
                    "momentum_score": mom,
                    "relationship_score": round(rel, 1),
                    "serendipity_score": serendipity,
                    "email": emails_map.get(e["id"], ""),
                })
            if self._life_graph is not None and hasattr(self._life_graph, "city_contacts"):
                try:
                    for lc in self._life_graph.city_contacts(cname, aliases, limit=limit) or []:
                        nm_key = str(lc.get("name") or "").strip().lower()
                        if not nm_key or nm_key in seen_names:
                            continue
                        seen_names.add(nm_key)
                        days_ago = _days_since(str(lc.get("last_touched_at") or ""), ref_now)
                        imp = int(lc.get("importance_score") or 50)
                        rel = float(lc.get("relationship_score") or 0.0)
                        serendipity = round(0.45 * imp + 0.35 * min(180, days_ago) * 0.5 + 0.2 * max(0.0, 100.0 - rel), 1)
                        matches.append({
                            "contact_id": lc.get("id", ""),
                            "name": lc["name"],
                            "company": lc.get("organization", ""),
                            "city": cname,
                            "status": lc.get("relation", "contact"),
                            "days_since_touch": days_ago,
                            "pedigree_score": imp,
                            "momentum_score": 0,
                            "relationship_score": round(rel, 1),
                            "serendipity_score": serendipity,
                            "email": lc.get("email", ""),
                        })
                except Exception:
                    pass

        matches.sort(key=lambda x: -x["serendipity_score"])
        matches = matches[: max(1, min(25, int(limit)))]

        drafts_staged = 0
        if stage_drafts and self._apps is not None and hasattr(self._apps, "draft_for_code"):
            for m in matches[:3]:
                if not m["email"]:
                    continue
                first = (m["name"].split()[0] if m["name"] else "there")
                try:
                    await self._apps.draft_for_code(
                        to=m["email"],
                        subject=f"Coffee in {m['city']}?",
                        body=f"Hi {first},\n\nI'll be in {m['city']} soon and would love to grab a quick coffee and catch up on {m['company'] or 'what you are building'}.\n\nBest,",
                    )
                    m["draft_staged"] = True
                    drafts_staged += 1
                except Exception:
                    pass

        city_list = ", ".join(d["city"] for d in destinations)
        lines = [f"## Travel Serendipity Radar — {city_list}"]
        if not matches:
            lines.append("No neglected high-conviction founders matched in your graph for this destination.")
        else:
            for m in matches:
                lines.append(
                    f"- **{m['name']}** ({m['company'] or 'stealth'}) — {m['city']} | "
                    f"serendipity **{m['serendipity_score']}** | last touch **{m['days_since_touch']}d ago**"
                    + (" *(coffee draft staged)*" if m.get("draft_staged") else "")
                )
        self._journal.write("counterfactual", action="travel_scan", cities=len(destinations), matches=len(matches), drafts=drafts_staged)
        return {"destinations": destinations, "matches": matches, "drafts_staged": drafts_staged, "markdown": "\n".join(lines)}

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _audit(args: dict[str, Any]) -> dict[str, Any]:
            rep = self.anti_portfolio_audit(
                days=int(args.get("days") or 365),
                recalibrate=bool(args.get("recalibrate", False)),
            )
            return _ok(rep["markdown"])

        async def _travel(args: dict[str, Any]) -> dict[str, Any]:
            res = await self.travel_serendipity_scan(
                days=int(args.get("days") or 14),
                city=str(args.get("city") or ""),
                stage_drafts=bool(args.get("stage_drafts", False)),
                limit=int(args.get("limit") or 10),
            )
            return _ok(res["markdown"])

        registry.register(CapabilitySpec(
            name="anti_portfolio_audit",
            description="Audit passed deals against later funding/momentum breakouts to expose pass-reason blindspots and thesis drift (optional safe StealthRadar recalibration).",
            schema={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Lookback window in days (default 365)."},
                    "recalibrate": {"type": "boolean", "description": "Gently nudge StealthRadar weights when breakout misses exist."},
                },
            },
            handler=_audit,
            risk=READ,
            decide=ALLOW,
        ))
        registry.register(CapabilitySpec(
            name="travel_serendipity_scan",
            description="Cross-reference upcoming travel flights/events (or an explicit city) against Founder Graph relationship decay to surface neglected high-conviction contacts nearby.",
            schema={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Calendar lookahead days (default 14)."},
                    "city": {"type": "string", "description": "Optional city override (e.g. Bengaluru, San Francisco, London)."},
                    "stage_drafts": {"type": "boolean", "description": "Stage up to 3 zero-risk Gmail coffee-ping drafts."},
                    "limit": {"type": "integer"},
                },
            },
            handler=_travel,
            risk=READ,
            decide=ALLOW,
        ))
