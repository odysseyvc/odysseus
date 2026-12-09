"""Daily Startup Sourcing Engine (`StartupSourcingEngine`).

Continuously harvests public accelerator, fellowship, and founder lists (Y Combinator,
Peak XV Surge, Emergent Ventures, plus optional web cohort searches), scores startups
for an India & Indian-origin Pre-seed/Seed thesis-agnostic mandate, deduplicates across
sources and against Attio CRM + prior owner feedback, and delivers a crisp Top 5-10
daily digest on WhatsApp/Telegram with 1-tap actions and a full CSV tracker export.
"""
from __future__ import annotations

import asyncio
import csv
from datetime import datetime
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
from .kernel.db import UnifiedDB
from .kernel.registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec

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
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sourcing_rank
    ON sourcing_startups(tenant_id, status, score DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sourcing_domain
    ON sourcing_startups(tenant_id, domain);
"""

YC_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("YC India", "https://yc-oss.github.io/api/tags/india.json"),
    ("YC W26", "https://yc-oss.github.io/api/batches/winter-2026.json"),
    ("YC F25", "https://yc-oss.github.io/api/batches/fall-2025.json"),
    ("YC S25", "https://yc-oss.github.io/api/batches/summer-2025.json"),
    ("YC X25", "https://yc-oss.github.io/api/batches/spring-2025.json"),
    ("YC W25", "https://yc-oss.github.io/api/batches/winter-2025.json"),
)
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

PROMPT = """Daily Startup Sourcing. Use `sourcing_sync`, `sourcing_shortlist`, `sourcing_export`, and `sourcing_mark` for daily India & Indian-origin Pre-seed/Seed deal sourcing across Y Combinator, Peak XV Surge, Emergent Ventures, Antler, EF, and SPC cohorts (automatically deduplicated against Attio CRM and previously passed/surfaced names).
When asked to update or push to a Google Sheet, call `sourcing_shortlist` or `sourcing_export` and append cleanly into the sheet; ask approval before emailing founders or mutating CRM deals."""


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


def startup_key(name: str, website: str = "") -> str:
    dom = normalize_domain(website)
    token = dom if dom and "." in dom else re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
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
        # Typical winner format: "Name, project/startup description..." or "Name: project..."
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
        # Derive clean candidate name from title before separators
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
    """Persistent daily startup sourcing, thesis scoring, Attio dedup, and 1-tap digest delivery."""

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
        self._offers: dict[str, dict[str, Any]] = {}
        self._last_sync_ts: float = 0.0
        self._last_sent_day: str = ""
        with self._db._lock:
            self._db._conn.executescript(SOURCING_SCHEMA_SQL)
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

    def upsert_many(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """Deduplicate, merge multi-source signals, recompute thesis score, and preserve owner verdicts."""
        ts = self._local_now().replace(microsecond=0).isoformat()
        added = 0
        updated = 0
        with self._db._lock:
            for raw in items or ():
                name = _clean(raw.get("name"), 100)
                if not name:
                    continue
                website = _clean(raw.get("website") or "", 240)
                domain = normalize_domain(website)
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
                if row is None:
                    row = self._db._conn.execute(
                        "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND lower(name) = lower(?)",
                        (self._tid, name),
                    ).fetchone()

                new_sources = [str(s).strip() for s in (raw.get("sources") or []) if str(s).strip()]
                if row is not None:
                    old_sources = json.loads(row["sources_json"] or "[]")
                    merged_sources = list(dict.fromkeys([*old_sources, *new_sources]))
                    merged_site = row["website"] or website
                    merged_dom = row["domain"] or domain
                    merged_liner = row["one_liner"] if len(row["one_liner"]) >= len(_clean(raw.get("one_liner"), 260)) else _clean(raw.get("one_liner"), 260)
                    merged_founders = row["founders"] or _clean(raw.get("founders"), 160)
                    merged_cohort = row["cohort"] or _clean(raw.get("cohort"), 60)
                    merged_geo = row["geography"] or _clean(raw.get("geography"), 120)
                    merged_stage = row["stage"] or _clean(raw.get("stage"), 60)
                    merged_sector = row["sector"] or _clean(raw.get("sector"), 100)
                    merged_url = row["source_url"] or _clean(raw.get("source_url"), 240)
                    candidate = {
                        "website": merged_site,
                        "one_liner": merged_liner,
                        "founders": merged_founders,
                        "sources": merged_sources,
                        "cohort": merged_cohort,
                        "geography": merged_geo,
                        "stage": merged_stage,
                        "sector": merged_sector,
                    }
                    sc, why = score_startup(candidate, source_count=len(merged_sources))
                    self._db._conn.execute(
                        "UPDATE sourcing_startups SET domain=?, website=?, one_liner=?, founders=?, sources_json=?, "
                        "cohort=?, geography=?, stage=?, sector=?, source_url=?, score=?, why_now=?, updated_at=? "
                        "WHERE id=? AND tenant_id=?",
                        (
                            merged_dom, merged_site, merged_liner, merged_founders,
                            json.dumps(merged_sources), merged_cohort, merged_geo, merged_stage,
                            merged_sector, merged_url, sc, why, ts, row["id"], self._tid,
                        ),
                    )
                    updated += 1
                else:
                    sc, why = score_startup(raw, source_count=max(1, len(new_sources)))
                    self._db._conn.execute(
                        "INSERT INTO sourcing_startups("
                        "id, tenant_id, name, domain, website, one_liner, founders, sources_json, "
                        "cohort, geography, stage, sector, source_url, score, why_now, status, notes, "
                        "first_seen_at, surfaced_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', '', ?, '', ?)",
                        (
                            sid, self._tid, name, domain, website,
                            _clean(raw.get("one_liner"), 260),
                            _clean(raw.get("founders"), 160),
                            json.dumps(list(dict.fromkeys(new_sources or ["Public"]))),
                            _clean(raw.get("cohort"), 60),
                            _clean(raw.get("geography"), 120),
                            _clean(raw.get("stage"), 60),
                            _clean(raw.get("sector"), 100),
                            _clean(raw.get("source_url") or website, 240),
                            sc, why, ts, ts,
                        ),
                    )
                    added += 1
            self._db._conn.commit()
        return {"added": added, "updated": updated}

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
                            contents={"highlights": {"max_characters": 400}},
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

    async def sync(self, *, include_exa: bool = True) -> dict[str, Any]:
        """Run all public directory harvesters concurrently and persist merged thesis-scored rows."""
        tasks: list[Awaitable[list[dict[str, Any]]]] = [
            self.harvest_yc(),
            self.harvest_surge(),
            self.harvest_emergent_ventures(),
        ]
        if include_exa and self._exa is not None:
            tasks.append(self.harvest_exa_cohorts())
        gathered = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: list[dict[str, Any]] = []
        source_counts: dict[str, int] = {}
        labels = ["yc", "surge", "emergent_ventures", "exa_cohorts"]
        for lbl, res in zip(labels, gathered):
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
            item = dict(r)
            item["sources"] = json.loads(item.pop("sources_json") or "[]")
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

    def mark_status(self, name_or_id: str, status: str, *, note: str = "") -> dict[str, Any] | None:
        key = " ".join(str(name_or_id or "").split())
        st = (status or "").strip().lower()
        if st not in ("new", "surfaced", "attio", "outreach", "passed", "known"):
            raise ValueError(f"Invalid sourcing status: {status!r}")
        if not key:
            return None
        ts = self._local_now().replace(microsecond=0).isoformat()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM sourcing_startups WHERE tenant_id = ? AND (id = ? OR lower(name) = lower(?) OR domain = lower(?))",
                (self._tid, key, key, normalize_domain(key)),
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
            return dict(updated) if updated else None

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
        header = f"**Daily Startup Sourcing ({now_dt.strftime('%a %d %b')})**"
        if not picks:
            return {
                "text": (
                    f"{header}\n"
                    f"No fresh unseen India/Indian-origin Pre-seed/Seed startups above cutoff today "
                    f"(pool: {stats.get('total', 0)} total, {stats.get('surfaced', 0)} surfaced)."
                ),
                "picks": [],
                "counts": stats,
            }

        lines = [header, "India & Indian-origin Pre-seed/Seed (deduped vs Attio + history):"]
        for idx, p in enumerate(picks, 1):
            site = p.get("website") or p.get("source_url") or ""
            tag = p.get("why_now") or p.get("cohort") or "Early stage"
            blurb = (p.get("one_liner") or "").strip()[:110]
            lines.append(f"{idx}. **{p['name']}** [{p['score']}] ({tag}) - {blurb}" + (f" ({site})" if site else ""))
        lines.append(f"\nPool: {stats.get('new', 0)} unseen remaining | `/sourcing export` for full CSV")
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
                f"Add these sourced startups to Attio (create company records and initial sourcing note if not already present, "
                f"and call `sourcing_mark` with status `attio` for each): {summary}.",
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

        async def _sync(_args: dict[str, Any]) -> dict[str, Any]:
            res = await self.sync()
            return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

        async def _shortlist(args: dict[str, Any]) -> dict[str, Any]:
            picks = await self.shortlist(
                limit=int(args.get("limit") or self._default_limit),
                sector=str(args.get("sector") or ""),
                source=str(args.get("source") or ""),
                mark_surfaced=bool(args.get("mark_surfaced", False)),
            )
            if not picks:
                return {"content": [{"type": "text", "text": "No unseen startups matched. Run `sourcing_sync` or broaden filters."}]}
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

        registry.register(CapabilitySpec(
            name="sourcing_sync",
            description="Harvest public YC, Peak XV Surge, Emergent Ventures, and cohort startup lists into the sourcing pool and score for India/Indian-origin Pre-seed/Seed fit.",
            schema={"type": "object", "properties": {}},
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
                    "source": {"type": "string", "description": "Optional source filter (e.g. YC, Surge, Emergent)."},
                    "mark_surfaced": {"type": "boolean", "description": "Set true to mark returned startups surfaced."},
                },
            },
            handler=_shortlist,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="sourcing_export",
            description="Export the living sourced startup tracker as UTF-8 CSV rows (for spreadsheet sync or file delivery).",
            schema={
                "type": "object",
                "properties": {"include_passed": {"type": "boolean"}},
            },
            handler=_export,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="sourcing_mark",
            description="Update a sourced startup's status (`passed`, `attio`, `outreach`, `surfaced`, `known`) so passed/filed names are never resurfaced.",
            schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": ["new", "surfaced", "attio", "outreach", "passed", "known"]},
                    "note": {"type": "string"},
                },
                "required": ["name", "status"],
            },
            handler=_mark,
            risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('name', '')} {a.get('note', '')}") else ALLOW,
            describe=lambda a: f"Mark sourced startup `{a.get('name', '')}` as `{a.get('status', '')}`?",
        ))
