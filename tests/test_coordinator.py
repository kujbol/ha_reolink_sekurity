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
from custom_components.reolink_ha_sekurity.storage import MediaPathUnavailable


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
