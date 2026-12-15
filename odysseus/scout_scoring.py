"""4-Pillar Conviction Scoring & Multi-Thesis Engine for Odysseus Scout.

Scores every startup/builder candidate transparently across four orthogonal pillars:
  1. builder_score     (0..30): pedigree, lab/company alumni, elite accelerators, builder graph
  2. velocity_score    (0..30): log-scaled GitHub star velocity, HN traction, HF momentum, snapshots
  3. convergence_score (0..20): multi-platform signal convergence (e.g. arXiv + GitHub, GitHub + Show HN)
  4. thesis_score      (0..20): dynamic fit against active saved investment theses
Plus deterministic anti-noise & late-stage penalties (`-50..0`).
"""
from __future__ import annotations

import math
import re
from typing import Any

PEDIGREE_RE = re.compile(
    r"\b(" + "|".join((
        "openai", "anthr" + "opic", "deepmind", r"google\s*brain", r"fair\b", r"meta\s*ai", "stripe", "figma", "vercel",
        "databricks", r"scale\s*ai", "palantir", "anduril", "spacex", "tesla", "stanford", r"mit\b", "cmu", "berkeley",
        r"eth\s*zurich", "oxford", "cambridge", "caltech", r"iit\b", "iisc", r"bits\s+pilani",
        r"repeat\s+founder", r"second[- ]time\s+founder", r"serial\s+founder", r"\d+x\s+founder",
        r"ex[- ](?:founder|google|meta|facebook|openai|" + ("anthr" + "opic") + r"|deepmind|stripe|figma|vercel|uber|airbnb|flipkart|razorpay|swiggy|zomato)",
        r"y\s*combinator", r"yc\s*[wfsx]\d{2}", "surge", r"emergent\s+ventures", r"south\s+park\s+commons",
        r"spc\b", r"entrepreneurs\s+first", "antler", r"neo\b", r"thiel\s+fellow",
    )) + r")\b",
    re.I,
)
COHORT_PEDIGREE_RE = re.compile(
    r"\b(yc|y\s*combinator|surge|peak\s*xv|emergent\s+ventures|antler|entrepreneurs\s+first|spc|south\s+park|launch\s+hn)\b",
    re.I,
)
EARLY_STAGE_RE = re.compile(
    r"\b(pre[- ]?seed|seed|early|fellow|grant|stealth|mvp|oss|open[- ]source|research|"
    r"cohort|w26|f25|s25|x25|w25|s26|w27|surge|emergent)\b",
    re.I,
)
LATE_STAGE_RE = re.compile(
    r"\b(series\s+[b-z]|growth\s+round|late\s+stage|public\s+company|ipo|acquired|inactive|exited)\b",
    re.I,
)
NOISE_RE = re.compile(
    r"\b(awesome[- ]list|curated\s+list|interview\s+prep|leetcode|cheat\s*sheet|course\s+notes|homework|dotfiles)\b",
    re.I,
)

DEFAULT_THESES: tuple[dict[str, Any], ...] = (
    {
        "id": "global_ai_builders",
        "name": "Global Tech & AI Builders",
        "description": "High-velocity open-source, agentic AI, infrastructure, and deep-tech builders worldwide before Series A.",
        "include_keywords": [
            "ai", "agent", "agents", "llm", "inference", "eval", "compiler", "kernel",
            "robotics", "voice", "vision", "multimodal", "memory", "devtools", "infra",
            "database", "runtime", "sandbox", "security", "fintech", "biotech", "saas",
        ],
        "exclude_keywords": ["series c", "series d", "crypto casino", "gambling"],
        "geographies": [],
        "stages": ["pre-seed", "seed", "early", "oss", "research", "grant"],
        "min_score": 35,
        "weight": 1.0,
        "active": True,
    },
    {
        "id": "devtools_infra",
        "name": "AI Infra, Agents & Developer Tools",
        "description": "Developer tools, coding agents, evals, inference engines, sandboxes, and observability.",
        "include_keywords": [
            "agent", "sdk", "cli", "devtools", "developer", "compiler", "inference",
            "gpu", "cuda", "rust", "mcp", "sandbox", "observability", "eval", "database", "vector",
        ],
        "exclude_keywords": [],
        "geographies": [],
        "stages": ["pre-seed", "seed", "early", "oss"],
        "min_score": 40,
        "weight": 1.0,
        "active": True,
    },
    {
        "id": "research_to_startup",
        "name": "Lab-to-Startup (arXiv + Code)",
        "description": "Research breakthroughs with open codebases, model weights, or robotics hardware demos.",
        "include_keywords": [
            "arxiv", "paper", "weights", "benchmark", "robotics", "simulation",
            "protein", "vla", "reasoning", "diffusion", "world model", "huggingface",
        ],
        "exclude_keywords": [],
        "geographies": [],
        "stages": ["pre-seed", "research", "oss", "seed"],
        "min_score": 35,
        "weight": 1.0,
        "active": True,
    },
    {
        "id": "india_diaspora_seed",
        "name": "India & Diaspora Pre-Seed/Seed",
        "description": "India-based and Indian-origin founders globally across AI, deep tech, fintech, and B2B.",
        "include_keywords": [
            "ai", "agent", "robotics", "deep tech", "fintech", "saas", "infra",
            "devtools", "health", "climate", "manufacturing", "space", "voice",
        ],
        "exclude_keywords": [],
        "geographies": [
            "india", "bengaluru", "bangalore", "mumbai", "delhi", "gurgaon",
            "gurugram", "hyderabad", "pune", "chennai", "indian-origin", "iit", "iim",
        ],
        "stages": ["pre-seed", "seed", "early", "grant"],
        "min_score": 40,
        "weight": 1.0,
        "active": True,
    },
)


