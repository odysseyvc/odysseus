"""SOTA Artifact Studio: publication-grade HTML/Chromium PDF rendering, deterministic layout linters, and WhatsApp compression.

Handles:
  - ``render_pdf``: turns clean Markdown or HTML into publication-grade A4/Letter PDFs via Playwright Chromium.
  - ``inspect_artifact``: runs deterministic QA linters on kept PPTX/PDF/XLSX files (empty slides, shape overflows,
    text overlaps, placeholders, tiny fonts, blank PDF pages, and Excel formula errors).
  - ``optimize_for_delivery``: safely compresses oversized PPTX/PDF binaries to stay below Vobiz WhatsApp's 16 MB ceiling.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import io
import mimetypes
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable

from .journal import Journal

PDF_MAX_BYTES = 15_500_000
THEMES: dict[str, dict[str, str]] = {
    "executive": {
        "accent": "#1B365D",
        "accent_soft": "#EEF3F9",
        "border": "#D6DFE9",
        "bg": "#FFFFFF",
        "text": "#18212D",
        "muted": "#5A6877",
        "font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
        "heading_font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
    },
    "memo": {
        "accent": "#2C3E50",
        "accent_soft": "#F4F6F8",
        "border": "#D9E0E6",
        "bg": "#FFFFFF",
        "text": "#1D242B",
        "muted": "#5C6773",
        "font": "'Source Serif 4', Georgia, 'Times New Roman', serif",
        "heading_font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
    },
    "tearsheet": {
        "accent": "#0F5132",
        "accent_soft": "#ECF5F0",
        "border": "#CFE3D8",
        "bg": "#FFFFFF",
        "text": "#17201B",
        "muted": "#52665B",
        "font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
        "heading_font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
    },
    "clean": {
        "accent": "#111827",
        "accent_soft": "#F3F4F6",
        "border": "#E5E7EB",
        "bg": "#FFFFFF",
        "text": "#111827",
        "muted": "#6B7280",
        "font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
        "heading_font": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
    },
}

_FORMULA_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
_PLACEHOLDER_PATTERNS = ("click to add", "[tbd]", "lorem ipsum", "{{")


def _markdown_to_html(md_text: str) -> str:
    text = str(md_text or "").strip()
    if not text:
        return ""
    try:
        import markdown as md_lib
        return md_lib.markdown(
            text,
            extensions=["tables", "fenced_code", "sane_lists", "nl2br"],
            output_format="html5",
        )
    except Exception:
        pass
    out: list[str] = []
    for block in re.split(r"\n{2,}", text):
        b = block.strip()
        if not b:
            continue
        if b.startswith("### "):
            out.append(f"<h3>{html_lib.escape(b[4:].strip())}</h3>")
        elif b.startswith("## "):
            out.append(f"<h2>{html_lib.escape(b[3:].strip())}</h2>")
        elif b.startswith("# "):
            out.append(f"<h1>{html_lib.escape(b[2:].strip())}</h1>")
        else:
            lines = [ln.strip() for ln in b.splitlines() if ln.strip()]
            if all(ln.startswith(("- ", "* ")) for ln in lines):
                items = "".join(f"<li>{html_lib.escape(ln[2:].strip())}</li>" for ln in lines)
                out.append(f"<ul>{items}</ul>")
            else:
                out.append("<p>" + "<br>".join(html_lib.escape(ln) for ln in lines) + "</p>")
    return "\n".join(out)


def build_pdf_html(
    title: str,
    *,
    markdown_text: str = "",
    html_body: str = "",
    theme: str = "executive",
    subtitle: str = "",
    footer: str = "",
) -> str:
    """Wrap Markdown or HTML content into a self-contained, print-polished HTML document."""
    t = THEMES.get(str(theme or "executive").strip().lower(), THEMES["executive"])
    body_html = str(html_body or "").strip() or _markdown_to_html(markdown_text)
    safe_title = html_lib.escape(str(title or "Document").strip())
    safe_sub = html_lib.escape(str(subtitle or "").strip())
    safe_footer = html_lib.escape(str(footer or "").strip())
    sub_block = f'<p class="doc-subtitle">{safe_sub}</p>' if safe_sub else ""
    foot_block = f'<div class="doc-footer">{safe_footer}</div>' if safe_footer else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{safe_title}</title>
<style>
  @page {{
    size: A4;
    margin: 18mm 16mm 18mm 16mm;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: {t['bg']};
    color: {t['text']};
    font-family: {t['font']};
    font-size: 10.5pt;
    line-height: 1.5;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  @media screen {{
    body {{
      padding: 46px 52px;
      max-width: 794px;
      margin: 0 auto;
    }}
  }}
  .doc-header {{
    border-bottom: 2px solid {t['accent']};
    padding-bottom: 10px;
    margin-bottom: 18px;
  }}
  .doc-title {{
    margin: 0;
    font-family: {t['heading_font']};
    font-size: 20pt;
    font-weight: 700;
    color: {t['accent']};
    letter-spacing: -0.01em;
    line-height: 1.2;
  }}
  .doc-subtitle {{
    margin: 5px 0 0 0;
    font-size: 10pt;
    color: {t['muted']};
  }}
  h1, h2, h3 {{
    font-family: {t['heading_font']};
    color: {t['accent']};
    break-after: avoid;
    page-break-after: avoid;
  }}
  h1 {{ font-size: 15pt; margin: 18px 0 8px 0; }}
  h2 {{ font-size: 12.5pt; margin: 16px 0 6px 0; border-bottom: 1px solid {t['border']}; padding-bottom: 3px; }}
  h3 {{ font-size: 11pt; margin: 12px 0 4px 0; }}
  p {{ margin: 0 0 9px 0; orphans: 3; widows: 3; }}
  ul, ol {{ margin: 4px 0 10px 0; padding-left: 20px; }}
  li {{ margin-bottom: 3px; }}
  blockquote {{
    margin: 10px 0;
    padding: 8px 12px;
    border-left: 3px solid {t['accent']};
    background: {t['accent_soft']};
    color: {t['text']};
    break-inside: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 10px 0 14px 0;
    font-size: 9.5pt;
    font-variant-numeric: tabular-nums;
  }}
  thead {{ display: table-header-group; }}
  tr {{ break-inside: avoid; page-break-inside: avoid; }}
  th {{
    background: {t['accent']};
    color: #FFFFFF;
    text-align: left;
    font-weight: 600;
    padding: 6px 8px;
    border: 1px solid {t['accent']};
  }}
  td {{
    padding: 6px 8px;
    border: 1px solid {t['border']};
    vertical-align: top;
  }}
  tbody tr:nth-child(even) td {{
    background: {t['accent_soft']};
  }}
  code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 9pt;
    background: {t['accent_soft']};
    padding: 1px 4px;
    border-radius: 3px;
  }}
  pre {{
    background: {t['accent_soft']};
    border: 1px solid {t['border']};
    padding: 10px;
    border-radius: 4px;
    overflow-x: auto;
    font-size: 8.5pt;
    break-inside: avoid;
  }}
  pre code {{ background: none; padding: 0; }}
  hr {{ border: 0; border-top: 1px solid {t['border']}; margin: 14px 0; }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 10px;
    margin: 10px 0 14px 0;
    break-inside: avoid;
  }}
  .kpi-card {{
    background: {t['accent_soft']};
    border: 1px solid {t['border']};
    border-radius: 6px;
    padding: 9px 11px;
  }}
  .doc-footer {{
    margin-top: 18px;
    padding-top: 8px;
    border-top: 1px solid {t['border']};
    font-size: 8.5pt;
    color: {t['muted']};
  }}
</style>
</head>
<body>
  <header class="doc-header">
    <h1 class="doc-title">{safe_title}</h1>
    {sub_block}
  </header>
  <main>
    {body_html}
  </main>
  {foot_block}
</body>
</html>"""


