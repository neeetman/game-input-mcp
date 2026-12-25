"""What the MCP tools show the model: the picture itself and short results.

The daemon's answers stay complete, because scripts (game_input_mcp.client) and
stored evidence read them. A model reads every character it is sent, on every
later turn, so the MCP server passes on only what the next step needs. Failures
keep their details, less the per-batch log.
"""
from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any, Iterable

from mcp.server.fastmcp import Image
from PIL import Image as PilImage

log = logging.getLogger(__name__)

# 4:4:4 at this quality keeps small UI text sharp at about a tenth of the PNG.
JPEG_OPTIONS = {"quality": 92, "subsampling": 0}
DEFAULT_TAP_MS = 60


def _ok(result: Any) -> bool:
    return isinstance(result, dict) and bool(result.get("success"))


def _keep(result: dict, names: Iterable[str]) -> dict:
    out = {"success": True}
    out.update({name: result[name] for name in names if result.get(name) is not None})
    for name in ("warnings", "guard"):
        if result.get(name):
            out[name] = result[name]
    return out


# --- pictures ----------------------------------------------------------------

def inline_image(path: str) -> Image:
    with PilImage.open(path) as image:
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, "JPEG", **JPEG_OPTIONS)
    return Image(data=buffer.getvalue(), format="jpeg")


def capture_summary(result: dict) -> dict:
    image, target = result.get("image") or {}, result.get("target") or {}
    out = _keep(result, ("frame_id", "image_path"))
    if image:
        out["size"] = [image.get("width"), image.get("height")]
    if target:
        out["client_size"] = target.get("client_size")
        out["foreground"] = target.get("is_foreground")
    if result.get("backend"):
        out["backend"] = result["backend"].get("name")
    return out


def _with_picture(summary: dict, path: str | None) -> Any:
    if not path:
        return summary
    try:
        picture = inline_image(path)
    except Exception as exc:  # noqa: BLE001 - the path is still good for a file read
        log.warning("could not inline %s: %s", path, exc)
        return {**summary, "inline_error": f"{type(exc).__name__}: {exc}", "hint": f"read {Path(path).name} instead"}
    return [json.dumps(summary, ensure_ascii=False, separators=(",", ":")), picture]


def capture(result: dict, *, show: bool = True) -> Any:
    if not _ok(result):
        return result
    return _with_picture(capture_summary(result), result.get("image_path") if show else None)


def act(result: dict) -> Any:
    shot = result.get("capture") if isinstance(result, dict) else None
    if not isinstance(shot, dict):
        return result
    summary = {name: value for name, value in result.items() if name != "capture"}
    if not _ok(shot):
        return {**summary, "capture": shot}
    picture = capture_summary(shot)
    del picture["success"]
    warnings = [*(summary.pop("warnings", None) or []), *(picture.pop("warnings", None) or [])]
    if warnings:
        picture["warnings"] = warnings
    return _with_picture({**summary, **picture}, shot.get("image_path"))


# --- short results -------------------------------------------------------------

def targets(result: dict) -> dict:
    if not _ok(result) or "targets" not in result:
        return result
    rows = []
    for t in result["targets"]:
        row = {
            "pid": t.get("pid"),
            "hwnd": t.get("hwnd"),
            "title": t.get("title"),
            "exe": Path(t["exe"]).name if t.get("exe") else None,
            "client_size": t.get("client_size"),
        }
        for flag in ("is_foreground", "is_minimized"):
            if t.get(flag):
                row[flag] = True
        rows.append(row)
    return {"success": True, "targets": rows}


def focus(result: dict) -> dict:
    return _keep(result, ("pid", "hwnd", "path", "shell_flyout_closed")) if _ok(result) else result


def mouse(result: dict) -> dict:
    return _keep(result, ("screen_coords", "scope")) if _ok(result) else result


def session(result: dict) -> dict:
    names = ("session_id", "pid", "hwnd", "focus_policy", "lease_ms", "max_hold_ms", "foreground", "replaced_session_id")
    return _keep(result, names) if _ok(result) else result


# --- timelines -----------------------------------------------------------------

def _batch_summary(batches: list[dict]) -> dict:
    out: dict[str, Any] = {"batches": len(batches)}
    if batches:
        late = [b["actual_ms"] - b["t_ms"] for b in batches if "actual_ms" in b and "t_ms" in b]
        if late:
            out["max_late_ms"] = round(max(late), 3)
        out["first_qpc_ns"] = batches[0].get("qpc_ns")
        out["last_qpc_ns"] = batches[-1].get("qpc_ns")
        unsent = sum(1 for b in batches if b.get("sent") != b.get("expected"))
        if unsent:
            out["incomplete_batches"] = unsent
    return out


def timeline(result: dict) -> dict:
    """The run in a few numbers instead of one record per injected batch."""
    if not isinstance(result, dict):
        return result
    if isinstance(result.get("batches"), list):
        return {**result, **_batch_summary(result["batches"])}
    details = result.get("details")
    if isinstance(details, dict) and isinstance(details.get("batches"), list):
        return {**result, "details": {**details, **_batch_summary(details["batches"])}}
    return result


def expand_events(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
    """tap/click become a down and an up. Returns the events and the time of the last one."""
    out: list[dict[str, Any]] = []
    end = 1.0
    for index, event in enumerate(events):
        op = event.get("op")
        if "t_ms" not in event:
            raise ValueError(f"event {index} is missing t_ms")
        start = float(event["t_ms"])
        if op in ("tap", "click"):
            hold = float(event.get("hold_ms", DEFAULT_TAP_MS))
            if hold <= 0:
                raise ValueError(f"event {index}: hold_ms must be positive")
            if op == "tap":
                if "key" not in event:
                    raise ValueError(f"event {index}: tap needs a key")
                what = {name: event[name] for name in ("key", "mode") if name in event}
                down, up = "down", "up"
            else:
                what = {"button": event.get("button", "left")}
                down, up = "button_down", "button_up"
            out.append({"t_ms": event["t_ms"], "op": down, **what})
            out.append({"t_ms": start + hold, "op": up, **what})
            end = max(end, start + hold)
        else:
            out.append(event)
            end = max(end, start + float(event.get("duration_ms", 0) or 0))
    return out, end
