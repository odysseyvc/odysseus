---
name: artifact-studio
description: Creating, editing, redlining, and QA-checking PDFs, PowerPoint slide decks, Word documents, and Excel financial models. Use whenever asked to make a report, memo, 1-pager, tear sheet, pitch or board deck, spreadsheet model, tracked-changes DOCX redline, or edit an existing presentation/document.
---

# Artifact Studio

Choose the right tool and compiler for each deliverable, verify layout and formulas deterministically before sending, and preserve version lineage (`parent_id`).

## Tool Selection by Format

1. **PDFs (IC memos, reports, 1-pagers, LP updates, tear sheets, comparison briefs)**
   - Use **`render_pdf`** (never raw ReportLab coordinates).
   - Default `engine="auto"` uses **Typst** for clean Markdown reports/tables/memos (fast, sharp pagination, running page numbers).
   - Use `html` (which renders via headless Chromium) when custom CSS grids or KPI card layouts are needed, or `typst` directly for complex multi-page typesetting.
   - Choose a cohesive `theme` (`executive`, `memo`, `tearsheet`, `clean`), set `parent_id` when producing v2/v3 revisions, and confirm QA reports 0 issues.

2. **PowerPoint Decks (`.pptx`)**
   - For structured 16:9 presentations, prefer **`build_deck`** with cohesive primitives: `cover`, `section`, `kpi_row`, `two_col`, `three_cards`, `table`, `bullets`, and `chart_insight`. Keep each slide focused (one clear takeaway headline, concise bullets, clean tables/charts). Set `use_template=true` to inherit the owner's brand template when saved; set `preview_pdf=true` if the owner wants a phone-friendly preview PDF alongside the `.pptx`.
   - When you need bespoke custom visuals or bespoke multi-series Matplotlib charts embedded in slides, use **`run_code(..., look=True)`** so LibreOffice + 150-DPI visual QA + layout lints inspect every slide before running a second time without `look` to deliver.

3. **Surgical Edits & Tracked-Changes Redlining**
   - **Updating an existing deck or legal/contract `.docx`:** NEVER regenerate from scratch if master slides, logos, or existing clauses matter. Call **`edit_artifact(file_id=...)`**:
     - `.pptx`: pass `edits` (`replace_text`, `set_title`, `set_notes`, `delete_slide`).
     - `.docx`: pass `redlines` (`[{find, replace}]`) to insert authentic OOXML tracked changes (`w:del` / `w:ins`) with attribution.

4. **Excel Models (`.xlsx`) & Charts**
   - Write real Excel formulas (`=SUM()`, `=XIRR()`, `=INDEX/MATCH`), and never hardcode derived numbers.
   - Run **`run_code(..., look=True)`** on `.xlsx` artifacts so LibreOffice Calc recalculates all formulas, audits every cell for `#REF!`, `#DIV/0!`, `#VALUE!`, `#NAME?`, `#N/A`, `#NUM!`, and renders 150-DPI previews before sending without `look`.

5. **Final QA Gate**
   - Before referencing any generated `.pptx`, `.pdf`, or `.xlsx` as final, run **`inspect_artifact(file_id=...)`** (or `look=True` in `run_code`) and fix any reported overlap, boundary overflow, empty slide, blank page, or formula error.
