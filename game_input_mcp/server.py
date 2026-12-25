"""MCP server exposing Windows OS-level input primitives with framebuffer↔client↔screen
scope auto-translation.

This process runs at the same integrity level as Claude Code (medium). All
real work — SendInput, focus_window, etc. — is delegated over a per-user
named pipe to the game-input-daemon scheduled task (high IL, see
daemon.py / install.py). Doing input from a high-IL helper is what allows
the agent to drive games that are themselves elevated (UIPI blocks medium→
high SendInput).

If the daemon is not installed, every tool returns a structured error with
the install hint instead of crashing the MCP server.
"""
from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from . import observe, present
from .ipc import Client, DaemonTimeout, DaemonUnavailable

# A window: {"pid": N}, {"hwnd": N}, {"exe": "Game.exe"} or {"title": "part of it"}.
# Every tool that acts on a window takes `target` or the shorter `pid`.
Target = dict[str, Any]

mcp = FastMCP("game-input")
_client = Client()



def _call(method: str, **params) -> dict:
    try:
        return _client.call(method, **params)
    except DaemonUnavailable as e:
        return {"success": False, "found": False, "error": str(e)}
    except DaemonTimeout:
        return {
            "success": False,
            "error_code": "DAEMON_TIMEOUT",
            "message": f"The daemon did not answer {method} in time; the request may still be running there.",
            "retryable": False,
            "details": {"method": method},
        }
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": f"ipc error: {type(e).__name__}: {e}"}


def _target(target: Target | int | None, pid: int | None) -> Target:
    """The one target both spellings mean; a bare number is a pid."""
    if isinstance(target, int):
        target = {"pid": target}
    if target is None:
        if pid is None:
            raise ValueError('pass target={"pid": N} or pid=N')
        return {"pid": pid}
    if pid is not None and target.get("pid", pid) != pid:
        raise ValueError(f"target {target} and pid {pid} name different processes")
    return target


def _mouse_target(target: Target | int | None, pid: int | None) -> dict:
    resolved = _target(target, pid)
    return {"pid": resolved.get("pid"), "target": resolved}


@mcp.tool()
def list_targets() -> dict:
    """List visible target windows that can be captured or driven."""
    return present.targets(_call("list_targets"))


@mcp.tool()
def get_target_info(target: Target | int | None = None, pid: int | None = None) -> dict:
    """Return resolved target metadata (window, client area, DPI, foreground)."""
    return _call("get_target_info", target=_target(target, pid))


@mcp.tool()
def focus_target(target: Target | int | None = None, pid: int | None = None) -> dict:
    """Bring the target window to the foreground."""
    return present.focus(_call("focus_target", target=_target(target, pid)))


@mcp.tool(structured_output=False)
def capture(
    target: Target | int | None = None,
    region: list[int] | None = None,
    scope: Literal["client", "screen"] = "client",
    backend: Literal["auto", "dxcam", "mss", "pillow", "wgc"] = "auto",
    max_width: int = 1920,
    show: bool = True,
    pid: int | None = None,
) -> Any:
    """Look at the target: returns the picture itself plus its frame_id.

    To click something you see, pass its pixel position in this picture together
    with the frame_id (mouse_click, or act); the daemon converts it to the
    screen, whatever max_width scaled. Do not convert by hand. Lower max_width
    (960) is enough to tell which screen is up and costs a quarter.
    show=False returns no picture, only image_path. The full metadata (geometry,
    timing, hdr) is in the .json next to image_path.

    backend="auto" switches to Windows Graphics Capture by itself when the
    window is covered, off screen or black. Read `warnings` before trusting the
    pixels (TARGET_OCCLUDED, TARGET_OFFSCREEN, BLACK_FRAME, WGC_NO_NEW_FRAME,
    WINDOW_MOVED_DURING_CAPTURE, FRAME_IDENTICAL_TO_PREVIOUS,
    HDR_COLOR_SHIFT_POSSIBLE).
    """
    result = _call(
        "capture",
        target=_target(target, pid),
        region=region,
        scope=scope,
        backend=backend,
        max_width=max_width,
    )
    return present.capture(result, show=show)


