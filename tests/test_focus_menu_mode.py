"""A forced activation must not leave the target in system-menu mode."""
from __future__ import annotations

import ctypes

from game_input_mcp import win32


def test_alt_unlock_is_masked_so_it_cannot_open_the_system_menu():
    events = win32.alt_unlock_events()
    down = events.index((win32.VK_MENU, 0))
    up = events.index((win32.VK_MENU, win32.KEYEVENTF_KEYUP))
    between = events[down + 1:up]
    assert (win32.VK_MENU_MASK, 0) in between
    assert (win32.VK_MENU_MASK, win32.KEYEVENTF_KEYUP) in between


class _FakeUser32:
    def __init__(self, flags: list[int]):
        self.flags = flags  # one value per GetGUIThreadInfo call; the last repeats
        self.posted: list[tuple[int, int]] = []

    def GetGUIThreadInfo(self, tid, ref):
        info = ctypes.cast(ref, ctypes.POINTER(win32.GUITHREADINFO)).contents
        info.flags = self.flags.pop(0) if len(self.flags) > 1 else self.flags[0]
        return 1

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        self.posted.append((hwnd, msg))
        return 1


def test_menu_mode_after_activation_is_cancelled_without_a_key(monkeypatch):
    stuck = win32.GUI_INMENUMODE | win32.GUI_SYSTEMMENUMODE
    fake = _FakeUser32([stuck, 0])
    monkeypatch.setattr(win32, "user32", fake)

    out = win32.cancel_menu_mode(0x1234, 77)

    assert fake.posted == [(0x1234, win32.WM_CANCELMODE)]
    assert out == {"menu_mode_before": stuck, "menu_mode_after": 0}


def test_a_window_that_is_not_in_menu_mode_gets_no_message(monkeypatch):
    fake = _FakeUser32([0])
    monkeypatch.setattr(win32, "user32", fake)

    assert win32.cancel_menu_mode(0x1234, 77) == {"menu_mode_before": 0, "menu_mode_after": 0}
    assert fake.posted == []


def test_menu_mode_that_does_not_clear_is_reported(monkeypatch):
    stuck = win32.GUI_INMENUMODE
    fake = _FakeUser32([stuck])
    monkeypatch.setattr(win32, "user32", fake)

    out = win32.cancel_menu_mode(0x1234, 77, wait_s=0.03)

    assert out["menu_mode_after"] == stuck
