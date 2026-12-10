"""Stress tests for NAS -> local SQLite migration edge cases."""

from __future__ import annotations

import json
from unittest.mock import patch

from custom_components.reolink_ha_sekurity.coordinator import ReolinkHaSekurityCoordinator
from custom_components.reolink_ha_sekurity.db import EventDatabase
from custom_components.reolink_ha_sekurity.metadata import (
    save_event_metadata,
    save_events_index,
)


def test_migration_multi_camera_enrichment_and_missing_media(tmp_path):
    media_root = tmp_path / "media"
    media_path = str(media_root)

    # front_door:
    # - ev_with_meta: in events.json AND has rich metadata.json on NAS
    # - ev_pruned: in events.json ONLY (folder was removed by manual NAS retention)
    # - ev_unindexed: folder exists (>500 older history) with metadata.json, not in events.json
    # - ev_corrupt_meta: folder has corrupt JSON metadata (must not crash)
    ev1_meta = {
        "event_id": "20261210_100000_front_door",
        "camera": "front_door",
        "camera_entity": "camera.front_door_clear",
        "trigger_entity": "binary_sensor.front_door_person",
        "event_type": "person",
        "lookback": 5,
        "started_at": "2026-12-10T10:00:00+00:00",
        "ended_at": "2026-12-10T10:01:00+00:00",
        "status": "complete",
        "segments": [{"file": "seg1.mp4", "index": 1, "duration": 30}],
        "snapshot": "snapshot.jpg",
        "thumbnail": "thumb.jpg",
        "type_upgraded_at": "2026-12-10T10:00:04+00:00",
        "alarm_active": True,
    }
    save_event_metadata(media_path, "front_door", ev1_meta["event_id"], ev1_meta)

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
        "segments": [],
        "alarm_active": False,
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

    # Enriched fields from metadata.json
    row1 = db.get_event("20261210_100000_front_door")
    assert row1 is not None
    assert row1["camera_entity"] == "camera.front_door_clear"
    assert row1["thumbnail"] == "thumb.jpg"
    assert row1["type_upgraded_at"] == "2026-12-10T10:00:04+00:00"
    assert row1["media_missing"] is False

    # Pruned folder marked media_missing=True
    row_pruned = db.get_event("20261201_070000_front_door")
    assert row_pruned is not None
    assert row_pruned["media_missing"] is True

    # Unindexed historical folder imported
    assert db.get_event("20261101_080000_front_door") is not None

    # Driveway recovered despite corrupt events.json
    assert db.get_event("20261209_220000_driveway") is not None

    # Second run is idempotent (already marked migrated -> 0 new imports)
    assert db.migrate_from_nas_indexes(media_path, ["front_door", "driveway"]) == 0
    db.close()


def test_migration_defers_when_nas_unmounted_and_retries_later(
    mock_hass, mock_config_entry, tmp_path
):
    media_root = tmp_path / "nas_mount" / "reolink_ha_sekurity"
    mock_config_entry.data["media_path"] = str(media_root)

    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.event_db.init_db()

    # Boot while NAS is unmounted (camera_dir does not exist)
    with patch("custom_components.reolink_ha_sekurity.coordinator.is_nas_mounted", return_value=False):
        coord._init_and_migrate_db()
        coord._refresh_storage_stats()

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
        coord._refresh_storage_stats()

    assert coord.event_db.has_pending_migrations(["front_door"]) is False
    assert coord.event_db.get_total_count() == 1
    assert coord.event_db.get_event("20261205_120000_front_door") is not None
    coord.event_db.close()
