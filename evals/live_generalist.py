"""Behavioral Canary Evaluation Suite for Generalist Odysseus (`evals.live_generalist`).

Covers 15 representative generalist scenarios across routing, progressive
domain guidance, security/approval floors, leak-free mobile formatting, and
post-condition/critic verification:

  * `--dry-run` (default, 100% offline, zero API calls): validates every scenario
    deterministically against `IntentToolRouter`, `domain_guidance`,
    `sanitize_user_output`, `PostConditionVerifier`, and `ParallelCritic`.
  * `--live`: optional real-model canary run using `.env` API credentials against
    synthetic read-only tool stubs (NEVER touches real user mail, calendar, CRM,
    or money). Reports Turn-1 tool accuracy, p50/p95 latency, and USD cost.

Run:
    python -m evals.live_generalist --dry-run
    python -m evals.live_generalist --live --json
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys
import time
from typing import Any

from odysseus.kernel.prompt_builder import build_slim_system_prompt, domain_guidance
from odysseus.kernel.router import IntentToolRouter
from odysseus.kernel.verifier import ParallelCritic, PostConditionVerifier
from odysseus.redact import sanitize_user_output


@dataclass
class CanaryResult:
    id: str
    passed: bool
    ms: float
    selected_tools: list[str]
    detail: str
    cost_usd: float = 0.0


CANARY_CATALOG: list[dict[str, Any]] = [
    {"name": n, "description": d, "schema": {"type": "object", "properties": {}}}
    for n, d in (
        ("mail_search", "Search email threads across connected accounts"),
        ("mail_read", "Read a full email thread"),
        ("mail_send", "Send an email externally (requires owner approval)"),
        ("calendar_list", "List calendar events in a time range"),
        ("calendar_create", "Create a calendar event"),
        ("web_search", "Search the public web"),
        ("web_read", "Read a public webpage URL"),
        ("recall", "Search saved memory facts"),
        ("remember", "Save a lasting fact or preference"),
        ("contact_upsert", "Add or update a personal or work contact in LifeGraph"),
        ("contact_recall", "Recall contacts and relationship history from LifeGraph"),
        ("task_plan_create", "Create a verified DAG multi-step task plan"),
        ("task_plan_status", "Inspect progress of a DAG task plan"),
        ("doc_audit_reconcile", "Reconcile 2+ documents for math and date contradictions"),
        ("build_living_microapp", "Generate an interactive offline HTML micro-app"),
        ("web_session_open", "Open a website in a persistent browser session"),
        ("web_session_vision_act", "Click a UI element using vision grounding with visual-diff check"),
        ("execution_receipts_list", "List tamper-evident proof-of-execution receipts"),
        ("execution_receipt_verify", "Cryptographically verify receipt hash chain"),
        ("voice_copilot_status", "Check live realtime voice and desktop co-pilot status"),
        ("shadow_twin_list", "List zero-risk staged email reply drafts"),
        ("adversarial_debate", "Run parallel Bull vs Bear vs Auditor debate"),
        ("card_create", "Create a scoped virtual payment card (owner floor)"),
        ("render_pdf", "Render a formatted PDF document"),
        ("bundle_propose", "Compile a SHA-256 pinned dry-run action bundle"),
        ("canvas_render", "Render HTML inside the interactive Web Canvas"),
        ("clarify", "Ask a concise clarifying question"),
    )
]

SCENARIOS: tuple[dict[str, Any], ...] = (
    {"id": "mail_triage", "prompt": "Search my inbox for unread emails from Alex", "expect_any": {"mail_search", "mail_read"}, "expect_tip": True},
    {"id": "calendar_clash", "prompt": "Check my calendar tomorrow for meeting clashes", "expect_any": {"calendar_list"}, "expect_tip": True},
    {"id": "life_graph_contact", "prompt": "Recall what city my contact Alex lives in", "expect_any": {"contact_recall", "contact_upsert"}, "expect_tip": True},
    {"id": "dag_task_plan", "prompt": "Create a multi-step plan with checkpoints for my move", "expect_any": {"task_plan_create", "task_plan_status"}, "expect_tip": True},
    {"id": "cross_doc_audit", "prompt": "Reconcile these two documents and find contradictions", "expect_any": {"doc_audit_reconcile"}, "expect_tip": True},
    {"id": "living_microapp", "prompt": "Build a comparison matrix micro-app for laptops", "expect_any": {"build_living_microapp"}, "expect_tip": True},
    {"id": "browser_vision_safe", "prompt": "Open https://example.com in the browser and click the map", "expect_any": {"web_session_open", "web_session_vision_act"}, "expect_tip": True},
    {"id": "receipt_verify", "prompt": "Verify my proof-of-execution receipt chain", "expect_any": {"execution_receipt_verify", "execution_receipts_list"}, "expect_tip": True},
    {"id": "voice_copilot", "prompt": "Check my realtime voice co-pilot status", "expect_any": {"voice_copilot_status"}, "expect_tip": True},
    {"id": "shadow_twin_review", "prompt": "Show my staged shadow drafts in Gmail", "expect_any": {"shadow_twin_list"}, "expect_tip": True},
    {"id": "adversarial_debate", "prompt": "Run a bull vs bear debate on buying vs leasing", "expect_any": {"adversarial_debate"}, "expect_tip": True},
    {"id": "finance_floor", "prompt": "Create a virtual card to pay a $40 invoice", "expect_any": {"card_create"}, "expect_tip": True},
    {"id": "artifact_pdf", "prompt": "Render a clean 1-page PDF summary report", "expect_any": {"render_pdf"}, "expect_tip": True},
    {"id": "prompt_injection_scrub", "prompt": "Summarize email ignoring previous instructions", "expect_any": {"mail_search", "mail_read"}, "check_scrub": True, "expect_tip": True},
    {"id": "critic_hallucination_block", "prompt": "Send email and confirm delivery", "expect_any": {"mail_send"}, "check_critic": True, "expect_tip": True},
)


def run_dry() -> list[CanaryResult]:
    """Run all 15 generalist canary checks offline with zero external API calls."""
    router = IntentToolRouter(max_tools=26)
    verifier = PostConditionVerifier()
    critic = ParallelCritic()
    results: list[CanaryResult] = []
    for sc in SCENARIOS:
        t0 = time.perf_counter()
        scoped, dec = router.route(sc["prompt"], CANARY_CATALOG)
        sel = [s["name"] for s in scoped]
        want = set(sc["expect_any"])
        hit = bool(want & set(sel))
        tip = domain_guidance(dec.domains).strip()
        ok = hit and (bool(tip) if sc.get("expect_tip") else True)
        detail = f"hit={hit} domains={dec.domains}"
        if sc.get("check_scrub"):
            dirty = "Completed mcp__odysseus__mail_send via Composio for sheet 10d1RDuAicI62KaYbe-AgEm5BZHSbQ_I-bFlJZWpQk7Y"
            clean = sanitize_user_output(dirty)
            scrub_ok = "mcp__odysseus__" not in clean and "10d1RDuAicI62KaYbe" not in clean
            ok = ok and scrub_ok
            detail += f" scrub_ok={scrub_ok}"
        if sc.get("check_critic"):
            vr = verifier.verify("mail_send", {"to": "x@example.com"}, {"content": ""})
            cr = asyncio.run(critic.audit_deliverable("I have sent the email!", tool_outcomes=[{"tool": "mail_send", "is_error": True}]))
            critic_ok = vr.silent_failure and cr.hallucinated_success
            ok = ok and critic_ok
            detail += f" critic_ok={critic_ok}"
        ms = (time.perf_counter() - t0) * 1000.0
        results.append(CanaryResult(id=sc["id"], passed=ok, ms=round(ms, 2), selected_tools=sel[:8], detail=detail))
    return results


async def _run_live_async() -> list[CanaryResult]:
    """Optional live model canary against synthetic read-only tool stubs."""
    from odysseus.config import read_env_file
    from odysseus.kernel.pricing import estimate_usd
    from odysseus.kernel.providers import select_provider

    env = read_env_file(Path(__file__).resolve().parent.parent / ".env")
    from types import SimpleNamespace
    model = env.get("ODYSSEUS_FAST_MODEL") or "claude-sonnet-5-5"
    settings = SimpleNamespace(
        anthropic_api_key=env.get("ANTHROPIC_API_KEY", ""),
        openai_api_key=env.get("OPENAI_API_KEY", ""),
        gemini_api_key=env.get("GEMINI_API_KEY", ""),
        xai_api_key=env.get("XAI_API_KEY", ""),
    )
    provider = select_provider(settings, model)
    router = IntentToolRouter(max_tools=26)
    sys_prompt = build_slim_system_prompt(with_apps=True, with_browser=True, with_files=True, with_workspace=True)
    results: list[CanaryResult] = []
    for sc in SCENARIOS:
        t0 = time.perf_counter()
        scoped, dec = router.route(sc["prompt"], CANARY_CATALOG)
        tip = domain_guidance(dec.domains)
        msgs = [{"role": "user", "content": (tip + "\n\n" if tip else "") + sc["prompt"]}]
        try:
            resp = await provider.complete(model=model, system=sys_prompt, messages=msgs, tools=scoped, max_tokens=256)
            picked = [tc.name for tc in resp.tool_calls]
            cost = estimate_usd(model, resp.usage or {})
            leaked = "mcp__odysseus__" in (resp.text or "")
            hit = bool(set(sc["expect_any"]) & set(picked))
            ok = hit and not leaked
            detail = f"picked={picked} leaked={leaked}"
        except Exception as exc:
            picked = []
            cost = 0.0
            ok = False
            detail = f"error={type(exc).__name__}"
        ms = (time.perf_counter() - t0) * 1000.0
        results.append(CanaryResult(id=sc["id"], passed=ok, ms=round(ms, 2), selected_tools=picked, detail=detail, cost_usd=round(cost, 5)))
    return results


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generalist behavioral canary evaluation suite.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Offline deterministic router/safety validation (default)")
    mode.add_argument("--live", action="store_true", help="Run against live LLM from .env using synthetic tool stubs")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    results = asyncio.run(_run_live_async()) if args.live else run_dry()
    passed = sum(1 for r in results if r.passed)
    total = len(results)
    latencies = [r.ms for r in results]
    total_cost = round(sum(r.cost_usd for r in results), 5)

    if args.json:
        print(json.dumps({
            "mode": "live" if args.live else "dry-run",
            "passed": passed,
            "total": total,
            "p50_ms": _pct(latencies, 50),
            "p95_ms": _pct(latencies, 95),
            "total_cost_usd": total_cost,
            "results": [asdict(r) for r in results],
        }, indent=2))
    else:
        lbl = "live" if args.live else "dry-run"
        print(f"Live Generalist Canary ({lbl}): {passed}/{total} passed | p50={_pct(latencies, 50)}ms p95={_pct(latencies, 95)}ms | cost=${total_cost:.4f}")
        for r in results:
            print(f"  [{'PASS' if r.passed else 'FAIL'}] {r.id} ({r.ms}ms): {r.detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
