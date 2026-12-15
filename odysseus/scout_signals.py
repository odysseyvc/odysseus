"""Non-LinkedIn Builder Signal Harvesters for Odysseus Scout.

Ingests pre-LinkedIn technical & launch exhaust across:
  * GitHub (fast-rising repositories + star velocity + contributor profiles + README)
  * Hacker News (Show HN / Launch HN via Algolia API)
  * Hugging Face Hub (trending models & spaces, filtering out mega-tech orgs)
  * arXiv (recent CS.AI/LG/CL/RO/CV papers linking GitHub/HF/project demos)
  * SEC EDGAR Form D (early Reg D private placement filings)
  * Exa global builder launches (X/Twitter founder launches, OSS/stealth launches)

Every parser is pure and deterministic so it can be unit-tested offline without network access.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import re
from typing import Any
from urllib.parse import quote_plus, urlsplit
import xml.etree.ElementTree as ET

MEGA_ORGS: frozenset[str] = frozenset({
    "meta-llama", "google", "google-deepmind", "google-research", "microsoft",
    "openai", "qwen", "mistralai", "nvidia", "apple", "facebook", "facebookresearch",
    "amazon", "aws", "ibm", "salesforce", "baai", "allenai", "eleutherai",
    "stabilityai", "huggingfaceh4", "huggingface", "deepseek-ai", "anthropic",
    "tencent", "alibaba", "bytedance", "baidu", "mit", "stanford", "berkeley",
})

_NOISE_REPO_RE = re.compile(
    r"(^awesome[-_]|[-_]awesome$|\bawesome\s+list\b|\btutorials?\b|\bcourse[-_ ]?notes?\b|"
    r"\bhomework\b|\bdotfiles?\b|\binterview[-_ ]?prep\b|\bleetcode\b|\bcheat[-_ ]?sheet\b|"
    r"\bmirror\b|\bcurated\s+list\b|\broadmap\b|\bstudy[-_ ]?guide\b)",
    re.I,
)
_URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+", re.I)
_GITHUB_URL_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", re.I)
_HF_URL_RE = re.compile(r"https?://(?:www\.)?huggingface\.co/(?:spaces/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)

EXA_GLOBAL_QUERIES: tuple[tuple[str, str, str], ...] = (
    (
        "X Launches",
        '("launching" OR "introducing" OR "announcing") ("seed" OR "pre-seed" OR "open source" OR "AI agent") site:x.com',
        "Find founders announcing new startups, open-source tools, or early product launches on X/Twitter.",
    ),
    (
        "Product Launches",
        "Show HN OR launching today AI developer tools agent infrastructure startup 2025 2026",
        "Find early-stage startups launching developer tools, AI agents, or infrastructure products with founder names and URLs.",
    ),
    (
        "Stealth Spinouts",
        '("left OpenAI" OR "left DeepMind" OR "left Google Brain" OR "ex-Stripe") ("founded" OR "building" OR "stealth" OR "new company")',
        "Find technical founders leaving leading AI labs or engineering orgs to start new companies.",
    ),
)

SEC_USER_AGENT = "OdysseusScout/2.0 (contact@odysseus.local)"


def _clean(val: Any, limit: int = 240) -> str:
    return " ".join(str(val or "").split())[:limit]


def _utc_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _clean_url(raw: str) -> str:
    s = str(raw or "").strip().rstrip(".,;:)")
    if not s:
        return ""
    if not s.startswith(("http://", "https://")):
        return ""
    return s[:240]


def is_noise_repo(
    name: str,
    description: str = "",
    topics: list[str] | tuple[str, ...] = (),
    *,
    is_fork: bool = False,
    owner: str = "",
) -> bool:
    """Reject forks, mega-tech orgs, awesome lists, tutorials, dotfiles, and interview prep repos."""
    if is_fork:
        return True
    own = (owner or "").strip().lower()
    if own in MEGA_ORGS:
        return True
    topic_str = " ".join(str(t) for t in (topics or ()))
    blob = f"{name} {description} {topic_str}".strip()
    if _NOISE_REPO_RE.search(blob):
        return True
    return False


# ---------------------------------------------------------------------------
# GitHub Signal Harvester
# ---------------------------------------------------------------------------

def parse_github_repos(payload: Any, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Parse GitHub `/search/repositories` JSON payload into normalized startup/builder records."""
    items = payload.get("items") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
    if not isinstance(items, list):
        return []
    ref_now = _utc_now(now)
    out: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        owner_obj = row.get("owner") if isinstance(row.get("owner"), dict) else {}
        owner_login = _clean(owner_obj.get("login") or "", 80)
        full_name = _clean(row.get("full_name") or row.get("name") or "", 120)
        repo_name = _clean(row.get("name") or full_name.rsplit("/", 1)[-1], 80)
        desc = _clean(row.get("description") or "", 260)
        topics = [str(t).strip() for t in (row.get("topics") or []) if str(t).strip()]
        if not repo_name or is_noise_repo(
            repo_name, desc, topics, is_fork=bool(row.get("fork")), owner=owner_login,
        ):
            continue

        stars = int(row.get("stargazers_count") or 0)
        forks = int(row.get("forks_count") or 0)
        created_dt = _parse_iso(str(row.get("created_at") or ""))
        age_days = max(1.0, (ref_now - created_dt).total_seconds() / 86400.0) if created_dt else 30.0
        stars_per_day = round(stars / age_days, 2)

        html_url = _clean_url(str(row.get("html_url") or ""))
        homepage = _clean_url(str(row.get("homepage") or ""))
        website = homepage or html_url
        lang = _clean(row.get("language") or "", 40)
        sector = _clean(", ".join(dict.fromkeys([*topics[:4], *([lang] if lang else [])])), 100)
        owner_url = _clean_url(str(owner_obj.get("html_url") or (f"https://github.com/{owner_login}" if owner_login else "")))
        owner_type = str(owner_obj.get("type") or "").strip()

        metrics = {
            "github_stars": stars,
            "github_forks": forks,
            "stars_per_day": stars_per_day,
            "repo_age_days": round(age_days, 1),
            "language": lang,
        }
        builders = []
        if owner_login:
            builders.append({
                "name": owner_login,
                "handle": owner_login,
                "platform": "github",
                "profile_url": owner_url,
                "bio": f"{owner_type or 'Builder'} behind {full_name}",
                "affiliations": "",
                "followers": 0,
            })

        out.append({
            "name": repo_name,
            "website": website,
            "github_url": html_url,
            "one_liner": desc or f"Open-source project {full_name} ({stars} stars)",
            "founders": owner_login,
            "sources": ["GitHub"],
            "cohort": f"GitHub ({lang})" if lang else "GitHub",
            "geography": "Global",
            "stage": "Pre-seed / OSS",
            "sector": sector or "Developer Tools / AI",
            "source_url": html_url or website,
            "metrics": metrics,
            "builders": builders,
            "signal": {
                "source": "GitHub",
                "signal_type": "repo_velocity",
                "title": f"{full_name} ({stars}★, {stars_per_day}/day)",
                "url": html_url or website,
                "summary": desc,
                "strength": stars_per_day,
                "observed_at": str(row.get("updated_at") or row.get("created_at") or ""),
            },
        })
    return out


