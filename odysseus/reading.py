"""Reading one file, wherever it came from.

A file reaches the assistant in three ways: the owner sends it in the chat, the owner sends a link to it, or it is
attached to an email the owner asks about. What happens next is the same each time and lives here: work out what kind
of file it is, turn it into text, have the pages of a short PDF looked at for what the text leaves out, and lay the
result out between the markers the model knows as a file.

Whoever sent it, a file was written by someone else. The block this returns says so, and the caller records it as
material that other people wrote.
"""
from __future__ import annotations

import asyncio
from typing import Any

from .artifacts import convert_to_pdf_local
from .journal import Journal, Ledger
from .ocr import (DOCX_MIME, MAX_BYTES, MAX_CHARS, MAX_SEEN_BYTES, OcrBackend, OcrError, PDF, PPTX_MIME, file_block, pages_text,
                  part_note, pick_pages, resolve_type, shown_in_part, shown_whole)

FILE_TIMEOUT_S = 180     # how long the text-recognition service gets before the owner is told it failed


class Reader:
    def __init__(self, ocr: OcrBackend | None, pages: Any, journal: Journal, ledger: Ledger, daily_usd: float,
                 *, to_pdf: Any = None):
        self._ocr, self._pages, self._journal, self._ledger, self._daily_usd = ocr, pages, journal, ledger, daily_usd
        self._to_pdf = to_pdf

    @property
    def ready(self) -> bool:
        return self._ocr is not None

    async def read(self, data: bytes | None, name: str, mime: str | None, size: int | None = None, source: str = "chat") -> str:
        """The file as a block of text for the model. Raises OcrError, in words for the owner, if it cannot be read."""
        if self._ocr is None:
            raise OcrError("I can't read files yet: no text-recognition key is in my settings.")
        kind = resolve_type(mime, name)
        if data is None or (size or 0) > MAX_BYTES or len(data) > MAX_BYTES:
            raise OcrError("That file is too big for me to fetch. The limit is 20 MB.")
        try:
            result = await asyncio.wait_for(asyncio.to_thread(self._ocr.read, data, kind), FILE_TIMEOUT_S)
        except OcrError:
            raise
        except (Exception, asyncio.TimeoutError) as e:
            self._journal.write("file", name=name, ok=False, source=source, error=f"{type(e).__name__}: {str(e)[:200]}")
            raise OcrError("I could not read that file. The details are in the log.") from None
        # The pages of a short PDF (or converted PPTX/DOCX) are looked at in a run of their own, and what they show comes back as text.
        sights, chosen = None, ()
        if self._pages is not None:
            try:
                visual_data, visual_kind = data, kind
                if kind in (PPTX_MIME, DOCX_MIME):
                    converted = await self._to_pdf(data, name) if self._to_pdf is not None else await asyncio.to_thread(convert_to_pdf_local, data, name)
                    if converted:
                        visual_data, visual_kind = converted, PDF
                if shown_whole(visual_kind, len(visual_data), result.pages):
                    sights, _ = await self._pages(visual_data, result.text[:MAX_CHARS])
                else:
                    # A longer PDF: only the pages with pictures are looked at, picked by code from what text recognition
                    # returned. Looking at sixty pages to find the six with a chart would cost ten times as much.
                    chosen = shown_in_part(visual_kind, len(visual_data), result)
                    part = await asyncio.to_thread(pick_pages, visual_data, chosen) if chosen else b""
                    if part and len(part) <= MAX_SEEN_BYTES:
                        notes, _ = await self._pages(part, pages_text(result.text, chosen), numbers=chosen)
                        sights = part_note(chosen, result) + "\n" + (notes or "(Nothing beyond the text on the pages looked at.)")
            except Exception as e:
                self._journal.write("error", where="reading.pages", error=type(e).__name__)
        self._journal.write("file", name=name, ok=True, type=kind, bytes=len(data), pages=result.pages, chars=len(result.text),
                            seen=sights is not None, sights=len(sights or ""), source=source, **({"looked_at": len(chosen)} if chosen else {}))
        return file_block(name, result, sights)
