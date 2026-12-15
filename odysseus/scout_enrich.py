"""Deep Enrichment, Warm-Intro Pathfinding, Market Maps, and Attio Dossier Push for Odysseus Scout."""
from __future__ import annotations

import asyncio
import html
import json
import re
from typing import Any
from urllib.parse import quote

from .kernel.db import hash_embed
from .scout_scoring import compute_conviction
from .scout_signals import _run_exa_search, fetch_github_repo_detail

_SEGMENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AI Agents & Orchestration", re.compile(r"\b(agent|agents|agentic|orchestrat|workflow|copilot|autonomous|browser\s*use|mcp)\b", re.I)),
    ("DevTools & Infrastructure", re.compile(r"\b(devtools|developer|sdk|cli|compiler|kernel|runtime|sandbox|database|vector|eval|observability|infra|api)\b", re.I)),
    ("Models, Weights & Research", re.compile(r"\b(llm|model|weights|arxiv|huggingface|inference|diffusion|reasoning|vla|benchmark|fine-?tun)\b", re.I)),
    ("Robotics & Physical AI", re.compile(r"\b(robotics|robot|drone|hardware|sensor|autonomous\s+vehicle|manufacturing|warehouse|physical|bioreactor)\b", re.I)),
    ("Fintech & Commerce", re.compile(r"\b(fintech|payments|treasury|banking|billing|ledger|credit|insurance|commerce|checkout)\b", re.I)),
    ("Security & Privacy", re.compile(r"\b(security|auth|identity|zero[- ]trust|firewall|compliance|encrypt|privacy|vulnerability)\b", re.I)),
    ("Vertical AI & B2B SaaS", re.compile(r"\b(health|bio|legal|climate|energy|erp|saas|enterprise|voice|support|sales|hr)\b", re.I)),
)


def _clean(val: Any, limit: int = 240) -> str:
    return " ".join(str(val or "").split())[:limit]


def find_warm_paths(
    knowledge: Any,
    *,
    name: str = "",
    domain: str = "",
    founders: str = "",
    affiliations: str = "",
) -> list[dict[str, str]]:
    """Query Odysseus's KnowledgeGraph (Gmail/Calendar PeopleGraph + personal memory) for warm intro paths."""
    if knowledge is None or not hasattr(knowledge, "query"):
        return []

    terms: list[tuple[str, str]] = []
    if name.strip():
        terms.append(("company", name.strip()))
    dom_root = domain.strip().lower().split(".")[0] if domain.strip() else ""
    if dom_root and len(dom_root) >= 3:
        terms.append(("domain", dom_root))
    for person in re.split(r"[,;/]", founders or ""):
        p = person.strip()
        if len(p) >= 3:
            terms.append(("founder", p))
    for aff in re.split(r"[,;/]", affiliations or ""):
        a = aff.strip().lstrip("@")
        if len(a) >= 3:
            terms.append(("affiliation", a))

    paths: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for match_on, term in terms[:8]:
        try:
            hits = knowledge.query(term, limit=6)
        except Exception:
            continue
        for h in hits or ():
            if not isinstance(h, dict):
                continue
            subj = _clean(h.get("subject") or h.get("text") or "", 80)
            pred = _clean(h.get("predicate") or h.get("kind") or "connected_to", 48)
            obj = _clean(h.get("object") or "", 120)
            if not subj:
                continue
            key = (subj.lower(), pred.lower(), obj.lower())
            if key in seen:
                continue
            seen.add(key)
            paths.append({
                "contact": subj,
                "relation": pred.replace("_", " "),
                "target": obj,
                "match_on": f"{match_on}: {term}",
                "source": _clean(h.get("source") or "knowledge_graph", 40),
            })
            if len(paths) >= 10:
                return paths
    return paths


