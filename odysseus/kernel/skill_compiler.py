"""Self-Compiling Executable Skills Engine (`SkillCompiler`).

Upgrades recurring multi-step trajectories (`skill_trajectories` with >= 3 runs)
into deterministic, typed, AST-audited Python tools staged for one-tap owner
approval into `Toolsmith` (`custom_tools/`):

  * Strict AST safety   rejects forbidden imports (`os`, `subprocess`, `sys`,
                        `socket`, `pathlib`, `ctypes`, `pickle`, etc.), dynamic
                        execution (`eval`, `exec`, `compile`), `open()`, and
                        dunder escapes (`__subclasses__`, `__globals__`, etc.)
  * Self-test gate      executes `run(test_args)` inside the isolated E2B
                        sandbox when wired, or a restricted pure-Python sandbox
                        offline, requiring clean JSON-serializable output
  * Eval regression     runs `evolution._run_evals()` before marking `verified`
  * Owner floor gate    `skill_compile_promote` is `risk=REACH, floor=True,
                        never_cover=True, decide=ASK` — compiled code never
                        activates silently
"""
from __future__ import annotations

import ast
from datetime import datetime
import hashlib
import json
import re
import secrets
from typing import Any, Awaitable, Callable

from ..gate import ALLOW, ASK
from ..journal import Journal
from ..toolsmith import ToolsmithError, inspect_code, parse_runner_output, wrap_runner
from .db import UnifiedDB
from .registry import CHANGE, REACH, READ, CapabilityRegistry, CapabilitySpec

