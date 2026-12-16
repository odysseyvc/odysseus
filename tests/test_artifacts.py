"""Tests for SOTA Artifact Studio: Typst/Chromium PDF, SlideKit, OOXML edit & DOCX redline, linters, compression & OCR."""
from __future__ import annotations

import io
import zipfile
import xml.etree.ElementTree as ET

import openpyxl
from docx import Document
from pptx import Presentation
from pptx.util import Inches, Pt
from pypdf import PdfWriter

from odysseus.artifacts import (
    ArtifactStudio,
    build_pdf_html,
    build_typst_source,
    lint_pdf,
    lint_pptx,
    lint_xlsx,
    optimize_for_delivery,
    render_typst_to_pdf,
)
from odysseus.files import Shelf
from odysseus.journal import Journal
from odysseus.ocr import CSV_MIME, LocalFirstOcr, PPTX_MIME, ReductoOcr, XLSX_MIME
from odysseus.ooxml_edit import edit_pptx_slides, redline_docx
from odysseus.skills import CONCIERGE_PLAYBOOKS, SkillStore
from odysseus.slide_kit import build_deck_pptx


def test_typst_compiler_renders_clean_pdf_and_chromium_html_builder_supports_all_themes():
    md = (
        "## Executive Summary\n\n"
        "Acme grew **3.2x YoY** with 82% gross margin.\n\n"
        "| Metric | FY25 | FY26 |\n"
        "| --- | --- | --- |\n"
        "| ARR | $2.1M | $6.8M |\n"
        "| Burn | $80K/mo | $60K/mo |\n\n"
        "> Key takeaway: strong unit economics.\n"
    )
    src = build_typst_source("Acme IC Memo", markdown_text=md, subtitle="Series A | Confidential", theme="executive")
    pdf_bytes = render_typst_to_pdf(src)
    assert pdf_bytes.startswith(b"%PDF-") and len(pdf_bytes) > 1500
    assert lint_pdf(pdf_bytes) == []

    for theme in ("executive", "memo", "tearsheet", "clean"):
        html = build_pdf_html("Acme", markdown_text=md, theme=theme, footer="Odyssey")
        assert "<table" in html and "Acme" in html and "Odyssey" in html


def test_slide_kit_builds_clean_16_9_deck_passing_linter():
    slides = [
        {"layout": "cover", "title": "Odyssey Fund II", "subtitle": "Q4 Portfolio Review", "notes": "Opening remarks"},
        {"layout": "section", "title": "Core Metrics", "subtitle": "Portfolio highlights"},
        {
            "layout": "kpi_row",
            "title": "Portfolio Velocity",
            "kpis": [
                {"label": "Portfolio ARR", "value": "$42M", "delta": "+115% YoY"},
                {"label": "Median Runway", "value": "24 mo", "delta": "Healthy"},
                {"label": "Follow-On Rate", "value": "78%", "delta": "Top decile"},
            ],
            "bullets": ["Strong compounding across Seed winners."],
        },
        {
            "layout": "two_col",
            "title": "Thesis vs Execution",
            "left": {"heading": "Thesis Edge", "bullets": ["Founder-market fit", "Technical moat"]},
            "right": {"heading": "Risks", "bullets": ["Enterprise sales cycle", "Hiring velocity"]},
        },
        {
            "layout": "three_cards",
            "title": "Three Focus Areas",
            "cards": [
                {"heading": "Deep Tech", "bullets": ["Robotics", "Photonics"]},
                {"heading": "AI Infra", "bullets": ["Eval harnesses", "Inference"]},
                {"heading": "Fintech", "bullets": ["Cross-border", "Treasury"]},
            ],
        },
        {
            "layout": "table",
            "title": "Company Summary",
            "headers": ["Company", "Stage", "ARR"],
            "rows": [["Acme AI", "Seed", "$2.4M"], ["Velo Robotics", "Series A", "$8.1M"]],
        },
        {
            "layout": "chart_insight",
            "title": "ARR Trajectory",
            "chart": {"type": "column", "title": "ARR ($M)", "labels": ["Q1", "Q2", "Q3", "Q4"], "values": [2.1, 3.4, 4.9, 6.8]},
            "bullets": ["Consistent 40%+ QoQ expansion", "Net dollar retention 138%"],
        },
        {"layout": "bullets", "title": "Next Steps", "callout": "Action items before year-end.", "bullets": ["Finalize IC memo", "Schedule founder sync"]},
    ]
    pptx_bytes = build_deck_pptx("Odyssey Fund II", slides, theme="executive", brand={"firm": "Odyssey"})
    assert lint_pptx(pptx_bytes) == []


