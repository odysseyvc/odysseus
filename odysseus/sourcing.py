"""Odysseus Scout & Daily Startup Sourcing Engine (`StartupSourcingEngine`).

Continuously harvests both non-LinkedIn builder signals (GitHub velocity, Show/Launch HN,
Hugging Face trending models/spaces, arXiv papers-with-code, SEC EDGAR Form D, Exa X/launch
signals) and public accelerator/fellowship cohorts (Y Combinator, Peak XV Surge, Emergent
Ventures, Antler, EF, SPC).

Persists an entity-resolved intelligence graph (`sourcing_startups`, `sourcing_builders`,
`sourcing_signals`, `sourcing_snapshots`, `sourcing_theses`, and `sourcing_fts`), computes
4-pillar conviction scores (Builder, Velocity, Convergence, Thesis Fit), detects breakouts,
enriches dossiers with warm-intro paths from KnowledgeGraph, generates Market Maps, and
syncs directly to Attio CRM behind Odysseus's Two-Lock Security Kernel.
"""
from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timedelta
import hashlib
import html
import io
import json
import re
import secrets
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from .gate import ALLOW, ASK
from .journal import Journal
from .kernel.db import UnifiedDB, cosine_sim, hash_embed
from .kernel.registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec
from .scout_enrich import build_market_map, enrich_startup, push_startup_to_attio
from .scout_scoring import DEFAULT_THESES, compute_conviction
from .scout_signals import (
    harvest_arxiv,
    harvest_exa_global,
    harvest_github,
    harvest_hn,
    harvest_huggingface,
    harvest_sec_form_d,
    search_live_signals,
)