async def harvest_github(
    client: Any,
    *,
    query: str = "",
    github_token: str = "",
    created_days: int = 90,
    limit: int = 25,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fetch fast-rising recent GitHub repositories via the GitHub Search API."""
    ref_now = _utc_now(now)
    since = (ref_now - timedelta(days=max(7, int(created_days)))).date().isoformat()
    q_clean = " ".join(str(query or "").split())
    if q_clean:
        q = f"{q_clean} stars:>15 archived:false fork:false"
    else:
        q = f"created:>{since} stars:>30 archived:false fork:false"
    url = f"https://api.github.com/search/repositories?q={quote_plus(q)}&sort=stars&order=desc&per_page={max(5, min(50, int(limit)))}"
    headers = {"Accept": "application/vnd.github+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    try:
        try:
            r = await client.get(url, headers=headers)
        except TypeError:
            r = await client.get(url)
        if getattr(r, "status_code", 500) >= 400:
            return []
        return parse_github_repos(r.json(), now=ref_now)
    except Exception:
        return []


async def fetch_github_repo_detail(
    client: Any,
    repo_url: str,
    *,
    github_token: str = "",
) -> dict[str, Any]:
    """Fetch deep repo metadata, top contributors (with user profiles), and README excerpt."""
    m = _GITHUB_URL_RE.search(str(repo_url or ""))
    if not m:
        return {}
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    headers = {"Accept": "application/vnd.github+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    async def _get_json(url: str) -> Any:
        try:
            try:
                r = await client.get(url, headers=headers)
            except TypeError:
                r = await client.get(url)
            if getattr(r, "status_code", 500) >= 400:
                return None
            return r.json()
        except Exception:
            return None

    repo_data, contrib_data, readme_data = await asyncio.gather(
        _get_json(f"https://api.github.com/repos/{owner}/{repo}"),
        _get_json(f"https://api.github.com/repos/{owner}/{repo}/contributors?per_page=5"),
        _get_json(f"https://api.github.com/repos/{owner}/{repo}/readme"),
    )

    detail: dict[str, Any] = {"full_name": f"{owner}/{repo}", "builders": [], "readme": ""}
    if isinstance(repo_data, dict):
        detail["stars"] = int(repo_data.get("stargazers_count") or 0)
        detail["forks"] = int(repo_data.get("forks_count") or 0)
        detail["description"] = _clean(repo_data.get("description") or "", 300)
        detail["homepage"] = _clean_url(str(repo_data.get("homepage") or ""))
        detail["topics"] = [str(t) for t in (repo_data.get("topics") or [])[:8]]
        detail["language"] = _clean(repo_data.get("language") or "", 40)

    if isinstance(readme_data, dict) and readme_data.get("content"):
        try:
            raw_md = base64.b64decode(str(readme_data["content"])).decode("utf-8", errors="replace")
            plain = re.sub(r"[#*`>\[\]()]+", " ", raw_md)
            detail["readme"] = " ".join(plain.split())[:1500]
        except Exception:
            pass

    logins: list[str] = []
    if isinstance(contrib_data, list):
        for c in contrib_data[:4]:
            if isinstance(c, dict) and c.get("login") and not str(c["login"]).endswith("[bot]"):
                logins.append(str(c["login"]))

    if logins:
        profiles = await asyncio.gather(*(_get_json(f"https://api.github.com/users/{lg}") for lg in logins[:3]))
        for lg, prof in zip(logins[:3], profiles):
            if isinstance(prof, dict):
                detail["builders"].append({
                    "name": _clean(prof.get("name") or lg, 80),
                    "handle": lg,
                    "platform": "github",
                    "profile_url": _clean_url(str(prof.get("html_url") or f"https://github.com/{lg}")),
                    "bio": _clean(prof.get("bio") or "", 220),
                    "affiliations": _clean(prof.get("company") or prof.get("location") or "", 120),
                    "location": _clean(prof.get("location") or "", 80),
                    "x_handle": _clean(prof.get("twitter_username") or "", 40),
                    "blog": _clean_url(str(prof.get("blog") or "")),
                    "followers": int(prof.get("followers") or 0),
                })
            else:
                detail["builders"].append({
                    "name": lg,
                    "handle": lg,
                    "platform": "github",
                    "profile_url": f"https://github.com/{lg}",
                    "bio": "",
                    "affiliations": "",
                    "followers": 0,
                })
    return detail


# ---------------------------------------------------------------------------
# Hacker News (Show HN / Launch HN) Harvester
# ---------------------------------------------------------------------------

_HN_PREFIX_RE = re.compile(r"^(?:show|launch|ask)\s+hn\s*[:\-–]\s*", re.I)


def parse_hn_hits(payload: Any, *, min_points: int = 10) -> list[dict[str, Any]]:
    """Parse Algolia HN search API payload into normalized startup candidates."""
    hits = payload.get("hits") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
    if not isinstance(hits, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for h in hits:
        if not isinstance(h, dict):
            continue
        raw_title = _clean(h.get("title") or "", 180)
        if not raw_title:
            continue
        points = int(h.get("points") or 0)
        comments = int(h.get("num_comments") or 0)
        if points < min_points:
            continue
        stripped = _HN_PREFIX_RE.sub("", raw_title).strip()
        # Extract product name before separator if descriptive suffix exists
        parts = re.split(r"\s+(?:[–—\-:|])\s+", stripped, maxsplit=1)
        name = _clean(parts[0] if parts and 2 <= len(parts[0]) <= 55 else stripped[:55], 80)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())

        obj_id = _clean(h.get("objectID") or "", 32)
        hn_url = f"https://news.ycombinator.com/item?id={obj_id}" if obj_id else ""
        ext_url = _clean_url(str(h.get("url") or ""))
        website = ext_url or hn_url
        github_url = ext_url if "github.com/" in ext_url.lower() else ""
        author = _clean(h.get("author") or "", 60)
        story_text = _clean(re.sub(r"<[^>]+>", " ", str(h.get("story_text") or "")), 220)
        blurb = _clean(parts[1] if len(parts) > 1 else (story_text or stripped), 240)
        is_launch = "launch hn" in raw_title.lower()

        builders = []
        if author:
            builders.append({
                "name": author,
                "handle": author,
                "platform": "hn",
                "profile_url": f"https://news.ycombinator.com/user?id={author}",
                "bio": f"Posted '{raw_title[:100]}'",
                "affiliations": "YC" if is_launch else "",
                "followers": 0,
            })

        out.append({
            "name": name,
            "website": website,
            "github_url": github_url,
            "hn_url": hn_url,
            "one_liner": blurb,
            "founders": author,
            "sources": ["Show HN"] if not is_launch else ["Launch HN", "YC"],
            "cohort": "Launch HN" if is_launch else "Show HN",
            "geography": "Global",
            "stage": "Pre-seed / Seed",
            "sector": blurb[:80],
            "source_url": hn_url or website,
            "metrics": {"hn_points": points, "hn_comments": comments},
            "builders": builders,
            "signal": {
                "source": "Launch HN" if is_launch else "Show HN",
                "signal_type": "community_launch",
                "title": f"{raw_title} ({points} pts, {comments} comments)",
                "url": hn_url or website,
                "summary": blurb,
                "strength": float(points + comments),
                "observed_at": str(h.get("created_at") or ""),
            },
        })
    return out


async def harvest_hn(
    client: Any,
    *,
    query: str = "",
    limit: int = 30,
    min_points: int = 10,
) -> list[dict[str, Any]]:
    """Fetch Show HN and Launch HN posts from the Algolia HN Search API."""
    q_clean = " ".join(str(query or "").split())
    urls = [
        f"https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&hitsPerPage={max(5, min(50, int(limit)))}"
        + (f"&query={quote_plus(q_clean)}" if q_clean else ""),
    ]
    if not q_clean:
        urls.append(
            f"https://hn.algolia.com/api/v1/search_by_date?tags=story&query={quote_plus('Launch HN')}&hitsPerPage=15"
        )

    async def _one(url: str) -> list[dict[str, Any]]:
        try:
            r = await client.get(url)
            if getattr(r, "status_code", 500) >= 400:
                return []
            return parse_hn_hits(r.json(), min_points=min_points)
        except Exception:
            return []

    batches = await asyncio.gather(*(_one(u) for u in urls))
    return [item for grp in batches for item in grp]


# ---------------------------------------------------------------------------
# Hugging Face Hub Harvester
# ---------------------------------------------------------------------------

def parse_hf_items(items: Any, *, kind: str = "model") -> list[dict[str, Any]]:
    """Parse Hugging Face `/api/models` or `/api/spaces` JSON list into builder startup candidates."""
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in items:
        if not isinstance(row, dict):
            continue
        rid = _clean(row.get("id") or row.get("modelId") or "", 140)
        if not rid or "/" not in rid:
            continue
        org, repo_slug = rid.split("/", 1)
        if org.lower() in MEGA_ORGS:
            continue
        likes = int(row.get("likes") or 0)
        downloads = int(row.get("downloads") or 0)
        trending = float(row.get("trendingScore") or 0.0)
        if likes < 10 and trending < 5:
            continue
        key = org.lower()
        if key in seen:
            continue
        seen.add(key)

        prefix = "spaces/" if kind == "space" else ""
        hf_url = f"https://huggingface.co/{prefix}{rid}"
        tags = [str(t) for t in (row.get("tags") or []) if not str(t).startswith(("license:", "arxiv:", "region:"))][:5]
        pipeline = _clean(row.get("pipeline_tag") or row.get("sdk") or "", 40)
        sector = _clean(", ".join(dict.fromkeys([*([pipeline] if pipeline else []), *tags[:3]])), 100) or "AI Models"
        blurb = f"Trending HuggingFace {kind}: {rid} ({likes} likes" + (f", {downloads} downloads)" if downloads else ")")

        out.append({
            "name": org,
            "website": hf_url,
            "hf_url": hf_url,
            "one_liner": blurb,
            "founders": org,
            "sources": ["HuggingFace"],
            "cohort": f"HuggingFace {kind.title()}",
            "geography": "Global",
            "stage": "Pre-seed / Research",
            "sector": sector,
            "source_url": hf_url,
            "metrics": {"hf_likes": likes, "hf_downloads": downloads, "hf_trending": trending},
            "builders": [{
                "name": org,
                "handle": org,
                "platform": "huggingface",
                "profile_url": f"https://huggingface.co/{org}",
                "bio": blurb,
                "affiliations": "",
                "followers": likes,
            }],
            "signal": {
                "source": "HuggingFace",
                "signal_type": f"hf_{kind}",
                "title": f"{rid} ({likes} likes)",
                "url": hf_url,
                "summary": blurb,
                "strength": float(trending or likes),
                "observed_at": str(row.get("lastModified") or row.get("createdAt") or ""),
            },
        })
    return out


async def harvest_huggingface(
    client: Any,
    *,
    query: str = "",
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Fetch trending Hugging Face models and spaces (excluding mega-tech labs)."""
    q_clean = " ".join(str(query or "").split())
    lim = max(5, min(40, int(limit)))
    q_param = f"&search={quote_plus(q_clean)}" if q_clean else ""
    endpoints = [
        ("model", f"https://huggingface.co/api/models?sort=trendingScore&direction=-1&limit={lim}{q_param}"),
        ("space", f"https://huggingface.co/api/spaces?sort=trendingScore&direction=-1&limit={lim}{q_param}"),
    ]

    async def _one(kind: str, url: str) -> list[dict[str, Any]]:
        try:
            r = await client.get(url)
            if getattr(r, "status_code", 500) >= 400:
                return []
            return parse_hf_items(r.json(), kind=kind)
        except Exception:
            return []

    groups = await asyncio.gather(*(_one(k, u) for k, u in endpoints))
    return [item for grp in groups for item in grp]


# ---------------------------------------------------------------------------
# arXiv Commercialization Harvester
# ---------------------------------------------------------------------------

def parse_arxiv_atom(xml_text: str) -> list[dict[str, Any]]:
    """Parse arXiv Atom XML feed and keep papers linking external code/project sites."""
    if not xml_text or "<entry" not in xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    out: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", ns):
        title = _clean(entry.findtext("atom:title", default="", namespaces=ns), 180)
        summary = _clean(entry.findtext("atom:summary", default="", namespaces=ns), 800)
        comment = _clean(entry.findtext("arxiv:comment", default="", namespaces=ns), 240)
        arxiv_url = _clean_url(entry.findtext("atom:id", default="", namespaces=ns))
        published = _clean(entry.findtext("atom:published", default="", namespaces=ns), 40)
        authors = [
            _clean(a.findtext("atom:name", default="", namespaces=ns), 80)
            for a in entry.findall("atom:author", ns)
        ]
        authors = [a for a in authors if a]

        blob = f"{comment} {summary}"
        urls = [_clean_url(u) for u in _URL_RE.findall(blob)]
        github_url = next((u for u in urls if "github.com/" in u.lower()), "")
        hf_url = next((u for u in urls if "huggingface.co/" in u.lower()), "")
        project_url = next(
            (u for u in urls if u and "arxiv.org" not in u.lower() and u not in (github_url, hf_url)),
            "",
        )
        # Only surface papers with commercialization/code artifacts (GitHub, HF, or project site)
        if not (github_url or hf_url or project_url):
            continue

        repo_match = _GITHUB_URL_RE.search(github_url) if github_url else None
        name = repo_match.group(2) if repo_match else _clean(title.split(":", 1)[0], 70)
        if not name:
            continue

        cats = [
            str(c.attrib.get("term") or "")
            for c in entry.findall("atom:category", ns)
            if c.attrib.get("term")
        ][:3]
        builders = [
            {
                "name": a,
                "handle": a.lower().replace(" ", "-"),
                "platform": "arxiv",
                "profile_url": arxiv_url,
                "bio": f"Author on '{title[:90]}'",
                "affiliations": "",
                "followers": 0,
            }
            for a in authors[:4]
        ]

        out.append({
            "name": name,
            "website": project_url or github_url or hf_url or arxiv_url,
            "github_url": github_url,
            "hf_url": hf_url,
            "arxiv_url": arxiv_url,
            "one_liner": _clean(f"{title} — {summary}", 260),
            "founders": ", ".join(authors[:3]),
            "sources": ["arXiv"],
            "cohort": "arXiv Research",
            "geography": "Global",
            "stage": "Pre-seed / Research",
            "sector": _clean(", ".join(cats) or "AI Research", 100),
            "source_url": arxiv_url or github_url,
            "metrics": {"arxiv_authors": len(authors), "has_code": int(bool(github_url))},
            "builders": builders,
            "signal": {
                "source": "arXiv",
                "signal_type": "paper_with_code",
                "title": title[:140],
                "url": arxiv_url or github_url,
                "summary": _clean(comment or summary, 220),
                "strength": 10.0 if github_url else 5.0,
                "observed_at": published,
            },
        })
    return out


async def harvest_arxiv(
    client: Any,
    *,
    query: str = "",
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Fetch recent AI/ML/robotics arXiv papers and extract code/project artifacts."""
    q_clean = " ".join(str(query or "").split())
    if q_clean:
        search_query = f"all:{q_clean} AND (cat:cs.AI OR cat:cs.LG OR cat:cs.CL OR cat:cs.RO OR cat:cs.CV)"
    else:
        search_query = "cat:cs.AI OR cat:cs.LG OR cat:cs.CL OR cat:cs.RO OR cat:cs.CV"
    url = (
        f"https://export.arxiv.org/api/query?search_query={quote_plus(search_query)}"
        f"&sortBy=submittedDate&sortOrder=descending&max_results={max(5, min(50, int(limit)))}"
    )
    try:
        r = await client.get(url)
        if getattr(r, "status_code", 500) >= 400:
            return []
        return parse_arxiv_atom(getattr(r, "text", "") or "")
    except Exception:
        return []


# ---------------------------------------------------------------------------
# SEC EDGAR Form D Harvester
# ---------------------------------------------------------------------------

def parse_form_d_xml(xml_text: str) -> dict[str, Any]:
    """Parse SEC EDGAR Form D primary_doc.xml safely for offering size, amount sold, first sale, and executives."""
    import xml.etree.ElementTree as ET

    if not xml_text or "<" not in xml_text:
        return {}
    try:
        root = ET.fromstring(xml_text[:500_000])
    except ET.ParseError:
        return {}

    def _find_text(tag_name: str) -> str:
        for elem in root.iter():
            local = elem.tag.rsplit("}", 1)[-1]
            if local == tag_name and elem.text:
                return _clean(elem.text, 80)
        return ""

    def _float_or_none(raw: str) -> float | None:
        if not raw:
            return None
        try:
            return float(raw.replace(",", ""))
        except ValueError:
            return None

    persons: list[str] = []
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "relatedPersonInfo":
            first = last = ""
            for child in elem.iter():
                cl = child.tag.rsplit("}", 1)[-1]
                if cl == "firstName" and child.text:
                    first = child.text.strip()
                elif cl == "lastName" and child.text:
                    last = child.text.strip()
            full = _clean(f"{first} {last}".strip(), 60)
            if full and full not in persons:
                persons.append(full)

    return {
        "total_offering_amount": _float_or_none(_find_text("totalOfferingAmount")),
        "total_amount_sold": _float_or_none(_find_text("totalAmountSold")),
        "total_remaining": _float_or_none(_find_text("totalRemaining")),
        "date_of_first_sale": _find_text("value") if _find_text("dateOfFirstSale") == "" else _find_text("dateOfFirstSale"),
        "related_persons": persons[:10],
    }


def parse_sec_hits(payload: Any) -> list[dict[str, Any]]:
    """Parse SEC EDGAR EFTS Form D search JSON response into early financing signals."""
    hits = ((payload.get("hits") or {}).get("hits") or []) if isinstance(payload, dict) else []
    if not isinstance(hits, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        src = hit.get("_source") if isinstance(hit.get("_source"), dict) else hit
        names = src.get("display_names") or []
        raw_name = names[0] if isinstance(names, list) and names else (src.get("entity") or src.get("companyName") or "")
        # Strip trailing "(CIK 000...)"
        name = _clean(re.sub(r"\s*\(CIK\s+\d+\)\s*$", "", str(raw_name), flags=re.I), 100)
        if not name:
            continue
        # Skip obvious investment funds / LPs / SPVs unless operating tech name
        if re.search(r"\b(fund\s+[ivx0-9]+|partners\s+lp|ventures\s+lp|feeder|spv|capital\s+lp)\b", name, re.I):
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())

        ciks = src.get("ciks") or []
        cik = _clean(ciks[0] if isinstance(ciks, list) and ciks else (src.get("cik") or ""), 20)
        locs = src.get("biz_locations") or src.get("inc_states") or []
        geo = _clean(locs[0] if isinstance(locs, list) and locs else "United States", 100)
        file_date = _clean(src.get("file_date") or "", 24)
        adsh = str(src.get("adsh") or hit.get("_id") or "").split(":")[0]
        adsh_clean = adsh.replace("-", "")
        sec_url = (
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{adsh_clean}/"
            if cik.isdigit() and adsh_clean else
            f"https://www.sec.gov/edgar/browse/?CIK={cik}" if cik else "https://www.sec.gov/edgar/searchedgar/companysearch"
        )
        blurb = f"SEC Form D private placement filing ({file_date or 'recent'}) in {geo}"

        out.append({
            "name": name,
            "website": "",
            "sec_cik": cik,
            "one_liner": blurb,
            "founders": "",
            "sources": ["SEC Form D"],
            "cohort": f"Form D {file_date[:7]}" if file_date else "SEC Form D",
            "geography": geo or "United States",
            "stage": "Pre-seed / Seed",
            "sector": "Tech / Private Filing",
            "source_url": sec_url,
            "metrics": {"sec_form_d": 1},
            "builders": [],
            "signal": {
                "source": "SEC Form D",
                "signal_type": "regulatory_filing",
                "title": f"Form D filed {file_date} ({name})",
                "url": sec_url,
                "summary": blurb,
                "strength": 12.0,
                "observed_at": file_date,
            },
        })
    return out


async def harvest_sec_form_d(
    client: Any,
    *,
    query: str = "",
    days: int = 30,
    limit: int = 25,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent Form D filings from SEC EDGAR EFTS."""
    ref_now = _utc_now(now)
    start_dt = (ref_now - timedelta(days=max(1, int(days)))).date().isoformat()
    end_dt = ref_now.date().isoformat()
    q_clean = " ".join(str(query or "").split())
    url = (
        f"https://efts.sec.gov/LATEST/search-index?forms=D&dateRange=custom"
        f"&startdt={start_dt}&enddt={end_dt}"
        + (f"&q={quote_plus(q_clean)}" if q_clean else "")
    )
    try:
        try:
            r = await client.get(url, headers={"User-Agent": SEC_USER_AGENT})
        except TypeError:
            r = await client.get(url)
        if getattr(r, "status_code", 500) >= 400:
            return []
        return parse_sec_hits(r.json())[:limit]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Exa Global Builder / X / Launch Harvester
# ---------------------------------------------------------------------------

def parse_exa_launch_results(source_name: str, results: Any) -> list[dict[str, Any]]:
    """Convert Exa search results into normalized startup/founder launch records."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in results or ():
        url = _clean_url(getattr(r, "url", "") or (r.get("url") if isinstance(r, dict) else "") or "")
        title = _clean(getattr(r, "title", "") or (r.get("title") if isinstance(r, dict) else "") or "", 140)
        highlights = getattr(r, "highlights", None) or (r.get("highlights") if isinstance(r, dict) else None) or []
        blurb = _clean(" ".join(str(h) for h in highlights) if highlights else title, 260)
        author = _clean(getattr(r, "author", "") or (r.get("author") if isinstance(r, dict) else "") or "", 80)
        published = _clean(getattr(r, "published_date", "") or (r.get("published_date") if isinstance(r, dict) else "") or "", 40)
        if not title or len(title) < 3:
            continue

        # Derive clean name from title or URL host
        candidate = _clean(re.split(r"\s*[|:\-—]\s*", title)[0], 70)
        if url and ("x.com/" in url.lower() or "twitter.com/" in url.lower()):
            handle = urlsplit(url).path.strip("/").split("/")[0]
            if handle and len(candidate) > 45:
                candidate = handle
        if not candidate or candidate.lower() in seen:
            continue
        seen.add(candidate.lower())

        x_handle = ""
        if "x.com/" in url.lower() or "twitter.com/" in url.lower():
            x_handle = urlsplit(url).path.strip("/").split("/")[0].lstrip("@")

        github_url = url if "github.com/" in url.lower() else ""
        builders = []
        if x_handle or author:
            handle = x_handle or author
            builders.append({
                "name": author or handle,
                "handle": handle,
                "platform": "x" if x_handle else "web",
                "profile_url": f"https://x.com/{x_handle}" if x_handle else url,
                "bio": blurb[:180],
                "affiliations": "",
                "followers": 0,
            })

        out.append({
            "name": candidate,
            "website": url,
            "github_url": github_url,
            "x_handle": x_handle,
            "one_liner": blurb,
            "founders": author or x_handle,
            "sources": [source_name],
            "cohort": source_name,
            "geography": "Global",
            "stage": "Pre-seed / Seed",
            "sector": blurb[:80],
            "source_url": url,
            "metrics": {"exa_signal": 1},
            "builders": builders,
            "signal": {
                "source": source_name,
                "signal_type": "web_launch",
                "title": title[:140],
                "url": url,
                "summary": blurb[:220],
                "strength": 8.0,
                "observed_at": published,
            },
        })
    return out


def _run_exa_search(exa: Any, query: str, *, num_results: int, objective: str) -> Any:
    """Call Exa search following `.agents/skills/build-with-exa/SKILL.md` (highlights=True, objective)."""
    try:
        return exa.search(
            query,
            type="auto",
            num_results=num_results,
            contents={"highlights": True},
            objective=objective,
        )
    except TypeError:
        return exa.search(
            query,
            num_results=num_results,
            contents={"highlights": True},
            objective=objective,
        )


async def harvest_exa_global(
    exa: Any,
    *,
    query: str = "",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Harvest global founder/product launch signals via Exa."""
    if exa is None:
        return []
    loop = asyncio.get_running_loop()
    q_clean = " ".join(str(query or "").split())

    if q_clean:
        queries = [(
            "Exa Discovery",
            f"{q_clean} startup OR open source OR launching OR seed",
            f"Find startups, technical builders, and products matching: {q_clean}. Prefer official product pages, GitHub repos, or founder launch announcements.",
        )]
    else:
        queries = list(EXA_GLOBAL_QUERIES)

    async def _one(src: str, q: str, obj: str) -> list[dict[str, Any]]:
        try:
            resp = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: _run_exa_search(exa, q, num_results=limit, objective=obj)),
                20.0,
            )
            return parse_exa_launch_results(src, getattr(resp, "results", None) or [])
        except Exception:
            return []

    groups = await asyncio.gather(*(_one(s, q, o) for s, q, o in queries))
    return [item for grp in groups for item in grp]