@mcp.tool(structured_output=False)
def act(
    actions: list[dict[str, Any]],
    target: Target | int | None = None,
    frame_id: str | None = None,
    timeout_ms: int = 3000,
    change_timeout_ms: int = 1000,
    gap_ms: int = 150,
    max_width: int = 1920,
    pid: int | None = None,
) -> Any:
    """Do something, wait for the screen to answer, and get the picture: one call
    in place of click/key + sleep + capture. Use it for menus and dialogs.

    actions, in order (each checked before any is sent; the first failure stops):
      {"op": "click", "x": 640, "y": 360}        pixel of the picture frame_id names;
                                                 optional button, clicks
      {"op": "key", "key": "enter"}              optional hold_ms (hold prompts: 1500-3000)
      {"op": "hotkey", "keys": ["ctrl", "1"]}
      {"op": "text", "text": "name"}
      {"op": "scroll", "x": 640, "y": 360, "delta": -120}
      {"op": "drag", "from_x": 1, "from_y": 1, "to_x": 9, "to_y": 9}
      {"op": "wait", "ms": 500}
    frame_id: from the last capture or act. Without it x/y are client-area pixels.
    actions=[] only waits and looks. To sit out a still loading screen, set both
    timeout_ms and change_timeout_ms (at most 20000): it returns once the screen has
    changed and stands still, or after change_timeout_ms if it never changes.

    Returns the new picture and frame_id, plus changed (false: the input had no
    visible effect) and settled (false: still moving at timeout_ms, normal over a
    live 3D scene). Send several actions in one call only when you know what each
    screen in between will be; read a dialog before you confirm it.
    For held movement or camera use an input session and run_timeline.
    """
    result = _call(
        "act",
        target=_target(target, pid),
        actions=actions,
        frame_id=frame_id,
        timeout_ms=timeout_ms,
        change_timeout_ms=change_timeout_ms,
        gap_ms=gap_ms,
        max_width=max_width,
        read_timeout_s=(observe.duration_ms(actions) + timeout_ms + gap_ms * len(actions)) / 1000.0
        + Client.DEFAULT_READ_TIMEOUT_S,
    )
    return present.act(result)


@mcp.tool()
def set_window_geometry(
    target: Target,
    client_size: list[int] | None = None,
    position: list[int] | None = None,
) -> dict:
    """Resize the target's CLIENT area to [width, height] and/or move its top-left
    to [x, y] (screen pixels), e.g. to make a windowed game 1920x1080.

    Disabled unless the daemon is configured with allow_window_mutation=true
    (WINDOW_MUTATION_DISABLED). Refuses minimized, maximized and fullscreen
    windows (WINDOW_RESIZE_FAILED). Does not focus or reorder the window. Frames
    captured before the change no longer match the window: capture again.
    """
    return _call("set_window_geometry", target=target, client_size=client_size, position=position)


@mcp.tool()
def get_window_info(pid: int) -> dict:
    """Return window metadata for a given process pid.

    Useful for an agent to learn:
      - whether the target window exists and is foreground
      - client size vs framebuffer ratio (need framebuffer_size from screenshot)
      - screen origin (negative on multi-monitor secondary displays)
      - DPI for further scaling decisions

    Returns:
      {
        "found": bool,
        "hwnd": int,
        "title": str,
        "window_rect": [l, t, r, b],          # screen coords
        "client_size": [w, h],                # client area pixels
        "client_screen_origin": [x, y],       # ClientToScreen((0,0))
        "dpi": int,
        "is_foreground": bool,
      }
    """
    return _call("get_window_info", pid=pid)


@mcp.tool()
def focus_window(pid: int) -> dict:
    """Bring the target window to foreground. Restores from minimized.

    SendInput won't deliver to a background window for many Unity games — call
    this first if keystrokes are getting lost.
    """
    return present.focus(_call("focus_window", pid=pid))


