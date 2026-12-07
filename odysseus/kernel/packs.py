"""Vertical Pack Plugin Architecture.

Keeps Odysseus Core a pure, lean, horizontal personal AI OS. Vertical workflows (such as VC deal
flow/Attio/portfolio/round_maths or personal GitHub reading-notes CMS) live in isolated opt-in Packs
under `odysseus/packs/` enabled explicitly via `ODYSSEUS_PACKS` (default: empty = pure horizontal OS).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .registry import CapabilityRegistry


@dataclass
class PackContext:
    """Services and wiring surfaces provided by Core to an enabled vertical Pack."""
    settings: Any
    journal: Any
    ledger: Any
    gate: Any
    shelf: Any
    now: Callable[[], Any]
    host: bool
    firm: bool
    apps: Any = None
    browser: Any = None
    anyapp: Any = None
    connector: Any = None
    shared: Any = None
    own_chat: Any = None
    notify: Callable[[str], Any] | None = None
    on_delivered: Callable[[str], None] | None = None
    late: dict[str, Any] = field(default_factory=dict)


@dataclass
class PackBundle:
    """Everything one vertical Pack contributes to an Assistant instance."""
    name: str
    registry: CapabilityRegistry = field(default_factory=CapabilityRegistry)
    prompts: list[str] = field(default_factory=list)
    playbooks_dir: Path | None = None
    routine_read_tools: tuple[str, ...] = ()
    background_starters: list[Callable[[], Any]] = field(default_factory=list)
    closers: list[Callable[[], Any]] = field(default_factory=list)
    extras: dict[str, Any] = field(default_factory=dict)


class Pack(Protocol):
    name: str
    description: str

    def playbooks_dir(self) -> Path | None: ...
    def setup(self, ctx: PackContext) -> PackBundle: ...


class PackManager:
    """Resolves and loads ONLY the vertical packs explicitly enabled in `ODYSSEUS_PACKS`."""

    def __init__(self, available: dict[str, Callable[[], Pack]] | None = None):
        self._available = dict(available or {})
        self.loaded: list[PackBundle] = []

    def register_factory(self, name: str, factory: Callable[[], Pack]) -> None:
        self._available[name.strip().lower()] = factory

    def available_names(self) -> list[str]:
        return sorted(self._available.keys())

    def enabled_playbooks(self, enabled: tuple[str, ...]) -> list[Path]:
        dirs: list[Path] = []
        for raw in enabled:
            key = raw.strip().lower()
            factory = self._available.get(key)
            if factory is None:
                continue
            pdir = factory().playbooks_dir()
            if pdir is not None and pdir.exists():
                dirs.append(pdir)
        return dirs

    def load_all(self, enabled: tuple[str, ...], ctx: PackContext) -> list[PackBundle]:
        self.loaded = []
        seen: set[str] = set()
        for raw in enabled:
            key = raw.strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            factory = self._available.get(key)
            if factory is None:
                ctx.journal.write("pack", name=key, outcome="unknown")
                continue
            pack = factory()
            bundle = pack.setup(ctx)
            bundle.registry.audit()
            self.loaded.append(bundle)
            ctx.journal.write("pack", name=pack.name, outcome="loaded", tools=len(bundle.registry.all()))
        return self.loaded