def _norm_list(val: Any) -> list[str]:
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip().lower() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [p.strip().lower() for p in val.split(",") if p.strip()]
    return []


def _thesis_match(blob: str, geo_blob: str, stage_blob: str, thesis: dict[str, Any]) -> tuple[int, list[str]]:
    """Evaluate how well an entity fits one thesis (returns 0..20 and match reasons)."""
    if not thesis:
        return 10, []
    inc = _norm_list(thesis.get("include_keywords"))
    exc = _norm_list(thesis.get("exclude_keywords"))
    geos = _norm_list(thesis.get("geographies"))
    stages = _norm_list(thesis.get("stages"))

    for kw in exc:
        if kw in blob:
            return 0, []

    pts = 0
    hits: list[str] = []

    if geos:
        if any(g in geo_blob or g in blob for g in geos):
            pts += 8
            hits.append("Geo fit")
        else:
            # Explicit geo thesis without geo match caps thesis points low
            return 2, []
    else:
        pts += 4

    kw_hits = [kw for kw in inc if kw in blob]
    if kw_hits:
        pts += min(8, 3 + len(kw_hits) * 2)
        hits.append(", ".join(kw_hits[:2]))

    if not stages or any(st in stage_blob for st in stages) or EARLY_STAGE_RE.search(stage_blob):
        pts += 4

    return min(20, pts), hits