@mcp.tool()
def mouse_click(
    x: int,
    y: int,
    target: Target | int | None = None,
    pid: int | None = None,
    button: Literal["left", "right", "middle"] = "left",
    scope: Literal["framebuffer", "capture", "client", "screen"] = "framebuffer",
    frame_id: str | None = None,
    clicks: int = 1,
    framebuffer_width: int | None = None,
    framebuffer_height: int | None = None,
    activate: bool = True,
) -> dict:
    """Click at (x, y).

    With frame_id: (x, y) is a pixel of the picture capture returned. This is
    the way to click something you saw; leave scope alone.
    Without frame_id: scope="client" is relative to the window's client area,
    "screen" is absolute. ("framebuffer" is the client area unless
    framebuffer_width/height say the game's own screenshot size.)

    To click and then see what happened, use act instead.
    """
    return present.mouse(_call(
        "mouse_click",
        **_mouse_target(target, pid),
        x=x, y=y,
        button=button, scope=scope, clicks=clicks,
        frame_id=frame_id,
        framebuffer_width=framebuffer_width,
        framebuffer_height=framebuffer_height,
        activate=activate,
    ))


@mcp.tool()
def mouse_drag(
    from_x: int,
    from_y: int,
    to_x: int,
    to_y: int,
    target: Target | int | None = None,
    pid: int | None = None,
    button: Literal["left", "right"] = "left",
    scope: Literal["framebuffer", "capture", "client", "screen"] = "framebuffer",
    frame_id: str | None = None,
    framebuffer_width: int | None = None,
    framebuffer_height: int | None = None,
    steps: int = 10,
    activate: bool = True,
) -> dict:
    """Drag between two points (coordinates as in mouse_click). `steps` controls smoothness."""
    return _call(
        "mouse_drag",
        **_mouse_target(target, pid),
        from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y,
        button=button, scope=scope, frame_id=frame_id,
        framebuffer_width=framebuffer_width,
        framebuffer_height=framebuffer_height,
        steps=steps, activate=activate,
    )


@mcp.tool()
def scroll(
    x: int,
    y: int,
    target: Target | int | None = None,
    pid: int | None = None,
    delta: int = 120,
    scope: Literal["framebuffer", "capture", "client", "screen"] = "framebuffer",
    frame_id: str | None = None,
    framebuffer_width: int | None = None,
    framebuffer_height: int | None = None,
    activate: bool = True,
) -> dict:
    """Mouse wheel at (x, y) (coordinates as in mouse_click). delta > 0 = up, < 0 = down. 120 = one notch."""
    return _call(
        "scroll",
        **_mouse_target(target, pid), x=x, y=y, delta=delta, scope=scope,
        frame_id=frame_id,
        framebuffer_width=framebuffer_width,
        framebuffer_height=framebuffer_height,
        activate=activate,
    )


@mcp.tool()
def send_keys(
    keys: str, pid: int | None = None, activate: bool = True, target: Target | int | None = None
) -> dict:
    """Send keyboard input to the target window.

    `keys` string supports:
      - Literal characters: "Hello"
      - Named keys in braces: "{enter}", "{esc}", "{space}", "{tab}",
        "{left}", "{up}", "{right}", "{down}", "{f1}"–"{f12}"
      - Mixed: "Hello{enter}"

    Common navigate-to-gameplay patterns:
      - Dismiss "press any key" splash: send_keys(pid, "{space}")
      - Confirm dialog: send_keys(pid, "{enter}")
      - Skip cutscene: send_keys(pid, "{esc}")
    """
    return _call("send_keys", **_mouse_target(target, pid), keys=keys, activate=activate)


@mcp.tool()
def key_down(
    target: Target | int | None = None,
    *,
    key: str,
    mode: Literal["scancode", "vk"] = "scancode",
    activate: bool = True,
    pid: int | None = None,
) -> dict:
    """Press a key and leave it down until key_up. For holding keys in play use an input session
    (set_keys, run_timeline): it releases them if you stop answering."""
    return _call("key_down", target=_target(target, pid), key=key, mode=mode, activate=activate)


