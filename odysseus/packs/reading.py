"""Optional Personal Reading-Notes Blog Pack (`ODYSSEUS_PACKS=reading`).

Isolates the GitHub-backed personal reading-notes CMS (`booknotes.py` + `resurface.py`) so it
is never loaded into Odysseus Core unless explicitly enabled.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..kernel.packs import PackBundle, PackContext


def reading_enabled(settings: Any) -> bool:
    packs = tuple(str(p).strip().lower() for p in (getattr(settings, "packs", ()) or ()))
    return "reading" in packs


class ReadingPack:
    name = "reading"
    description = "Personal GitHub reading-notes filing (booknotes) and daily resurfacing."

    def playbooks_dir(self) -> Path | None:
        return None

    def setup(self, ctx: PackContext) -> PackBundle:
        bundle = PackBundle(name=self.name)
        s = ctx.settings
        if ctx.host and getattr(s, "reading_repo", "") and getattr(s, "reading_token", ""):
            from .. import booknotes
            desk = booknotes.Desk(
                booknotes.Shelf(
                    booknotes.GitHubFiles(s.reading_repo, s.reading_token, s.reading_branch),
                    ctx.journal,
                    state=s.data_dir / "reading.json",
                ),
                ctx.gate,
                ctx.journal,
            )
            bundle.extras["reading_desk"] = desk
        return bundle