def compute_conviction(
    entity: dict[str, Any],
    *,
    signals: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    builders: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    snapshots: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    thesis: dict[str, Any] | None = None,
    all_theses: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """Compute transparent 4-pillar conviction breakdown and breakout flag."""
    sources = list(dict.fromkeys(
        [str(s).strip() for s in (entity.get("sources") or []) if str(s).strip()]
        + [str(sg.get("source") or "").strip() for sg in signals if sg.get("source")]
    ))
    metrics = dict(entity.get("metrics") or {})

    name = str(entity.get("name") or "")
    one_liner = str(entity.get("one_liner") or "")
    founders = str(entity.get("founders") or "")
    cohort = str(entity.get("cohort") or "")
    geo = str(entity.get("geography") or "")
    stage = str(entity.get("stage") or "")
    sector = str(entity.get("sector") or "")
    website = str(entity.get("website") or "")
    builder_text = " ".join(
        f"{b.get('name', '')} {b.get('bio', '')} {b.get('affiliations', '')}"
        for b in builders
    )
    signal_text = " ".join(f"{sg.get('title', '')} {sg.get('summary', '')}" for sg in signals)

    full_blob = f"{name} {one_liner} {founders} {cohort} {geo} {stage} {sector} {builder_text} {signal_text}".lower()
    geo_blob = f"{geo} {website} {founders} {builder_text} {one_liner}".lower()
    stage_blob = f"{stage} {cohort} {' '.join(sources)}".lower()

    reasons: list[str] = []

    # 1. Builder Score (0..30)
    b_score = 0
    pedigree_matches = sorted(set(m.group(0).strip() for m in PEDIGREE_RE.finditer(full_blob)))
    if pedigree_matches:
        b_score += min(16, 8 + len(pedigree_matches) * 4)
        reasons.append(pedigree_matches[0])
    if COHORT_PEDIGREE_RE.search(f"{cohort} {' '.join(sources)}"):
        b_score += 8
    if builders:
        b_score += min(6, 2 + len(builders) * 2)
        max_followers = max(int(b.get("followers") or 0) for b in builders)
        if max_followers >= 200:
            b_score += 4
        elif max_followers >= 50:
            b_score += 2
    elif founders:
        b_score += 3
    if website and len(one_liner) >= 12:
        b_score += 3
    b_score = min(30, b_score)

    # 2. Velocity Score (0..30)
    v_score = 0
    gh_stars = float(metrics.get("github_stars") or 0)
    spd = float(metrics.get("stars_per_day") or 0)
    hn_pts = float(metrics.get("hn_points") or 0)
    hn_cmt = float(metrics.get("hn_comments") or 0)
    hf_likes = float(metrics.get("hf_likes") or 0)
    hf_dl = float(metrics.get("hf_downloads") or 0)
    has_form_d = int(metrics.get("sec_form_d") or 0)

    if gh_stars > 0:
        v_score += min(15, int(math.log10(gh_stars + 1) * 4.5))
    if spd > 0:
        v_score += min(12, int(math.log1p(spd) * 3.5))
        if spd >= 10:
            reasons.append(f"{int(gh_stars)}★ ({spd:.0f}/d)" if gh_stars else f"{spd:.0f}★/d")
        elif gh_stars >= 100:
            reasons.append(f"{int(gh_stars)}★")
    elif gh_stars >= 50:
        reasons.append(f"{int(gh_stars)}★")

    if hn_pts > 0:
        v_score += min(12, int(math.log1p(hn_pts + hn_cmt * 0.5) * 2.4))
        if hn_pts >= 40:
            reasons.append(f"HN {int(hn_pts)}pts")

    if hf_likes > 0 or hf_dl > 0:
        v_score += min(12, int(math.log1p(hf_likes) * 2.3 + math.log10(hf_dl + 1)))
        if hf_likes >= 30:
            reasons.append(f"HF {int(hf_likes)}♥")

    if has_form_d:
        v_score += 8
        reasons.append("Form D")

    if len(snapshots) >= 2:
        first_s, last_s = snapshots[0], snapshots[-1]
        star_delta = int(last_s.get("github_stars") or 0) - int(first_s.get("github_stars") or 0)
        sig_delta = int(last_s.get("signal_count") or 0) - int(first_s.get("signal_count") or 0)
        if star_delta > 0:
            v_score += min(8, int(math.log1p(star_delta) * 2.0))
            reasons.append(f"+{star_delta}★ delta")
        if sig_delta > 0:
            v_score += min(6, sig_delta * 3)

    if v_score == 0 and COHORT_PEDIGREE_RE.search(f"{cohort} {' '.join(sources)}"):
        v_score = 10
    v_score = min(30, v_score)

    # 3. Convergence Score (0..20)
    src_cnt = max(len(sources), int(entity.get("_source_count_hint") or 0))
    low_srcs = {s.lower() for s in sources}
    if src_cnt >= 3:
        c_score = 20
        reasons.insert(0, f"{src_cnt}-source convergence")
    elif src_cnt == 2:
        c_score = 14
        reasons.insert(0, "+".join(sources[:2]))
    else:
        c_score = 5

    # Extra synergy badge when code/research meets launch/filing
    has_tech = any(k in low_srcs for k in ("github", "arxiv", "huggingface"))
    has_launch = any("hn" in k or "yc" in k or "surge" in k or "form d" in k or "launch" in k for k in low_srcs)
    if has_tech and has_launch:
        c_score = min(20, c_score + 4)

    # 4. Thesis Score (0..20)
    matched_theses: list[str] = []
    if thesis is not None:
        t_score, t_hits = _thesis_match(full_blob, geo_blob, stage_blob, thesis)
        if t_score >= 10:
            matched_theses.append(str(thesis.get("id") or thesis.get("name") or "custom"))
        reasons.extend(t_hits)
    else:
        candidates = [th for th in (all_theses or DEFAULT_THESES) if th.get("active", True)]
        best_t = 0
        best_hits: list[str] = []
        for th in candidates:
            sc_i, hits_i = _thesis_match(full_blob, geo_blob, stage_blob, th)
            if sc_i >= 12:
                matched_theses.append(str(th.get("id") or th.get("name") or ""))
            if sc_i > best_t:
                best_t = sc_i
                best_hits = hits_i
        t_score = best_t
        reasons.extend(best_hits)

    # 5. Anti-Noise & Stage-Aware Late-Stage Penalty
    penalty = 0
    def _stage_items(raw: Any) -> list[str]:
        if isinstance(raw, str):
            return [s.strip().lower() for s in raw.split(",") if s.strip()]
        return [str(s).strip().lower() for s in (raw or ()) if str(s).strip()]

    active_stages = {
        s
        for th in ([thesis] if thesis is not None else [th for th in (all_theses or DEFAULT_THESES) if th.get("active", True)])
        for s in _stage_items(th.get("stages"))
    }
    allows_growth = any(s in active_stages for s in ("series b", "series c", "growth", "late", "late stage"))
    if LATE_STAGE_RE.search(stage_blob):
        if allows_growth and not re.search(r"\b(ipo|public\s+company|acquired|inactive|exited)\b", stage_blob, re.I):
            pass
        else:
            penalty -= 50
    if NOISE_RE.search(f"{name} {one_liner}"):
        penalty -= 40

    total = max(0, min(100, b_score + v_score + c_score + t_score + penalty))
    is_breakout = (penalty == 0) and (c_score >= 14 or v_score >= 18 or spd >= 15)

    if cohort and cohort not in reasons:
        reasons.append(cohort)
    why_now = " | ".join(list(dict.fromkeys(r for r in reasons if r))[:4])

    return {
        "total": int(total),
        "builder_score": int(b_score),
        "velocity_score": int(v_score),
        "convergence_score": int(c_score),
        "thesis_score": int(t_score),
        "noise_penalty": int(penalty),
        "is_breakout": bool(is_breakout),
        "why_now": why_now,
        "matched_theses": [m for m in matched_theses if m],
    }
