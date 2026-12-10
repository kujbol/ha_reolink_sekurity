"""Real aiohttp HTTP integration tests for Reolink HA Sekurity REST API views.

Mounts all views onto an actual aiohttp.web.Application router to detect route
collisions/shadowing and test full HTTP request/response handling end-to-end.
"""

from __future__ import annotations

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from custom_components.reolink_ha_sekurity.api import (
    ConfigAPIView,
    EventDetailAPIView,
    EventPinAPIView,
    EventsAPIView,
    MediaFileView,
)
from custom_components.reolink_ha_sekurity.coordinator import ReolinkHaSekurityCoordinator
from custom_components.reolink_ha_sekurity.metadata import save_event_metadata


def _build_aiohttp_app(coordinator: ReolinkHaSekurityCoordinator) -> web.Application:
    """Register all API views onto a real aiohttp Application, checking for collisions."""
    app = web.Application()
    views = [
        EventsAPIView(coordinator),
        EventDetailAPIView(coordinator),
        EventPinAPIView(coordinator),
        MediaFileView(coordinator),
        ConfigAPIView(coordinator),
    ]

    registered_routes: set[tuple[str, str]] = set()
    for view in views:
        for method_name in ("get", "post", "put", "delete", "patch"):
            handler = getattr(view, method_name, None)
            if handler is not None:
                route_key = (method_name.upper(), view.url)
                assert route_key not in registered_routes, (
                    f"Duplicate route registered: {route_key}"
                )
                registered_routes.add(route_key)

                async def _dispatch(request, _h=handler):
                    return await _h(request, **request.match_info)

                app.router.add_route(method_name.upper(), view.url, _dispatch)
    return app


@pytest.fixture
def http_coordinator(mock_hass, mock_config_entry, tmp_media_dir):
    mock_config_entry.data["media_path"] = str(tmp_media_dir)
    mock_config_entry.data["cameras"]["driveway"] = {
        "camera_entity": "camera.driveway",
        "camera_name": "driveway",
        "record_sensors": ["binary_sensor.driveway_vehicle"],
        "alarm_sensors": ["binary_sensor.driveway_vehicle"],
        "clip_duration": 30,
        "max_duration": 300,
        "lookback": 5,
        "post_roll": 15,
    }
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.event_db.init_db()
    yield coord
    coord.event_db.close()


@pytest.mark.asyncio
async def test_http_events_filtering_pagination_and_pin_delete(http_coordinator, tmp_media_dir, tmp_path):
    # Populate events across cameras and types
    events = [
        {
            "event_id": "20261208_090000_front_door",
            "camera": "front_door",
            "camera_entity": "camera.front_door",
            "event_type": "motion",
            "started_at": "2026-12-08T09:00:00+00:00",
            "status": "complete",
            "segments": [],
        },
        {
            "event_id": "20261210_100000_front_door",
            "camera": "front_door",
            "camera_entity": "camera.front_door",
            "event_type": "person",
            "started_at": "2026-12-10T10:00:00+00:00",
            "status": "complete",
            "snapshot": "snapshot.jpg",
            "thumbnail": "thumb.jpg",
            "segments": [{"file": "seg1.mp4", "index": 1, "duration": 30}],
        },
        {
            "event_id": "20261210_110000_driveway",
            "camera": "driveway",
            "camera_entity": "camera.driveway",
            "event_type": "vehicle",
            "started_at": "2026-12-10T11:00:00+00:00",
            "status": "complete",
            "segments": [],
        },
    ]
    for ev in events:
        http_coordinator.event_db.upsert_event(ev)

    # Create NAS files for the person event
    ev_dir = tmp_media_dir / "front_door" / "20261210_100000_front_door"
    ev_dir.mkdir(parents=True, exist_ok=True)
    save_event_metadata(str(tmp_media_dir), "front_door", "20261210_100000_front_door", events[1])
    (ev_dir / "seg1.mp4").write_bytes(b"\x00" * 2048)
    (ev_dir / "event.mp4").write_bytes(b"\x00" * 2048)
    (ev_dir / "thumb.jpg").write_bytes(b"\xff\xd8\xff\xe0thumb")

    # Also write go2rtc.yaml with a secret to verify ConfigAPIView does not leak it
    http_coordinator.hass.config.config_dir = str(tmp_path)
    (tmp_path / "go2rtc.yaml").write_text("streams:\n  cam: rtsp://user:pw@10.0.0.1/stream\n")

    app = _build_aiohttp_app(http_coordinator)
    async with TestClient(TestServer(app)) as client:
        # 1. Default security filter excludes motion
        resp = await client.get("/api/reolink_ha_sekurity/events?filter=security&limit=1&offset=0")
        assert resp.status == 200
        data = await resp.json()
        assert data["total"] == 2
        assert len(data["events"]) == 1
        assert data["events"][0]["event_id"] == "20261210_110000_driveway"
        assert "front_door" in data["camera_entities"]

        # 2. Multi-type + date filter
        resp = await client.get(
            "/api/reolink_ha_sekurity/events?filter=all&types=person,motion&date_from=2026-12-10&date_to=2026-12-10"
        )
        assert resp.status == 200
        data = await resp.json()
        assert data["total"] == 1
        assert data["events"][0]["event_id"] == "20261210_100000_front_door"
        assert "thumb.jpg?signed=true" in data["events"][0]["thumbnail_url"]

        # 3. Event detail GET on same route as DELETE
        resp = await client.get("/api/reolink_ha_sekurity/event/20261210_100000_front_door")
        assert resp.status == 200
        detail = await resp.json()
        assert detail["media_missing"] is False
        assert len(detail["segments"]) == 1
        assert "event.mp4?signed=true" in detail["stream_url"]

        # 4. Media serving with Cache-Control + path traversal block
        resp = await client.get("/api/reolink_ha_sekurity/media/front_door/20261210_100000_front_door/thumb.jpg")
        assert resp.status == 200
        assert resp.headers["Cache-Control"] == "private, max-age=86400, immutable"

        resp = await client.get("/api/reolink_ha_sekurity/media/front_door/..%2Fetc/passwd")
        assert resp.status == 400

        # 5. Pin event + filter=pinned
        resp = await client.post("/api/reolink_ha_sekurity/event/20261210_100000_front_door/pin", json={})
        assert resp.status == 200
        assert (await resp.json())["pinned"] is True

        resp = await client.get("/api/reolink_ha_sekurity/events?filter=pinned")
        assert resp.status == 200
        assert (await resp.json())["total"] == 1

        # 6. Missing NAS files on pruned event -> graceful media_missing=True
        resp = await client.get("/api/reolink_ha_sekurity/event/20261210_110000_driveway")
        assert resp.status == 200
        assert (await resp.json())["media_missing"] is True

        # 7. DELETE on the same /event/{event_id} route removes DB + NAS directory
        resp = await client.delete("/api/reolink_ha_sekurity/event/20261210_100000_front_door")
        assert resp.status == 200
        assert (await resp.json())["deleted"] is True
        assert not ev_dir.exists()

        # Subsequent GET returns 404
        resp = await client.get("/api/reolink_ha_sekurity/event/20261210_100000_front_door")
        assert resp.status == 404

        # 8. Config endpoint hides go2rtc_content
        resp = await client.get("/api/reolink_ha_sekurity/config")
        assert resp.status == 200
        cfg = await resp.json()
        assert cfg["go2rtc_exists"] is True
        assert "go2rtc_content" not in cfg
