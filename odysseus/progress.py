"""Is a task getting anywhere? Decided by code from the calls it makes, and used to end one that is not.

A task used to end the moment its estimated cost reached a fixed sum, whatever it was doing: a long piece of work nearly
done was cut off at fifty cents, and the owner was left with half of it. And nothing ended a task that was going nowhere
cheaply: the same call made again and again, or call after call failing, could run on until the same sum was reached.
Those are two different things, and money measures neither.

So the sum is now a mark and not a wall (agent.py): a task that passes it carries on, up to a ceiling several times
higher, for as long as it is making progress. And a task that is not making progress is ended at once, at any cost, by the
two signs here. Both are read from what the task does, not from what the model says about how it is going.

    repeating   the same tool has been asked for with the same inputs three times. Nothing has changed between them
                that the task itself did, so a fourth will not differ.
    failing     four tool calls in a row have come back as errors. Something the task depends on is not there.

A task ended this way says so and gives what it has, so the owner can say what to do differently. What this cannot see:
a task that makes different calls each time and still goes round in circles. The ceiling is what ends that.
"""
from __future__ import annotations

from collections import deque
import hashlib
import json
from typing import Any

SAME_CALL = 3           # times the same call may be asked for
FAILS_IN_A_ROW = 4      # tool results in a row that are errors
WHY = {
    "repeating": "it was asking for the same thing over and over and getting nowhere",
    "failing": "one step after another was failing",
    "cycling": "it was repeating the same sequence of steps in a loop",
    "cap": "it hit the per-task call limit for a single tool",
}
_PER_TURN_CAPS = {
    "web_search_many": 35,
    "spawn_agents": 20,
}


class Progress:
    def __init__(self) -> None:
        self._asked: dict[str, int] = {}
        self._fails = 0
        self.steps = 0
        self._recent_outcomes: deque[bool] = deque(maxlen=10)
        self._history: deque[tuple[str, str]] = deque(maxlen=16)
        self._seen_outputs: dict[tuple[str, str], int] = {}
        self._tool_counts: dict[str, int] = {}
        self._last_key: str = ""
        self._cycling = False
        self._cap_hit = False

    def asked(self, tool: str, inputs: Any) -> None:
        """A tool was asked for. Reading the same thing twice is ordinary; a third time is a loop."""
        key = hashlib.sha256((str(tool) + json.dumps(inputs, sort_keys=True, default=str, ensure_ascii=False)).encode("utf-8")).hexdigest()
        self._asked[key] = self._asked.get(key, 0) + 1
        self._last_key = key
        self.steps += 1
        short = str(tool).rsplit("__", 1)[-1]
        cnt = self._tool_counts.get(short, 0) + 1
        self._tool_counts[short] = cnt
        cap = _PER_TURN_CAPS.get(short)
        if cap is not None and cnt >= cap:
            self._cap_hit = True

    def came_back(self, failed: bool, *, is_mutation: bool = False, rate_limited: bool = False) -> None:
        if rate_limited:
            return
        if not failed and is_mutation:
            # A successful mutation changes environment state; earlier reads/failed checks aren't a loop.
            self._fails = 0
            self._asked.clear()
            self._recent_outcomes.clear()
            self._history.clear()
            return
        self._fails = self._fails + 1 if failed else 0
        self._recent_outcomes.append(bool(failed))

    def observe_result(self, tool: str, inputs: Any, result_text: str) -> str:
        """Track (call, result) cycles and collapse exact duplicate >=512-char tool outputs."""
        text = str(result_text or "")
        call_key = hashlib.sha256((str(tool) + json.dumps(inputs, sort_keys=True, default=str, ensure_ascii=False)).encode("utf-8")).hexdigest()[:20]
        res_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:20]
        pair = (call_key, res_hash)
        self._history.append(pair)
        # Detect period 2..4 oscillation cycles (A,B,A,B or A,B,C,A,B,C)
        hist = list(self._history)
        for period in (2, 3, 4):
            if len(hist) >= period * 2 and hist[-period:] == hist[-2 * period:-period]:
                self._cycling = True
                break
        if len(text) >= 512:
            seen_n = self._seen_outputs.get(pair, 0) + 1
            self._seen_outputs[pair] = seen_n
            if seen_n >= 2:
                short = str(tool).rsplit("__", 1)[-1]
                return f"[Identical result to earlier {short} call ({len(text)} chars) — reuse the previous output.]"
        return text

    def stuck(self) -> str:
        """'' while the task is getting somewhere; otherwise which sign says it is not."""
        if self._cap_hit:
            return "cap"
        if self._cycling:
            return "cycling"
        if any(n >= SAME_CALL for n in self._asked.values()):
            return "repeating"
        if self._fails >= FAILS_IN_A_ROW or (len(self._recent_outcomes) >= 8 and sum(self._recent_outcomes) >= 7):
            return "failing"
        return ""
