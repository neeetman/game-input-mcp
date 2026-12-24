"""A shell flyout that keeps the foreground is closed with one Escape; no other window gets a key."""
from __future__ import annotations

import pytest

from game_input_mcp import win32
from tests.test_focus_no_wait import FRONT, TARGET, _FakeUser32

DESKTOP = 3


class _Flyout(_FakeUser32):
    """The front window refuses to give way until it is closed."""

    closed = False

    def SetForegroundWindow(self, hwnd):
        self.calls.append(("SetForegroundWindow", hwnd))
        if self.closed:
            self.front = hwnd
        return int(self.closed)


@pytest.fixture
def focus(monkeypatch):
    def run(process, *, escape_works=True, swaps_to=None):
        fake, sent = _Flyout(sfw_works_after=0), []

        def name_of(hwnd):
            name = {FRONT: process, TARGET: "Game.exe", DESKTOP: "explorer.exe"}[hwnd]
            if swaps_to and hwnd == FRONT and fake.named("AttachThreadInput"):
                fake.front = swaps_to
            return name

        def send(inputs):
            sent.append((fake.front, [(i.u.ki.wScan, bool(i.u.ki.dwFlags & win32.KEYEVENTF_KEYUP)) for i in inputs]))
            if escape_works:
                fake.closed, fake.front = True, DESKTOP
            return len(inputs)

        monkeypatch.setattr(win32, "user32", fake)
        monkeypatch.setattr(win32, "find_window_by_pid", lambda pid: TARGET)
        monkeypatch.setattr(win32, "window_process", name_of)
        monkeypatch.setattr(win32, "_send_inputs", send)
        return win32.focus_window_detailed(1234), sent
    return run


@pytest.mark.parametrize("process", ["SearchHost.exe", "StartMenuExperienceHost.exe", "ShellExperienceHost.exe"])
def test_a_flyout_is_closed_once_and_the_target_asked_again(focus, process):
    out, sent = focus(process)
    assert out["success"] and out["shell_flyout_closed"] is True
    assert out["fg_before_process"] == process and out["final_fg_process"] == "Game.exe"
    assert sent == [(FRONT, [(0x01, False), (0x01, True)])]


@pytest.mark.parametrize("process", ["notepad.exe", "explorer.exe", None])
def test_no_key_goes_to_any_other_window(focus, process):
    out, sent = focus(process)
    assert not out["success"] and out["shell_flyout_closed"] is None and sent == []
    assert out["final_fg_process"] == process


def test_a_flyout_that_stays_open_gets_one_escape_only(focus):
    out, sent = focus("SearchHost.exe", escape_works=False)
    assert not out["success"] and out["shell_flyout_closed"] is False and len(sent) == 1
    assert out["final_fg_process"] == "SearchHost.exe"


def test_no_key_when_another_window_came_to_the_front_meanwhile(focus):
    out, sent = focus("SearchHost.exe", swaps_to=DESKTOP)
    assert out["shell_flyout_closed"] is None and sent == []
