"""Evertrace.ai-Class Pre-Stealth & Stealth Founder Detection Engine (`StealthRadarEngine`).

Detects pre-stealth and stealth founders weeks or months before formal launch or fundraising by
triangulating multi-source signals across:
  1. Career transitions & stealth bios (`career_move`, `social_stealth`) via public Exa search
  2. GitHub behavioral velocity (`github_velocity`: repo creation bursts, new orgs, commit cadence)
  3. Co-founder clustering (`cofounder_cluster`: >=2 builders converging on a new non-mega repo/org)
  4. Certificate Transparency & fresh stealth domains (`domain_crt_sh` via public `crt.sh` logs)
  5. Academic / deep-tech commercialization spinouts (`academic_spinout` via arXiv + demo domains)
  6. Trade registry / SEC EDGAR Form D & early incorporation filings (`registry_form_d`)

Cross-signal triangulation computes a `stealth_score` (0-100), auto-captures high-conviction
discoveries into `FounderIntelligenceGraph`, syncs facts into `KnowledgeGraph`, and sends
deduplicated breakout alerts without repeating already-seen signal sets.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
import secrets
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus, urlsplit

from .gate import ALLOW, ASK
from .journal import Journal
from .kernel.db import UnifiedDB
from .kernel.http_pool import get_shared_http_client
from .kernel.registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec
from .scout_scoring import COHORT_PEDIGREE_RE, PEDIGREE_RE
from .scout_signals import MEGA_ORGS, harvest_arxiv, is_noise_repo, parse_form_d_xml

STEALTH_RADAR_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS stealth_watchlist (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    github_handle TEXT NOT NULL DEFAULT '',
    linkedin_url TEXT NOT NULL DEFAULT '',
    x_handle TEXT NOT NULL DEFAULT '',
    prior_org TEXT NOT NULL DEFAULT '',
    domain_hint TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(tenant_id, kind, target)
);
CREATE INDEX IF NOT EXISTS idx_sw_tenant_active ON stealth_watchlist(tenant_id, active, kind);

CREATE TABLE IF NOT EXISTS stealth_signals (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    person_key TEXT NOT NULL,
    person_name TEXT NOT NULL,
    prior_org TEXT NOT NULL DEFAULT '',
    company_hint TEXT NOT NULL DEFAULT '',
    domain_hint TEXT NOT NULL DEFAULT '',
    github_handle TEXT NOT NULL DEFAULT '',
    linkedin_url TEXT NOT NULL DEFAULT '',
    x_handle TEXT NOT NULL DEFAULT '',
    signal_type TEXT NOT NULL,
    strength REAL NOT NULL DEFAULT 0.0,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    evidence_url TEXT NOT NULL DEFAULT '',
    dedup_key TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_ss_tenant_person ON stealth_signals(tenant_id, person_key, observed_at DESC);

CREATE TABLE IF NOT EXISTS stealth_alerts (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    person_key TEXT NOT NULL,
    person_name TEXT NOT NULL,
    stealth_score INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT 'early_signal',
    signal_types_json TEXT NOT NULL DEFAULT '[]',
    founder_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    alerted_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(tenant_id, person_key)
);
"""

PROMPT = """[Pre-Stealth & Stealth Founder Radar (Evertrace-class)]
Use `stealth_watch` to track target builders, GitHub handles, domain stems, or alumni pools (e.g. OpenAI, DeepMind, Stripe, ISRO, Sarvam, Nvidia), or `action="discover_alumni"` to expand the builder watchlist. Use `stealth_scan` to run a multi-signal scan across GitHub velocity, co-founder clusters, `crt.sh` SSL certificates, stealth career moves, arXiv spinouts, Form D, India MCA incorporations, patents, and cohort launches; use `stealth_radar_feed` to inspect ranked candidates and `stealth_outreach_draft` for warm-path & tailored outreach drafts."""

DEFAULT_ALUMNI_POOLS: tuple[str, ...] = (
    "OpenAI", "DeepMind", "Nvidia", "Stripe", "ISRO", "Sarvam", "SpaceX", "Scale AI",
)

SIGNAL_WEIGHTS: dict[str, int] = {
    "career_move": 22,
    "social_stealth": 20,
    "github_velocity": 22,
    "cofounder_cluster": 28,
    "domain_crt_sh": 20,
    "academic_spinout": 18,
    "registry_form_d": 30,
    "registry_mca": 26,
    "patent_filing": 22,
    "cohort_launch": 26,
}

_MCA_CIN_RE = re.compile(r"\b([UL]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6})\b")
_MCA_CORP_RE = re.compile(r"\b([A-Z][A-Za-z0-9&.\- ]{2,55}\s+(?:Private\s+Limited|Pvt\.?\s+Ltd\.?|LLP))\b")
_PATENT_RE = re.compile(r"\b(?:patent|patented|inventor[s]?|uspto|wo\d{6,}|us\d{7,}|in\d{6,})\b", re.I)
_COHORT_NAME_RE = re.compile(r"\b(y\s+combinator|yc\s+[wfs]\d{2}|emergent\s+ventures|sequoia\s+surge|peak\s+xv\s+surge|antler|south\s+park\s+commons|spc\s+fellow)\b", re.I)

_STEALTH_BIO_RE = re.compile(
    r"\b(stealth|building something new|exploring what'?s next|new venture|"
    r"co-?founder\s+at\s+stealth|founding\s+something|left\s+[A-Z][A-Za-z0-9.&-]{1,28}|"
    r"formerly\s+(?:at|of)\s+[A-Z][A-Za-z0-9.&-]{1,28}|ex-[A-Z][A-Za-z0-9.&-]{1,24})\b",
    re.I,
)
_NAME_LEAD_RE = re.compile(r"^([A-Z][a-zA-Z'’-]+(?:\s+[A-Z][a-zA-Z'’-]+){1,3})\s*(?:[-–|:•]|$)")
_GH_USER_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)", re.I)
_LI_USER_RE = re.compile(r"(?:https?://)?(?:[a-z]+\.)?linkedin\.com/in/([A-Za-z0-9_.-]+)", re.I)
_X_USER_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,20})", re.I)

_CDN_OR_PLATFORM_DOMAINS: frozenset[str] = frozenset({
    "amazonaws.com", "azurewebsites.net", "cloudflare.com", "cloudfront.net",
    "fastly.net", "firebaseapp.com", "github.io", "gitlab.io", "google.com",
    "herokuapp.com", "netlify.app", "pages.dev", "render.com", "vercel.app",
    "web.app", "workers.dev", "wordpress.com", "fly.dev", "railway.app",
})
_UNIVERSITY_DOMAINS: tuple[str, ...] = (".edu", ".ac.uk", ".ac.in", ".edu.in", "arxiv.org", "huggingface.co", "github.com")


def _clean(val: Any, limit: int = 220) -> str:
    return " ".join(str(val or "").split())[:limit]