SOURCING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sourcing_startups (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    website TEXT NOT NULL DEFAULT '',
    one_liner TEXT NOT NULL DEFAULT '',
    founders TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '[]',
    cohort TEXT NOT NULL DEFAULT '',
    geography TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    sector TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    score INTEGER NOT NULL DEFAULT 0,
    why_now TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    notes TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    surfaced_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT 'company',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    score_breakdown_json TEXT NOT NULL DEFAULT '{}',
    builder_score INTEGER NOT NULL DEFAULT 0,
    velocity_score INTEGER NOT NULL DEFAULT 0,
    convergence_score INTEGER NOT NULL DEFAULT 0,
    conviction_summary TEXT NOT NULL DEFAULT '',
    github_url TEXT NOT NULL DEFAULT '',
    hf_url TEXT NOT NULL DEFAULT '',
    hn_url TEXT NOT NULL DEFAULT '',
    arxiv_url TEXT NOT NULL DEFAULT '',
    x_handle TEXT NOT NULL DEFAULT '',
    sec_cik TEXT NOT NULL DEFAULT '',
    warm_paths_json TEXT NOT NULL DEFAULT '[]',
    matched_theses_json TEXT NOT NULL DEFAULT '[]',
    enriched_at TEXT NOT NULL DEFAULT '',
    embedding_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_sourcing_rank
    ON sourcing_startups(tenant_id, status, score DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sourcing_domain
    ON sourcing_startups(tenant_id, domain);

CREATE TABLE IF NOT EXISTS sourcing_builders (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    startup_id TEXT NOT NULL,
    name TEXT NOT NULL,
    handle TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    profile_url TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    affiliations TEXT NOT NULL DEFAULT '',
    followers INTEGER NOT NULL DEFAULT 0,
    x_handle TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_builders_startup ON sourcing_builders(tenant_id, startup_id);

CREATE TABLE IF NOT EXISTS sourcing_signals (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    startup_id TEXT NOT NULL,
    source TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    strength REAL NOT NULL DEFAULT 0.0,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_startup ON sourcing_signals(tenant_id, startup_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS sourcing_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    startup_id TEXT NOT NULL,
    day TEXT NOT NULL,
    score INTEGER NOT NULL DEFAULT 0,
    github_stars INTEGER NOT NULL DEFAULT 0,
    hn_points INTEGER NOT NULL DEFAULT 0,
    hf_likes INTEGER NOT NULL DEFAULT 0,
    signal_count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_snapshots_startup ON sourcing_snapshots(tenant_id, startup_id, day ASC);

CREATE TABLE IF NOT EXISTS sourcing_theses (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    include_json TEXT NOT NULL DEFAULT '[]',
    exclude_json TEXT NOT NULL DEFAULT '[]',
    geos_json TEXT NOT NULL DEFAULT '[]',
    stages_json TEXT NOT NULL DEFAULT '[]',
    min_score INTEGER NOT NULL DEFAULT 35,
    weight REAL NOT NULL DEFAULT 1.0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS sourcing_fts USING fts5(
    id UNINDEXED,
    tenant_id UNINDEXED,
    name,
    one_liner,
    founders,
    sector,
    summary,
    tokenize='porter unicode61'
);
"""

_EXTRA_STARTUP_COLS: tuple[tuple[str, str], ...] = (
    ("entity_type", "TEXT NOT NULL DEFAULT 'company'"),
    ("metrics_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("score_breakdown_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("builder_score", "INTEGER NOT NULL DEFAULT 0"),
    ("velocity_score", "INTEGER NOT NULL DEFAULT 0"),
    ("convergence_score", "INTEGER NOT NULL DEFAULT 0"),
    ("conviction_summary", "TEXT NOT NULL DEFAULT ''"),
    ("github_url", "TEXT NOT NULL DEFAULT ''"),
    ("hf_url", "TEXT NOT NULL DEFAULT ''"),
    ("hn_url", "TEXT NOT NULL DEFAULT ''"),
    ("arxiv_url", "TEXT NOT NULL DEFAULT ''"),
    ("x_handle", "TEXT NOT NULL DEFAULT ''"),
    ("sec_cik", "TEXT NOT NULL DEFAULT ''"),
    ("warm_paths_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("matched_theses_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("enriched_at", "TEXT NOT NULL DEFAULT ''"),
    ("embedding_json", "TEXT NOT NULL DEFAULT '[]'"),
)

def _recent_yc_batches(ref_year: int | None = None) -> tuple[tuple[str, str], ...]:
    """Build recent YC cohort URLs dynamically across the current and prior calendar year."""
    y = int(ref_year or datetime.now().year)
    seasons = (("W", "winter"), ("F", "fall"), ("S", "summer"), ("X", "spring"))
    out: list[tuple[str, str]] = [("YC India", "https://yc-oss.github.io/api/tags/india.json")]
    for yr in (y, y - 1):
        yy = str(yr)[-2:]
        for code, slug in seasons:
            out.append((f"YC {code}{yy}", f"https://yc-oss.github.io/api/batches/{slug}-{yr}.json"))
    return tuple(out)


YC_ENDPOINTS: tuple[tuple[str, str], ...] = _recent_yc_batches(2026)
SURGE_URL = "https://www.surgeahead.com/companies/"
EMERGENT_URLS: tuple[str, ...] = (
    "https://marginalrevolution.com/?s=Emergent+Ventures+India+winners",
    "https://marginalrevolution.com/marginalrevolution/tag/emergent-ventures",
)

EXA_COHORT_QUERIES: tuple[tuple[str, str, str], ...] = (
    ("Emergent Ventures", "Emergent Ventures India winners cohort fellows startups 2025 2026", "Find named Emergent Ventures India fellows, winners, projects, or startups and their URLs."),
    ("Peak XV Surge", "Peak XV Surge cohort 10 cohort 11 startups list founders India 2025 2026", "Find named Peak XV Surge startups, founders, and one-line descriptions."),
    ("Antler India", "Antler India portfolio startups cohort founders pre-seed 2025 2026", "Find recent Antler India portfolio startups and founders."),
    ("EF India", "Entrepreneurs First India cohort startups founders 2025 2026", "Find recent Entrepreneurs First India startups and founders."),
    ("SPC India", "South Park Commons India fellows founders startups Bengaluru 2025 2026", "Find South Park Commons India founders or startups."),
)

FORMULA_PREFIXES = ("=", "+", "-", "@")
PLATFORM_HOSTS: frozenset[str] = frozenset({
    "github.com", "huggingface.co", "news.ycombinator.com", "arxiv.org",
    "x.com", "twitter.com", "sec.gov", "ycombinator.com", "surgeahead.com",
    "marginalrevolution.com", "linkedin.com",
})
VALID_STATUSES = frozenset({"new", "surfaced", "shortlisted", "attio", "outreach", "passed", "known"})

_INDIA_RE = re.compile(
    r"\b(india|bengaluru|bangalore|mumbai|delhi|new\s+delhi|gurgaon|gurugram|noida|"
    r"hyderabad|chennai|pune|kolkata|ahmedabad|jaipur)\b",
    re.I,
)
_DIASPORA_RE = re.compile(
    r"\b(indian[- ]origin|iit\b|iim\b|bits\s+pilani|nit\b|iiit\b|isb\b|"
    r"bengaluru\s+and\s+san\s+francisco|india\s*/\s*us)\b",
    re.I,
)
_EARLY_STAGE_RE = re.compile(
    r"\b(pre[- ]?seed|seed|early|fellow|grant|stealth|mvp|cohort|w26|f25|s25|x25|w25|"
    r"winter\s*2026|fall\s*2025|summer\s*2025|spring\s*2025|winter\s*2025|surge|emergent)\b",
    re.I,
)
_LATE_STAGE_RE = re.compile(r"\b(series\s+[b-z]|growth|late|public|acquired|inactive|exited)\b", re.I)
_SECTOR_RE = re.compile(
    r"\b(ai|agent|agents|llm|robotics|deep\s*tech|hardware|biotech|climate|fintech|"
    r"payments|infra|developer|dev\s*tools|saas|b2b|consumer|health|voice|manufacturing|space|defense)\b",
    re.I,
)

PROMPT = """Odysseus Scout (VC Startup & Builder Discovery). Use `scout_search`, `scout_enrich`, `scout_breakouts`, `scout_market_map`, `scout_thesis`, `scout_push_attio`, and `sourcing_sync`/`sourcing_shortlist`/`sourcing_export`/`sourcing_mark` to discover, score, enrich, map, and file early-stage startups and technical builders across GitHub, Hacker News (Show/Launch HN), Hugging Face, arXiv, SEC Form D, Exa, YC, Surge, and Emergent Ventures (deduplicated against Attio CRM).
Call `scout_search(live=true)` for natural-language scouting queries, `scout_enrich` for full dossiers and warm intro paths from the owner's network, and `scout_market_map` for clustered landscapes (which also renders to Canvas when available). Always get approval via `scout_push_attio` before creating CRM records or sending outreach."""


def _clean(val: Any, limit: int = 240) -> str:
    return " ".join(str(val or "").split())[:limit]


def _cell(val: Any) -> str:
    txt = str(val or "")
    return ("'" + txt) if txt.startswith(FORMULA_PREFIXES) else txt


def normalize_domain(url_or_domain: str) -> str:
    raw = str(url_or_domain or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlsplit(raw).hostname or "").lower()
    except Exception:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _company_domain(website: str) -> str:
    dom = normalize_domain(website)
    return "" if dom in PLATFORM_HOSTS else dom


def startup_key(name: str, website: str = "") -> str:
    dom = _company_domain(website)
    if dom and "." in dom:
        token = dom
    else:
        token = re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
    return "src_" + hashlib.sha1(token.encode("utf-8")).hexdigest()[:10]


def score_startup(item: dict[str, Any], *, source_count: int = 1) -> tuple[int, str]:
    """Score a startup for India & Indian-origin Pre-seed/Seed thesis-agnostic fit."""
    geo_text = f"{item.get('geography', '')} {item.get('website', '')} {item.get('one_liner', '')} {item.get('founders', '')} {item.get('cohort', '')}"
    stage_text = f"{item.get('stage', '')} {item.get('cohort', '')} {' '.join(item.get('sources') or [])}"
    sector_text = f"{item.get('sector', '')} {item.get('one_liner', '')}"

    score = 0
    reasons: list[str] = []

    if _INDIA_RE.search(geo_text) or str(item.get("website", "")).lower().endswith(".in"):
        score += 35
        reasons.append("India")
    elif _DIASPORA_RE.search(geo_text):
        score += 20
        reasons.append("Indian-origin")

    if _LATE_STAGE_RE.search(stage_text):
        score -= 50
    elif _EARLY_STAGE_RE.search(stage_text):
        score += 25
        reasons.append("Early stage")

    sec_m = _SECTOR_RE.search(sector_text)
    if sec_m:
        score += 15
        reasons.append(sec_m.group(1))

    if source_count >= 2:
        score += 15
        reasons.append(f"{source_count} sources")

    if item.get("website") and len(str(item.get("one_liner") or "")) >= 12:
        score += 10

    cohort = _clean(item.get("cohort"), 40)
    if cohort:
        reasons.insert(0, cohort)
    return max(0, min(100, score)), " | ".join(dict.fromkeys(reasons[:4]))


def parse_yc_payload(source_label: str, rows: Any) -> list[dict[str, Any]]:
    """Parse yc-oss company JSON payload into normalized startup records."""
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _clean(row.get("name"), 100)
        if not name:
            continue
        status_raw = str(row.get("status") or "").lower()
        if status_raw in ("inactive", "acquired", "public"):
            continue
        website = _clean(row.get("website") or "", 240)
        locs = row.get("all_locations") or row.get("regions") or []
        if isinstance(locs, list):
            geo = ", ".join(str(x) for x in locs[:4] if x)
        else:
            geo = str(locs or "")
        if "india" in source_label.lower() and "india" not in geo.lower():
            geo = f"India{'; ' + geo if geo else ''}"
        inds = row.get("industries") or row.get("tags") or []
        if isinstance(inds, list):
            sector = ", ".join(str(x) for x in inds[:3] if x)
        else:
            sector = str(row.get("industry") or inds or "")
        batch = _clean(row.get("batch") or "", 32)
        out.append({
            "name": name,
            "website": website,
            "one_liner": _clean(row.get("one_liner") or row.get("long_description") or "", 260),
            "founders": _clean(row.get("founders") or "", 160),
            "sources": ["YC"],
            "cohort": f"YC {batch}".strip() if batch else source_label,
            "geography": _clean(geo, 120),
            "stage": _clean(row.get("stage") or "Early", 60),
            "sector": _clean(sector, 100),
            "source_url": _clean(row.get("url") or website, 240),
        })
    return out


_TAG_RE = re.compile(r"<[^>]+>")
_SURGE_CARD_RE = re.compile(
    r'href="(https?://www\.surgeahead\.com/companies/[^"/#?]+/?)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_EV_LINK_RE = re.compile(
    r'href="(https?://marginalrevolution\.com/marginalrevolution/\d{4}/\d{2}/[^"]*emergent-ventures[^"]*)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_EV_BULLET_RE = re.compile(r"<(?:li|p)[^>]*>(.*?)</(?:li|p)>", re.I | re.S)


def _strip_html(raw: str) -> str:
    txt = _TAG_RE.sub(" ", html.unescape(raw or ""))
    return " ".join(txt.split())


def parse_surge_html(page_html: str, page_url: str = SURGE_URL) -> list[dict[str, Any]]:
    """Extract startup names/blurbs from Surge public company directory HTML when server-rendered."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for href, inner in _SURGE_CARD_RE.findall(page_html or ""):
        txt = _strip_html(inner)
        if not txt or len(txt) < 2 or txt.lower() in ("companies", "learn more", "view all"):
            continue
        slug_name = href.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()
        parts = [p.strip() for p in re.split(r"\s{2,}|\s[-|]\s", txt) if p.strip()]
        name = _clean(parts[0] if parts and len(parts[0]) <= 60 else slug_name, 80)
        blurb = _clean(" ".join(parts[1:]) if len(parts) > 1 else "", 240)
        low = name.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append({
            "name": name,
            "website": "",
            "one_liner": blurb or "Peak XV Surge portfolio startup",
            "founders": "",
            "sources": ["Peak XV Surge"],
            "cohort": "Surge",
            "geography": "India",
            "stage": "Seed",
            "sector": blurb[:80],
            "source_url": href or page_url,
        })
    return out


def parse_emergent_html(page_html: str, page_url: str = "") -> list[dict[str, Any]]:
    """Extract Emergent Ventures India fellows/projects from public Marginal Revolution posts/lists."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for block in _EV_BULLET_RE.findall(page_html or ""):
        plain = _strip_html(block)
        if len(plain) < 15 or len(plain) > 400:
            continue
        if "emergent ventures" in plain.lower() and ":" not in plain and "," not in plain:
            continue
        m_link = re.search(r'href="(https?://[^"]+)"', block, re.I)
        site = m_link.group(1) if m_link and "marginalrevolution.com" not in m_link.group(1).lower() else ""
        sep = re.match(r"^([A-Z][A-Za-z .'-]{2,48}?)(?:\s*,\s*|\s*:\s*|\s+is\s+|\s+to\s+)(.{10,220})$", plain)
        if not sep:
            continue
        name = _clean(sep.group(1), 80)
        desc = _clean(sep.group(2), 220)
        low = name.lower()
        if low in seen or any(w in low for w in ("cookie", "subscribe", "comment", "share")):
            continue
        seen.add(low)
        out.append({
            "name": name,
            "website": site,
            "one_liner": desc,
            "founders": name,
            "sources": ["Emergent Ventures"],
            "cohort": "Emergent Ventures India",
            "geography": "India",
            "stage": "Pre-seed / Grant",
            "sector": desc[:80],
            "source_url": site or page_url or EMERGENT_URLS[0],
        })
    return out


def parse_exa_cohort_results(source_name: str, results: list[Any]) -> list[dict[str, Any]]:
    """Convert Exa search result objects into normalized startup candidates."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in results or ():
        url = _clean(getattr(r, "url", "") or (r.get("url") if isinstance(r, dict) else "") or "", 240)
        title = _clean(getattr(r, "title", "") or (r.get("title") if isinstance(r, dict) else "") or "", 120)
        highlights = getattr(r, "highlights", None) or (r.get("highlights") if isinstance(r, dict) else None) or []
        blurb = _clean(" ".join(str(h) for h in highlights) if highlights else title, 240)
        if not title or len(title) < 3:
            continue
        name = _clean(re.split(r"\s*[|:\-]\s*", title)[0], 80)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({
            "name": name,
            "website": url,
            "one_liner": blurb,
            "founders": "",
            "sources": [source_name],
            "cohort": source_name,
            "geography": "India",
            "stage": "Pre-seed / Seed",
            "sector": blurb[:80],
            "source_url": url,
        })
    return out


class StartupSourcingEngine:
    """Unified startup & builder intelligence graph, scoring, search, enrichment, and Attio sync."""

    BUTTONS: tuple[str, ...] = ("Draft outreach", "Add top to Attio", "Export CSV")

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        exa: Any = None,
        known_check: Callable[[str, str], Awaitable[bool]] | None = None,
        http_client: Any = None,
        now: Callable[[], datetime] = datetime.now,
        at: str = "09:00",
        tz: str = "",
        default_limit: int = 8,
        github_token: str = "",
        knowledge: Any = None,
        attio: Any = None,
        second_call: Any = None,
        sources: tuple[str, ...] = (),
        canvas_sink: Any = None,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._exa = exa
        self._known_check = known_check
        self._client = http_client
        self._owns_client = http_client is None
        self._now = now
        self._at = (at or "09:00").strip()
        self._tz = (tz or "").strip()
        self._default_limit = max(3, min(15, int(default_limit or 8)))
        self._github_token = str(github_token or "").strip()
        self._knowledge = knowledge
        self._attio = attio
        self._second_call = second_call
        self._sources = tuple(s.strip().lower() for s in (sources or ()) if s.strip())
        self._canvas_sink = canvas_sink
        self._offers: dict[str, dict[str, Any]] = {}
        self._last_sync_ts: float = 0.0
        self._last_sent_day: str = ""
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._db._lock:
            self._db._conn.executescript(SOURCING_SCHEMA_SQL)
            cols = {str(r["name"]) for r in self._db._conn.execute("PRAGMA table_info(sourcing_startups)").fetchall()}
            for col_name, col_def in _EXTRA_STARTUP_COLS:
                if col_name not in cols:
                    self._db._conn.execute(f"ALTER TABLE sourcing_startups ADD COLUMN {col_name} {col_def}")
            self._db._conn.execute("CREATE INDEX IF NOT EXISTS idx_sourcing_github ON sourcing_startups(tenant_id, github_url)")
            cnt = self._db._conn.execute("SELECT COUNT(*) AS c FROM sourcing_theses WHERE tenant_id = ?", (self._tid,)).fetchone()
            if not cnt or int(cnt["c"]) == 0:
                ts = self._local_now().replace(microsecond=0).isoformat()
                for th in DEFAULT_THESES:
                    self._db._conn.execute(
                        "INSERT OR IGNORE INTO sourcing_theses("
                        "id, tenant_id, name, description, include_json, exclude_json, geos_json, stages_json, min_score, weight, active, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            th["id"], self._tid, th["name"], th["description"],
                            json.dumps(th["include_keywords"]), json.dumps(th["exclude_keywords"]),
                            json.dumps(th["geographies"]), json.dumps(th["stages"]),
                            int(th["min_score"]), float(th["weight"]), 1 if th.get("active", True) else 0, ts,
                        ),
                    )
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

    async def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.AsyncClient(
                timeout=15.0,
                follow_redirects=True,
                headers={"User-Agent": "OdysseusPersonalAI/2.0"},
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None and hasattr(self._client, "aclose"):
            await self._client.aclose()
            self._client = None

    def _sync_fts_row(self, sid: str, name: str, one_liner: str, founders: str, sector: str, summary: str) -> None:
        self._db._conn.execute("DELETE FROM sourcing_fts WHERE id = ? AND tenant_id = ?", (sid, self._tid))
        self._db._conn.execute(
            "INSERT INTO sourcing_fts(id, tenant_id, name, one_liner, founders, sector, summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sid, self._tid, name, one_liner, founders, sector, summary),
        )

    @staticmethod
    def _merge_metrics(old_m: dict[str, Any], new_m: dict[str, Any]) -> dict[str, Any]:
        merged = dict(old_m or {})
        for k, v in (new_m or {}).items():
            if v in (None, "", 0):
                continue
            if isinstance(v, (int, float)) and isinstance(merged.get(k), (int, float)):
                merged[k] = max(merged[k], v)
            else:
                merged[k] = v
        return merged

    def _upsert_builders_and_signals(
        self,
        startup_id: str,
        *,
        builders: list[dict[str, Any]] = (),
        signals: list[dict[str, Any]] = (),
    ) -> tuple[int, int]:
        ts = self._local_now().replace(microsecond=0).isoformat()
        b_added = 0
        s_added = 0
        with self._db._lock:
            for b in builders or ():
                if not isinstance(b, dict):
                    continue
                b_name = _clean(b.get("name") or b.get("handle") or "", 80)
                if not b_name:
                    continue
                handle = _clean(b.get("handle") or b_name.lower().replace(" ", "-"), 80)
                platform = _clean(b.get("platform") or "web", 32).lower()
                bid = "bld_" + hashlib.sha1(f"{startup_id}:{platform}:{handle.lower()}".encode("utf-8")).hexdigest()[:10]
                exists = self._db._conn.execute("SELECT id FROM sourcing_builders WHERE id = ? AND tenant_id = ?", (bid, self._tid)).fetchone()
                if exists is None:
                    self._db._conn.execute(
                        "INSERT INTO sourcing_builders("
                        "id, tenant_id, startup_id, name, handle, platform, profile_url, bio, affiliations, followers, x_handle, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            bid, self._tid, startup_id, b_name, handle, platform,
                            _clean(b.get("profile_url") or "", 240),
                            _clean(b.get("bio") or "", 220),
                            _clean(b.get("affiliations") or "", 140),
                            int(b.get("followers") or 0),
                            _clean(b.get("x_handle") or "", 60),
                            ts,
                        ),
                    )
                    b_added += 1
                else:
                    self._db._conn.execute(
                        "UPDATE sourcing_builders SET "
                        "name = CASE WHEN ? != '' THEN ? ELSE name END, "
                        "profile_url = CASE WHEN ? != '' THEN ? ELSE profile_url END, "
                        "bio = CASE WHEN length(?) > length(bio) THEN ? ELSE bio END, "
                        "affiliations = CASE WHEN ? != '' THEN ? ELSE affiliations END, "
                        "followers = MAX(followers, ?), "
                        "x_handle = CASE WHEN ? != '' THEN ? ELSE x_handle END, "
                        "updated_at = ? WHERE id = ? AND tenant_id = ?",
                        (
                            b_name, b_name,
                            _clean(b.get("profile_url") or "", 240), _clean(b.get("profile_url") or "", 240),
                            _clean(b.get("bio") or "", 220), _clean(b.get("bio") or "", 220),
                            _clean(b.get("affiliations") or "", 140), _clean(b.get("affiliations") or "", 140),
                            int(b.get("followers") or 0),
                            _clean(b.get("x_handle") or "", 60), _clean(b.get("x_handle") or "", 60),
                            ts, bid, self._tid,
                        ),
                    )

            for sg in signals or ():
                if not isinstance(sg, dict):
                    continue
                src = _clean(sg.get("source") or "Public", 48)
                stype = _clean(sg.get("signal_type") or "mention", 48)
                title = _clean(sg.get("title") or "", 160)
                url = _clean(sg.get("url") or "", 240)
                if not (title or url):
                    continue
                sg_id = "sig_" + hashlib.sha1(f"{startup_id}:{src}:{url or title}".encode("utf-8")).hexdigest()[:12]
                exists = self._db._conn.execute("SELECT id FROM sourcing_signals WHERE id = ? AND tenant_id = ?", (sg_id, self._tid)).fetchone()
                if exists is None:
                    self._db._conn.execute(
                        "INSERT INTO sourcing_signals("
                        "id, tenant_id, startup_id, source, signal_type, title, url, summary, strength, observed_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            sg_id, self._tid, startup_id, src, stype, title, url,
                            _clean(sg.get("summary") or "", 240),
                            float(sg.get("strength") or 0.0),
                            _clean(sg.get("observed_at") or ts, 40) or ts,
                        ),
                    )
                    s_added += 1
            self._db._conn.commit()
        return b_added, s_added

    def _record_snapshot(self, startup_id: str, *, day: str, score: int, metrics: dict[str, Any], signal_count: int) -> None:
        existing = self._db._conn.execute(
            "SELECT id FROM sourcing_snapshots WHERE tenant_id = ? AND startup_id = ? AND day = ?",
            (self._tid, startup_id, day),
        ).fetchone()
        gh_stars = int(metrics.get("github_stars") or 0)
        hn_pts = int(metrics.get("hn_points") or 0)
        hf_likes = int(metrics.get("hf_likes") or 0)
        if existing is None:
            self._db._conn.execute(
                "INSERT INTO sourcing_snapshots(tenant_id, startup_id, day, score, github_stars, hn_points, hf_likes, signal_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self._tid, startup_id, day, int(score), gh_stars, hn_pts, hf_likes, int(signal_count)),
            )
        else:
            self._db._conn.execute(
                "UPDATE sourcing_snapshots SET score=?, github_stars=MAX(github_stars, ?), hn_points=MAX(hn_points, ?), "
                "hf_likes=MAX(hf_likes, ?), signal_count=MAX(signal_count, ?) WHERE id=?",
                (int(score), gh_stars, hn_pts, hf_likes, int(signal_count), existing["id"]),
            )

    def _row_to_item(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["sources"] = json.loads(d.pop("sources_json", "[]") or "[]")
        d["metrics"] = json.loads(d.pop("metrics_json", "{}") or "{}")
        d["score_breakdown"] = json.loads(d.pop("score_breakdown_json", "{}") or "{}")
        d["warm_paths"] = json.loads(d.pop("warm_paths_json", "[]") or "[]")
        d["matched_theses"] = json.loads(d.pop("matched_theses_json", "[]") or "[]")
        d.pop("embedding_json", None)
        return d

    def list_theses(self) -> list[dict[str, Any]]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM sourcing_theses WHERE tenant_id = ? ORDER BY active DESC, created_at ASC",
                (self._tid,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append({
                "id": r["id"],
                "name": r["name"],
                "description": r["description"],
                "include_keywords": json.loads(r["include_json"] or "[]"),
                "exclude_keywords": json.loads(r["exclude_json"] or "[]"),
                "geographies": json.loads(r["geos_json"] or "[]"),
                "stages": json.loads(r["stages_json"] or "[]"),
                "min_score": int(r["min_score"] or 0),
                "weight": float(r["weight"] or 1.0),
                "active": bool(r["active"]),
                "created_at": r["created_at"],
            })
        return out

    def upsert_thesis(self, data: dict[str, Any]) -> dict[str, Any]:
        name = _clean(data.get("name") or "", 80)
        if not name:
            raise ValueError("Thesis name is required.")
        raw_id = _clean(data.get("id") or "", 64)
        tid = raw_id or re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48] or ("th_" + secrets.token_hex(4))
        ts = self._local_now().replace(microsecond=0).isoformat()

        def _as_list(val: Any) -> list[str]:
            if isinstance(val, (list, tuple)):
                return [str(x).strip() for x in val if str(x).strip()]
            if isinstance(val, str):
                return [p.strip() for p in val.split(",") if p.strip()]
            return []

        inc = _as_list(data.get("include_keywords"))
        exc = _as_list(data.get("exclude_keywords"))
        geos = _as_list(data.get("geographies"))
        stages = _as_list(data.get("stages"))
        desc = _clean(data.get("description") or "", 260)
        min_score = max(0, min(100, int(data.get("min_score") if data.get("min_score") is not None else 35)))
        weight = float(data.get("weight") or 1.0)
        active = 1 if data.get("active", True) else 0

        with self._db._lock:
            exists = self._db._conn.execute("SELECT id FROM sourcing_theses WHERE id = ? AND tenant_id = ?", (tid, self._tid)).fetchone()
            if exists is None:
                self._db._conn.execute(
                    "INSERT INTO sourcing_theses("
                    "id, tenant_id, name, description, include_json, exclude_json, geos_json, stages_json, min_score, weight, active, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (tid, self._tid, name, desc, json.dumps(inc), json.dumps(exc), json.dumps(geos), json.dumps(stages), min_score, weight, active, ts),
                )
            else:
                self._db._conn.execute(
                    "UPDATE sourcing_theses SET name=?, description=?, include_json=?, exclude_json=?, geos_json=?, stages_json=?, min_score=?, weight=?, active=? "
                    "WHERE id=? AND tenant_id=?",
                    (name, desc, json.dumps(inc), json.dumps(exc), json.dumps(geos), json.dumps(stages), min_score, weight, active, tid, self._tid),
                )
            self._db._conn.commit()
        return next(t for t in self.list_theses() if t["id"] == tid)

    def delete_thesis(self, thesis_id: str) -> bool:
        with self._db._lock:
            cur = self._db._conn.execute(
                "DELETE FROM sourcing_theses WHERE id = ? AND tenant_id = ?",
                (str(thesis_id or "").strip(), self._tid),
            )
            self._db._conn.commit()
            return cur.rowcount > 0

    def rescore_all(self, thesis_id: str = "") -> int:
        theses = self.list_theses()
        target_thesis = next((t for t in theses if t["id"] == thesis_id), None) if thesis_id else None
        count = 0
        with self._db._lock:
            rows = self._db._conn.execute("SELECT * FROM sourcing_startups WHERE tenant_id = ?", (self._tid,)).fetchall()
            for r in rows:
                item = self._row_to_item(r)
                sid = item["id"]
                sigs = [dict(x) for x in self._db._conn.execute("SELECT * FROM sourcing_signals WHERE tenant_id=? AND startup_id=?", (self._tid, sid)).fetchall()]
                blds = [dict(x) for x in self._db._conn.execute("SELECT * FROM sourcing_builders WHERE tenant_id=? AND startup_id=?", (self._tid, sid)).fetchall()]
                snaps = [dict(x) for x in self._db._conn.execute("SELECT * FROM sourcing_snapshots WHERE tenant_id=? AND startup_id=? ORDER BY day ASC", (self._tid, sid)).fetchall()]
                conv = compute_conviction(item, signals=sigs, builders=blds, snapshots=snaps, thesis=target_thesis, all_theses=theses)
                self._db._conn.execute(
                    "UPDATE sourcing_startups SET score=?, builder_score=?, velocity_score=?, convergence_score=?, "
                    "score_breakdown_json=?, why_now=?, matched_theses_json=? WHERE id=? AND tenant_id=?",
                    (
                        conv["total"], conv["builder_score"], conv["velocity_score"], conv["convergence_score"],
                        json.dumps(conv), conv["why_now"] or item.get("why_now", ""), json.dumps(conv["matched_theses"]),
                        sid, self._tid,
                    ),
                )
                count += 1
            self._db._conn.commit()
        return count

    def upsert_many(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """Deduplicate, merge multi-source signals & builders, recompute 4-pillar conviction, and index FTS5."""
        now_dt = self._local_now()
        ts = now_dt.replace(microsecond=0).isoformat()
        day = now_dt.date().isoformat()
        theses = self.list_theses()
        added = 0
        updated = 0
        signals_added = 0
        builders_added = 0

        with self._db._lock:
            for raw in items or ():
                name = _clean(raw.get("name"), 100)
                if not name:
                    continue
                website = _clean(raw.get("website") or "", 240)
                domain = _company_domain(website)
                github_url = _clean(raw.get("github_url") or "", 240)
                if not github_url and "github.com/" in website.lower():
                    github_url = website
                hf_url = _clean(raw.get("hf_url") or "", 240)
                hn_url = _clean(raw.get("hn_url") or "", 240)
                arxiv_url = _clean(raw.get("arxiv_url") or "", 240)
                x_handle = _clean(raw.get("x_handle") or "", 60)
                sec_cik = _clean(raw.get("sec_cik") or "", 30)

                sid = startup_key(name, website)
                row = self._db._conn.execute(
                    "SELECT * FROM sourcing_startups WHERE id = ? AND tenant_id = ?",
                    (sid, self._tid),
                ).fetchone()
                if row is None and domain:
                    row = self._db._conn.execute(
                        "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND domain = ? AND domain != ''",
                        (self._tid, domain),
                    ).fetchone()
                if row is None and github_url:
                    row = self._db._conn.execute(
                        "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND lower(github_url) = lower(?) AND github_url != ''",
                        (self._tid, github_url),
                    ).fetchone()
                if row is None:
                    row = self._db._conn.execute(
                        "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND lower(name) = lower(?)",
                        (self._tid, name),
                    ).fetchone()

                new_sources = [str(s).strip() for s in (raw.get("sources") or []) if str(s).strip()]
                raw_signals = list(raw.get("signals") or [])
                if isinstance(raw.get("signal"), dict):
                    raw_signals.append(raw["signal"])
                elif new_sources:
                    raw_signals.append({
                        "source": new_sources[0],
                        "signal_type": "directory_listing",
                        "title": f"{name} ({_clean(raw.get('cohort') or new_sources[0], 40)})",
                        "url": _clean(raw.get("source_url") or website, 240),
                        "summary": _clean(raw.get("one_liner"), 200),
                        "strength": 6.0,
                        "observed_at": ts,
                    })
                raw_builders = list(raw.get("builders") or [])

                if row is not None:
                    target_id = row["id"]
                    old_sources = json.loads(row["sources_json"] or "[]")
                    merged_sources = list(dict.fromkeys([*old_sources, *new_sources]))
                    merged_site = row["website"] or website
                    if website and any(h in str(row["website"]).lower() for h in PLATFORM_HOSTS) and domain:
                        merged_site = website
                    merged_dom = row["domain"] or domain
                    merged_liner = row["one_liner"] if len(row["one_liner"]) >= len(_clean(raw.get("one_liner"), 260)) else _clean(raw.get("one_liner"), 260)
                    merged_founders = row["founders"] or _clean(raw.get("founders"), 160)
                    merged_cohort = row["cohort"] or _clean(raw.get("cohort"), 60)
                    merged_geo = row["geography"] or _clean(raw.get("geography"), 120)
                    merged_stage = row["stage"] or _clean(raw.get("stage"), 60)
                    merged_sector = row["sector"] or _clean(raw.get("sector"), 100)
                    merged_url = row["source_url"] or _clean(raw.get("source_url"), 240)
                    merged_gh = row["github_url"] or github_url
                    merged_hf = row["hf_url"] or hf_url
                    merged_hn = row["hn_url"] or hn_url
                    merged_arxiv = row["arxiv_url"] or arxiv_url
                    merged_x = row["x_handle"] or x_handle
                    merged_cik = row["sec_cik"] or sec_cik
                    merged_metrics = self._merge_metrics(json.loads(row["metrics_json"] or "{}"), raw.get("metrics") or {})

                    b_add, s_add = self._upsert_builders_and_signals(target_id, builders=raw_builders, signals=raw_signals)
                    builders_added += b_add
                    signals_added += s_add

                    sigs = [dict(x) for x in self._db._conn.execute("SELECT * FROM sourcing_signals WHERE tenant_id=? AND startup_id=?", (self._tid, target_id)).fetchall()]
                    blds = [dict(x) for x in self._db._conn.execute("SELECT * FROM sourcing_builders WHERE tenant_id=? AND startup_id=?", (self._tid, target_id)).fetchall()]
                    snaps = [dict(x) for x in self._db._conn.execute("SELECT * FROM sourcing_snapshots WHERE tenant_id=? AND startup_id=? ORDER BY day ASC", (self._tid, target_id)).fetchall()]

                    candidate = {
                        "name": row["name"],
                        "website": merged_site,
                        "one_liner": merged_liner,
                        "founders": merged_founders,
                        "sources": merged_sources,
                        "cohort": merged_cohort,
                        "geography": merged_geo,
                        "stage": merged_stage,
                        "sector": merged_sector,
                        "metrics": merged_metrics,
                    }
                    conv = compute_conviction(candidate, signals=sigs, builders=blds, snapshots=snaps, all_theses=theses)
                    fts_blob = " ".join([row["name"], merged_liner, merged_founders, merged_sector, merged_cohort, " ".join(merged_sources)])
                    emb = json.dumps(hash_embed(fts_blob))
                    self._db._conn.execute(
                        "UPDATE sourcing_startups SET domain=?, website=?, one_liner=?, founders=?, sources_json=?, "
                        "cohort=?, geography=?, stage=?, sector=?, source_url=?, github_url=?, hf_url=?, hn_url=?, "
                        "arxiv_url=?, x_handle=?, sec_cik=?, metrics_json=?, score=?, builder_score=?, velocity_score=?, "
                        "convergence_score=?, score_breakdown_json=?, why_now=?, matched_theses_json=?, embedding_json=?, updated_at=? "
                        "WHERE id=? AND tenant_id=?",
                        (
                            merged_dom, merged_site, merged_liner, merged_founders,
                            json.dumps(merged_sources), merged_cohort, merged_geo, merged_stage,
                            merged_sector, merged_url, merged_gh, merged_hf, merged_hn,
                            merged_arxiv, merged_x, merged_cik, json.dumps(merged_metrics),
                            conv["total"], conv["builder_score"], conv["velocity_score"], conv["convergence_score"],
                            json.dumps(conv), conv["why_now"], json.dumps(conv["matched_theses"]),
                            emb, ts, target_id, self._tid,
                        ),
                    )
                    self._sync_fts_row(target_id, row["name"], merged_liner, merged_founders, merged_sector, row["conviction_summary"] or "")
                    self._record_snapshot(target_id, day=day, score=conv["total"], metrics=merged_metrics, signal_count=max(len(sigs), len(merged_sources)))
                    updated += 1
                else:
                    merged_sources = list(dict.fromkeys(new_sources or ["Public"]))
                    merged_metrics = dict(raw.get("metrics") or {})
                    one_liner = _clean(raw.get("one_liner"), 260)
                    founders = _clean(raw.get("founders"), 160)
                    cohort = _clean(raw.get("cohort"), 60)
                    geo = _clean(raw.get("geography"), 120)
                    stage = _clean(raw.get("stage"), 60)
                    sector = _clean(raw.get("sector"), 100)
                    source_url = _clean(raw.get("source_url") or website, 240)
                    entity_type = _clean(raw.get("entity_type") or "company", 32)

                    candidate = {
                        "name": name,
                        "website": website,
                        "one_liner": one_liner,
                        "founders": founders,
                        "sources": merged_sources,
                        "cohort": cohort,
                        "geography": geo,
                        "stage": stage,
                        "sector": sector,
                        "metrics": merged_metrics,
                    }
                    conv = compute_conviction(candidate, signals=raw_signals, builders=raw_builders, all_theses=theses)
                    fts_blob = " ".join([name, one_liner, founders, sector, cohort, " ".join(merged_sources)])
                    emb = json.dumps(hash_embed(fts_blob))
                    self._db._conn.execute(
                        "INSERT INTO sourcing_startups("
                        "id, tenant_id, name, domain, website, one_liner, founders, sources_json, "
                        "cohort, geography, stage, sector, source_url, score, why_now, status, notes, "
                        "first_seen_at, surfaced_at, updated_at, entity_type, metrics_json, score_breakdown_json, "
                        "builder_score, velocity_score, convergence_score, github_url, hf_url, hn_url, arxiv_url, "
                        "x_handle, sec_cik, matched_theses_json, embedding_json"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', '', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            sid, self._tid, name, domain, website, one_liner, founders,
                            json.dumps(merged_sources), cohort, geo, stage, sector, source_url,
                            conv["total"], conv["why_now"], ts, ts, entity_type,
                            json.dumps(merged_metrics), json.dumps(conv),
                            conv["builder_score"], conv["velocity_score"], conv["convergence_score"],
                            github_url, hf_url, hn_url, arxiv_url, x_handle, sec_cik,
                            json.dumps(conv["matched_theses"]), emb,
                        ),
                    )
                    b_add, s_add = self._upsert_builders_and_signals(sid, builders=raw_builders, signals=raw_signals)
                    builders_added += b_add
                    signals_added += s_add
                    self._sync_fts_row(sid, name, one_liner, founders, sector, "")
                    self._record_snapshot(sid, day=day, score=conv["total"], metrics=merged_metrics, signal_count=max(1, len(raw_signals), len(merged_sources)))
                    added += 1
            self._db._conn.commit()
        return {"added": added, "updated": updated, "signals_added": signals_added, "builders_added": builders_added}

    async def harvest_yc(self) -> list[dict[str, Any]]:
        client = await self._http()

        async def _fetch_one(label: str, url: str) -> list[dict[str, Any]]:
            try:
                r = await client.get(url)
                if r.status_code >= 400:
                    return []
                return parse_yc_payload(label, r.json())
            except Exception:
                return []

        batches = await asyncio.gather(*(_fetch_one(lbl, url) for lbl, url in YC_ENDPOINTS))
        return [item for grp in batches for item in grp]

    async def harvest_surge(self) -> list[dict[str, Any]]:
        client = await self._http()
        try:
            r = await client.get(SURGE_URL)
            if r.status_code < 400:
                return parse_surge_html(r.text, SURGE_URL)
        except Exception:
            pass
        return []

    async def harvest_emergent_ventures(self) -> list[dict[str, Any]]:
        client = await self._http()
        collected: list[dict[str, Any]] = []
        seen_posts: set[str] = set()
        for url in EMERGENT_URLS:
            try:
                r = await client.get(url)
                if r.status_code >= 400:
                    continue
                collected.extend(parse_emergent_html(r.text, url))
                for href, _lbl in _EV_LINK_RE.findall(r.text or "")[:3]:
                    if href not in seen_posts:
                        seen_posts.add(href)
                        r2 = await client.get(href)
                        if r2.status_code < 400:
                            collected.extend(parse_emergent_html(r2.text, href))
            except Exception:
                continue
        return collected

    async def harvest_exa_cohorts(self) -> list[dict[str, Any]]:
        if self._exa is None:
            return []
        loop = asyncio.get_running_loop()

        async def _one(src: str, q: str, obj: str) -> list[dict[str, Any]]:
            try:
                resp = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda: self._exa.search(
                            q,
                            num_results=6,
                            contents={"highlights": True},
                            objective=obj,
                        ),
                    ),
                    20.0,
                )
                return parse_exa_cohort_results(src, getattr(resp, "results", None) or [])
            except Exception:
                return []

        groups = await asyncio.gather(*(_one(s, q, o) for s, q, o in EXA_COHORT_QUERIES))
        return [item for grp in groups for item in grp]

    async def sync(self, *, include_exa: bool = True, sources: tuple[str, ...] | list[str] | None = None) -> dict[str, Any]:
        """Run directory & non-LinkedIn builder signal harvesters concurrently and persist merged rows."""
        client = await self._http()
        enabled = {s.strip().lower() for s in (sources or self._sources or ()) if str(s).strip()}

        def _want(key: str) -> bool:
            return (not enabled) or (key in enabled)

        jobs: list[tuple[str, Awaitable[list[dict[str, Any]]]]] = []
        if _want("yc"):
            jobs.append(("yc", self.harvest_yc()))
        if _want("surge"):
            jobs.append(("surge", self.harvest_surge()))
        if _want("emergent_ventures") or _want("emergent"):
            jobs.append(("emergent_ventures", self.harvest_emergent_ventures()))
        if _want("github"):
            jobs.append(("github", harvest_github(client, github_token=self._github_token, now=self._local_now())))
        if _want("hn"):
            jobs.append(("hn", harvest_hn(client)))
        if _want("huggingface") or _want("hf"):
            jobs.append(("huggingface", harvest_huggingface(client)))
        if _want("arxiv"):
            jobs.append(("arxiv", harvest_arxiv(client)))
        if _want("sec_form_d") or _want("sec"):
            jobs.append(("sec_form_d", harvest_sec_form_d(client, now=self._local_now())))
        if include_exa and self._exa is not None:
            if _want("exa_cohorts") or _want("exa"):
                jobs.append(("exa_cohorts", self.harvest_exa_cohorts()))
            if _want("exa_global") or _want("exa"):
                jobs.append(("exa_global", harvest_exa_global(self._exa)))

        gathered = await asyncio.gather(*(coro for _lbl, coro in jobs), return_exceptions=True)

        all_items: list[dict[str, Any]] = []
        source_counts: dict[str, int] = {}
        for (lbl, _coro), res in zip(jobs, gathered):
            if isinstance(res, list):
                source_counts[lbl] = len(res)
                all_items.extend(res)
            else:
                source_counts[lbl] = 0

        counts = self.upsert_many(all_items)
        self._last_sync_ts = self._local_now().timestamp()
        self._journal.write("sourcing", action="sync", fetched=len(all_items), **counts)
        return {"fetched": len(all_items), "sources": source_counts, **counts}

    async def shortlist(
        self,
        *,
        limit: int = 8,
        sector: str = "",
        source: str = "",
        mark_surfaced: bool = False,
        dedup_crm: bool = True,
    ) -> list[dict[str, Any]]:
        """Return top thesis-fit unseen startups, automatically skipping Attio CRM hits."""
        lim = max(1, min(25, int(limit or self._default_limit)))
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND status = 'new' "
                "ORDER BY score DESC, updated_at DESC LIMIT 120",
                (self._tid,),
            ).fetchall()

        sec_q = (sector or "").strip().lower()
        src_q = (source or "").strip().lower()
        picks: list[dict[str, Any]] = []

        for r in rows:
            item = self._row_to_item(r)
            if sec_q and sec_q not in f"{item['sector']} {item['one_liner']}".lower():
                continue
            if src_q and not any(src_q in s.lower() for s in item["sources"]) and src_q not in item["cohort"].lower():
                continue
            if dedup_crm and self._known_check is not None:
                try:
                    if await self._known_check(item["name"], item["domain"]):
                        self.mark_status(item["name"], "known", note="Already in Attio CRM")
                        continue
                except Exception:
                    pass
            picks.append(item)
            if len(picks) >= lim:
                break

        if mark_surfaced and picks:
            ts = self._local_now().replace(microsecond=0).isoformat()
            with self._db._lock:
                for p in picks:
                    self._db._conn.execute(
                        "UPDATE sourcing_startups SET status = 'surfaced', surfaced_at = ?, updated_at = ? "
                        "WHERE id = ? AND tenant_id = ? AND status = 'new'",
                        (ts, ts, p["id"], self._tid),
                    )
                self._db._conn.commit()
        return picks

    async def scout_search(
        self,
        query: str = "",
        *,
        thesis_id: str = "",
        source: str = "",
        status: str = "",
        min_score: int = 0,
        sort: str = "score",
        live: bool = False,
        limit: int = 15,
        dedup_crm: bool = True,
    ) -> dict[str, Any]:
        """Hybrid local FTS5 + cosine RRF search combined with optional live signal fan-out."""
        q = " ".join(str(query or "").split())
        lim = max(1, min(50, int(limit or 15)))
        live_counts: dict[str, int] = {}

        if live and q:
            client = await self._http()
            live_items, live_counts = await search_live_signals(
                q, client, exa=self._exa, github_token=self._github_token,
                sources=self._sources, now=self._local_now(),
            )
            if live_items:
                self.upsert_many(live_items)

        theses = self.list_theses()
        active_thesis = next((t for t in theses if t["id"] == thesis_id), None) if thesis_id else None

        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE tenant_id = ? ORDER BY score DESC, updated_at DESC LIMIT 400",
                (self._tid,),
            ).fetchall()

            fts_ranks: dict[str, int] = {}
            if q:
                tokens = re.findall(r"[A-Za-z0-9_]{2,}", q)
                if tokens:
                    fts_query = " OR ".join(f'"{t}"*' for t in tokens[:8])
                    try:
                        fts_rows = self._db._conn.execute(
                            "SELECT id, bm25(sourcing_fts) AS rank FROM sourcing_fts "
                            "WHERE tenant_id = ? AND sourcing_fts MATCH ? ORDER BY rank ASC LIMIT 120",
                            (self._tid, fts_query),
                        ).fetchall()
                        for idx, fr in enumerate(fts_rows, 1):
                            fts_ranks[str(fr["id"])] = idx
                    except Exception:
                        pass

        q_vec = hash_embed(q) if q else []
        vec_scored: list[tuple[float, str]] = []
        items_by_id: dict[str, dict[str, Any]] = {}

        src_q = (source or "").strip().lower()
        st_q = (status or "").strip().lower()

        for r in rows:
            item = self._row_to_item(r)
            if st_q:
                if item["status"].lower() != st_q:
                    continue
            elif item["status"] in ("passed", "known"):
                continue

            if src_q and not any(src_q in s.lower() for s in item["sources"]) and src_q not in item["cohort"].lower():
                continue

            if active_thesis is not None:
                conv = compute_conviction(item, thesis=active_thesis)
                item["score"] = conv["total"]
                item["builder_score"] = conv["builder_score"]
                item["velocity_score"] = conv["velocity_score"]
                item["convergence_score"] = conv["convergence_score"]
                item["score_breakdown"] = conv
                item["why_now"] = conv["why_now"] or item.get("why_now", "")

            if item["score"] < int(min_score or 0):
                continue

            items_by_id[item["id"]] = item
            if q:
                emb = json.loads(r["embedding_json"] or "[]") if r["embedding_json"] else []
                sim = cosine_sim(q_vec, emb) if emb else 0.0
                blob = f"{item['name']} {item['one_liner']} {item['founders']} {item['sector']} {item['cohort']} {' '.join(item['sources'])}".lower()
                tok_hits = sum(1 for tok in re.findall(r"[a-z0-9]{2,}", q.lower()) if tok in blob)
                if sim > 0 or tok_hits > 0:
                    vec_scored.append((sim + tok_hits * 0.25, item["id"]))

        vec_scored.sort(key=lambda x: x[0], reverse=True)
        vec_ranks = {sid: idx for idx, (_sim, sid) in enumerate(vec_scored, 1)}

        candidates = list(items_by_id.values())
        if q:
            scored_list: list[tuple[float, dict[str, Any]]] = []
            for item in candidates:
                sid = item["id"]
                rrf = 0.0
                if sid in fts_ranks:
                    rrf += 1.0 / (40 + fts_ranks[sid])
                if sid in vec_ranks:
                    rrf += 1.0 / (40 + vec_ranks[sid])
                if rrf == 0.0:
                    continue
                combined = rrf * 1000.0 + (item["score"] * 0.15)
                scored_list.append((combined, item))
            scored_list.sort(key=lambda pair: (-pair[0], -int(pair[1]["score"])))
            ordered = [pair[1] for pair in scored_list]
        else:
            if sort == "velocity":
                ordered = sorted(candidates, key=lambda x: (-int(x.get("velocity_score") or 0), -int(x["score"]), x["name"]))
            elif sort == "recent":
                ordered = sorted(candidates, key=lambda x: (x.get("updated_at") or "", int(x["score"])), reverse=True)
            elif sort == "convergence":
                ordered = sorted(candidates, key=lambda x: (-int(x.get("convergence_score") or 0), -int(x["score"]), x["name"]))
            else:
                ordered = sorted(candidates, key=lambda x: (-int(x["score"]), -int(x.get("velocity_score") or 0), x["name"]))

        results: list[dict[str, Any]] = []
        for item in ordered:
            if dedup_crm and self._known_check is not None:
                try:
                    if await self._known_check(item["name"], item["domain"]):
                        self.mark_status(item["name"], "known", note="Already in Attio CRM")
                        continue
                except Exception:
                    pass
            results.append(item)
            if len(results) >= lim:
                break

        return {
            "query": q,
            "thesis": active_thesis["name"] if active_thesis else "",
            "live": bool(live and q),
            "live_sources": live_counts,
            "total_matched": len(ordered),
            "results": results,
        }

    def list_breakouts(self, *, days: int = 7, limit: int = 12) -> list[dict[str, Any]]:
        """Return fastest-accelerating builders and multi-source convergence breakouts."""
        cutoff = (self._local_now() - timedelta(days=max(1, int(days)))).date().isoformat()
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND status NOT IN ('passed', 'known') "
                "ORDER BY (velocity_score + convergence_score) DESC, score DESC LIMIT 160",
                (self._tid,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = self._row_to_item(r)
                snaps = self._db._conn.execute(
                    "SELECT * FROM sourcing_snapshots WHERE tenant_id = ? AND startup_id = ? AND day >= ? ORDER BY day ASC",
                    (self._tid, item["id"], cutoff),
                ).fetchall()
                stars_delta = 0
                sig_delta = 0
                if len(snaps) >= 2:
                    stars_delta = int(snaps[-1]["github_stars"] or 0) - int(snaps[0]["github_stars"] or 0)
                    sig_delta = int(snaps[-1]["signal_count"] or 0) - int(snaps[0]["signal_count"] or 0)
                bd = item.get("score_breakdown") or {}
                spd = float((item.get("metrics") or {}).get("stars_per_day") or 0.0)
                is_brk = bool(bd.get("is_breakout") or item["convergence_score"] >= 14 or item["velocity_score"] >= 18 or stars_delta >= 20 or sig_delta >= 1 or spd >= 15)
                if not is_brk:
                    continue
                item["velocity_delta"] = {"stars_delta": stars_delta, "signal_delta": sig_delta}
                item["breakout_rank"] = item["velocity_score"] * 2 + item["convergence_score"] * 2 + stars_delta + sig_delta * 10
                out.append(item)
        out.sort(key=lambda x: (-int(x.get("breakout_rank") or 0), -int(x["score"])))
        return out[:max(1, min(50, int(limit or 12)))]

    def get_startup_detail(self, name_or_id: str) -> dict[str, Any] | None:
        key = " ".join(str(name_or_id or "").split())
        if not key:
            return None
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND (id = ? OR lower(name) = lower(?) OR (domain != '' AND domain = lower(?)))",
                (self._tid, key, key, _company_domain(key)),
            ).fetchone()
            if row is None:
                row = self._db._conn.execute(
                    "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND lower(name) LIKE ? ORDER BY score DESC LIMIT 1",
                    (self._tid, f"%{key.lower()}%"),
                ).fetchone()
            if row is None:
                return None
            item = self._row_to_item(row)
            sid = item["id"]
            item["builders"] = [
                dict(b) for b in self._db._conn.execute(
                    "SELECT * FROM sourcing_builders WHERE tenant_id = ? AND startup_id = ? ORDER BY followers DESC, updated_at DESC",
                    (self._tid, sid),
                ).fetchall()
            ]
            item["signals"] = [
                dict(sg) for sg in self._db._conn.execute(
                    "SELECT * FROM sourcing_signals WHERE tenant_id = ? AND startup_id = ? ORDER BY observed_at DESC",
                    (self._tid, sid),
                ).fetchall()
            ]
            item["snapshots"] = [
                dict(sn) for sn in self._db._conn.execute(
                    "SELECT * FROM sourcing_snapshots WHERE tenant_id = ? AND startup_id = ? ORDER BY day ASC",
                    (self._tid, sid),
                ).fetchall()
            ]
            return item

    def list_builders(self, *, query: str = "", limit: int = 40) -> list[dict[str, Any]]:
        q = " ".join(str(query or "").split()).lower()
        with self._db._lock:
            if q:
                like = f"%{q}%"
                rows = self._db._conn.execute(
                    "SELECT b.*, s.name AS startup_name, s.score AS startup_score, s.website AS startup_website "
                    "FROM sourcing_builders b LEFT JOIN sourcing_startups s ON s.id = b.startup_id AND s.tenant_id = b.tenant_id "
                    "WHERE b.tenant_id = ? AND (lower(b.name) LIKE ? OR lower(b.handle) LIKE ? OR lower(b.affiliations) LIKE ? OR lower(b.bio) LIKE ? OR lower(s.name) LIKE ?) "
                    "ORDER BY COALESCE(s.score, 0) DESC, b.followers DESC LIMIT ?",
                    (self._tid, like, like, like, like, like, int(limit)),
                ).fetchall()
            else:
                rows = self._db._conn.execute(
                    "SELECT b.*, s.name AS startup_name, s.score AS startup_score, s.website AS startup_website "
                    "FROM sourcing_builders b LEFT JOIN sourcing_startups s ON s.id = b.startup_id AND s.tenant_id = b.tenant_id "
                    "WHERE b.tenant_id = ? ORDER BY COALESCE(s.score, 0) DESC, b.followers DESC LIMIT ?",
                    (self._tid, int(limit)),
                ).fetchall()
        return [dict(r) for r in rows]

    async def enrich(self, name_or_id: str, *, deep_web: bool = True) -> dict[str, Any] | None:
        return await enrich_startup(self, name_or_id, deep_web=deep_web)

    async def market_map(self, query: str = "", *, thesis_id: str = "", limit: int = 30) -> dict[str, Any]:
        res = await self.scout_search(query, thesis_id=thesis_id, limit=limit, live=bool(query), dedup_crm=False)
        mm = build_market_map(res["results"], query=query, thesis_name=res.get("thesis") or "")
        if self._canvas_sink is not None:
            try:
                await self._canvas_sink(f"Scout Map: {query or 'Early Tech'}", mm["html"])
            except Exception:
                pass
        return mm

    async def push_to_attio(self, name_or_id: str) -> dict[str, Any]:
        return await push_startup_to_attio(self, self._attio, name_or_id)

    def stats(self) -> dict[str, Any]:
        counts = self.counts()
        with self._db._lock:
            b_cnt = self._db._conn.execute("SELECT COUNT(*) AS c FROM sourcing_builders WHERE tenant_id = ?", (self._tid,)).fetchone()
            s_cnt = self._db._conn.execute("SELECT COUNT(*) AS c FROM sourcing_signals WHERE tenant_id = ?", (self._tid,)).fetchone()
            brk_cnt = self._db._conn.execute(
                "SELECT COUNT(*) AS c FROM sourcing_startups WHERE tenant_id = ? AND status NOT IN ('passed','known') AND (convergence_score >= 14 OR velocity_score >= 18)",
                (self._tid,),
            ).fetchone()
            src_rows = self._db._conn.execute(
                "SELECT source, COUNT(*) AS c FROM sourcing_signals WHERE tenant_id = ? GROUP BY source ORDER BY c DESC",
                (self._tid,),
            ).fetchall()
        return {
            "counts": counts,
            "builders": int(b_cnt["c"]) if b_cnt else 0,
            "signals": int(s_cnt["c"]) if s_cnt else 0,
            "breakouts": int(brk_cnt["c"]) if brk_cnt else 0,
            "sources": {str(r["source"]): int(r["c"]) for r in src_rows},
            "theses": self.list_theses(),
        }

    def mark_status(self, name_or_id: str, status: str, *, note: str = "") -> dict[str, Any] | None:
        key = " ".join(str(name_or_id or "").split())
        st = (status or "").strip().lower()
        if st not in VALID_STATUSES:
            raise ValueError(f"Invalid sourcing status: {status!r}")
        if not key:
            return None
        ts = self._local_now().replace(microsecond=0).isoformat()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND (id = ? OR lower(name) = lower(?) OR (domain != '' AND domain = lower(?)))",
                (self._tid, key, key, _company_domain(key)),
            ).fetchone()
            if row is None:
                row = self._db._conn.execute(
                    "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND lower(name) LIKE ? ORDER BY score DESC LIMIT 1",
                    (self._tid, f"%{key.lower()}%"),
                ).fetchone()
            if row is None:
                return None
            self._db._conn.execute(
                "UPDATE sourcing_startups SET status = ?, notes = CASE WHEN ? != '' THEN ? ELSE notes END, updated_at = ? "
                "WHERE id = ? AND tenant_id = ?",
                (st, _clean(note, 240), _clean(note, 240), ts, row["id"], self._tid),
            )
            self._db._conn.commit()
            updated = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE id = ? AND tenant_id = ?",
                (row["id"], self._tid),
            ).fetchone()
            return self._row_to_item(updated) if updated else None

    def counts(self) -> dict[str, int]:
        with self._db._lock:
            rows = self._db._conn.execute(
                "SELECT status, COUNT(*) AS c FROM sourcing_startups WHERE tenant_id = ? GROUP BY status",
                (self._tid,),
            ).fetchall()
        out = {str(r["status"]): int(r["c"]) for r in rows}
        out["total"] = sum(out.values())
        return out

    def export_csv(self, *, include_passed: bool = False, limit: int = 1000) -> bytes:
        with self._db._lock:
            if include_passed:
                rows = self._db._conn.execute(
                    "SELECT * FROM sourcing_startups WHERE tenant_id = ? ORDER BY score DESC, updated_at DESC LIMIT ?",
                    (self._tid, int(limit)),
                ).fetchall()
            else:
                rows = self._db._conn.execute(
                    "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND status NOT IN ('passed', 'known') "
                    "ORDER BY score DESC, updated_at DESC LIMIT ?",
                    (self._tid, int(limit)),
                ).fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "rank", "score", "status", "name", "cohort", "sources", "geography",
            "stage", "sector", "founders", "one_liner", "website", "source_url",
            "why_now", "first_seen_at",
            "builder_score", "velocity_score", "convergence_score",
            "github_url", "hn_url", "hf_url", "arxiv_url", "metrics",
        ])
        for idx, r in enumerate(rows, 1):
            srcs = ", ".join(json.loads(r["sources_json"] or "[]"))
            writer.writerow([
                idx,
                int(r["score"]),
                _cell(r["status"]),
                _cell(r["name"]),
                _cell(r["cohort"]),
                _cell(srcs),
                _cell(r["geography"]),
                _cell(r["stage"]),
                _cell(r["sector"]),
                _cell(r["founders"]),
                _cell(r["one_liner"]),
                _cell(r["website"]),
                _cell(r["source_url"]),
                _cell(r["why_now"]),
                _cell(r["first_seen_at"]),
                int(r["builder_score"] or 0),
                int(r["velocity_score"] or 0),
                int(r["convergence_score"] or 0),
                _cell(r["github_url"] or ""),
                _cell(r["hn_url"] or ""),
                _cell(r["hf_url"] or ""),
                _cell(r["arxiv_url"] or ""),
                _cell(r["metrics_json"] or "{}"),
            ])
        return buf.getvalue().encode("utf-8-sig")

    async def build_digest(self, *, limit: int | None = None, sync_first: bool = True) -> dict[str, Any]:
        lim = max(1, min(12, int(limit or self._default_limit)))
        stats = self.counts()
        now_ts = self._local_now().timestamp()
        if sync_first and (stats.get("new", 0) < lim or (now_ts - self._last_sync_ts) > 12 * 3600):
            await self.sync()
            stats = self.counts()

        picks = await self.shortlist(limit=lim, mark_surfaced=True, dedup_crm=True)
        now_dt = self._local_now()
        header = f"**Odysseus Scout Daily ({now_dt.strftime('%a %d %b')})**"
        if not picks:
            return {
                "text": (
                    f"{header}\n"
                    f"No fresh unseen startups above cutoff today "
                    f"(pool: {stats.get('total', 0)} total, {stats.get('surfaced', 0)} surfaced)."
                ),
                "picks": [],
                "counts": stats,
            }

        lines = [header, "Top high-conviction builders & startups (deduped vs Attio + history):"]
        for idx, p in enumerate(picks, 1):
            site = p.get("website") or p.get("source_url") or ""
            tag = p.get("why_now") or p.get("cohort") or "Early stage"
            blurb = (p.get("one_liner") or "").strip()[:110]
            lines.append(f"{idx}. **{p['name']}** [{p['score']}] ({tag}) - {blurb}" + (f" ({site})" if site else ""))
        lines.append(f"\nPool: {stats.get('new', 0)} unseen | `/scout breakouts` | `/sourcing export` for CSV")
        return {"text": "\n".join(lines), "picks": picks, "counts": stats}

    async def send_digest(self, chat: Any, *, limit: int | None = None, sync_first: bool = True) -> str:
        digest = await self.build_digest(limit=limit, sync_first=sync_first)
        picks = digest["picks"]
        offer_id = "src_" + secrets.token_hex(4)
        self._offers[offer_id] = {
            "names": [p["name"] for p in picks],
            "websites": {p["name"]: (p.get("website") or p.get("source_url") or "") for p in picks},
            "date": self._local_now().date().isoformat(),
        }
        if len(self._offers) > 20:
            self._offers.pop(next(iter(self._offers)), None)

        if picks and hasattr(chat, "choose"):
            await chat.choose(digest["text"], offer_id, list(self.BUTTONS))
        else:
            await chat.send(digest["text"])
        self._journal.write("sourcing", action="digest", surfaced=len(picks))
        return digest["text"]

    def prompt_for_choice(self, offer_id: str, index: int) -> tuple[str, str, str] | None:
        """Map 1-tap digest button to `(kind, payload, ack_text)`."""
        offer = self._offers.get(offer_id)
        if offer is None:
            return None
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return None
        names = offer.get("names") or []
        summary = ", ".join(names[:8])
        if idx == 0:
            self._offers.pop(offer_id, None)
            return (
                "prompt",
                f"Draft crisp, high-conviction cold outreach emails/notes to the founders of these sourced startups: {summary}. "
                f"Find their founder emails if public and put each draft up for my 1-tap approval before sending.",
                f"Drafting outreach for {len(names)} startup(s)...",
            )
        if idx == 1:
            self._offers.pop(offer_id, None)
            return (
                "prompt",
                f"Add these sourced startups to Attio using `scout_push_attio` (or `sourcing_mark` with status `attio` if already present): {summary}.",
                f"Filing {len(names)} startup(s) to Attio...",
            )
        if idx == 2:
            self._offers.pop(offer_id, None)
            return ("export_csv", "", "Exporting your sourcing tracker CSV...")
        return None

    async def run_forever(self, chat: Any, every_s: float = 300.0) -> None:
        """Deliver the daily sourcing digest once per day at or after `self._at` (HH:MM)."""
        while True:
            try:
                now_dt = self._local_now()
                today = now_dt.date().isoformat()
                if self._at != "off" and self._last_sent_day != today and now_dt.strftime("%H:%M") >= self._at:
                    self._last_sent_day = today
                    await self.send_digest(chat)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._journal.write("error", where="sourcing.tick", error=type(e).__name__)
            await asyncio.sleep(max(10.0, float(every_s)))

    def register_into(self, registry: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        tcheck = tainted_fn or (lambda _t: [])

        async def _sync(args: dict[str, Any]) -> dict[str, Any]:
            srcs = args.get("sources") if isinstance(args, dict) else None
            res = await self.sync(sources=srcs)
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        async def _shortlist(args: dict[str, Any]) -> dict[str, Any]:
            picks = await self.shortlist(
                limit=int(args.get("limit") or self._default_limit),
                sector=str(args.get("sector") or ""),
                source=str(args.get("source") or ""),
                mark_surfaced=bool(args.get("mark_surfaced", False)),
            )
            if not picks:
                return {"content": [{"type": "text", "text": "No unseen startups matched. Run `sourcing_sync` or `scout_search`."}]}
            lines = []
            for idx, p in enumerate(picks, 1):
                lines.append(
                    f"{idx}. {p['name']} | score={p['score']} | {p['why_now']} | {p['one_liner']} | {p['website'] or p['source_url']}"
                )
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        async def _export(args: dict[str, Any]) -> dict[str, Any]:
            data = self.export_csv(include_passed=bool(args.get("include_passed", False)))
            return {"content": [{"type": "text", "text": data.decode("utf-8-sig", errors="replace")[:15000]}]}

        async def _mark(args: dict[str, Any]) -> dict[str, Any]:
            try:
                row = self.mark_status(
                    str(args.get("name") or ""),
                    str(args.get("status") or ""),
                    note=str(args.get("note") or ""),
                )
            except ValueError as e:
                return {"content": [{"type": "text", "text": str(e)}], "is_error": True}
            if row is None:
                return {"content": [{"type": "text", "text": f"Startup `{args.get('name', '')}` not found in sourcing pool."}], "is_error": True}
            return {"content": [{"type": "text", "text": f"Marked `{row['name']}` as `{row['status']}`."}]}

        async def _scout_search(args: dict[str, Any]) -> dict[str, Any]:
            res = await self.scout_search(
                str(args.get("query") or ""),
                thesis_id=str(args.get("thesis_id") or ""),
                source=str(args.get("source") or ""),
                status=str(args.get("status") or ""),
                min_score=int(args.get("min_score") or 0),
                sort=str(args.get("sort") or "score"),
                live=bool(args.get("live", True)),
                limit=int(args.get("limit") or 12),
            )
            picks = res["results"]
            if not picks:
                return {"content": [{"type": "text", "text": f"No startups matched query={res['query']!r}."}]}
            lines = [f"Found {len(picks)} of {res['total_matched']} matches (live={res['live']}):"]
            for idx, p in enumerate(picks, 1):
                bd = p.get("score_breakdown") or {}
                lines.append(
                    f"{idx}. {p['name']} | score={p['score']} (B:{p.get('builder_score',0)} V:{p.get('velocity_score',0)} C:{p.get('convergence_score',0)} T:{bd.get('thesis_score',0)}) "
                    f"| {','.join(p['sources'])} | {p['why_now']} | {p['one_liner']} | {p['website'] or p['source_url']}"
                )
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        async def _scout_enrich(args: dict[str, Any]) -> dict[str, Any]:
            target = str(args.get("name_or_id") or "").strip()
            if not target:
                return {"content": [{"type": "text", "text": "Provide `name_or_id` to enrich."}], "is_error": True}
            det = await self.enrich(target, deep_web=bool(args.get("deep_web", True)))
            if det is None:
                return {"content": [{"type": "text", "text": f"Startup `{target}` not found."}], "is_error": True}
            return {"content": [{"type": "text", "text": json.dumps({
                "id": det["id"],
                "name": det["name"],
                "website": det["website"],
                "score": det["score"],
                "score_breakdown": det["score_breakdown"],
                "why_now": det["why_now"],
                "founders": det["founders"],
                "metrics": det["metrics"],
                "conviction_summary": det["conviction_summary"],
                "builders": det["builders"][:6],
                "warm_paths": det["warm_paths"][:6],
                "signals": det["signals"][:8],
            }, ensure_ascii=False)}]}

        async def _scout_breakouts(args: dict[str, Any]) -> dict[str, Any]:
            rows = self.list_breakouts(days=int(args.get("days") or 7), limit=int(args.get("limit") or 10))
            if not rows:
                return {"content": [{"type": "text", "text": "No breakout velocity or convergence hits yet. Run `sourcing_sync` first."}]}
            lines = []
            for idx, p in enumerate(rows, 1):
                vd = p.get("velocity_delta") or {}
                lines.append(
                    f"{idx}. {p['name']} | score={p['score']} | V={p['velocity_score']} C={p['convergence_score']} "
                    f"| +{vd.get('stars_delta', 0)}★ | {p['why_now']} | {p['website'] or p['source_url']}"
                )
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        async def _scout_market_map(args: dict[str, Any]) -> dict[str, Any]:
            mm = await self.market_map(
                str(args.get("query") or ""),
                thesis_id=str(args.get("thesis_id") or ""),
                limit=int(args.get("limit") or 25),
            )
            summary_segs = [
                {
                    "segment": seg["name"],
                    "count": seg["count"],
                    "avg_score": seg["avg_score"],
                    "breakouts": seg["breakouts"],
                    "top": [f"{s['name']} ({s['score']})" for s in seg["startups"][:6]],
                }
                for seg in mm["segments"]
            ]
            return {"content": [{"type": "text", "text": json.dumps({"total": mm["total"], "segments": summary_segs}, ensure_ascii=False)}]}

        async def _scout_thesis(args: dict[str, Any]) -> dict[str, Any]:
            action = str(args.get("action") or "list").strip().lower()
            if action == "list":
                return {"content": [{"type": "text", "text": json.dumps(self.list_theses(), ensure_ascii=False)}]}
            if action == "delete":
                ok = self.delete_thesis(str(args.get("id") or ""))
                return {"content": [{"type": "text", "text": "Deleted thesis." if ok else "Thesis not found."}], "is_error": not ok}
            if action == "rescore":
                n = self.rescore_all(str(args.get("id") or ""))
                return {"content": [{"type": "text", "text": f"Rescored {n} startups."}]}
            try:
                th = self.upsert_thesis(args)
                rescored = self.rescore_all()
                return {"content": [{"type": "text", "text": json.dumps({"thesis": th, "rescored": rescored}, ensure_ascii=False)}]}
            except ValueError as e:
                return {"content": [{"type": "text", "text": str(e)}], "is_error": True}

        async def _scout_push_attio(args: dict[str, Any]) -> dict[str, Any]:
            target = str(args.get("name_or_id") or "").strip()
            res = await self.push_to_attio(target)
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                "is_error": not bool(res.get("ok")),
            }

        def _describe_attio_push(args: dict[str, Any]) -> str:
            target = str(args.get("name_or_id") or "").strip()
            det = self.get_startup_detail(target)
            if det is None:
                return f"Push `{target}` to Attio CRM?"
            srcs = ", ".join(det.get("sources") or [])
            return (
                f"Create/update company in Attio CRM and attach Odysseus Scout dossier?\n\n"
                f"Company: {det['name']}\n"
                f"Domain/URL: {det.get('domain') or det.get('website') or 'n/a'}\n"
                f"Founders: {det.get('founders') or 'unknown'}\n"
                f"Conviction: {det['score']}/100 ({srcs}) — {det.get('why_now', '')}"
            )

        def _describe_thesis(args: dict[str, Any]) -> str:
            act = str(args.get("action") or "upsert").strip().lower()
            return f"Update Scout investment thesis ({act}: {args.get('name') or args.get('id') or ''})?"

        registry.register(CapabilitySpec(
            name="sourcing_sync",
            description="Harvest GitHub, Hacker News, Hugging Face, arXiv, SEC Form D, Exa launches, YC, Surge, and Emergent Ventures into the Scout graph.",
            schema={
                "type": "object",
                "properties": {
                    "sources": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of sources (github, hn, huggingface, arxiv, sec_form_d, yc, surge, emergent_ventures, exa)."},
                },
            },
            handler=_sync,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="sourcing_shortlist",
            description="Return top ranked unseen sourced startups (deduplicated against Attio CRM and prior passes).",
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Number of startups (default 8)."},
                    "sector": {"type": "string", "description": "Optional sector keyword filter."},
                    "source": {"type": "string", "description": "Optional source filter (e.g. GitHub, Show HN, YC, Surge)."},
                    "mark_surfaced": {"type": "boolean", "description": "Set true to mark returned startups surfaced."},
                },
            },
            handler=_shortlist,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="sourcing_export",
            description="Export the living sourced startup tracker as UTF-8 CSV rows (with conviction breakdown and signal URLs).",
            schema={
                "type": "object",
                "properties": {"include_passed": {"type": "boolean"}},
            },
            handler=_export,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="sourcing_mark",
            description="Update a sourced startup's status (`shortlisted`, `passed`, `attio`, `outreach`, `surfaced`, `known`) so passed/filed names are never resurfaced.",
            schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": ["new", "surfaced", "shortlisted", "attio", "outreach", "passed", "known"]},
                    "note": {"type": "string"},
                },
                "required": ["name", "status"],
            },
            handler=_mark,
            risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('name', '')} {a.get('note', '')}") else ALLOW,
            describe=lambda a: f"Mark sourced startup `{a.get('name', '')}` as `{a.get('status', '')}`?",
        ))
        registry.register(CapabilitySpec(
            name="scout_search",
            description="Natural-language VC discovery across local intelligence graph + live non-LinkedIn signals (GitHub, HN, Hugging Face, arXiv, Exa).",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language search query (e.g. 'voice agents inference rust', 'ex-OpenAI devtools')."},
                    "thesis_id": {"type": "string", "description": "Optional saved thesis ID to score against."},
                    "source": {"type": "string", "description": "Optional source filter (GitHub, Show HN, HuggingFace, arXiv, YC, SEC Form D)."},
                    "status": {"type": "string", "description": "Optional status filter."},
                    "min_score": {"type": "integer", "description": "Minimum conviction score (0-100)."},
                    "sort": {"type": "string", "enum": ["score", "velocity", "convergence", "recent"]},
                    "live": {"type": "boolean", "description": "Set true (default) to also fan out live searches across GitHub/HN/HF/arXiv/Exa."},
                    "limit": {"type": "integer", "description": "Max results (default 12)."},
                },
            },
            handler=_scout_search,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="scout_enrich",
            description="Deep-enrich a startup or builder with GitHub contributors/README, HuggingFace stats, Exa evidence, KnowledgeGraph warm intro paths, and 4-pillar conviction summary.",
            schema={
                "type": "object",
                "properties": {
                    "name_or_id": {"type": "string", "description": "Startup name, domain, or ID."},
                    "deep_web": {"type": "boolean", "description": "Run live Exa web verification (default true)."},
                },
                "required": ["name_or_id"],
            },
            handler=_scout_enrich,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="scout_breakouts",
            description="Surface fastest-accelerating startups and multi-source signal convergences (e.g. GitHub + Show HN, arXiv + GitHub).",
            schema={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Lookback window in days (default 7)."},
                    "limit": {"type": "integer", "description": "Max breakout companies (default 10)."},
                },
            },
            handler=_scout_breakouts,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="scout_market_map",
            description="Generate a segmented Market Map across sourced startups (clusters by category, computes avg conviction & breakouts, and renders interactive Canvas when open).",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional market/theme query (e.g. 'AI voice agents', 'CUDA inference')."},
                    "thesis_id": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
            handler=_scout_market_map,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="scout_thesis",
            description="Manage saved Scout investment theses (list, create/update, delete, or rescore the pool against a thesis).",
            schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "upsert", "delete", "rescore"]},
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "include_keywords": {"type": "array", "items": {"type": "string"}},
                    "exclude_keywords": {"type": "array", "items": {"type": "string"}},
                    "geographies": {"type": "array", "items": {"type": "string"}},
                    "stages": {"type": "array", "items": {"type": "string"}},
                    "min_score": {"type": "integer"},
                    "active": {"type": "boolean"},
                },
            },
            handler=_scout_thesis,
            risk=CHANGE,
            decide=lambda a: (
                ALLOW if str(a.get("action") or "list").lower() == "list"
                else (ASK if (str(a.get("action") or "").lower() == "delete" or tcheck(f"{a.get('name', '')} {a.get('description', '')}")) else ALLOW)
            ),
            describe=_describe_thesis,
        ))
        registry.register(CapabilitySpec(
            name="scout_push_attio",
            description="Push a sourced startup and its full Scout dossier (conviction breakdown, links, warm intro paths) into Attio CRM.",
            schema={
                "type": "object",
                "properties": {
                    "name_or_id": {"type": "string", "description": "Startup name or ID to file in Attio."},
                },
                "required": ["name_or_id"],
            },
            handler=_scout_push_attio,
            risk=CHANGE,
            decide=ASK,
            describe=_describe_attio_push,
        ))