async def find_warm_paths_with_attio(
    knowledge: Any,
    attio: Any,
    *,
    name: str = "",
    domain: str = "",
    founders: str = "",
    affiliations: str = "",
) -> list[dict[str, str]]:
    """Combine KnowledgeGraph paths with Attio CRM connection strength & colleague ownership records."""
    paths = find_warm_paths(knowledge, name=name, domain=domain, founders=founders, affiliations=affiliations)
    if attio is None or not hasattr(attio, "_call"):
        return paths
    from .attio_layout import parse

    seen = {(p["contact"].lower(), p["relation"].lower(), p["target"].lower()) for p in paths}
    queries = [q for q in (domain.strip() or name.strip(), *(p.strip() for p in re.split(r"[,;/]", founders or "") if len(p.strip()) >= 3)) if q]
    for idx, q in enumerate(queries[:4]):
        obj = "companies" if idx == 0 else "people"
        try:
            raw = await attio._call(attio._b.call("search-records", {"object": obj, "query": q, "limit": 3}))
            parsed = raw if isinstance(raw, dict) else parse(str(raw or ""))
            for hit in (parsed.get("results") or parsed.get("records") or ()):
                if not isinstance(hit, dict):
                    continue
                attrs = hit.get("attributes") if isinstance(hit.get("attributes"), dict) else hit
                strength = _clean(attrs.get("strongest_connection_strength") or attrs.get("connection_strength") or "", 40)
                owner_user = _clean(attrs.get("strongest_connection_user") or attrs.get("owner") or "", 60)
                label = _clean(attrs.get("name") or q, 80)
                if strength or owner_user:
                    contact = owner_user or "Firm Attio network"
                    rel = f"Attio {strength or 'connection'} to"
                    key = (contact.lower(), rel.lower(), label.lower())
                    if key not in seen:
                        seen.add(key)
                        paths.insert(0, {
                            "contact": contact,
                            "relation": rel,
                            "target": label,
                            "match_on": f"attio:{obj}",
                            "source": "attio",
                        })
        except Exception:
            continue
    return paths[:12]


def _deterministic_dossier(
    startup: dict[str, Any],
    conviction: dict[str, Any],
    builders: list[dict[str, Any]],
    warm_paths: list[dict[str, str]],
    readme: str = "",
) -> str:
    lines = [
        f"{startup.get('name', 'Startup')} — Conviction {conviction['total']}/100 "
        f"(Builder {conviction['builder_score']}/30, Velocity {conviction['velocity_score']}/30, "
        f"Convergence {conviction['convergence_score']}/20, Thesis {conviction['thesis_score']}/20).",
    ]
    if startup.get("one_liner"):
        lines.append(f"What they build: {startup['one_liner']}")
    if builders:
        b_str = ", ".join(
            f"{b.get('name') or b.get('handle')} ({b.get('platform')}{' @ ' + b['affiliations'] if b.get('affiliations') else ''})"
            for b in builders[:4]
        )
        lines.append(f"Builders: {b_str}")
    if conviction.get("why_now"):
        lines.append(f"Signals: {conviction['why_now']}")
    if warm_paths:
        wp = "; ".join(f"{p['contact']} ({p['relation']} {p['target']})" for p in warm_paths[:3])
        lines.append(f"Warm paths: {wp}")
    if readme:
        lines.append(f"Technical context: {readme[:360]}")
    return "\n".join(lines)


