"""act: checked actions, waiting for the screen, sessions that survive a pause."""
from __future__ import annotations

import pytest
from PIL import Image

from game_input_mcp import daemon, ipc, observe
from game_input_mcp.input.state import Edge, SessionExists, SessionRegistry, apply_edges
from game_input_mcp.models import Rect, TargetInfo


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _screen(level: int) -> Image.Image:
    return observe.probe(Image.new("RGB", (320, 180), (level, level, level)))


def _wait(frames, before, **kw):
    """The last frame repeats for ever."""
    clock, frames = Clock(), list(frames)
    options = {"timeout_ms": 3000, "change_timeout_ms": 1000, **kw}
    return observe.wait_settled(lambda: frames.pop(0) if len(frames) > 1 else frames[0], before,
                                clock=clock, sleep=clock.sleep, **options)


A, B, C = _screen(10), _screen(120), _screen(230)


def test_waits_for_the_change_and_then_for_stillness() -> None:
    result = _wait([A, A, A, B, C, C, C], A)
    assert result.changed and result.settled
    assert result.waited_ms == 1050  # not at the still frames before the change


def test_no_change_is_an_answer_after_a_second() -> None:
    result = _wait([A], A)
    assert (result.changed, result.settled, result.waited_ms) == (False, True, 1050)


def test_a_screen_that_keeps_moving_ends_at_the_timeout() -> None:
    result = _wait([B, C] * 50, A)
    assert result.changed and not result.settled and 3000 <= result.waited_ms <= 3150


def test_a_window_that_vanishes_for_a_moment() -> None:
    result = _wait([None, None, B, B, B], A)
    assert result.changed and result.settled


def test_a_menu_highlight_counts_as_a_change_and_noise_does_not() -> None:
    base = Image.new("RGB", (1920, 1080), (30, 30, 30))
    lit = base.copy()
    lit.paste((90, 90, 90), (800, 500, 1100, 540))
    noisy = Image.new("RGB", (1920, 1080), (36, 36, 36))
    assert observe.moved(observe.probe(base), observe.probe(lit)) >= observe.CHANGED_FRACTION
    assert observe.moved(observe.probe(base), observe.probe(noisy)) == 0


@pytest.mark.parametrize("bad", [
    {"op": "tap"}, {"op": "click", "x": 1}, {"op": "key", "key": "nosuchkey"}, {"op": "key", "key": "e", "hold": 5},
    {"op": "wait", "ms": 999_999}, {"op": "hotkey", "keys": "ctrl"}, {"op": "click", "x": 1, "y": 1, "button": "z"}, "enter",
])
def test_a_bad_action_is_refused(bad) -> None:
    with pytest.raises(ValueError):
        observe.plan([{"op": "key", "key": "e"}, bad])


def test_frame_id_makes_points_picture_pixels() -> None:
    click = {"op": "click", "x": 1, "y": 2}
    assert observe.plan([click], "f")[0] == ("mouse_click", {"x": 1, "y": 2, "frame_id": "f", "scope": "capture"})
    assert observe.plan([click])[0][1]["scope"] == "client"
    assert "frame_id" not in observe.plan([{**click, "scope": "client"}], "f")[0][1]


# --- the daemon handler ----------------------------------------------------------

@pytest.fixture
def act_env(monkeypatch):
    target = TargetInfo(hwnd=1, pid=2, title="Game", window_rect=Rect(0, 0, 10, 10), client_rect_screen=Rect(0, 0, 10, 10),
                        client_size=(10, 10), client_screen_origin=(0, 0), dpi=96, is_foreground=True)
    clock, log = Clock(), []
    monkeypatch.setattr(daemon.targets, "resolve_target", lambda t: target)
    monkeypatch.setattr(daemon, "_observe_clock", clock)
    monkeypatch.setattr(daemon, "_observe_sleep", clock.sleep)
    monkeypatch.setattr(daemon.capture_service, "grab_image", lambda *a, **k: Image.new("RGB", (16, 9), "red"))
    monkeypatch.setattr(daemon, "_h_capture", lambda p: log.append(("capture", p)) or {"success": True, "frame_id": "new"})
    for name in ("mouse_click", "tap_key"):
        monkeypatch.setitem(daemon.HANDLERS, name, lambda p, name=name: log.append((name, p)) or {"success": True})
    return log


