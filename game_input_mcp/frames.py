from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from PIL import Image

_FRAME_ID_RE = re.compile(r"^frame_[0-9a-f]{32}$")

# How long a click may refer to a frame. The window's position and size are
# checked at the click, so this only bounds how old a picture may be acted on.
FRAME_TTL_S = 600
FRAME_RETAIN_S = 7 * 86400
# zlib level 1: an eighth of the time of optimize=True for files half as large
# again, and compressing was what held slow captures up while a game was running.
PNG_OPTIONS = {"compress_level": 1}


def default_frame_cache_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "game-input-mcp"
    return base / "frames"


@dataclass(frozen=True)
class FrameRecord:
    frame_id: str
    image_path: Path
    metadata_path: Path
    metadata: dict[str, Any]
    created_at: float
    thumb_path: Path | None = None


class FrameCache:
    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        ttl_sec: float = FRAME_TTL_S,
        retain_s: float | None = FRAME_RETAIN_S,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.directory = Path(directory) if directory is not None else default_frame_cache_dir()
        self.ttl_sec = ttl_sec
        self.retain_s = retain_s  # None: keep for ever
        self._retain: dict[str, float | None] = {}
        self._now = now
        self.directory.mkdir(parents=True, exist_ok=True)

    def _thumb_path(self, frame_id: str) -> Path:
        return self.directory / f"thumb_{frame_id}.png"

    def store(
        self,
        image: Image.Image,
        metadata: dict[str, Any],
        thumb: Image.Image | None = None,
    ) -> FrameRecord:
        frame_id = f"frame_{uuid4().hex}"
        created_at = self._now()
        enriched = {
            **metadata,
            "frame_id": frame_id,
            "created_at": created_at,
        }
        if self.retain_s is not None:
            enriched["retain_until"] = created_at + self.retain_s
        image_path = self.directory / f"{frame_id}.png"
        metadata_path = self.directory / f"{frame_id}.json"
        image.save(image_path, format="PNG", **PNG_OPTIONS)
        thumb_path = None
        if thumb is not None:
            thumb_path = self._thumb_path(frame_id)
            thumb.save(thumb_path, format="PNG", **PNG_OPTIONS)
        metadata_path.write_text(json.dumps(enriched, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        return FrameRecord(frame_id, image_path, metadata_path, enriched, created_at, thumb_path)

    def get(self, frame_id: str) -> FrameRecord | None:
        if _FRAME_ID_RE.fullmatch(frame_id) is None:
            return None
        image_path = self.directory / f"{frame_id}.png"
        metadata_path = self.directory / f"{frame_id}.json"
        if not image_path.exists() or not metadata_path.exists():
            return None
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):
                return None
            created_at = float(metadata.get("created_at", 0.0))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return None
        if self._now() - created_at > self.ttl_sec:
            return None
        thumb_path = self._thumb_path(frame_id)
        return FrameRecord(
            frame_id, image_path, metadata_path, metadata, created_at, thumb_path if thumb_path.exists() else None
        )

    def prune(self, pause_s: float = 0.0) -> int:
        """Delete frames past their own ``retain_until``; returns how many frames.

        Only frames that carry the field are touched. Those written before it
        existed, and any file this cache did not write, stay until somebody
        removes them on purpose. ``pause_s`` spreads the reading out, so a prune
        does not compete with a game that is being recorded.
        """
        removed = 0
        now = self._now()
        for metadata_path in self.directory.glob("frame_*.json"):
            frame_id = metadata_path.stem
            if _FRAME_ID_RE.fullmatch(frame_id) is None:
                continue
            if frame_id not in self._retain:
                self._retain[frame_id] = _retain_until(metadata_path)
                if pause_s:
                    time.sleep(pause_s)
            until = self._retain[frame_id]
            if until is None or now <= until:
                continue
            try:
                # The metadata goes last: a frame that could not be deleted is found again.
                for path in (self._thumb_path(frame_id), self.directory / f"{frame_id}.png", metadata_path):
                    path.unlink(missing_ok=True)
            except OSError:
                continue  # open in a viewer; the next prune tries again
            del self._retain[frame_id]
            removed += 1
        return removed


def _retain_until(metadata_path: Path) -> float | None:
    try:
        value = json.loads(metadata_path.read_text(encoding="utf-8")).get("retain_until")
        return float(value) if value is not None else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None
