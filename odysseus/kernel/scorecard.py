"""Live Langfuse Trace Scorecard aggregator for weekly latency & reliability audits."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Any


def _duration_s(obs: dict[str, Any]) -> float | None:
    st = str(obs.get("startTime") or "")
    et = str(obs.get("endTime") or "")
    if not (st and et):
        return None
    try:
        dt0 = datetime.fromisoformat(st.replace("Z", "+00:00"))
        dt1 = datetime.fromisoformat(et.replace("Z", "+00:00"))
        return max(0.0, (dt1 - dt0).total_seconds())
    except ValueError:
        return None


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil(pct * len(sorted_vals)) - 1)))
    return round(sorted_vals[idx], 2)


def compute_scorecard(
    observations: list[dict[str, Any]],
    scores: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute latency percentiles, slowest tools, errors, timeouts, and expired approvals."""
    task_durs: list[float] = []
    bg_runs = 0
    error_count = 0
    timeout_count = 0
    approval_expired_count = 0
    tool_stats: dict[str, list[float]] = {}

    for o in observations or []:
        name = str(o.get("name") or "")
        otype = str(o.get("type") or "").upper()
        dur = _duration_s(o)
        level = str(o.get("level") or "").upper()
        status_msg = str(o.get("statusMessage") or "")
        out_str = str(o.get("output") or "")

        if name == "task" and dur is not None:
            task_durs.append(dur)
        elif "ClaudeSDKClient" in name or name.startswith("llm.turn_"):
            if name.startswith("ClaudeAgentSDK"):
                bg_runs += 1
        elif otype == "TOOL" and dur is not None:
            short = name.rsplit("__", 1)[-1]
            tool_stats.setdefault(short, []).append(dur)

        if level == "ERROR":
            error_count += 1
        if "TimeoutError" in status_msg or "TimeoutError" in out_str:
            timeout_count += 1
        if "did not answer in time" in out_str or "approval timed out" in out_str.lower():
            approval_expired_count += 1

    for s in scores or []:
        if s.get("name") == "status" and s.get("stringValue") in ("error", "stuck"):
            error_count += 1

    task_durs.sort()
    slowest_tools = sorted(
        (
            {
                "tool": tname,
                "calls": len(durs),
                "avg_s": round(sum(durs) / len(durs), 2),
                "max_s": round(max(durs), 2),
            }
            for tname, durs in tool_stats.items()
        ),
        key=lambda row: (row["max_s"], row["avg_s"]),
        reverse=True,
    )[:5]

    return {
        "total_tasks": len(task_durs),
        "bg_runs": bg_runs,
        "p50_s": _percentile(task_durs, 0.50),
        "p95_s": _percentile(task_durs, 0.95),
        "max_s": round(max(task_durs), 2) if task_durs else 0.0,
        "slowest_tools": slowest_tools,
        "error_count": error_count,
        "timeout_count": timeout_count,
        "approval_expired_count": approval_expired_count,
    }


def format_scorecard(report: dict[str, Any], days: int = 7) -> str:
    """Render a compact scorecard for WhatsApp / CLI output."""
    lines = [
        f"**Trace Scorecard (last {days}d)**",
        f"- Interactive tasks: **{report.get('total_tasks', 0)}** | Background SDK spans: **{report.get('bg_runs', 0)}**",
        f"- Latency: p50 **{report.get('p50_s', 0)}s** | p95 **{report.get('p95_s', 0)}s** | max **{report.get('max_s', 0)}s**",
        f"- Reliability: **{report.get('error_count', 0)}** errors, **{report.get('timeout_count', 0)}** timeouts, **{report.get('approval_expired_count', 0)}** expired approvals",
    ]
    tools = report.get("slowest_tools") or []
    if tools:
        lines.append("\n**Slowest tools:**")
        for row in tools:
            lines.append(f"- `{row['tool']}`: avg {row['avg_s']}s, max {row['max_s']}s ({row['calls']} calls)")
    return "\n".join(lines)


def fetch_live_scorecard(
    host: str,
    public_key: str,
    secret_key: str,
    *,
    days: int = 7,
) -> dict[str, Any]:
    """Query Langfuse Cloud v2 observations & v3 scores synchronously and compute scorecard."""
    import httpx

    base = (host or "https://us.cloud.langfuse.com").rstrip("/")
    auth = (public_key, secret_key)
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=max(1, int(days)))

    obs: list[dict[str, Any]] = []
    cursor = None
    for _ in range(10):
        q: dict[str, Any] = {
            "fields": "core,basic,usage,io,metadata",
            "limit": 100,
            "fromStartTime": start.isoformat(),
            "toStartTime": now.isoformat(),
        }
        if cursor:
            q["cursor"] = cursor
        r = httpx.get(f"{base}/api/public/v2/observations", params=q, auth=auth, timeout=25.0)
        if r.status_code != 200:
            break
        body = r.json()
        rows = body.get("data") or []
        obs.extend(rows)
        cursor = (body.get("meta") or {}).get("nextCursor")
        if not cursor or not rows or len(obs) >= 800:
            break

    scores: list[dict[str, Any]] = []
    sr = httpx.get(
        f"{base}/api/public/v3/scores",
        params={"fromTimestamp": start.isoformat(), "limit": 100},
        auth=auth,
        timeout=20.0,
    )
    if sr.status_code == 200:
        scores = sr.json().get("data") or []

    return compute_scorecard(obs, scores)