def test_act_runs_in_order_and_captures_once(act_env) -> None:
    result = daemon._h_act({"target": {"title": "Game"}, "frame_id": "f", "actions": [
        {"op": "click", "x": 3, "y": 4}, {"op": "wait", "ms": 200}, {"op": "key", "key": "enter"}]})

    assert result["success"] and result["actions_done"] == 3 and result["capture"]["frame_id"] == "new"
    assert [name for name, _ in act_env] == ["mouse_click", "tap_key", "capture"]
    assert all(p["target"] == {"pid": 2} for _, p in act_env)  # not looked up by title again
    assert act_env[1][1]["hold_ms"] == 60


def test_act_stops_at_the_first_failure_and_still_looks(act_env, monkeypatch) -> None:
    monkeypatch.setitem(daemon.HANDLERS, "mouse_click", lambda p: {"success": False, "error_code": "FOCUS_FAILED", "message": "no"})
    result = daemon._h_act({"target": {"pid": 2}, "actions": [{"op": "click", "x": 1, "y": 1}, {"op": "key", "key": "e"}]})

    assert (result["success"], result["error_code"], result["actions_done"]) == (False, "FOCUS_FAILED", 0)
    assert [name for name, _ in act_env] == ["capture"]


def test_act_sends_nothing_when_a_later_action_is_wrong(act_env) -> None:
    result = daemon._h_act({"target": {"pid": 2}, "actions": [{"op": "key", "key": "e"}, {"op": "nope"}]})
    assert result["error_code"] == "INVALID_ACTIONS" and act_env == []


# --- sessions --------------------------------------------------------------------

def test_an_idle_session_survives_its_lease_but_blocks_nobody() -> None:
    clock = Clock()
    registry = SessionRegistry(clock, idle_linger_s=600)
    record, _ = registry.open(1, 2, lease_ms=1000)

    clock.now += 300
    assert registry.sweep() == [] and record.live
    assert registry.in_use() == []           # a restart takes it from nobody
    registry.heartbeat(record.session_id)
    assert registry.in_use() == [record]     # and its owner simply goes on
    with pytest.raises(SessionExists):
        registry.open(1, 2)
    clock.now += 300
    fresh, _ = registry.open(1, 2)           # no takeover needed
    assert fresh is not record and not record.live
    clock.now += 601
    assert registry.sweep() == [(fresh, "lease_expired")]


def test_held_input_is_still_released_when_the_lease_ends() -> None:
    clock = Clock()
    registry = SessionRegistry(clock, idle_linger_s=600)
    record, _ = registry.open(1, 2, lease_ms=1000)
    apply_edges(record, [Edge("key", "w", True)], now=clock.now)

    clock.now += 1.1
    assert registry.in_use() == [record]
    assert registry.sweep() == [(record, "lease_expired")]


def test_any_session_call_renews_the_lease(monkeypatch) -> None:
    clock = Clock()
    registry = SessionRegistry(clock)
    monkeypatch.setattr(daemon, "SESSIONS", registry)
    record, _ = registry.open(1, 2, lease_ms=1000)
    clock.now += 0.9
    daemon._resolve_session({"session_id": record.session_id})
    clock.now += 0.9
    assert registry.sweep() == []


# --- slow request log -------------------------------------------------------------

def test_a_request_is_slow_only_beyond_its_own_length() -> None:
    clock = Clock()
    tracer = ipc.SlowRequestTracer(threshold_s=3, clock=clock)
    long_run = tracer.begin("run_timeline", ipc.expected_duration_s("run_timeline", {"total_ms": 9000}))
    stuck = tracer.begin("capture", ipc.expected_duration_s("capture", {}))
    clock.now += 10
    assert [method for method, _ in tracer.overdue()] == ["capture"]
    assert tracer.end(long_run) is None and tracer.end(stuck) == ("capture", 10)


def test_expected_length_of_act_and_of_nonsense() -> None:
    params = {"timeout_ms": 1000, "gap_ms": 100, "actions": [{"op": "wait", "ms": 400}, {"op": "key", "hold_ms": 300}]}
    assert ipc.expected_duration_s("act", params) == pytest.approx(1.9)
    assert ipc.expected_duration_s("act", {"actions": ["x"]}) == 0.0
