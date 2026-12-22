"""Teach-a-Task Demonstration-to-Skill Recorder (`TeachTaskRecorder`).

Lets the owner demonstrate any multi-step browser or desktop workflow once and
compiles it into a parameterized, AST-audited, sandbox-verified reusable skill
candidate (or a crash-resumable `TaskGraphEngine` DAG):

  * Secret scrubbing     masks secrets via `redact_secrets` AND strips values
                         for sensitive fields (`password`, `token`, `otp`,
                         `cvv`, `api_key`, `ssn`, etc.) BEFORE persisting
  * Payment safety       flags any step matching `is_commit_target(...)` with
                         `requires_human_handoff=True` so compiled skills never
                         silently click final checkout/payment buttons
  * Parameter extraction auto-detects `{{param}}` slots across steps
  * Promotion floor      compiles through `SkillCompiler` — candidates stay
                         inactive until approved once via `skill_compile_promote`
                         (`floor=True, never_cover=True, decide=ASK`)
"""
from __future__ import annotations

from datetime import datetime
import json
import re
import secrets
from typing import Any, Callable

from ..gate import ALLOW, ASK
from ..journal import Journal
from ..redact import redact_secrets
from .browser_engine import is_commit_target
from .db import UnifiedDB
from .registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec
from .skill_compiler import validate_compiled_code, verify_compiled_in_sandbox

