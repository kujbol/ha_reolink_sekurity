"""Tests for Reolink MicroSD card segment recovery."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from custom_components.reolink_ha_sekurity.sd_recovery import (
    _select_best_vod,
    _to_naive_local,
    download_segment_from_sd,
    get_reolink_host_api,
)


def test_get_reolink_host_api_none(mock_hass):
    api = get_reolink_host_api(mock_hass, "camera.unknown")
    assert api is None


def test_select_best_vod_by_overlap():
    t0 = datetime(2026, 12, 10, 12, 0, 0)
    vod1 = MagicMock(file="early.mp4", start_time=t0 - timedelta(minutes=5), end_time=t0 - timedelta(minutes=4))
    vod2 = MagicMock(file="match.mp4", start_time=t0, end_time=t0 + timedelta(seconds=30))
    best = _select_best_vod([vod1, vod2], t0, t0 + timedelta(seconds=30))
    assert best.file == "match.mp4"


@pytest.mark.asyncio
async def test_download_segment_from_sd(mock_hass, tmp_path):
    target = tmp_path / "seg001.mp4"
    start = datetime.now(timezone.utc)
    end = start + timedelta(seconds=30)

    with patch("custom_components.reolink_ha_sekurity.sd_recovery.get_reolink_host_api") as mock_get_api:
        mock_host = MagicMock()
        mock_host.get_vods = AsyncMock(return_value=["clip1.mp4"])
        mock_host.download_vod = AsyncMock(side_effect=lambda name, dest: Path(dest).write_bytes(b"X" * 2000))
        mock_get_api.return_value = mock_host

        ok = await download_segment_from_sd(mock_hass, "camera.front_door", target, start, end)
        assert ok is True
        assert target.exists()
        assert target.stat().st_size > 1024
        # Ensure naive local datetimes were passed to reolink_aio
        call_start, call_end = mock_host.get_vods.call_args[0]
        assert call_start.tzinfo is None
        assert call_end.tzinfo is None
        assert _to_naive_local(start).tzinfo is None
