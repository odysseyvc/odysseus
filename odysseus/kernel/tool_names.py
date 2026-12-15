"""Shared tool identifiers, read-only annotations, and allowed tool sets."""
from __future__ import annotations

from typing import Any

from ..search import SERVER


def _name(n: str) -> str:
    return f"mcp__{SERVER}__{n}"


SEARCH_TOOL = _name("web_search")
MEMORY_TOOLS = tuple(_name(n) for n in ("remember", "forget", "note", "recall"))
SCHEDULE_TOOLS = tuple(_name(n) for n in ("schedule", "list_schedule", "cancel_schedule"))
ALLOWED_TOOLS = frozenset({SEARCH_TOOL, *MEMORY_TOOLS, *SCHEDULE_TOOLS})
ROUTINE_TOOLS = frozenset({SEARCH_TOOL, _name("recall")})
SCHEDULE_TOOL = _name("schedule")
WATCH_TOOL = _name("watch")
CHECKIN_ADD, CHECKIN_DONE = _name("checkin_add"), _name("checkin_done")
LEADS_TOOL = _name("who_to_ask_about")
MANAGE_TOOL = _name("manage")

READS = frozenset({
    "recall", "list_schedule", "checkin_list", "list_watches", "skill_read",
    "portfolio_show", "portfolio_fund_summary", "round_maths",
    "vc_saas_metrics", "vc_exit_waterfall", "vc_fund_math", "vc_cohort_audit",
    "rule_list",
    "mail_search", "mail_read", "calendar_list", "inbox_list", "inbox_read", "files_find", "attio_find", "app_find",
    "goal_list", "goal_get", "custom_tool_list", "page_versions", "phone_status", "card_list",
    "finance_balances", "finance_transactions", "finance_subscriptions", "device_status",
    "web_session_snapshot", "web_session_extract", "web_session_checkout_handoff",
    "kg_query", "canvas_render", "bundle_propose", "bundle_status",
    "anticipation_digest", "anticipation_feedback", "evolution_report", "reflexion_list",
    "group_ask_owner", "clarify",
    "scout_search", "scout_enrich", "scout_market_map", "scout_breakouts",
})


def only_reads(name: str, services: Any = ()) -> bool:
    return name in READS or any(name == f"{s.slug}_find" for s in services)
