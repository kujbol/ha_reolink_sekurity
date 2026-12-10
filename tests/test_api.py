"""Unit tests for REST API endpoints in api.py."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from custom_components.reolink_ha_sekurity.api import (
    ConfigAPIView,
    EventDetailAPIView,
    EventPinAPIView,
    EventsAPIView,
    MediaFileView,
)
from custom_components.reolink_ha_sekurity.coordinator import ReolinkHaSekurityCoordinator


@pytest.fixture
def mock_coordinator(mock_hass, mock_config_entry, tmp_media_dir):
    mock_config_entry.data["media_path"] = str(tmp_media_dir)
    coord = ReolinkHaSekurityCoordinator(mock_hass, mock_config_entry)
    coord.event_db.init_db()
    yield coord
    coord.event_db.close()


@pytest.mark.asyncio
async def test_events_api_view_slices_before_signing(mock_coordinator):
    for i in range(10):
        mock_coordinator.event_db.upsert_event(
            {
                "event_id": f"20261210_10000{i}_front_door",
                "camera": "front_door",
                "event_type": "person",
                "started_at": f"2026-12-10T10:00:0{i}+00:00",
                "status": "complete",
                "snapshot": "snapshot.jpg",
                "thumbnail": "thumb.jpg",
                "segments": [],
            }
        )

    view = EventsAPIView(mock_coordinator)
    request = MagicMock()
    request.query = {"camera": "all", "limit": "3", "offset": "0", "filter": "security"}

    with patch("custom_components.reolink_ha_sekurity.api.async_sign_path", side_effect=lambda h, p, e: f"{p}?signed=1") as mock_sign:
        resp = await view.get(request)
        assert resp.status == 200
        body = json.loads(resp.text)
        assert len(body["events"]) == 3
        assert body["total"] == 10
        assert body["camera_entities"] == {"front_door": "camera.front_door"}
        # 2 URLs signed per returned event (snapshot + thumbnail) => 6 calls, not 20
        assert mock_sign.call_count == 6


@pytest.mark.asyncio
async def test_event_pin_and_delete_api_views(mock_coordinator, tmp_media_dir):
    event_id = "20261210_120000_front_door"
    mock_coordinator.event_db.upsert_event(
        {
            "event_id": event_id,
            "camera": "front_door",
            "event_type": "person",
            "started_at": "2026-12-10T12:00:00+00:00",
            "status": "complete",
            "segments": [],
        }
    )

    # Create NAS directory for the event
    event_dir = tmp_media_dir / "front_door" / event_id
    event_dir.mkdir(parents=True, exist_ok=True)
    (event_dir / "metadata.json").write_text("{}")

    pin_view = EventPinAPIView(mock_coordinator)
    pin_req = MagicMock()
    pin_req.json = AsyncMock(return_value={})
    resp = await pin_view.post(pin_req, event_id=event_id)
    assert resp.status == 200
    assert json.loads(resp.text)["pinned"] is True

    del_view = EventDetailAPIView(mock_coordinator)
    del_req = MagicMock()
    resp = await del_view.delete(del_req, event_id=event_id)
    assert resp.status == 200
    assert json.loads(resp.text)["deleted"] is True
    assert not event_dir.exists()
    assert mock_coordinator.event_db.get_event(event_id) is None


@pytest.mark.asyncio
async def test_event_detail_api_view_invalid_id(mock_coordinator):
    view = EventDetailAPIView(mock_coordinator)
    request = MagicMock()
    resp = await view.get(request, event_id="invalid")
    assert resp.status == 400


@pytest.mark.asyncio
async def test_event_detail_api_view_media_missing(mock_coordinator):
    event_id = "20261201_090000_front_door"
    mock_coordinator.event_db.upsert_event(
        {
            "event_id": event_id,
            "camera": "front_door",
            "camera_entity": "camera.front_door",
            "event_type": "person",
            "started_at": "2026-12-01T09:00:00+00:00",
            "status": "complete",
            "segments": [],
        }
    )

    view = EventDetailAPIView(mock_coordinator)
    request = MagicMock()
    resp = await view.get(request, event_id=event_id)
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["media_missing"] is True
    assert body["segments"] == []
    assert mock_coordinator.event_db.get_event(event_id)["media_missing"] is True


@pytest.mark.asyncio
async def test_media_file_view_path_traversal_and_cache_header(mock_coordinator, tmp_media_dir):
    view = MediaFileView(mock_coordinator)
    request = MagicMock()
    resp = await view.get(request, camera_name="front_door", event_id="../etc", filename="passwd")
    assert resp.status == 400

    # Valid jpg file gets Cache-Control header
    event_dir = tmp_media_dir / "front_door" / "20261210_120000_front_door"
    event_dir.mkdir(parents=True, exist_ok=True)
    thumb = event_dir / "thumb.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0test")

    with patch("custom_components.reolink_ha_sekurity.api.get_media_base_path", return_value=tmp_media_dir):
        resp_ok = await view.get(
            request,
            camera_name="front_door",
            event_id="20261210_120000_front_door",
            filename="thumb.jpg",
        )
        assert resp_ok.headers["Cache-Control"] == "private, max-age=86400, immutable"


@pytest.mark.asyncio
async def test_config_api_view_redacts_go2rtc_content(mock_coordinator, tmp_path):
    go2rtc = tmp_path / "go2rtc.yaml"
    go2rtc.write_text("streams:\n  cam: rtsp://admin:secret@192.168.1.50/h264\n")
    mock_coordinator.hass.config.config_dir = str(tmp_path)

    view = ConfigAPIView(mock_coordinator)
    request = MagicMock()
    resp = await view.get(request)
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["go2rtc_exists"] is True
    assert "go2rtc_content" not in body
