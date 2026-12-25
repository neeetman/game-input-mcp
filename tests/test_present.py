"""What the MCP tools hand to the model: the picture and short results."""
from __future__ import annotations

import asyncio
import io
import json

import pytest
from PIL import Image

from game_input_mcp import present, server


@pytest.fixture
def daemon_says(monkeypatch):
    calls: list[tuple[str, dict]] = []
    answer: dict = {}

    def call(method, **params):
        calls.append((method, params))
        return answer["value"]

    monkeypatch.setattr(server, "_call", call)

    def say(value):
        answer["value"] = value
        return calls

    return say


def _shot(tmp_path, size=(640, 360)):
    path = tmp_path / "frame.png"
    Image.new("RGB", size, (200, 30, 30)).save(path)
    return {
        "success": True,
        "frame_id": "frame_x",
        "image_path": str(path),
        "image": {"width": size[0], "height": size[1], "scale": 0.5},
        "target": {"client_size": [1280, 720], "is_foreground": True, "title": "Game"},
        "geometry": {"dpi": 96},
        "backend": {"name": "dxcam", "mode": "region"},
        "hdr": {}, "timing": {}, "frame_hash": "abc", "metadata_path": "m.json", "created_at": 1.0,
    }


def _run(tool, **arguments):
    """Through FastMCP, as a client sees it."""
    result = asyncio.run(server.mcp.call_tool(tool, arguments))
    return result[0] if isinstance(result, tuple) else result


def test_capture_returns_the_picture_at_the_size_clicks_refer_to(tmp_path, daemon_says) -> None:
    daemon_says(_shot(tmp_path))

    text, picture = _run("capture", target={"pid": 2})

    assert json.loads(text.text) == {
        "success": True, "frame_id": "frame_x", "image_path": str(tmp_path / "frame.png"),
        "size": [640, 360], "client_size": [1280, 720], "foreground": True, "backend": "dxcam",
    }
    assert picture.type == "image" and picture.mimeType == "image/jpeg"
    import base64
    assert Image.open(io.BytesIO(base64.b64decode(picture.data))).size == (640, 360)


def test_capture_without_picture_and_with_a_failure(tmp_path, daemon_says) -> None:
    daemon_says(_shot(tmp_path))
    assert server.capture(pid=2, show=False)["frame_id"] == "frame_x"

    failure = {"success": False, "error_code": "TARGET_MINIMIZED", "details": {"pid": 2}}
    daemon_says(failure)
    assert server.capture(pid=2) == failure


def test_capture_names_the_file_when_it_cannot_be_inlined(tmp_path, daemon_says) -> None:
    daemon_says({**_shot(tmp_path), "image_path": str(tmp_path / "gone.png")})

    result = server.capture(pid=2)

    assert result["success"] is True and "FileNotFoundError" in result["inline_error"]


def test_warnings_reach_the_model(tmp_path, daemon_says) -> None:
    daemon_says({**_shot(tmp_path), "warnings": [{"code": "BLACK_FRAME"}]})

    assert json.loads(server.capture(pid=2)[0])["warnings"] == [{"code": "BLACK_FRAME"}]


@pytest.mark.parametrize("arguments", [
    {"target": {"pid": 2}}, {"pid": 2}, {"target": 2}, {"target": '{"pid": 2}'}, {"target": {"pid": 2}, "pid": 2},
])
@pytest.mark.parametrize("tool,extra", [
    ("tap_key", {"key": "e"}), ("hotkey", {"keys": ["ctrl", "1"]}), ("mouse_click", {"x": 1, "y": 2}),
    ("send_keys", {"keys": "a"}), ("input_session_open", {}), ("focus_target", {}),
])
def test_every_window_tool_takes_target_or_pid(tool, extra, arguments, daemon_says) -> None:
    calls = daemon_says({"success": True})

    _run(tool, **arguments, **extra)

    assert calls[0][1]["target"] == {"pid": 2}


def test_a_window_must_be_named_once(daemon_says) -> None:
    calls = daemon_says({"success": True})
    for bad in ({}, {"target": {"pid": 2}, "pid": 3}):
        with pytest.raises(ValueError):
            server.tap_key(**bad, key="e")
    assert calls == []


def test_lease_above_the_limit_is_capped(daemon_says) -> None:
    calls = daemon_says({"success": True})
    server.input_session_open(pid=2, lease_ms=600_000)
    server.input_session_heartbeat("s", lease_ms=120_000)
    assert [c[1]["lease_ms"] for c in calls] == [60_000, 60_000]


def _batches(n, short=None):
    return [{"t_ms": i, "actual_ms": i + 0.25, "qpc_ns": 10 + i, "sent": 0 if i == short else 1, "expected": 1,
             "events": [{"index": 0}]} for i in range(n)]


def test_timeline_is_summed_up_unless_asked(daemon_says) -> None:
    daemon_says({"success": True, "stopped_reason": "completed", "batches": _batches(250)})
    events = [{"t_ms": 0, "op": "look", "dx": 5, "duration_ms": 1000}]

    short = server.run_timeline("s", events)
    assert short["batches"] == 250 and short["max_late_ms"] == 0.25
    assert (short["first_qpc_ns"], short["last_qpc_ns"]) == (10, 259)
    assert "incomplete_batches" not in short
    assert len(server.run_timeline("s", events, verbose=True)["batches"]) == 250
    assert server.mouse_move_relative("s", 5, 0, duration_ms=1000)["batches"] == 250