async def enrich_startup(
    engine: Any,
    name_or_id: str,
    *,
    deep_web: bool = True,
) -> dict[str, Any] | None:
    """Enrich a startup candidate from GitHub, HuggingFace, Exa web search, and KnowledgeGraph warm paths."""
    detail = engine.get_startup_detail(name_or_id)
    if detail is None:
        return None

    sid = detail["id"]
    metrics = dict(detail.get("metrics") or {})
    sources = list(detail.get("sources") or [])
    builders = list(detail.get("builders") or [])
    signals = list(detail.get("signals") or [])
    snapshots = list(detail.get("snapshots") or [])
    readme_excerpt = ""

    github_url = detail.get("github_url") or ""
    if not github_url and "github.com/" in str(detail.get("website") or "").lower():
        github_url = detail["website"]

    client = await engine._http()

    # 1. Deep GitHub repo + contributor + README enrichment
    if github_url:
        gh_det = await fetch_github_repo_detail(client, github_url, github_token=getattr(engine, "_github_token", ""))
        if gh_det:
            if gh_det.get("stars"):
                metrics["github_stars"] = max(int(metrics.get("github_stars") or 0), int(gh_det["stars"]))
            if gh_det.get("forks"):
                metrics["github_forks"] = max(int(metrics.get("github_forks") or 0), int(gh_det["forks"]))
            if gh_det.get("homepage") and (not detail.get("website") or "github.com/" in detail["website"].lower()):
                detail["website"] = gh_det["homepage"]
            if gh_det.get("description") and len(gh_det["description"]) > len(detail.get("one_liner") or ""):
                detail["one_liner"] = gh_det["description"]
            if gh_det.get("readme"):
                readme_excerpt = gh_det["readme"]
                metrics["readme_excerpt"] = readme_excerpt[:600]
            if gh_det.get("builders"):
                builders.extend(gh_det["builders"])

    # 2. HuggingFace repo enrichment
    hf_url = detail.get("hf_url") or ""
    if hf_url and "huggingface.co/" in hf_url.lower():
        try:
            slug = hf_url.split("huggingface.co/", 1)[1].strip("/")
            api_path = f"https://huggingface.co/api/{slug}" if slug.startswith("spaces/") else f"https://huggingface.co/api/models/{quote(slug, safe='/')}"
            resp = await client.get(api_path)
            if getattr(resp, "status_code", 500) < 400:
                hf_data = resp.json()
                if isinstance(hf_data, dict):
                    metrics["hf_likes"] = max(int(metrics.get("hf_likes") or 0), int(hf_data.get("likes") or 0))
                    metrics["hf_downloads"] = max(int(metrics.get("hf_downloads") or 0), int(hf_data.get("downloads") or 0))
        except Exception:
            pass

    # 3. Deep Exa web enrichment (following build-with-exa skill: highlights=True + objective)
    exa_notes: list[str] = []
    if deep_web and getattr(engine, "_exa", None) is not None:
        loop = asyncio.get_running_loop()
        q_name = detail["name"]
        dom = detail.get("domain") or ""
        q = f'"{q_name}" {dom} founders product launch funding'.strip()
        obj = (
            f"Verify founders, product description, customer traction, and early funding status for {q_name}. "
            "Prefer official site, founder posts, or primary launch coverage."
        )
        try:
            resp = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: _run_exa_search(engine._exa, q, num_results=4, objective=obj)),
                20.0,
            )
            for r in (getattr(resp, "results", None) or []):
                r_url = _clean(getattr(r, "url", "") or (r.get("url") if isinstance(r, dict) else "") or "", 240)
                r_title = _clean(getattr(r, "title", "") or (r.get("title") if isinstance(r, dict) else "") or "", 140)
                hl = getattr(r, "highlights", None) or (r.get("highlights") if isinstance(r, dict) else None) or []
                snippet = _clean(" ".join(str(x) for x in hl) if hl else r_title, 260)
                if snippet:
                    exa_notes.append(f"{r_title}: {snippet}")
                if r_url:
                    signals.append({
                        "source": "Exa Enrich",
                        "signal_type": "web_enrichment",
                        "title": r_title or q_name,
                        "url": r_url,
                        "summary": snippet[:220],
                        "strength": 5.0,
                    })
        except Exception:
            pass

    # 4. Warm intro pathfinding via KnowledgeGraph + Attio CRM
    affs = ", ".join(b.get("affiliations") or "" for b in builders if b.get("affiliations"))
    founders_str = detail.get("founders") or ", ".join(b.get("name") or b.get("handle") or "" for b in builders[:3])
    warm_paths = await find_warm_paths_with_attio(
        getattr(engine, "_knowledge", None),
        getattr(engine, "_attio", None),
        name=detail["name"],
        domain=detail.get("domain") or "",
        founders=founders_str,
        affiliations=affs,
    )

    # 5. Persist newly discovered builders & enrichment signals before rescoring
    engine._upsert_builders_and_signals(sid, builders=builders, signals=signals)
    refreshed = engine.get_startup_detail(sid) or detail
    refreshed["metrics"] = metrics
    if github_url and not refreshed.get("github_url"):
        refreshed["github_url"] = github_url
    if founders_str and not refreshed.get("founders"):
        refreshed["founders"] = _clean(founders_str, 160)

    theses = engine.list_theses()
    conviction = compute_conviction(
        refreshed,
        signals=refreshed.get("signals") or signals,
        builders=refreshed.get("builders") or builders,
        snapshots=refreshed.get("snapshots") or snapshots,
        all_theses=theses,
    )

    summary = _deterministic_dossier(
        refreshed,
        conviction,
        refreshed.get("builders") or builders,
        warm_paths,
        readme=readme_excerpt,
    )
    if exa_notes:
        summary += "\nWeb evidence: " + " | ".join(exa_notes[:2])[:420]

    second_call = getattr(engine, "_second_call", None)
    if second_call is not None and (exa_notes or readme_excerpt):
        try:
            prompt_txt = (
                f"Startup: {refreshed['name']} ({refreshed.get('website', '')})\n"
                f"One-liner: {refreshed.get('one_liner', '')}\n"
                f"Founders/Builders: {founders_str}\n"
                f"Metrics: {json.dumps(metrics)}\n"
                f"README: {readme_excerpt[:700]}\n"
                f"Web notes: {' | '.join(exa_notes[:3])[:700]}\n"
                f"Warm paths: {json.dumps(warm_paths[:3])}"
            )
            ai_sum, _usage = await asyncio.wait_for(
                second_call(
                    "claude-sonnet-5-5",
                    "Write a crisp 4-line VC investor intelligence dossier: what they build, builder edge, traction/velocity, and key diligence question. Plain text only.",
                    prompt_txt,
                    400,
                ),
                12.0,
            )
            if ai_sum and len(ai_sum.strip()) > 30:
                summary = ai_sum.strip()[:1200]
        except Exception:
            pass

    ts = engine._local_now().replace(microsecond=0).isoformat()
    fts_blob = " ".join([
        refreshed["name"], refreshed.get("one_liner", ""), refreshed.get("founders", ""),
        refreshed.get("sector", ""), refreshed.get("cohort", ""), " ".join(sources), summary,
    ])
    emb = json.dumps(hash_embed(fts_blob))
    with engine._db._lock:
        engine._db._conn.execute(
            "UPDATE sourcing_startups SET website=?, one_liner=?, founders=?, github_url=?, metrics_json=?, "
            "score=?, builder_score=?, velocity_score=?, convergence_score=?, score_breakdown_json=?, "
            "why_now=?, conviction_summary=?, warm_paths_json=?, matched_theses_json=?, enriched_at=?, "
            "embedding_json=?, updated_at=? WHERE id=? AND tenant_id=?",
            (
                refreshed.get("website", ""),
                _clean(refreshed.get("one_liner", ""), 260),
                _clean(refreshed.get("founders", ""), 160),
                github_url,
                json.dumps(metrics),
                conviction["total"],
                conviction["builder_score"],
                conviction["velocity_score"],
                conviction["convergence_score"],
                json.dumps(conviction),
                conviction["why_now"] or refreshed.get("why_now", ""),
                summary[:1500],
                json.dumps(warm_paths),
                json.dumps(conviction["matched_theses"]),
                ts,
                emb,
                ts,
                sid,
                engine._tid,
            ),
        )
        engine._sync_fts_row(sid, refreshed["name"], refreshed.get("one_liner", ""), refreshed.get("founders", ""), refreshed.get("sector", ""), summary)
        engine._db._conn.commit()

    return engine.get_startup_detail(sid)