async def render_html_to_pdf(
    html: str,
    *,
    landscape: bool = False,
    page_format: str = "A4",
    margin_mm: int = 16,
) -> bytes:
    """Render self-contained HTML into crisp PDF bytes via headless Playwright Chromium."""
    from playwright.async_api import async_playwright

    margin_css = f"{max(6, int(margin_mm))}mm"
    header_tpl = '<div style="font-size:8px;"></div>'
    footer_tpl = (
        '<div style="width:100%;font-size:8px;color:#6B7280;text-align:right;padding:0 16mm;">'
        'Page <span class="pageNumber"></span> of <span class="totalPages"></span></div>'
    )
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        try:
            page = await browser.new_page()
            await page.set_content(html, wait_until="load")
            return await page.pdf(
                format=page_format or "A4",
                landscape=bool(landscape),
                print_background=True,
                display_header_footer=True,
                header_template=header_tpl,
                footer_template=footer_tpl,
                margin={"top": margin_css, "right": margin_css, "bottom": margin_css, "left": margin_css},
            )
        finally:
            await browser.close()


def _overlap_ratio(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    return inter / float(min(aw * ah, bw * bh))


def lint_pptx(data: bytes) -> list[str]:
    """Deterministically inspect a PowerPoint deck for blank slides, overflows, text overlaps, placeholders, and tiny text."""
    try:
        from pptx import Presentation
    except ImportError:
        return []
    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as e:
        return [f"Could not open PPTX ({type(e).__name__}: {str(e)[:120]})"]

    issues: list[str] = []
    sw = int(prs.slide_width or 12192000)
    sh = int(prs.slide_height or 6858000)
    tol = 91440  # ~0.1 inch margin tolerance
    slides = list(prs.slides)
    if not slides:
        return ["Presentation has 0 slides."]

    for idx, slide in enumerate(slides, 1):
        shapes = list(slide.shapes)
        non_empty_text: list[tuple[tuple[int, int, int, int], str]] = []
        has_visual = False
        for shp in shapes:
            stype = int(getattr(shp, "shape_type", 0) or 0)
            if getattr(shp, "has_table", False) or getattr(shp, "has_chart", False) or stype in (1, 3, 7, 13):
                # PICTURE(13), CHART(3), TABLE, or AUTO_SHAPE/EMBEDDED with fill/image counts as visual content if sized
                if stype == 13 or getattr(shp, "has_table", False) or getattr(shp, "has_chart", False):
                    has_visual = True
            box = (int(getattr(shp, "left", 0) or 0), int(getattr(shp, "top", 0) or 0),
                   int(getattr(shp, "width", 0) or 0), int(getattr(shp, "height", 0) or 0))
            if box[2] > 0 and box[3] > 0 and (box[2] * box[3]) < (0.9 * sw * sh):
                if box[0] < -tol or box[1] < -tol or (box[0] + box[2]) > (sw + tol) or (box[1] + box[3]) > (sh + tol):
                    issues.append(f"Slide {idx}: shape overflows slide boundaries.")
            if getattr(shp, "has_text_frame", False):
                txt = " ".join((shp.text_frame.text or "").split())
                if not txt:
                    continue
                low = txt.lower()
                for ph in _PLACEHOLDER_PATTERNS:
                    if ph in low:
                        issues.append(f"Slide {idx}: unreplaced placeholder text ({ph}).")
                        break
                if (box[2] * box[3]) < (0.75 * sw * sh):
                    non_empty_text.append((box, txt[:40]))
                if len(txt) > 20:
                    for para in shp.text_frame.paragraphs:
                        for run in para.runs:
                            sz = getattr(run.font, "size", None)
                            if sz is not None and sz.pt < 10.0:
                                issues.append(f"Slide {idx}: body text below 10pt ({sz.pt:.1f}pt).")
                                break
                        else:
                            continue
                        break
        if not non_empty_text and not has_visual:
            issues.append(f"Slide {idx}: slide appears completely empty.")
        for i in range(len(non_empty_text)):
            for j in range(i + 1, len(non_empty_text)):
                if _overlap_ratio(non_empty_text[i][0], non_empty_text[j][0]) > 0.15:
                    issues.append(
                        f"Slide {idx}: overlapping text boxes ({non_empty_text[i][1]!r} vs {non_empty_text[j][1]!r})."
                    )
                    break
    return list(dict.fromkeys(issues))[:20]


def lint_pdf(data: bytes) -> list[str]:
    """Deterministically inspect a PDF for 0 pages, blank pages, or WhatsApp size limit issues."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return []
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:
        return [f"Could not open PDF ({type(e).__name__}: {str(e)[:120]})"]

    issues: list[str] = []
    pages = list(reader.pages)
    if not pages:
        return ["PDF has 0 pages."]
    for idx, page in enumerate(pages, 1):
        txt = (page.extract_text() or "").strip()
        imgs = getattr(page, "images", None)
        has_img = bool(imgs and len(imgs) > 0)
        if not txt and not has_img:
            issues.append(f"Page {idx}: blank page (no text or images).")
    if len(data) > PDF_MAX_BYTES:
        issues.append(f"PDF is {len(data) / 1_048_576:.1f} MB (exceeds safe 15 MB WhatsApp limit before compression).")
    return issues[:20]


def lint_xlsx(data: bytes) -> list[str]:
    """Deterministically inspect an Excel workbook for empty sheets or formula errors."""
    try:
        import openpyxl
    except ImportError:
        return []
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as e:
        return [f"Could not open XLSX ({type(e).__name__}: {str(e)[:120]})"]

    issues: list[str] = []
    try:
        if not wb.sheetnames:
            return ["Workbook has 0 sheets."]
        non_empty = 0
        for sname in wb.sheetnames:
            ws = wb[sname]
            sheet_has_data = False
            for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                for c_idx, val in enumerate(row, 1):
                    if val is None or val == "":
                        continue
                    sheet_has_data = True
                    sval = str(val).strip()
                    if sval in _FORMULA_ERRORS:
                        issues.append(f"Sheet '{sname}' row {r_idx} col {c_idx}: formula error {sval}.")
                        if len(issues) >= 15:
                            return issues
            if sheet_has_data:
                non_empty += 1
        if non_empty == 0:
            issues.append("Workbook has no populated cells.")
    finally:
        wb.close()
    return issues


def lint_artifact(name: str, data: bytes) -> list[str]:
    low = str(name or "").lower()
    if low.endswith(".pptx"):
        return lint_pptx(data)
    if low.endswith(".pdf"):
        return lint_pdf(data)
    if low.endswith(".xlsx"):
        return lint_xlsx(data)
    return []


def artifact_summary(name: str, data: bytes) -> dict[str, Any]:
    """Structured inspection metrics + deterministic QA findings for one artifact."""
    low = str(name or "").lower()
    info: dict[str, Any] = {
        "name": name,
        "bytes": len(data),
        "mb": round(len(data) / 1_048_576, 2),
        "whatsapp_ready": len(data) <= PDF_MAX_BYTES,
        "issues": lint_artifact(name, data),
    }
    if low.endswith(".pptx"):
        try:
            from pptx import Presentation
            info["slides"] = len(Presentation(io.BytesIO(data)).slides)
        except Exception:
            pass
    elif low.endswith(".pdf"):
        try:
            from pypdf import PdfReader
            info["pages"] = len(PdfReader(io.BytesIO(data)).pages)
        except Exception:
            pass
    elif low.endswith(".xlsx"):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            info["sheets"] = list(wb.sheetnames)
            wb.close()
        except Exception:
            pass
    return info


def optimize_for_delivery(name: str, data: bytes, max_bytes: int = PDF_MAX_BYTES) -> tuple[bytes, bool]:
    """Safely compress oversized PPTX or PDF binaries to stay under WhatsApp/Vobiz's 16 MB ceiling."""
    if not data or len(data) <= max_bytes:
        return data, False
    low = str(name or "").lower()
    if low.endswith(".pptx"):
        try:
            from PIL import Image
            src = io.BytesIO(data)
            dst = io.BytesIO()
            with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
                for item in zin.infolist():
                    payload = zin.read(item.filename)
                    fn_low = item.filename.lower()
                    if fn_low.startswith("ppt/media/") and fn_low.endswith((".png", ".jpg", ".jpeg")) and len(payload) > 80_000:
                        try:
                            im = Image.open(io.BytesIO(payload))
                            if im.width > 1600:
                                new_h = max(1, round(im.height * 1600 / im.width))
                                im = im.resize((1600, new_h), Image.Resampling.LANCZOS)
                            buf = io.BytesIO()
                            if fn_low.endswith((".jpg", ".jpeg")):
                                im.convert("RGB").save(buf, format="JPEG", quality=76, optimize=True)
                            else:
                                im.save(buf, format="PNG", optimize=True)
                            if len(buf.getvalue()) < len(payload):
                                payload = buf.getvalue()
                        except Exception:
                            pass
                    zout.writestr(item, payload)
            compressed = dst.getvalue()
            if len(compressed) < len(data):
                return compressed, True
        except Exception:
            return data, False
    elif low.endswith(".pdf"):
        try:
            from pypdf import PdfReader, PdfWriter
            reader = PdfReader(io.BytesIO(data))
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
            for page in writer.pages:
                try:
                    page.compress_content_streams()
                except Exception:
                    pass
            out = io.BytesIO()
            writer.write(out)
            compressed = out.getvalue()
            if len(compressed) < len(data):
                return compressed, True
        except Exception:
            return data, False
    return data, False


def _safe_doc_name(title: str, ext: str, explicit: str = "") -> str:
    raw = str(explicit or "").strip() or str(title or "document").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")[:80] or "document"
    suffix = "." + ext.lstrip(".").lower()
    if not cleaned.lower().endswith(suffix):
        cleaned += suffix
    return cleaned


def _typst_escape(text: str) -> str:
    """Escape characters with special meaning in Typst markup while keeping clean inline text."""
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("#", "\\#")
        .replace("$", "\\$")
        .replace("<", "\\<")
        .replace(">", "\\>")
        .replace("@", "\\@")
    )


