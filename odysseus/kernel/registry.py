"""Declarative Two-Lock Capability Security Kernel.

Replaces error-prone manual tool + gate wiring across multiple files with a single declarative
`CapabilitySpec` registry that enforces Odysseus's security invariants BY CONSTRUCTION:

  1. Fail-closed risk defaults:
       * READ   -> ALLOW (unless taint_egress_fields triggers leak/spill -> ASK)
       * CHANGE -> ASK (must supply a code-written `describe` prompt)
       * REACH  -> ASK + floor=True (never silently delegated to the authority judge)
  2. Automatic Dual-Lock binding:
       * Lock 1: registers `gate.rule(...)` automatically on `registry.bind(gate)`
       * Lock 2: wraps handler with `gate.guarded(...)` automatically for every non-trivial capability
  3. Automatic Taint Middleware:
       * Egress: `taint_egress_fields` automatically checks `Taint.leaked()` and `Taint.spill()`
       * Ingress: `taint_ingress` automatically marks external tool outputs as untrusted in `Taint`
  4. Startup Audit:
       * `registry.audit()` verifies every registered capability before any agent starts and raises
         `KernelSecurityError` on any misconfiguration.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from claude_agent_sdk import ToolAnnotations
from claude_agent_sdk import tool as _sdk_tool

from ..gate import ALLOW, ASK, Gate
from ..search import SERVER

READ = "read"
CHANGE = "change"
REACH = "reach"
RISKS = frozenset({READ, CHANGE, REACH})

_READING = ToolAnnotations(readOnlyHint=True)


class KernelSecurityError(Exception):
    """Raised when a capability violates Two-Lock Security Kernel invariants."""


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
    risk: str = READ
    floor: Callable[[dict[str, Any]], bool] | bool = False
    query: bool = False
    decide: str | Callable[[dict[str, Any]], Any] | None = None
    describe: Callable[[dict[str, Any]], Any] | None = None
    never_cover: bool = False
    taint_ingress: str | None = None
    taint_egress_fields: tuple[str, ...] = ()

    @property
    def full_name(self) -> str:
        return f"mcp__{SERVER}__{self.name}"

    @property
    def effective_floor(self) -> Callable[[dict[str, Any]], bool] | bool:
        if callable(self.floor):
            return self.floor
        return True if self.risk == REACH else bool(self.floor)

    @property
    def needs_lock2(self) -> bool:
        return (
            self.risk != READ
            or self.effective_floor
            or self.decide not in (None, ALLOW)
            or bool(self.taint_egress_fields)
        )

    @property
    def is_pure_read(self) -> bool:
        return self.risk == READ and not self.needs_lock2


class CapabilityRegistry:
    """Single source of truth for registering, auditing, and Two-Lock binding capabilities."""

    def __init__(self) -> None:
        self._specs: dict[str, CapabilitySpec] = {}

    def register(self, spec: CapabilitySpec) -> CapabilitySpec:
        if not spec.name or not isinstance(spec.name, str):
            raise KernelSecurityError("CapabilitySpec.name must be a non-empty string.")
        if spec.risk not in RISKS:
            raise KernelSecurityError(f"Capability {spec.name!r} has invalid risk {spec.risk!r}; expected one of {sorted(RISKS)}.")
        if spec.name in self._specs:
            raise KernelSecurityError(f"Duplicate capability registration: {spec.name!r}.")
        # Fail-closed validation: any capability that can ASK must have a code-written describe prompt.
        can_ask = (
            spec.risk != READ
            or spec.decide not in (None, ALLOW)
            or bool(spec.taint_egress_fields)
        )
        if can_ask and spec.describe is None:
            raise KernelSecurityError(
                f"Capability {spec.name!r} (risk={spec.risk}) can require approval but has no code-written `describe` function."
            )
        self._specs[spec.name] = spec
        return spec

    def capability(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        *,
        risk: str = READ,
        floor: bool = False,
        query: bool = False,
        decide: str | Callable[[dict[str, Any]], Any] | None = None,
        describe: Callable[[dict[str, Any]], Any] | None = None,
        never_cover: bool = False,
        taint_ingress: str | None = None,
        taint_egress_fields: tuple[str, ...] = (),
    ):
        """Decorator that registers an async tool handler into this CapabilityRegistry."""
        def _wrap(fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]):
            self.register(CapabilitySpec(
                name=name,
                description=description,
                schema=schema,
                handler=fn,
                risk=risk,
                floor=floor,
                query=query,
                decide=decide,
                describe=describe,
                never_cover=never_cover,
                taint_ingress=taint_ingress,
                taint_egress_fields=taint_egress_fields,
            ))
            return fn
        return _wrap

    def get(self, name: str) -> CapabilitySpec | None:
        return self._specs.get(name)

    def all(self) -> list[CapabilitySpec]:
        return list(self._specs.values())

    def never_cover_names(self) -> frozenset[str]:
        return frozenset(
            s.full_name for s in self._specs.values()
            if s.never_cover or s.risk == REACH or s.effective_floor
        )

    def audit(self) -> list[str]:
        """Verify security kernel invariants across all registered capabilities. Raises KernelSecurityError on violations."""
        issues: list[str] = []
        for s in self._specs.values():
            if s.risk == REACH and not s.effective_floor:
                issues.append(f"{s.name}: REACH capability must be floor-gated")
            if s.needs_lock2 and s.describe is None:
                issues.append(f"{s.name}: guarded capability missing code-written describe prompt")
            if not s.description.strip():
                issues.append(f"{s.name}: empty description")
        if issues:
            raise KernelSecurityError("CapabilityRegistry audit failed:\n- " + "\n- ".join(issues))
        return [s.name for s in self._specs.values()]

    def _effective_decide(self, spec: CapabilitySpec, gate: Gate | None) -> str | Callable[[dict[str, Any]], Any]:
        base = spec.decide
        if base is None:
            base = ALLOW if spec.risk == READ else ASK
        taint = getattr(gate, "taint", None) if gate is not None else None
        if not spec.taint_egress_fields or taint is None:
            return base

        def _decide_with_taint(args: dict[str, Any]) -> Any:
            outbound = " ".join(str(args.get(f, "")) for f in spec.taint_egress_fields).strip()
            if outbound and (taint.leaked(outbound) or taint.spill(outbound)):
                return ASK
            return base(args) if callable(base) else base
        return _decide_with_taint

    def _wrap_handler(self, spec: CapabilitySpec, gate: Gate | None) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
        fn = spec.handler
        taint = getattr(gate, "taint", None) if gate is not None else None

        if spec.taint_ingress and taint is not None:
            orig = fn
            source_label = spec.taint_ingress

            async def _with_taint(args: dict[str, Any]) -> dict[str, Any]:
                out = await orig(args)
                if isinstance(out, dict) and not out.get("is_error"):
                    taint.saw(source_label)
                    text = " ".join(
                        str(c.get("text", ""))
                        for c in (out.get("content") or [])
                        if isinstance(c, dict) and c.get("type") == "text"
                    )
                    if text:
                        taint.add(text[:8000], source_label)
                return out
            fn = _with_taint

        if gate is not None and spec.needs_lock2:
            fn = gate.guarded(spec.full_name, fn)
        return fn

    def bind(self, gate: Gate | None = None, *, register_rules: bool = True) -> list[Any]:
        """Audit, bind Lock 1 + Lock 2 onto `gate`, and build SDK MCP tool objects."""
        self.audit()
        sdk_tools: list[Any] = []
        for spec in self._specs.values():
            if gate is not None and register_rules:
                gate.rule(
                    spec.full_name,
                    self._effective_decide(spec, gate),
                    spec.describe,
                    floor=spec.effective_floor,
                    query=spec.query,
                )
            wrapped = self._wrap_handler(spec, gate)
            annotations = _READING if spec.is_pure_read else None
            sdk_tools.append(_sdk_tool(spec.name, spec.description, spec.schema, annotations=annotations)(wrapped))
        return sdk_tools

    def stats(self) -> dict[str, Any]:
        specs = self.all()
        return {
            "total": len(specs),
            "read": sum(1 for s in specs if s.risk == READ),
            "change": sum(1 for s in specs if s.risk == CHANGE),
            "reach": sum(1 for s in specs if s.risk == REACH),
            "floor": sum(1 for s in specs if s.effective_floor),
            "locked": sum(1 for s in specs if s.needs_lock2),
        }
