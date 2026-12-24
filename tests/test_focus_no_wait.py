"""Focusing never waits for another window's thread without a limit."""
from __future__ import annotations

import pytest

from game_input_mcp import win32

TARGET, FRONT = 2, 1
BLOCKING = {"ShowWindow", "BringWindowToTop", "SendMessageW", "SetFocus", "SetActiveWindow"}


class _FakeUser32:
    def __init__(self, *, sfw_works_after: int, front_answers: bool = True, target_busy_for: int = 0, answers_after: int = 0) -> None:
        self.front = FRONT
        self.sfw_works_after = sfw_works_after
        self.front_answers = front_answers
        self.target_busy_for = target_busy_for
        self.answers_after = answers_after
        self.calls: list[tuple] = []

    def __getattr__(self, name):
        assert name not in BLOCKING, f"{name} waits for the window's thread"

        def call(*args):
            self.calls.append((name, *args))
            return 0
        return call

    def GetForegroundWindow(self):
        if self.target_busy_for and self.probed_target:
            self.target_busy_for -= 1
            if not self.target_busy_for:
                self.front = TARGET
        return self.front

    @property
    def probed_target(self):
        return ("SendMessageTimeoutW", TARGET) in self.calls

    def GetWindowThreadProcessId(self, hwnd, ref):
        return hwnd * 100

    def SetForegroundWindow(self, hwnd):
        self.calls.append(("SetForegroundWindow", hwnd))
        if sum(c[0] == "SetForegroundWindow" for c in self.calls) >= self.sfw_works_after:
            self.front = hwnd
        return 1

    def SendMessageTimeoutW(self, hwnd, *args):
        self.calls.append(("SendMessageTimeoutW", hwnd))
        if hwnd == TARGET and self.answers_after:
            self.answers_after -= 1
            return 0
        return int(self.front_answers if hwnd == FRONT else not self.target_busy_for)

    def AttachThreadInput(self, mine, other, on):
        self.calls.append(("AttachThreadInput", other, on))
        return 1

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


@pytest.fixture
def focus(monkeypatch):
    def run(**kwargs):
        fake = _FakeUser32(**kwargs)
        monkeypatch.setattr(win32, "user32", fake)
        monkeypatch.setattr(win32, "find_window_by_pid", lambda pid: TARGET)
        return win32.focus_window_detailed(1234), fake
    return run


def test_the_window_is_raised_asynchronously_and_nothing_is_attached(focus):
    out, fake = focus(sfw_works_after=1)
    assert out["success"] and out["path"] == "force-foreground"
    assert fake.named("AttachThreadInput") == []
    assert fake.named("SetWindowPos")[0][-1] & 0x4000  # SWP_ASYNCWINDOWPOS


def test_the_front_thread_is_attached_only_when_the_plain_call_fails(focus):
    out, fake = focus(sfw_works_after=2)
    assert out["success"] and out["attach_fg_ok"]
    assert fake.named("AttachThreadInput") == [("AttachThreadInput", FRONT * 100, True), ("AttachThreadInput", FRONT * 100, False)]


def test_a_front_window_that_does_not_answer_is_never_attached(focus):
    out, fake = focus(sfw_works_after=2, front_answers=False)
    assert not out["success"] and out["fg_answers"] is False
    assert fake.named("AttachThreadInput") == []


def test_the_lock_timeout_is_set_without_a_broadcast(focus):
    _, fake = focus(sfw_works_after=1)
    sets = [c for c in fake.named("SystemParametersInfoW") if c[1] == win32.SPI_SETFOREGROUNDLOCKTIMEOUT]
    assert [c[-1] for c in sets] == [0, 0]


def test_a_busy_target_gets_time_to_come_to_the_front(focus):
    out, _ = focus(sfw_works_after=99, target_busy_for=3)
    assert out["success"] and out["target_answers"] is False


def test_a_target_that_answers_but_stays_behind_fails_at_once(focus):
    out, _ = focus(sfw_works_after=99)
    assert not out["success"] and out["target_answers"] is True


def test_a_target_that_answers_again_but_stays_behind_is_asked_once_more(focus):
    out, fake = focus(sfw_works_after=3, answers_after=3)
    assert out["success"] and out["target_answers"] is False
    assert len(fake.named("SetForegroundWindow")) == 3
