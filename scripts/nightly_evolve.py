"""Automated Nightly Code-Evolution Runner (Stage B).

Pulls the last N days of live VPS or local journal logs, mines prioritized slow/error/delivery
regression clusters, emits ready-to-wire pytest regression stubs, and writes dated Markdown
and JSON reports under `var/reports/nightly/`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from odysseus.kernel.scorecard import (
    compute_journal_scorecard,
    format_journal_scorecard,
    format_regression_report,
    generate_regression_stubs,
    mine_regression_cases,
)
from scripts.trace_scorecard import _pull_vps_journal_tail


def _load_records(*, vps: bool, journal_path: Path | None, lines: int) -> list[dict[str, Any]]:
    if vps:
        return _pull_vps_journal_tail(lines=lines)
    if journal_path is None or not journal_path.exists():
        return []
    out: list[dict[str, Any]] = []
    for raw in journal_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def build_nightly_report(
    records: list[dict[str, Any]],
    *,
    days: int = 1,
    slow_threshold_s: float = 30.0,
    run_day: str = "",
) -> dict[str, Any]:
    """Compute scorecard, regression clusters, and pytest regression stubs from journal records."""
    day = run_day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    scorecard = compute_journal_scorecard(records, days=days)
    cases = mine_regression_cases(records, days=days, slow_threshold_s=slow_threshold_s)
    stubs = generate_regression_stubs(scorecard)
    markdown = "\n\n".join([
        f"# Odysseus Nightly Evolution Report — {day}",
        format_journal_scorecard(scorecard, days=days),
        format_regression_report(cases, days=days),
        "## Generated Pytest Stubs\n```python\n" + stubs.strip() + "\n```",
    ]) + "\n"
    return {
        "day": day,
        "days": days,
        "records_scanned": len(records),
        "scorecard": scorecard,
        "regressions": cases,
        "stubs": stubs,
        "markdown": markdown,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Mine live journal regressions and write nightly evolution report.")
    parser.add_argument("--days", type=int, default=1, help="Lookback window in days (default: 1)")
    parser.add_argument("--lines", type=int, default=3000, help="Journal lines to inspect (default: 3000)")
    parser.add_argument("--slow-s", type=float, default=30.0, help="Slow-turn threshold in seconds (default: 30)")
    parser.add_argument("--vps", action="store_true", help="Pull live journal tail read-only from VPS via var/live/vps.txt")
    parser.add_argument("--journal", type=Path, default=None, help="Local JSONL journal file for offline runs")
    parser.add_argument("--report-dir", type=Path, default=ROOT / "var" / "reports" / "nightly", help="Output report directory")
    parser.add_argument("--emit-stubs", type=Path, default=None, help="Optional path to also write raw pytest regression stubs")
    args = parser.parse_args()

    records = _load_records(vps=args.vps, journal_path=args.journal, lines=args.lines)
    report = build_nightly_report(records, days=args.days, slow_threshold_s=args.slow_s)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    md_path = args.report_dir / f"{report['day']}.md"
    json_path = args.report_dir / f"{report['day']}.json"
    md_path.write_text(report["markdown"], encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "day": report["day"],
                "days": report["days"],
                "records_scanned": report["records_scanned"],
                "scorecard": report["scorecard"],
                "regressions": report["regressions"],
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    if args.emit_stubs is not None:
        args.emit_stubs.parent.mkdir(parents=True, exist_ok=True)
        args.emit_stubs.write_text(report["stubs"], encoding="utf-8")

    sc = report["scorecard"]
    print(
        f"Nightly report written: {md_path} | tasks={sc.get('total_tasks', 0)} "
        f"ttft_p50={sc.get('ttft_p50_s', 0)}s p90={sc.get('p90_s', 0)}s "
        f"wa_delivery={sc.get('wa_delivery_rate_pct', 100.0)}% clusters={len(report['regressions'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
