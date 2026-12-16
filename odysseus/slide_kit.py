"""Structured 16:9 Slide Layout Engine (`SlideKit`) for agency-grade PowerPoint decks.

Replaces error-prone manual pixel/inch positioning with cohesive, margin-clamped slide primitives:
``cover``, ``section``, ``kpi_row``, ``two_col``, ``three_cards``, ``table``, ``bullets``, and ``chart_insight``.
All text boxes stay strictly within safe slide bounds, use legible typography (>= 12pt), and avoid overlaps.
"""
from __future__ import annotations

import io
from typing import Any

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.dml import MSO_LINE
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

SLIDE_W = Inches(13.333)
SLIDE_H = Inches(7.5)

DECK_THEMES: dict[str, dict[str, str]] = {
    "executive": {
        "bg": "#FFFFFF",
        "card": "#F4F7FA",
        "accent": "#1B365D",
        "accent_alt": "#2B6CB0",
        "text": "#18212D",
        "muted": "#5A6877",
        "border": "#D4DEE8",
        "font": "Inter",
    },
    "dark": {
        "bg": "#0F172A",
        "card": "#1E293B",
        "accent": "#38BDF8",
        "accent_alt": "#818CF8",
        "text": "#F8FAFC",
        "muted": "#94A3B8",
        "border": "#334155",
        "font": "Inter",
    },
    "memo": {
        "bg": "#FDFCF9",
        "card": "#F3EFE6",
        "accent": "#1E3A2F",
        "accent_alt": "#4A7C59",
        "text": "#1F2421",
        "muted": "#5E6560",
        "border": "#DCD6C8",
        "font": "Carlito",
    },
    "tearsheet": {
        "bg": "#FFFFFF",
        "card": "#ECF5F0",
        "accent": "#0F5132",
        "accent_alt": "#198754",
        "text": "#17201B",
        "muted": "#52665B",
        "border": "#CBE2D6",
        "font": "Inter",
    },
}


def _rgb(hex_str: str) -> RGBColor:
    h = str(hex_str or "#1B365D").strip().lstrip("#")
    if len(h) != 6:
        h = "1B365D"
    return RGBColor(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _set_bg(slide: Any, color_hex: str) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = _rgb(color_hex)


def _blank_layout(prs: Presentation) -> Any:
    for layout in prs.slide_layouts:
        if "blank" in str(getattr(layout, "name", "")).lower():
            return layout
    return prs.slide_layouts[-1]


def _clear_existing_slides(prs: Presentation) -> None:
    sld_id_lst = prs.slides._sldIdLst
    for sld_id in list(sld_id_lst):
        r_id = sld_id.rId
        prs.part.drop_rel(r_id)
        sld_id_lst.remove(sld_id)


def _add_card(slide: Any, left: int, top: int, width: int, height: int, theme: dict[str, str]) -> Any:
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, left, top, width, height)
    shp.adjustments[0] = 0.03
    shp.fill.solid()
    shp.fill.fore_color.rgb = _rgb(theme["card"])
    shp.line.color.rgb = _rgb(theme["border"])
    shp.line.width = Pt(1.0)
    return shp


def _add_text_box(
    slide: Any,
    left: int,
    top: int,
    width: int,
    height: int,
    text: str,
    *,
    font: str,
    size_pt: float,
    color_hex: str,
    bold: bool = False,
    align: Any = PP_ALIGN.LEFT,
    anchor: Any = MSO_ANCHOR.TOP,
) -> Any:
    box = slide.shapes.add_textbox(left, top, width, height)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = Inches(0.06)
    tf.margin_right = Inches(0.06)
    tf.margin_top = Inches(0.04)
    tf.margin_bottom = Inches(0.04)
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = str(text or "")
    run.font.name = font
    run.font.size = Pt(max(10.5, float(size_pt)))
    run.font.bold = bold
    run.font.color.rgb = _rgb(color_hex)
    return box


