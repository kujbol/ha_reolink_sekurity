"""Unit tests for local SQLite EventDatabase in db.py."""

from __future__ import annotations

import pytest

from custom_components.reolink_ha_sekurity.db import EventDatabase
from custom_components.reolink_ha_sekurity.metadata import save_events_index


def _make_event(
    event_id: str,
    camera: str = "front_door",
    event_type: str = "person",
    started_at: str = "2026-12-10T10:00:00+00:00",
    status: str = "complete",
    segments: list | None = None,
) -> dict:
    return {
        "event_id": event_id,
        "camera": camera,
        "camera_entity": f"camera.{camera}",
        "trigger_entity": f"binary_sensor.{camera}_{event_type}",
        "event_type": event_type,
        "started_at": started_at,
        "ended_at": "2026-12-10T10:01:00+00:00" if status == "complete" else None,
        "status": status,
        "snapshot": "snapshot.jpg",
        "thumbnail": "thumb.jpg",
        "segments": segments if segments is not None else [{"file": "seg1.mp4", "index": 1, "duration": 30}],
        "alarm_active": True,
        "lookback": 5,
    }


def test_db_init_wal_and_upsert_preserves_flags(tmp_path):
    db = EventDatabase(tmp_path / ".storage" / "reolink_ha_sekurity.db")
    db.init_db()

    ev = _make_event("20261210_100000_front_door")
    db.upsert_event(ev)

    assert db.set_pinned("20261210_100000_front_door", True) is True
    db.mark_media_missing("20261210_100000_front_door", True)

    # Updating event metadata must preserve pinned & media_missing
    ev["status"] = "complete"
    ev["segments"].append({"file": "seg2.mp4", "index": 2, "duration": 30})
    db.upsert_event(ev)

    row = db.get_event("20261210_100000_front_door")
    assert row is not None
    assert row["pinned"] is True
    assert row["media_missing"] is True
    assert row["segment_count"] == 2
    assert row["thumbnail"] == "thumb.jpg"
    db.close()


def test_db_filtering_and_pagination(tmp_path):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()

    db.upsert_event(_make_event("e1", "front_door", "person", "2026-12-08T10:00:00+00:00"))
    db.upsert_event(_make_event("e2", "front_door", "motion", "2026-12-09T12:00:00+00:00"))
    db.upsert_event(_make_event("e3", "driveway", "vehicle", "2026-12-10T08:00:00+00:00"))
    db.upsert_event(_make_event("e4", "driveway", "person", "2026-12-10T14:00:00+00:00"))
    db.set_pinned("e2", True)

    # Exclude motion (security filter)
    rows, total = db.get_events(exclude_types=["motion"], limit=2, offset=0)
    assert total == 3
    assert [r["event_id"] for r in rows] == ["e4", "e3"]

    # Camera + event_types filter
    rows, total = db.get_events(camera="driveway", event_types=["vehicle"])
    assert total == 1
    assert rows[0]["event_id"] == "e3"

    # Date range filter
    rows, total = db.get_events(date_from="2026-12-10", date_to="2026-12-10")
    assert total == 2
    assert [r["event_id"] for r in rows] == ["e4", "e3"]

    # Pinned filter
    rows, total = db.get_events(pinned_only=True)
    assert total == 1
    assert rows[0]["event_id"] == "e2"

    # Last event per camera
    last_fd = db.get_last_event_for_camera("front_door")
    assert last_fd is not None and last_fd["event_id"] == "e2"

    # Delete
    assert db.delete_event("e1") is True
    assert db.delete_event("nonexistent") is False
    assert db.get_total_count() == 3
    db.close()


def test_db_migrate_from_nas_indexes_preserves_existing(tmp_path):
    media_root = tmp_path / "media"
    media_path = str(media_root)

    # Existing DB already has an older pruned event that is no longer on NAS
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()
    db.upsert_event(_make_event("old_pruned_event", "front_door", "person", "2026-12-01T00:00:00+00:00"))
    db.set_pinned("old_pruned_event", True)

    # NAS index has one new event and an overlapping event
    save_events_index(
        media_path,
        "front_door",
        [
            {
                "event_id": "old_pruned_event",
                "camera": "front_door",
                "event_type": "motion",
                "started_at": "2026-12-01T00:00:00+00:00",
                "status": "complete",
                "segment_count": 1,
            },
            {
                "event_id": "nas_event_1",
                "camera": "front_door",
                "event_type": "vehicle",
                "started_at": "2026-12-10T11:00:00+00:00",
                "status": "complete",
                "segment_count": 2,
            },
        ],
    )

    imported = db.migrate_from_nas_indexes(media_path, ["front_door"])
    assert imported == 1
    assert db.get_total_count() == 2

    # Existing DB row was NOT overwritten
    old_row = db.get_event("old_pruned_event")
    assert old_row is not None
    assert old_row["event_type"] == "person"
    assert old_row["pinned"] is True
    db.close()