def _typst_inline(text: str) -> str:
    # Convert Markdown **bold** and *italic* safely after escaping Typst tokens.
    escaped = _typst_escape(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"*\1*", escaped)
    escaped = re.sub(r"`([^`]+)`", r"`\1`", escaped)
    return escaped


def _markdown_to_typst(md_text: str) -> str:
    lines = str(md_text or "").splitlines()
    out: list[str] = []
    in_code = False
    code_buf: list[str] = []
    table_rows: list[list[str]] = []

    def _flush_table() -> None:
        if not table_rows:
            return
        cols = max(len(r) for r in table_rows)
        body_rows = [r for r in table_rows if not all(re.fullmatch(r":?-{2,}:?", c.strip()) for c in r)]
        if not body_rows:
            table_rows.clear()
            return
        cells: list[str] = []
        for r_idx, row in enumerate(body_rows):
            padded = row + [""] * (cols - len(row))
            for val in padded[:cols]:
                txt = _typst_inline(val.strip())
                cells.append(f"[*{txt}*]" if r_idx == 0 else f"[{txt}]")
        out.append(f"#table(columns: {cols}, stroke: 0.5pt + rgb(\"#CBD5E1\"), fill: (_, y) => if y == 0 {{ rgb(\"#1B365D\") }} else if calc.odd(y) {{ rgb(\"#F4F7FA\") }} else {{ white }}, " + ", ".join(cells) + ")")
        # Style header text white cleanly using show rule before table
        out[-1] = "#{\n  show table.cell.where(y: 0): set text(fill: white, weight: \"bold\")\n  " + out[-1].lstrip("#") + "\n}"
        table_rows.clear()

    for raw in lines:
        s = raw.strip()
        if s.startswith("```"):
            _flush_table()
            if in_code:
                out.append("```\n" + "\n".join(code_buf) + "\n```")
                code_buf.clear()
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue
        if s.startswith("|") and s.endswith("|") and len(s) > 2:
            table_rows.append([c.strip() for c in s.strip("|").split("|")])
            continue
        _flush_table()
        if not s:
            out.append("")
        elif s.startswith("### "):
            out.append(f"=== {_typst_inline(s[4:].strip())}")
        elif s.startswith("## "):
            out.append(f"== {_typst_inline(s[3:].strip())}")
        elif s.startswith("# "):
            out.append(f"= {_typst_inline(s[2:].strip())}")
        elif s.startswith("---"):
            out.append("#line(length: 100%, stroke: 0.6pt + rgb(\"#CBD5E1\"))")
        elif s.startswith("> "):
            out.append(f"#block(fill: rgb(\"#F4F7FA\"), inset: 8pt, radius: 3pt, stroke: (left: 3pt + rgb(\"#1B365D\")))[{_typst_inline(s[2:].strip())}]")
        elif s.startswith(("- ", "* ")):
            out.append(f"- {_typst_inline(s[2:].strip())}")
        elif re.match(r"^\d+[.)]\s+", s):
            item = re.sub(r"^\d+[.)]\s+", "", s)
            out.append(f"+ {_typst_inline(item)}")
        else:
            out.append(_typst_inline(s))
    _flush_table()
    return "\n".join(out)


