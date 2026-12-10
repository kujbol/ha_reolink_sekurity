"""REST API endpoints for Reolink HA Sekurity frontend card."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path

if TYPE_CHECKING:
    from .coordinator import ReolinkHaSekurityCoordinator

from .concat import merge_event_segments
from .const import CONF_CAMERA_ENTITY
from .sd_recovery import download_segment_from_sd
from .metadata import (
    load_all_events,
    load_event_metadata,
)
from .storage import (
    get_event_dir,
    get_media_base_path,
)

_LOGGER = logging.getLogger(__name__)
_MERGE_LOCKS: dict[str, asyncio.Lock] = {}


def _get_merge_lock(event_id: str) -> asyncio.Lock:
    lock = _MERGE_LOCKS.get(event_id)
    if lock is None:
        lock = asyncio.Lock()
        _MERGE_LOCKS[event_id] = lock
    return lock


def _sign_media_url(hass, camera_name: str, event_id: str, filename: str | None) -> str | None:
    if not filename:
        return None
    raw = f"/api/reolink_ha_sekurity/media/{camera_name}/{event_id}/{filename}"
    try:
        return async_sign_path(hass, raw, timedelta(hours=1))
    except Exception:
        return raw


class EventsAPIView(HomeAssistantView):
    """API endpoint to list events for the frontend card."""

    url = "/api/reolink_ha_sekurity/events"
    name = "api:reolink_ha_sekurity:events"
    requires_auth = True

    def __init__(self, coordinator: ReolinkHaSekurityCoordinator):
        self._coordinator = coordinator

    async def get(self, request):
        """Handle GET request — return events list."""
        try:
            params = request.query
            camera = params.get("camera", None)
            limit = max(1, min(int(params.get("limit", 25)), 200))
            offset = max(0, int(params.get("offset", 0)))
            filter_type = params.get("filter", "security")
            types_raw = params.get("types", "")
            event_types = [t.strip() for t in types_raw.split(",") if t.strip()] or None
            date_from = params.get("date_from") or None
            date_to = params.get("date_to") or None

            if camera and camera != "all":
                camera_names = [camera]
            else:
                camera_names = list(self._coordinator.cameras.keys())

            event_db = getattr(self._coordinator, "event_db", None)
            if event_db is not None:
                exclude_types = ["motion"] if (filter_type == "security" and not event_types) else None
                pinned_only = filter_type == "pinned"
                events, total = await self._coordinator.hass.async_add_executor_job(
                    event_db.get_events,
                    camera,
                    event_types,
                    exclude_types,
                    date_from,
                    date_to,
                    pinned_only,
                    limit,
                    offset,
                )
            else:
                all_events = await self._coordinator.hass.async_add_executor_job(
                    load_all_events,
                    self._coordinator.media_path,
                    camera_names,
                )
                if filter_type == "security" and not event_types:
                    all_events = [
                        e for e in all_events
                        if isinstance(e, dict) and e.get("event_type") != "motion"
                    ]
                elif filter_type == "pinned":
                    all_events = [
                        e for e in all_events
                        if isinstance(e, dict) and e.get("pinned")
                    ]
                if event_types:
                    all_events = [
                        e for e in all_events
                        if isinstance(e, dict) and e.get("event_type") in event_types
                    ]
                if date_from:
                    all_events = [
                        e for e in all_events
                        if isinstance(e, dict) and e.get("started_at", "") >= date_from
                    ]
                if date_to:
                    bound = f"{date_to}T23:59:59.999999+99:99" if len(date_to) == 10 else date_to
                    all_events = [
                        e for e in all_events
                        if isinstance(e, dict) and e.get("started_at", "") <= bound
                    ]
                total = len(all_events)
                events = all_events[offset : offset + limit]

            # Sign URLs ONLY for the returned page slice
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                cam = ev.get("camera", "")
                eid = ev.get("event_id", "")
                ev["snapshot_url"] = _sign_media_url(
                    self._coordinator.hass, cam, eid, ev.get("snapshot")
                )
                thumb_file = ev.get("thumbnail") or ev.get("snapshot")
                ev["thumbnail_url"] = _sign_media_url(
                    self._coordinator.hass, cam, eid, thumb_file
                )

            active = {}
            for name, rec in getattr(self._coordinator, "active_events", {}).items():
                try:
                    event_type = rec.event_data.get("event_type") if hasattr(rec, "event_data") else ""
                    started_at = rec.started_at.isoformat() if hasattr(rec, "started_at") and rec.started_at else ""
                    active[name] = {
                        "event_id": getattr(rec, "event_id", ""),
                        "event_type": event_type,
                        "started_at": started_at,
                    }
                except Exception as e:
                    _LOGGER.warning("[SEKURITY] Error formatting active event info for %s: %s", name, e)

            camera_entities = {
                cam_name: cam_cfg.get(CONF_CAMERA_ENTITY, "")
                for cam_name, cam_cfg in self._coordinator.cameras.items()
            }

            return web.json_response(
                {
                    "events": events,
                    "total": total,
                    "active_events": active,
                    "cameras": list(self._coordinator.cameras.keys()),
                    "camera_entities": camera_entities,
                }
            )
        except Exception as exc:
            _LOGGER.exception("[SEKURITY] Error in EventsAPIView: %s", exc)
            return web.json_response({"error": f"Internal server error: {exc}"}, status=500)


class EventDetailAPIView(HomeAssistantView):
    """API endpoint to get event detail including segment file paths."""

    url = "/api/reolink_ha_sekurity/event/{event_id}"
    name = "api:reolink_ha_sekurity:event_detail"
    requires_auth = True

    def __init__(self, coordinator: ReolinkHaSekurityCoordinator):
        self._coordinator = coordinator

    async def get(self, request, event_id: str):
        """Handle GET request — return event metadata with media URLs."""
        try:
            camera_name = None
            parts = event_id.split("_")
            if len(parts) >= 3:
                camera_name = "_".join(parts[2:])

            if camera_name is None:
                return web.json_response({"error": "Invalid event ID"}, status=400)

            metadata = await self._coordinator.hass.async_add_executor_job(
                load_event_metadata,
                self._coordinator.media_path,
                camera_name,
                event_id,
            )

            event_db = getattr(self._coordinator, "event_db", None)
            if metadata is None:
                if event_db is not None:
                    db_row = await self._coordinator.hass.async_add_executor_job(
                        event_db.get_event, event_id
                    )
                    if db_row is not None:
                        await self._coordinator.hass.async_add_executor_job(
                            event_db.mark_media_missing, event_id, True
                        )
                        db_row["media_missing"] = True
                        return web.json_response(
                            {
                                "metadata": db_row,
                                "stream_url": None,
                                "segments": [],
                                "snapshot_url": None,
                                "is_active": False,
                                "media_missing": True,
                                "camera_entity": db_row.get("camera_entity", ""),
                            }
                        )
                return web.json_response({"error": "Event not found"}, status=404)

            if event_db is not None:
                db_row = await self._coordinator.hass.async_add_executor_job(
                    event_db.get_event, event_id
                )
                if db_row is not None:
                    metadata["pinned"] = db_row.get("pinned", False)
                    if db_row.get("media_missing"):
                        await self._coordinator.hass.async_add_executor_job(
                            event_db.mark_media_missing, event_id, False
                        )

            base_media_url = f"/api/reolink_ha_sekurity/media/{camera_name}/{event_id}"
            event_dir = get_event_dir(self._coordinator.media_path, camera_name, event_id)
            camera_entity = metadata.get("camera_entity", "")

            # Check segment files in executor to avoid blocking the event loop
            raw_segments = [
                ({"file": seg, "duration": 30, "index": 1} if isinstance(seg, str) else seg)
                for seg in (metadata.get("segments", []) or [])
            ]
            raw_segments = [s for s in raw_segments if isinstance(s, dict) and "file" in s]

            def _check_segments_exist() -> list[tuple[dict, bool]]:
                results = []
                for seg in raw_segments:
                    seg_path = event_dir / seg["file"]
                    ok = False
                    try:
                        ok = seg_path.exists() and seg_path.stat().st_size > 1024
                    except Exception as exc:
                        _LOGGER.warning("[SEKURITY] Exception checking file %s: %s", seg_path, exc)
                    results.append((seg, ok))
                return results

            checked = await self._coordinator.hass.async_add_executor_job(_check_segments_exist)

            valid_segments = []
            for seg, exists in checked:
                if not exists:
                    if camera_entity:
                        seg_path = event_dir / seg["file"]
                        start_iso = metadata.get("started_at")
                        try:
                            start_dt = datetime.fromisoformat(start_iso) if start_iso else datetime.now(timezone.utc)
                        except Exception:
                            start_dt = datetime.now(timezone.utc)
                        idx = seg.get("index", 1) - 1
                        dur = seg.get("duration", 30)
                        seg_start = start_dt + timedelta(seconds=idx * dur)
                        seg_end = seg_start + timedelta(seconds=dur)
                        try:
                            ok = await download_segment_from_sd(
                                self._coordinator.hass,
                                camera_entity,
                                seg_path,
                                seg_start,
                                seg_end,
                            )
                            if ok:
                                valid_segments.append(seg)
                        except Exception as exc:
                            _LOGGER.error("[SEKURITY] Error recovering segment from SD: %s", exc)
                else:
                    valid_segments.append(seg)

            segments_with_urls = []
            for seg in valid_segments:
                seg_file = seg.get("file")
                if not seg_file:
                    continue
                segments_with_urls.append(
                    {
                        **seg,
                        "url": _sign_media_url(self._coordinator.hass, camera_name, event_id, seg_file),
                    }
                )

            snapshot_url = _sign_media_url(
                self._coordinator.hass, camera_name, event_id, metadata.get("snapshot")
            )

            is_active = camera_name in getattr(self._coordinator, "active_events", {})

            # Check if single stream event.mp4 exists or can be merged (with per-event lock)
            stream_url = None
            if not is_active and metadata.get("segments"):
                try:
                    async with _get_merge_lock(event_id):
                        event_mp4_file = await self._coordinator.hass.async_add_executor_job(
                            merge_event_segments, event_dir, metadata
                        )
                    if event_mp4_file:
                        stream_url = _sign_media_url(
                            self._coordinator.hass, camera_name, event_id, event_mp4_file
                        )
                except Exception as exc:
                    _LOGGER.error("[SEKURITY] Failed merging segments for %s: %s", event_id, exc)

            return web.json_response(
                {
                    "metadata": metadata,
                    "stream_url": stream_url,
                    "segments": segments_with_urls,
                    "snapshot_url": snapshot_url,
                    "is_active": is_active,
                    "media_missing": False,
                    "camera_entity": camera_entity,
                }
            )
        except Exception as exc:
            _LOGGER.exception("[SEKURITY] Error in EventDetailAPIView for %s: %s", event_id, exc)
            return web.json_response({"error": f"Internal server error: {exc}"}, status=500)

    async def delete(self, request, event_id: str):
        """Delete an event from SQLite and remove its NAS directory if present."""
        try:
            parts = event_id.split("_")
            if len(parts) < 3:
                return web.json_response({"error": "Invalid event ID"}, status=400)
            camera_name = "_".join(parts[2:])

            if ".." in event_id or "/" in event_id or "\\" in event_id:
                return web.json_response({"error": "Invalid event ID"}, status=400)

            event_db = getattr(self._coordinator, "event_db", None)
            deleted_db = False
            if event_db is not None:
                deleted_db = await self._coordinator.hass.async_add_executor_job(
                    event_db.delete_event, event_id
                )

            event_dir = get_event_dir(self._coordinator.media_path, camera_name, event_id)

            def _remove_dir() -> bool:
                if event_dir.exists():
                    shutil.rmtree(event_dir, ignore_errors=True)
                    return True
                return False

            deleted_dir = await self._coordinator.hass.async_add_executor_job(_remove_dir)

            if not deleted_db and not deleted_dir:
                return web.json_response({"error": "Event not found"}, status=404)

            if hasattr(self._coordinator, "fire_event_updated"):
                self._coordinator.fire_event_updated(event_id, "deleted", camera_name)

            return web.json_response({"deleted": True, "event_id": event_id})
        except Exception as exc:
            _LOGGER.exception("[SEKURITY] Error deleting event %s: %s", event_id, exc)
            return web.json_response({"error": f"Internal server error: {exc}"}, status=500)


class EventPinAPIView(HomeAssistantView):
    """API endpoint to pin or unpin an event."""

    url = "/api/reolink_ha_sekurity/event/{event_id}/pin"
    name = "api:reolink_ha_sekurity:event_pin"
    requires_auth = True

    def __init__(self, coordinator: ReolinkHaSekurityCoordinator):
        self._coordinator = coordinator

    async def post(self, request, event_id: str):
        """Toggle or set pinned status for an event."""
        try:
            event_db = getattr(self._coordinator, "event_db", None)
            if event_db is None:
                return web.json_response({"error": "Database unavailable"}, status=503)

            body = {}
            try:
                body = await request.json()
            except Exception:
                body = {}

            existing = await self._coordinator.hass.async_add_executor_job(
                event_db.get_event, event_id
            )
            if existing is None:
                return web.json_response({"error": "Event not found"}, status=404)

            if "pinned" in body:
                new_pinned = bool(body["pinned"])
            else:
                new_pinned = not bool(existing.get("pinned", False))

            await self._coordinator.hass.async_add_executor_job(
                event_db.set_pinned, event_id, new_pinned
            )
            if hasattr(self._coordinator, "fire_event_updated"):
                self._coordinator.fire_event_updated(
                    event_id, "pinned" if new_pinned else "unpinned", existing.get("camera", "")
                )

            return web.json_response({"event_id": event_id, "pinned": new_pinned})
        except Exception as exc:
            _LOGGER.exception("[SEKURITY] Error in EventPinAPIView for %s: %s", event_id, exc)
            return web.json_response({"error": f"Internal server error: {exc}"}, status=500)


class MediaFileView(HomeAssistantView):
    """Serve media files (segments, snapshots) with HA authentication."""

    url = "/api/reolink_ha_sekurity/media/{camera_name}/{event_id}/{filename}"
    name = "api:reolink_ha_sekurity:media"
    requires_auth = True

    def __init__(self, coordinator: ReolinkHaSekurityCoordinator):
        self._coordinator = coordinator

    async def get(self, request, camera_name: str, event_id: str, filename: str):
        """Serve a media file."""
        try:
            for part in (camera_name, event_id, filename):
                if ".." in part or "/" in part or "\\" in part:
                    return web.Response(status=400, text="Invalid path")

            media_base = get_media_base_path(self._coordinator.media_path)
            file_path = media_base / camera_name / event_id / filename

            if not file_path.exists():
                return web.Response(status=404, text="File not found")

            content_type, _ = mimetypes.guess_type(str(file_path))
            if content_type is None:
                content_type = "application/octet-stream"

            headers = {"Content-Type": content_type}
            if filename.endswith((".jpg", ".jpeg", ".mp4")):
                headers["Cache-Control"] = "private, max-age=86400, immutable"

            return web.FileResponse(
                file_path,
                headers=headers,
            )
        except Exception as exc:
            _LOGGER.exception("[SEKURITY] Error serving media file %s/%s/%s: %s", camera_name, event_id, filename, exc)
            return web.Response(status=500, text="Internal server error")


class ConfigAPIView(HomeAssistantView):
    """API endpoint to get coordinator config (for debugging)."""

    url = "/api/reolink_ha_sekurity/config"
    name = "api:reolink_ha_sekurity:config"
    requires_auth = True

    def __init__(self, coordinator: ReolinkHaSekurityCoordinator):
        self._coordinator = coordinator

    async def get(self, request):
        try:
            config_dir = Path(self._coordinator.hass.config.config_dir)
            go2rtc_path = config_dir / "go2rtc.yaml"

            return web.json_response({
                "dashboard_path": self._coordinator.dashboard_path,
                "notify_targets": self._coordinator.notify_targets,
                "error_notify_targets": self._coordinator.error_notify_targets,
                "media_path": self._coordinator.media_path,
                "cameras": list(self._coordinator.cameras.keys()),
                "config_raw": dict(self._coordinator.config),
                "go2rtc_exists": go2rtc_path.exists(),
            })
        except Exception as exc:
            _LOGGER.exception("[SEKURITY] Error in ConfigAPIView: %s", exc)
            return web.json_response({"error": f"Internal server error: {exc}"}, status=500)
