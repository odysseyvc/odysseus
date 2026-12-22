"""Generalist Cross-Document Truth & Contradiction Auditor (`CrossDocAuditor`).

Deterministically extracts and reconciles numbers, percentages, currencies, and
key dates across ANY bundle of documents (contracts, invoices, leases, bank
statements, contractor quotes, spreadsheets, pitch decks, or email threads):

  * Zero LLM math drift  canonicalizes `$2.4M` <-> `$2,400,000`, `135%`, and
                         ISO/prose dates with exact file + page/line/sheet citations
  * Contradiction flags  highlights cross-document mismatches exceeding `tolerance_pct`
                         with exact `delta_pct` and side-by-side citations
  * Corroborated vs 1x   separates verified multi-source facts from single-source claims
  * Trust Score (0..100) persists audit snapshots in `UnifiedDB` (`doc_audits`) for
                         interactive `document_audit_board` Living Micro-Apps
"""
from __future__ import annotations

import csv
from datetime import datetime
import io
import json
import re
import secrets
from typing import Any, Callable

from ..gate import ALLOW
from ..journal import Journal
from ..taint import Taint
from .db import UnifiedDB
from .registry import READ, CapabilityRegistry, CapabilitySpec

DOC_AUDIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS doc_audits (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    doc_count INTEGER NOT NULL DEFAULT 0,
    contradictions_count INTEGER NOT NULL DEFAULT 0,
    corroborated_count INTEGER NOT NULL DEFAULT 0,
    single_source_count INTEGER NOT NULL DEFAULT 0,
    trust_score INTEGER NOT NULL DEFAULT 70,
    report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_da_tenant_ts ON doc_audits(tenant_id, created_at DESC);
"""

PROMPT = (
    "Cross-document truth auditor. When reconciling 2+ files, contracts, invoices, spreadsheets, pitch decks, or emails "
    "for contradictions, math mismatches, or date conflicts, call `doc_audit_reconcile` for deterministic cell/line-cited "
    "verification before summarizing."
)

_PAGE_MARKER_RE = re.compile(r"(?:^|\b)(?:page|slide)\s+(\d{1,4})\b", re.I)
_CURRENCY_CLAIM_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9 &/\-]{1,36}?)\s*(?:[:=]|is|was|of|at|,|\|)\s*"
    r"(?P<sym>\$|₹|€|£|USD\s*|INR\s*|Rs\.?\s*)?(?P<num>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(?P<suf>[kmbKMB](?:illion|n)?\b)?(?P<pct>%)?",
)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_PROSE_DATE_1_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(20\d{2})\b")
_PROSE_DATE_2_RE = re.compile(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})\b")

_METRIC_ALIASES: tuple[tuple[str, str], ...] = (
    ("annual recurring revenue", "arr"),
    ("arr", "arr"),
    ("monthly recurring revenue", "mrr"),
    ("mrr", "mrr"),
    ("net revenue retention", "nrr"),
    ("nrr", "nrr"),
    ("gross revenue retention", "grr"),
    ("grr", "grr"),
    ("logo churn", "churn"),
    ("annual churn", "churn"),
    ("churn", "churn"),
    ("security deposit", "deposit"),
    ("deposit", "deposit"),
    ("monthly rent", "rent"),
    ("rent", "rent"),
    ("gross margin", "margin"),
    ("margin", "margin"),
    ("subtotal", "subtotal"),
    ("grand total", "total"),
    ("total amount", "total"),
    ("total", "total"),
    ("tax", "tax"),
    ("gst", "tax"),
    ("vat", "tax"),
    ("fee", "fee"),
    ("price", "price"),
    ("cost", "cost"),
    ("salary", "salary"),
    ("headcount", "headcount"),
    ("employees", "headcount"),
    ("burn rate", "burn"),
    ("burn", "burn"),
    ("runway", "runway"),
    ("discount", "discount"),
    ("balance", "balance"),
    ("valuation", "valuation"),
    ("pre-money", "pre_money"),
    ("post-money", "post_money"),
    ("revenue", "revenue"),
    ("cap", "cap"),
)
_DATE_LABELS: tuple[tuple[str, str], ...] = (
    ("effective date", "effective_date"),
    ("effective", "effective_date"),
    ("expiry date", "expiry_date"),
    ("expiration date", "expiry_date"),
    ("expires", "expiry_date"),
    ("renewal date", "renewal_date"),
    ("renewal", "renewal_date"),
    ("due date", "due_date"),
    ("payment due", "due_date"),
    ("start date", "start_date"),
    ("end date", "end_date"),
    ("closing date", "closing_date"),
    ("close date", "closing_date"),
    ("signed date", "signed_date"),
)
_KNOWN_METRIC_KEYS = frozenset(v for _, v in _METRIC_ALIASES)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _canon_metric(raw_label: str) -> str:
    low = " ".join(str(raw_label or "").lower().split()).strip(":- ,|")
    if not low:
        return ""
    for phrase, key in _METRIC_ALIASES:
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return key
    return ""


def _parse_number(num_s: str, suf: str) -> float | None:
    try:
        val = float(str(num_s).replace(",", ""))
    except ValueError:
        return None
    s = (suf or "").lower()
    if s.startswith("b"):
        val *= 1_000_000_000.0
    elif s.startswith("m"):
        val *= 1_000_000.0
    elif s.startswith("k"):
        val *= 1_000.0
    return val


def _extract_iso_date(text: str) -> str:
    m = _ISO_DATE_RE.search(text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m1 = _PROSE_DATE_1_RE.search(text)
    if m1:
        mo = _MONTH_MAP.get(m1.group(2).lower())
        if mo:
            return f"{m1.group(3)}-{mo:02d}-{int(m1.group(1)):02d}"
    m2 = _PROSE_DATE_2_RE.search(text)
    if m2:
        mo = _MONTH_MAP.get(m2.group(1).lower())
        if mo:
            return f"{m2.group(3)}-{mo:02d}-{int(m2.group(2)):02d}"
    return ""


def extract_metric_claims(source_name: str, text: str) -> list[dict[str, Any]]:
    """Extract canonicalized numeric/currency/percentage claims with page/line citations."""
    claims: list[dict[str, Any]] = []
    cur_page = ""
    for line_no, raw_line in enumerate(str(text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        pm = _PAGE_MARKER_RE.match(line)
        if pm and len(line) <= 24:
            cur_page = f"page {pm.group(1)}"
        loc = f"{cur_page}, line {line_no}" if cur_page else f"line {line_no}"
        # Support "Sheet!Row:" prefixed lines emitted by XLSX loader
        if "!" in line and ":" in line.split("!", 1)[1]:
            head, rest = line.split(":", 1)
            if len(head) <= 40:
                loc = head.strip()
                line = rest.strip()
        for m in _CURRENCY_CLAIM_RE.finditer(line):
            raw_lbl = m.group(1).strip()
            key = _canon_metric(raw_lbl)
            if not key:
                continue
            sym = (m.group("sym") or "").strip()
            pct = m.group("pct") or ""
            suf = m.group("suf") or ""
            if not sym and not pct and not suf and key not in ("headcount", "runway"):
                # Require explicit unit symbol/percent/suffix or unambiguous count key
                if "," not in m.group("num") and "." not in m.group("num"):
                    continue
            val = _parse_number(m.group("num"), suf)
            if val is None:
                continue
            unit = "percent" if pct else ("currency" if sym else ("count" if key in ("headcount", "runway") else "number"))
            # Avoid matching calendar years as dollar metrics
            if unit == "number" and 1990 <= val <= 2040 and float(val).is_integer():
                continue
            raw_val = f"{sym}{m.group('num')}{suf}{pct}".strip()
            claims.append({
                "key": key,
                "unit": unit,
                "value": round(val, 4),
                "raw": raw_val,
                "source": source_name,
                "location": loc,
                "excerpt": line[:140],
            })
    return claims


def extract_date_claims(source_name: str, text: str) -> list[dict[str, Any]]:
    """Extract canonicalized labelled dates (`YYYY-MM-DD`) with page/line citations."""
    claims: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(str(text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        iso = _extract_iso_date(line)
        if not iso:
            continue
        for phrase, key in _DATE_LABELS:
            if phrase in low:
                claims.append({
                    "key": key,
                    "unit": "date",
                    "value": iso,
                    "raw": iso,
                    "source": source_name,
                    "location": f"line {line_no}",
                    "excerpt": line[:140],
                })
                break
    return claims


def reconcile_documents(
    docs: list[dict[str, str]],
    *,
    tolerance_pct: float = 2.0,
) -> dict[str, Any]:
    """Deterministically reconcile extracted metrics and dates across 2+ documents."""
    tol = max(0.0, float(tolerance_pct))
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for idx, d in enumerate(docs or [], start=1):
        sname = str(d.get("name") or f"doc_{idx}").strip()[:80]
        content = str(d.get("text") or "")
        for cl in extract_metric_claims(sname, content):
            grouped.setdefault((cl["key"], cl["unit"]), []).append(cl)
        for dl in extract_date_claims(sname, content):
            grouped.setdefault((dl["key"], "date"), []).append(dl)

    contradictions: list[dict[str, Any]] = []
    corroborated: list[dict[str, Any]] = []
    single_source: list[dict[str, Any]] = []

    for (key, unit), items in sorted(grouped.items()):
        # Keep the first occurrence per distinct source to avoid intra-doc noise
        by_source: dict[str, dict[str, Any]] = {}
        for it in items:
            by_source.setdefault(it["source"], it)
        distinct = list(by_source.values())
        if len(distinct) < 2:
            single_source.append({
                "metric": key,
                "unit": unit,
                "status": "Single-Source",
                "sources": distinct,
                "delta_pct": 0.0,
            })
            continue

        if unit == "date":
            vals = {str(x["value"]) for x in distinct}
            entry = {"metric": key, "unit": unit, "sources": distinct, "delta_pct": 100.0 if len(vals) > 1 else 0.0}
            if len(vals) > 1:
                entry["status"] = "Contradicted"
                contradictions.append(entry)
            else:
                entry["status"] = "Corroborated"
                corroborated.append(entry)
        else:
            nums = [float(x["value"]) for x in distinct]
            hi, lo = max(nums), min(nums)
            denom = max(abs(hi), abs(lo), 1e-9)
            delta_pct = round(abs(hi - lo) / denom * 100.0, 2)
            entry = {"metric": key, "unit": unit, "sources": distinct, "delta_pct": delta_pct}
            if delta_pct > tol:
                entry["status"] = "Contradicted"
                contradictions.append(entry)
            else:
                entry["status"] = "Corroborated"
                corroborated.append(entry)

    if contradictions:
        trust_score = max(0, min(100, 100 - 25 * len(contradictions) + min(15, 3 * len(corroborated))))
    elif corroborated:
        trust_score = 100
    else:
        trust_score = 70

    lines = [
        f"## Cross-Document Audit ({len(docs)} documents)",
        f"- **Trust Score:** **{trust_score}/100** | Contradictions: **{len(contradictions)}** | "
        f"Corroborated: **{len(corroborated)}** | Single-Source: **{len(single_source)}**",
    ]
    if contradictions:
        lines.append("\n### Contradictions Detected")
        for c in contradictions:
            cites = " vs ".join(f"`{s['source']}` ({s['location']}): **{s['raw']}**" for s in c["sources"])
            lines.append(f"- **{c['metric']}** (delta {c['delta_pct']}%): {cites}")
    if corroborated:
        lines.append("\n### Corroborated Across Sources")
        for c in corroborated:
            cites = ", ".join(f"`{s['source']}` ({s['raw']})" for s in c["sources"])
            lines.append(f"- **{c['metric']}**: {cites}")

    return {
        "doc_count": len(docs),
        "trust_score": trust_score,
        "contradictions": contradictions,
        "corroborated": corroborated,
        "single_source": single_source,
        "markdown": "\n".join(lines),
    }


class CrossDocAuditor:
    """Persistent generalist cross-document contradiction & citation auditor."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        shelf: Any = None,
        taint: Taint | None = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._shelf = shelf
        self._taint = taint
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(DOC_AUDIT_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _load_shelf_doc(self, file_id: str) -> dict[str, str] | None:
        if self._shelf is None:
            return None
        entry = self._shelf.get(str(file_id).strip())
        if entry is None:
            return None
        name = str(entry.get("name") or file_id)
        text = str(entry.get("text") or "").strip()
        if not text and entry.get("kept"):
            raw = self._shelf.data(entry)
            if raw:
                low = name.lower()
                if low.endswith(".xlsx"):
                    try:
                        import openpyxl
                        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
                        rows_out: list[str] = []
                        for sname in wb.sheetnames[:8]:
                            ws = wb[sname]
                            for r_idx, row in enumerate(ws.iter_rows(max_row=80, values_only=True), start=1):
                                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                                if vals:
                                    rows_out.append(f"{sname}!R{r_idx}: " + ": ".join(vals[:4]))
                        text = "\n".join(rows_out)
                    except Exception:
                        text = ""
                elif low.endswith(".csv"):
                    try:
                        reader = csv.reader(io.StringIO(raw.decode("utf-8", errors="replace")))
                        lines: list[str] = []
                        for i, r in enumerate(reader, start=1):
                            if i > 120:
                                break
                            parts = [c.strip() for c in r if c.strip()]
                            if not parts:
                                continue
                            # Rejoin unquoted comma-separated thousands (e.g. "$4", "500" -> "$4,500")
                            merged: list[str] = []
                            for tok in parts:
                                if merged and re.fullmatch(r"\d{3}(?:\.\d+)?%?", tok) and re.search(r"\d$", merged[-1]):
                                    merged[-1] = merged[-1] + "," + tok
                                else:
                                    merged.append(tok)
                            lines.append(f"row {i}: " + ": ".join(merged[:4]))
                        text = "\n".join(lines)
                    except Exception:
                        text = ""
                else:
                    text = raw.decode("utf-8", errors="replace")[:30_000]
        return {"name": name, "text": text} if text else None

    def audit(
        self,
        title: str = "Document Audit",
        *,
        documents: list[dict[str, str]] | None = None,
        file_ids: list[str] | None = None,
        tolerance_pct: float = 2.0,
    ) -> dict[str, Any]:
        loaded: list[dict[str, str]] = []
        for d in (documents or []):
            if isinstance(d, dict) and str(d.get("text") or "").strip():
                loaded.append({"name": str(d.get("name") or f"doc_{len(loaded)+1}"), "text": str(d["text"])})
        for fid in (file_ids or []):
            doc = self._load_shelf_doc(str(fid))
            if doc is not None:
                loaded.append(doc)
        if not loaded:
            raise ValueError("Provide at least one document in `documents` or valid kept `file_ids`.")

        report = reconcile_documents(loaded, tolerance_pct=tolerance_pct)
        aid = "aud_" + secrets.token_hex(4)
        clean_title = " ".join(str(title or "Document Audit").split())[:120]
        report["id"] = aid
        report["title"] = clean_title
        report["created_at"] = self._stamp()

        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO doc_audits("
                "id, tenant_id, title, doc_count, contradictions_count, corroborated_count, single_source_count, trust_score, report_json, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    aid, self._tid, clean_title, report["doc_count"],
                    len(report["contradictions"]), len(report["corroborated"]), len(report["single_source"]),
                    report["trust_score"], json.dumps(report, ensure_ascii=False), report["created_at"],
                ),
            )
            self._db._conn.commit()
        if self._taint is not None:
            self._taint.saw("cross-document audit report")
        self._journal.write(
            "doc_audit",
            action="reconcile",
            id=aid,
            docs=report["doc_count"],
            contradictions=len(report["contradictions"]),
            trust_score=report["trust_score"],
        )
        return report

    def recent_audits(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            rows = conn.execute(
                "SELECT report_json FROM doc_audits WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                (self._tid, max(1, min(25, int(limit)))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(json.loads(r["report_json"] or "{}"))
            except ValueError:
                continue
        return out

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _reconcile(args: dict[str, Any]) -> dict[str, Any]:
            try:
                rep = self.audit(
                    str(args.get("title") or "Document Audit"),
                    documents=args.get("documents") if isinstance(args.get("documents"), list) else None,
                    file_ids=args.get("file_ids") if isinstance(args.get("file_ids"), list) else None,
                    tolerance_pct=float(args.get("tolerance_pct") or 2.0),
                )
            except ValueError as exc:
                return _err(str(exc))
            return _ok(rep["markdown"])

        registry.register(CapabilitySpec(
            name="doc_audit_reconcile",
            description=(
                "Deterministically audit and reconcile 2+ documents (inline text or kept `file_ids` including CSV/XLSX/TXT) "
                "for numeric, percentage, currency, and date contradictions with exact file/page/line/cell citations."
            ),
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "documents": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}, "text": {"type": "string"}},
                            "required": ["name", "text"],
                        },
                    },
                    "file_ids": {"type": "array", "items": {"type": "string"}},
                    "tolerance_pct": {"type": "number", "description": "Allowed numeric tolerance % before flagging contradiction (default 2.0)."},
                },
            },
            handler=_reconcile,
            risk=READ,
            decide=ALLOW,
            taint_ingress="cross-document audit report",
        ))
