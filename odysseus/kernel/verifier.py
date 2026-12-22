"""Post-Condition Mutation Verifier & Parallel Deliverable Critic.

Closes the #1 cause of silent failures in multi-step autonomous agents:
  1. `PostConditionVerifier`: inspects mutating tool results (`mail_send`, `calendar_create`,
     `workspace_exec`, `web_session_act`, `card_create`, `schedule`) and detects HTTP-200
     silent failures, empty confirmations, or error text masquerading as success.
  2. `ParallelCritic`: audits final high-stakes drafts before delivery to flag unbacked
     completion claims (hallucinated success), leaked internal machinery/tool names, or
     contradictions against observed tool outcomes — with optional fast LLM cross-check.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Awaitable, Callable

_SILENT_ERROR_RE = re.compile(
    r"\b(failed|could not|unable to|error|exception|timed out|not found|denied|unauthorized|rate limit|403|404|429|500|502|503)\b",
    re.I,
)
_CLAIM_ACTION_RE = re.compile(
    r"\b(?:i\s+(?:have|just|'ve)?\s*(?:sent|emailed|booked|scheduled|created|deleted|paid|charged|transferred|updated)|"
    r"email\s+has\s+been\s+sent|meeting\s+(?:has\s+been|is)\s+booked|payment\s+completed)\b",
    re.I,
)
_MACHINERY_LEAK_RE = re.compile(r"\bmcp__odysseus__[a-z0-9_]+|\b(?:ToolCall|CapabilitySpec|UnifiedDB)\b")


@dataclass
class VerificationResult:
    ok: bool
    silent_failure: bool = False
    reason: str = ""
    hint: str = ""


@dataclass
class CriticReport:
    approved: bool
    hallucinated_success: bool = False
    machinery_leak: bool = False
    issues: list[str] = field(default_factory=list)


class PostConditionVerifier:
    """Deterministic post-condition checker for state-changing tool executions."""

    MUTATION_TOOLS = frozenset({
        "mail_send",
        "mail_reply",
        "mail_draft",
        "calendar_create",
        "calendar_change",
        "calendar_delete",
        "workspace_exec",
        "web_session_act",
        "card_create",
        "schedule",
        "goal_create",
        "contact_upsert",
        "build_living_microapp",
        "render_pdf",
        "build_deck",
        "edit_artifact",
        "page_publish",
        "a2a_request_intro",
        "skill_compile_promote",
        "task_plan_create",
    })

    def verify(self, tool_name: str, args: dict[str, Any], result: dict[str, Any]) -> VerificationResult:
        short = str(tool_name or "").rsplit("__", 1)[-1]
        is_err = bool(result.get("is_error"))
        raw = result.get("content")
        if isinstance(raw, list):
            text = "\n".join(str(b.get("text", "")) for b in raw if isinstance(b, dict))
        else:
            text = str(raw or "")
        clean = " ".join(text.split())

        if is_err:
            return VerificationResult(ok=False, silent_failure=False, reason="explicit_tool_error", hint="Tool returned error; do not claim completion.")
        if short not in self.MUTATION_TOOLS:
            return VerificationResult(ok=True)
        if not clean:
            return VerificationResult(
                ok=False,
                silent_failure=True,
                reason="empty_mutation_response",
                hint=f"Post-condition check: `{short}` returned empty output; verify state before claiming success.",
            )
        if _SILENT_ERROR_RE.search(clean) and not any(tok in clean.lower() for tok in ("scheduled:", "sent", "created", "updated", "stdout:")):
            return VerificationResult(
                ok=False,
                silent_failure=True,
                reason="silent_error_text",
                hint=f"Post-condition check: `{short}` output looks failed/ambiguous (`{clean[:100]}`). Verify before proceeding.",
            )
        if short in ("mail_send", "mail_reply") and not any(w in clean.lower() for w in ("sent", "id", "thread", "message")):
            return VerificationResult(
                ok=False,
                silent_failure=True,
                reason="missing_mail_confirmation",
                hint="Verify via `mail_search` (Sent) that the email actually left before telling the owner.",
            )
        if short in ("calendar_create", "calendar_change") and not any(w in clean.lower() for w in ("created", "updated", "event", "id", "calendar")):
            return VerificationResult(
                ok=False,
                silent_failure=True,
                reason="missing_calendar_confirmation",
                hint="Verify via `calendar_list` that the event reflects the change before telling the owner.",
            )
        return VerificationResult(ok=True)

    def verify_postcondition(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        expected: str = "",
    ) -> VerificationResult:
        """Verify tool mutation safety PLUS an explicit post-condition expression.

        Supported `expected` rules:
          - `""` or `"no_error"` : base `verify()` check only
          - `"non_empty"`        : result text must be non-empty
          - `"contains:<text>"`  : case-insensitive substring must appear
          - `"json_key:<key>"`   : JSON payload must contain non-null `<key>`
        """
        base = self.verify(tool_name, args, result)
        if not base.ok:
            return base
        rule = str(expected or "").strip()
        if not rule or rule.lower() == "no_error":
            return base

        raw = result.get("content")
        if isinstance(raw, list):
            text = "\n".join(str(b.get("text", "")) for b in raw if isinstance(b, dict)).strip()
        else:
            text = str(raw or "").strip()

        if rule.lower() == "non_empty":
            if not text:
                return VerificationResult(ok=False, silent_failure=True, reason="postcondition_unmet", hint="Expected non-empty output.")
            return VerificationResult(ok=True)
        if rule.lower().startswith("contains:"):
            needle = rule.split(":", 1)[1].strip()
            if needle and needle.lower() not in text.lower():
                return VerificationResult(
                    ok=False,
                    silent_failure=True,
                    reason="postcondition_unmet",
                    hint=f"Expected output to contain {needle!r}.",
                )
            return VerificationResult(ok=True)
        if rule.lower().startswith("json_key:"):
            key = rule.split(":", 1)[1].strip()
            import json
            try:
                parsed = json.loads(text)
            except ValueError:
                return VerificationResult(
                    ok=False,
                    silent_failure=True,
                    reason="postcondition_unmet",
                    hint=f"Expected valid JSON containing key {key!r}.",
                )
            if not isinstance(parsed, dict) or key not in parsed or parsed[key] is None:
                return VerificationResult(
                    ok=False,
                    silent_failure=True,
                    reason="postcondition_unmet",
                    hint=f"JSON output missing required non-null key {key!r}.",
                )
            return VerificationResult(ok=True)
        return VerificationResult(ok=True)


class ParallelCritic:
    """High-stakes deliverable auditor blocking hallucinated success & internal leaks."""

    async def audit_deliverable(
        self,
        draft: str,
        *,
        tool_outcomes: list[dict[str, Any]] = (),
        second_call: Callable[..., Awaitable[tuple[str, Any]]] | None = None,
        model: str = "",
    ) -> CriticReport:
        txt = str(draft or "").strip()
        issues: list[str] = []
        hallucinated = False
        leak = False

        if _MACHINERY_LEAK_RE.search(txt):
            leak = True
            issues.append("Draft exposes internal tool or schema identifier.")

        # Check for claimed external completion when zero mutating tools succeeded
        if _CLAIM_ACTION_RE.search(txt):
            succeeded = [
                str(o.get("tool") or "")
                for o in (tool_outcomes or ())
                if not o.get("is_error") and not o.get("denied")
            ]
            failed_muts = [
                str(o.get("tool") or "")
                for o in (tool_outcomes or ())
                if (o.get("is_error") or o.get("denied"))
                and str(o.get("tool") or "").rsplit("__", 1)[-1] in PostConditionVerifier.MUTATION_TOOLS
            ]
            mut_success = [
                t for t in succeeded
                if t.rsplit("__", 1)[-1] in PostConditionVerifier.MUTATION_TOOLS
            ]
            if not mut_success or failed_muts:
                hallucinated = True
                issues.append("Draft claims a completed action, but tool telemetry shows no verified mutation success (or a mutation failed/was denied).")

        if second_call is not None and model and txt and not issues:
            try:
                verdict, _ = await second_call(
                    model,
                    "Audit this assistant reply against the tool outcomes JSON. Reply 'OK' if accurate, or one short line describing any unbacked/contradictory claim.",
                    f"OUTCOMES: {tool_outcomes}\n\nDRAFT:\n{txt[:2500]}",
                    180,
                )
                vclean = " ".join((verdict or "").split())
                if vclean and not vclean.upper().startswith("OK"):
                    hallucinated = True
                    issues.append(vclean[:200])
            except Exception:
                pass

        return CriticReport(
            approved=(not issues),
            hallucinated_success=hallucinated,
            machinery_leak=leak,
            issues=issues,
        )