def _utc_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_dt(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return None


def _person_key(name: str = "", *, github_handle: str = "", linkedin_url: str = "") -> str:
    if github_handle:
        clean_gh = github_handle.strip().lstrip("@").lower()
        if clean_gh:
            return f"gh:{clean_gh}"
    if linkedin_url:
        m = _LI_USER_RE.search(linkedin_url)
        if m:
            return f"li:{m.group(1).lower()}"
    tokens = re.findall(r"[a-z0-9]+", (name or "").lower())
    return "nm:" + "_".join(tokens[:4]) if tokens else "unknown"


def _root_domain(host: str) -> str:
    h = str(host or "").strip().lower().lstrip("*.")
    if "://" in h:
        h = (urlsplit(h).hostname or "").lower()
    if ":" in h:
        h = h.split(":", 1)[0]
    parts = [p for p in h.split(".") if p]
    if len(parts) < 2:
        return ""
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


# ---------------------------------------------------------------------------
# Pure Deterministic Multi-Source Harvesters (Offline-Testable)
# ---------------------------------------------------------------------------

def detect_cofounder_clusters(
    repo_contributors: dict[str, list[dict[str, Any]]],
    *,
    observed_at: str = "",
) -> list[dict[str, Any]]:
    """Identify pairs/small teams of builders collaborating on brand-new non-mega repos."""
    out: list[dict[str, Any]] = []
    stamp = observed_at or _utc_now().isoformat()
    for repo_full, contributors in (repo_contributors or {}).items():
        owner = repo_full.split("/", 1)[0].strip().lower() if "/" in repo_full else ""
        repo_name = repo_full.rsplit("/", 1)[-1].strip()
        if not repo_name or is_noise_repo(repo_name, "", [], owner=owner):
            continue
        humans = []
        for c in contributors or ():
            if not isinstance(c, dict):
                continue
            login = _clean(c.get("login") or c.get("handle") or "", 60)
            ctype = str(c.get("type") or "User").lower()
            commits = int(c.get("contributions") or c.get("commits") or 1)
            if not login or ctype == "bot" or login.endswith("[bot]") or commits < 2:
                continue
            humans.append((login, commits))
        if not (2 <= len(humans) <= 8):
            continue
        lead_login, _ = sorted(humans, key=lambda x: -x[1])[0]
        mates = ", ".join(h for h, _ in humans[:4])
        url = f"https://github.com/{repo_full}"
        out.append({
            "person_key": _person_key(lead_login, github_handle=lead_login),
            "person_name": lead_login,
            "company_hint": owner if owner and owner != lead_login.lower() else repo_name,
            "github_handle": lead_login,
            "signal_type": "cofounder_cluster",
            "strength": min(35.0, 20.0 + 4.0 * len(humans)),
            "title": f"Co-founder cluster on {repo_full} ({len(humans)} builders)",
            "summary": f"Shared early commit velocity on {repo_full} by: {mates}",
            "evidence_url": url,
            "dedup_key": f"cofounder:{repo_full.lower()}:{len(humans)}",
            "observed_at": stamp,
        })
    return out


def parse_github_stealth_events(
    handle: str,
    events: list[dict[str, Any]] | None = None,
    repos: list[dict[str, Any]] | None = None,
    orgs: list[dict[str, Any]] | None = None,
    *,
    prior_org: str = "",
    person_name: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Detect GitHub pre-stealth inflection signals (repo bursts, new orgs, active commit streaks)."""
    clean_handle = str(handle or "").strip().lstrip("@")
    if not clean_handle or clean_handle.lower() in MEGA_ORGS:
        return []
    ref_now = _utc_now(now)
    cutoff_30d = ref_now - timedelta(days=30)
    pkey = _person_key(person_name or clean_handle, github_handle=clean_handle)
    disp = _clean(person_name or clean_handle, 100)
    signals: list[dict[str, Any]] = []

    recent_repos: list[dict[str, Any]] = []
    for repo in repos or ():
        if not isinstance(repo, dict):
            continue
        rname = _clean(repo.get("name") or "", 80)
        desc = _clean(repo.get("description") or "", 200)
        if not rname or is_noise_repo(rname, desc, repo.get("topics") or (), is_fork=bool(repo.get("fork")), owner=clean_handle):
            continue
        created = _parse_dt(str(repo.get("created_at") or ""))
        if created is not None and created >= cutoff_30d:
            recent_repos.append(repo)

    push_count = 0
    created_repo_events = 0
    for ev in events or ():
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        created = _parse_dt(str(ev.get("created_at") or ""))
        if created is not None and created < cutoff_30d:
            continue
        if ev_type == "PushEvent":
            commits = len(((ev.get("payload") or {}).get("commits") or []))
            push_count += max(1, commits)
        elif ev_type == "CreateEvent" and ((ev.get("payload") or {}).get("ref_type") == "repository"):
            created_repo_events += 1

    new_orgs = [
        _clean(o.get("login") or "", 80)
        for o in (orgs or ())
        if isinstance(o, dict) and str(o.get("login") or "").strip().lower() not in MEGA_ORGS
    ]

    if len(recent_repos) >= 2 or created_repo_events >= 2 or push_count >= 12:
        sample = recent_repos[0] if recent_repos else {}
        url = str(sample.get("html_url") or f"https://github.com/{clean_handle}")
        dom = _root_domain(str(sample.get("homepage") or ""))
        signals.append({
            "person_key": pkey,
            "person_name": disp,
            "prior_org": prior_org,
            "company_hint": new_orgs[0] if new_orgs else _clean(sample.get("name") or "", 80),
            "domain_hint": dom,
            "github_handle": clean_handle,
            "signal_type": "github_velocity",
            "strength": min(32.0, 15.0 + 4.0 * len(recent_repos) + 0.5 * min(20, push_count)),
            "title": f"GitHub build burst by @{clean_handle} ({len(recent_repos)} new repos, {push_count} commits/30d)",
            "summary": _clean(sample.get("description") or f"Active stealth build cadence from @{clean_handle}", 220),
            "evidence_url": url,
            "dedup_key": f"ghvel:{clean_handle.lower()}:{ref_now.strftime('%Y-%m')}",
            "observed_at": ref_now.isoformat(),
        })

    if new_orgs:
        org_login = new_orgs[0]
        signals.append({
            "person_key": pkey,
            "person_name": disp,
            "prior_org": prior_org,
            "company_hint": org_login,
            "github_handle": clean_handle,
            "signal_type": "cofounder_cluster",
            "strength": 24.0,
            "title": f"@{clean_handle} linked to emerging GitHub org `{org_login}`",
            "summary": f"Observed non-mega GitHub org `{org_login}` on builder @{clean_handle}",
            "evidence_url": f"https://github.com/{org_login}",
            "dedup_key": f"ghorg:{clean_handle.lower()}:{org_login.lower()}",
            "observed_at": ref_now.isoformat(),
        })

    return signals


def parse_crt_sh_certs(
    payload: Any,
    *,
    stem: str = "",
    person_name: str = "",
    github_handle: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Extract newly issued non-platform root domains from Certificate Transparency logs (`crt.sh`)."""
    if not isinstance(payload, list):
        return []
    ref_now = _utc_now(now)
    cutoff = ref_now - timedelta(days=45)
    seen_roots: set[str] = set()
    out: list[dict[str, Any]] = []
    stem_l = stem.strip().lower()
    pkey = _person_key(person_name or stem, github_handle=github_handle)
    disp = _clean(person_name or stem or "Stealth Domain", 100)

    for row in payload:
        if not isinstance(row, dict):
            continue
        raw_name = str(row.get("common_name") or row.get("name_value") or "").splitlines()[0].strip()
        root = _root_domain(raw_name)
        if not root or root in seen_roots or any(root.endswith(p) for p in _CDN_OR_PLATFORM_DOMAINS):
            continue
        not_before = _parse_dt(str(row.get("not_before") or row.get("entry_timestamp") or ""))
        if not_before is not None and not_before < cutoff:
            continue
        if stem_l and stem_l not in root and stem_l not in raw_name.lower():
            continue
        seen_roots.add(root)
        cert_id = str(row.get("id") or root)
        out.append({
            "person_key": pkey,
            "person_name": disp,
            "company_hint": root.split(".", 1)[0].title(),
            "domain_hint": root,
            "github_handle": github_handle,
            "signal_type": "domain_crt_sh",
            "strength": 22.0,
            "title": f"Fresh SSL certificate detected for `{root}`",
            "summary": f"Certificate Transparency log (`crt.sh` #{cert_id}) issued for `{raw_name}` matching `{stem or root}`.",
            "evidence_url": f"https://crt.sh/?q={quote_plus(root)}",
            "dedup_key": f"crt:{root}:{not_before.strftime('%Y-%m') if not_before else ref_now.strftime('%Y-%m')}",
            "observed_at": (not_before or ref_now).isoformat(),
        })
        if len(out) >= 10:
            break
    return out


def parse_stealth_career_hits(
    hits: list[Any] | None,
    *,
    alumni_orgs: tuple[str, ...] = DEFAULT_ALUMNI_POOLS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Parse Exa web/LinkedIn/X results for pre-stealth career departures and stealth bios."""
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for h in hits or ():
        url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "").strip()
        title = _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "", 180)
        snippet = _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "", 360)
        blob = f"{title} {snippet}".strip()
        if not blob or not _STEALTH_BIO_RE.search(blob):
            continue

        m_name = _NAME_LEAD_RE.search(title)
        person_name = _clean(m_name.group(1) if m_name else title.split("|", 1)[0].split("-", 1)[0], 80)
        if not person_name or len(person_name.split()) > 5:
            continue

        gh_m = _GH_USER_RE.search(f"{url} {blob}")
        li_m = _LI_USER_RE.search(f"{url} {blob}")
        x_m = _X_USER_RE.search(f"{url} {blob}")
        gh_handle = gh_m.group(1) if gh_m and gh_m.group(1).lower() not in MEGA_ORGS else ""
        li_url = f"https://www.linkedin.com/in/{li_m.group(1)}" if li_m else ""
        x_handle = f"@{x_m.group(1)}" if x_m and x_m.group(1).lower() not in ("intent", "search", "explore", "home") else ""

        prior = ""
        for org in alumni_orgs:
            if re.search(rf"\b(?:ex[-\s]*|left\s+|formerly\s+(?:at|of)\s+|{re.escape(org)}\b){re.escape(org)}?", blob, re.I) and org.lower() in blob.lower():
                prior = org
                break
        if not prior:
            ped_m = PEDIGREE_RE.search(blob) or COHORT_PEDIGREE_RE.search(blob)
            if ped_m:
                prior = ped_m.group(0).strip()

        is_social = "x.com/" in url.lower() or "twitter.com/" in url.lower()
        sig_type = "social_stealth" if is_social else "career_move"
        ped_bonus = 6.0 if prior else 0.0
        out.append({
            "person_key": _person_key(person_name, github_handle=gh_handle, linkedin_url=li_url),
            "person_name": person_name,
            "prior_org": prior,
            "company_hint": "Stealth",
            "github_handle": gh_handle,
            "linkedin_url": li_url,
            "x_handle": x_handle,
            "signal_type": sig_type,
            "strength": 24.0 + ped_bonus,
            "title": f"{person_name}" + (f" (ex-{prior})" if prior else "") + " -> stealth transition cue",
            "summary": _clean(snippet or title, 220),
            "evidence_url": url,
            "dedup_key": f"{sig_type}:{_person_key(person_name, github_handle=gh_handle, linkedin_url=li_url)}:{url[:90].lower()}",
            "observed_at": ref_now.isoformat(),
        })
    return out


def parse_academic_spinout_signals(
    arxiv_records: list[dict[str, Any]] | None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Flag researchers shipping papers paired with external commercial domains or dedicated repos."""
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for rec in arxiv_records or ():
        if not isinstance(rec, dict):
            continue
        website = str(rec.get("website") or "").strip()
        gh_url = str(rec.get("github_url") or "").strip()
        arxiv_url = str(rec.get("arxiv_url") or rec.get("source_url") or "").strip()
        authors = [a.strip() for a in str(rec.get("founders") or "").split(",") if a.strip()]
        if not authors:
            continue
        has_commercial_site = bool(website and not any(u in website.lower() for u in _UNIVERSITY_DOMAINS))
        if not (has_commercial_site or gh_url):
            continue
        lead = authors[0]
        gh_m = _GH_USER_RE.search(gh_url)
        gh_handle = gh_m.group(1) if gh_m and gh_m.group(1).lower() not in MEGA_ORGS else ""
        dom = _root_domain(website) if has_commercial_site else ""
        out.append({
            "person_key": _person_key(lead, github_handle=gh_handle),
            "person_name": lead,
            "company_hint": _clean(rec.get("name") or "", 80),
            "domain_hint": dom,
            "github_handle": gh_handle,
            "signal_type": "academic_spinout",
            "strength": 24.0 if has_commercial_site else 16.0,
            "title": f"Research-to-product artifact `{rec.get('name')}` by {lead}",
            "summary": _clean(rec.get("one_liner") or "", 220),
            "evidence_url": website or gh_url or arxiv_url,
            "dedup_key": f"arxiv:{(arxiv_url or rec.get('name', '')).lower()}:{lead.lower()}",
            "observed_at": str(((rec.get("signal") or {}).get("observed_at")) or ref_now.isoformat()),
        })
    return out


def parse_registry_signals(
    form_d_xmls: list[tuple[str, str]] | None = None,
    exa_hits: list[Any] | None = None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Map SEC Form D filings and incorporation announcements back to human founders."""
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for filing_url, xml_text in form_d_xmls or ():
        parsed = parse_form_d_xml(xml_text)
        execs = parsed.get("related_persons") or parsed.get("executives") or []
        if not execs:
            continue
        lead = str(execs[0]).strip()
        m_ent = re.search(r"<entityName>\s*([^<]+?)\s*</entityName>", xml_text or "", re.I)
        entity = _clean((m_ent.group(1) if m_ent else "") or parsed.get("entity_name") or parsed.get("issuer") or "New Filing", 100)
        amt = parsed.get("total_offering_amount") or parsed.get("total_amount_sold")
        amt_s = f"${amt:,.0f}" if isinstance(amt, (int, float)) and amt > 0 else "Reg D"
        out.append({
            "person_key": _person_key(lead),
            "person_name": lead,
            "company_hint": entity,
            "signal_type": "registry_form_d",
            "strength": 30.0,
            "title": f"SEC Form D filing: {entity} ({amt_s}) — exec {lead}",
            "summary": f"Executives: {', '.join(execs[:4])}",
            "evidence_url": filing_url,
            "dedup_key": f"formd:{entity.lower()}:{lead.lower()}",
            "observed_at": ref_now.isoformat(),
        })

    for h in exa_hits or ():
        url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "").strip()
        title = _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "", 180)
        snippet = _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "", 280)
        blob = f"{title} {snippet}"
        if not re.search(r"\b(form\s+d|incorporated|incorporation|mca|delaware\s+c-corp|sec\s+filing)\b", blob, re.I):
            continue
        m_name = _NAME_LEAD_RE.search(title)
        lead = _clean(m_name.group(1) if m_name else "", 80)
        if not lead:
            continue
        out.append({
            "person_key": _person_key(lead),
            "person_name": lead,
            "company_hint": _clean(title.split("-", 1)[0], 80),
            "signal_type": "registry_form_d",
            "strength": 24.0,
            "title": f"Incorporation / registry signal: {title[:110]}",
            "summary": snippet[:220],
            "evidence_url": url,
            "dedup_key": f"regweb:{lead.lower()}:{url[:80].lower()}",
            "observed_at": ref_now.isoformat(),
        })
    return out


def parse_mca_incorporations(hits: list[Any] | None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Parse India MCA / ROC private-limited incorporation signals and director names."""
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for h in hits or ():
        url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "").strip()
        title = _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "", 180)
        snippet = _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "", 320)
        blob = f"{title} {snippet}".strip()
        cin_m = _MCA_CIN_RE.search(blob)
        corp_m = _MCA_CORP_RE.search(blob)
        if not (cin_m or corp_m or re.search(r"\b(roc|mca|ministry\s+of\s+corporate\s+affairs|director[s]?)\b", blob, re.I)):
            continue
        dir_m = re.search(r"(?i:director[s]?\s*(?:are|:|-)?\s*|founded\s+by\s+)([A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+){1,2})", blob)
        lead_m = _NAME_LEAD_RE.search(title)
        lead = _clean((dir_m.group(1) if dir_m else (lead_m.group(1) if lead_m else "")), 80)
        if not lead:
            continue
        company = _clean((corp_m.group(1) if corp_m else title.split("-", 1)[0]), 100)
        cin = cin_m.group(1) if cin_m else ""
        out.append({
            "person_key": _person_key(lead),
            "person_name": lead,
            "company_hint": company,
            "signal_type": "registry_mca",
            "strength": 26.0,
            "title": f"India MCA incorporation: {company}" + (f" ({cin})" if cin else "") + f" — {lead}",
            "summary": snippet[:220] or title[:220],
            "evidence_url": url,
            "dedup_key": f"mca:{cin or company.lower()}:{lead.lower()}",
            "observed_at": ref_now.isoformat(),
        })
    return out


def parse_patent_filings(hits: list[Any] | None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Extract deep-tech USPTO / Google Patents / IPO inventor signals."""
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for h in hits or ():
        url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "").strip()
        title = _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "", 180)
        snippet = _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "", 320)
        blob = f"{title} {snippet}".strip()
        if not _PATENT_RE.search(blob):
            continue
        inv_m = re.search(r"(?i:inventor[s]?\s*(?::|-)?\s*)([A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+){1,2})", blob)
        lead_m = _NAME_LEAD_RE.search(title)
        lead = _clean((inv_m.group(1) if inv_m else (lead_m.group(1) if lead_m else "")), 80)
        if not lead:
            continue
        out.append({
            "person_key": _person_key(lead),
            "person_name": lead,
            "company_hint": _clean(title.split("-", 1)[0], 90),
            "signal_type": "patent_filing",
            "strength": 22.0,
            "title": f"Patent signal: {title[:110]} — inventor {lead}",
            "summary": snippet[:220],
            "evidence_url": url,
            "dedup_key": f"patent:{lead.lower()}:{url[:80].lower()}",
            "observed_at": ref_now.isoformat(),
        })
    return out


def parse_cohort_launches(hits: list[Any] | None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Detect founders freshly announced in YC, Emergent Ventures, Surge, Antler, or SPC cohorts."""
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for h in hits or ():
        url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "").strip()
        title = _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "", 180)
        snippet = _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "", 320)
        blob = f"{title} {snippet}".strip()
        coh_m = _COHORT_NAME_RE.search(blob)
        if not coh_m:
            continue
        founder_m = re.search(r"(?i:founded\s+by|founder[s]?:|co-?founder)\s*([A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+){1,2})", blob)
        lead_m = _NAME_LEAD_RE.search(title)
        lead = _clean((founder_m.group(1) if founder_m else (lead_m.group(1) if lead_m else "")), 80)
        if not lead:
            continue
        cohort = coh_m.group(1).strip()
        gh_m = _GH_USER_RE.search(f"{url} {blob}")
        gh_handle = gh_m.group(1) if gh_m and gh_m.group(1).lower() not in MEGA_ORGS else ""
        out.append({
            "person_key": _person_key(lead, github_handle=gh_handle),
            "person_name": lead,
            "prior_org": cohort,
            "company_hint": _clean(title.split("-", 1)[0], 90),
            "github_handle": gh_handle,
            "signal_type": "cohort_launch",
            "strength": 26.0,
            "title": f"Cohort launch ({cohort}): {lead}",
            "summary": snippet[:220] or title[:220],
            "evidence_url": url,
            "dedup_key": f"cohort:{cohort.lower()}:{lead.lower()}",
            "observed_at": ref_now.isoformat(),
        })
    return out


