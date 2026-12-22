"""Intent-Scoped Tool Router & Dynamic Capability Expansion.

Exposing 50-70+ tools on every model turn wastes prompt tokens, increases TTFT, and
degrades first-try tool selection accuracy. `IntentToolRouter` classifies each incoming
user turn into sharp capability domains and scopes the model's active tool schema list
to the ~8-16 tools actually relevant to the turn, while providing a lightweight read-only
`find_capability` meta-tool so the agent can dynamically promote additional tools mid-run
without weakening Two-Lock Gate security.

It also resolves overlapping legacy/v2 tool surfaces (preferring canonical v2 engines
like native Playwright `browser_*` over legacy `browse` unless explicitly requested).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

FIND_CAPABILITY_NAME = "find_capability"

FIND_CAPABILITY_SCHEMA: dict[str, Any] = {
    "name": FIND_CAPABILITY_NAME,
    "description": (
        "Discover and unlock additional capabilities not currently in your active toolset "
        "(e.g. 'phone call', 'virtual card', 'browser', 'mail', 'calendar', 'swarm', 'a2a', 'canvas'). "
        "Matched tools become immediately callable on the next turn."
    ),
    "schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Short keyword description of the capability you need (e.g. 'send email', 'make phone call', 'create virtual card').",
            },
            "domain": {
                "type": "string",
                "description": "Optional domain hint (mail, calendar, browser, phone, finance, device, media, swarm, bundles, a2a, files, commitments, memory, crm).",
            },
        },
        "required": ["query"],
    },
}

# Always-included compact core tools (if present in the full toolset).
CORE_ALWAYS_ON: tuple[str, ...] = (
    "web_search",
    "web_search_many",
    "web_read",
    "recall",
    "remember",
    "note",
    "schedule",
    "skill_read",
    "session_search",
    "tool_result_read",
    "bundle_propose",
    "bundle_execute",
    "canvas_render",
    "clarify",
)

# Domain -> (tool-name prefixes or exact names, intent regex patterns)
DOMAIN_SPECS: dict[str, tuple[tuple[str, ...], re.Pattern[str]]] = {
    "mail": (
        ("mail_", "inbox_", "mailbox_", "shadow_twin_", "workspace_stage_mail", "workspace_exec", "run_code"),
        re.compile(r"\b(email|emails|mail|gmail|inbox|reply|draft|thread|unread|cc|bcc|newsletter|sender|subject|forward|shadow\s+drafts?|shadow\s+twin)\b", re.I),
    ),
    "calendar": (
        ("calendar_", "cal_", "meet_", "travel_serendipity_scan", "contact_"),
        re.compile(r"\b(calendar|meeting|meetings|schedule|reschedule|slot|availability|free|busy|invite|zoom|gmeet|clash|conflict|tomorrow|agenda|lunch|dinner|coffee|flying\s+to|trip\s+to|travel(?:l)?ing\s+to|serendipity|who\s+should\s+i\s+(?:meet|catch\s+up))\b", re.I),
    ),
    "browser": (
        ("web_session_", "browser_", "vault_", "web_read", "browse", "web_watch_"),
        re.compile(r"\b(browse|browser|website|webpage|site|portal|login|sign\s*in|checkout|book|booking|reserve|reservation|ticket|flight|hotel|restaurant|form|click|fill|scrape|open\s+https?://|https?://|price\s+watch(?:es)?|price\s+drop|monitors?\s+(?:url|page|price)|web\s+watch(?:er|ers|es)?|watch\s+(?:this|url|page|price|flight|hotel|slot))\b", re.I),
    ),
    "phone": (
        ("phone_", "voice_copilot_"),
        re.compile(r"\b(call|phone|ring|dial|voicemail|receptionist|hold\s+music|negotiate|cancel\s+by\s+phone|speak\s+to|talk\s+to|call\s+me|barge[- ]?in|voice\s+(?:orb|session|mode)|realtime\s+voice)\b", re.I),
    ),
    "finance": (
        ("card_", "finance_", "plaid_"),
        re.compile(r"\b(card|virtual\s+card|pay|payment|spend|budget|bill|bills|subscription|subscriptions|charge|charges|invoice|bank|balance|transaction|transactions|refund|expense|money|\$|usd|inr)\b", re.I),
    ),
    "commitments": (
        ("goal_", "workflow_", "task_plan_", "web_watch_", "owed_", "schedule", "routine", "checkin_", "list_schedule", "rule_keep"),
        re.compile(r"\b(goal|goals|project|track|remind|reminder|routine|follow\s*up|follow-up|open\s+loop|owed|promised|deadline|multi-day|plan|workflow|watch(?:er|ers|es)?|price\s+watch(?:es)?|price\s+drop|monitors?\s+(?:url|page|price)|task\s+graph|multi-?step\s+plan|checkpoint|escalat\w*)\b", re.I),
    ),
    "memory": (
        ("kg_", "reflexion_", "contact_", "remember", "recall", "note", "forget", "record_trajectory", "skill_"),
        re.compile(r"\b(remember|recall|forgot|forget|memory|know\s+about|relationship|who\s+is|prefer|preference|fact|history|graph|learned|habit|contacts?|address\s+book|follow[- ]?ups?|who\s+lives\s+in)\b", re.I),
    ),
    "swarm": (
        ("spawn_agents", "adversarial_debate", "ask_grok", "ask_specialist", "web_search", "web_search_many", "web_read", "x_find", "x_run"),
        re.compile(r"\b(research|deep\s+dive|compare|comparison|investigate|analyze|analysis|pros\s+and\s+cons|twitter|x\.com|grok|trending|breaking|news|sentiment|market|competitor|swarm|parallel|debate|red\s*team|stress[- ]?test|bull\s+(?:vs|and)\s+bear|kill[- ]?questions?|short[- ]?seller)\b", re.I),
    ),
    "bundles": (
        ("bundle_", "anticipat", "evolve_", "reflexion_", "skill_compile_", "teach_task_", "execution_receipt"),
        re.compile(r"\b(bundle|rollback|undo|revert|approve|proactive|anticipate|quiet\s+hours|trust|autonomy|evolve|upgrade|mistake|correction|compile\s+skill|compiled\s+skills?|executable\s+skills?|teach[- ]a[- ]task|teach\s+(?:you|odysseus)|record\s+(?:workflow|demo|demonstration)|demonstration|learn\s+this\s+workflow|receipt|receipts|proof|tamper|audit\s+trail|verify\s+(?:chain|execution))\b", re.I),
    ),
    "a2a": (
        ("a2a_", "peer_"),
        re.compile(r"\b(a2a|agent-to-agent|other\s+agent|their\s+assistant|negotiate\s+with|agent\s+card|well-known|double\s+opt[- ]?in|warm\s+intro\s+handshake|firm\s+mesh|mesh\s+sync|trust\s+peer|partner\s+agent)\b", re.I),
    ),
    "device": (
        ("device_", "companion_", "capture_laptop_context", "voice_copilot_"),
        re.compile(r"\b(mac|laptop|desktop|computer|screen|screenshot|clipboard|local\s+file|terminal|window|my\s+pc|device|companion|hotkey|co-?pilot)\b", re.I),
    ),
    "media": (
        ("image_", "video_", "analyze_media", "canvas_", "page_", "build_living_microapp"),
        re.compile(r"\b(image|picture|photo|generate\s+an?\s+image|edit\s+image|video|clip|poster|slide|deck|pdf|diagram|chart|dashboard|visual|canvas|itinerary|shareable|page|micro-?app|interactive\s+(?:app|board|calculator|simulator|brief)|cap\s+table\s+(?:lab|simulator)|radar\s+board|living\s+(?:app|page)|comparison\s+matrix|decision\s+matrix|trip\s+planner|budget\s+planner|expense\s+visualizer|subscription\s+visualizer|audit\s+board)\b", re.I),
    ),
    "files": (
        ("files_", "drive_", "sandbox_", "workspace_", "custom_tool_", "ocr_", "doc_audit_", "run_code", "drive_put", "kept_file", "template"),
        re.compile(r"\b(file|files|folder|drive|doc|document|spreadsheet|csv|excel|pdf|code|script|python|calculate|custom\s+tool|sandbox|upload|attachment|reconcil\w*|contradict\w*|cross[- ]?check|audit\s+(?:docs|files|documents|data\s*room))\b", re.I),
    ),
    "apps": (
        ("app_find", "app_run", "app_run_many"),
        re.compile(r"\b(app|apps|sheet|sheets|doc|docs|notion|slack|linear|jira|hubspot|airtable|spreadsheet|integration|connected)\b", re.I),
    ),
    "crm": (
        ("attio_", "portfolio_", "round_maths", "vc_", "deal_", "pipeline_", "sourcing_", "scout_", "founder_", "stealth_", "ic_pack_", "partner_digest_", "adversarial_debate", "build_living_microapp", "capture_brain_dump", "capture_photo_intel", "anti_portfolio_audit", "travel_serendipity_scan", "workspace_stage_mail", "workspace_exec"),
        re.compile(r"\b(attio|crm|deal|pipeline|founder|founders|portfolio|investor|round|valuation|cap\s+table|dilution|memo|term\s+sheet|data\s+room|ic\s+pack|partner\s+prep|sunday\s+prep|weekly\s+digest|debrief|sourcing|startups?|outreach|cohort|mca|patent|yc|combinator|surge|emergent|antler|fellowship|harmonic|scout|github|arxiv|huggingface|show\s+hn|form\s+d|stealth|pre-?stealth|evertrace|spinout|crt\.sh|co-?founder|watchlist|anti-?portfolio|breakout|thesis|thesis\s+drift|blindspot|brain\s*dump|voice\s+note|business\s+card|conference\s+badge|whiteboard|serendipity|coffee\s+ping|market\s+map|dossier|builder|enrich|waterfall|liquidation|preference|saas|nrr|grr|churn|burn\s+multiple|magic\s+number|rule\s+of\s+40|ltv|cac|payback|arr|moic|irr|tvpi|dpi|rvpi|fund\s+return|lp\s+update|revisit|friday\s+review)\b", re.I),
    ),
    "places": (
        ("places_",),
        re.compile(r"\b(near|nearest|nearby|closest|distance|km|miles|drive|driving|directions|how\s+far|location|restaurant|restaurants|cafe|pg|zolo|gym|clinic|hospital|hotel|mall|airport)\b", re.I),
    ),
    "group": (
        ("group_",),
        re.compile(r"\b(group|availability|available|free|prefer|preferences|owner|share)\b", re.I),
    ),
}

# Heavy asynchronous tools that stay discoverable via `find_capability` / history pinning,
# never auto-injected merely because a common English word like "research" appears in the prompt.
HEAVY_ON_DEMAND: frozenset[str] = frozenset({"research"})

# Canonical dedup: if any preferred tool is present, suppress the overlapping legacy tool
# unless the user's message explicitly asks for the legacy name.
CANONICAL_PREFERENCES: dict[str, str | tuple[str, ...]] = {
    "browse": ("web_session_open", "browser_open"),
}

_WORD_RE = re.compile(r"[a-z0-9_]{2,}")


@dataclass
class RouteDecision:
    domains: list[str]
    selected_names: list[str]
    total_available: int
    routed: bool
    saved_tools: int = 0
    estimated_tokens_saved: int = 0
    suppressed_duplicates: list[str] = field(default_factory=list)
    cache_prefix_preserved: bool = True


def _matches_prefix(tool_name: str, prefixes: tuple[str, ...]) -> bool:
    return any(tool_name == p or tool_name.startswith(p) for p in prefixes)


class IntentToolRouter:
    """Routes each user turn to a tight, high-signal tool subset with dynamic mid-run expansion."""

    def __init__(self, *, threshold: int = 16, max_tools: int = 22):
        self.threshold = max(4, int(threshold))
        self.max_tools = max(8, int(max_tools))

    def classify_domains(self, prompt: str) -> list[str]:
        text = str(prompt or "")
        matched: list[str] = []
        for domain, (_prefixes, pattern) in DOMAIN_SPECS.items():
            if pattern.search(text):
                matched.append(domain)
        return matched

    @staticmethod
    def _history_tool_names(history_messages: list[dict[str, Any]] | None) -> set[str]:
        """Extract every tool_use name referenced in prior conversation turns.

        Anthropic Messages API returns HTTP 400 if any `tool_use` block in `messages`
        references a tool not declared in the request's `tools` list. Keeping every
        historically-used tool in the active schema prevents follow-up turns from ever
        failing with HTTP 400.
        """
        used: set[str] = set()
        for m in history_messages or ():
            content = m.get("content") if isinstance(m, dict) else None
            if not isinstance(content, list):
                continue
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    name = str(b.get("name") or "").strip()
                    if name and name != FIND_CAPABILITY_NAME:
                        used.add(name)
        return used

    def route(
        self,
        prompt: str,
        all_schemas: list[dict[str, Any]],
        *,
        unlocked: set[str] | None = None,
        history_messages: list[dict[str, Any]] | None = None,
        session_order: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], RouteDecision]:
        """Return `(scoped_schemas, RouteDecision)` for the given turn prompt."""
        total = len(all_schemas)
        by_name: dict[str, dict[str, Any]] = {
            str(s.get("name") or ""): s for s in all_schemas if isinstance(s, dict) and s.get("name")
        }

        # Small toolsets don't need routing overhead — preserve exact existing behavior.
        if total <= self.threshold:
            names = list(by_name.keys())
            return list(all_schemas), RouteDecision(
                domains=["all"],
                selected_names=names,
                total_available=total,
                routed=False,
                saved_tools=0,
                estimated_tokens_saved=0,
                cache_prefix_preserved=True,
            )

        prompt_lower = (prompt or "").lower()
        domains = self.classify_domains(prompt)
        pinned_history = self._history_tool_names(history_messages)

        # Suppress redundant legacy tools when canonical v2 replacement exists (unless explicitly named or already in history).
        suppressed: list[str] = []
        prior_prefix = [n for n in (session_order or ()) if n in by_name]
        prior_set = set(prior_prefix)
        for legacy, canonical in CANONICAL_PREFERENCES.items():
            candidates = (canonical,) if isinstance(canonical, str) else tuple(canonical)
            if (
                legacy in by_name
                and any(c in by_name for c in candidates)
                and legacy not in prompt_lower
                and legacy not in pinned_history
                and legacy not in prior_set
            ):
                suppressed.append(legacy)
        suppressed_set = set(suppressed)

        chosen_names: list[str] = []
        seen: set[str] = set()

        def _add(name: str) -> None:
            if name in by_name and name not in seen and name not in suppressed_set:
                seen.add(name)
                chosen_names.append(name)

        # Preserve prior prefix order verbatim when session_order is supplied so Anthropic KV cache
        # prefix (`tools -> system -> messages`) never invalidates when new domain tools unlock later.
        for name in prior_prefix:
            if name not in seen:
                seen.add(name)
                chosen_names.append(name)

        # 0. Tools already referenced in conversation history or explicitly unlocked MUST stay declared
        must_keep: set[str] = set(unlocked or ()) | pinned_history
        for name in sorted(must_keep):
            if name in by_name and name not in seen:
                seen.add(name)
                chosen_names.append(name)

        # 1. Domain-matched tools (highest precision for the user's actual request)
        for domain in domains:
            prefixes, _pat = DOMAIN_SPECS[domain]
            for name in by_name:
                if _matches_prefix(name, prefixes):
                    _add(name)

        # 2. Direct lexical hits against tool names & descriptions (handles custom tools / packs)
        q_tokens = {w for w in _WORD_RE.findall(prompt_lower) if len(w) >= 3}
        if q_tokens:
            scored: list[tuple[int, str]] = []
            for name, schema in by_name.items():
                if name in seen or name in suppressed_set or name in HEAVY_ON_DEMAND:
                    continue
                hay = f"{name.replace('_', ' ')} {schema.get('description', '')}".lower()
                hits = sum(1 for tok in q_tokens if tok in hay)
                if hits >= 2 or name in prompt_lower:
                    scored.append((hits + (3 if name in prompt_lower else 0), name))
            scored.sort(key=lambda pair: (-pair[0], pair[1]))
            for _sc, name in scored[:6]:
                _add(name)

        # 3. Compact Always-On Core tools
        for name in CORE_ALWAYS_ON:
            _add(name)

        # Cap newly added tools when over max_tools, while ALWAYS preserving prior prefix + must_keep tools
        protected = prior_set | must_keep
        cap = max(self.max_tools, len(protected))
        if len(chosen_names) > cap:
            kept: list[str] = [n for n in chosen_names if n in protected]
            for n in chosen_names:
                if n not in kept and len(kept) < cap:
                    kept.append(n)
            chosen_names = kept

        if session_order is not None:
            # Monotonic ordering: exact `prior_prefix` first, then sorted newly-added tail tools.
            # When `find_capability` is synthetic (not in `by_name`), anchor it at index 0 on every
            # turn so Turn 1..N always share an identical JSON schema byte prefix for KV caching.
            new_tail = sorted(n for n in chosen_names if n not in prior_set)
            ordered_names = prior_prefix + new_tail
            scoped = [by_name[n] for n in ordered_names if n != FIND_CAPABILITY_NAME or n in by_name]
            if FIND_CAPABILITY_NAME not in by_name:
                scoped = [FIND_CAPABILITY_SCHEMA, *scoped]
            prefix_ok = (ordered_names[: len(prior_prefix)] == prior_prefix)
            chosen_names = [str(s.get("name") or "") for s in scoped]
        else:
            chosen_names.sort()
            scoped = [by_name[n] for n in chosen_names]
            if FIND_CAPABILITY_NAME not in by_name:
                scoped.append(FIND_CAPABILITY_SCHEMA)
            prefix_ok = True

        saved = max(0, total - len([n for n in chosen_names if n in by_name]))
        # Rough average ~140 tokens per JSON tool schema
        est_tokens = saved * 140
        decision = RouteDecision(
            domains=domains or ["core"],
            selected_names=chosen_names,
            total_available=total,
            routed=True,
            saved_tools=saved,
            estimated_tokens_saved=est_tokens,
            suppressed_duplicates=suppressed,
            cache_prefix_preserved=prefix_ok,
        )
        return scoped, decision

    def find_capabilities(
        self,
        query: str,
        all_schemas: list[dict[str, Any]],
        *,
        domain: str = "",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Search the full tool catalog by domain and keywords to dynamically unlock tools mid-run."""
        q = (query or "").strip().lower()
        dom = (domain or "").strip().lower()
        tokens = set(_WORD_RE.findall(q))
        scored: list[tuple[float, dict[str, Any]]] = []

        domain_prefixes: tuple[str, ...] = ()
        if dom in DOMAIN_SPECS:
            domain_prefixes = DOMAIN_SPECS[dom][0]
        else:
            inferred = self.classify_domains(q)
            pref_list: list[str] = []
            for d in inferred:
                pref_list.extend(DOMAIN_SPECS[d][0])
            domain_prefixes = tuple(pref_list)

        for spec in all_schemas:
            name = str(spec.get("name") or "")
            if not name or name == FIND_CAPABILITY_NAME:
                continue
            desc = str(spec.get("description") or "")
            score = 0.0
            if domain_prefixes and _matches_prefix(name, domain_prefixes):
                score += 4.0
            hay_name = name.lower().replace("_", " ")
            hay_desc = desc.lower()
            for tok in tokens:
                if tok in hay_name:
                    score += 3.0
                elif tok in hay_desc:
                    score += 1.0
            if score > 0:
                scored.append((score, spec))

        scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("name") or "")))
        return [spec for _sc, spec in scored[:limit]]
