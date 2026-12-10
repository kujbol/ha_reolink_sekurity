"""Stress tests for NAS -> local SQLite migration edge cases."""

from __future__ import annotations

from unittest.mock import patch
import pytest

from custom_components.reolink_ha_sekurity.coordinator import ReolinkHaSekurityCoordinator
from custom_components.reolink_ha_sekurity.db import EventDatabase
from custom_components.reolink_ha_sekurity.metadata import (
    save_event_metadata,
    save_events_index,
)


def test_migration_multi_camera_fast_index_and_unindexed_folders(tmp_path):
    media_root = tmp_path / "media"
    media_path = str(media_root)

    # front_door:
    # - ev_indexed: in events.json AND folder exists on NAS -> fast Pass 1 import, media_missing=False
    # - ev_pruned: in events.json ONLY (folder removed by manual retention) -> media_missing=True
    # - ev_unindexed: folder exists (>500 older history) with metadata.json, not in events.json -> Pass 2 imports with full fields
    # - ev_corrupt_meta: unindexed folder with corrupt JSON metadata -> skipped gracefully
    ev1_folder = media_root / "front_door" / "20261210_100000_front_door"
    ev1_folder.mkdir(parents=True, exist_ok=True)

    ev_unindexed_meta = {
        "event_id": "20261101_080000_front_door",
        "camera": "front_door",
        "camera_entity": "camera.front_door_clear",
        "trigger_entity": "binary_sensor.front_door_vehicle",
        "event_type": "vehicle",
        "lookback": 3,
        "started_at": "2026-11-01T08:00:00+00:00",
        "ended_at": "2026-11-01T08:00:30+00:00",
        "status": "complete",
        "snapshot": "snapshot.jpg",
        "thumbnail": "thumb.jpg",
        "type_upgraded_at": "2026-11-01T08:00:05+00:00",
        "segments": [{"file": "seg1.mp4", "index": 1, "duration": 30}],
        "alarm_active": True,
    }
    save_event_metadata(media_path, "front_door", ev_unindexed_meta["event_id"], ev_unindexed_meta)

    corrupt_dir = media_root / "front_door" / "20261205_010000_front_door"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "metadata.json").write_text("{broken json", encoding="utf-8")

    save_events_index(
        media_path,
        "front_door",
        [
            {
                "event_id": "20261210_100000_front_door",
                "camera": "front_door",
                "event_type": "person",
                "started_at": "2026-12-10T10:00:00+00:00",
                "status": "complete",
                "snapshot": "snapshot.jpg",
                "segment_count": 1,
            },
            {
                "event_id": "20261201_070000_front_door",
                "camera": "front_door",
                "event_type": "motion",
                "started_at": "2026-12-01T07:00:00+00:00",
                "status": "complete",
                "segment_count": 2,
            },
        ],
    )

    # driveway has corrupt events.json, but one valid folder with metadata.json
    driveway_dir = media_root / "driveway"
    driveway_dir.mkdir(parents=True, exist_ok=True)
    (driveway_dir / "events.json").write_text("NOT VALID JSON [", encoding="utf-8")
    save_event_metadata(
        media_path,
        "driveway",
        "20261209_220000_driveway",
        {
            "event_id": "20261209_220000_driveway",
            "camera": "driveway",
            "event_type": "visitor",
            "started_at": "2026-12-09T22:00:00+00:00",
            "status": "complete",
            "segments": [],
        },
    )

    db = EventDatabase(tmp_path / ".storage" / "reolink_ha_sekurity.db")
    db.init_db()

    imported = db.migrate_from_nas_indexes(media_path, ["front_door", "driveway"])
    assert imported == 4
    assert db.has_pending_migrations(["front_door", "driveway"]) is False

    # Pass 1 indexed folder -> media_missing=False
    row1 = db.get_event("20261210_100000_front_door")
    assert row1 is not None
    assert row1["media_missing"] is False
    assert row1["snapshot"] == "snapshot.jpg"

    # Pass 1 pruned folder -> media_missing=True
    row_pruned = db.get_event("20261201_070000_front_door")
    assert row_pruned is not None
    assert row_pruned["media_missing"] is True

    # Pass 2 unindexed historical folder -> full metadata.json fields
    row_unindexed = db.get_event("20261101_080000_front_door")
    assert row_unindexed is not None
    assert row_unindexed["camera_entity"] == "camera.front_door_clear"
    assert row_unindexed["thumbnail"] == "thumb.jpg"
    assert row_unindexed["type_upgraded_at"] == "2026-11-01T08:00:05+00:00"
    assert row_unindexed["media_missing"] is False

    # Driveway recovered despite corrupt events.json
    assert db.get_event("20261209_220000_driveway") is not None

    # Second run is idempotent (already marked migrated -> 0 new imports)
    assert db.migrate_from_nas_indexes(media_path, ["front_door", "driveway"]) == 0
    db.close()


@pytest.mark.asyncio
async def test_migration_is_nonblocking_in_setup_and_retries_after_mount(
    mock_hass, mock_config_entry, tmp_path
):
    media_root = tmp_path / "nas_mount" / "reolink_ha_sekurity"
    mock_config_entry.data["media_path"] = str(media_root)

    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)

    # async_setup() must NOT run migrate_from_nas_indexes synchronously
    with patch.object(coord.event_db, "migrate_from_nas_indexes") as mock_migrate:
        await coord.async_setup()
        assert mock_migrate.call_count == 0

    # Background run while NAS is unmounted (camera_dir does not exist) -> defers cleanly
    with patch("custom_components.reolink_ha_sekurity.coordinator.is_nas_mounted", return_value=False):
        await coord._async_run_migration()

    assert coord.event_db.has_pending_migrations(["front_door"]) is True
    assert coord.event_db.get_total_count() == 0

    # Later NAS mounts and has an existing events.json
    save_events_index(
        str(media_root),
        "front_door",
        [
            {
                "event_id": "20261205_120000_front_door",
                "camera": "front_door",
                "event_type": "person",
                "started_at": "2026-12-05T12:00:00+00:00",
                "status": "complete",
                "segment_count": 1,
            }
        ],
    )

    with patch("custom_components.reolink_ha_sekurity.coordinator.is_nas_mounted", return_value=True):
        await coord._async_run_migration()

    assert coord.event_db.has_pending_migrations(["front_door"]) is False
    assert coord.event_db.get_total_count() == 1
    assert coord.event_db.get_event("20261205_120000_front_door") is not None
    await coord.async_teardown()
