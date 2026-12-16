"""Artifact Studio Evaluation Suite (Deterministic + Visual VLM Grading).

Evaluates all 2026 SOTA Artifact Studio capabilities end-to-end:
  1. Typst IC investment memo PDF compilation & linter check
  2. Playwright Chromium HTML -> PDF rendering & theme generation across all 4 themes
  3. SlideKit 16:9 10-slide deck across all 8 layouts + overlap linter + speaker notes
  4. Financial model `.xlsx` construction + deterministic `lint_xlsx` error detection
  5. Surgical `.docx` tracked-changes redlining (`<w:del>` / `<w:ins>`)
  6. Surgical `.pptx` slide edits + `Shelf` `v1`->`v2` versioning + compression
  7. Messy ingestion (`.xlsx`/`.csv`/`.tsv`, multi-table PDF `LocalFirstOcr`, `ReductoOcr` 402 -> fallback + `ApiHealthMonitor`)
  8. Full `ArtifactStudio` tool handler contract & `Shelf` delivery

Usage:
    .venv/Scripts/python.exe -m evals.artifacts_eval
    .venv/Scripts/python.exe -m evals.artifacts_eval --visual --report artifact_eval_report.md
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from dataclasses import asdict, dataclass
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import time
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@dataclass
class EvalCaseResult:
    name: str
    passed: bool
    ms: float
    detail: str
    visual_score: int | None = None


async def _eval_typst_ic_memo() -> EvalCaseResult:
    import pdfplumber
    from odysseus.artifacts import build_typst_source, lint_pdf, render_typst_to_pdf

    t0 = time.monotonic()
    body = "\n\n".join(
        [
            "## Executive Thesis",
            "Helios Robotics builds vision-guided warehouse manipulation cells delivering **3.2x** pick throughput with a **9-month** payback.",
            "- ARR reached **$4.8M** in Q3 2026 across 14 enterprise facilities (deck p. 4).",
            "- Gross margin expanded from 54% to 68% after custom actuator redesign (call of 12 Nov).",
            "",
            "## Financial Snapshot",
            "| Metric | FY25 | FY26E | Source |",
            "| --- | --- | --- | --- |",
            "| ARR | $1.6M | $5.4M | Financials |",
            "| NRR | 118% | 126% | Cohort CSV |",
            "| Burn Multiple | 1.4x | 0.9x | P&L |",
            "",
            "## Key Risks & Diligence Questions",
            "- Hardware deployment cycle still averages 11 weeks on brownfield conveyor lines.",
            "- Single-source camera module supplier requires dual-sourcing before Series B.",
        ]
        * 2
    )
    src = build_typst_source("Helios Robotics - Series A IC Memo", markdown_text=body, subtitle="Odyssey Ventures | Investment Committee")
    pdf_bytes = render_typst_to_pdf(src)
    issues = lint_pdf(pdf_bytes)
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as doc:
        pages = len(doc.pages)
        text = "\n".join((p.extract_text() or "") for p in doc.pages)

    ok = (
        pdf_bytes.startswith(b"%PDF-")
        and pages >= 1
        and not issues
        and "Helios Robotics" in text
        and "Executive Thesis" in text
        and "## " not in text
        and "**" not in text
    )
    return EvalCaseResult(
        name="typst_ic_memo",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"bytes={len(pdf_bytes)} pages={pages} issues={issues}",
    )


async def _eval_playwright_themes_pdf() -> EvalCaseResult:
    from odysseus.artifacts import THEMES, build_pdf_html, lint_pdf, render_html_to_pdf

    t0 = time.monotonic()
    sample_md = "## Partner Update\n\nKestrel Bio completed GLP tox studies ahead of schedule.\n\n- Runway: **22 months**\n- Pipeline: **3 Phase-1 programs**"
    htmls = {t: build_pdf_html(f"Kestrel Bio ({t})", markdown_text=sample_md, theme=t, subtitle="Quarterly Brief") for t in sorted(THEMES)}
    pdf_bytes = await render_html_to_pdf(htmls["executive"])
    issues = lint_pdf(pdf_bytes)
    ok = (
        len(htmls) == 4
        and all("Kestrel Bio" in h and "<html" in h.lower() for h in htmls.values())
        and pdf_bytes.startswith(b"%PDF-")
        and len(pdf_bytes) > 2000
        and issues == []
    )
    return EvalCaseResult(
        name="playwright_themes_pdf",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"themes={list(htmls)} exec_pdf_bytes={len(pdf_bytes)} issues={issues}",
    )


async def _eval_slidekit_10_slide_deck() -> EvalCaseResult:
    from pptx import Presentation
    from odysseus.artifacts import lint_pptx
    from odysseus.slide_kit import build_deck_pptx

    t0 = time.monotonic()
    slides = [
        {"layout": "cover", "title": "Helios Robotics", "subtitle": "Series A Investment Memo", "notes": "Title slide"},
        {"layout": "section", "title": "1. Operating Traction", "subtitle": "Enterprise rollout & unit economics"},
        {
            "layout": "kpi_row",
            "title": "Headline Metrics",
            "kpis": [
                {"value": "$4.8M", "label": "Q3 ARR"},
                {"value": "126%", "label": "Net Dollar Retention"},
                {"value": "68%", "label": "Gross Margin"},
                {"value": "0.9x", "label": "Burn Multiple"},
            ],
        },
        {
            "layout": "two_col",
            "title": "Thesis vs Risks",
            "left": {"heading": "Bull Case", "bullets": ["3.2x pick throughput", "9-month payback"]},
            "right": {"heading": "Bear Case", "bullets": ["11-week brownfield install", "Single camera supplier"]},
        },
        {
            "layout": "three_cards",
            "title": "Why Helios Wins",
            "cards": [
                {"heading": "Foundation Policy", "body": "Zero-shot grasp transfer across 40k SKUs."},
                {"heading": "Edge Compute", "body": "Sub-12ms closed-loop servo control on prem."},
                {"heading": "OEM Partners", "body": "Co-sell with top-3 warehouse integrators."},
            ],
        },
        {"layout": "table", "title": "Financial Trajectory", "headers": ["Metric", "FY25", "FY26E"], "rows": [["ARR", "$1.6M", "$5.4M"], ["Gross Margin", "54%", "68%"]]},
        {
            "layout": "chart_insight",
            "title": "Quarterly ARR Growth",
            "chart": {"series_name": "ARR ($M)", "labels": ["Q1", "Q2", "Q3", "Q4E"], "values": [2.1, 3.3, 4.8, 5.4]},
            "insight": "Enterprise renewals drove 38% QoQ acceleration in Q3.",
        },
        {"layout": "bullets", "title": "IC Diligence Plan", "bullets": ["Call 3 Tier-1 distribution customers", "Audit actuator BOM cost curve", "Confirm Series A pro-rata allocation"]},
        {"layout": "section", "title": "2. Valuation & Return Math", "subtitle": "Target 18% ownership at $24M post"},
        {"layout": "bullets", "title": "Recommended Terms", "bullets": ["$4.5M investment alongside lead", "1x non-participating liquidation preference", "Observer seat through Series B"], "notes": "Final closing checklist"},
    ]
    pptx_bytes = build_deck_pptx("Helios Robotics Series A", slides, theme="obsidian")
    issues = lint_pptx(pptx_bytes)
    prs = Presentation(io.BytesIO(pptx_bytes))
    slide_count = len(prs.slides)
    ratio_ok = abs((prs.slide_width / prs.slide_height) - (16.0 / 9.0)) < 0.01
    notes_ok = prs.slides[0].notes_slide.notes_text_frame.text == "Title slide" and prs.slides[-1].notes_slide.notes_text_frame.text == "Final closing checklist"
    ok = slide_count == 10 and ratio_ok and notes_ok and issues == []
    return EvalCaseResult(
        name="slidekit_10_slide_deck",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"slides={slide_count} bytes={len(pptx_bytes)} issues={issues}",
    )


async def _eval_xlsx_financial_model_lint() -> EvalCaseResult:
    from openpyxl import Workbook
    from odysseus.artifacts import lint_xlsx

    t0 = time.monotonic()
    wb_clean = Workbook()
    ws = wb_clean.active
    ws.title = "P&L"
    ws["A1"] = "Revenue"
    ws["B1"] = 4_800_000
    ws["A2"] = "COGS"
    ws["B2"] = 1_536_000
    ws["A3"] = "Gross Profit"
    ws["B3"] = "=B1-B2"
    buf_clean = io.BytesIO()
    wb_clean.save(buf_clean)
    clean_issues = lint_xlsx(buf_clean.getvalue())

    wb_bad = Workbook()
    wsb = wb_bad.active
    wsb["B3"] = "#REF!"
    wsb["B4"] = "#DIV/0!"
    buf_bad = io.BytesIO()
    wb_bad.save(buf_bad)
    bad_issues = lint_xlsx(buf_bad.getvalue())

    ok = clean_issues == [] and len(bad_issues) >= 2
    return EvalCaseResult(
        name="xlsx_financial_model_lint",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"clean_issues={len(clean_issues)} bad_issues={len(bad_issues)}",
    )


async def _eval_docx_term_sheet_redline() -> EvalCaseResult:
    from docx import Document
    from odysseus.ooxml_edit import redline_docx

    t0 = time.monotonic()
    doc = Document()
    doc.add_paragraph("Liquidation Preference: 2x participating preferred.")
    doc.add_paragraph("No-Shop Period: 90 days from execution.")
    buf = io.BytesIO()
    doc.save(buf)

    redlined, count = redline_docx(
        buf.getvalue(),
        [
            {"find": "2x participating preferred", "replace": "1x non-participating preferred"},
            {"find": "90 days", "replace": "30 days"},
        ],
        author="Counsel",
    )
    with zipfile.ZipFile(io.BytesIO(redlined)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    dels = [el for el in root.iter(f"{w_ns}del") if el.get(f"{w_ns}author") == "Counsel"]
    ins = [el for el in root.iter(f"{w_ns}ins") if el.get(f"{w_ns}author") == "Counsel"]
    ok = count == 2 and len(dels) == 2 and len(ins) == 2
    return EvalCaseResult(
        name="docx_term_sheet_redline",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"redlines={count} dels={len(dels)} ins={len(ins)}",
    )


async def _eval_pptx_edit_versioning_compress() -> EvalCaseResult:
    from PIL import Image
    from pptx import Presentation
    from odysseus.artifacts import optimize_for_delivery
    from odysseus.files import Shelf
    from odysseus.ooxml_edit import edit_pptx_slides
    from odysseus.slide_kit import build_deck_pptx

    t0 = time.monotonic()
    raw = build_deck_pptx("Initial", [{"layout": "bullets", "title": "Old", "bullets": ["Item A", "Item B"]}])
    edited, log = edit_pptx_slides(raw, [
        {"op": "set_title", "slide": 1, "text": "Updated"},
        {"op": "replace_text", "slide": 1, "find": "Item A", "replace": "Item A (Verified)"},
        {"op": "set_notes", "slide": 1, "text": "Verified"},
    ])
    with tempfile.TemporaryDirectory() as td:
        shelf = Shelf(Path(td) / "files")
        v1 = shelf.add(raw, "deck.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", kind="document", source="agent")
        v2 = shelf.add(edited, "deck.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", kind="document", source="agent", parent_id=v1["id"])
        version_ok = v1.get("version", 1) == 1 and v2["version"] == 2 and v2["parent_id"] == v1["id"]

    big_prs = Presentation()
    s = big_prs.slides.add_slide(big_prs.slide_layouts[6])
    img_buf = io.BytesIO()
    Image.effect_noise((3200, 2200), 64).convert("RGB").save(img_buf, format="PNG")
    img_buf.seek(0)
    s.shapes.add_picture(img_buf, 0, 0)
    pbuf = io.BytesIO()
    big_prs.save(pbuf)
    raw_big = pbuf.getvalue()
    out_bytes, _did_compress = optimize_for_delivery("heavy.pptx", raw_big, max_bytes=max(100_000, len(raw_big) // 2))
    compress_ok = len(out_bytes) <= len(raw_big)

    ok = version_ok and compress_ok and len(log) >= 2
    return EvalCaseResult(
        name="pptx_edit_versioning_compress",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"version_ok={version_ok} raw_big={len(raw_big)} out={len(out_bytes)}",
    )


async def _eval_ingestion_and_reducto_failover() -> EvalCaseResult:
    import httpx
    from openpyxl import Workbook
    from odysseus.artifacts import build_typst_source, render_typst_to_pdf
    from odysseus.journal import Journal
    from odysseus.kernel.api_health import ApiHealthMonitor
    from odysseus.ocr import LocalFirstOcr, PDF, ReductoOcr, _extract_csv_text, _extract_xlsx_text

    t0 = time.monotonic()
    wb = Workbook()
    ws = wb.active
    ws["A1"], ws["B1"] = "Quarter", "ARR"
    ws["A2"], ws["B2"] = "Q3", 4800000
    xbuf = io.BytesIO()
    wb.save(xbuf)
    xlsx_txt, n_sheets = _extract_xlsx_text(xbuf.getvalue())
    csv_txt = _extract_csv_text(b"company,arr\nHelios,4800000\n", delimiter=",")

    pdf_bytes = render_typst_to_pdf(build_typst_source("Table Doc", markdown_text="| Company | ARR |\n| --- | --- |\n| Helios | $4.8M |"))
    local_res = LocalFirstOcr().read(pdf_bytes, PDF)

    alerts: list[str] = []

    async def _send(msg: str) -> None:
        alerts.append(msg)

    with tempfile.TemporaryDirectory() as td:
        mon = ApiHealthMonitor(Path(td) / "api_health.json", Journal(Path(td) / "j.jsonl"), _send)
        ro = ReductoOcr(
            "rk_test",
            fallback=SimpleNamespace(read=lambda _d, _m: SimpleNamespace(text="Fallback extracted text", pages=1, pictured=())),
            api_health=mon,
        )
        orig_client = httpx.Client

        class _FakeClient:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, *a, **kw):
                return SimpleNamespace(status_code=402, text="Payment Required: insufficient credits")

        httpx.Client = _FakeClient
        try:
            res = ro.read(pdf_bytes, PDF)
        finally:
            httpx.Client = orig_client
        await mon.wait()
        degraded = mon.degraded()

    ok = (
        "Helios" in csv_txt
        and n_sheets == 1
        and "4800000" in xlsx_txt
        and "Helios" in local_res.text
        and res.text == "Fallback extracted text"
        and any(svc == "reducto" for svc, _ in degraded)
    )
    return EvalCaseResult(
        name="ingestion_and_reducto_failover",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"xlsx_len={len(xlsx_txt)} degraded={[s for s, _ in degraded]}",
    )


async def _eval_artifact_studio_tool_contract() -> EvalCaseResult:
    from odysseus.artifacts import ArtifactStudio
    from odysseus.files import Shelf
    from odysseus.journal import Journal

    t0 = time.monotonic()
    delivered: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        j = Journal(Path(td) / "j.jsonl")
        shelf = Shelf(Path(td) / "files")

        async def _deliver(entry: dict[str, Any]) -> str:
            delivered.append(str(entry["id"]))
            return ""

        studio = ArtifactStudio(shelf=shelf, send_file=_deliver, journal=j)
        h = studio.handlers()
        r1 = await h["render_pdf"]({"title": "IC Note", "markdown": "# Thesis\n\nConcise check.", "filename": "ic-note.pdf"})
        r2 = await h["build_deck"]({"title": "Seed Deck", "slides": [{"layout": "cover", "title": "Seed Deck"}], "filename": "seed.pptx"})
        eid = delivered[-1]
        r3 = await h["inspect_artifact"]({"file_id": eid})
        r4 = await h["edit_artifact"]({"file_id": eid, "edits": [{"op": "set_title", "slide": 1, "text": "Seed Deck v2"}]})

    ok = (
        len(delivered) >= 3
        and not r1.get("is_error")
        and not r2.get("is_error")
        and not r3.get("is_error")
        and not r4.get("is_error")
    )
    return EvalCaseResult(
        name="artifact_studio_tool_contract",
        passed=ok,
        ms=round((time.monotonic() - t0) * 1000, 1),
        detail=f"delivered={len(delivered)}",
    )


def _pdf_to_pngs_b64(pdf_bytes: bytes) -> list[str]:
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        out = [base64.b64encode(doc[i].get_pixmap(dpi=150).tobytes("png")).decode("ascii") for i in range(min(2, len(doc)))]
        doc.close()
        return out
    except ImportError:
        pass
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        return []
    with tempfile.TemporaryDirectory() as td:
        p_in = Path(td) / "in.pdf"
        p_in.write_bytes(pdf_bytes)
        subprocess.run([pdftoppm, "-png", "-r", "150", "-f", "1", "-l", "2", str(p_in), str(Path(td) / "pg")], check=True)
        return [base64.b64encode(p.read_bytes()).decode("ascii") for p in sorted(Path(td).glob("pg-*.png"))[:2]]


async def _html_to_png_b64(html: str) -> str:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        try:
            page = await browser.new_page(viewport={"width": 794, "height": 1123})
            await page.set_content(html, wait_until="load")
            png = await page.screenshot(type="png")
            return base64.b64encode(png).decode("ascii")
        finally:
            await browser.close()


async def _grade_visual_pngs(name: str, images_b64: list[str], api_key: str, model: str) -> tuple[int, str]:
    import httpx

    content: list[dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}}
        for b64 in images_b64
    ]
    content.append({
        "type": "text",
        "text": (
            f"You are an editorial design & VC presentation critic grading rendered page(s) of '{name}'. "
            "Score 0-100 on typography, whitespace/margins, zero overlapping/clipped elements, and executive readiness. "
            'Return ONLY raw JSON (no markdown fences): {"overall_score": int, "typography": int, "zero_overlap": int, "notes": str}.'
        ),
    })
    async with httpx.AsyncClient(timeout=45.0) as client:
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            json={"model": model, "max_tokens": 500, "messages": [{"role": "user", "content": content}]},
        )
        r.raise_for_status()
        txt = "".join(b.get("text", "") for b in r.json().get("content", []) if isinstance(b, dict)).strip()
    start, end = txt.find("{"), txt.rfind("}")
    parsed: dict[str, Any] = {}
    if start >= 0 and end > start:
        try:
            parsed = json.loads(txt[start:end + 1])
        except json.JSONDecodeError:
            parsed = {}
    if "overall_score" not in parsed:
        import re as _re
        m = _re.search(r'"overall_score"\s*:\s*(\d+)', txt)
        if m:
            parsed["overall_score"] = int(m.group(1))
    return int(parsed.get("overall_score", 0)), str(parsed.get("notes", txt[:180]))


async def run_all(*, visual: bool = False) -> list[EvalCaseResult]:
    results: list[EvalCaseResult] = []
    for fn in (
        _eval_typst_ic_memo,
        _eval_playwright_themes_pdf,
        _eval_slidekit_10_slide_deck,
        _eval_xlsx_financial_model_lint,
        _eval_docx_term_sheet_redline,
        _eval_pptx_edit_versioning_compress,
        _eval_ingestion_and_reducto_failover,
        _eval_artifact_studio_tool_contract,
    ):
        results.append(await fn())

    if visual:
        from odysseus import config
        from odysseus.artifacts import build_pdf_html, build_typst_source, render_typst_to_pdf

        settings = config.load()
        if not settings.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is required for --visual mode")
        vmodel = getattr(settings, "model", "") or "claude-sonnet-4-5"

        pw_html = build_pdf_html(
            "Kestrel Bio - Series A Quarterly Brief",
            markdown_text=(
                "## Executive Summary\n\n"
                "Kestrel Bio completed GLP toxicology and Phase-1a healthy-volunteer dosing two weeks ahead of schedule with **0 serious adverse events** across all four cohorts. "
                "Ending cash stands at **$18.4M** against **$790k** monthly net burn, providing **23 months** of runway through the Q3 2027 Phase-1b readout.\n\n"
                "> **Partner Takeaway:** Clinical execution is tracking ahead of plan, though CMC dual-sourcing and Phase-1b site activation remain the primary pacing items ahead of a Series B raise.\n\n"
                "## Clinical & Financial Scorecard\n\n"
                "| Dimension | Q3 Actual | Q4 Plan / Benchmark | Status & Notes |\n"
                "| --- | --- | --- | --- |\n"
                "| Cash & Liquidity | $18.4M | $16.0M | 23 months runway (Audit) |\n"
                "| Monthly Net Burn | $790k | $860k budget | 8% below plan on CRO rebate |\n"
                "| KB-101 (Fibrosis) | Phase 1a done | Phase 1b 24 pts | Data readout Q3 2027 |\n"
                "| KB-204 (Metabolic) | Pre-IND | FDA IND Q1 2027 | GLP tox report in drafting |\n"
                "| LNP Platform | 3.4x liver index | 2.5x target | Patent PCT filed Oct 2026 |\n\n"
                "## Key Risks & Diligence Focus\n\n"
                "- **Single-CDMO bottleneck:** Drug-product fill-finish sits with one European vendor; backup lot qualification will not close until April 2027.\n"
                "- **Enrollment concentration:** 65% of Phase-1b screening comes from two academic centers; IRB delays at either site would slip the Q3 readout by 6-8 weeks.\n"
                "- **Series B syndication window:** Step-up pricing requires clean 12-week biomarker durability before entering JPM 2027 pharma partnering talks.\n\n"
                "## Near-Term Action Items (Next 45 Days)\n\n"
                "- Execute backup CDMO quality agreement and reserve Q2 fill-finish slot.\n"
                "- Add three high-volume community hepatology sites to accelerate Phase-1b screening.\n"
                "- Deliver updated 8-quarter cash model prior to December Board call."
            ),
            theme="executive",
            subtitle="Odyssey Ventures | Board & Portfolio Brief | December 2026",
            footer="Confidential - For Internal Partnership & Board Review Only",
        )
        pw_png = await _html_to_png_b64(pw_html)
        pw_score, pw_notes = await _grade_visual_pngs("playwright_executive_brief", [pw_png], settings.anthropic_api_key, vmodel)
        results.append(EvalCaseResult(name="visual_grade_playwright_pdf", passed=pw_score >= 80, ms=0.0, detail=pw_notes, visual_score=pw_score))

        tpdf = render_typst_to_pdf(build_typst_source(
            "Helios Robotics - Series A IC Memo",
            markdown_text="## Executive Thesis\n\nVision-guided fulfillment delivering **3.2x** throughput.\n\n| Metric | FY25 | FY26E |\n| --- | --- | --- |\n| ARR | $1.6M | $5.4M |",
            subtitle="Odyssey Ventures | Investment Committee",
        ))
        t_pngs = _pdf_to_pngs_b64(tpdf)
        if t_pngs:
            ts_score, ts_notes = await _grade_visual_pngs("typst_ic_memo", t_pngs, settings.anthropic_api_key, vmodel)
            results.append(EvalCaseResult(name="visual_grade_typst_pdf", passed=ts_score >= 80, ms=0.0, detail=ts_notes, visual_score=ts_score))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Artifact Studio deterministic and optional visual evals.")
    parser.add_argument("--visual", action="store_true", help="Render PDFs/HTML to PNGs and grade with Anthropic Vision")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument("--report", type=Path, default=None, help="Write markdown report to file")
    args = parser.parse_args()

    results = asyncio.run(run_all(visual=args.visual))
    passed = sum(1 for r in results if r.passed)
    total = len(results)

    if args.json:
        print(json.dumps({"passed": passed, "total": total, "results": [asdict(r) for r in results]}, indent=2))
    else:
        print(f"Artifact Studio Eval: {passed}/{total} passed")
        for r in results:
            mark = "PASS" if r.passed else "FAIL"
            v = f" score={r.visual_score}" if r.visual_score is not None else ""
            print(f"  [{mark}] {r.name} ({r.ms}ms){v}: {r.detail}")

    if args.report is not None:
        lines = [f"# Artifact Studio Eval Report ({passed}/{total} passed)\n"]
        for r in results:
            lines.append(f"- **{'PASS' if r.passed else 'FAIL'}** `{r.name}` ({r.ms}ms): {r.detail}")
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
