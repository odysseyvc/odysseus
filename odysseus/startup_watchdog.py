"""Stdlib-only startup liveness watchdog with thread traceback forensics and lock-free exit escort."""
from __future__ import annotations

import faulthandler
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

RESTART_EXIT_CODE = 75
_LOCK = threading.Lock()
_ACTIVE: "StartupWatchdog | None" = None


class StartupWatchdog:
    """Monitors startup imports/bootstrap and hard-exits on deadlocks with all-thread stack dumps."""

    def __init__(
        self,
        *,
        timeout_s: float = 180.0,
        log_path: Path | None = None,
        _exit_fn: Callable[[int], None] | None = None,
        _escort_delay_s: float = 10.0,
    ):
        self._timeout_s = max(0.05, float(timeout_s))
        self._log_path = Path(log_path) if log_path is not None else None
        self._exit_fn = _exit_fn or os._exit
        self._escort_delay_s = max(0.05, float(_escort_delay_s))
        self._stop_ev = threading.Event()
        self._deadline = time.monotonic() + self._timeout_s
        self._phase = "init"
        self._thread: threading.Thread | None = None
        self.tripped = False

    def start(self) -> "StartupWatchdog":
        if self._thread is not None:
            return self
        t = threading.Thread(target=self._watch, name="startup-watchdog", daemon=True)
        self._thread = t
        t.start()
        return self

    def report_progress(self, expected_s: float = 60.0, phase: str = "") -> None:
        with _LOCK:
            if self._stop_ev.is_set():
                return
            ext = min(900.0, max(0.05, float(expected_s)))
            self._deadline = max(self._deadline, time.monotonic() + ext)
            if phase:
                self._phase = str(phase)[:120]

    def disarm(self) -> None:
        self._stop_ev.set()

    def _dump_forensics(self) -> None:
        if self._log_path is None:
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            meta = {"event": "startup_watchdog_timeout", "phase": self._phase, "ts": time.time()}
            with self._log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(meta) + "\n")
                faulthandler.dump_traceback(file=f, all_threads=True)
                f.write("\n---\n")
        except Exception:
            pass

    def _watch(self) -> None:
        while not self._stop_ev.is_set():
            now = time.monotonic()
            with _LOCK:
                rem = self._deadline - now
            if rem <= 0:
                break
            self._stop_ev.wait(timeout=min(0.25, rem))
        if self._stop_ev.is_set():
            return
        self.tripped = True

        # Spawn lock-free exit escort FIRST so slow/wedged traceback dumping cannot hang exit
        def _escort() -> None:
            time.sleep(self._escort_delay_s)
            if not self._stop_ev.is_set():
                self._exit_fn(RESTART_EXIT_CODE)

        threading.Thread(target=_escort, name="startup-exit-escort", daemon=True).start()
        self._dump_forensics()
        self._exit_fn(RESTART_EXIT_CODE)


def arm(
    timeout_s: float = 180.0,
    *,
    log_path: Path | None = None,
    _exit_fn: Callable[[int], None] | None = None,
    _escort_delay_s: float = 10.0,
) -> StartupWatchdog:
    global _ACTIVE
    with _LOCK:
        if _ACTIVE is not None:
            _ACTIVE.disarm()
        wd = StartupWatchdog(
            timeout_s=timeout_s,
            log_path=log_path,
            _exit_fn=_exit_fn,
            _escort_delay_s=_escort_delay_s,
        ).start()
        _ACTIVE = wd
        return wd


def report_progress(expected_s: float = 60.0, phase: str = "") -> None:
    if _ACTIVE is not None:
        _ACTIVE.report_progress(expected_s, phase)


def disarm() -> None:
    global _ACTIVE
    if _ACTIVE is not None:
        _ACTIVE.disarm()
        _ACTIVE = None