def build_typst_source(
    title: str,
    *,
    markdown_text: str = "",
    typst_source: str = "",
    theme: str = "executive",
    subtitle: str = "",
    footer: str = "",
    landscape: bool = False,
    page_format: str = "A4",
) -> str:
    """Wrap Markdown or native Typst markup into a cohesive, executive Typst document."""
    t = THEMES.get(str(theme or "executive").strip().lower(), THEMES["executive"])
    paper = "us-letter" if str(page_format or "A4").strip().lower() == "letter" else "a4"
    flipped = "true" if landscape else "false"
    body = str(typst_source or "").strip() or _markdown_to_typst(markdown_text)
    safe_title = _typst_escape(str(title or "Document").strip())
    safe_sub = _typst_escape(str(subtitle or "").strip())
    safe_foot = _typst_escape(str(footer or "").strip())
    sub_line = f"\n#text(size: 10pt, fill: rgb(\"{t['muted']}\"))[{safe_sub}]" if safe_sub else ""
    foot_left = safe_foot or safe_title
    return f"""#set page(
  paper: "{paper}",
  flipped: {flipped},
  margin: (x: 18mm, y: 18mm),
  footer: context [
    #set text(size: 8.5pt, fill: rgb("{t['muted']}"))
    {foot_left} #h(1fr) Page #counter(page).display("1 of 1", both: true)
  ],
)
#set text(size: 10.5pt, fill: rgb("{t['text']}"))
#set par(leading: 0.65em, justify: false)
#show heading.where(level: 1): it => block(above: 1.1em, below: 0.5em)[#text(size: 14pt, weight: "bold", fill: rgb("{t['accent']}"))[#it.body]]
#show heading.where(level: 2): it => block(above: 0.9em, below: 0.4em)[
  #text(size: 11.5pt, weight: "bold", fill: rgb("{t['accent']}"))[#it.body]
  #v(-4pt)
  #line(length: 100%, stroke: 0.5pt + rgb("{t['border']}"))
]

#block(below: 12pt)[
  #text(size: 19pt, weight: "bold", fill: rgb("{t['accent']}"))[{safe_title}]{sub_line}
  #v(4pt)
  #line(length: 100%, stroke: 1.5pt + rgb("{t['accent']}"))
]

{body}
"""


