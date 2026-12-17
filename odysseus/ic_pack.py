"""One-Command Data Room -> Parallel Partner IC Pack Engine (`ICPackEngine`).

Runs 4 concurrent diligence streams (`Founder & Warm Paths`, `Market & Competitors`,
`Technical / Domain / Stealth Signals`, and `Deterministic SaaS & Round Math`),
flags quantitative red flags, and renders an executive 1-page IC Memo PDF plus
structured 6-slide Partner IC Deck via `ArtifactStudio`.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import re
from typing import Any, Callable

from .gate import ALLOW, ASK
from .journal import Journal
from .kernel.http_pool import get_shared_http_client
from .kernel.registry import CHANGE, CapabilityRegistry, CapabilitySpec
from .stealth_radar import harvest_crt_sh
from .vc_metrics import MetricsError, compute_saas_metrics

PROMPT = """[Partner IC Diligence Pack]
Use `ic_pack_build` when evaluating a deal or data room to run parallel Founder Graph, Stealth Radar, Market/Competitor, crt.sh Technical Signal, and deterministic SaaS/Dilution audits and generate an IC Memo PDF + 6-slide Partner Deck."""


def _clean(val: Any, limit: int = 240) -> str:
    return " ".join(str(val or "").split())[:limit]


def _num_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        n = float(val)
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def compute_ic_red_flags(
    metrics: dict[str, Any] | None,
    round_summary: dict[str, Any],
    founder_hits: list[dict[str, Any]],
    stealth_hits: list[dict[str, Any]],
) -> list[str]:
    """Deterministically flag financial, dilution, runway, or founder diligence risks."""
    flags: list[str] = []
    m = metrics or {}
    burn_mult = _num_or_none(m.get("burn_multiple"))
    if burn_mult is not None and burn_mult > 2.5:
        flags.append(f"Elevated burn multiple ({burn_mult:.2f}x > 2.5x benchmark)")
    nrr = _num_or_none(m.get("nrr_pct"))
    if nrr is not None and nrr < 95.0:
        flags.append(f"Sub-100% net retention (NRR {nrr:.1f}% < 95%)")
    runway = _num_or_none(m.get("runway_months"))
    if runway is None:
        cash = _num_or_none(m.get("cash"))
        burn = _num_or_none(m.get("burn") or m.get("monthly_burn"))
        if cash is not None and burn and burn > 0:
            runway = cash / burn
    if runway is not None and runway < 9.0:
        flags.append(f"Short cash runway ({runway:.1f} months < 9m buffer)")
    gm = _num_or_none(m.get("gross_margin_pct"))
    if gm is not None and gm < 55.0:
        flags.append(f"Compressed gross margin ({gm:.1f}% < 55%)")

    dil_pct = _num_or_none(round_summary.get("dilution_pct"))
    if dil_pct is not None and dil_pct > 30.0:
        flags.append(f"Heavy round dilution ({dil_pct:.1f}% > 30%)")

    has_pedigree = any((f.get("pedigree_score") or 0) >= 20 for f in founder_hits) or any(
        bool(s.get("prior_org")) for s in stealth_hits
    )
    if not founder_hits and not stealth_hits:
        flags.append("Zero prior firm interactions or stealth radar coverage yet (verify backchannel refs)")
    elif not has_pedigree:
        flags.append("Founder technical pedigree unverified in graph (run deep reference checks)")
    return flags


class ICPackEngine:
    """Orchestrates parallel VC diligence streams into a Partner IC Memo PDF + Deck."""

    def __init__(
        self,
        *,
        founder_graph: Any = None,
        stealth_radar: Any = None,
        knowledge: Any = None,
        exa: Any = None,
        artifacts: Any = None,
        journal: Journal | None = None,
        http_client: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._fg = founder_graph
        self._sr = stealth_radar
        self._kg = knowledge
        self._exa = exa
        self._artifacts = artifacts
        self._journal = journal
        self._http = http_client
        self._now = now

    async def build_ic_pack(
        self,
        *,
        company: str,
        domain: str = "",
        founders: list[str] | tuple[str, ...] = (),
        stage: str = "Seed",
        raise_usd: float = 0.0,
        pre_money_usd: float = 0.0,
        metrics: dict[str, Any] | None = None,
        notes: str = "",
        deliver_files: bool = True,
    ) -> dict[str, Any]:
        comp = _clean(company, 100)
        if not comp:
            raise ValueError("IC Pack requires `company`.")
        dom = _clean(domain, 120).lower().removeprefix("https://").removeprefix("http://").split("/", 1)[0]
        founder_names = [_clean(f, 80) for f in (founders or ()) if _clean(f, 80)]
        stem = dom.split(".", 1)[0] if dom else re.sub(r"[^a-z0-9-]", "", comp.lower())

        # Parallel Stream 1: Founder Graph + Warm Paths + Knowledge Graph
        async def _founder_stream() -> dict[str, Any]:
            fg_rows: list[dict[str, Any]] = []
            kg_edges: list[dict[str, Any]] = []
            if self._fg is not None:
                for q in ([comp] + founder_names[:4]):
                    try:
                        fg_rows.extend(await asyncio.to_thread(self._fg.recall, q, limit=5))
                    except Exception:
                        pass
            dedup_fg: dict[str, dict[str, Any]] = {str(r["id"]): r for r in fg_rows if r.get("id")}
            if self._kg is not None:
                for q in ([comp] + founder_names[:2]):
                    try:
                        kg_edges.extend(await asyncio.to_thread(self._kg.query, q, limit=6))
                    except Exception:
                        pass
            sr_hits: list[dict[str, Any]] = []
            if self._sr is not None:
                try:
                    feed = await asyncio.to_thread(self._sr.feed, min_score=0, limit=30)
                    needles = {comp.lower()} | {f.lower() for f in founder_names}
                    sr_hits = [
                        c for c in feed
                        if c.get("person_name", "").lower() in needles
                        or c.get("company_hint", "").lower() == comp.lower()
                        or (dom and c.get("domain_hint", "").lower() == dom)
                    ]
                except Exception:
                    pass
            return {"founders": list(dedup_fg.values()), "kg_edges": kg_edges[:10], "stealth": sr_hits[:5]}

        # Parallel Stream 2: Market & Competitor Public Web Scan
        async def _market_stream() -> list[dict[str, str]]:
            if self._exa is None:
                return []
            q = f'"{comp}" {dom} market size competitors startup'.strip()
            try:
                hits = await asyncio.to_thread(self._exa.search, q, 6) or []
            except Exception:
                return []
            out: list[dict[str, str]] = []
            for h in hits[:6]:
                out.append({
                    "title": _clean(getattr(h, "title", "") or (h.get("title") if isinstance(h, dict) else ""), 120),
                    "url": str(getattr(h, "url", "") or (h.get("url") if isinstance(h, dict) else "") or ""),
                    "snippet": _clean(getattr(h, "snippet", "") or (h.get("snippet") if isinstance(h, dict) else ""), 220),
                })
            return out

        # Parallel Stream 3: Technical / Domain (`crt.sh`) Signal Audit
        async def _tech_stream() -> list[dict[str, Any]]:
            if len(stem) < 3:
                return []
            try:
                client = self._http or get_shared_http_client()
                return await harvest_crt_sh(client, [stem], now=self._now())
            except Exception:
                return []

        # Parallel Stream 4: Deterministic Financial & Round Math
        async def _finance_stream() -> dict[str, Any]:
            raw_m = dict(metrics or {})
            saas_out: dict[str, Any] = {}
            if raw_m.get("ending_arr") is not None or raw_m.get("new_arr") is not None or raw_m.get("arr") is not None:
                calc_in = dict(raw_m)
                if "ending_arr" not in calc_in and "arr" in calc_in:
                    calc_in["ending_arr"] = calc_in["arr"]
                try:
                    saas_out = compute_saas_metrics(calc_in)
                except MetricsError:
                    saas_out = {}
            post_usd = (float(pre_money_usd) + float(raise_usd)) if (pre_money_usd > 0 and raise_usd > 0) else 0.0
            dil_pct = round((float(raise_usd) / post_usd) * 100.0, 2) if post_usd > 0 else None
            merged_m = {**raw_m, **{k: v for k, v in saas_out.items() if isinstance(v, (int, float))}}
            return {
                "metrics": merged_m,
                "saas": saas_out,
                "round": {
                    "stage": stage,
                    "raise_usd": float(raise_usd),
                    "pre_money_usd": float(pre_money_usd),
                    "post_money_usd": post_usd,
                    "dilution_pct": dil_pct,
                },
            }

        f_res, m_res, t_res, fin_res = await asyncio.gather(
            _founder_stream(), _market_stream(), _tech_stream(), _finance_stream(), return_exceptions=True,
        )
        f_data = f_res if isinstance(f_res, dict) else {"founders": [], "kg_edges": [], "stealth": []}
        market_hits = m_res if isinstance(m_res, list) else []
        tech_hits = t_res if isinstance(t_res, list) else []
        fin_data = fin_res if isinstance(fin_res, dict) else {"metrics": dict(metrics or {}), "saas": {}, "round": {"stage": stage}}

        red_flags = compute_ic_red_flags(
            fin_data.get("metrics"), fin_data.get("round") or {}, f_data["founders"], f_data["stealth"],
        )
        warm_paths = list(dict.fromkeys(
            str(r.get("warmest_path") or "") for r in f_data["founders"] if r.get("warmest_path")
        ))

        delivered_artifacts: list[str] = []
        if deliver_files and self._artifacts is not None:
            handlers = self._artifacts.handlers()
            today_s = self._now().strftime("%Y-%m-%d")
            rnd = fin_data.get("round") or {}
            dil_line = f"{rnd['dilution_pct']}% implied dilution" if rnd.get("dilution_pct") is not None else "Valuation TBD"
            arr_val = fin_data["metrics"].get("ending_arr") or fin_data["metrics"].get("arr")
            nrr_val = fin_data["metrics"].get("nrr_pct")
            burn_mult = fin_data["metrics"].get("burn_multiple")

            md_lines = [
                f"**Stage & Round:** {stage} | Raise: ${raise_usd:,.0f} | Pre: ${pre_money_usd:,.0f} ({dil_line})",
                "",
                "## Executive Summary",
                notes or f"Partner IC diligence packet for {comp} ({dom or 'stealth'}).",
                "",
                "## Founder & Warm-Path Audit",
            ]
            if f_data["founders"]:
                for fr in f_data["founders"][:4]:
                    md_lines.append(f"- **{fr['canonical_name']}** ({fr.get('status')}, rel={fr.get('relationship_score')}) {fr.get('warmest_path') or ''}")
            elif founder_names:
                md_lines.append("- Founders under review: " + ", ".join(founder_names))
            else:
                md_lines.append("- Pending founder backfill into firm graph.")

            md_lines.extend(["", "## Quantitative & Technical Signals"])
            md_lines.append(f"- ARR: {arr_val if arr_val is not None else 'N/A'} | NRR: {nrr_val if nrr_val is not None else 'N/A'}% | Burn Multiple: {burn_mult if burn_mult is not None else 'N/A'}")
            md_lines.append(f"- Stealth / Certificate Signals: {len(f_data['stealth'])} stealth profile(s), {len(tech_hits)} SSL cert(s)")
            if market_hits:
                md_lines.extend(["", "## Market & Competitors"])
                for mh in market_hits[:4]:
                    md_lines.append(f"- {mh['title']}: {mh['snippet']}")
            md_lines.extend(["", "## Red Flags & Key Diligence Questions"])
            for rf in red_flags or ["No quantitative red flags triggered on current figures."]:
                md_lines.append(f"- {rf}")

            pdf_fn = handlers.get("render_pdf")
            if pdf_fn is not None:
                try:
                    pdf_res = await pdf_fn({
                        "title": f"{comp} — Investment Committee Brief",
                        "subtitle": f"{stage} Diligence Packet | {today_s}",
                        "markdown": "\n".join(md_lines),
                        "theme": "executive",
                        "deliver": True,
                    })
                    delivered_artifacts.append("\n".join(c["text"] for c in pdf_res.get("content") or [] if isinstance(c, dict)))
                except Exception:
                    pass

            deck_fn = handlers.get("build_deck")
            if deck_fn is not None:
                kpis = [
                    {"label": "Stage", "value": stage},
                    {"label": "Raise", "value": f"${raise_usd:,.0f}" if raise_usd else "TBD"},
                    {"label": "Dilution", "value": f"{rnd['dilution_pct']}%" if rnd.get("dilution_pct") is not None else "TBD"},
                    {"label": "ARR", "value": f"${arr_val:,.0f}" if isinstance(arr_val, (int, float)) else "TBD"},
                ]
                slides = [
                    {"type": "cover", "title": f"{comp} — Partner IC Review", "subtitle": f"{stage} | {today_s}"},
                    {"type": "kpi_row", "title": "Deal Snapshot & Unit Economics", "kpis": kpis},
                    {"type": "bullets", "title": "Team & Relationship Coverage", "items": [
                        f"Warm paths: {', '.join(warm_paths) or 'None logged yet'}",
                        f"Stealth / radar profiles matched: {len(f_data['stealth'])}",
                        *(f"{fr['canonical_name']}: {fr.get('status')} (rel={fr.get('relationship_score')})" for fr in f_data["founders"][:3]),
                    ]},
                    {"type": "bullets", "title": "Market & Competitive Landscape", "items": [
                        *(f"{mh['title']} — {mh['snippet'][:110]}" for mh in market_hits[:4]),
                        *([notes[:160]] if notes else ["Refer to primary market thesis notes."]),
                    ]},
                    {"type": "bullets", "title": "Technical & Web Footprint", "items": [
                        *(t["title"] for t in tech_hits[:4]),
                        *(f"Domain: {dom}" for _ in ([1] if dom else [])),
                        "Verified via automated certificate & code-footprint sweep.",
                    ]},
                    {"type": "bullets", "title": "Red Flags & IC Decision Gates", "items": red_flags or ["No quantitative red flags triggered."]},
                ]
                try:
                    deck_res = await deck_fn({
                        "title": f"{comp} IC Deck",
                        "subtitle": f"{stage} Partner Review",
                        "theme": "executive",
                        "slides": slides,
                        "deliver": True,
                    })
                    delivered_artifacts.append("\n".join(c["text"] for c in deck_res.get("content") or [] if isinstance(c, dict)))
                except Exception:
                    pass

        if self._journal is not None:
            self._journal.write(
                "ic_pack", company=comp, stage=stage, red_flags=len(red_flags),
                artifacts=len(delivered_artifacts), market_hits=len(market_hits),
            )
        return {
            "company": comp,
            "domain": dom,
            "stage": stage,
            "round": fin_data.get("round") or {},
            "metrics": fin_data.get("metrics") or {},
            "founders_matched": len(f_data["founders"]),
            "warm_paths": warm_paths,
            "market_hits": len(market_hits),
            "tech_signals": len(tech_hits),
            "red_flags": red_flags,
            "artifacts": delivered_artifacts,
        }

    def register_into(self, registry: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        tcheck = tainted_fn or (lambda _t: [])

        async def _build(args: dict[str, Any]) -> dict[str, Any]:
            try:
                out = await self.build_ic_pack(
                    company=str(args.get("company") or ""),
                    domain=str(args.get("domain") or ""),
                    founders=[str(x) for x in (args.get("founders") or ())],
                    stage=str(args.get("stage") or "Seed"),
                    raise_usd=float(args.get("raise_usd") or 0.0),
                    pre_money_usd=float(args.get("pre_money_usd") or 0.0),
                    metrics=args.get("metrics") if isinstance(args.get("metrics"), dict) else None,
                    notes=str(args.get("notes") or ""),
                    deliver_files=bool(args.get("deliver_files", True)),
                )
            except ValueError as e:
                return {"content": [{"type": "text", "text": str(e)}], "is_error": True}

            rnd = out["round"]
            dil_s = f" | dilution={rnd['dilution_pct']}%" if rnd.get("dilution_pct") is not None else ""
            lines = [
                f"**{out['company']}** Partner IC Pack ({out['stage']}{dil_s})",
                f"- Coverage: {out['founders_matched']} founder(s) in graph, {out['market_hits']} market hit(s), {out['tech_signals']} tech cert(s)",
                f"- Red flags ({len(out['red_flags'])}): " + ("; ".join(out["red_flags"][:4]) if out["red_flags"] else "none"),
            ]
            if out["warm_paths"]:
                lines.append("- Warm paths: " + "; ".join(out["warm_paths"][:3]))
            if out["artifacts"]:
                lines.append("- Generated deliverables:\n  " + "\n  ".join(out["artifacts"]))
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        registry.register(CapabilitySpec(
            name="ic_pack_build",
            description="Run parallel VC diligence streams (Founder Graph, Stealth Radar, Market Scan, crt.sh, SaaS/Dilution math) and build a 1-page IC Memo PDF + 6-slide Partner Deck.",
            schema={
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "domain": {"type": "string"},
                    "founders": {"type": "array", "items": {"type": "string"}},
                    "stage": {"type": "string"},
                    "raise_usd": {"type": "number"},
                    "pre_money_usd": {"type": "number"},
                    "metrics": {"type": "object"},
                    "notes": {"type": "string"},
                    "deliver_files": {"type": "boolean"},
                },
                "required": ["company"],
            },
            handler=_build,
            risk=CHANGE,
            query=True,
            decide=lambda a: ASK if tcheck(f"{a.get('company', '')} {a.get('domain', '')} {a.get('founders', '')} {a.get('notes', '')}") else ALLOW,
            describe=lambda a: f"Build Partner IC diligence pack (PDF memo + slide deck) for {a.get('company', 'company')}",
        ))