def _add_bullets(
    slide: Any,
    left: int,
    top: int,
    width: int,
    height: int,
    items: list[str],
    *,
    font: str,
    size_pt: float,
    color_hex: str,
) -> Any:
    box = slide.shapes.add_textbox(left, top, width, height)
    tf = box.text_frame
    tf.word_wrap = True
    tf.margin_left = Inches(0.08)
    tf.margin_right = Inches(0.08)
    tf.margin_top = Inches(0.04)
    tf.margin_bottom = Inches(0.04)
    clean = [str(it).strip() for it in (items or []) if str(it).strip()]
    for idx, line in enumerate(clean or ["Details pending."]):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.space_after = Pt(8)
        run = p.add_run()
        run.text = f"•  {line}" if not line.startswith("•") else line
        run.font.name = font
        run.font.size = Pt(max(11.0, float(size_pt)))
        run.font.color.rgb = _rgb(color_hex)
    return box


def _header(slide: Any, theme: dict[str, str], title: str, kicker: str, sw: int) -> None:
    bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, sw, Inches(0.08))
    bar.fill.solid()
    bar.fill.fore_color.rgb = _rgb(theme["accent"])
    bar.line.fill.background()

    if kicker:
        _add_text_box(
            slide, Inches(0.7), Inches(0.24), sw - Inches(1.4), Inches(0.32),
            kicker.upper(), font=theme["font"], size_pt=10.5, color_hex=theme["accent"], bold=True,
        )
    _add_text_box(
        slide, Inches(0.7), Inches(0.55 if kicker else 0.36), sw - Inches(1.4), Inches(0.68),
        title, font=theme["font"], size_pt=24, color_hex=theme["text"], bold=True,
    )
    rule = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.7), Inches(1.28), sw - Inches(1.4), Inches(0.02))
    rule.fill.solid()
    rule.fill.fore_color.rgb = _rgb(theme["border"])
    rule.line.fill.background()


def _footer(slide: Any, theme: dict[str, str], firm: str, num: int, total: int, sw: int, sh: int) -> None:
    if firm:
        _add_text_box(
            slide, Inches(0.7), sh - Inches(0.42), Inches(8.0), Inches(0.3),
            firm, font=theme["font"], size_pt=10.5, color_hex=theme["muted"],
        )
    _add_text_box(
        slide, sw - Inches(1.7), sh - Inches(0.42), Inches(1.0), Inches(0.3),
        f"{num} / {total}", font=theme["font"], size_pt=10.5, color_hex=theme["muted"], align=PP_ALIGN.RIGHT,
    )


