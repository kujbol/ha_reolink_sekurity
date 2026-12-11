"""Coordinator for Reolink HA Sekurity."""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)

from .alarm import should_activate_lights, should_notify
from .api import (
    ConfigAPIView,
    EventDetailAPIView,
    EventPinAPIView,
    EventsAPIView,
    MediaFileView,
)
from .const import (
    ACTION_DISARM_ALARM,
    ACTION_LIGHTS_ON,
    ACTION_SNOOZE_15M,
    CONF_ALARM_SENSORS,
    CONF_CAMERA_ENTITY,
    CONF_CAMERAS,
    CONF_CLIP_DURATION,
    CONF_DASHBOARD_PATH,
    CONF_ERROR_NOTIFY_TARGETS,
    CONF_LIGHT_ENTITIES,
    CONF_LIGHT_TIMEOUT,
    CONF_LOOKBACK,
    CONF_MAX_DURATION,
    CONF_MEDIA_PATH,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_NOTIFY_TARGETS,
    CONF_POST_ROLL,
    CONF_RECORD_SENSORS,
    CONF_RETENTION_MIN_FREE_GB,
    CONF_SENSOR_DEBOUNCE,
    CONF_TRIGGER_SENSORS,
    DB_FILENAME,
    DEFAULT_CLIP_DURATION,
    DEFAULT_LIGHT_TIMEOUT,
    DEFAULT_LOOKBACK,
    DEFAULT_MAX_DURATION,
    DEFAULT_MEDIA_PATH,
    DEFAULT_NIGHT_END,
    DEFAULT_NIGHT_START,
    DEFAULT_POST_ROLL,
    DEFAULT_RETENTION_MIN_FREE_GB,
    DEFAULT_SENSOR_DEBOUNCE,
    DEFAULT_SNOOZE_MINUTES,
    EVENT_UPDATED,
    FULL_ALARM_ENTITY,
    NIGHT_ALARM_ENTITY,
)
from .db import EventDatabase
from .lights import LightController
from .notifications import send_error_notification, send_event_notification
from .recorder import EventRecorder
from .storage import (
    MediaPathUnavailable,
    cleanup_old_recordings,
    ensure_camera_dirs,
    get_media_base_path,
    is_nas_mounted,
    verify_media_path,
)
from .stream_keeper import StreamKeeper

_LOGGER = logging.getLogger(__name__)