@mcp.tool()
def key_up(
    target: Target | int | None = None,
    *,
    key: str,
    mode: Literal["scancode", "vk"] = "scancode",
    activate: bool = True,
    pid: int | None = None,
) -> dict:
    """Release a key pressed with key_down."""
    return _call("key_up", target=_target(target, pid), key=key, mode=mode, activate=activate)


@mcp.tool()
def tap_key(
    target: Target | int | None = None,
    *,
    key: str,
    mode: Literal["scancode", "vk"] = "scancode",
    hold_ms: int = 30,
    activate: bool = True,
    pid: int | None = None,
) -> dict:
    """Press and release one key (w, space, enter, esc, f1, numpad5, lshift, ...).

    A prompt that says hold needs hold_ms of 1500-3000. If a game misses the
    tap, it polls input once a frame: use 60-100. To press and then see what
    happened, use act instead.
    """
    return _call(
        "tap_key",
        target=_target(target, pid),
        key=key,
        mode=mode,
        hold_ms=hold_ms,
        activate=activate,
    )


@mcp.tool()
def hotkey(
    target: Target | int | None = None,
    *,
    keys: list[str],
    mode: Literal["scancode", "vk"] = "vk",
    activate: bool = True,
    pid: int | None = None,
) -> dict:
    """Press a chord together and release it, e.g. ["ctrl", "1"]."""
    return _call("hotkey", target=_target(target, pid), keys=keys, mode=mode, activate=activate)


@mcp.tool()
def type_text(
    target: Target | int | None = None, *, text: str, activate: bool = True, pid: int | None = None
) -> dict:
    """Type text into the focused field. {enter}-style names work as in send_keys."""
    return _call("type_text", target=_target(target, pid), text=text, activate=activate)


# --- Input sessions (daemon-owned held state + lease watchdog) ---------------

MAX_LEASE_MS = 60_000  # the daemon refuses more

@mcp.tool()
def input_session_open(
    target: Target | int | None = None,
    lease_ms: int = 30000,
    focus: Literal["acquire_once", "acquire_each", "none"] = "acquire_once",
    max_hold_ms: int = 30000,
    takeover: bool = False,
    pid: int | None = None,
) -> dict:
    """Open an input session on a game window for continuous control.

    The daemon tracks every key/button the session holds and releases them all
    when nothing is heard for lease_ms (at most 60000), when a key is held
    longer than max_hold_ms, or when the session is closed. Every call on the
    session renews it, and one that holds nothing stays usable for ten minutes,
    so no heartbeat is needed between calls.
    focus="acquire_once" focuses the window now and takes a lost foreground
    back; "none" fails with FOCUS_LOST instead.
    """
    return present.session(_call(
        "session_open",
        target=_target(target, pid),
        lease_ms=min(lease_ms, MAX_LEASE_MS),
        focus=focus,
        max_hold_ms=max_hold_ms,
        takeover=takeover,
    ))


@mcp.tool()
def input_session_close(session_id: str) -> dict:
    """Close a session and release everything it still holds."""
    return _call("session_close", session_id=session_id)


@mcp.tool()
def input_session_heartbeat(session_id: str, lease_ms: int | None = None) -> dict:
    """Extend a session lease (optionally changing lease_ms). Other session calls renew it too."""
    lease_ms = min(lease_ms, MAX_LEASE_MS) if lease_ms is not None else None
    return _call("session_heartbeat", session_id=session_id, lease_ms=lease_ms)


@mcp.tool()
def input_session_state(session_id: str) -> dict:
    """Return held keys/buttons, status, age and foreground state of a session."""
    return _call("session_state", session_id=session_id)


