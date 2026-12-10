"""Lifecycle tests for EventRecorder (thumbnails, SQLite sync, upgrades, failures)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from custom_components.reolink_ha_sekurity.db import EventDatabase
from custom_components.reolink_ha_sekurity.recorder import EventRecorder


@pytest.mark.asyncio
async def test_recorder_happy_path_generates_thumb_syncs_db_and_notifies(
    mock_hass, tmp_media_dir, tmp_path
):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()
    updates: list[tuple[str, str, str]] = []
    snapshot_ready_calls: list[dict] = []

    recorder = EventRecorder(
        hass=mock_hass,
        camera_entity="camera.front_door",
        camera_name="front_door",
        trigger_entity="binary_sensor.front_door_motion",
        event_type="motion",
        media_path=str(tmp_media_dir),
        clip_duration=30,
        max_duration=300,
        lookback=5,
        post_roll=0,
        merge_window=0,
        event_db=db,
        on_event_update=lambda eid, action, cam: updates.append((eid, action, cam)),
        on_snapshot_ready=lambda data: snapshot_ready_calls.append(data),
    )
    recorder.event_data["notification_sent"] = True

    async def fake_record_service(domain, service, service_data, blocking=False):
        if domain == "camera" and service == "record":
            Path(service_data["filename"]).write_bytes(b"\x00" * 2048)
            # Upgrade event type mid-recording and turn sensor off so loop ends after 1 segment
            recorder.upgrade_event_type("binary_sensor.front_door_person")
            recorder.sensor_off()

    mock_hass.services.async_call = AsyncMock(side_effect=fake_record_service)

    fake_img = MagicMock()
    fake_img.content = b"\xff\xd8\xff\xe0snapshot"

    async def fake_ffmpeg(*args, **kwargs):
        # Last positional arg is the output file (thumb.jpg)
        out_path = Path(args[-1])
        out_path.write_bytes(b"\xff\xd8\xff\xe0thumb")
        proc = MagicMock()
        proc.returncode = 0
        proc.wait = AsyncMock(return_value=0)
        return proc

    with patch("homeassistant.components.camera.async_get_image", new=AsyncMock(return_value=fake_img)), \
         patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("asyncio.create_subprocess_exec", side_effect=fake_ffmpeg), \
         patch("custom_components.reolink_ha_sekurity.recorder.merge_event_segments", return_value="event.mp4"):
        await recorder.run()

    row = db.get_event(recorder.event_id)
    assert row is not None
    assert row["status"] == "complete"
    assert row["event_type"] == "person"
    assert row["snapshot"] == "snapshot.jpg"
    assert row["thumbnail"] == "thumb.jpg"
    assert row["segment_count"] == 1
    assert row["type_upgraded_at"] is not None

    actions = [u[1] for u in updates]
    assert "started" in actions
    assert "segment_saved" in actions
    assert "completed" in actions
    assert len(snapshot_ready_calls) == 1
    assert snapshot_ready_calls[0]["thumbnail"] == "thumb.jpg"
    db.close()


@pytest.mark.asyncio
async def test_recorder_snapshot_fallback_from_segment(
    mock_hass, tmp_media_dir, tmp_path
):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()
    snapshot_ready_calls: list[dict] = []

    recorder = EventRecorder(
        hass=mock_hass,
        camera_entity="camera.front_door",
        camera_name="front_door",
        trigger_entity="binary_sensor.front_door_person",
        event_type="person",
        media_path=str(tmp_media_dir),
        post_roll=0,
        merge_window=0,
        event_db=db,
        on_snapshot_ready=lambda data: snapshot_ready_calls.append(data),
    )
    recorder.event_data["notification_sent"] = True

    async def fake_record_service(domain, service, service_data, blocking=False):
        if domain == "camera" and service == "record":
            Path(service_data["filename"]).write_bytes(b"\x00" * 2048)
            recorder.sensor_off()

    mock_hass.services.async_call = AsyncMock(side_effect=fake_record_service)

    async def fake_ffmpeg(*args, **kwargs):
        out_path = Path(args[-1])
        out_path.write_bytes(b"\xff\xd8\xff\xe0frame")
        proc = MagicMock()
        proc.returncode = 0
        proc.wait = AsyncMock(return_value=0)
        return proc

    with patch("homeassistant.components.camera.async_get_image", new=AsyncMock(side_effect=RuntimeError("busy"))), \
         patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("asyncio.sleep", new=AsyncMock()), \
         patch("asyncio.create_subprocess_exec", side_effect=fake_ffmpeg), \
         patch("custom_components.reolink_ha_sekurity.recorder.merge_event_segments", return_value="event.mp4"):
        await recorder.run()

    row = db.get_event(recorder.event_id)
    assert row is not None
    assert row["snapshot"] == "snapshot.jpg"
    assert row["thumbnail"] == "thumb.jpg"
    assert len(snapshot_ready_calls) == 1
    db.close()


@pytest.mark.asyncio
async def test_recorder_three_consecutive_failures_marks_error(
    mock_hass, tmp_media_dir, tmp_path
):
    db = EventDatabase(tmp_path / "events.db")
    db.init_db()

    recorder = EventRecorder(
        hass=mock_hass,
        camera_entity="camera.front_door",
        camera_name="front_door",
        trigger_entity="binary_sensor.front_door_person",
        event_type="person",
        media_path=str(tmp_media_dir),
        event_db=db,
    )

    # camera.record returns without creating segment file -> 3 consecutive failures
    mock_hass.services.async_call = AsyncMock()

    with patch("homeassistant.components.camera.async_get_image", new=AsyncMock(return_value=None)), \
         patch("custom_components.reolink_ha_sekurity.storage.is_nas_mounted", return_value=True), \
         patch("asyncio.sleep", new=AsyncMock()):
        await recorder.run()

    row = db.get_event(recorder.event_id)
    assert row is not None
    assert row["status"] == "error"
    assert "3 consecutive" in (row["error"] or "")
    db.close()