def _segment_for(item: dict[str, Any]) -> str:
    blob = f"{item.get('sector', '')} {item.get('one_liner', '')} {item.get('name', '')}"
    for label, pat in _SEGMENT_RULES:
        if pat.search(blob):
            return label
    return "Other Early Tech"


def build_market_map(
    startups: list[dict[str, Any]],
    *,
    query: str = "",
    thesis_name: str = "",
) -> dict[str, Any]:
    """Cluster sourced startups into sub-segments and produce JSON + XSS-safe interactive HTML."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for s in startups or ():
        seg = _segment_for(s)
        groups.setdefault(seg, []).append(s)

    segments: list[dict[str, Any]] = []
    for seg_name, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        ranked = sorted(items, key=lambda x: (-int(x.get("score") or 0), str(x.get("name") or "")))
        avg = round(sum(int(x.get("score") or 0) for x in ranked) / max(1, len(ranked)), 1)
        breakouts = sum(1 for x in ranked if (x.get("score_breakdown") or {}).get("is_breakout"))
        segments.append({
            "name": seg_name,
            "count": len(ranked),
            "avg_score": avg,
            "breakouts": breakouts,
            "startups": [
                {
                    "id": x.get("id", ""),
                    "name": x.get("name", ""),
                    "score": int(x.get("score") or 0),
                    "sources": list(x.get("sources") or []),
                    "one_liner": _clean(x.get("one_liner") or "", 140),
                    "website": x.get("website") or x.get("source_url") or "",
                    "why_now": x.get("why_now") or "",
                }
                for x in ranked
            ],
        })

    title = html.escape(f"Odysseus Scout Market Map{': ' + query if query else ''}{' (' + thesis_name + ')' if thesis_name else ''}")
    cards_html: list[str] = []
    for seg in segments:
        items_html = []
        for st in seg["startups"][:10]:
            nm = html.escape(str(st["name"]))
            ol = html.escape(str(st["one_liner"]))
            srcs = html.escape(", ".join(st["sources"]))
            sc = int(st["score"])
            url = str(st["website"] or "")
            safe_url = html.escape(url) if url.startswith(("http://", "https://")) else ""
            link_tag = f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer">{nm}</a>' if safe_url else nm
            items_html.append(
                f'<div class="node"><div class="node-top"><strong>{link_tag}</strong>'
                f'<span class="badge">{sc}</span></div>'
                f'<div class="meta">{srcs}</div>'
                f'<div class="desc">{ol}</div></div>'
            )
        cards_html.append(
            f'<section class="seg"><h3>{html.escape(seg["name"])} '
            f'<span class="cnt">{seg["count"]} · avg {seg["avg_score"]}</span></h3>'
            f'<div class="nodes">{"".join(items_html)}</div></section>'
        )

    doc_html = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{title}</title>"
        "<style>"
        "body{margin:0;padding:18px;background:#0b0e14;color:#e6edf7;font:14px/1.45 system-ui,-apple-system,sans-serif;}"
        "h2{margin:0 0 14px 0;font-size:18px;color:#93c5fd;}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px;}"
        ".seg{background:#131924;border:1px solid #243044;border-radius:12px;padding:13px;}"
        ".seg h3{margin:0 0 10px 0;font-size:14px;display:flex;justify-content:space-between;align-items:center;color:#e2e8f0;}"
        ".cnt{font-size:12px;color:#8b9bb4;font-weight:500;}"
        ".nodes{display:flex;flex-direction:column;gap:8px;}"
        ".node{background:#0f141e;border:1px solid #1e293b;border-radius:9px;padding:9px;}"
        ".node-top{display:flex;justify-content:space-between;align-items:center;gap:8px;}"
        ".node a{color:#93c5fd;text-decoration:none;} .node a:hover{text-decoration:underline;}"
        ".badge{background:#1e3a8a;color:#dbeafe;border-radius:999px;padding:2px 8px;font-size:11px;font-weight:700;}"
        ".meta{font-size:11px;color:#60a5fa;margin:2px 0 4px 0;}"
        ".desc{font-size:12px;color:#94a3b8;}"
        "</style></head><body>"
        f"<h2>{title}</h2>"
        f"<div class='grid'>{''.join(cards_html) or '<p>No startups matched this market map.</p>'}</div>"
        "</body></html>"
    )
    return {
        "query": query,
        "thesis": thesis_name,
        "total": len(startups or ()),
        "segments": segments,
        "html": doc_html,
    }


def _similar(a: str, b: str) -> bool:
    """Fuzzy company/person name equality normalizing case, URLs, and corporate suffixes."""
    from .attio_intake import _norm
    def _strip(s: str) -> str:
        s = _norm(s)
        s = re.sub(r"[,.'\"()]|\b(inc|llc|ltd|limited|corp|corporation|co|gmbh|pvt|labs)\b", " ", s)
        return re.sub(r"\s+", " ", s).strip()
    na, nb = _strip(a), _strip(b)
    return bool(na and nb and na == nb)


async def push_startup_to_attio(engine: Any, attio: Any, name_or_id: str) -> dict[str, Any]:
    """Create or link a company record in Attio and attach a rich Odysseus Scout dossier note."""
    if attio is None:
        return {"ok": False, "error": "Attio is not connected."}
    detail = engine.get_startup_detail(name_or_id)
    if detail is None:
        return {"ok": False, "error": f"Startup `{name_or_id}` not found in Odysseus Scout."}

    from .attio_intake import _find_id, _norm, _texts
    from .attio_layout import parse

    def _parse_attio_out(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        txt = str(raw or "").strip()
        if txt.startswith("{"):
            try:
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
        return parse(txt)

    name = detail["name"]
    domain = detail.get("domain") or ""
    q = domain or name

    existing_id: str | None = None
    try:
        found = _parse_attio_out(await attio._call(attio._b.call("search-records", {"object": "companies", "query": q, "limit": 5})))
        want_n = _norm(name)
        want_d = domain.strip().lower()
        for hit in found.get("results") or found.get("records") or []:
            if not isinstance(hit, dict):
                continue
            texts = _texts(hit.get("attributes") or hit)
            if (want_n and any(_similar(name, t) for t in texts if t)) or (want_d and any(want_d in str(t).lower() for t in texts)):
                existing_id = str(hit.get("record_id") or _find_id(hit) or "")
                if existing_id:
                    break
    except Exception as e:
        return {"ok": False, "error": f"Attio search failed: {e}"}

    created = False
    rid = existing_id
    if not rid:
        values: dict[str, Any] = {"name": name}
        if domain and "." in domain:
            values["domains"] = [domain]
        if detail.get("one_liner"):
            values["description"] = detail["one_liner"][:500]
        try:
            out = await attio._call(attio._b.call("create-record", {"object": "companies", "values": values}))
            rid = _find_id(_parse_attio_out(out))
            created = True
        except Exception as e:
            return {"ok": False, "error": f"Attio create-record failed: {e}"}

    if rid:
        note_lines = [
            f"Conviction Score: {detail['score']}/100 ({detail.get('why_now', '')})",
            f"Builder {detail.get('builder_score', 0)}/30 | Velocity {detail.get('velocity_score', 0)}/30 | Convergence {detail.get('convergence_score', 0)}/20",
            f"Sources: {', '.join(detail.get('sources') or [])}",
            f"Website: {detail.get('website') or detail.get('source_url') or 'n/a'}",
        ]
        for key, label in (("github_url", "GitHub"), ("hn_url", "HN"), ("hf_url", "HuggingFace"), ("arxiv_url", "arXiv")):
            if detail.get(key):
                note_lines.append(f"{label}: {detail[key]}")
        if detail.get("founders"):
            note_lines.append(f"Founders/Builders: {detail['founders']}")
        if detail.get("conviction_summary"):
            note_lines.append("")
            note_lines.append(detail["conviction_summary"][:1200])
        if detail.get("warm_paths"):
            note_lines.append("")
            note_lines.append("Warm intro paths:")
            for wp in detail["warm_paths"][:5]:
                note_lines.append(f"- {wp.get('contact', '')} ({wp.get('relation', '')} {wp.get('target', '')})")
        try:
            await attio._call(attio._b.call("create-note", {
                "parent_object": "companies",
                "parent_record_id": rid,
                "title": f"Odysseus Scout Dossier — {name}",
                "content": "\n".join(note_lines)[:4000],
            }))
        except Exception:
            pass

    if detail.get("founders") and rid:
        for f_raw in re.split(r"[,;/]", str(detail["founders"]))[:4]:
            fname = _clean(f_raw, 60)
            if len(fname) < 3 or "@" in fname:
                continue
            try:
                p_found = _parse_attio_out(await attio._call(attio._b.call("search-records", {"object": "people", "query": fname, "limit": 3})))
                p_exists = any(_similar(fname, t) for h in (p_found.get("results") or p_found.get("records") or [])
                               if isinstance(h, dict) for t in _texts(h.get("attributes") or h))
                if not p_exists:
                    await attio._call(attio._b.call("create-record", {"object": "people", "values": {"name": fname}}))
            except Exception:
                pass

    updated = engine.mark_status(detail["id"], "attio", note=f"Attio record {rid or 'linked'}")
    return {"ok": True, "created": created, "record_id": rid or "", "startup": updated or detail}