def render_typst_to_pdf(typst_src: str) -> bytes:
    """Compile Typst source synchronously to crisp PDF bytes."""
    import typst
    return bytes(typst.compile(typst_src.encode("utf-8")))


def convert_to_pdf_local(data: bytes, filename: str) -> bytes | None:
    """Convert an Office file (`.pptx`/`.docx`/`.xlsx`) to PDF when local LibreOffice ``soffice`` is available."""
    soffice = shutil.which("soffice")
    if not soffice or not data:
        return None
    safe_name = Path(str(filename or "doc.pptx")).name
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_in_path = Path(tmp) / safe_name
            tmp_in_path.write_bytes(data)
            res = subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp, str(tmp_in_path)],
                capture_output=True, timeout=60,
            )
            pdf_path = Path(tmp) / (tmp_in_path.stem + ".pdf")
            if res.returncode == 0 and pdf_path.exists():
                return pdf_path.read_bytes()
    except Exception:
        return None
    return None


class ArtifactStudio:
    """First-class tool suite for generating crisp PDFs/PPTXs, surgically editing/redlining files, and QA linting."""

    SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
        "render_pdf": (
            "Render a polished, publication-grade PDF from Markdown, HTML, or Typst using built-in executive print themes, "
            "run automated page QA checks, compress if needed, keep it on your shelf (with optional version lineage), and deliver to chat.",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Document title shown in the PDF header."},
                    "markdown": {"type": "string", "description": "Clean Markdown body (supports headings, tables, lists, blockquotes)."},
                    "html": {"type": "string", "description": "Optional custom HTML body when fine layout grids/KPI cards are needed (uses Chromium)."},
                    "typst": {"type": "string", "description": "Optional native Typst body for high-speed book-grade typesetting."},
                    "engine": {"type": "string", "enum": ["auto", "typst", "chromium"], "description": "PDF compiler ('auto' uses Typst for Markdown/Typst, Chromium for HTML)."},
                    "theme": {"type": "string", "enum": ["executive", "memo", "tearsheet", "clean"], "description": "Print design theme. Default: executive."},
                    "subtitle": {"type": "string", "description": "Optional subtitle/metadata line under the title."},
                    "footer": {"type": "string", "description": "Optional short footer line."},
                    "filename": {"type": "string", "description": "Optional output PDF filename (e.g. ic-memo-acme.pdf)."},
                    "parent_id": {"type": "string", "description": "Optional kept file id this revises (tracks v2/v3 versioning)."},
                    "landscape": {"type": "boolean", "description": "Set true for wide financial tables or tearsheets. Default false."},
                    "format": {"type": "string", "enum": ["A4", "Letter"], "description": "Paper size. Default A4."},
                    "deliver": {"type": "boolean", "description": "Send the finished PDF directly to the owner chat (default true)."},
                },
                "required": ["title"],
            },
        ),
        "build_deck": (
            "Build a polished 16:9 PowerPoint presentation (.pptx) using cohesive, overlap-free slide layouts "
            "(cover, section, kpi_row, two_col, three_cards, table, bullets, chart_insight), auto-lint every slide, "
            "optionally generate a mobile preview PDF, keep on your shelf, and deliver to the owner.",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Presentation title."},
                    "subtitle": {"type": "string", "description": "Cover subtitle (date, author, confidential)."},
                    "theme": {"type": "string", "enum": ["executive", "dark", "memo", "tearsheet"], "description": "Slide visual theme. Default: executive."},
                    "brand": {"type": "object", "description": "Optional brand overrides: {accent: '#hex', font: 'Name', firm: 'Footer text'}."},
                    "use_template": {"type": "boolean", "description": "Inherit the owner's saved deck template if one exists (default true)."},
                    "filename": {"type": "string", "description": "Optional .pptx filename."},
                    "parent_id": {"type": "string", "description": "Optional kept file id this revises (tracks v2/v3 versioning)."},
                    "preview_pdf": {"type": "boolean", "description": "Also send a mobile-friendly preview PDF summary alongside the .pptx (default false)."},
                    "deliver": {"type": "boolean", "description": "Send the deck directly to the owner chat (default true)."},
                    "slides": {
                        "type": "array",
                        "description": "Ordered slides. Each object requires `layout` (cover|section|kpi_row|two_col|three_cards|table|bullets|chart_insight) and `title`, plus layout fields (`kpis`, `left`/`right`, `cards`, `headers`/`rows`, `bullets`, `callout`, `chart`, `notes`).",
                        "items": {"type": "object"},
                    },
                },
                "required": ["title", "slides"],
            },
        ),
        "edit_artifact": (
            "Surgically update an existing kept .pptx or .docx file in place while preserving masters, logos, and formatting. "
            "Supports .pptx `edits` (replace_text, set_title, set_notes, delete_slide) and authentic OOXML tracked-changes `redlines` for .docx.",
            {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "Id of the kept .pptx or .docx file to edit."},
                    "edits": {"type": "array", "description": "For .pptx: [{op: 'replace_text'|'set_title'|'set_notes'|'delete_slide', slide?: int, find?: str, replace?: str, text?: str}].", "items": {"type": "object"}},
                    "redlines": {"type": "array", "description": "For .docx tracked changes: [{find: str, replace: str}].", "items": {"type": "object"}},
                    "author": {"type": "string", "description": "Tracked-changes author name for .docx redlines. Default: Odysseus."},
                    "deliver": {"type": "boolean", "description": "Send the updated v2 file directly to the owner chat (default true)."},
                },
                "required": ["file_id"],
            },
        ),
        "inspect_artifact": (
            "Run deterministic QA inspection on a kept document (.pptx, .pdf, .xlsx) by file id to catch empty slides, "
            "text overlaps, boundary overflows, unreplaced placeholders, tiny fonts, blank pages, or Excel formula errors.",
            {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "Id of the kept file from files_find or run_code."},
                },
                "required": ["file_id"],
            },
        ),
    }

    def __init__(
        self,
        *,
        shelf: Any,
        send_file: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
        journal: Journal | None = None,
        renderer: Callable[..., Awaitable[bytes]] | None = None,
    ):
        self._shelf = shelf
        self._send_file = send_file
        self._journal = journal
        self._renderer = renderer or render_html_to_pdf

    def handlers(self) -> dict[str, Any]:
        async def _store_and_deliver(
            data: bytes, name: str, *, origin: str, deliver_now: bool, parent_id: str = "",
        ) -> tuple[dict[str, Any] | None, bool, str]:
            data, compressed = optimize_for_delivery(name, data)
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            entry = (
                self._shelf.add(data, name, mime, len(data), source="artifact", origin=origin, parent_id=parent_id)
                if self._shelf is not None else None
            )
            delivery_note = ""
            if deliver_now and entry is not None and self._send_file is not None:
                problem = await self._send_file(entry)
                delivery_note = f" Delivery issue: {problem}." if problem else " Sent to the owner in chat."
            return entry, compressed, delivery_note

        async def render_pdf(args: dict[str, Any]) -> dict[str, Any]:
            title = str(args.get("title") or "").strip()
            md = str(args.get("markdown") or "").strip()
            html_body = str(args.get("html") or "").strip()
            typst_body = str(args.get("typst") or "").strip()
            engine = str(args.get("engine") or "auto").strip().lower()
            if not title:
                return {"content": [{"type": "text", "text": "render_pdf requires `title`."}], "is_error": True}
            if not md and not html_body and not typst_body:
                return {"content": [{"type": "text", "text": "render_pdf requires `markdown`, `html`, or `typst` content."}], "is_error": True}
            theme = str(args.get("theme") or "executive").strip().lower()
            subtitle = str(args.get("subtitle") or "")
            footer = str(args.get("footer") or "")
            landscape = args.get("landscape") is True
            page_format = str(args.get("format") or "A4")
            name = _safe_doc_name(title, "pdf", str(args.get("filename") or ""))

            use_typst = (engine == "typst" or bool(typst_body) or (engine == "auto" and not html_body))
            if self._renderer is not render_html_to_pdf and engine != "typst" and not typst_body:
                use_typst = False  # respect injected mock renderer in tests unless Typst requested explicitly

            pdf_bytes: bytes | None = None
            used_engine = "chromium"
            if use_typst and not html_body:
                try:
                    src = build_typst_source(
                        title, markdown_text=md, typst_source=typst_body, theme=theme,
                        subtitle=subtitle, footer=footer, landscape=landscape, page_format=page_format,
                    )
                    pdf_bytes = await asyncio.to_thread(render_typst_to_pdf, src)
                    used_engine = "typst"
                except Exception as e:
                    if engine == "typst" or typst_body:
                        if self._journal is not None:
                            self._journal.write("tool", name="render_pdf", ok=False, engine="typst", error=f"{type(e).__name__}: {str(e)[:160]}")
                        return {"content": [{"type": "text", "text": f"Typst PDF compile failed ({type(e).__name__}: {str(e)[:180]})."}], "is_error": True}
            if pdf_bytes is None:
                full_html = build_pdf_html(
                    title, markdown_text=md, html_body=html_body, theme=theme, subtitle=subtitle, footer=footer,
                )
                try:
                    pdf_bytes = await self._renderer(full_html, landscape=landscape, page_format=page_format)
                    used_engine = "chromium"
                except Exception as e:
                    if self._journal is not None:
                        self._journal.write("tool", name="render_pdf", ok=False, engine="chromium", error=f"{type(e).__name__}: {str(e)[:160]}")
                    return {"content": [{"type": "text", "text": f"Could not render PDF ({type(e).__name__}: {str(e)[:180]})."}], "is_error": True}

            summary = artifact_summary(name, pdf_bytes)
            entry, compressed, delivery_note = await _store_and_deliver(
                pdf_bytes, name, origin=f"rendered executive PDF ({used_engine})",
                deliver_now=args.get("deliver", True) is not False, parent_id=str(args.get("parent_id") or "").strip(),
            )
            if self._journal is not None:
                self._journal.write(
                    "tool", name="render_pdf", ok=True, engine=used_engine, bytes=len(pdf_bytes),
                    pages=summary.get("pages", 0), compressed=compressed, issues=len(summary.get("issues", ())),
                )
            issues = summary.get("issues") or []
            qa = "QA clean (0 issues)." if not issues else "QA notes: " + "; ".join(issues)
            fid = entry["id"] if entry is not None else "(unsaved)"
            ver = f" v{entry['version']}" if entry and entry.get("version") else ""
            return {
                "content": [{
                    "type": "text",
                    "text": f"Rendered {name}{ver} via {used_engine} (id {fid}, {summary.get('pages', '?')} pages, {summary['mb']} MB). {qa}{delivery_note}",
                }]
            }

        async def build_deck(args: dict[str, Any]) -> dict[str, Any]:
            from .slide_kit import build_deck_pptx

            title = str(args.get("title") or "").strip()
            slides = args.get("slides") or []
            if not title or not isinstance(slides, list) or not slides:
                return {"content": [{"type": "text", "text": "build_deck requires `title` and a non-empty `slides` list."}], "is_error": True}

            tpl_bytes: bytes | None = None
            if args.get("use_template", True) is not False and self._shelf is not None and hasattr(self._shelf, "templates"):
                tpl = self._shelf.templates().get("deck")
                if tpl is not None:
                    tpl_bytes = self._shelf.data(tpl)

            try:
                pptx_bytes = await asyncio.to_thread(
                    build_deck_pptx,
                    title,
                    slides,
                    subtitle=str(args.get("subtitle") or ""),
                    theme=str(args.get("theme") or "executive"),
                    brand=args.get("brand") if isinstance(args.get("brand"), dict) else None,
                    template_bytes=tpl_bytes,
                )
            except Exception as e:
                if self._journal is not None:
                    self._journal.write("tool", name="build_deck", ok=False, error=f"{type(e).__name__}: {str(e)[:160]}")
                return {"content": [{"type": "text", "text": f"Could not build deck ({type(e).__name__}: {str(e)[:180]})."}], "is_error": True}

            name = _safe_doc_name(title, "pptx", str(args.get("filename") or ""))
            deliver_now = args.get("deliver", True) is not False
            entry, compressed, delivery_note = await _store_and_deliver(
                pptx_bytes, name, origin="SlideKit 16:9 deck",
                deliver_now=deliver_now, parent_id=str(args.get("parent_id") or "").strip(),
            )
            summary = artifact_summary(name, pptx_bytes)

            preview_note = ""
            if args.get("preview_pdf") is True and deliver_now and self._send_file is not None:
                pdf_prev = await asyncio.to_thread(convert_to_pdf_local, pptx_bytes, name)
                if pdf_prev:
                    p_name = _safe_doc_name(title + "-preview", "pdf")
                    p_entry, _, p_prob = await _store_and_deliver(pdf_prev, p_name, origin="mobile deck preview", deliver_now=True)
                    if p_entry and not p_prob:
                        preview_note = f" Also sent mobile preview {p_name} (id {p_entry['id']})."

            if self._journal is not None:
                self._journal.write(
                    "tool", name="build_deck", ok=True, slides=summary.get("slides", 0),
                    bytes=len(pptx_bytes), compressed=compressed, issues=len(summary.get("issues", ())),
                )
            issues = summary.get("issues") or []
            qa = "QA clean (0 issues)." if not issues else "QA notes: " + "; ".join(issues)
            fid = entry["id"] if entry is not None else "(unsaved)"
            ver = f" v{entry['version']}" if entry and entry.get("version") else ""
            return {
                "content": [{
                    "type": "text",
                    "text": f"Built {name}{ver} ({summary.get('slides', '?')} slides, {summary['mb']} MB, id {fid}). {qa}{delivery_note}{preview_note}",
                }]
            }

        async def edit_artifact(args: dict[str, Any]) -> dict[str, Any]:
            from .ooxml_edit import edit_pptx_slides, redline_docx

            fid = str(args.get("file_id") or "").strip()
            entry = self._shelf.get(fid) if self._shelf is not None else None
            data = self._shelf.data(entry) if entry is not None else None
            if entry is None or data is None:
                return {"content": [{"type": "text", "text": f"No kept file found with id '{fid}'."}], "is_error": True}

            orig_name = str(entry.get("name") or "file")
            low = orig_name.lower()
            try:
                if low.endswith(".pptx"):
                    edits = args.get("edits") or []
                    if not edits:
                        return {"content": [{"type": "text", "text": "edit_artifact needs `edits` for a .pptx file."}], "is_error": True}
                    updated, changes = await asyncio.to_thread(edit_pptx_slides, data, edits)
                    detail = "; ".join(changes) or "no matching text found"
                elif low.endswith(".docx"):
                    redlines = args.get("redlines") or []
                    if not redlines:
                        return {"content": [{"type": "text", "text": "edit_artifact needs `redlines` for a .docx file."}], "is_error": True}
                    author = str(args.get("author") or "Odysseus").strip() or "Odysseus"
                    updated, count = await asyncio.to_thread(redline_docx, data, redlines, author=author)
                    detail = f"{count} tracked-change redline(s) applied"
                else:
                    return {"content": [{"type": "text", "text": "edit_artifact supports .pptx and .docx files."}], "is_error": True}
            except Exception as e:
                if self._journal is not None:
                    self._journal.write("tool", name="edit_artifact", ok=False, error=f"{type(e).__name__}: {str(e)[:160]}")
                return {"content": [{"type": "text", "text": f"Could not edit {orig_name} ({type(e).__name__}: {str(e)[:180]})."}], "is_error": True}

            new_entry, _, delivery_note = await _store_and_deliver(
                updated, orig_name, origin=f"edited from {fid}",
                deliver_now=args.get("deliver", True) is not False, parent_id=fid,
            )
            summary = artifact_summary(orig_name, updated)
            issues = summary.get("issues") or []
            qa = "QA clean (0 issues)." if not issues else "QA notes: " + "; ".join(issues)
            new_id = new_entry["id"] if new_entry is not None else "(unsaved)"
            ver = f" v{new_entry['version']}" if new_entry and new_entry.get("version") else ""
            if self._journal is not None:
                self._journal.write("tool", name="edit_artifact", ok=True, parent_id=fid, issues=len(issues))
            return {
                "content": [{
                    "type": "text",
                    "text": f"Updated {orig_name}{ver} (id {new_id}): {detail}. {qa}{delivery_note}",
                }]
            }

        async def inspect_artifact(args: dict[str, Any]) -> dict[str, Any]:
            fid = str(args.get("file_id") or "").strip()
            entry = self._shelf.get(fid) if self._shelf is not None else None
            data = self._shelf.data(entry) if entry is not None else None
            if entry is None or data is None:
                return {"content": [{"type": "text", "text": f"No kept file found with id '{fid}'."}], "is_error": True}
            summary = artifact_summary(entry.get("name", "file"), data)
            if self._journal is not None:
                self._journal.write("tool", name="inspect_artifact", ok=True, issues=len(summary["issues"]))
            ver = f" (v{entry['version']}, parent {entry.get('parent_id', '')})" if entry.get("version") else ""
            lines = [
                f"Artifact: {summary['name']}{ver} ({summary['mb']} MB, WhatsApp-ready: {'yes' if summary['whatsapp_ready'] else 'no — compress before sending'})"
            ]
            if "slides" in summary:
                lines.append(f"Slides: {summary['slides']}")
            if "pages" in summary:
                lines.append(f"Pages: {summary['pages']}")
            if "sheets" in summary:
                lines.append(f"Sheets: {', '.join(summary['sheets'])}")
            if summary["issues"]:
                lines.append("Issues found:\n" + "\n".join(f"- {iss}" for iss in summary["issues"]))
            else:
                lines.append("Layout/formula QA: CLEAN (0 issues found).")
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        return {
            "render_pdf": render_pdf,
            "build_deck": build_deck,
            "edit_artifact": edit_artifact,
            "inspect_artifact": inspect_artifact,
        }
