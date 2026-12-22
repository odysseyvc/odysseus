"""Print a 7-day Langfuse latency & reliability scorecard from `.env`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from odysseus.config import read_env_file
from odysseus.kernel.scorecard import (
    compute_journal_scorecard,
    fetch_live_scorecard,
    format_journal_scorecard,
    format_regression_report,
    format_scorecard,
    generate_regression_stubs,
    mine_regression_cases,
)


def _pull_vps_journal_tail(lines: int = 2000) -> list[dict]:
    vps_file = ROOT / "var" / "live" / "vps.txt"
    if not vps_file.exists():
        raise FileNotFoundError("var/live/vps.txt is required for --vps")
    cfg = {}
    for row in vps_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in row:
            k, v = row.split("=", 1)
            cfg[k.strip()] = v.strip()
    target = cfg.get("ODYSSEUS_VPS", "")
    key = cfg.get("ODYSSEUS_VPS_KEY", "")
    if not target:
        raise RuntimeError("ODYSSEUS_VPS missing in var/live/vps.txt")
    cmd = ["ssh"]
    if key:
        cmd.extend(["-i", str(Path(key).expanduser())])
    cmd.extend(["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", target, f"sudo tail -n {int(lines)} /srv/odysseus/data/journal.jsonl"])
    out = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace")
    records = []
    for line in out.splitlines():
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                records.append(rec)
        except json.JSONDecodeError:
            continue
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description="Show live Langfuse or journal scorecard for Odysseus.")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    parser.add_argument("--journal", type=Path, default=None, help="Optional JSONL journal path to summarize locally")
    parser.add_argument("--vps", action="store_true", help="Pull tail of live VPS journal read-only via var/live/vps.txt")
    parser.add_argument("--emit-regressions", type=Path, default=None, help="Write pytest regression stubs from journal failures")
    parser.add_argument("--mine-regressions", action="store_true", help="Print prioritized slow/error/WA-drop regression clusters")
    parser.add_argument("--generalist", action="store_true", help="Always print Generalist & Recovery counters line")
    args = parser.parse_args()

    if args.vps or args.journal is not None:
        if args.vps:
            records = _pull_vps_journal_tail()
        else:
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
        if args.generalist and not any(report.get(k) for k in ("receipts_recorded", "voice_sessions", "wa_131047_recovered", "wa_131049_recovered", "shadow_twin_errors")):
            print("- Generalist & Recovery: **0** receipts | **0** voice sessions | **0** 131047 recovered | **0** 131049 recovered | **0** shadow_twin errors")
        if args.mine_regressions:
            print("\n" + format_regression_report(mine_regression_cases(records, days=args.days), days=args.days))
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
