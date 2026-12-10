"""Unit tests for sensor.py and binary_sensor.py diagnostic entities."""

from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.reolink_ha_sekurity.binary_sensor import (
    SekurityCameraRecordingBinarySensor,
    SekurityCameraStreamBinarySensor,
    SekurityNasMountedBinarySensor,
)
from custom_components.reolink_ha_sekurity.coordinator import ReolinkHaSekurityCoordinator
from custom_components.reolink_ha_sekurity.sensor import (
    SekurityCameraLastDetectionSensor,
    SekurityStorageSensor,
)


def test_binary_sensors_reflect_coordinator_state(mock_hass, mock_config_entry):
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.nas_mounted = True

    nas_sensor = SekurityNasMountedBinarySensor(coord, mock_config_entry.entry_id)
    assert nas_sensor.is_on is True
    coord.nas_mounted = False
    assert nas_sensor.is_on is False

    rec_sensor = SekurityCameraRecordingBinarySensor(coord, mock_config_entry.entry_id, "front_door")
    assert rec_sensor.is_on is False

    fake_rec = MagicMock()
    fake_rec.event_id = "20261210_120000_front_door"
    fake_rec.event_data = {"event_type": "person", "started_at": "2026-12-10T12:00:00+00:00"}
    coord.active_events["front_door"] = fake_rec
    assert rec_sensor.is_on is True
    assert rec_sensor.extra_state_attributes["event_id"] == "20261210_120000_front_door"

    coord._stream_keeper = MagicMock()
    coord._stream_keeper.is_stream_alive = MagicMock(return_value=True)
    stream_sensor = SekurityCameraStreamBinarySensor(
        coord, mock_config_entry.entry_id, "front_door", "camera.front_door"
    )
    assert stream_sensor.is_on is True


def test_sensors_reflect_storage_and_last_detection(mock_hass, mock_config_entry):
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.event_db.init_db()
    coord.storage_stats = {
        "free_gb": 120.5,
        "total_gb": 500.0,
        "used_gb": 379.5,
        "used_percent": 75.9,
        "db_events_count": 42,
    }

    storage_sensor = SekurityStorageSensor(coord, mock_config_entry.entry_id)
    assert storage_sensor.native_value == 120.5
    assert storage_sensor.extra_state_attributes["db_events_count"] == 42

    last_det = SekurityCameraLastDetectionSensor(coord, mock_config_entry.entry_id, "front_door")
    assert last_det.native_value == "none"

    coord.event_db.upsert_event(
        {
            "event_id": "20261210_120500_front_door",
            "camera": "front_door",
            "event_type": "vehicle",
            "started_at": "2026-12-10T12:05:00+00:00",
            "status": "complete",
            "alarm_active": True,
            "segments": [],
        }
    )
    assert last_det.native_value == "vehicle"
    assert last_det.extra_state_attributes["event_id"] == "20261210_120500_front_door"
    coord.event_db.close()
