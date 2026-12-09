"""Print a 7-day Langfuse latency & reliability scorecard from `.env`."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from odysseus.config import read_env_file
from odysseus.kernel.scorecard import fetch_live_scorecard, format_scorecard


def main() -> int:
    parser = argparse.ArgumentParser(description="Show live Langfuse trace scorecard for Odysseus.")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    args = parser.parse_args()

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
