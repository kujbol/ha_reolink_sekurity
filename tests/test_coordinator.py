"""Unit tests for ReolinkHaSekurityCoordinator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from custom_components.reolink_ha_sekurity.const import (
    ACTION_DISARM_ALARM,
    ACTION_LIGHTS_ON,
    ACTION_SNOOZE_15M,
    EVENT_UPDATED,
    FULL_ALARM_ENTITY,
    NIGHT_ALARM_ENTITY,
)
from custom_components.reolink_ha_sekurity.coordinator import ReolinkHaSekurityCoordinator
from custom_components.reolink_ha_sekurity.db import EventDatabase
from custom_components.reolink_ha_sekurity.storage import (
    MediaPathUnavailable,
    cleanup_old_recordings,
    verify_media_path,
)
from custom_components.reolink_ha_sekurity.stream_keeper import StreamKeeper


def test_coordinator_properties(mock_hass, mock_config_entry):
    """Test coordinator property accessors."""
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    assert coord.media_path == "camera_on_nas/reolink_ha_sekurity"
    assert coord.notify_targets == ["notify.mobile_app_test_phone"]
    assert coord.error_notify_targets == ["notify.mobile_app_admin_phone"]
    assert coord.night_start == "22:00"
    assert coord.night_end == "07:00"
    assert coord.dashboard_path == "/dashboard-security/security"
    assert "front_door" in coord.cameras


@pytest.mark.asyncio
async def test_coordinator_setup_and_teardown(mock_hass, mock_config_entry, tmp_media_dir):
    """Test async_setup and async_teardown lifecycle."""
    mock_config_entry.data["media_path"] = str(tmp_media_dir)
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)

    with patch("custom_components.reolink_ha_sekurity.coordinator.async_track_state_change_event") as mock_track, \
         patch("custom_components.reolink_ha_sekurity.coordinator.async_track_time_interval") as mock_interval:
        await coord.async_setup()
        assert mock_track.called
        assert mock_interval.called

    await coord.async_teardown()
    assert len(coord.active_events) == 0


@pytest.mark.asyncio
async def test_coordinator_nas_unavailable(mock_hass, mock_config_entry):
    """Test handling when NAS media path is unavailable."""
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.cameras["front_door"]["sensor_debounce"] = 0
    coord._sensor_to_camera["binary_sensor.front_door_person"] = "front_door"
    
    event_mock = MagicMock()
    event_mock.data = {
        "entity_id": "binary_sensor.front_door_person",
        "new_state": MagicMock(state="on"),
        "old_state": MagicMock(state="off"),
    }

    with patch("custom_components.reolink_ha_sekurity.coordinator.verify_media_path", side_effect=MediaPathUnavailable("Disk unmounted")), \
         patch("custom_components.reolink_ha_sekurity.coordinator.send_error_notification", new_callable=AsyncMock) as mock_send_err:
        await coord._on_sensor_change(event_mock)
        assert mock_send_err.called
        assert "front_door" not in coord.active_events


@pytest.mark.asyncio
async def test_coordinator_notification_actions_and_snooze(mock_hass, mock_config_entry):
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord._light_controller = MagicMock()
    coord._light_controller.activate = AsyncMock()

    # Disarm alarm
    ev_disarm = MagicMock()
    ev_disarm.data = {"action": ACTION_DISARM_ALARM}
    await coord._on_notification_action(ev_disarm)
    disarmed = [c[0][2]["entity_id"] for c in mock_hass.services.async_call.call_args_list]
    assert FULL_ALARM_ENTITY in disarmed
    assert NIGHT_ALARM_ENTITY in disarmed

    # Lights on
    ev_lights = MagicMock()
    ev_lights.data = {"action": ACTION_LIGHTS_ON}
    await coord._on_notification_action(ev_lights)
    assert coord._light_controller.activate.called

    # Snooze 15m
    assert coord.is_snoozed() is False
    ev_snooze = MagicMock()
    ev_snooze.data = {"action": ACTION_SNOOZE_15M}
    await coord._on_notification_action(ev_snooze)
    assert coord.is_snoozed() is True


def test_coordinator_fire_event_updated(mock_hass, mock_config_entry):
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.fire_event_updated("evt1", "started", "front_door")
    mock_hass.bus.async_fire.assert_called_with(
        EVENT_UPDATED,
        {"event_id": "evt1", "action": "started", "camera": "front_door"},
    )


@pytest.mark.asyncio
async def test_coordinator_error_notification_throttled_on_disk_full(mock_hass, mock_config_entry):
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.cameras["front_door"]["sensor_debounce"] = 0
    coord._sensor_to_camera["binary_sensor.front_door_person"] = "front_door"

    event_mock = MagicMock()
    event_mock.data = {
        "entity_id": "binary_sensor.front_door_person",
        "new_state": MagicMock(state="on"),
        "old_state": MagicMock(state="off"),
    }

    fake_rec = MagicMock()
    fake_rec.event_id = "evt_full"
    fake_rec.run = AsyncMock(side_effect=MediaPathUnavailable("No space left on device"))

    with patch("custom_components.reolink_ha_sekurity.coordinator.verify_media_path", side_effect=MediaPathUnavailable("NAS storage is full")), \
         patch("custom_components.reolink_ha_sekurity.coordinator.send_error_notification", new_callable=AsyncMock) as mock_send_err:
        for _ in range(10):
            await coord._on_sensor_change(event_mock)
        await coord._run_and_cleanup("front_door", fake_rec)
        assert mock_send_err.call_count == 1


def test_verify_media_path_raises_when_disk_full(tmp_media_dir):
    fake_usage = MagicMock(total=500 * 1024**3, used=500 * 1024**3, free=10 * 1024**2)
    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.disk_usage", return_value=fake_usage):
        with pytest.raises(MediaPathUnavailable, match="full"):
            verify_media_path(str(tmp_media_dir))


@pytest.mark.asyncio
async def test_stream_keeper_awaits_async_stream_start(mock_hass):
    keeper = StreamKeeper(mock_hass)
    stream = MagicMock()
    stream.start = AsyncMock(return_value=None)
    camera = MagicMock()
    camera.async_create_stream = AsyncMock(return_value=stream)
    cam_comp = MagicMock()
    cam_comp.get_entity = MagicMock(return_value=camera)
    mock_hass.data["camera"] = cam_comp

    ok = await keeper._activate_stream("camera.front_door")
    assert ok is True
    assert stream.start.await_count == 1


def test_cleanup_old_recordings_skips_when_disabled_or_plenty_free(tmp_media_dir, tmp_path):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()
    db.upsert_event({
        "event_id": "20261201_100000_front_door",
        "camera": "front_door",
        "event_type": "person",
        "started_at": "2026-12-01T10:00:00+00:00",
        "status": "complete",
        "segments": [],
    })
    ev_dir = tmp_media_dir / "front_door" / "20261201_100000_front_door"
    ev_dir.mkdir(parents=True, exist_ok=True)

    # Disabled (min_free_gb=0)
    assert cleanup_old_recordings(str(tmp_media_dir), db, 0) == 0
    assert ev_dir.exists()

    # Sufficient free space (50 GB > 20 GB)
    plenty = MagicMock(total=500 * 1024**3, used=450 * 1024**3, free=50 * 1024**3)
    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.disk_usage", return_value=plenty):
        assert cleanup_old_recordings(str(tmp_media_dir), db, 20) == 0
        assert ev_dir.exists()
    db.close()


def test_cleanup_old_recordings_deletes_oldest_unpinned_until_free(tmp_media_dir, tmp_path):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()

    # Oldest pinned (must be preserved)
    db.upsert_event({
        "event_id": "20261201_080000_front_door",
        "camera": "front_door",
        "event_type": "person",
        "started_at": "2026-12-01T08:00:00+00:00",
        "status": "complete",
        "segments": [],
    })
    db.set_pinned("20261201_080000_front_door", True)

    # Oldest unpinned (should be deleted)
    db.upsert_event({
        "event_id": "20261202_090000_front_door",
        "camera": "front_door",
        "event_type": "motion",
        "started_at": "2026-12-02T09:00:00+00:00",
        "status": "complete",
        "segments": [],
    })

    # Newer unpinned (should remain once target free space is reached)
    db.upsert_event({
        "event_id": "20261203_100000_front_door",
        "camera": "front_door",
        "event_type": "vehicle",
        "started_at": "2026-12-03T10:00:00+00:00",
        "status": "complete",
        "segments": [],
    })

    # In-progress event (must never be deleted)
    db.upsert_event({
        "event_id": "20261201_070000_front_door",
        "camera": "front_door",
        "event_type": "motion",
        "started_at": "2026-12-01T07:00:00+00:00",
        "status": "in_progress",
        "segments": [],
    })

    for eid in (
        "20261201_080000_front_door",
        "20261202_090000_front_door",
        "20261203_100000_front_door",
        "20261201_070000_front_door",
    ):
        (tmp_media_dir / "front_door" / eid).mkdir(parents=True, exist_ok=True)

    low = MagicMock(total=500 * 1024**3, used=495 * 1024**3, free=5 * 1024**3)
    recovered = MagicMock(total=500 * 1024**3, used=475 * 1024**3, free=25 * 1024**3)

    # Call 1 (initial check) -> low; Call 2 (before 1st delete) -> low; Call 3 (before 2nd delete) -> recovered; Call 4 (log) -> recovered
    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.disk_usage", side_effect=[low, low, recovered, recovered]):
        cleaned = cleanup_old_recordings(str(tmp_media_dir), db, 20)

    assert cleaned == 1
    assert (tmp_media_dir / "front_door" / "20261201_080000_front_door").exists()
    assert not (tmp_media_dir / "front_door" / "20261202_090000_front_door").exists()
    assert (tmp_media_dir / "front_door" / "20261203_100000_front_door").exists()
    assert (tmp_media_dir / "front_door" / "20261201_070000_front_door").exists()

    # SQLite row preserved and marked media_missing=True
    deleted_row = db.get_event("20261202_090000_front_door")
    assert deleted_row is not None
    assert deleted_row["media_missing"] is True
    db.close()


def test_cleanup_old_recordings_raises_on_unmounted_or_disk_usage_error(tmp_media_dir, tmp_path):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()

    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=False):
        with pytest.raises(MediaPathUnavailable, match="not mounted"):
            cleanup_old_recordings(str(tmp_media_dir), db, 20)

    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.disk_usage", side_effect=OSError("I/O error")):
        with pytest.raises(MediaPathUnavailable, match="disk usage"):
            cleanup_old_recordings(str(tmp_media_dir), db, 20)
    db.close()


def test_cleanup_old_recordings_logs_and_skips_mark_missing_on_rmtree_error(tmp_media_dir, tmp_path, caplog):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()
    db.upsert_event({
        "event_id": "20261202_090000_front_door",
        "camera": "front_door",
        "event_type": "motion",
        "started_at": "2026-12-02T09:00:00+00:00",
        "status": "complete",
        "segments": [],
    })
    ev_dir = tmp_media_dir / "front_door" / "20261202_090000_front_door"
    ev_dir.mkdir(parents=True, exist_ok=True)

    low = MagicMock(total=500 * 1024**3, used=495 * 1024**3, free=5 * 1024**3)
    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.disk_usage", return_value=low), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.rmtree", side_effect=PermissionError("read-only")):
        cleaned = cleanup_old_recordings(str(tmp_media_dir), db, 20)

    assert cleaned == 0
    assert db.get_event("20261202_090000_front_door")["media_missing"] is False
    assert "failed to delete" in caplog.text
    db.close()


def test_cleanup_old_recordings_warns_when_no_eligible_candidates(tmp_media_dir, tmp_path, caplog):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()
    low = MagicMock(total=500 * 1024**3, used=495 * 1024**3, free=5 * 1024**3)
    with patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("custom_components.reolink_ha_sekurity.storage.shutil.disk_usage", return_value=low):
        cleaned = cleanup_old_recordings(str(tmp_media_dir), db, 20)

    assert cleaned == 0
    assert "no unpinned events are eligible for cleanup" in caplog.text
    db.close()
