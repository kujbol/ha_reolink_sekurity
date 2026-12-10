"""Sensor platform for Reolink HA Sekurity diagnostics."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfInformation
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Reolink HA Sekurity sensors from config entry."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities: list[SensorEntity] = [
        SekurityStorageSensor(coordinator, config_entry.entry_id)
    ]

    for camera_name in coordinator.cameras:
        entities.append(
            SekurityCameraLastDetectionSensor(
                coordinator, config_entry.entry_id, camera_name
            )
        )

    async_add_entities(entities)


class _BaseSekuritySensor(SensorEntity):
    """Base sensor subscribing to coordinator updates."""

    _attr_should_poll = False

    def __init__(self, coordinator) -> None:
        self._coordinator = coordinator
        self._unsub = None

    async def async_added_to_hass(self) -> None:
        self._unsub = self._coordinator.async_add_listener(self._handle_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class SekurityStorageSensor(_BaseSekuritySensor):
    """Sensor reporting free space on the NAS media path and DB event count."""

    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.GIGABYTES

    def __init__(self, coordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_name = "Sekurity Storage Free"
        self._attr_unique_id = f"{entry_id}_storage_free"
        self.entity_id = f"sensor.{DOMAIN}_storage_free"
        self._attr_icon = "mdi:harddisk"

    @property
    def native_value(self) -> float | None:
        return self._coordinator.storage_stats.get("free_gb")

    @property
    def extra_state_attributes(self) -> dict:
        stats = self._coordinator.storage_stats
        return {
            "total_gb": stats.get("total_gb"),
            "used_gb": stats.get("used_gb"),
            "used_percent": stats.get("used_percent"),
            "db_events_count": stats.get("db_events_count", 0),
        }


class SekurityCameraLastDetectionSensor(_BaseSekuritySensor):
    """Sensor reporting the most recent detection type for a camera."""

    def __init__(self, coordinator, entry_id: str, camera_name: str) -> None:
        super().__init__(coordinator)
        self._camera_name = camera_name
        pretty = camera_name.replace("_", " ").title()
        self._attr_name = f"Sekurity {pretty} Last Detection"
        self._attr_unique_id = f"{entry_id}_{camera_name}_last_detection"
        self.entity_id = f"sensor.{DOMAIN}_{camera_name}_last_detection"
        self._attr_icon = "mdi:motion-sensor"

    def _get_last_event(self) -> dict | None:
        active = self._coordinator.active_events.get(self._camera_name)
        if active is not None:
            return active.event_data
        db = getattr(self._coordinator, "event_db", None)
        if db is None:
            return None
        try:
            return db.get_last_event_for_camera(self._camera_name)
        except Exception:
            return None

    @property
    def native_value(self) -> str:
        ev = self._get_last_event()
        if ev is None:
            return "none"
        return ev.get("event_type", "none")

    @property
    def extra_state_attributes(self) -> dict:
        ev = self._get_last_event()
        if ev is None:
            return {}
        return {
            "event_id": ev.get("event_id"),
            "started_at": ev.get("started_at"),
            "alarm_active": bool(ev.get("alarm_active", False)),
        }
