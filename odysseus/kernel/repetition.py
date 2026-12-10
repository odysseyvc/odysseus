"""O(n) streaming and post-completion repetition loop detector."""
from __future__ import annotations

from collections import Counter


def is_runaway_repetition(text: str, *, min_chars: int = 2000) -> bool:
    """Detect degenerate repetitive tail loops without false-flagging ordinary prose or varied tables."""
    s = str(text or "")
    if len(s) < min_chars:
        return False
    tail = s[-12_000:]
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    if len(lines) >= 16:
        unique_ratio = len(set(lines)) / len(lines)
        most_common = Counter(lines).most_common(1)[0][1]
        if unique_ratio <= 0.35 and most_common >= 8:
            return True

    # Sliding 60-char anchor check for single-line / unbroken token repetition
    win = 60
    if len(tail) >= win * 10:
        distinct_lines_ratio = (len(set(lines)) / max(1, len(lines))) if lines else 0.0
        if not lines or distinct_lines_ratio <= 0.55:
            anchors: set[str] = set()
            step = max(win, len(tail) // 16)
            for pos in range(0, len(tail) - win, step):
                chunk = tail[pos:pos + win]
                if len(set(chunk.strip())) <= 2:
                    continue
                if chunk in anchors:
                    continue
                anchors.add(chunk)
                if tail.count(chunk) >= 8:
                    return True
    return False


class RunawayStreamWatch:
    """Incremental amortized O(n) monitor that trips early on runaway streaming loops."""

    def __init__(self, *, first_check_chars: int = 16_000, step_chars: int = 4_000):
        self._buf: list[str] = []
        self._total = 0
        self._next_check = max(2000, int(first_check_chars))
        self._step = max(1000, int(step_chars))
        self.tripped = False

    def feed(self, chunk: str) -> bool:
        if self.tripped:
            return True
        s = str(chunk or "")
        if not s:
            return False
        self._buf.append(s)
        self._total += len(s)
        if self._total >= self._next_check:
            joined = "".join(self._buf)
            # Keep only recent window in buffer for bounded memory
            if len(joined) > 24_000:
                joined = joined[-16_000:]
                self._buf = [joined]
            if is_runaway_repetition(joined):
                self.tripped = True
                return True
            self._next_check = self._total + self._step
        return False
