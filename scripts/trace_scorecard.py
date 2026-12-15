"""Print a 7-day Langfuse latency & reliability scorecard from `.env`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from odysseus.config import read_env_file
from odysseus.kernel.scorecard import (
    compute_journal_scorecard,
    fetch_live_scorecard,
    format_journal_scorecard,
    format_scorecard,
    generate_regression_stubs,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Show live Langfuse or journal scorecard for Odysseus.")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    parser.add_argument("--journal", type=Path, default=None, help="Optional JSONL journal path to summarize locally")
    parser.add_argument("--emit-regressions", type=Path, default=None, help="Write pytest regression stubs from journal failures")
    args = parser.parse_args()

    if args.journal is not None:
        records = []
        if args.journal.exists():
            for line in args.journal.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        records.append(rec)
                except json.JSONDecodeError:
                    continue
        report = compute_journal_scorecard(records, days=args.days)
        print(format_journal_scorecard(report, days=args.days))
        if args.emit_regressions is not None:
            args.emit_regressions.parent.mkdir(parents=True, exist_ok=True)
            args.emit_regressions.write_text(generate_regression_stubs(report), encoding="utf-8")
            print(f"\nWrote regression stubs to {args.emit_regressions}")
        return 0

    env = read_env_file(ROOT / ".env")
    pub = env.get("LANGFUSE_PUBLIC_KEY", "").strip()
    sec = env.get("LANGFUSE_SECRET_KEY", "").strip()
    if not (pub and sec):
        print("LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are required in .env.")
        return 1
    host = (env.get("LANGFUSE_BASE_URL") or env.get("LANGFUSE_HOST") or "https://us.cloud.langfuse.com").strip()
    report = fetch_live_scorecard(host, pub, sec, days=args.days)
    print(format_scorecard(report, days=args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
