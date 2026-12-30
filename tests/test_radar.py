"""Radar tests on fake composite files, on DMI's real grid (1984 x 1728, 500 m)."""

from __future__ import annotations

import io
import json
import math
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import h5py
import numpy as np
import pytest

from pydmi import (
    DMIConnectionError,
    DMIError,
    DMIInvalidLocationError,
    DMIRateLimitError,
    const as c,
)
from pydmi.radar import NODATA, DMIRadar, RadarGrid, RainMotion, _Stereographic, read_odim
from pydmi.radar_async import DMIRadarAsync

HOME = (55.7357, 12.1516)
PROJ = "+proj=stere +ellps=WGS84 +lat_0=56 +lon_0=10.5666 +lat_ts=56"
SHAPE = (1728, 1984)
UL = (60.0, 3.0)


def grid() -> RadarGrid:
    x, y = _Stereographic(PROJ).xy(*UL)
    return RadarGrid(PROJ, float(x), float(y), 500.0, SHAPE)


def empty() -> np.ndarray:
    return np.zeros(SHAPE, dtype=np.uint8)


def rain(raw: np.ndarray, east_km: float, north_km: float, size_km: float = 8, dbz: float = 30):
    """Add a square of rain, placed relative to HOME (along the grid)."""
    col, row = (float(v) for v in grid().to_pixels(*HOME))
    cc, rr, half = col + east_km * 2, row - north_km * 2, size_km
    raw[round(rr - half) : round(rr + half), round(cc - half) : round(cc + half)] = (dbz + 32) * 2
    return raw


def odim(raw: np.ndarray) -> bytes:
    """Same layout as DMI's files: scaling in the root `what`."""
    buf = io.BytesIO()
    with h5py.File(buf, "w") as f:
        f.create_group("what").attrs.update(
            {"gain": 0.5, "offset": -32.0, "nodata": 255.0, "undetect": 0.0}
        )
        f.create_group("where").attrs.update(
            {
                "projdef": np.bytes_(PROJ),
                "xscale": 500.0,
                "yscale": 500.0,
                "UL_lat": UL[0],
                "UL_lon": UL[1],
            }
        )
        node = f.create_group("dataset1/data1")
        node.attrs["quantity"] = np.bytes_("DBZH")
        node.create_dataset("data", data=raw, compression="gzip", chunks=(256, 256))
    return buf.getvalue()


class FakeRadar:
    """DMI's radar API with one file per 10 minutes."""

    def __init__(self) -> None:
        now = datetime.now(timezone.utc)
        self.newest = now.replace(second=0, microsecond=0) - timedelta(minutes=8)
        self.files: dict[datetime, bytes] = {}
        self.downloads: list[datetime] = []
        self.listings: list[dict] = []
        self.fail_after: int | None = None  # 429 after this many downloads

    def series(self, draw, count: int) -> None:
        """draw(raw, minutes before the newest frame)."""
        for i in range(count):
            self.files[self.newest - timedelta(minutes=10 * i)] = odim(draw(empty(), 10 * i))


