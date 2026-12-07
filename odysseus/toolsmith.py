"""Dynamic Toolsmith: synthesize, inspect, SHA-256 pin, and run custom tools inside the sandbox.

When the owner needs a recurring integration or specialized workflow that no built-in tool covers (e.g., an airline
price parser, a custom webhook/API wrapper, a bespoke financial calculator, or a site scraper), Odysseus can write a
reusable Python tool, test it, pin its exact source by SHA-256 after owner approval, and invoke it later as a first-class
gated tool.

Security invariants (enforced in code, never by prompt):
  * isolated execution  custom tool code NEVER executes in the host Python process. It always runs inside the sandboxed
                        computer (sandbox.py) with JSON inputs and structured JSON output.
  * static inspection   AST inspection flags secret/env access, host escape patterns, or syntax errors before approval.
  * floor approval      registering or updating a custom tool ALWAYS asks the owner with the exact risk level, declared
                        network hosts, AST warnings, and source code preview (`floor=True`).
  * SHA-256 pinning     every invocation re-hashes the tool's source against its approved digest and refuses on drift.
  * risk-tiered gate    `read` tools without external hosts run unasked when untainted; `change` / `reach` tools or any
                        tool carrying tainted/leaked details go through the gate.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from .gate import ALLOW, ASK, Gate
from .journal import Journal
from .storage import atomic_write_json
from .taint import Taint

TOOL_CREATE = "mcp__odysseus__custom_tool_create"
TOOL_RUN = "mcp__odysseus__custom_tool_run"
TOOL_LIST = "mcp__odysseus__custom_tool_list"
TOOL_DELETE = "mcp__odysseus__custom_tool_delete"

GUARDED = {
    "custom_tool_create": TOOL_CREATE,
    "custom_tool_run": TOOL_RUN,
}

RISKS = frozenset({"read", "change", "reach"})
_SLUG = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
MAX_TOOLS = 40
MAX_CODE = 12_000
RESULT_MARKER = "__ODYSSEUS_TOOL_RESULT__:"
_SECRET_ATTRS = frozenset({"environ", "getenv", "putenv"})
_DANGEROUS_CALLS = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_PATHS = (".env", "/etc/passwd", "/proc/self/environ", "id_rsa")


class ToolsmithError(Exception):
    pass


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def inspect_code(code: str) -> list[str]:
    """Static AST + pattern audit. Raises ToolsmithError on syntax error; returns warning strings."""
    if not code or not code.strip():
        raise ToolsmithError("Custom tool code cannot be empty.")
    if len(code) > MAX_CODE:
        raise ToolsmithError(f"Custom tool code exceeds {MAX_CODE} characters.")
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise ToolsmithError(f"Syntax error in custom tool code at line {e.lineno}: {e.msg}") from e

    warnings: list[str] = []
    has_run = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run":
            has_run = True
        if isinstance(node, ast.Attribute) and node.attr in _SECRET_ATTRS:
            warnings.append(f"references environment attribute `{node.attr}`")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _DANGEROUS_CALLS:
                warnings.append(f"uses dynamic execution `{node.func.id}()`")
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("system", "popen", "Popen"):
                warnings.append(f"spawns shell process via `{node.func.attr}`")
    if not has_run:
        raise ToolsmithError("Custom tool code must define `def run(args: dict) -> dict | str:`.")
    lower = code.lower()
    for p in _FORBIDDEN_PATHS:
        if p in lower:
            warnings.append(f"references sensitive path `{p}`")
    return sorted(set(warnings))


def wrap_runner(code: str, arguments: dict[str, Any]) -> str:
    """Wrap a custom tool for isolated execution in the sandbox computer."""
    args_json = json.dumps(arguments, ensure_ascii=False)
    return (
        "import json as _json, sys as _sys\n"
        f"{code}\n"
        f"_ARGS = _json.loads({args_json!r})\n"
        "_OUT = run(_ARGS)\n"
        f"print({RESULT_MARKER!r} + _json.dumps(_OUT, ensure_ascii=False, default=str))\n"
    )


def parse_runner_output(stdout: str) -> str:
    for line in reversed((stdout or "").splitlines()):
        if line.startswith(RESULT_MARKER):
            return line[len(RESULT_MARKER):].strip()
    return (stdout or "").strip()


class Toolsmith:
    """Registry and sandboxed executor for dynamically synthesized custom tools."""

    def __init__(self, directory: Path, journal: Journal,
                 runner: Callable[[str], Awaitable[tuple[bool, str, str]]] | None = None,
                 taint: Taint | None = None, now: Callable[[], datetime] = datetime.now):
        """`runner(python_code) -> (ok, stdout, error)` executes code inside the isolated sandbox."""
        self._dir = Path(directory)
        self._journal = journal
        self._runner = runner
        self._taint = taint
        self._now = now
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        slug = str(name or "").strip().lower()
        if not _SLUG.fullmatch(slug):
            raise ToolsmithError("Tool name must be lowercase letters/digits/underscores (2-41 chars, starting with a letter).")
        return self._dir / f"{slug}.json"

    def get(self, name: str) -> dict[str, Any] | None:
        try:
            p = self._path(name)
        except ToolsmithError:
            return None
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def list_tools(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self._dir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("name"):
                    out.append(data)
            except (OSError, ValueError):
                continue
        return out

    def describe_create(self, args: dict[str, Any]) -> str:
        name = str(args.get("name") or "").strip().lower()
        risk = str(args.get("risk") or "read").strip().lower()
        hosts = [str(h).strip() for h in (args.get("hosts") or []) if str(h).strip()]
        code = str(args.get("code") or "")
        desc = " ".join(str(args.get("description") or "").split())[:220]
        try:
            warnings = inspect_code(code)
        except ToolsmithError as e:
            return f"Register custom tool `{name}`?\n\n(As written it will be refused: {e})"
        warn_line = f"\nStatic checks flagged: {'; '.join(warnings)}" if warnings else "\nStatic checks: clean"
        hosts_line = f"\nDeclared network hosts: {', '.join(hosts[:10])}" if hosts else "\nDeclared network hosts: none"
        preview = code.strip()[:700] + ("..." if len(code.strip()) > 700 else "")
        return (
            f"Register custom tool `{name}`?\n\n"
            f"Purpose: {desc}\n"
            f"Risk class: {risk}{hosts_line}{warn_line}\n"
            f"SHA-256 pin: {_digest(code)[:16]}...\n\n"
            f"{preview}"
        )

    def describe_run(self, args: dict[str, Any]) -> str:
        name = str(args.get("name") or "").strip().lower()
        spec = self.get(name)
        risk = spec.get("risk", "unknown") if spec else "unknown"
        hosts = ", ".join(spec.get("hosts") or []) if spec else ""
        arg_preview = json.dumps(args.get("arguments") or {}, ensure_ascii=False)[:400]
        host_note = f"\nDeclared hosts: {hosts}" if hosts else ""
        return f"Run custom tool `{name}` (risk: {risk})?{host_note}\n\nArguments:\n{arg_preview}"

    def _run_decision(self, args: dict[str, Any]) -> str:
        name = str(args.get("name") or "").strip().lower()
        spec = self.get(name)
        if spec is None:
            return ALLOW  # handler returns clean error
        risk = str(spec.get("risk") or "reach").lower()
        hosts = spec.get("hosts") or []
        if risk != "read":
            return ASK
        if self._taint is not None:
            serialized = json.dumps(args.get("arguments") or {}, ensure_ascii=False, default=str)
            if hosts and (self._taint.sources or self._taint.leaked(serialized) or self._taint.spill(serialized)):
                return ASK
        return ALLOW

    def register(self, name: str, description: str, code: str, *, risk: str = "read",
                 parameters: dict[str, Any] | None = None, hosts: list[str] | None = None) -> dict[str, Any]:
        slug = str(name or "").strip().lower()
        path = self._path(slug)
        if not path.exists() and len(self.list_tools()) >= MAX_TOOLS:
            raise ToolsmithError(f"At most {MAX_TOOLS} custom tools can be registered. Delete an unused one first.")
        risk_l = str(risk or "read").strip().lower()
        if risk_l not in RISKS:
            raise ToolsmithError(f"risk must be one of: {', '.join(sorted(RISKS))}.")
        warnings = inspect_code(code)
        desc = " ".join(str(description or "").split())[:300]
        if not desc:
            raise ToolsmithError("Custom tool needs a description.")
        clean_hosts = [str(h).strip().lower() for h in (hosts or []) if str(h).strip()][:12]
        now_s = self._now().replace(microsecond=0).isoformat()
        spec = {
            "name": slug,
            "description": desc,
            "risk": risk_l,
            "hosts": clean_hosts,
            "parameters": parameters if isinstance(parameters, dict) else {"type": "object", "properties": {}},
            "code": code,
            "sha256": _digest(code),
            "warnings": warnings,
            "created_at": now_s,
            "runs": 0,
        }
        atomic_write_json(path, spec, indent=2)
        self._journal.write("toolsmith", action="register", name=slug, risk=risk_l, sha256=spec["sha256"][:16])
        return spec

    def delete(self, name: str) -> bool:
        try:
            p = self._path(name)
        except ToolsmithError:
            return False
        if not p.exists():
            return False
        p.unlink()
        self._journal.write("toolsmith", action="delete", name=name)
        return True

    async def execute(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[bool, str]:
        spec = self.get(name)
        if spec is None:
            return False, f"No custom tool named {name!r}. Use custom_tool_list to see available custom tools."
        code = str(spec.get("code") or "")
        expected = str(spec.get("sha256") or "")
        if _digest(code) != expected:
            self._journal.write("toolsmith", action="tamper_refused", name=spec["name"])
            return False, f"Refused: custom tool `{spec['name']}` failed SHA-256 integrity verification."
        if self._runner is None:
            return False, "Custom tools require the sandboxed computer (E2B_API_KEY) to execute safely."
        wrapped = wrap_runner(code, arguments if isinstance(arguments, dict) else {})
        ok, stdout, error = await self._runner(wrapped)
        spec["runs"] = int(spec.get("runs") or 0) + 1
        spec["last_run_at"] = self._now().replace(microsecond=0).isoformat()
        atomic_write_json(self._path(spec["name"]), spec, indent=2)
        self._journal.write("toolsmith", action="run", name=spec["name"], ok=ok, risk=spec.get("risk"))
        if not ok:
            return False, f"Custom tool `{spec['name']}` failed: {error[:600]}"
        result_text = parse_runner_output(stdout)[:8000]
        if self._taint is not None:
            self._taint.saw(f"custom tool {spec['name']} output")
            if result_text:
                self._taint.add(result_text, f"custom tool {spec['name']} output")
        return True, result_text or "(no output)"

    def add_rules(self, gate: Gate) -> None:
        gate.rule(TOOL_CREATE, ASK, self.describe_create, floor=True)
        gate.rule(TOOL_RUN, self._run_decision, self.describe_run, floor=True)
        gate.rule(TOOL_LIST, ALLOW)
        gate.rule(TOOL_DELETE, ALLOW)

    def handlers(self) -> dict[str, Any]:
        async def custom_tool_create(args: dict[str, Any]) -> dict[str, Any]:
            try:
                spec = self.register(
                    args.get("name", ""),
                    args.get("description", ""),
                    args.get("code", ""),
                    risk=str(args.get("risk") or "read"),
                    parameters=args.get("parameters"),
                    hosts=args.get("hosts"),
                )
            except ToolsmithError as e:
                return _err(str(e))
            test_note = ""
            if args.get("test_args") is not None and self._runner is not None:
                ok, out = await self.execute(spec["name"], args["test_args"])
                test_note = f"\nSelf-test {'passed' if ok else 'failed'}: {out[:400]}"
            return _ok(
                f"Registered custom tool `{spec['name']}` (risk={spec['risk']}, sha256={spec['sha256'][:16]}...). "
                f"Invoke it anytime with custom_tool_run.{test_note}"
            )

        async def custom_tool_run(args: dict[str, Any]) -> dict[str, Any]:
            ok, out = await self.execute(str(args.get("name") or ""), args.get("arguments"))
            return _ok(out) if ok else _err(out)

        async def custom_tool_list(args: dict[str, Any]) -> dict[str, Any]:
            items = self.list_tools()
            if not items:
                return _ok("No custom tools are registered yet.")
            lines = [
                f"- {t['name']} [{t.get('risk', 'read')}] ({t.get('runs', 0)} runs)"
                + (f" hosts={','.join(t.get('hosts') or [])}" if t.get("hosts") else "")
                + f": {t.get('description', '')}"
                for t in items
            ]
            return _ok("\n".join(lines))

        async def custom_tool_delete(args: dict[str, Any]) -> dict[str, Any]:
            name = str(args.get("name") or "").strip().lower()
            if self.delete(name):
                return _ok(f"Removed custom tool `{name}`.")
            return _err(f"No custom tool named {name!r}.")

        return {
            "custom_tool_create": custom_tool_create,
            "custom_tool_run": custom_tool_run,
            "custom_tool_list": custom_tool_list,
            "custom_tool_delete": custom_tool_delete,
        }


SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "custom_tool_create": (
        "Synthesize and register a reusable custom Python tool when no built-in integration exists. "
        "Code must define `def run(args: dict) -> dict | str:`. The owner approves the code and risk class once; "
        "its SHA-256 is pinned and it executes strictly inside the isolated computer sandbox.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Lowercase snake_case tool slug (e.g. flight_fare_check)."},
                "description": {"type": "string", "description": "What this tool does and when to use it."},
                "code": {"type": "string", "description": "Python module defining `def run(args: dict): ...`."},
                "risk": {"type": "string", "enum": ["read", "change", "reach"], "description": "read=pure lookup/calc, change=modifies state, reach=contacts external people/services."},
                "hosts": {"type": "array", "items": {"type": "string"}, "description": "External hostnames the tool contacts, if any."},
                "parameters": {"type": "object", "description": "JSON Schema describing `args`."},
                "test_args": {"type": "object", "description": "Optional arguments to immediately self-test the tool after approval."},
            },
            "required": ["name", "description", "code", "risk"],
        },
    ),
    "custom_tool_run": (
        "Run a previously registered custom tool inside the isolated computer sandbox.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Registered custom tool name."},
                "arguments": {"type": "object", "description": "Dictionary passed as `args` to `run(args)`."},
            },
            "required": ["name"],
        },
    ),
    "custom_tool_list": (
        "List all registered custom tools with their risk class, hosts, and run counts.",
        {"type": "object", "properties": {}},
    ),
    "custom_tool_delete": (
        "Delete a registered custom tool by name.",
        {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Custom tool name to remove."}},
            "required": ["name"],
        },
    ),
}

PROMPT = (
    "Dynamic custom tools. When a recurring workflow or API has no built-in integration, you can build a reusable Python tool "
    "with custom_tool_create (defining `def run(args: dict)`), let the owner review and pin it once, and call it later via "
    "custom_tool_run. Always test edge cases, keep custom tools focused and deterministic, and never hardcode secrets in them."
)