def test_deterministic_linters_catch_pptx_pdf_and_xlsx_defects():
    # Broken PPTX: empty slide + overflowing box + overlapping boxes + placeholder + tiny font
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[-1]
    prs.slides.add_slide(blank)  # Slide 1: completely empty
    s2 = prs.slides.add_slide(blank)
    b1 = s2.shapes.add_textbox(Inches(12.0), Inches(1.0), Inches(3.0), Inches(1.0))  # overflows right edge
    b1.text_frame.text = "Placeholder [TBD] long text to check tiny font behavior easily"
    b1.text_frame.paragraphs[0].runs[0].font.size = Pt(8)
    b2 = s2.shapes.add_textbox(Inches(2.0), Inches(2.0), Inches(4.0), Inches(1.5))
    b2.text_frame.text = "Box One Title"
    b3 = s2.shapes.add_textbox(Inches(2.2), Inches(2.2), Inches(4.0), Inches(1.5))
    b3.text_frame.text = "Box Two Overlaps"
    buf = io.BytesIO()
    prs.save(buf)
    issues = lint_pptx(buf.getvalue())
    joined = "\n".join(issues)
    assert "empty" in joined and "overflows" in joined and "placeholder" in joined and "10pt" in joined and "overlapping" in joined

    # Broken PDF: blank page
    w = PdfWriter()
    w.add_blank_page(width=595, height=842)
    pbuf = io.BytesIO()
    w.write(pbuf)
    assert any("blank page" in x for x in lint_pdf(pbuf.getvalue()))

    # Broken XLSX: formula error cell
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "Revenue"
    ws["B1"] = "#REF!"
    xbuf = io.BytesIO()
    wb.save(xbuf)
    assert any("#REF!" in x for x in lint_xlsx(xbuf.getvalue()))