class ReolinkHaSekurityCoordinator:
    """Core coordinator — sets up listeners, manages recordings."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass = hass
        self.entry = entry
        self.config = entry.data
        self.active_events: dict[str, EventRecorder] = {}  # camera_name → recorder
        self._unsub_listeners: list[callback] = []
        self._light_controller: LightController | None = None
        self._stream_keeper: StreamKeeper | None = None
        self._sensor_to_camera: dict[str, str] = {}  # sensor_entity → camera_name
        self._nas_error_notified: bool = False  # Prevents notification spam when NAS is down
        self._last_error_notify_at: datetime | None = None
        self.ERROR_NOTIFY_COOLDOWN_SECONDS = 1800  # 30 minutes minimum between error notifications
        self._cancel_health_check: callback | None = None  # Periodic stuck-recorder check
        self._debounce_handles: dict[str, asyncio.TimerHandle] = {}  # sensor_entity → timer
        self._listeners: list[callback] = []
        self._snooze_until: datetime | None = None
        self._migration_running: bool = False
        self._migration_task: asyncio.Task | None = None
        self.nas_mounted: bool = False
        self.storage_stats: dict[str, Any] = {}

        config_dir = Path(getattr(getattr(hass, "config", None), "config_dir", "/config") or "/config")
        self.event_db = EventDatabase(config_dir / ".storage" / DB_FILENAME)

        # Grace period beyond max_duration before force-killing a recorder
        self.STUCK_RECORDER_GRACE = 60  # seconds

    @callback
    def async_add_listener(self, update_callback: callback) -> callback:
        """Register an entity listener to be notified on state/event updates."""
        self._listeners.append(update_callback)

        @callback
        def _remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    @callback
    def _notify_listeners(self) -> None:
        """Notify all registered entity listeners."""
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.debug("[SEKURITY] Error calling entity listener", exc_info=True)

    @callback
    def fire_event_updated(self, event_id: str, action: str, camera: str = "") -> None:
        """Fire HA bus event for real-time Lovelace updates and notify entities."""
        self.hass.bus.async_fire(
            EVENT_UPDATED,
            {"event_id": event_id, "action": action, "camera": camera},
        )
        self._notify_listeners()

    def is_snoozed(self) -> bool:
        """Return True if notifications are currently snoozed."""
        if self._snooze_until is None:
            return False
        if datetime.now(timezone.utc) < self._snooze_until:
            return True
        self._snooze_until = None
        return False

    def _on_snapshot_ready(self, event_data: dict) -> None:
        """Update the existing push notification once snapshot/thumbnail is captured."""
        if not self.notify_targets or self.is_snoozed():
            return
        self.hass.async_create_task(
            send_event_notification(
                self.hass,
                event_data,
                self.notify_targets,
                self.dashboard_path,
                is_update=True,
            )
        )

    @callback
    def _schedule_background_migration(self) -> None:
        """Schedule NAS -> SQLite migration as a non-blocking background task."""
        if self._migration_running:
            return
        if self._migration_task is not None and not self._migration_task.done():
            return
        if not self.event_db.has_pending_migrations(list(self.cameras.keys())):
            return
        self._migration_task = self.hass.async_create_background_task(
            self._async_run_migration(),
            name="sekurity_nas_migration",
        )

    async def _async_run_migration(self) -> None:
        """Run NAS -> SQLite migration in the executor without blocking HA startup."""
        if self._migration_running:
            return
        camera_names = list(self.cameras.keys())
        if not self.event_db.has_pending_migrations(camera_names):
            return
        self._migration_running = True
        try:
            imported = await self.hass.async_add_executor_job(
                self.event_db.migrate_from_nas_indexes,
                self.media_path,
                camera_names,
            )
            if imported > 0:
                await self.hass.async_add_executor_job(self._refresh_storage_stats)
                self.fire_event_updated("", "migrated", "")
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("[SEKURITY] Background NAS migration failed")
        finally:
            self._migration_running = False

    def _refresh_storage_stats(self) -> None:
        """Check NAS mount state and disk usage (runs in executor)."""
        try:
            mount_name = self.media_path.split("/")[0]
            mount_point = Path("/media") / mount_name
            mounted = is_nas_mounted(mount_point)
            self.nas_mounted = mounted

            target_path = get_media_base_path(self.media_path)
            if target_path.exists():
                if mounted:
                    try:
                        cleaned = cleanup_old_recordings(
                            self.media_path, self.event_db, self.retention_min_free_gb
                        )
                        if cleaned > 0:
                            _LOGGER.warning(
                                "[SEKURITY] NAS auto-cleanup removed %d oldest unpinned event(s)",
                                cleaned,
                            )
                    except Exception as exc:
                        _LOGGER.error("[SEKURITY] NAS auto-cleanup failed: %s", exc)
                usage = shutil.disk_usage(target_path)
                total_gb = round(usage.total / (1024 ** 3), 2)
                used_gb = round(usage.used / (1024 ** 3), 2)
                free_gb = round(usage.free / (1024 ** 3), 2)
                used_pct = round((usage.used / usage.total) * 100, 1) if usage.total > 0 else 0.0
                self.storage_stats = {
                    "total_gb": total_gb,
                    "used_gb": used_gb,
                    "free_gb": free_gb,
                    "used_percent": used_pct,
                }
                if mounted and free_gb >= 0.5:
                    self._nas_error_notified = False
        except Exception as exc:
            _LOGGER.debug("[SEKURITY] Could not refresh storage stats: %s", exc)
        try:
            db_count = self.event_db.get_total_count()
            self.storage_stats["db_events_count"] = db_count
        except Exception:
            pass

    @property
    def media_path(self) -> str:
        return self.config.get(CONF_MEDIA_PATH, DEFAULT_MEDIA_PATH)

    @property
    def notify_targets(self) -> list[str]:
        return self.config.get(CONF_NOTIFY_TARGETS, [])

    @property
    def error_notify_targets(self) -> list[str]:
        targets = self.config.get(CONF_ERROR_NOTIFY_TARGETS, [])
        return targets if targets else self.notify_targets

    @property
    def night_start(self) -> str:
        return self.config.get(CONF_NIGHT_START, DEFAULT_NIGHT_START)

    @property
    def night_end(self) -> str:
        return self.config.get(CONF_NIGHT_END, DEFAULT_NIGHT_END)

    @property
    def dashboard_path(self) -> str:
        return self.config.get(CONF_DASHBOARD_PATH, "/dashboard-security/security")

    @property
    def cameras(self) -> dict[str, dict]:
        return self.config.get(CONF_CAMERAS, {})

    @property
    def retention_min_free_gb(self) -> float:
        return float(self.config.get(CONF_RETENTION_MIN_FREE_GB, DEFAULT_RETENTION_MIN_FREE_GB))

    async def async_setup(self) -> None:
        """Initialize the integration."""
        _LOGGER.warning("[SEKURITY] Setting up Reolink HA Sekurity")
        _LOGGER.warning("[SEKURITY] Config cameras: %s", list(self.cameras.keys()))

        # 1. Initialize local SQLite index (fast, never blocks startup on NAS I/O)
        await self.hass.async_add_executor_job(self.event_db.init_db)

        # 2. Forward to switch, sensor, and binary_sensor platforms
        await self.hass.config_entries.async_forward_entry_setups(
            self.entry, ["switch", "sensor", "binary_sensor"]
        )

        # 3. Create media directories and check initial storage stats
        await self.hass.async_add_executor_job(self._create_media_dirs)
        await self.hass.async_add_executor_job(self._refresh_storage_stats)

        # 3. Set up light controller
        light_entities = self.config.get(CONF_LIGHT_ENTITIES, [])
        light_timeout = self.config.get(CONF_LIGHT_TIMEOUT, DEFAULT_LIGHT_TIMEOUT)
        self._light_controller = LightController(
            self.hass, light_entities, light_timeout
        )

        # 4. Build sensor → camera mapping and register listeners
        all_sensors = []
        for camera_name, cam_cfg in self.cameras.items():
            record_sensors = cam_cfg.get(CONF_RECORD_SENSORS, cam_cfg.get(CONF_TRIGGER_SENSORS, []))
            _LOGGER.warning(
                "[SEKURITY] Camera '%s': entity=%s, record_sensors=%s",
                camera_name,
                cam_cfg.get(CONF_CAMERA_ENTITY),
                record_sensors,
            )
            for sensor in record_sensors:
                self._sensor_to_camera[sensor] = camera_name
                all_sensors.append(sensor)

        _LOGGER.warning("[SEKURITY] Listening to sensors: %s", all_sensors)

        if all_sensors:
            unsub = async_track_state_change_event(
                self.hass, all_sensors, self._on_sensor_change
            )
            self._unsub_listeners.append(unsub)
        else:
            _LOGGER.warning("[SEKURITY] WARNING: No sensors to monitor!")

        # Listen for actionable push notification responses
        unsub_actions = self.hass.bus.async_listen(
            "mobile_app_notification_action", self._on_notification_action
        )
        self._unsub_listeners.append(unsub_actions)

        # 5. Register API views
        self.hass.http.register_view(EventsAPIView(self))
        self.hass.http.register_view(EventDetailAPIView(self))
        self.hass.http.register_view(EventPinAPIView(self))
        self.hass.http.register_view(MediaFileView(self))
        self.hass.http.register_view(ConfigAPIView(self))

        _LOGGER.warning(
            "[SEKURITY] Ready — monitoring %d cameras, %d sensors",
            len(self.cameras),
            len(all_sensors),
        )

        # 6. Start periodic health check for stuck recorders (every 5 min)
        self._cancel_health_check = async_track_time_interval(
            self.hass,
            self._periodic_health_check,
            timedelta(minutes=5),
        )
        _LOGGER.info("[SEKURITY] Stuck-recorder health check scheduled (every 5 min)")

        from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
        from homeassistant.core import CoreState

        # 7. Schedule non-blocking NAS -> SQLite migration after HA finishes booting
        if self.hass.state == CoreState.running:
            self._schedule_background_migration()
        else:
            unsub_mig = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, lambda *_: self._schedule_background_migration()
            )
            if callable(unsub_mig):
                self._unsub_listeners.append(unsub_mig)

        # 8. Start StreamKeeper — keeps RTSP streams alive 24/7
        camera_entities = [
            cam_cfg[CONF_CAMERA_ENTITY]
            for cam_cfg in self.cameras.values()
            if CONF_CAMERA_ENTITY in cam_cfg
        ]
        if camera_entities:
            self._stream_keeper = StreamKeeper(self.hass)
            # Delay stream start slightly to let camera entities finish loading
            async def _start_streams(*_args):
                await self._stream_keeper.async_start(camera_entities)

            if self.hass.state == CoreState.running:
                self.hass.async_create_task(_start_streams())
            else:
                self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, _start_streams
                )

    async def _on_notification_action(self, event: Event) -> None:
        """Handle actionable push notification button presses from Companion App."""
        action = event.data.get("action")
        if not action:
            return

        if action == ACTION_DISARM_ALARM:
            _LOGGER.info("[SEKURITY] Notification action: disarming alarms")
            for entity_id in (FULL_ALARM_ENTITY, NIGHT_ALARM_ENTITY):
                await self.hass.services.async_call(
                    "switch", "turn_off", {"entity_id": entity_id}, blocking=False
                )
        elif action == ACTION_LIGHTS_ON:
            _LOGGER.info("[SEKURITY] Notification action: turning on lights")
            if self._light_controller:
                await self._light_controller.activate()
        elif action == ACTION_SNOOZE_15M:
            self._snooze_until = datetime.now(timezone.utc) + timedelta(
                minutes=DEFAULT_SNOOZE_MINUTES
            )
            _LOGGER.info(
                "[SEKURITY] Notification action: snoozed notifications for %d min (until %s)",
                DEFAULT_SNOOZE_MINUTES,
                self._snooze_until.isoformat(),
            )

    def _create_media_dirs(self) -> None:
        """Create camera directories on the NAS."""
        try:
            for camera_name in self.cameras:
                ensure_camera_dirs(self.media_path, camera_name)
            self._nas_error_notified = False  # NAS is back — reset flag
        except MediaPathUnavailable as exc:
            _LOGGER.error("[SEKURITY] NAS media path unavailable: %s", exc)

    async def _on_sensor_change(self, event: Event) -> None:
        """Handle binary sensor state changes."""
        entity_id = event.data.get("entity_id", "")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")

        if new_state is None:
            return

        new_val = new_state.state
        old_val = old_state.state if old_state else None

        # Ignore unavailable/unknown transitions unless a recording is active
        if new_val in ("unavailable", "unknown") and old_val not in ("on", "detected"):
            _LOGGER.debug(
                "[SEKURITY] Ignoring %s -> %s for %s (not actionable)",
                old_val, new_val, entity_id,
            )
            return

        _LOGGER.debug(
            "[SEKURITY] Sensor change: %s -> %s (was: %s)",
            entity_id, new_val, old_val,
        )

        camera_name = self._sensor_to_camera.get(entity_id)
        if camera_name is None:
            _LOGGER.warning("[SEKURITY] Sensor %s not mapped to any camera", entity_id)
            return

        cam_cfg = self.cameras.get(camera_name)
        if cam_cfg is None:
            return

        if new_val in ("on", "detected"):
            _LOGGER.warning("[SEKURITY] DETECTION: %s on %s", entity_id, camera_name)

            # If there's already an active event, skip debounce (re-fire handling)
            if camera_name in self.active_events:
                await self._handle_sensor_on(entity_id, camera_name, cam_cfg)
                return

            # Debounce: wait before starting a new event to filter sub-second blips
            debounce_secs = cam_cfg.get(
                CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE
            )
            if debounce_secs > 0:
                # Cancel any existing debounce timer for this sensor
                existing = self._debounce_handles.pop(entity_id, None)
                if existing is not None:
                    existing.cancel()

                _LOGGER.info(
                    "[SEKURITY] Debouncing %s for %ds before starting event",
                    entity_id, debounce_secs,
                )
                loop = self.hass.loop
                handle = loop.call_later(
                    debounce_secs,
                    lambda eid=entity_id, cn=camera_name, cc=cam_cfg: (
                        self.hass.async_create_task(
                            self._debounce_fire(eid, cn, cc),
                            f"sekurity_debounce_{eid}",
                        )
                    ),
                )
                self._debounce_handles[entity_id] = handle
            else:
                await self._handle_sensor_on(entity_id, camera_name, cam_cfg)

        elif new_val in ("off", "clear", "unavailable", "unknown") and old_val in ("on", "detected"):
            # Cancel pending debounce if sensor turned off before debounce fired
            pending = self._debounce_handles.pop(entity_id, None)
            if pending is not None:
                pending.cancel()
                _LOGGER.info(
                    "[SEKURITY] Debounce CANCELLED for %s on %s "
                    "(sensor turned off within debounce window — likely false positive)",
                    entity_id, camera_name,
                )
            else:
                await self._handle_sensor_off(entity_id, camera_name)

    async def _debounce_fire(
        self, entity_id: str, camera_name: str, cam_cfg: dict
    ) -> None:
        """Called after debounce timer expires. Start recording if sensor is still on."""
        # Clean up the handle reference
        self._debounce_handles.pop(entity_id, None)

        # Verify the sensor is still on (it could have turned off and back on)
        state = self.hass.states.get(entity_id)
        sensor_val = state.state if state else "unknown"

        if sensor_val in ("on", "detected"):
            _LOGGER.warning(
                "[SEKURITY] Debounce CONFIRMED for %s on %s "
                "(sensor still on after debounce — starting event)",
                entity_id, camera_name,
            )
            await self._handle_sensor_on(entity_id, camera_name, cam_cfg)
        else:
            _LOGGER.info(
                "[SEKURITY] Debounce EXPIRED for %s on %s "
                "(sensor is now %s — skipping event, likely false positive)",
                entity_id, camera_name, sensor_val,
            )

    async def _handle_sensor_on(
        self, entity_id: str, camera_name: str, cam_cfg: dict
    ) -> None:
        """Handle a detection sensor turning ON."""
        if camera_name in self.active_events:
            recorder = self.active_events[camera_name]

            # Check if the existing recorder is stuck
            if recorder.is_stuck(self.STUCK_RECORDER_GRACE):
                _LOGGER.error(
                    "[SEKURITY] STUCK RECORDER detected for %s: "
                    "event=%s has been running for %.0fs "
                    "(max_duration=%ds + grace=%ds). Force-stopping.",
                    camera_name, recorder.event_id,
                    recorder.elapsed_seconds(),
                    recorder.max_duration, self.STUCK_RECORDER_GRACE,
                )
                recorder.stop()
                self.active_events.pop(camera_name, None)
            else:
                # Event already recording — upgrade type if needed and reset merge
                recorder.upgrade_event_type(entity_id)
                recorder.sensor_on_again()
                _LOGGER.info(
                    "[SEKURITY] Sensor %s re-fired during active event %s "
                    "(elapsed=%.0fs, segments=%d)",
                    entity_id, recorder.event_id,
                    recorder.elapsed_seconds(),
                    len(recorder.event_data.get("segments", [])),
                )

                # If this trigger is an alarm sensor and notification hasn't been sent, notify now
                alarm_sensors = cam_cfg.get(CONF_ALARM_SENSORS, cam_cfg.get(CONF_TRIGGER_SENSORS, []))
                is_alarm_sensor = entity_id in alarm_sensors

                if is_alarm_sensor and not recorder.event_data.get("notification_sent"):
                    if should_notify(self.hass, True, self.night_start, self.night_end):
                        recorder.event_data["alarm_active"] = True
                        if not self.is_snoozed():
                            recorder.event_data["notification_sent"] = True
                            self.hass.async_create_task(
                                send_event_notification(
                                    self.hass,
                                    recorder.event_data,
                                    self.notify_targets,
                                    self.dashboard_path,
                                )
                            )
                    if should_activate_lights(self.hass, True, self.night_start, self.night_end):
                        recorder.event_data["lights_activated"] = True
                        if self._light_controller:
                            self.hass.async_create_task(
                                self._light_controller.activate()
                            )
                return

        # Verify NAS is available (and has free space) before starting a new recording
        try:
            await self.hass.async_add_executor_job(
                verify_media_path, self.media_path
            )
        except MediaPathUnavailable as exc:
            _LOGGER.error(
                "[SEKURITY] Cannot start recording for %s — NAS unavailable: %s",
                camera_name,
                exc,
            )
            await self._send_throttled_error_notification(
                camera_name,
                f"NAS media storage is unavailable: {exc}",
            )
            return

        # Ensure camera stream is warm before recording
        if self._stream_keeper:
            await self._stream_keeper.ensure_stream_ready(
                cam_cfg[CONF_CAMERA_ENTITY]
            )

        # Start a new event
        event_type = EventRecorder._detect_event_type(self.hass, entity_id)
        _LOGGER.info(
            "New event: %s detected on %s (sensor: %s)",
            event_type,
            camera_name,
            entity_id,
        )

        recorder = EventRecorder(
            hass=self.hass,
            camera_entity=cam_cfg[CONF_CAMERA_ENTITY],
            camera_name=camera_name,
            trigger_entity=entity_id,
            event_type=event_type,
            media_path=self.media_path,
            clip_duration=cam_cfg.get(CONF_CLIP_DURATION, DEFAULT_CLIP_DURATION),
            max_duration=cam_cfg.get(CONF_MAX_DURATION, DEFAULT_MAX_DURATION),
            lookback=cam_cfg.get(CONF_LOOKBACK, DEFAULT_LOOKBACK),
            post_roll=cam_cfg.get(CONF_POST_ROLL, DEFAULT_POST_ROLL),
            stream_keeper=self._stream_keeper,
            event_db=self.event_db,
            on_event_update=self.fire_event_updated,
            on_snapshot_ready=self._on_snapshot_ready,
        )
        self.active_events[camera_name] = recorder
        self._notify_listeners()

        _LOGGER.info(
            "[SEKURITY] Launching recording task for %s "
            "(event=%s, active_cameras=%d)",
            camera_name, recorder.event_id, len(self.active_events),
        )

        # Launch recording as background task (must not block HA startup)
        recorder.task = self.hass.async_create_background_task(
            self._run_and_cleanup(camera_name, recorder),
            name=f"sekurity_record_{camera_name}",
        )

        # Evaluate alarm (non-blocking — don't delay recording start)
        alarm_sensors = cam_cfg.get(CONF_ALARM_SENSORS, cam_cfg.get(CONF_TRIGGER_SENSORS, []))
        is_alarm_sensor = entity_id in alarm_sensors

        if is_alarm_sensor and should_notify(
            self.hass, True, self.night_start, self.night_end
        ):
            recorder.event_data["alarm_active"] = True
            if not self.is_snoozed():
                recorder.event_data["notification_sent"] = True
                # Send notification immediately (before first segment finishes)
                self.hass.async_create_task(
                    send_event_notification(
                        self.hass,
                        recorder.event_data,
                        self.notify_targets,
                        self.dashboard_path,
                    )
                )

        if is_alarm_sensor and should_activate_lights(
            self.hass, True, self.night_start, self.night_end
        ):
            recorder.event_data["lights_activated"] = True
            if self._light_controller:
                self.hass.async_create_task(
                    self._light_controller.activate()
                )

    async def _handle_sensor_off(
        self, entity_id: str, camera_name: str
    ) -> None:
        """Handle a detection sensor turning OFF."""
        if camera_name in self.active_events:
            recorder = self.active_events[camera_name]
            # Check if ALL trigger sensors for this camera are off
            cam_cfg = self.cameras.get(camera_name, {})
            record_sensors = cam_cfg.get(CONF_RECORD_SENSORS, cam_cfg.get(CONF_TRIGGER_SENSORS, []))
            any_still_on = False
            for sensor in record_sensors:
                state = self.hass.states.get(sensor)
                if state and state.state in ("on", "detected"):
                    any_still_on = True
                    break

            if not any_still_on:
                recorder.sensor_off()
                _LOGGER.debug(
                    "All sensors off for %s — post-roll started", camera_name
                )

    async def _send_throttled_error_notification(
        self, camera_name: str, message: str
    ) -> None:
        """Send an error notification at most once per outage / cooldown window."""
        if not self.error_notify_targets or self._nas_error_notified:
            return
        now = datetime.now(timezone.utc)
        if self._last_error_notify_at is not None:
            elapsed = (now - self._last_error_notify_at).total_seconds()
            if elapsed < self.ERROR_NOTIFY_COOLDOWN_SECONDS:
                _LOGGER.debug(
                    "[SEKURITY] Suppressing error notification for %s (cooldown %.0fs remaining)",
                    camera_name,
                    self.ERROR_NOTIFY_COOLDOWN_SECONDS - elapsed,
                )
                return
        self._nas_error_notified = True
        self._last_error_notify_at = now
        await send_error_notification(
            self.hass,
            self.error_notify_targets,
            camera_name,
            message,
        )

    async def _run_and_cleanup(
        self, camera_name: str, recorder: EventRecorder
    ) -> None:
        """Run the recorder and clean up when done."""
        try:
            await recorder.run()
            if recorder.event_data.get("status") == "complete":
                self._nas_error_notified = False
        except MediaPathUnavailable as exc:
            _LOGGER.error(
                "[SEKURITY] Recording failed for %s — NAS unavailable: %s",
                camera_name, exc,
            )
            await self._send_throttled_error_notification(
                camera_name,
                f"NAS media storage became unavailable during recording: {exc}",
            )
        except Exception:
            _LOGGER.exception(
                "[SEKURITY] Recording FAILED for %s (event=%s)",
                camera_name, recorder.event_id,
            )
            await self._send_throttled_error_notification(
                camera_name,
                f"Recording failed for camera {camera_name}",
            )
        finally:
            self.active_events.pop(camera_name, None)
            self._notify_listeners()
            _LOGGER.info(
                "[SEKURITY] Cleaned up event for %s "
                "(remaining active: %d cameras: %s)",
                camera_name, len(self.active_events),
                list(self.active_events.keys()),
            )

    async def _periodic_health_check(self, now=None) -> None:
        """Periodically check for stuck recorders, refresh stats, and retry pending migration."""
        await self.hass.async_add_executor_job(self._refresh_storage_stats)
        self._notify_listeners()

        if self.event_db.has_pending_migrations(list(self.cameras.keys())) and not self._migration_running:
            self._schedule_background_migration()

        if not self.active_events:
            return

        _LOGGER.debug(
            "[SEKURITY] Health check: %d active events: %s",
            len(self.active_events),
            {name: f"{rec.event_id} ({rec.elapsed_seconds():.0f}s)"
             for name, rec in self.active_events.items()},
        )

        stuck_cameras = []
        for camera_name, recorder in list(self.active_events.items()):
            if recorder.is_stuck(self.STUCK_RECORDER_GRACE):
                stuck_cameras.append((camera_name, recorder))

        for camera_name, recorder in stuck_cameras:
            _LOGGER.error(
                "[SEKURITY] HEALTH CHECK: Force-stopping stuck recorder "
                "for %s: event=%s, elapsed=%.0fs, max_duration=%ds, "
                "segments=%d, entity=%s",
                camera_name, recorder.event_id,
                recorder.elapsed_seconds(), recorder.max_duration,
                len(recorder.event_data.get("segments", [])),
                recorder.camera_entity,
            )
            recorder.stop()
            self.active_events.pop(camera_name, None)

            # Notify if configured
            if self.error_notify_targets:
                await send_error_notification(
                    self.hass,
                    self.error_notify_targets,
                    camera_name,
                    f"Stuck recording detected and cleaned up for {camera_name}. "
                    f"Event {recorder.event_id} was running for "
                    f"{recorder.elapsed_seconds()/60:.0f} minutes.",
                )

    async def async_teardown(self) -> None:
        """Clean up on unload."""
        _LOGGER.info(
            "[SEKURITY] Tearing down: %d active events, %d listeners",
            len(self.active_events), len(self._unsub_listeners),
        )

        # Cancel background migration if still running
        if self._migration_task and not self._migration_task.done():
            self._migration_task.cancel()
        self._migration_task = None
        self._migration_running = False

        # Cancel periodic health check
        if self._cancel_health_check:
            self._cancel_health_check()
            self._cancel_health_check = None

        # Cancel all state listeners
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

        # Stop all active recordings
        for name, recorder in self.active_events.items():
            _LOGGER.info("[SEKURITY] Stopping active recorder: %s", name)
            recorder.stop()
        self.active_events.clear()

        # Stop stream keeper
        if self._stream_keeper:
            self._stream_keeper.stop()

        # Cancel light timer
        if self._light_controller:
            self._light_controller.cancel()

        # Close SQLite event database
        if self.event_db:
            self.event_db.close()