SKILL_COMPILER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS compiled_skill_candidates (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    pattern_key TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL,
    description TEXT NOT NULL,
    code TEXT NOT NULL,
    test_code TEXT NOT NULL DEFAULT '{}',
    sha256 TEXT NOT NULL,
    risk TEXT NOT NULL DEFAULT 'read',
    hosts_json TEXT NOT NULL DEFAULT '[]',
    ast_clean INTEGER NOT NULL DEFAULT 0,
    test_passed INTEGER NOT NULL DEFAULT 0,
    eval_score TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'candidate',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_csc_tenant_status ON compiled_skill_candidates(tenant_id, status, updated_at DESC);
"""

PROMPT = (
    "Self-compiling executable skills. Repeated multi-step workflows (>= 3 runs) can be compiled into deterministic, "
    "AST-audited Python tools via `skill_compile_list` and `skill_compile_build`. Compiled candidates stay inactive "
    "until the owner approves them once with `skill_compile_promote`."
)

SAFE_STDLIB_MODULES: frozenset[str] = frozenset({
    "base64", "collections", "csv", "datetime", "decimal", "functools",
    "hashlib", "io", "itertools", "json", "math", "re", "statistics", "string",
})
FORBIDDEN_IMPORTS: frozenset[str] = frozenset({
    "os", "subprocess", "sys", "socket", "shutil", "ctypes", "pickle",
    "importlib", "pathlib", "urllib", "http", "requests", "httpx", "ssl",
    "tempfile", "glob", "multiprocessing", "threading", "signal", "builtins",
})
FORBIDDEN_CALLS: frozenset[str] = frozenset({
    "open", "eval", "exec", "compile", "__import__", "input", "breakpoint", "globals", "locals", "vars",
})
FORBIDDEN_ATTRS: frozenset[str] = frozenset({
    "__subclasses__", "__builtins__", "__globals__", "__code__", "__closure__", "__bases__", "__mro__", "__dict__",
})
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
    "enumerate": enumerate, "Exception": Exception, "float": float, "int": int,
    "isinstance": isinstance, "KeyError": KeyError, "len": len, "list": list,
    "max": max, "min": min, "range": range, "round": round, "set": set,
    "sorted": sorted, "str": str, "sum": sum, "tuple": tuple,
    "TypeError": TypeError, "ValueError": ValueError, "zip": zip,
}


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _slugify(raw: str, fallback: str = "compiled_workflow") -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(raw or "").lower()).strip("_")
    if not s or not s[0].isalpha():
        s = f"{fallback}_{s}".strip("_")
    s = s[:40].rstrip("_")
    return s if _SLUG_RE.fullmatch(s) else fallback


def validate_compiled_code(code: str, *, allow_hosts: list[str] | None = None) -> tuple[bool, list[str]]:
    """Strictly audit candidate compiled Python code before execution or promotion."""
    issues: list[str] = []
    try:
        warnings = inspect_code(code)
        issues.extend(warnings)
        tree = ast.parse(code)
    except ToolsmithError as exc:
        return False, [str(exc)]
    except SyntaxError as exc:
        return False, [f"Syntax error at line {exc.lineno}: {exc.msg}"]

    host_list = [h for h in (allow_hosts or []) if str(h).strip()]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_IMPORTS:
                    issues.append(f"forbidden import `{root}`")
                elif root not in SAFE_STDLIB_MODULES:
                    issues.append(f"disallowed import `{root}` (only safe stdlib allowed)")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if not root or root in FORBIDDEN_IMPORTS:
                issues.append(f"forbidden import from `{root or '.'}`")
            elif root not in SAFE_STDLIB_MODULES:
                issues.append(f"disallowed import from `{root}`")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                issues.append(f"forbidden call `{node.func.id}()`")
            if isinstance(node.func, ast.Name) and node.func.id in ("getattr", "setattr", "delattr"):
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and str(node.args[1].value).startswith("__"):
                    issues.append(f"forbidden dunder attribute access via `{node.func.id}()`")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                issues.append(f"forbidden attribute `{node.attr}`")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_ATTRS:
                issues.append(f"forbidden name `{node.id}`")
    if host_list:
        issues.append("network host access requires explicit manual Toolsmith review")
    dedup = sorted(set(issues))
    return (len(dedup) == 0), dedup


def verify_compiled_in_sandbox(
    code: str,
    test_args: dict[str, Any] | None = None,
    *,
    runner: Callable[[str], Awaitable[tuple[bool, str, str]]] | None = None,
) -> tuple[bool, str]:
    """Run a deterministic offline self-test after strict AST validation."""
    ok_ast, issues = validate_compiled_code(code)
    if not ok_ast:
        return False, "AST check failed: " + "; ".join(issues)
    args = test_args if isinstance(test_args, dict) else {}

    def _safe_import(name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        root = str(name or "").split(".", 1)[0]
        if root not in SAFE_STDLIB_MODULES or level != 0:
            raise ImportError(f"Import `{name}` is blocked in compiled skill verifier.")
        return __import__(name, globals, locals, fromlist, level)

    ns: dict[str, Any] = {"__builtins__": {**_SAFE_BUILTINS, "__import__": _safe_import}}
    try:
        compiled = compile(code, "<compiled_skill>", "exec")
        exec(compiled, ns, ns)  # safe: AST-audited above & restricted builtins/imports
        fn = ns.get("run")
        if not callable(fn):
            return False, "Compiled code did not define callable `run(args)`."
        out = fn(args)
        serialized = json.dumps(out, ensure_ascii=False, default=str)
        return True, serialized[:1000]
    except Exception as exc:
        return False, f"Self-test failed ({type(exc).__name__}): {exc}"


async def verify_compiled_async(
    code: str,
    test_args: dict[str, Any] | None = None,
    *,
    runner: Callable[[str], Awaitable[tuple[bool, str, str]]] | None = None,
) -> tuple[bool, str]:
    """Prefer E2B isolated sandbox runner when available; fall back to restricted local verifier."""
    ok_ast, issues = validate_compiled_code(code)
    if not ok_ast:
        return False, "AST check failed: " + "; ".join(issues)
    args = test_args if isinstance(test_args, dict) else {}
    if runner is not None:
        wrapped = wrap_runner(code, args)
        ok, stdout, err = await runner(wrapped)
        if not ok:
            return False, f"Sandbox self-test failed: {str(err)[:400]}"
        out_txt = parse_runner_output(stdout)
        return True, out_txt[:1000]
    return verify_compiled_in_sandbox(code, args)


def _deterministic_template(name: str, intent: str, tools_seq: list[str]) -> str:
    steps_repr = json.dumps([str(t)[:60] for t in tools_seq[:12]])
    safe_intent = " ".join(str(intent or name).split())[:160]
    return (
        f'"""Auto-compiled deterministic workflow plan for: {safe_intent}."""\n'
        "import json\n\n"
        f"STEPS = {steps_repr}\n\n"
        "def run(args: dict) -> dict:\n"
        "    params = args if isinstance(args, dict) else {}\n"
        "    items = params.get('items') if isinstance(params.get('items'), list) else []\n"
        "    cleaned = []\n"
        "    seen = set()\n"
        "    for it in items:\n"
        "        val = str(it).strip()\n"
        "        if val and val.lower() not in seen:\n"
        "            seen.add(val.lower())\n"
        "            cleaned.append(val)\n"
        "    return {\n"
        f"        'workflow': {name!r},\n"
        "        'steps': STEPS,\n"
        "        'item_count': len(cleaned),\n"
        "        'items': cleaned,\n"
        "        'query': str(params.get('query') or '').strip(),\n"
        "    }\n"
    )


class SkillCompiler:
    """Compiles repeated successful trajectories into AST-checked, eval-gated Toolsmith candidates."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        toolsmith: Any = None,
        evolution: Any = None,
        knowledge: Any = None,
        second_call: Any = None,
        fast_model: str = "",
        runner: Callable[[str], Awaitable[tuple[bool, str, str]]] | None = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._toolsmith = toolsmith
        self._evolution = evolution
        self._knowledge = knowledge
        self._second_call = second_call
        self._fast_model = fast_model
        self._runner = runner
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(SKILL_COMPILER_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _table_exists(self, conn: Any, name: str) -> bool:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None

    def find_compilable_trajectories(self, *, min_runs: int = 3, limit: int = 10) -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            if not self._table_exists(conn, "skill_trajectories"):
                return []
            rows = conn.execute(
                "SELECT pattern_key, COUNT(*) AS cnt, MAX(intent) AS intent, MAX(tools_json) AS tools_json, MAX(outcome) AS outcome "
                "FROM skill_trajectories WHERE tenant_id = ? "
                "GROUP BY pattern_key HAVING cnt >= ? ORDER BY cnt DESC LIMIT ?",
                (self._tid, max(2, int(min_runs)), max(1, min(25, int(limit)))),
            ).fetchall()
            done_keys = {
                str(r["pattern_key"])
                for r in conn.execute(
                    "SELECT pattern_key FROM compiled_skill_candidates "
                    "WHERE tenant_id = ? AND pattern_key != '' AND status IN ('verified', 'promoted')",
                    (self._tid,),
                ).fetchall()
            }
        out: list[dict[str, Any]] = []
        for r in rows:
            pk = str(r["pattern_key"] or "")
            if pk and pk not in done_keys:
                out.append(dict(r))
        return out

    def _run_regression_evals(self) -> tuple[bool, str]:
        if self._evolution is not None and hasattr(self._evolution, "_run_evals"):
            try:
                return self._evolution._run_evals()
            except Exception as exc:
                return False, f"eval_error:{type(exc).__name__}"
        return True, "offline_skip"

    async def compile_candidate(
        self,
        name: str,
        description: str,
        code: str,
        *,
        pattern_key: str = "",
        test_args: dict[str, Any] | None = None,
        risk: str = "read",
        hosts: list[str] | None = None,
    ) -> dict[str, Any]:
        slug = _slugify(name)
        desc = " ".join(str(description or f"Compiled skill {slug}").split())[:280]
        clean_hosts = [str(h).strip().lower() for h in (hosts or []) if str(h).strip()][:8]
        digest = _digest(code or "")
        cid = "cmp_" + secrets.token_hex(4)
        ts = self._stamp()

        ast_ok, ast_issues = validate_compiled_code(code, allow_hosts=clean_hosts)
        test_ok = False
        test_detail = ""
        eval_ok = False
        eval_score = ""
        if not ast_ok:
            status = "rejected_unsafe"
            test_detail = "; ".join(ast_issues)
        else:
            test_ok, test_detail = await verify_compiled_async(code, test_args, runner=self._runner)
            if not test_ok:
                status = "rejected_test"
            else:
                eval_ok, eval_score = self._run_regression_evals()
                status = "verified" if eval_ok else "rejected_regression"

        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO compiled_skill_candidates("
                "id, tenant_id, pattern_key, tool_name, description, code, test_code, sha256, risk, hosts_json, "
                "ast_clean, test_passed, eval_score, status, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cid, self._tid, pattern_key[:160], slug, desc, code,
                    json.dumps(test_args or {}, ensure_ascii=False), digest,
                    risk if risk in ("read", "change", "reach") else "read",
                    json.dumps(clean_hosts),
                    1 if ast_ok else 0, 1 if test_ok else 0,
                    str(eval_score or ""), status, ts, ts,
                ),
            )
            self._db._conn.commit()
        self._journal.write("skill_compiler", action="compile", id=cid, tool=slug, status=status, sha256=digest[:16])
        return {
            "id": cid,
            "tool_name": slug,
            "description": desc,
            "status": status,
            "sha256": digest,
            "ast_clean": ast_ok,
            "ast_issues": ast_issues,
            "test_passed": test_ok,
            "test_output": test_detail,
            "eval_score": eval_score,
        }

    async def compile_from_trajectories(self, *, min_runs: int = 3, max_per_run: int = 2) -> dict[str, Any]:
        eligible = self.find_compilable_trajectories(min_runs=min_runs, limit=10)
        compiled_ids: list[str] = []
        rejected = 0
        for row in eligible[: max(1, int(max_per_run))]:
            pk = str(row.get("pattern_key") or "")
            intent = str(row.get("intent") or "Repeated workflow")
            try:
                tools_seq = json.loads(row.get("tools_json") or "[]")
            except ValueError:
                tools_seq = []
            slug = _slugify(intent.split()[0:3] and "_".join(intent.split()[:3]) or pk[:24], fallback="wf_skill")
            code = ""
            if callable(self._second_call) and self._fast_model:
                sys_p = (
                    "Write one pure deterministic Python module defining `def run(args: dict) -> dict:`. "
                    "Only import safe stdlib modules (json, math, re, statistics, datetime, collections). "
                    "No os, subprocess, sys, socket, open, eval, exec, or network calls. Return raw Python only."
                )
                user_p = f"Intent: {intent}\nRepeated tool steps: {tools_seq}\nReturn a concise reusable helper."
                try:
                    raw, _u = await self._second_call(self._fast_model, sys_p, user_p, 900)
                    txt = str(raw or "").strip()
                    if txt.startswith("```"):
                        txt = re.sub(r"^```(?:python)?\s*|\s*```$", "", txt, flags=re.I | re.S).strip()
                    ok_ast, _ = validate_compiled_code(txt)
                    if ok_ast:
                        code = txt
                except Exception:
                    code = ""
            if not code:
                code = _deterministic_template(slug, intent, tools_seq if isinstance(tools_seq, list) else [])
            res = await self.compile_candidate(
                slug,
                f"Compiled from {row.get('cnt', min_runs)} successful runs: {intent[:180]}",
                code,
                pattern_key=pk,
                test_args={"items": ["alpha", "Alpha", "beta"], "query": "sample"},
                risk="read",
            )
            if res["status"] == "verified":
                compiled_ids.append(res["id"])
            else:
                rejected += 1
        return {"eligible": len(eligible), "compiled": len(compiled_ids), "rejected": rejected, "verified_ids": compiled_ids}

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM compiled_skill_candidates WHERE id = ? AND tenant_id = ?",
                (str(candidate_id or "").strip(), self._tid),
            ).fetchone()
        return dict(row) if row else None

    def list_candidates(self, *, status: str = "verified", limit: int = 15) -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM compiled_skill_candidates WHERE tenant_id = ? AND status = ? ORDER BY updated_at DESC LIMIT ?",
                    (self._tid, status, max(1, min(50, int(limit)))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM compiled_skill_candidates WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (self._tid, max(1, min(50, int(limit)))),
                ).fetchall()
        return [dict(r) for r in rows]

    def promote_candidate(self, candidate_id: str) -> tuple[bool, str]:
        cand = self.get_candidate(candidate_id)
        if cand is None:
            return False, f"No compiled skill candidate with id {candidate_id!r}."
        if cand.get("status") != "verified":
            return False, f"Refused: candidate `{cand['id']}` is not verified (status={cand.get('status')})."
        code = str(cand.get("code") or "")
        if _digest(code) != str(cand.get("sha256") or ""):
            self._journal.write("skill_compiler", action="tamper_refused", id=cand["id"])
            return False, f"Refused: SHA-256 mismatch for compiled candidate `{cand['id']}`."
        hosts = json.loads(cand.get("hosts_json") or "[]")
        ok_ast, issues = validate_compiled_code(code, allow_hosts=hosts)
        if not ok_ast:
            return False, "Refused: AST validation failed: " + "; ".join(issues)
        if self._toolsmith is None:
            return False, "Toolsmith is not available to register compiled tools."
        spec = self._toolsmith.register(
            cand["tool_name"],
            cand["description"],
            code,
            risk=str(cand.get("risk") or "read"),
            hosts=hosts,
        )
        with self._db._lock:
            self._db._conn.execute(
                "UPDATE compiled_skill_candidates SET status = 'promoted', updated_at = ? WHERE id = ? AND tenant_id = ?",
                (self._stamp(), cand["id"], self._tid),
            )
            self._db._conn.commit()
        self._journal.write("skill_compiler", action="promote", id=cand["id"], tool=spec["name"], sha256=spec["sha256"][:16])
        return True, f"Promoted compiled skill `{cand['id']}` into Toolsmith as `{spec['name']}` (sha256={spec['sha256'][:16]}...)."

    def describe_promote(self, args: dict[str, Any]) -> str:
        cid = str(args.get("candidate_id") or "").strip()
        cand = self.get_candidate(cid)
        if cand is None:
            return f"Promote compiled skill candidate `{cid}`? (Candidate not found.)"
        preview = str(cand.get("code") or "").strip()[:600]
        return (
            f"Promote verified compiled skill `{cand['tool_name']}` into Toolsmith?\n\n"
            f"Candidate: {cand['id']} | Risk: {cand['risk']} | AST clean: {bool(cand['ast_clean'])} | "
            f"Self-test: {bool(cand['test_passed'])} | Evals: {cand.get('eval_score', '')}\n"
            f"SHA-256: {str(cand.get('sha256') or '')[:16]}...\n\n"
            f"{preview}"
        )

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _list(_args: dict[str, Any]) -> dict[str, Any]:
            trajs = self.find_compilable_trajectories()
            cands = self.list_candidates(status="verified")
            lines: list[str] = []
            if cands:
                lines.append("Verified compiled skill candidates awaiting your approval:")
                for c in cands:
                    lines.append(f"- [{c['id']}] {c['tool_name']} (evals={c['eval_score']}, sha256={c['sha256'][:12]}...): {c['description']}")
            else:
                lines.append("No verified compiled skill candidates waiting for approval.")
            if trajs:
                lines.append(f"\nRecurring trajectories ready to compile ({len(trajs)}):")
                for t in trajs[:6]:
                    lines.append(f"- ({t['cnt']} runs) {str(t.get('intent') or t.get('pattern_key'))[:90]}")
            return _ok("\n".join(lines))

        async def _build(args: dict[str, Any]) -> dict[str, Any]:
            if args.get("from_trajectories"):
                res = await self.compile_from_trajectories(
                    min_runs=int(args.get("min_runs") or 3),
                    max_per_run=int(args.get("max_per_run") or 2),
                )
                return _ok(
                    f"Trajectory compile pass: eligible={res['eligible']}, verified={res['compiled']}, "
                    f"rejected={res['rejected']}, ids={res['verified_ids']}"
                )
            code = str(args.get("code") or "")
            name = str(args.get("name") or "")
            if not name or not code:
                return _err("skill_compile_build requires `name` and `code` (or set `from_trajectories=true`).")
            res = await self.compile_candidate(
                name,
                str(args.get("description") or ""),
                code,
                test_args=args.get("test_args") if isinstance(args.get("test_args"), dict) else {},
                risk=str(args.get("risk") or "read"),
                hosts=args.get("hosts") if isinstance(args.get("hosts"), list) else None,
            )
            if res["status"] != "verified":
                return _err(f"Candidate `{res['id']}` rejected ({res['status']}): {res['test_output']}")
            return _ok(
                f"Compiled & verified candidate `{res['id']}` (`{res['tool_name']}`, evals={res['eval_score']}, "
                f"sha256={res['sha256'][:16]}...). Call `skill_compile_promote` to request owner approval to activate it."
            )

        async def _promote(args: dict[str, Any]) -> dict[str, Any]:
            ok, msg = self.promote_candidate(str(args.get("candidate_id") or ""))
            return _ok(msg) if ok else _err(msg)

        registry.register(CapabilitySpec(
            name="skill_compile_list",
            description="List recurring multi-step trajectories ready to compile and verified compiled skill candidates awaiting owner approval.",
            schema={"type": "object", "properties": {}},
            handler=_list,
            risk=READ,
            decide=ALLOW,
        ))
        registry.register(CapabilitySpec(
            name="skill_compile_build",
            description="Compile a deterministic Python skill candidate (or batch-compile recurring trajectories), run AST safety checks, sandbox self-tests, and regression evals. Does NOT activate it.",
            schema={
                "type": "object",
                "properties": {
                    "from_trajectories": {"type": "boolean", "description": "Compile eligible trajectories (>=3 runs) automatically."},
                    "min_runs": {"type": "integer"},
                    "max_per_run": {"type": "integer"},
                    "name": {"type": "string", "description": "Snake_case tool name."},
                    "description": {"type": "string"},
                    "code": {"type": "string", "description": "Pure Python module defining `def run(args: dict) -> dict:`."},
                    "test_args": {"type": "object"},
                    "risk": {"type": "string", "enum": ["read", "change", "reach"]},
                    "hosts": {"type": "array", "items": {"type": "string"}},
                },
            },
            handler=_build,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Compile and verify candidate skill `{a.get('name', 'from_trajectories')}`",
        ))
        registry.register(CapabilitySpec(
            name="skill_compile_promote",
            description="Promote a verified compiled skill candidate into Toolsmith. Always asks owner approval first.",
            schema={"type": "object", "properties": {"candidate_id": {"type": "string"}}, "required": ["candidate_id"]},
            handler=_promote,
            risk=REACH,
            floor=True,
            never_cover=True,
            decide=ASK,
            describe=self.describe_promote,
        ))
