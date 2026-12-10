"""Binary sensor platform for Reolink HA Sekurity diagnostics."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_CAMERA_ENTITY, DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Reolink HA Sekurity binary sensors from config entry."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities: list[BinarySensorEntity] = [
        SekurityNasMountedBinarySensor(coordinator, config_entry.entry_id)
    ]

    for camera_name, cam_cfg in coordinator.cameras.items():
        camera_entity = cam_cfg.get(CONF_CAMERA_ENTITY, "")
        entities.append(
            SekurityCameraRecordingBinarySensor(
                coordinator, config_entry.entry_id, camera_name
            )
        )
        entities.append(
            SekurityCameraStreamBinarySensor(
                coordinator, config_entry.entry_id, camera_name, camera_entity
            )
        )

    async_add_entities(entities)


class _BaseSekurityBinarySensor(BinarySensorEntity):
    """Base binary sensor subscribing to coordinator updates."""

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


class SekurityNasMountedBinarySensor(_BaseSekurityBinarySensor):
    """Binary sensor indicating whether the NAS media path is mounted."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_name = "Sekurity NAS Mounted"
        self._attr_unique_id = f"{entry_id}_nas_mounted"
        self.entity_id = f"binary_sensor.{DOMAIN}_nas_mounted"
        self._attr_icon = "mdi:nas"

    @property
    def is_on(self) -> bool:
        return bool(self._coordinator.nas_mounted)


class SekurityCameraRecordingBinarySensor(_BaseSekurityBinarySensor):
    """Binary sensor indicating whether a camera is actively recording an event."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator, entry_id: str, camera_name: str) -> None:
        super().__init__(coordinator)
        self._camera_name = camera_name
        pretty = camera_name.replace("_", " ").title()
        self._attr_name = f"Sekurity {pretty} Recording"
        self._attr_unique_id = f"{entry_id}_{camera_name}_recording"
        self.entity_id = f"binary_sensor.{DOMAIN}_{camera_name}_recording"
        self._attr_icon = "mdi:record-rec"

    @property
    def is_on(self) -> bool:
        return self._camera_name in self._coordinator.active_events

    @property
    def extra_state_attributes(self) -> dict:
        rec = self._coordinator.active_events.get(self._camera_name)
        if rec is None:
            return {}
        return {
            "event_id": rec.event_id,
            "event_type": rec.event_data.get("event_type"),
            "started_at": rec.event_data.get("started_at"),
        }


class SekurityCameraStreamBinarySensor(_BaseSekurityBinarySensor):
    """Binary sensor indicating whether the camera's keepalive RTSP stream is alive."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(
        self, coordinator, entry_id: str, camera_name: str, camera_entity: str
    ) -> None:
        super().__init__(coordinator)
        self._camera_name = camera_name
        self._camera_entity = camera_entity
        pretty = camera_name.replace("_", " ").title()
        self._attr_name = f"Sekurity {pretty} Stream"
        self._attr_unique_id = f"{entry_id}_{camera_name}_stream"
        self.entity_id = f"binary_sensor.{DOMAIN}_{camera_name}_stream"
        self._attr_icon = "mdi:cctv"

    @property
    def is_on(self) -> bool:
        keeper = getattr(self._coordinator, "_stream_keeper", None)
        if keeper is None or not self._camera_entity:
            return False
        return bool(keeper.is_stream_alive(self._camera_entity))
