"""A call that keeps the interpreter lock leaves its line in the stall file."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

from game_input_mcp import win32

ROOT = Path(__file__).resolve().parents[1]


def _run(tmp_path: Path, body: str) -> str:
    out = tmp_path / "stall.log"
    code = textwrap.dedent("""
        import ctypes, sys, time
        from pathlib import Path
        from game_input_mcp.stall import StallDump
        dump = StallDump(Path(sys.argv[1]), limit_s=0.6, interval_s=0.05)
        dump.start()
    """) + textwrap.dedent(body) + "\ndump.stop()\n"
    subprocess.run([sys.executable, "-c", code, str(out)], cwd=ROOT, check=True, timeout=30)
    return out.read_text(encoding="utf-8")


def test_a_call_that_holds_the_interpreter_lock_is_dumped(tmp_path):
    # PyDLL keeps the lock during the call, so no Python thread can run.
    text = _run(tmp_path, """
        def holds_the_lock():
            ctypes.PyDLL("kernel32").Sleep(1500)
        holds_the_lock()
        time.sleep(0.3)
    """)
    assert "armed" in text.splitlines()[0]
    assert "in holds_the_lock" in text
    assert "running again after" in text


def test_a_blocked_call_that_releases_the_lock_is_not_a_stall(tmp_path):
    text = _run(tmp_path, "time.sleep(1.5)\n")
    assert "armed" in text
    assert "Timeout" not in text
    assert "running again" not in text


def test_the_lock_timeout_is_set_without_a_broadcast(monkeypatch):
    """SPIF_SENDCHANGE would send a message to every top-level window, hung ones included."""
    calls = []

    class _Fake:
        front = 1

        def __getattr__(self, name):
            return lambda *a: 0

        def SystemParametersInfoW(self, action, param, value, flags):
            calls.append((action, flags))
            return 1

        def GetForegroundWindow(self):
            return self.front

    monkeypatch.setattr(win32, "user32", _Fake())
    monkeypatch.setattr(win32, "find_window_by_pid", lambda pid: 2)
    monkeypatch.setattr(win32, "cancel_menu_mode", lambda hwnd, tid: {})

    win32.focus_window_detailed(1234)

    sets = [flags for action, flags in calls if action == win32.SPI_SETFOREGROUNDLOCKTIMEOUT]
    assert sets == [0, 0]
