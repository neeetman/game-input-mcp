from __future__ import annotations

import json

from PIL import Image

from game_input_mcp.frames import FrameCache


def test_store_writes_png_and_json_metadata(tmp_path) -> None:
    cache = FrameCache(tmp_path, ttl_sec=60)
    image = Image.new("RGB", (4, 3), "red")
    metadata = {"target": {"pid": 1}, "image": {"width": 4, "height": 3}}

    record = cache.store(image, metadata)

    assert record.frame_id.startswith("frame_")
    assert record.image_path.exists()
    assert record.metadata_path.exists()
    assert json.loads(record.metadata_path.read_text(encoding="utf-8"))["target"]["pid"] == 1
    assert cache.get(record.frame_id).image_path == record.image_path


def test_get_returns_none_for_missing_frame(tmp_path) -> None:
    cache = FrameCache(tmp_path, ttl_sec=60)

    assert cache.get("frame_missing") is None


def test_get_rejects_path_traversal_frame_id(tmp_path) -> None:
    cache_dir = tmp_path / "cache"
    cache = FrameCache(cache_dir, ttl_sec=60, now=lambda: 10.0)
    outside_id = "frame_00000000000000000000000000000000"
    outside_metadata = {"frame_id": outside_id, "created_at": 1.0}
    (tmp_path / f"{outside_id}.png").write_bytes(b"not a real image")
    (tmp_path / f"{outside_id}.json").write_text(json.dumps(outside_metadata), encoding="utf-8")

    assert cache.get(f"../{outside_id}") is None


def _frame(cache, **kw):
    return cache.store(Image.new("RGB", (8, 4), "red"), {"value": 1}, **kw)


def test_a_frame_stays_clickable_for_minutes(tmp_path) -> None:
    now = [1000.0]
    cache = FrameCache(tmp_path, now=lambda: now[0])
    record = _frame(cache)

    now[0] += 590
    assert cache.get(record.frame_id) is not None
    now[0] += 20
    assert cache.get(record.frame_id) is None
    assert record.image_path.exists()  # too old to click on, still there to look at


def test_prune_removes_only_frames_past_their_retention(tmp_path) -> None:
    now = [1000.0]
    cache = FrameCache(tmp_path, retain_s=100, now=lambda: now[0])
    old = _frame(cache, thumb=Image.new("RGB", (4, 2), "red"))
    now[0] = 1060.0
    young = _frame(cache)
    now[0] = 1101.0

    assert cache.prune() == 1
    assert not (old.image_path.exists() or old.metadata_path.exists() or old.thumb_path.exists())
    assert young.image_path.exists() and young.metadata_path.exists()


def test_prune_never_touches_frames_from_before_retention_or_foreign_files(tmp_path) -> None:
    legacy = "frame_" + "0" * 32
    (tmp_path / f"{legacy}.png").write_bytes(b"x")
    (tmp_path / f"{legacy}.json").write_text(json.dumps({"created_at": 1.0}), encoding="utf-8")
    orphan = tmp_path / ("frame_" + "1" * 32 + ".png")
    orphan.write_bytes(b"x")
    broken = tmp_path / ("frame_" + "2" * 32 + ".json")
    broken.write_text("{", encoding="utf-8")
    cache = FrameCache(tmp_path, retain_s=1, now=lambda: 1e12)

    assert cache.prune() == 0
    assert cache.prune() == 0
    assert (tmp_path / f"{legacy}.png").exists() and orphan.exists() and broken.exists()


def test_prune_finds_frames_of_an_earlier_daemon(tmp_path) -> None:
    record = _frame(FrameCache(tmp_path, retain_s=100, now=lambda: 1000.0))

    assert FrameCache(tmp_path, now=lambda: 1200.0).prune() == 1
    assert not record.image_path.exists()


def test_retention_can_be_off(tmp_path) -> None:
    cache = FrameCache(tmp_path, retain_s=None, now=lambda: 1000.0)
    record = _frame(cache)

    assert "retain_until" not in record.metadata
    assert FrameCache(tmp_path, now=lambda: 1e12).prune() == 0


def test_thumbnail_is_stored_beside_the_frame(tmp_path) -> None:
    cache = FrameCache(tmp_path, ttl_sec=60)
    record = _frame(cache, thumb=Image.new("RGB", (4, 2), "red"))

    assert record.thumb_path == tmp_path / f"thumb_{record.frame_id}.png"
    assert cache.get(record.frame_id).thumb_path == record.thumb_path
    assert _frame(cache).thumb_path is None
