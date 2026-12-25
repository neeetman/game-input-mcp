"""Act, wait for the screen to answer, look once.

Pure logic with injectable clock, sleep and grab, so it is tested without a
window. The daemon supplies the grab and runs the actions.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from PIL import Image, ImageChops

from .input import keys

PROBE_SIZE = (160, 90)
PIXEL_STEP = 12          # grey levels; below this is noise, grain or slow light
CHANGED_FRACTION = 0.002  # about 30 of the 14400 probe pixels: a menu highlight that moved
STILL_FRACTION = 0.01
STILL_SAMPLES = 2
INTERVAL_MS = 150

MAX_ACTIONS = 20
MAX_WAIT_MS = 10_000
MAX_HOLD_MS = 10_000
MAX_TIMEOUT_MS = 20_000
DEFAULT_HOLD_MS = 60

# op -> (required fields, optional fields)
_POINT = {"scope", "frame_id"}
OPS: dict[str, tuple[set[str], set[str]]] = {
    "click": ({"x", "y"}, {"button", "clicks"} | _POINT),
    "drag": ({"from_x", "from_y", "to_x", "to_y"}, {"button", "steps"} | _POINT),
    "scroll": ({"x", "y"}, {"delta"} | _POINT),
    "key": ({"key"}, {"hold_ms", "mode"}),
    "hotkey": ({"keys"}, {"mode"}),
    "text": ({"text"}, set()),
    "wait": ({"ms"}, set()),
}
_METHODS = {
    "click": "mouse_click",
    "drag": "mouse_drag",
    "scroll": "scroll",
    "key": "tap_key",
    "hotkey": "hotkey",
    "text": "type_text",
}


def plan(actions: list[dict[str, Any]], frame_id: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    """Check every action before the first is sent. Returns [(daemon method or "wait", params)]."""
    if not isinstance(actions, list):
        raise ValueError("actions must be a list")
    if len(actions) > MAX_ACTIONS:
        raise ValueError(f"too many actions (max {MAX_ACTIONS})")
    out: list[tuple[str, dict[str, Any]]] = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict):
            raise ValueError(f"action {index} must be an object")
        op = action.get("op")
        if op not in OPS:
            raise ValueError(f"action {index}: unknown op {op!r}; known: {', '.join(OPS)}")
        required, optional = OPS[op]
        params = {name: value for name, value in action.items() if name != "op"}
        missing = sorted(required - set(params))
        unknown = sorted(set(params) - required - optional)
        if missing or unknown:
            raise ValueError(f"action {index} ({op}): missing {missing}, unknown {unknown}")
        try:
            _check(op, params)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"action {index} ({op}): {exc}") from exc
        if op == "wait":
            out.append(("wait", params))
            continue
        if "scope" in optional:
            if frame_id and "frame_id" not in params and params.get("scope", "capture") == "capture":
                params["frame_id"] = frame_id
            params.setdefault("scope", "capture" if params.get("frame_id") else "client")
        if op == "key":
            params.setdefault("hold_ms", DEFAULT_HOLD_MS)
        out.append((_METHODS[op], params))
    return out


def _check(op: str, params: dict[str, Any]) -> None:
    if op == "wait" and not 0 <= float(params["ms"]) <= MAX_WAIT_MS:
        raise ValueError(f"ms must be in [0, {MAX_WAIT_MS}]")
    if op == "key":
        keys.resolve_key(str(params["key"]), str(params.get("mode", "scancode")))
        if not 0 < float(params.get("hold_ms", DEFAULT_HOLD_MS)) <= MAX_HOLD_MS:
            raise ValueError(f"hold_ms must be in (0, {MAX_HOLD_MS}]")
    if op == "hotkey":
        if not isinstance(params["keys"], list) or not params["keys"]:
            raise ValueError("keys must be a list of key names")
        for name in params["keys"]:
            keys.resolve_key(str(name), str(params.get("mode", "vk")))
    if "button" in params:
        keys.resolve_button(str(params["button"]))


def duration_ms(actions: Any) -> float:
    """How long the actions themselves take, for the caller's read timeout."""
    total = 0.0
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, dict):
            for name in ("ms", "hold_ms"):
                try:
                    total += max(0.0, float(action.get(name) or 0))
                except (TypeError, ValueError):
                    pass  # the daemon refuses it by name
    return total


def probe(image: Image.Image) -> Image.Image:
    return image.convert("L").resize(PROBE_SIZE, Image.BOX)


def moved(a: Image.Image, b: Image.Image) -> float:
    """Fraction of the probe that differs by more than noise."""
    histogram = ImageChops.difference(a, b).histogram()
    return sum(histogram[PIXEL_STEP + 1:]) / (PROBE_SIZE[0] * PROBE_SIZE[1])


@dataclass(frozen=True)
class Settled:
    changed: bool   # the screen differed from the one before the actions
    settled: bool   # it then stood still (False: still moving at the timeout)
    waited_ms: int


def wait_settled(
    grab: Callable[[], Image.Image | None],
    before: Image.Image | None,
    *,
    timeout_ms: float,
    change_timeout_ms: float,
    interval_ms: float = INTERVAL_MS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Settled:
    """Wait until the screen has changed and then stands still.

    A screen that has not changed after ``change_timeout_ms`` counts as the
    answer too (the input did nothing). A scene that never stands still, such as
    a menu over a live world, ends at ``timeout_ms`` with settled=False. ``grab``
    returns None while there is no picture (window being recreated).
    """
    start = clock()
    changed = before is None
    previous: Image.Image | None = None
    still = 0
    while True:
        sleep(interval_ms / 1000.0)
        current = grab()
        elapsed = (clock() - start) * 1000.0
        if current is None:
            changed, still = True, 0
        else:
            changed = changed or moved(before, current) >= CHANGED_FRACTION
            still = still + 1 if previous is not None and moved(previous, current) <= STILL_FRACTION else 0
            if still >= STILL_SAMPLES and (changed or elapsed >= change_timeout_ms):
                return Settled(changed, True, round(elapsed))
        previous = current
        if elapsed >= timeout_ms:
            return Settled(changed, False, round(elapsed))