TEACH_TASK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS taught_demonstrations (
    demo_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recording',
    parameters_json TEXT NOT NULL DEFAULT '[]',
    steps_json TEXT NOT NULL DEFAULT '[]',
    compiled_candidate_id TEXT NOT NULL DEFAULT '',
    compiled_sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_td_tenant_ts ON taught_demonstrations(tenant_id, updated_at DESC);
"""

PROMPT = (
    "Teach-a-Task recorder. When the owner wants to teach you a recurring multi-step workflow once (e.g. a browser "
    "or app sequence), record sanitized steps with `teach_task_record`, compile them into a parameterized, AST-audited "
    "skill candidate with `teach_task_compile` (stays inactive until `skill_compile_promote`), or list with `teach_task_list`."
)

_SENSITIVE_FIELD_RE = re.compile(
    r"\b(?:password|passwd|pwd|token|secret|api[_-]?key|otp|cvv|cvc|card[_-]?number|pin|ssn|auth[_-]?code)\b",
    re.I,
)
_PARAM_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]{0,40})\s*\}\}")
MAX_DEMO_STEPS = 40


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def sanitize_demo_step(step: dict[str, Any]) -> dict[str, Any]:
    """Scrub secrets and mark final payment/order commit steps for mandatory human handoff."""
    raw = step if isinstance(step, dict) else {}
    kind = str(raw.get("kind") or raw.get("action") or "action").strip().lower()[:40]
    target = redact_secrets(" ".join(str(raw.get("target") or raw.get("selector") or "").split()))[:240]
    url = redact_secrets(str(raw.get("url") or "").strip())[:400]
    field_name = str(raw.get("field") or "").strip()[:80]
    val_raw = str(raw.get("value") or "")
    note = redact_secrets(" ".join(str(raw.get("note") or raw.get("description") or "").split()))[:240]
    postcond = redact_secrets(str(raw.get("expected_postcondition") or "no_error").strip())[:120]

    sensitive_ctx = f"{kind} {field_name} {target} {note}"
    if _SENSITIVE_FIELD_RE.search(sensitive_ctx):
        val = "[REDACTED_SECRET]"
    else:
        val = redact_secrets(val_raw)[:500]

    requires_human = bool(raw.get("requires_human_handoff")) or is_commit_target(f"{target} {note}")
    return {
        "kind": kind,
        "target": target,
        "url": url,
        "field": field_name,
        "value": val,
        "note": note,
        "expected_postcondition": postcond or "no_error",
        "requires_human_handoff": requires_human,
    }


def extract_parameters(steps: list[dict[str, Any]]) -> list[str]:
    """Extract unique `{{param}}` placeholder names in discovery order."""
    seen: list[str] = []
    for st in steps:
        for k in ("url", "target", "value", "note", "expected_postcondition"):
            for m in _PARAM_RE.finditer(str(st.get(k) or "")):
                p = m.group(1)
                if p not in seen:
                    seen.append(p)
    return seen


def synthesize_skill_code(
    name: str,
    description: str,
    steps: list[dict[str, Any]],
    parameters: list[str],
) -> str:
    """Emit AST-safe, stdlib-only Python skill code implementing a parameterized workflow plan."""
    safe_desc = " ".join(str(description or name).split())[:160].replace('"""', "'''")
    steps_lit = repr(steps)
    params_lit = repr(list(parameters))
    return (
        f'"""Taught workflow skill: {safe_desc}."""\n'
        "import json\n\n"
        f"PARAMETERS = {params_lit}\n"
        f"STEPS = {steps_lit}\n\n"
        "def _fill(text: str, vals: dict) -> str:\n"
        "    out = str(text or '')\n"
        "    for k, v in vals.items():\n"
        "        out = out.replace('{{' + str(k) + '}}', str(v))\n"
        "    return out\n\n"
        "def run(args: dict) -> dict:\n"
        "    vals = args if isinstance(args, dict) else {}\n"
        "    missing = [p for p in PARAMETERS if p not in vals or vals.get(p) in (None, '')]\n"
        "    rendered = []\n"
        "    handoff = []\n"
        "    for idx, st in enumerate(STEPS, 1):\n"
        "        item = {\n"
        "            'step': idx,\n"
        "            'kind': st.get('kind', 'action'),\n"
        "            'target': _fill(st.get('target', ''), vals),\n"
        "            'url': _fill(st.get('url', ''), vals),\n"
        "            'value': _fill(st.get('value', ''), vals),\n"
        "            'expected_postcondition': _fill(st.get('expected_postcondition', 'no_error'), vals),\n"
        "            'requires_human_handoff': bool(st.get('requires_human_handoff')),\n"
        "        }\n"
        "        if item['requires_human_handoff']:\n"
        "            handoff.append(idx)\n"
        "        rendered.append(item)\n"
        "    return {\n"
        f"        'workflow': {str(name)[:60]!r},\n"
        "        'ready': len(missing) == 0,\n"
        "        'missing_parameters': missing,\n"
        "        'human_handoff_steps': handoff,\n"
        "        'steps': rendered,\n"
        "    }\n"
    )


class TeachTaskRecorder:
    """Records sanitized user demonstrations and distills them into SkillCompiler candidates or DAGs."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        skill_compiler: Any = None,
        task_graph: Any = None,
        receipts: Any = None,
        saas: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._skill_compiler = skill_compiler
        self._task_graph = task_graph
        self._receipts = receipts
        self._saas = saas
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(TEACH_TASK_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _decode(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        d["parameters"] = json.loads(d.pop("parameters_json") or "[]")
        d["steps"] = json.loads(d.pop("steps_json") or "[]")
        return d

    def start_demo(
        self,
        name: str,
        description: str = "",
        *,
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean_name = " ".join(str(name or "").split())[:100]
        if not clean_name:
            raise ValueError("Demonstration requires a non-empty name.")
        clean_desc = " ".join(str(description or "").split())[:300]
        sanitized = [sanitize_demo_step(s) for s in (steps or [])[:MAX_DEMO_STEPS]]
        params = extract_parameters(sanitized)
        if self._saas is not None:
            with self._db._read_conn() as conn:
                row = conn.execute("SELECT COUNT(*) FROM taught_demonstrations WHERE tenant_id = ?", (self._tid,)).fetchone()
            self._saas.check_resource_quota(self._tid, "taught_demos", int(row[0]) if row else 0)
        did = "demo_" + secrets.token_hex(6)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                """
                INSERT INTO taught_demonstrations (
                    demo_id, tenant_id, name, description, status, parameters_json, steps_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'recording', ?, ?, ?, ?)
                """,
                (did, self._tid, clean_name, clean_desc, json.dumps(params), json.dumps(sanitized, ensure_ascii=False), ts, ts),
            )
            self._db._conn.commit()
        self._journal.write("teach_task", action="start", demo_id=did, steps=len(sanitized))
        return self.get_demo(did) or {"demo_id": did, "name": clean_name, "steps": sanitized, "parameters": params}

    def append_step(self, demo_id: str, step: dict[str, Any]) -> dict[str, Any]:
        did = str(demo_id or "").strip()
        demo = self.get_demo(did)
        if demo is None:
            raise KeyError(f"Unknown demonstration `{did}`.")
        steps = list(demo["steps"])
        if len(steps) >= MAX_DEMO_STEPS:
            raise ValueError(f"Demonstration reached max {MAX_DEMO_STEPS} steps.")
        clean_step = sanitize_demo_step(step)
        steps.append(clean_step)
        params = extract_parameters(steps)
        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE taught_demonstrations SET steps_json = ?, parameters_json = ?, updated_at = ? "
                "WHERE tenant_id = ? AND demo_id = ?",
                (json.dumps(steps, ensure_ascii=False), json.dumps(params), ts, self._tid, did),
            )
            self._db._conn.commit()
        self._journal.write("teach_task", action="append_step", demo_id=did, step_count=len(steps))
        return self.get_demo(did) or {}

    def get_demo(self, demo_id: str) -> dict[str, Any] | None:
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM taught_demonstrations WHERE tenant_id = ? AND demo_id = ?",
                (self._tid, str(demo_id or "").strip()),
            ).fetchone()
        return self._decode(row) if row is not None else None

    def list_demos(self, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit or 20)))
        with self._db._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM taught_demonstrations WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                (self._tid, lim),
            ).fetchall()
        return [self._decode(r) for r in rows]

    async def compile_demo(
        self,
        demo_id: str,
        *,
        sample_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        demo = self.get_demo(demo_id)
        if demo is None:
            raise KeyError(f"Unknown demonstration `{demo_id}`.")
        steps = demo["steps"]
        if not steps:
            raise ValueError("Cannot compile a demonstration with zero steps.")
        params = extract_parameters(steps)
        code = synthesize_skill_code(demo["name"], demo["description"], steps, params)
        handoff_steps = [i for i, s in enumerate(steps, 1) if s.get("requires_human_handoff")]

        cand_id = ""
        sha = ""
        ast_ok = False
        test_ok = False
        if self._skill_compiler is not None:
            cand = await self._skill_compiler.compile_candidate(
                demo["name"],
                demo["description"] or f"Taught workflow: {demo['name']}",
                code,
                pattern_key=f"demo:{demo['demo_id']}",
                test_args=sample_args or {p: f"sample_{p}" for p in params},
            )
            cand_id = str(cand.get("id") or "")
            sha = str(cand.get("sha256") or "")
            ast_ok = bool(cand.get("ast_clean"))
            test_ok = bool(cand.get("test_passed"))
            status = "compiled" if cand.get("status") == "verified" else "failed"
        else:
            ast_ok, _ = validate_compiled_code(code)
            test_ok, _ = verify_compiled_in_sandbox(code, sample_args or {p: f"sample_{p}" for p in params})
            status = "compiled" if (ast_ok and test_ok) else "failed"

        ts = self._stamp()
        with self._db._lock:
            self._db._conn.execute(
                """
                UPDATE taught_demonstrations
                SET status = ?, parameters_json = ?, compiled_candidate_id = ?, compiled_sha256 = ?, updated_at = ?
                WHERE tenant_id = ? AND demo_id = ?
                """,
                (status, json.dumps(params), cand_id, sha, ts, self._tid, demo["demo_id"]),
            )
            self._db._conn.commit()

        if self._receipts is not None:
            try:
                self._receipts.record(
                    "teach_task_compile",
                    {"demo_id": demo["demo_id"], "name": demo["name"]},
                    f"status={status} candidate_id={cand_id}",
                    status="verified" if status == "compiled" else "failed",
                    action_summary=f"Compiled taught skill: {demo['name']}",
                    verification_reason="ok" if status == "compiled" else "compile_failed",
                    evidence={"candidate_id": cand_id, "handoff_steps": handoff_steps, "params": params},
                )
            except Exception:
                pass
        self._journal.write("teach_task", action="compile", demo_id=demo["demo_id"], status=status, candidate_id=cand_id)
        return {
            "demo_id": demo["demo_id"],
            "name": demo["name"],
            "status": status,
            "parameters": params,
            "step_count": len(steps),
            "human_handoff_steps": handoff_steps,
            "candidate_id": cand_id,
            "ast_clean": ast_ok,
            "test_passed": test_ok,
        }

    def materialize_task_graph(self, demo_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._task_graph is None:
            raise RuntimeError("TaskGraphEngine is not configured.")
        demo = self.get_demo(demo_id)
        if demo is None:
            raise KeyError(f"Unknown demonstration `{demo_id}`.")
        vals = params or {}
        nodes: list[dict[str, Any]] = []
        prev_id = ""
        for idx, st in enumerate(demo["steps"], 1):
            nid = f"s{idx}"
            target = str(st.get("target") or st.get("url") or st.get("kind") or "step")
            for k, v in vals.items():
                target = target.replace("{{" + str(k) + "}}", str(v))
            nodes.append({
                "node_id": nid,
                "title": f"{st.get('kind', 'step')}: {target[:80]}",
                "tool_name": "human" if st.get("requires_human_handoff") else str(st.get("kind") or "action"),
                "depends_on": [prev_id] if prev_id else [],
                "expected_postcondition": str(st.get("expected_postcondition") or "no_error"),
                "strategy_tier": "human" if st.get("requires_human_handoff") else "browser_dom",
            })
            prev_id = nid
        return self._task_graph.create_plan(demo["name"], demo["description"] or demo["name"], nodes)

    def register_into(self, reg: CapabilityRegistry, *, tainted_fn: Any = None) -> None:
        tcheck = tainted_fn or (lambda _txt: [])

        async def _record(args: dict[str, Any]) -> dict[str, Any]:
            try:
                demo_id = str(args.get("demo_id") or "").strip()
                if demo_id and args.get("step"):
                    d = self.append_step(demo_id, args["step"])
                else:
                    raw_steps = args.get("steps") or ([args["step"]] if args.get("step") else [])
                    d = self.start_demo(str(args.get("name") or ""), str(args.get("description") or ""), steps=raw_steps)
            except (ValueError, KeyError, PermissionError) as exc:
                return _err(str(exc))
            return _ok(json.dumps({
                "demo_id": d["demo_id"],
                "name": d["name"],
                "parameters": d["parameters"],
                "step_count": len(d["steps"]),
                "human_handoff_steps": [i for i, s in enumerate(d["steps"], 1) if s.get("requires_human_handoff")],
            }, ensure_ascii=False))

        async def _compile(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = await self.compile_demo(str(args.get("demo_id") or ""), sample_args=args.get("sample_args"))
            except (ValueError, KeyError) as exc:
                return _err(str(exc))
            return _ok(json.dumps(res, ensure_ascii=False))

        async def _list(args: dict[str, Any]) -> dict[str, Any]:
            demos = self.list_demos(limit=int(args.get("limit") or 20))
            return _ok(json.dumps({"demos": demos}, ensure_ascii=False))

        reg.register(CapabilitySpec(
            name="teach_task_record",
            description="Record a sanitized user demonstration workflow (scrubs secrets and marks payment/checkout steps for human handoff).",
            schema={
                "type": "object",
                "properties": {
                    "demo_id": {"type": "string", "description": "Existing demo_id to append a step to."},
                    "name": {"type": "string", "description": "Workflow name when starting a new demonstration."},
                    "description": {"type": "string"},
                    "step": {"type": "object", "description": "Single step {kind, target, url, value, expected_postcondition}."},
                    "steps": {"type": "array", "items": {"type": "object"}, "description": "List of steps when starting a new demo."},
                },
            },
            handler=_record,
            risk=CHANGE,
            never_cover=True,
            decide=lambda a: ASK if tcheck(json.dumps(a, default=str)) else ALLOW,
            describe=lambda a: f"Record taught workflow `{a.get('name') or a.get('demo_id', '')}`?",
        ))
        reg.register(CapabilitySpec(
            name="teach_task_compile",
            description="Compile a recorded demonstration into a parameterized, AST-audited SkillCompiler candidate (requires owner approval via skill_compile_promote before activation).",
            schema={
                "type": "object",
                "properties": {
                    "demo_id": {"type": "string"},
                    "sample_args": {"type": "object"},
                },
                "required": ["demo_id"],
            },
            handler=_compile,
            risk=CHANGE,
            never_cover=True,
            decide=lambda a: ASK if tcheck(str(a.get("demo_id") or "")) else ALLOW,
            describe=lambda a: f"Compile taught workflow `{a.get('demo_id', '')}` into a skill candidate?",
        ))
        reg.register(CapabilitySpec(
            name="teach_task_list",
            description="List recorded Teach-a-Task demonstrations and their compiled skill candidate status.",
            schema={"type": "object", "properties": {"limit": {"type": "integer"}}},
            handler=_list,
            risk=READ,
            decide=ALLOW,
        ))
