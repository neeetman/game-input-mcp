"""Dump every thread's stack when the whole process stands still.

The slow-request log in ipc.py needs a running Python thread, so it stays silent
when a call keeps the interpreter lock. faulthandler's timer is a C thread that
does not need the lock: a small Python thread re-arms it all the time, and when
that thread cannot run for ``limit_s`` the stacks go to the file.
"""
from __future__ import annotations

import faulthandler
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger("game-input-daemon.stall")

LIMIT_S = 5.0
INTERVAL_S = 1.0


class StallDump:
    def __init__(self, path: Path, limit_s: float = LIMIT_S, interval_s: float = INTERVAL_S) -> None:
        self.path = Path(path)
        self.limit_s = limit_s
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._file = None  # kept open: faulthandler writes to its descriptor

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("a", encoding="utf-8")
        self._note(f"armed, limit {self.limit_s:g} s")
        self._arm()
        self._thread = threading.Thread(target=self._run, name="stall-dump", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        faulthandler.cancel_dump_traceback_later()
        if self._file is not None:
            self._file.close()
            self._file = None

    def _arm(self) -> None:
        faulthandler.dump_traceback_later(self.limit_s, file=self._file)

    def _note(self, text: str) -> None:
        self._file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
        self._file.flush()

    def _run(self) -> None:
        last = time.monotonic()
        while not self._stop.wait(self.interval_s):
            now = time.monotonic()
            gap, last = now - last, now
            self._arm()
            if gap >= self.limit_s:
                # The dump itself carries no time of day.
                self._note(f"running again after {gap:.1f} s without a Python thread; the stacks are above")
                log.warning("the process stood still for %.1f s; stacks in %s", gap, self.path)