@pytest.fixture
def fake():
    state = FakeRadar()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            status = 200
            if url.path.endswith("/items"):
                q = parse_qs(url.query)
                state.listings.append(q)
                since = datetime.fromisoformat(q["datetime"][0].split("/")[0])
                body = json.dumps(
                    {
                        "features": [
                            {
                                "id": f"{t:%Y%m%d%H%M}",
                                "properties": {"datetime": f"{t:%Y-%m-%dT%H:%M:%SZ}"},
                                "asset": {
                                    "data": {"href": f"{state.url}/file/{t:%Y%m%d%H%M}"}
                                },
                            }
                            for t in state.files
                            if t >= since
                        ]
                    }
                ).encode()
            elif state.fail_after is not None and len(state.downloads) >= state.fail_after:
                status, body = 429, b"busy"
            else:
                t = datetime.strptime(url.path[-12:], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
                state.downloads.append(t)
                body = state.files[t]
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def no_spacing(monkeypatch):
    monkeypatch.setattr(c, "RADAR_REQUEST_SPACING_S", 0.0)


def client(fake, **kwargs) -> DMIRadar:
    return DMIRadar(*HOME, base_url=fake.url, **kwargs)


def moving(speed_kmh: float, start_km: float):
    """Rain `start_km` west in the newest frame, moving east; plus rain far away."""

    def draw(raw, ago):
        east = -start_km - speed_kmh * ago / 60
        rain(raw, east, 0)
        return rain(raw, east + 20, 60, size_km=12)

    return draw


def test_projection_matches_proj():
    # Reference values from pyproj 3.7 for DMI's projection.
    x, y = _Stereographic(PROJ).xy(56.0, 10.5666)
    assert abs(x) < 1e-6 and abs(y) < 1e-6
    x, y = _Stereographic(PROJ).xy(57.0, 10.5666)
    assert x == pytest.approx(0, abs=1e-6)
    assert y == pytest.approx(111_350, abs=50)  # one degree of latitude at 56.5 N


def test_grid_directions():
    g = grid()
    c0, r0 = g.to_pixels(*HOME)
    c1, r1 = g.to_pixels(HOME[0], HOME[1] + 0.1)
    assert c1 > c0  # east = higher column
    assert g.to_pixels(HOME[0] + 0.1, HOME[1])[1] < r0  # north = lower row
    # 0.1 deg of longitude at 55.7 N is 6.28 km = 12.6 pixels
    assert math.hypot(c1 - c0, r1 - r0) == pytest.approx(12.55, abs=0.1)
    # East of the central meridian, true north leans to the left in the grid.
    assert g.north_deg(*HOME) == pytest.approx(-1.3, abs=0.1)


def test_odim_scaling_from_root():
    raw, what, where = read_odim(odim(rain(empty(), 0, 0, dbz=30)))
    assert raw.shape == SHAPE and raw.max() == 124
    assert what["gain"] == 0.5 and what["offset"] == -32 and what["quantity"] == "DBZH"
    assert where["projdef"] == PROJ


def test_dry(fake):
    fake.series(lambda raw, ago: raw, 2)
    radar = client(fake).get_radar()
    assert radar.rain_rate_mmh == 0.0
    assert radar.nearest_rain_km is None and radar.motion is None
    assert radar.rain_expected_at is None and radar.rain_expected_in_min() is None
    assert radar.forecast_frames() == []
    assert radar.time == fake.newest
    json.dumps(radar.to_dict())


def test_raining_here(fake):
    fake.series(lambda raw, ago: rain(raw, 0, 0, size_km=20, dbz=23), 2)
    radar = client(fake).get_radar()
    assert radar.rain_rate_mmh == pytest.approx(1.0, abs=0.02)  # 23 dBZ = 1 mm/h
    assert radar.nearest_rain_km == 0.0 and radar.nearest_rain_bearing_deg is None
    assert radar.rain_expected_in_min() == 0


def test_approaching_rain(fake):
    fake.series(moving(speed_kmh=60, start_km=38), 2)  # east edge is 34 km away
    radar = client(fake).get_radar()
    assert radar.rain_rate_mmh == 0.0
    assert radar.nearest_rain_km == pytest.approx(34, abs=1)
    assert radar.nearest_rain_bearing_deg == pytest.approx(271, abs=2)
    assert radar.motion.speed_kmh == pytest.approx(60, abs=2)
    assert radar.motion.from_deg == pytest.approx(271, abs=2)
    assert radar.motion.quality > 0.8
    assert (radar.rain_expected_at - radar.time).total_seconds() / 60 == 35
    # The scan is 8-9 minutes old, so the rain is that much closer now.
    assert radar.rain_expected_in_min() == pytest.approx(27, abs=1)


def test_passing_rain_gives_no_arrival(fake):
    fake.series(lambda raw, ago: rain(raw, -40 - ago, 40, size_km=15), 2)
    radar = client(fake).get_radar()
    assert radar.motion.speed_kmh == pytest.approx(60, abs=2)
    assert radar.nearest_rain_km > 30
    assert radar.rain_expected_at is None


def test_forecast_frames_move_the_rain(fake):
    fake.series(moving(speed_kmh=60, start_km=38), 2)
    radar = client(fake).get_radar()
    frames = radar.forecast_frames()
    steps = [(f.time - radar.time).total_seconds() / 60 for f in frames]
    assert steps == [10, 20, 30, 40, 50, 60]
    assert all(f.forecast for f in frames)
    col, row = (int(v) for v in radar.grid.to_pixels(*HOME))
    assert radar.frames[-1].raw[row, col] == 0
    assert frames[3].raw[row, col] > 0  # +40 min: arrived


def test_forecast_brings_in_rain_from_outside_the_map(fake):
    """Seen on 29 Dec 2026: at 79 km/h the west of a 150 km map turned dry."""
    fake.series(lambda raw, ago: rain(raw, -200 - ago * 80 / 60, 0, size_km=40), 2)
    radar = client(fake).get_radar()
    assert radar.motion is None  # too far away to judge the motion by
    radar.motion = RainMotion(80.0, 270, 0.9, vx=80 / 60 * 2, vy=0.0)
    col, row = (int(v) for v in radar.grid.to_pixels(*HOME))
    assert radar.forecast_frames()[-1].raw[row, col - 2 * 130] > 0


def test_no_coverage_at_location(fake):
    def draw(raw, ago):
        raw[:] = NODATA
        return raw

    fake.series(draw, 2)
    radar = client(fake).get_radar()
    assert radar.rain_rate_mmh is None and radar.nearest_rain_km is None


def test_crop_at_the_edge_of_the_composite(fake):
    fake.series(lambda raw, ago: raw, 2)
    radar = DMIRadar(57.0, 3.5, base_url=fake.url).get_radar()
    assert radar.frames[-1].raw.shape == (1200, 1200)
    assert (radar.frames[-1].raw[:, :100] == NODATA).all()


def test_backfill_a_few_files_at_a_time(fake):
    fake.series(lambda raw, ago: raw, 20)
    dmi = client(fake)
    dmi.get_radar()
    assert len(fake.downloads) == 2  # the first update is quick
    dmi.get_radar()
    assert len(fake.downloads) == 2 and len(fake.listings) == 1  # cached
    counts = []
    for _ in range(5):
        radar = dmi.get_radar(force=True)
        counts.append(len(fake.downloads))
    assert counts[:2] == [8, 14]
    assert counts[-1] == counts[-2] == len(set(fake.downloads))  # nothing fetched twice
    assert len(radar.frames) == 7  # the last hour
    assert radar.frames[-1].time == fake.newest
    assert radar.frames == sorted(radar.frames, key=lambda f: f.time)


def test_longer_history(fake):
    fake.series(lambda raw, ago: raw, 45)
    dmi = client(fake, history=timedelta(hours=6))
    dmi.get_radar()
    for _ in range(9):
        radar = dmi.get_radar(force=True)
    assert len(radar.frames) == 37
    assert radar.frames[-1].time - radar.frames[0].time == timedelta(hours=6)
    assert len(fake.downloads) == len(set(fake.downloads))  # nothing fetched twice
    with pytest.raises(ValueError):
        client(fake, history=timedelta(hours=7))


def test_fixed_echo_is_ignored_but_rain_is_not(fake):
    def draw(raw, ago):
        rain(raw, 5, 5, size_km=1.5, dbz=40)  # never moves
        return rain(raw, -60 - ago, 0, size_km=10)

    fake.series(draw, 20)
    dmi = client(fake)
    assert dmi.get_radar().nearest_rain_km < 10  # not enough history yet
    for _ in range(5):
        radar = dmi.get_radar(force=True)
    assert radar.clutter.sum() == 9
    assert radar.nearest_rain_km == pytest.approx(55, abs=1)
    assert radar.motion.speed_kmh == pytest.approx(60, abs=2)


def test_busy_halfway_keeps_what_was_fetched(fake):
    fake.series(lambda raw, ago: raw, 2)
    fake.fail_after = 1
    dmi = client(fake)
    radar = dmi.get_radar()
    assert len(radar.frames) == 1 and radar.rain_rate_mmh == 0.0
    # Backing off: the cache is used and DMI is not contacted.
    assert dmi.get_radar(force=True) is radar
    assert len(fake.listings) == 1


def test_busy_at_once(fake):
    fake.series(lambda raw, ago: raw, 2)
    fake.fail_after = 0
    with pytest.raises(DMIRateLimitError):
        client(fake).get_radar()


def test_damaged_file_is_skipped(fake):
    fake.series(lambda raw, ago: raw, 3)
    fake.files[fake.newest] = b"not hdf5"
    dmi = client(fake)
    radar = dmi.get_radar()
    assert radar.time == fake.newest - timedelta(minutes=10)
    dmi.get_radar(force=True)
    dmi.get_radar(force=True)
    assert fake.downloads.count(fake.newest) == 1


def test_no_files(fake):
    with pytest.raises(DMIError):
        client(fake).get_radar()


def test_invalid_arguments():
    with pytest.raises(DMIInvalidLocationError):
        DMIRadar(62.0, -7.0)  # Faroe Islands
    with pytest.raises(ValueError):
        DMIRadar(*HOME, scan_type="other")


async def test_async_client(fake):
    fake.series(moving(speed_kmh=60, start_km=38), 2)
    async with DMIRadarAsync(*HOME, base_url=fake.url) as dmi:
        radar = await dmi.get_radar()
        assert radar.motion.speed_kmh == pytest.approx(60, abs=2)
        assert await dmi.get_radar() is radar
        assert fake.listings[0]["scanType"] == ["doppler"]


async def test_async_connection_error():
    async with DMIRadarAsync(*HOME, base_url="http://127.0.0.1:9") as dmi:
        with pytest.raises(DMIConnectionError):
            await dmi.get_radar()