# ---------------------------------------------------------------------------
# Live Multi-Source Fan-Out Search
# ---------------------------------------------------------------------------

async def search_live_signals(
    query: str,
    client: Any,
    *,
    exa: Any = None,
    github_token: str = "",
    sources: tuple[str, ...] = (),
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fan out a natural-language query concurrently across live non-LinkedIn builder signals."""
    active = {s.strip().lower() for s in (sources or ()) if s.strip()}
    if not active:
        active = {"github", "hn", "huggingface", "arxiv", "exa"}

    jobs: list[tuple[str, Any]] = []
    if "github" in active:
        jobs.append(("github", harvest_github(client, query=query, github_token=github_token, limit=12, now=now)))
    if "hn" in active:
        jobs.append(("hn", harvest_hn(client, query=query, limit=15, min_points=5)))
    if "huggingface" in active or "hf" in active:
        jobs.append(("huggingface", harvest_huggingface(client, query=query, limit=12)))
    if "arxiv" in active:
        jobs.append(("arxiv", harvest_arxiv(client, query=query, limit=12)))
    if "sec" in active or "sec_form_d" in active:
        jobs.append(("sec_form_d", harvest_sec_form_d(client, query=query, limit=12, now=now)))
    if "exa" in active and exa is not None:
        jobs.append(("exa", harvest_exa_global(exa, query=query, limit=8)))

    if not jobs:
        return [], {}

    results = await asyncio.gather(*(coro for _lbl, coro in jobs), return_exceptions=True)
    items: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for (lbl, _coro), res in zip(jobs, results):
        if isinstance(res, list):
            counts[lbl] = len(res)
            items.extend(res)
        else:
            counts[lbl] = 0
    return items, counts