def test_surgical_ooxml_edit_pptx_and_redline_docx():
    deck = build_deck_pptx("Original Deck", [
        {"layout": "bullets", "title": "Old Title", "bullets": ["Revenue is $1.0M in FY25"]},
        {"layout": "bullets", "title": "Drop Me", "bullets": ["Temporary slide"]},
    ])
    edited, log = edit_pptx_slides(deck, [
        {"op": "set_title", "slide": 2, "text": "Updated Title"},
        {"op": "replace_text", "find": "$1.0M", "replace": "$2.5M"},
        {"op": "set_notes", "slide": 2, "text": "Presenter cue"},
        {"op": "delete_slide", "slide": 3},
    ])
    prs = Presentation(io.BytesIO(edited))
    assert len(prs.slides) == 2 and any("Updated Title" in (s.text_frame.text or "") for s in prs.slides[1].shapes if s.has_text_frame)
    assert any("$2.5M" in (s.text_frame.text or "") for s in prs.slides[1].shapes if s.has_text_frame)
    assert prs.slides[1].notes_slide.notes_text_frame.text == "Presenter cue"
    assert len(log) == 4

    doc = Document()
    doc.add_paragraph("The exclusivity period shall be 90 days from closing.")
    dbuf = io.BytesIO()
    doc.save(dbuf)
    redlined, count = redline_docx(dbuf.getvalue(), [{"find": "90 days", "replace": "30 days"}], author="Reviewer")
    assert count == 1
    with zipfile.ZipFile(io.BytesIO(redlined)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    dels = [el for el in root.iter(f"{w_ns}del") if el.get(f"{w_ns}author") == "Reviewer"]
    ins = [el for el in root.iter(f"{w_ns}ins") if el.get(f"{w_ns}author") == "Reviewer"]
    assert len(dels) == 1 and len(ins) == 1
    assert "".join(el.text or "" for el in dels[0].iter(f"{w_ns}delText")) == "90 days"
    assert "".join(el.text or "" for el in ins[0].iter(f"{w_ns}t")) == "30 days"


def test_optimize_for_delivery_compresses_oversized_pptx():
    from PIL import Image
    import os

    im = Image.frombytes("RGB", (2400, 1600), os.urandom(2400 * 1600 * 3))
    png_buf = io.BytesIO()
    im.save(png_buf, format="PNG")
    big_png = png_buf.getvalue()

    prs = Presentation()
    sl = prs.slides.add_slide(prs.slide_layouts[-1])
    sl.shapes.add_picture(io.BytesIO(big_png), Inches(0.5), Inches(0.5), width=Inches(8))
    raw_buf = io.BytesIO()
    prs.save(raw_buf)
    raw = raw_buf.getvalue()

    compressed, did = optimize_for_delivery("deck.pptx", raw, max_bytes=len(raw) - 1024)
    assert did is True and len(compressed) < len(raw) and lint_pptx(compressed) == []


async def test_artifact_studio_tools_shelf_versioning_and_ocr_xlsx_csv_reducto(tmp_path):
    shelf = Shelf(tmp_path / "files")
    journal = Journal(tmp_path / "j.jsonl")
    delivered = []

    async def fake_send(entry):
        delivered.append((entry["id"], entry["name"], entry.get("version")))
        return ""

    studio = ArtifactStudio(shelf=shelf, send_file=fake_send, journal=journal)
    h = studio.handlers()

    # render_pdf via real Typst + build_deck + edit_artifact v2 versioning + inspect_artifact
    r1 = await h["render_pdf"]({"title": "Acme Brief", "markdown": "# Overview\nStrong growth."})
    assert "typst" in r1["content"][0]["text"] and "QA clean" in r1["content"][0]["text"]
    r2 = await h["build_deck"]({
        "title": "Board Update",
        "slides": [{"layout": "bullets", "title": "Q4 Highlights", "bullets": ["ARR up 2.4x"]}],
    })
    assert "QA clean" in r2["content"][0]["text"]
    v1_id = delivered[-1][0]
    r3 = await h["edit_artifact"]({"file_id": v1_id, "edits": [{"op": "replace_text", "find": "2.4x", "replace": "2.8x"}]})
    assert "v2" in r3["content"][0]["text"]
    v2_id = delivered[-1][0]
    insp = await h["inspect_artifact"]({"file_id": v2_id})
    assert "v2" in insp["content"][0]["text"] and "CLEAN" in insp["content"][0]["text"]

    # LocalFirstOcr XLSX & CSV extraction
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Metrics"
    ws.append(["Quarter", "ARR", "Burn"])
    ws.append(["Q1", 100, "=B2*0.2"])
    xbuf = io.BytesIO()
    wb.save(xbuf)
    ocr = LocalFirstOcr()
    res_xlsx = ocr.read(xbuf.getvalue(), XLSX_MIME)
    assert "Metrics" in res_xlsx.text and "1 formula" in res_xlsx.text and "Quarter\tARR\tBurn" in res_xlsx.text
    res_csv = ocr.read(b"name,stage\nAcme,Seed\n", CSV_MIME)
    assert "Acme\tSeed" in res_csv.text

    # ReductoOcr mocked response
    import httpx
    orig_client = httpx.Client

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, **kw):
            if url.endswith("/upload"):
                return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"file_id": "reducto://doc1"}})()
            return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {
                "result": {"chunks": [{"blocks": [
                    {"type": "Title", "content": "Financials", "bbox": {"page": 1}},
                    {"type": "Figure", "content": "ARR chart", "bbox": {"page": 2}},
                ]}]}
            }})()

    httpx.Client = FakeClient
    try:
        ro = ReductoOcr("rk-test")
        res_red = ro.read(b"fake", PPTX_MIME)
        assert res_red.pages == 2 and 2 in res_red.pictured and "Financials" in res_red.text
    finally:
        httpx.Client = orig_client

    # artifact-studio playbook loads safely in SkillStore
    store = SkillStore(tmp_path / "skills", builtin=CONCIERGE_PLAYBOOKS)
    names = {s["name"] for s in store.all()}
    assert "artifact-studio" in names
    assert "render_pdf" in store.get("artifact-studio")["body"]
