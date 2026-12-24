"""A request that stalls the daemon is named in the log."""
from __future__ import annotations

import logging

from game_input_mcp import ipc


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_a_request_past_the_threshold_is_reported_once_while_it_runs():
    clock = _Clock()
    tracer = ipc.SlowRequestTracer(threshold_s=3.0, clock=clock)
    tracer.begin("mouse_move_relative")
    quick = tracer.begin("get_target_info")
    tracer.end(quick)

    clock.now += 2.0
    assert tracer.overdue() == []
    clock.now += 2.0
    assert tracer.overdue() == [("mouse_move_relative", 4.0)]
    clock.now += 5.0
    assert tracer.overdue() == []


def test_end_returns_the_duration_only_for_a_slow_request():
    clock = _Clock()
    tracer = ipc.SlowRequestTracer(threshold_s=3.0, clock=clock)
    fast = tracer.begin("tap_key")
    slow = tracer.begin("capture")
    clock.now += 1.0
    assert tracer.end(fast) is None
    clock.now += 6.0
    assert tracer.end(slow) == ("capture", 7.0)


def test_dispatch_logs_a_slow_handler(caplog):
    clock = _Clock()
    server = ipc.Server(name="test-slow-request-pipe")
    server._tracer = ipc.SlowRequestTracer(threshold_s=3.0, clock=clock)

    def handler(params):
        clock.now += 8.0
        return {"success": True}

    server.register("stuck", handler)
    with caplog.at_level(logging.WARNING, logger="game-input-daemon.ipc"):
        out = server._dispatch({"id": 1, "method": "stuck", "params": {}})

    assert out["ok"] is True
    assert "request stuck took 8.0 s" in caplog.text


def test_thread_stacks_name_the_current_thread():
    assert "MainThread" in ipc.format_thread_stacks()