def test_a_stopped_timeline_is_summed_up_too() -> None:
    result = present.timeline({"success": False, "error_code": "ABORTED",
                               "details": {"batches": _batches(9, short=3), "pending_indices": [4]}})
    assert result["details"]["batches"] == 9 and result["details"]["incomplete_batches"] == 1
    assert result["details"]["pending_indices"] == [4]


def test_tap_and_click_become_edges_and_total_is_derived(daemon_says) -> None:
    calls = daemon_says({"success": True})

    server.run_timeline("s", [
        {"t_ms": 0, "op": "tap", "key": "space"},
        {"t_ms": 100, "op": "click", "button": "right", "hold_ms": 80},
    ])

    params = calls[0][1]
    assert params["events"] == [
        {"t_ms": 0, "op": "down", "key": "space"}, {"t_ms": 60.0, "op": "up", "key": "space"},
        {"t_ms": 100, "op": "button_down", "button": "right"}, {"t_ms": 180.0, "op": "button_up", "button": "right"},
    ]
    assert params["total_ms"] == 180.0


@pytest.mark.parametrize("event", [{"op": "tap", "key": "a"}, {"t_ms": 0, "op": "tap"},
                                   {"t_ms": 0, "op": "click", "hold_ms": 0}])
def test_a_bad_event_is_refused_before_the_daemon(event, daemon_says) -> None:
    calls = daemon_says({"success": True})
    assert server.run_timeline("s", [event])["error_code"] == "INVALID_TIMELINE"
    assert calls == []


def test_target_list_is_short(daemon_says) -> None:
    daemon_says({"success": True, "targets": [{
        "pid": 1, "hwnd": 2, "title": "Game", "exe": r"C:\g\Game.exe", "client_size": [1, 2], "window_rect": [0, 0, 1, 1],
        "is_foreground": True, "is_minimized": False}]})
    assert server.list_targets()["targets"] == [
        {"pid": 1, "hwnd": 2, "title": "Game", "exe": "Game.exe", "client_size": [1, 2], "is_foreground": True}]


def test_act_returns_state_and_picture(tmp_path, daemon_says) -> None:
    calls = daemon_says({"success": True, "actions_done": 1, "changed": True, "settled": True, "waited_ms": 450,
                         "warnings": [{"code": "A"}], "capture": {**_shot(tmp_path), "warnings": [{"code": "B"}]}})

    text, picture = _run("act", pid=2, actions=[{"op": "key", "key": "enter", "hold_ms": 2000}], timeout_ms=1000)

    summary = json.loads(text.text)
    assert picture.type == "image"
    assert (summary["changed"], summary["settled"], summary["frame_id"]) == (True, True, "frame_x")
    assert [w["code"] for w in summary["warnings"]] == ["A", "B"]
    assert calls[0][1]["read_timeout_s"] == pytest.approx(33.15)


def test_act_shows_the_screen_after_a_failed_action(tmp_path, daemon_says) -> None:
    daemon_says({"success": False, "error_code": "FRAME_NOT_FOUND", "message": "m", "capture": _shot(tmp_path)})
    text, picture = _run("act", pid=2, actions=[])
    assert json.loads(text.text)["success"] is False and picture.type == "image"


def test_act_from_an_older_daemon_or_a_closed_window(daemon_says) -> None:
    daemon_says({"success": False, "error": "unknown method: act"})
    assert server.act([], pid=2)["error"] == "unknown method: act"
    daemon_says({"success": True, "changed": True, "capture": {"success": False, "error_code": "TARGET_NOT_FOUND"}})
    assert server.act([], pid=2)["capture"]["error_code"] == "TARGET_NOT_FOUND"


@pytest.mark.parametrize("where", [{"hwnd": 1}, {"title": "Game"}])
def test_a_window_named_without_a_pid_reaches_the_input(where, monkeypatch) -> None:
    from game_input_mcp import daemon, guard
    from game_input_mcp.models import Rect, TargetInfo

    seen, sent = [], []
    target = TargetInfo(hwnd=1, pid=2, title="Game", window_rect=Rect(0, 0, 100, 100),
                        client_rect_screen=Rect(0, 0, 100, 100), client_size=(100, 100),
                        client_screen_origin=(0, 0), dpi=96, is_foreground=True)
    monkeypatch.setattr(server, "_call", lambda method, **params: daemon.HANDLERS[method](params))
    monkeypatch.setattr(daemon.targets, "resolve_target", lambda t: seen.append(t) or target)
    monkeypatch.setattr(daemon, "_activate_target", lambda t, activate, settle: sent.append(t.pid))
    monkeypatch.setattr(guard, "gate_foreground", lambda *a, **k: guard.Outcome())
    for name in ("send_mouse_click", "send_mouse_drag", "send_mouse_wheel", "send_keys"):
        monkeypatch.setattr(daemon.win32, name, lambda *a, **k: True, raising=False)
    monkeypatch.setattr(daemon.win32, "get_foreground_hwnd", lambda: 1)

    assert server.mouse_click(1, 2, target=where)["success"]
    assert server.mouse_drag(1, 2, 3, 4, target=where)["success"]
    assert server.send_keys("a", target=where)["success"]
    assert seen and all(t == where for t in seen)
    assert set(sent) <= {2}