@mcp.tool()
def set_keys(
    session_id: str,
    down: list[str] | None = None,
    up: list[str] | None = None,
    buttons_down: list[str] | None = None,
    buttons_up: list[str] | None = None,
    mode: Literal["scancode", "vk"] = "scancode",
) -> dict:
    """Atomically change held key/mouse-button state in one SendInput batch.

    Ups are injected before downs. Keys already in the requested state are
    skipped. Any scan-code name (letters, digits, punctuation, numpad, lshift/
    rctrl/..., arrows, f1-f12) and buttons left/right/middle/x1/x2 are valid.
    Returns qpc_ns of the injection for alignment with recorded input.
    """
    return _call(
        "set_keys",
        session_id=session_id,
        down=down,
        up=up,
        buttons_down=buttons_down,
        buttons_up=buttons_up,
        mode=mode,
    )


@mcp.tool()
def run_timeline(
    session_id: str,
    events: list[dict[str, Any]],
    total_ms: int | None = None,
    allow_dangling: bool = False,
    verbose: bool = False,
) -> dict:
    """Execute a scheduled multi-key timeline inside the daemon and block until it ends.

    events: [{"t_ms": 0, "op": "down", "key": "w"}, {"t_ms": 800, "op": "up", "key": "w"},
             {"t_ms": 100, "op": "button_down", "button": "left"},
             {"t_ms": 200, "op": "look", "dx": 600, "dy": 0, "duration_ms": 500, "rate_hz": 250},
             {"t_ms": 300, "op": "wheel", "delta": -120},
             {"t_ms": 900, "op": "tap", "key": "space", "hold_ms": 80},
             {"t_ms": 950, "op": "click", "button": "left", "hold_ms": 80}, ...]
    tap/click are a down and an up; click presses at the current pointer position.
    total_ms defaults to the end of the last event. Validation fails closed: every
    down needs an up inside total_ms unless allow_dangling=true, total_ms <= max_hold_ms.
    Abort or a foreground that cannot be taken back stops the run and releases
    everything the session holds. Returns a summary; verbose=true adds the per-batch
    log (large with look: one entry per sub-move).
    """
    try:
        events, end_ms = present.expand_events(events)
    except (KeyError, TypeError, ValueError) as exc:
        return {"success": False, "error_code": "INVALID_TIMELINE", "message": str(exc), "retryable": False}
    total = end_ms if total_ms is None else total_ms
    result = _call(
        "run_timeline",
        session_id=session_id,
        events=events,
        total_ms=total,
        allow_dangling=allow_dangling,
        read_timeout_s=total / 1000.0 + Client.LONG_CALL_SLACK_S,
    )
    return result if verbose else present.timeline(result)


@mcp.tool()
def mouse_move_relative(
    session_id: str,
    dx: int,
    dy: int,
    duration_ms: int = 0,
    rate_hz: int = 250,
    verbose: bool = False,
) -> dict:
    """Relative mouse motion (camera look) on an input session.

    dx/dy are raw mouse counts (positive dx = right, positive dy = down), spread
    evenly over duration_ms at rate_hz as integer sub-moves whose sum is exact;
    duration_ms=0 sends one move. Injected like a physical mouse
    (MOUSEEVENTF_MOVE, hDevice==NULL), so UECapture records it as action data.
    Keep rate_hz at its default: a low rate records a stepped camera. Returns a
    summary; verbose=true adds the per-batch log.
    """
    result = _call(
        "mouse_move_relative",
        session_id=session_id,
        dx=dx,
        dy=dy,
        duration_ms=duration_ms,
        rate_hz=rate_hz,
        read_timeout_s=duration_ms / 1000.0 + Client.LONG_CALL_SLACK_S,
    )
    return result if verbose else present.timeline(result)


@mcp.tool()
def abort_timeline(session_id: str) -> dict:
    """Stop the running timeline on a session and release all held input."""
    return _call("abort_timeline", session_id=session_id)


def main() -> None:
    """Entry point for `game-input-mcp` console script."""
    mcp.run()


if __name__ == "__main__":
    main()