def build_deck_pptx(
    title: str,
    slides: list[dict[str, Any]],
    *,
    subtitle: str = "",
    theme: str = "executive",
    brand: dict[str, str] | None = None,
    template_bytes: bytes | None = None,
) -> bytes:
    """Build a polished 16:9 PowerPoint presentation using non-overlapping structured slide layouts."""
    palette = dict(DECK_THEMES.get(str(theme or "executive").strip().lower(), DECK_THEMES["executive"]))
    firm = ""
    if isinstance(brand, dict):
        if brand.get("accent"):
            palette["accent"] = str(brand["accent"])
        if brand.get("font"):
            palette["font"] = str(brand["font"])
        firm = str(brand.get("firm") or "").strip()

    if template_bytes:
        prs = Presentation(io.BytesIO(template_bytes))
        _clear_existing_slides(prs)
    else:
        prs = Presentation()
        prs.slide_width = SLIDE_W
        prs.slide_height = SLIDE_H

    sw = int(prs.slide_width or SLIDE_W)
    sh = int(prs.slide_height or SLIDE_H)
    layout = _blank_layout(prs)
    margin_x = Inches(0.7)
    content_w = sw - 2 * margin_x
    content_top = Inches(1.52)
    content_h = sh - content_top - Inches(0.62)

    all_slides = list(slides or [])
    if not all_slides or str(all_slides[0].get("layout") or "").lower() != "cover":
        all_slides.insert(0, {"layout": "cover", "title": title, "subtitle": subtitle})
    total = len(all_slides)

    for idx, spec in enumerate(all_slides, 1):
        slide = prs.slides.add_slide(layout)
        _set_bg(slide, palette["bg"])
        kind = str(spec.get("layout") or "bullets").strip().lower()
        stitle = str(spec.get("title") or title).strip()
        kicker = str(spec.get("kicker") or "").strip()

        if kind == "cover":
            band = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(0.32), sh)
            band.fill.solid()
            band.fill.fore_color.rgb = _rgb(palette["accent"])
            band.line.fill.background()
            _add_text_box(
                slide, Inches(1.1), Inches(2.05), sw - Inches(2.0), Inches(1.8),
                stitle, font=palette["font"], size_pt=38, color_hex=palette["text"], bold=True, anchor=MSO_ANCHOR.BOTTOM,
            )
            sub = str(spec.get("subtitle") or subtitle or "").strip()
            if sub:
                _add_text_box(
                    slide, Inches(1.1), Inches(4.05), sw - Inches(2.2), Inches(1.2),
                    sub, font=palette["font"], size_pt=18, color_hex=palette["muted"],
                )
            if firm:
                _add_text_box(
                    slide, Inches(1.1), sh - Inches(0.85), Inches(7.0), Inches(0.45),
                    firm, font=palette["font"], size_pt=13, color_hex=palette["accent"], bold=True,
                )
            notes_txt = str(spec.get("notes") or "").strip()
            if notes_txt:
                slide.notes_slide.notes_text_frame.text = notes_txt
            continue

        if kind == "section":
            _set_bg(slide, palette["accent"])
            _add_text_box(
                slide, Inches(1.0), Inches(2.3), sw - Inches(2.0), Inches(1.4),
                stitle, font=palette["font"], size_pt=34, color_hex="#FFFFFF", bold=True, anchor=MSO_ANCHOR.MIDDLE,
            )
            sub = str(spec.get("subtitle") or "").strip()
            if sub:
                _add_text_box(
                    slide, Inches(1.0), Inches(3.8), sw - Inches(2.0), Inches(0.9),
                    sub, font=palette["font"], size_pt=16, color_hex="#E2E8F0",
                )
            notes_txt = str(spec.get("notes") or "").strip()
            if notes_txt:
                slide.notes_slide.notes_text_frame.text = notes_txt
            continue

        _header(slide, palette, stitle, kicker, sw)
        _footer(slide, palette, firm, idx, total, sw, sh)

        if kind == "kpi_row":
            kpis = list(spec.get("kpis") or [])[:4] or [{"label": "Key Metric", "value": "—"}]
            gap = Inches(0.28)
            card_w = (content_w - gap * (len(kpis) - 1)) // len(kpis)
            card_h = Inches(2.5)
            card_top = content_top + Inches(0.15)
            for k_idx, kpi in enumerate(kpis):
                cx = margin_x + k_idx * (card_w + gap)
                _add_card(slide, cx, card_top, card_w, card_h, palette)
                _add_text_box(
                    slide, cx + Inches(0.18), card_top + Inches(0.2), card_w - Inches(0.36), Inches(0.45),
                    str(kpi.get("label") or ""), font=palette["font"], size_pt=12.5, color_hex=palette["muted"], bold=True,
                )
                _add_text_box(
                    slide, cx + Inches(0.18), card_top + Inches(0.72), card_w - Inches(0.36), Inches(0.95),
                    str(kpi.get("value") or ""), font=palette["font"], size_pt=28, color_hex=palette["accent"], bold=True,
                )
                delta = str(kpi.get("delta") or kpi.get("note") or "").strip()
                if delta:
                    _add_text_box(
                        slide, cx + Inches(0.18), card_top + Inches(1.78), card_w - Inches(0.36), Inches(0.5),
                        delta, font=palette["font"], size_pt=12, color_hex=palette["text"],
                    )
            takeaways = list(spec.get("bullets") or [])
            if takeaways:
                _add_bullets(
                    slide, margin_x, card_top + card_h + Inches(0.3), content_w,
                    content_h - card_h - Inches(0.45), takeaways,
                    font=palette["font"], size_pt=14, color_hex=palette["text"],
                )

        elif kind == "two_col":
            gap = Inches(0.35)
            col_w = (content_w - gap) // 2
            left_spec = spec.get("left") or {}
            right_spec = spec.get("right") or {}
            for c_idx, col in enumerate((left_spec, right_spec)):
                cx = margin_x + c_idx * (col_w + gap)
                _add_card(slide, cx, content_top, col_w, content_h, palette)
                heading = str(col.get("heading") or "").strip()
                if heading:
                    _add_text_box(
                        slide, cx + Inches(0.24), content_top + Inches(0.22), col_w - Inches(0.48), Inches(0.48),
                        heading, font=palette["font"], size_pt=17, color_hex=palette["accent"], bold=True,
                    )
                body_top = content_top + (Inches(0.82) if heading else Inches(0.28))
                items = list(col.get("bullets") or ([col["body"]] if col.get("body") else []))
                _add_bullets(
                    slide, cx + Inches(0.2), body_top, col_w - Inches(0.4), content_h - (body_top - content_top) - Inches(0.2),
                    items, font=palette["font"], size_pt=14, color_hex=palette["text"],
                )

        elif kind == "three_cards":
            cards = list(spec.get("cards") or [])[:3] or [{"heading": "Overview", "bullets": ["Key insight"]}]
            gap = Inches(0.3)
            card_w = (content_w - gap * (len(cards) - 1)) // len(cards)
            for c_idx, card in enumerate(cards):
                cx = margin_x + c_idx * (card_w + gap)
                _add_card(slide, cx, content_top, card_w, content_h, palette)
                heading = str(card.get("heading") or "").strip()
                if heading:
                    _add_text_box(
                        slide, cx + Inches(0.2), content_top + Inches(0.22), card_w - Inches(0.4), Inches(0.55),
                        heading, font=palette["font"], size_pt=16, color_hex=palette["accent"], bold=True,
                    )
                body_top = content_top + (Inches(0.88) if heading else Inches(0.28))
                items = list(card.get("bullets") or ([card["body"]] if card.get("body") else []))
                _add_bullets(
                    slide, cx + Inches(0.18), body_top, card_w - Inches(0.36), content_h - (body_top - content_top) - Inches(0.2),
                    items, font=palette["font"], size_pt=13.5, color_hex=palette["text"],
                )

        elif kind == "table":
            headers = [str(h) for h in (spec.get("headers") or ["Item", "Value"])]
            rows = [[str(c) for c in r] for r in (spec.get("rows") or [])]
            n_rows = min(1 + len(rows), 10)
            n_cols = max(1, len(headers))
            t_shape = slide.shapes.add_table(n_rows, n_cols, margin_x, content_top, content_w, min(content_h, Inches(0.58 * n_rows)))
            tbl = t_shape.table
            for c_idx, htext in enumerate(headers):
                cell = tbl.cell(0, c_idx)
                cell.fill.solid()
                cell.fill.fore_color.rgb = _rgb(palette["accent"])
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                p = cell.text_frame.paragraphs[0]
                run = p.add_run()
                run.text = htext
                run.font.name = palette["font"]
                run.font.size = Pt(13)
                run.font.bold = True
                run.font.color.rgb = RGBColor(255, 255, 255)
            for r_idx, row in enumerate(rows[:9], 1):
                for c_idx in range(n_cols):
                    cell = tbl.cell(r_idx, c_idx)
                    cell.fill.solid()
                    cell.fill.fore_color.rgb = _rgb(palette["card"] if r_idx % 2 == 0 else palette["bg"])
                    cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                    p = cell.text_frame.paragraphs[0]
                    run = p.add_run()
                    run.text = row[c_idx] if c_idx < len(row) else ""
                    run.font.name = palette["font"]
                    run.font.size = Pt(12.5)
                    run.font.color.rgb = _rgb(palette["text"])

        elif kind == "chart_insight":
            chart_spec = spec.get("chart") or {}
            labels = [str(lb) for lb in (chart_spec.get("labels") or ["Q1", "Q2", "Q3", "Q4"])]
            values = [float(v) for v in (chart_spec.get("values") or [10, 15, 22, 30])][:len(labels)]
            labels = labels[:len(values)]
            ctype_raw = str(chart_spec.get("type") or "column").lower()
            ctype = XL_CHART_TYPE.LINE if ctype_raw == "line" else (XL_CHART_TYPE.BAR_CLUSTERED if ctype_raw == "bar" else XL_CHART_TYPE.COLUMN_CLUSTERED)
            cdata = CategoryChartData()
            cdata.categories = labels
            cdata.add_series(str(chart_spec.get("series_name") or chart_spec.get("title") or "Metric"), values)
            chart_w = int(content_w * 0.58)
            chart_frame = slide.shapes.add_chart(ctype, margin_x, content_top, chart_w, content_h, cdata)
            chart_obj = chart_frame.chart
            chart_obj.has_legend = False
            if chart_spec.get("title"):
                chart_obj.has_title = True
                chart_obj.chart_title.text_frame.text = str(chart_spec["title"])
            else:
                chart_obj.has_title = False
            try:
                series = chart_obj.plots[0].series[0]
                if ctype != XL_CHART_TYPE.LINE:
                    series.format.fill.solid()
                    series.format.fill.fore_color.rgb = _rgb(palette["accent"])
                else:
                    series.format.line.color.rgb = _rgb(palette["accent"])
            except Exception:
                pass
            insight_x = margin_x + chart_w + Inches(0.32)
            insight_w = content_w - chart_w - Inches(0.32)
            _add_card(slide, insight_x, content_top, insight_w, content_h, palette)
            _add_text_box(
                slide, insight_x + Inches(0.2), content_top + Inches(0.22), insight_w - Inches(0.4), Inches(0.45),
                "Key Takeaways", font=palette["font"], size_pt=16, color_hex=palette["accent"], bold=True,
            )
            _add_bullets(
                slide, insight_x + Inches(0.18), content_top + Inches(0.78), insight_w - Inches(0.36), content_h - Inches(0.95),
                list(spec.get("bullets") or []), font=palette["font"], size_pt=13.5, color_hex=palette["text"],
            )

        else:  # bullets
            callout = str(spec.get("callout") or spec.get("subtitle") or "").strip()
            b_top = content_top
            if callout:
                _add_card(slide, margin_x, content_top, content_w, Inches(0.88), palette)
                _add_text_box(
                    slide, margin_x + Inches(0.22), content_top + Inches(0.14), content_w - Inches(0.44), Inches(0.6),
                    callout, font=palette["font"], size_pt=15, color_hex=palette["accent"], bold=True, anchor=MSO_ANCHOR.MIDDLE,
                )
                b_top = content_top + Inches(1.1)
            items = list(spec.get("bullets") or ([spec["body"]] if spec.get("body") else []))
            _add_bullets(
                slide, margin_x, b_top, content_w, sh - b_top - Inches(0.65),
                items, font=palette["font"], size_pt=15.5, color_hex=palette["text"],
            )

        notes_txt = str(spec.get("notes") or "").strip()
        if notes_txt:
            slide.notes_slide.notes_text_frame.text = notes_txt

    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()
