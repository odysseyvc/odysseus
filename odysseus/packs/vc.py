"""Optional VC Vertical Pack (`ODYSSEUS_PACKS=vc`).

Isolates venture-capital workflows (Attio CRM, deal pipeline reviews, portfolio tracking,
cap-table round_maths, founder check-ins, DocSend deck viewing, contact leads, pass-watch,
and VC playbooks) so general-purpose Odysseus users carry zero VC bloat in prompts, tools,
or background loops.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..kernel.packs import PackBundle, PackContext
from ..kernel.registry import READ, CapabilitySpec
from ..skills import PLAYBOOKS


def vc_enabled(settings: Any) -> bool:
    packs = tuple(str(p).strip().lower() for p in (getattr(settings, "packs", ()) or ()))
    return "vc" in packs


class VCPack:
    name = "vc"
    description = "Venture capital workflows: Attio deal CRM, portfolio tracking, pipeline review, round maths, founder check-ins, and VC playbooks."

    def playbooks_dir(self) -> Path | None:
        return PLAYBOOKS

    def setup(self, ctx: PackContext) -> PackBundle:
        from .. import rounds as rounds_mod

        bundle = PackBundle(
            name=self.name,
            playbooks_dir=self.playbooks_dir(),
            routine_read_tools=("portfolio_show",),
        )
        # Register pure-math cap-table tool declaratively via the v2 CapabilityRegistry.
        bundle.registry.register(CapabilitySpec(
            name="round_maths",
            description=rounds_mod.SCHEMA[0],
            schema=rounds_mod.SCHEMA[1],
            handler=rounds_mod.handler(ctx.journal),
            risk=READ,
        ))
        return bundle
