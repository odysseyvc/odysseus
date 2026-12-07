"""Opt-in Vertical Packs for Odysseus v2.

By default (`ODYSSEUS_PACKS=""`), Odysseus boots as a pure, lean, horizontal personal AI OS.
Vertical workflows opt in cleanly via `ODYSSEUS_PACKS=vc` or `ODYSSEUS_PACKS=vc,reading`.
"""
from __future__ import annotations

from ..kernel.packs import PackManager
from .reading import ReadingPack
from .vc import VCPack


def default_pack_manager() -> PackManager:
    mgr = PackManager()
    mgr.register_factory("vc", VCPack)
    mgr.register_factory("reading", ReadingPack)
    return mgr


__all__ = ["VCPack", "ReadingPack", "default_pack_manager"]
