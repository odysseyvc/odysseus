"""Surgical OOXML Editors: in-place PPTX modification & authentic DOCX tracked-changes redlining.

Preserves original slide masters, corporate logos, fonts, styles, and headers/footers instead of
rebuilding documents from scratch.
"""
from __future__ import annotations

import copy
import io
import zipfile
from datetime import datetime, timezone
from typing import Any
import xml.etree.ElementTree as ET

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XML_NS = "http://www.w3.org/XML/1998/namespace"


def _w(tag: str) -> str:
    return f"{{{_W_NS}}}{tag}"


def _replace_in_text_frame(tf: Any, find: str, replace: str) -> int:
    count = 0
    for para in tf.paragraphs:
        runs = list(para.runs)
        if not runs:
            continue
        full = "".join(r.text or "" for r in runs)
        if find not in full:
            continue
        # First try per-run replacement to keep exact formatting per run
        run_hit = False
        for r in runs:
            if find in (r.text or ""):
                n = r.text.count(find)
                r.text = r.text.replace(find, replace)
                count += n
                run_hit = True
        if not run_hit:
            # Cross-run match: collapse replaced paragraph text into first run while keeping runs[0] font styling
            n = full.count(find)
            runs[0].text = full.replace(find, replace)
            for r in runs[1:]:
                r.text = ""
            count += n
    return count


def edit_pptx_slides(data: bytes, edits: list[dict[str, Any]]) -> tuple[bytes, list[str]]:
    """Apply surgical edits (``replace_text``, ``set_title``, ``set_notes``, ``delete_slide``) to a PPTX."""
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    log: list[str] = []

    for ed in edits or []:
        if not isinstance(ed, dict):
            continue
        op = str(ed.get("op") or "").strip().lower()
        slide_num = ed.get("slide")

        if op == "replace_text":
            find = str(ed.get("find") or "")
            rep = str(ed.get("replace") or "")
            if not find:
                continue
            targets = [prs.slides[int(slide_num) - 1]] if slide_num else list(prs.slides)
            hits = 0
            for slide in targets:
                for shp in slide.shapes:
                    if getattr(shp, "has_text_frame", False):
                        hits += _replace_in_text_frame(shp.text_frame, find, rep)
                    if getattr(shp, "has_table", False):
                        for row in shp.table.rows:
                            for cell in row.cells:
                                hits += _replace_in_text_frame(cell.text_frame, find, rep)
            log.append(f"replace_text({find!r} -> {rep!r}): {hits} replacement(s)")

        elif op == "set_title" and slide_num:
            slide = prs.slides[int(slide_num) - 1]
            new_txt = str(ed.get("text") or "")
            title_shp = slide.shapes.title
            if title_shp is None:
                title_shp = next((s for s in sorted(slide.shapes, key=lambda x: int(getattr(x, "top", 0) or 0))
                                  if getattr(s, "has_text_frame", False)), None)
            if title_shp is not None and getattr(title_shp, "has_text_frame", False):
                tf = title_shp.text_frame
                if tf.paragraphs and tf.paragraphs[0].runs:
                    tf.paragraphs[0].runs[0].text = new_txt
                    for r in tf.paragraphs[0].runs[1:]:
                        r.text = ""
                else:
                    tf.text = new_txt
                log.append(f"set_title(slide {slide_num})")

        elif op == "set_notes" and slide_num:
            slide = prs.slides[int(slide_num) - 1]
            slide.notes_slide.notes_text_frame.text = str(ed.get("text") or "")
            log.append(f"set_notes(slide {slide_num})")

        elif op == "delete_slide" and slide_num:
            idx = int(slide_num) - 1
            if 0 <= idx < len(prs.slides):
                sld_id = prs.slides._sldIdLst[idx]
                prs.part.drop_rel(sld_id.rId)
                prs.slides._sldIdLst.remove(sld_id)
                log.append(f"delete_slide({slide_num})")

    out = io.BytesIO()
    prs.save(out)
    return out.getvalue(), log


def _make_run(text: str, rpr: ET.Element | None = None, *, is_del: bool = False) -> ET.Element:
    run = ET.Element(_w("r"))
    if rpr is not None:
        run.append(copy.deepcopy(rpr))
    el = ET.SubElement(run, _w("delText" if is_del else "t"))
    el.set(f"{{{_XML_NS}}}space", "preserve")
    el.text = text
    return run


def redline_docx(
    data: bytes,
    replacements: list[dict[str, str]],
    *,
    author: str = "Odysseus",
) -> tuple[bytes, int]:
    """Apply authentic OOXML tracked changes (``w:del`` + ``w:ins``) to ``word/document.xml``."""
    ET.register_namespace("w", _W_NS)
    ET.register_namespace("r", "http://schemas.openxmlformats.org/officeDocument/2006/relationships")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    next_id = 1
    total_changes = 0

    src = io.BytesIO(data)
    with zipfile.ZipFile(src, "r") as zin:
        if "word/document.xml" not in zin.namelist():
            raise ValueError("Invalid DOCX: missing word/document.xml")
        doc_xml = zin.read("word/document.xml")
        root = ET.fromstring(doc_xml)

        pairs = [(str(r.get("find") or ""), str(r.get("replace") or "")) for r in (replacements or []) if isinstance(r, dict) and r.get("find")]

        for para in root.iter(_w("p")):
            children = list(para)
            for idx, child in enumerate(children):
                if child.tag != _w("r"):
                    continue
                t_els = child.findall(_w("t"))
                if not t_els:
                    continue
                r_text = "".join(t.text or "" for t in t_els)
                for find, repl in pairs:
                    if find not in r_text:
                        continue
                    rpr = child.find(_w("rPr"))
                    parts = r_text.split(find)
                    new_nodes: list[ET.Element] = []
                    for p_idx, seg in enumerate(parts):
                        if seg:
                            new_nodes.append(_make_run(seg, rpr, is_del=False))
                        if p_idx < len(parts) - 1:
                            del_el = ET.Element(_w("del"), {
                                _w("id"): str(next_id),
                                _w("author"): author,
                                _w("date"): now_iso,
                            })
                            next_id += 1
                            del_el.append(_make_run(find, rpr, is_del=True))
                            new_nodes.append(del_el)

                            if repl:
                                ins_el = ET.Element(_w("ins"), {
                                    _w("id"): str(next_id),
                                    _w("author"): author,
                                    _w("date"): now_iso,
                                })
                                next_id += 1
                                ins_el.append(_make_run(repl, rpr, is_del=False))
                                new_nodes.append(ins_el)
                            total_changes += 1

                    if new_nodes:
                        pos = list(para).index(child)
                        para.remove(child)
                        for offset, node in enumerate(new_nodes):
                            para.insert(pos + offset, node)
                    break  # move to next run after structural split

        updated_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        dst = io.BytesIO()
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                payload = updated_xml if item.filename == "word/document.xml" else zin.read(item.filename)
                zout.writestr(item, payload)
        return dst.getvalue(), total_changes