# ---------------------------------------------------------------------------
# Async Network Harvesters (Fault-Isolated)
# ---------------------------------------------------------------------------

async def harvest_github_stealth(
    client: Any,
    handles: list[str] | tuple[str, ...],
    *,
    github_token: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if not handles:
        return []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "OdysseusStealthRadar/1.0"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    async def _one(h: str) -> list[dict[str, Any]]:
        clean_h = str(h or "").strip().lstrip("@")
        if not clean_h:
            return []
        try:
            r_ev, r_rp, r_org = await asyncio.gather(
                client.get(f"https://api.github.com/users/{quote_plus(clean_h)}/events/public?per_page=30", headers=headers),
                client.get(f"https://api.github.com/users/{quote_plus(clean_h)}/repos?sort=created&per_page=10", headers=headers),
                client.get(f"https://api.github.com/users/{quote_plus(clean_h)}/orgs", headers=headers),
            )
            evs = r_ev.json() if getattr(r_ev, "status_code", 500) < 400 else []
            rps = r_rp.json() if getattr(r_rp, "status_code", 500) < 400 else []
            orgs = r_org.json() if getattr(r_org, "status_code", 500) < 400 else []
            sigs = parse_github_stealth_events(clean_h, evs, rps, orgs, now=now)
            # Check co-founder clusters on top newly created repo if any
            for rp in (rps or [])[:1]:
                full = str(rp.get("full_name") or "") if isinstance(rp, dict) else ""
                if full:
                    rc = await client.get(f"https://api.github.com/repos/{full}/contributors?per_page=8", headers=headers)
                    if getattr(rc, "status_code", 500) < 400:
                        sigs.extend(detect_cofounder_clusters({full: rc.json()}))
            return sigs
        except Exception:
            return []

    groups = await asyncio.gather(*(_one(h) for h in handles[:10]))
    return [s for g in groups for s in g]


async def harvest_crt_sh(
    client: Any,
    stems: list[str] | tuple[str, ...],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if not stems:
        return []

    async def _one(stem: str) -> list[dict[str, Any]]:
        clean_s = re.sub(r"[^a-z0-9-]", "", str(stem or "").lower())
        if len(clean_s) < 3:
            return []
        try:
            r = await client.get(f"https://crt.sh/?q=%25{quote_plus(clean_s)}%25&output=json")
            if getattr(r, "status_code", 500) >= 400:
                return []
            return parse_crt_sh_certs(r.json(), stem=clean_s, now=now)
        except Exception:
            return []

    groups = await asyncio.gather(*(_one(s) for s in stems[:8]))
    return [s for g in groups for s in g]


async def harvest_stealth_careers(
    exa: Any,
    alumni_orgs: tuple[str, ...] = DEFAULT_ALUMNI_POOLS,
    *,
    thesis: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if exa is None:
        return []
    pools = alumni_orgs[:4] or DEFAULT_ALUMNI_POOLS[:4]
    org_clause = " OR ".join(f'"{o}"' for o in pools)
    queries = [
        f'("stealth" OR "building something new" OR "co-founder at stealth") ({org_clause}) {thesis}'.strip(),
        f'("left" OR "formerly at") ({org_clause}) ("founder" OR "building" OR "new company") {thesis}'.strip(),
    ]

    async def _one(q: str) -> list[Any]:
        try:
            return await asyncio.to_thread(exa.search, q, 8) or []
        except Exception:
            return []

    batches = await asyncio.gather(*(_one(q) for q in queries))
    hits = [h for b in batches for h in b]
    return parse_stealth_career_hits(hits, alumni_orgs=alumni_orgs, now=now)


async def harvest_academic_spinouts(
    client: Any,
    *,
    query: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    try:
        recs = await harvest_arxiv(client, query=query, limit=15)
        return parse_academic_spinout_signals(recs, now=now)
    except Exception:
        return []


async def harvest_registry_signals(
    exa: Any,
    *,
    query: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if exa is None:
        return []
    q = f'("Form D" OR "SEC Form D" OR "newly incorporated") ("AI" OR "robotics" OR "biotech" OR "{query}") stealth founder'.strip()
    try:
        hits = await asyncio.to_thread(exa.search, q, 6) or []
        return parse_registry_signals([], exa_hits=hits, now=now)
    except Exception:
        return []


async def harvest_mca_and_patents(
    exa: Any,
    *,
    query: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if exa is None:
        return []
    q_mca = f'("Private Limited" OR "LLP") ("incorporated" OR "directors" OR "CIN") ("robotics" OR "AI" OR "space" OR "biotech" OR "{query}") India'.strip()
    q_pat = f'("patent" OR "inventor") ("propulsion" OR "robotics" OR "LLM" OR "compiler" OR "biotech" OR "{query}") founder'.strip()
    try:
        hits_mca, hits_pat = await asyncio.gather(
            asyncio.to_thread(exa.search, q_mca, 6),
            asyncio.to_thread(exa.search, q_pat, 6),
        )
        return parse_mca_incorporations(hits_mca, now=now) + parse_patent_filings(hits_pat, now=now)
    except Exception:
        return []


async def harvest_cohort_diffs(
    exa: Any,
    *,
    query: str = "",
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if exa is None:
        return []
    q = f'("Y Combinator" OR "Emergent Ventures" OR "Sequoia Surge" OR "Peak XV Surge" OR "Antler" OR "South Park Commons") ("founder" OR "building") {query}'.strip()
    try:
        hits = await asyncio.to_thread(exa.search, q, 8) or []
        return parse_cohort_launches(hits, now=now)
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Triangulation & Scoring Engine
# ---------------------------------------------------------------------------

def score_stealth_candidate(
    signals: list[dict[str, Any]],
    *,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute cross-signal triangulation score (0-100) and lifecycle stage from raw signals."""
    if not signals:
        return {"stealth_score": 0, "stage": "noise", "signal_types": [], "multi_signal": False}

    distinct_types = sorted({str(s.get("signal_type") or "") for s in signals if s.get("signal_type")})
    base = 0.0
    for sig_type in distinct_types:
        base_w = float(SIGNAL_WEIGHTS.get(sig_type, 15))
        scale = (float(weights[sig_type]) / base_w) if (weights and sig_type in weights and base_w > 0) else 1.0
        max_for_type = max(float(s.get("strength") or base_w) * scale for s in signals if s.get("signal_type") == sig_type)
        base += max_for_type

    convergence_bonus = 0
    if len(distinct_types) == 2:
        convergence_bonus = 25
    elif len(distinct_types) >= 3:
        convergence_bonus = 45

    has_pedigree = any(bool(s.get("prior_org")) for s in signals)
    ped_bonus = 10 if has_pedigree else 0
    raw_score = int(round(min(100.0, base + convergence_bonus + ped_bonus)))

    if raw_score >= 70 or len(distinct_types) >= 3 or ("cofounder_cluster" in distinct_types and len(distinct_types) >= 2):
        stage = "stealth_launching"
    elif raw_score >= 45 or len(distinct_types) >= 2:
        stage = "pre_stealth"
    else:
        stage = "early_signal"

    return {
        "stealth_score": raw_score,
        "stage": stage,
        "signal_types": distinct_types,
        "multi_signal": len(distinct_types) >= 2,
    }


class StealthRadarEngine:
    """Evertrace.ai-class pre-stealth & stealth founder detection + cross-signal triangulation."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        founder_graph: Any = None,
        knowledge: Any = None,
        exa: Any = None,
        github_token: str = "",
        now: Callable[[], datetime] = datetime.now,
        http_client: Any = None,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._founder_graph = founder_graph
        self._kg = knowledge
        self._exa = exa
        self._github_token = (github_token or "").strip()
        self._now = now
        self._http = http_client
        with self._db._lock:
            self._db._conn.executescript(STEALTH_RADAR_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def get_signal_weights(self) -> dict[str, float]:
        """Return calibrated per-signal-type weights merged over defaults."""
        merged = {k: float(v) for k, v in SIGNAL_WEIGHTS.items()}
        try:
            saved = self._db.kv_get(self._tid, "stealth_radar", "signal_weights", {})
        except Exception:
            saved = {}
        if isinstance(saved, dict):
            for k, v in saved.items():
                if k in merged:
                    try:
                        base_v = float(SIGNAL_WEIGHTS[k])
                        merged[k] = round(max(0.75 * base_v, min(1.35 * base_v, float(v))), 2)
                    except (TypeError, ValueError):
                        continue
        return merged

    def set_signal_weights(self, overrides: dict[str, float]) -> dict[str, float]:
        """Persist bounded adaptive signal-weight overrides (`[0.75x, 1.35x]` base)."""
        cleaned: dict[str, float] = {}
        for k, v in (overrides or {}).items():
            if k not in SIGNAL_WEIGHTS:
                continue
            try:
                base_v = float(SIGNAL_WEIGHTS[k])
                cleaned[k] = round(max(0.75 * base_v, min(1.35 * base_v, float(v))), 2)
            except (TypeError, ValueError):
                continue
        if cleaned:
            self._db.kv_set(self._tid, "stealth_radar", "signal_weights", cleaned)
        return self.get_signal_weights()

    # -- Watchlist management ------------------------------------------------

    def watch_add(
        self,
        kind: str,
        target: str,
        *,
        github_handle: str = "",
        linkedin_url: str = "",
        x_handle: str = "",
        prior_org: str = "",
        domain_hint: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        k = _clean(kind, 32).lower()
        if k not in ("person", "alumni_pool", "domain_stem", "thesis"):
            raise ValueError("kind must be one of: person, alumni_pool, domain_stem, thesis")
        tgt = _clean(target, 140)
        if not tgt:
            raise ValueError("target is required.")
        ts = self._stamp()
        wid = "sw_" + secrets.token_hex(4)
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO stealth_watchlist("
                "id, tenant_id, kind, target, github_handle, linkedin_url, x_handle, prior_org, domain_hint, notes, active, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?) "
                "ON CONFLICT(tenant_id, kind, target) DO UPDATE SET "
                "github_handle=COALESCE(NULLIF(excluded.github_handle,''), stealth_watchlist.github_handle), "
                "linkedin_url=COALESCE(NULLIF(excluded.linkedin_url,''), stealth_watchlist.linkedin_url), "
                "x_handle=COALESCE(NULLIF(excluded.x_handle,''), stealth_watchlist.x_handle), "
                "prior_org=COALESCE(NULLIF(excluded.prior_org,''), stealth_watchlist.prior_org), "
                "domain_hint=COALESCE(NULLIF(excluded.domain_hint,''), stealth_watchlist.domain_hint), "
                "notes=COALESCE(NULLIF(excluded.notes,''), stealth_watchlist.notes), "
                "active=1, updated_at=excluded.updated_at",
                (
                    wid, self._tid, k, tgt, _clean(github_handle, 80).lstrip("@"),
                    _clean(linkedin_url, 200), _clean(x_handle, 60), _clean(prior_org, 80),
                    _clean(domain_hint, 120), _clean(notes, 300), ts, ts,
                ),
            )
            self._db._conn.commit()
            row = self._db._conn.execute(
                "SELECT * FROM stealth_watchlist WHERE tenant_id = ? AND kind = ? AND target = ?",
                (self._tid, k, tgt),
            ).fetchone()
        return dict(row)

    def watch_remove(self, target_or_id: str) -> bool:
        key = _clean(target_or_id, 140)
        if not key:
            return False
        with self._db._lock:
            cur = self._db._conn.execute(
                "UPDATE stealth_watchlist SET active = 0, updated_at = ? WHERE tenant_id = ? AND (id = ? OR lower(target) = lower(?))",
                (self._stamp(), self._tid, key, key),
            )
            self._db._conn.commit()
            return cur.rowcount > 0

    def watch_list(self, *, kind: str = "") -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM stealth_watchlist WHERE tenant_id = ? AND active = 1 AND kind = ? ORDER BY updated_at DESC",
                    (self._tid, kind.lower()),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stealth_watchlist WHERE tenant_id = ? AND active = 1 ORDER BY updated_at DESC",
                    (self._tid,),
                ).fetchall()
        return [dict(r) for r in rows]

    # -- Signal persistence & triangulation ----------------------------------

    def record_signal(self, signal: dict[str, Any]) -> bool:
        """Persist one stealth signal idempotently (`dedup_key` uniqueness)."""
        sig_type = str(signal.get("signal_type") or "").strip().lower()
        pname = _clean(signal.get("person_name") or "", 100)
        pkey = _clean(signal.get("person_key") or _person_key(pname, github_handle=str(signal.get("github_handle") or "")), 120)
        dedup = _clean(signal.get("dedup_key") or f"{sig_type}:{pkey}:{str(signal.get('title') or '')[:60]}", 200)
        if not sig_type or not pname:
            return False
        ts = self._stamp()
        observed = _clean(signal.get("observed_at") or ts, 40)
        with self._db._lock:
            cur = self._db._conn.execute(
                "INSERT OR IGNORE INTO stealth_signals("
                "id, tenant_id, person_key, person_name, prior_org, company_hint, domain_hint, github_handle, "
                "linkedin_url, x_handle, signal_type, strength, title, summary, evidence_url, dedup_key, observed_at, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "ss_" + secrets.token_hex(4),
                    self._tid,
                    pkey,
                    pname,
                    _clean(signal.get("prior_org") or "", 80),
                    _clean(signal.get("company_hint") or "", 100),
                    _clean(signal.get("domain_hint") or "", 120),
                    _clean(signal.get("github_handle") or "", 80).lstrip("@"),
                    _clean(signal.get("linkedin_url") or "", 200),
                    _clean(signal.get("x_handle") or "", 60),
                    sig_type,
                    float(signal.get("strength") or SIGNAL_WEIGHTS.get(sig_type, 15)),
                    _clean(signal.get("title") or "", 180),
                    _clean(signal.get("summary") or "", 300),
                    _clean(signal.get("evidence_url") or "", 240),
                    dedup,
                    observed,
                    ts,
                ),
            )
            self._db._conn.commit()
            return cur.rowcount > 0

    def triangulate(self, *, window_days: int = 90) -> list[dict[str, Any]]:
        """Group recent stealth signals by builder and compute convergence scores."""
        cutoff = (self._now() - timedelta(days=max(7, int(window_days)))).strftime("%Y-%m-%d")
        with self._db._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM stealth_signals WHERE tenant_id = ? AND substr(observed_at, 1, 10) >= ? ORDER BY observed_at DESC",
                (self._tid, cutoff),
            ).fetchall()

        by_person: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            by_person.setdefault(str(d["person_key"]), []).append(d)

        weights = self.get_signal_weights()
        ranked: list[dict[str, Any]] = []
        for pkey, sigs in by_person.items():
            scored = score_stealth_candidate(sigs, weights=weights)
            name = next(
                (s["person_name"] for s in sigs if s.get("person_name") and " " in str(s["person_name"])),
                next((s["person_name"] for s in sigs if s.get("person_name")), pkey),
            )
            prior_org = next((s["prior_org"] for s in sigs if s.get("prior_org")), "")
            company_hint = next((s["company_hint"] for s in sigs if s.get("company_hint")), "")
            domain_hint = next((s["domain_hint"] for s in sigs if s.get("domain_hint")), "")
            gh = next((s["github_handle"] for s in sigs if s.get("github_handle")), "")
            li = next((s["linkedin_url"] for s in sigs if s.get("linkedin_url")), "")
            xh = next((s["x_handle"] for s in sigs if s.get("x_handle")), "")
            ranked.append({
                "person_key": pkey,
                "person_name": name,
                "prior_org": prior_org,
                "company_hint": company_hint,
                "domain_hint": domain_hint,
                "github_handle": gh,
                "linkedin_url": li,
                "x_handle": xh,
                **scored,
                "signals": sigs[:10],
            })

        ranked.sort(key=lambda c: (-int(c["stealth_score"]), -len(c["signal_types"]), c["person_name"].lower()))
        return ranked

    async def scan(
        self,
        *,
        query: str = "",
        alumni_orgs: list[str] | tuple[str, ...] | None = None,
        notify_fn: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Run a multi-source pre-stealth scan, triangulate, capture breakouts, and alert concisely."""
        watch = await asyncio.to_thread(self.watch_list)
        gh_handles = [w["github_handle"] for w in watch if w.get("github_handle")]
        gh_handles += [w["target"].lstrip("@") for w in watch if w["kind"] == "person" and not w.get("github_handle") and " " not in w["target"]]
        gh_handles = list(dict.fromkeys(h for h in gh_handles if h))

        stems = [w["target"] for w in watch if w["kind"] == "domain_stem"]
        stems += [w["domain_hint"].split(".", 1)[0] for w in watch if w.get("domain_hint")]
        if query and len(query.strip()) >= 3 and " " not in query.strip():
            stems.append(query.strip().lower())
        stems = list(dict.fromkeys(s for s in stems if len(s) >= 3))

        pools = tuple(alumni_orgs) if alumni_orgs else tuple(w["target"] for w in watch if w["kind"] == "alumni_pool") or DEFAULT_ALUMNI_POOLS

        client = self._http or get_shared_http_client()
        tasks = [
            harvest_stealth_careers(self._exa, pools, thesis=query, now=self._now()),
            harvest_github_stealth(client, gh_handles, github_token=self._github_token, now=self._now()),
            harvest_crt_sh(client, stems, now=self._now()),
            harvest_academic_spinouts(client, query=query, now=self._now()),
            harvest_registry_signals(self._exa, query=query, now=self._now()),
            harvest_mca_and_patents(self._exa, query=query, now=self._now()),
            harvest_cohort_diffs(self._exa, query=query, now=self._now()),
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        collected: list[dict[str, Any]] = []
        for res in results:
            if isinstance(res, list):
                collected.extend(res)

        inserted = 0
        for sig in collected:
            if await asyncio.to_thread(self.record_signal, sig):
                inserted += 1

        candidates = await asyncio.to_thread(self.triangulate)
        promoted: list[dict[str, Any]] = []
        alert_lines: list[str] = []

        for cand in candidates:
            if cand["stealth_score"] < 45:
                continue
            founder_id = ""
            if cand["stealth_score"] >= 55 and self._founder_graph is not None:
                try:
                    cap = await self._founder_graph.capture_async({
                        "name": cand["person_name"],
                        "company": cand["company_hint"] or "Stealth",
                        "domain": cand["domain_hint"],
                        "github": f"https://github.com/{cand['github_handle']}" if cand["github_handle"] else "",
                        "linkedin": cand["linkedin_url"],
                        "x_handle": cand["x_handle"],
                        "prior_companies": [cand["prior_org"]] if cand["prior_org"] else [],
                        "status": "watching",
                        "channel": "stealth_radar",
                        "verdict": cand["stage"],
                        "summary": f"Stealth score {cand['stealth_score']}/100 ({', '.join(cand['signal_types'])}): {cand['signals'][0]['title']}",
                        "source_ref": f"stealth:{cand['person_key']}:{'+'.join(cand['signal_types'])}",
                    })
                    founder_id = str(cap.get("id") or "")
                except Exception:
                    pass
            if self._kg is not None and cand["stealth_score"] >= 60:
                try:
                    self._kg.assert_fact(
                        cand["person_name"], "stealth_stage",
                        f"{cand['stage']} ({cand['stealth_score']}/100: {', '.join(cand['signal_types'])})",
                        source="stealth_radar",
                    )
                except Exception:
                    pass

            should_alert = await asyncio.to_thread(self._record_alert_if_new, cand, founder_id)
            if should_alert:
                promoted.append(cand)
                prior_txt = f" (ex-{cand['prior_org']})" if cand["prior_org"] else ""
                dom_txt = f" | {cand['domain_hint']}" if cand["domain_hint"] else ""
                alert_lines.append(
                    f"- **{cand['person_name']}**{prior_txt} — score {cand['stealth_score']}/100 "
                    f"[{cand['stage']}: {', '.join(cand['signal_types'])}]{dom_txt}"
                )

        if alert_lines and notify_fn is not None:
            try:
                await notify_fn("**Pre-Stealth Founder Radar:**\n" + "\n".join(alert_lines[:5]))
            except Exception as e:
                self._journal.write("error", where="stealth_radar.notify", error=type(e).__name__)

        self._journal.write(
            "stealth_radar", action="scan", collected=len(collected), inserted=inserted,
            candidates=len(candidates), alerted=len(alert_lines),
        )
        return {
            "collected": len(collected),
            "inserted": inserted,
            "candidates": len(candidates),
            "alerted": len(alert_lines),
            "top": candidates[:10],
        }

    def _record_alert_if_new(self, cand: dict[str, Any], founder_id: str) -> bool:
        pkey = cand["person_key"]
        sigs_json = json.dumps(cand["signal_types"])
        ts = self._stamp()
        with self._db._lock:
            existing = self._db._conn.execute(
                "SELECT signal_types_json, stealth_score FROM stealth_alerts WHERE tenant_id = ? AND person_key = ?",
                (self._tid, pkey),
            ).fetchone()
            if existing is not None:
                prev_sigs = str(existing["signal_types_json"])
                prev_score = int(existing["stealth_score"] or 0)
                if prev_sigs == sigs_json and int(cand["stealth_score"]) < prev_score + 15:
                    return False
                self._db._conn.execute(
                    "UPDATE stealth_alerts SET stealth_score = ?, stage = ?, signal_types_json = ?, founder_id = ?, summary = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND person_key = ?",
                    (cand["stealth_score"], cand["stage"], sigs_json, founder_id, cand["signals"][0]["title"], ts, self._tid, pkey),
                )
            else:
                self._db._conn.execute(
                    "INSERT INTO stealth_alerts(id, tenant_id, person_key, person_name, stealth_score, stage, signal_types_json, founder_id, summary, alerted_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("sa_" + secrets.token_hex(4), self._tid, pkey, cand["person_name"], cand["stealth_score"], cand["stage"], sigs_json, founder_id, cand["signals"][0]["title"], ts, ts),
                )
            self._db._conn.commit()
            return True

    def feed(self, *, min_score: int = 0, stage: str = "", limit: int = 15) -> list[dict[str, Any]]:
        """Return ranked triangulated pre-stealth and stealth builders."""
        all_cands = self.triangulate()
        st = stage.strip().lower()
        filtered = [
            c for c in all_cands
            if c["stealth_score"] >= min_score and (not st or c["stage"] == st)
        ]
        return filtered[: max(1, min(50, int(limit or 15)))]

    async def discover_alumni_builders(
        self,
        alumni_orgs: list[str] | tuple[str, ...] | None = None,
        *,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Autonomously discover technical builders from target alumni pools and seed the stealth watchlist."""
        if self._exa is None:
            return []
        pools = tuple(alumni_orgs) if alumni_orgs else DEFAULT_ALUMNI_POOLS[:6]
        lim = max(1, min(30, int(limit or 12)))
        q = "(" + " OR ".join(f'"{o}"' for o in pools[:5]) + ') ("staff" OR "researcher" OR "engineer" OR "lead") github.com'
        try:
            hits = await asyncio.to_thread(self._exa.search, q, min(20, lim * 2)) or []
        except Exception:
            hits = []

        added: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for h in hits:
            url = str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or "").strip()
            title = _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else "") or "", 180)
            snippet = _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else "") or "", 280)
            blob = f"{url} {title} {snippet}"
            gh_m = _GH_USER_RE.search(blob)
            if not gh_m:
                continue
            gh_handle = gh_m.group(1)
            if gh_handle.lower() in MEGA_ORGS:
                continue
            m_name = _NAME_LEAD_RE.search(title)
            pname = _clean(m_name.group(1) if m_name else gh_handle, 80)
            if pname.lower() in seen_names:
                continue
            seen_names.add(pname.lower())
            prior = next((o for o in pools if o.lower() in blob.lower()), pools[0])
            li_m = _LI_USER_RE.search(blob)
            row = await asyncio.to_thread(
                self.watch_add,
                "person",
                pname,
                github_handle=gh_handle,
                linkedin_url=f"https://www.linkedin.com/in/{li_m.group(1)}" if li_m else "",
                prior_org=prior,
                notes=f"Auto-seeded from {prior} alumni pool",
            )
            added.append(row)
            if len(added) >= lim:
                break
        self._journal.write("stealth_radar", action="discover_alumni", added=len(added), pools=list(pools[:5]))
        return added

    def draft_stealth_outreach(self, person_or_key: str) -> dict[str, Any]:
        """Compute warm intro paths + generate a tailored stealth outreach brief (never sends externally)."""
        key = _clean(person_or_key, 120).lower()
        compact = re.sub(r"[\s_-]+", "", key)
        cands = self.triangulate()
        match = next(
            (
                c for c in cands
                if key == c["person_key"].lower()
                or key in c["person_name"].lower()
                or (c["github_handle"] and (key == c["github_handle"].lower() or compact == c["github_handle"].lower()))
                or (compact and compact in re.sub(r"[\s_-]+", "", c["person_name"].lower()))
            ),
            None,
        )
        if match is None:
            raise ValueError(f"Builder {person_or_key!r} not found in stealth radar feed.")

        warm_paths: list[str] = []
        if self._founder_graph is not None:
            try:
                for qterm in [match["person_name"], match.get("company_hint"), match.get("prior_org")]:
                    if not qterm:
                        continue
                    for fr in self._founder_graph.recall(str(qterm), limit=4):
                        wp = str(fr.get("warmest_path") or "").strip()
                        if wp:
                            warm_paths.append(f"{fr['canonical_name']}: {wp}")
                        elif fr.get("canonical_name") and str(fr["canonical_name"]).lower() != match["person_name"].lower():
                            warm_paths.append(f"Prior contact: {fr['canonical_name']} ({fr.get('current_company') or 'same circle'})")
            except Exception:
                pass
        if self._kg is not None:
            try:
                for qterm in [match["person_name"], match.get("prior_org")]:
                    if not qterm:
                        continue
                    for edge in self._kg.query(str(qterm), limit=5):
                        sub, pred, obj = str(edge.get("subject") or ""), str(edge.get("predicate") or ""), str(edge.get("object") or "")
                        if pred in ("introduced", "worked_at", "met", "founded"):
                            warm_paths.append(f"{sub} {pred} {obj}")
            except Exception:
                pass
        warm_paths = list(dict.fromkeys(warm_paths))[:4]
        cited = [s["title"] for s in match.get("signals") or []][:3]
        mode = "warm_intro" if warm_paths else "cold_signal"
        first_name = match["person_name"].split()[0]
        prior_ref = f" following your time at {match['prior_org']}" if match.get("prior_org") else ""
        sig_ref = cited[0] if cited else "your recent technical work"
        if warm_paths:
            subj = f"Quick intro to {match['person_name']} ({match.get('company_hint') or 'new project'})"
            body = (
                f"Hey — saw what {match['person_name']} is building{prior_ref} ({sig_ref}). "
                f"Notice you are connected via {warm_paths[0]}. Would you be open to connecting us for an early coffee?"
            )
        else:
            subj = f"Your recent work on {match.get('company_hint') or 'what comes next'}"
            body = (
                f"Hi {first_name}, came across {sig_ref}{prior_ref}. "
                f"We back technical founders early (pre-seed/seed) — would love to swap notes whenever you are up for a quick chat."
            )
        return {
            "person_name": match["person_name"],
            "stealth_score": match["stealth_score"],
            "stage": match["stage"],
            "warm_paths": warm_paths,
            "outreach_mode": mode,
            "subject": subj,
            "draft_body": body,
            "cited_signals": cited,
        }

    async def run_forever(self, notify_fn: Any = None, *, interval_s: float = 24 * 3600.0) -> None:
        sender = getattr(notify_fn, "send", notify_fn)
        await asyncio.sleep(600.0)
        while True:
            try:
                await self.scan(notify_fn=sender)
            except Exception as e:
                self._journal.write("error", where="stealth_radar.loop", error=type(e).__name__)
            await asyncio.sleep(interval_s)

    def register_into(self, registry: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        """Register pre-stealth radar tools into the v2 CapabilityRegistry."""
        tcheck = tainted_fn or (lambda _t: [])

        async def _watch(args: dict[str, Any]) -> dict[str, Any]:
            action = str(args.get("action") or "add").strip().lower()
            if action == "list":
                rows = await asyncio.to_thread(self.watch_list, kind=str(args.get("kind") or ""))
                if not rows:
                    return _ok(f"Watchlist is empty (default alumni pools active: {', '.join(DEFAULT_ALUMNI_POOLS)}).")
                lines = [
                    f"- `{r['kind']}`: **{r['target']}**"
                    + (f" (gh:@{r['github_handle']})" if r.get("github_handle") else "")
                    + (f" (ex-{r['prior_org']})" if r.get("prior_org") else "")
                    for r in rows[:25]
                ]
                return _ok("Active Stealth Watchlist:\n" + "\n".join(lines))
            if action == "remove":
                ok = await asyncio.to_thread(self.watch_remove, str(args.get("target") or ""))
                return _ok("Removed from Stealth Watchlist." if ok else "Target not found on Stealth Watchlist.")
            if action == "discover_alumni":
                pools = args.get("alumni_orgs")
                plist = [str(p).strip() for p in pools if str(p).strip()] if isinstance(pools, list) else None
                added = await self.discover_alumni_builders(plist, limit=int(args.get("limit") or 12))
                if not added:
                    return _ok("No new public GitHub builders extracted from alumni search yet.")
                lines = [f"- **{r['target']}** (`@{r['github_handle']}`, ex-{r['prior_org']})" for r in added[:12]]
                return _ok(f"Added {len(added)} alumni builder(s) to Pre-Stealth Watchlist:\n" + "\n".join(lines))
            try:
                row = await asyncio.to_thread(
                    self.watch_add,
                    str(args.get("kind") or "person"),
                    str(args.get("target") or ""),
                    github_handle=str(args.get("github_handle") or ""),
                    linkedin_url=str(args.get("linkedin_url") or ""),
                    x_handle=str(args.get("x_handle") or ""),
                    prior_org=str(args.get("prior_org") or ""),
                    domain_hint=str(args.get("domain_hint") or ""),
                    notes=str(args.get("notes") or ""),
                )
            except ValueError as e:
                return _err(str(e))
            return _ok(f"Tracking `{row['kind']}` **{row['target']}** (`{row['id']}`) on Pre-Stealth Radar.")

        async def _scan(args: dict[str, Any]) -> dict[str, Any]:
            pools = args.get("alumni_orgs")
            pools_list = [str(p).strip() for p in pools if str(p).strip()] if isinstance(pools, list) else None
            out = await self.scan(query=str(args.get("query") or ""), alumni_orgs=pools_list)
            top = out.get("top") or []
            lines = [
                f"- **{c['person_name']}**" + (f" (ex-{c['prior_org']})" if c.get("prior_org") else "")
                + f" | score={c['stealth_score']}/100 [{c['stage']}] | signals: {', '.join(c['signal_types'])}"
                + (f" | {c['domain_hint']}" if c.get("domain_hint") else "")
                for c in top[:10]
            ]
            body = "\n".join(lines) if lines else "No high-conviction pre-stealth candidates matched yet."
            return _ok(
                f"Stealth Radar scan complete: {out['collected']} raw signal(s), {out['inserted']} new, "
                f"{out['candidates']} triangulated builder(s).\n{body}"
            )

        async def _feed(args: dict[str, Any]) -> dict[str, Any]:
            items = await asyncio.to_thread(
                self.feed,
                min_score=int(args.get("min_score") or 0),
                stage=str(args.get("stage") or ""),
                limit=int(args.get("limit") or 15),
            )
            if not items:
                return _ok("No triangulated pre-stealth candidates in radar yet. Run `stealth_scan` or add targets with `stealth_watch`.")
            lines = []
            for c in items:
                head = f"- **{c['person_name']}**" + (f" (ex-{c['prior_org']})" if c.get("prior_org") else "")
                head += f" | score={c['stealth_score']}/100 [{c['stage']}] | {', '.join(c['signal_types'])}"
                ev = "; ".join(s["title"] for s in c["signals"][:3])
                lines.append(f"{head}\n  Signals: {ev}")
            return _ok("Pre-Stealth Radar Feed:\n" + "\n".join(lines))

        async def _outreach(args: dict[str, Any]) -> dict[str, Any]:
            try:
                out = await asyncio.to_thread(self.draft_stealth_outreach, str(args.get("founder") or args.get("target") or ""))
            except ValueError as e:
                return _err(str(e))
            wp = "\nWarm paths: " + "; ".join(out["warm_paths"]) if out["warm_paths"] else "\nWarm paths: none logged (cold outreach draft)"
            return _ok(
                f"Stealth Outreach ({out['outreach_mode']}) for **{out['person_name']}** [score {out['stealth_score']}/100, {out['stage']}]{wp}\n"
                f"Subject: {out['subject']}\n\n{out['draft_body']}"
            )

        registry.register(CapabilitySpec(
            name="stealth_watch",
            description="Add, list, remove, or discover (`action='discover_alumni'`) high-pedigree people, GitHub handles, domain stems, or alumni pools on the Evertrace-class Pre-Stealth Radar.",
            schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "add | list | remove | discover_alumni"},
                    "kind": {"type": "string", "description": "person | alumni_pool | domain_stem | thesis"},
                    "target": {"type": "string"},
                    "github_handle": {"type": "string"},
                    "linkedin_url": {"type": "string"},
                    "x_handle": {"type": "string"},
                    "prior_org": {"type": "string"},
                    "domain_hint": {"type": "string"},
                    "notes": {"type": "string"},
                    "alumni_orgs": {"type": "array", "items": {"type": "string"}},
                    "limit": {"type": "integer"},
                },
            },
            handler=_watch,
            risk=CHANGE,
            decide=lambda a: ASK if (str(a.get("action") or "").lower() == "discover_alumni" and tcheck(f"{a.get('alumni_orgs', '')} {a.get('target', '')}")) else ALLOW,
            describe=lambda a: f"Update Pre-Stealth Radar watchlist ({a.get('action', 'add')}: {a.get('target') or a.get('alumni_orgs', 'alumni pools')})",
        ))
        registry.register(CapabilitySpec(
            name="stealth_scan",
            description="Run an Evertrace-class multi-signal pre-stealth scan across GitHub velocity, co-founder clusters, crt.sh SSL certs, stealth career moves, arXiv spinouts, and Form D filings.",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional thesis keyword or domain stem filter"},
                    "alumni_orgs": {"type": "array", "items": {"type": "string"}, "description": "Optional org list (defaults to watchlist/top AI & deep-tech labs)"},
                },
            },
            handler=_scan,
            risk=READ,
            query=True,
            decide=lambda a: ASK if tcheck(f"{a.get('query', '')} {a.get('alumni_orgs', '')}") else ALLOW,
            describe=lambda a: f"Run external pre-stealth scan for `{a.get('query') or 'watchlist pools'}`",
        ))
        registry.register(CapabilitySpec(
            name="stealth_radar_feed",
            description="View ranked triangulated pre-stealth and stealth founders with multi-signal convergence scores and evidence timelines.",
            schema={
                "type": "object",
                "properties": {
                    "min_score": {"type": "integer"},
                    "stage": {"type": "string", "description": "early_signal | pre_stealth | stealth_launching"},
                    "limit": {"type": "integer"},
                },
            },
            handler=_feed,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="stealth_outreach_draft",
            description="Find warm intro paths and draft a tailored signal-backed outreach or warm-intro note for a pre-stealth founder (read-only draft; never sends externally).",
            schema={
                "type": "object",
                "properties": {
                    "founder": {"type": "string", "description": "Founder name, GitHub handle, or person_key"},
                },
                "required": ["founder"],
            },
            handler=_outreach,
            risk=READ,
        ))
