"""Rain radar near a location, from DMI's Radar Data API.

DMI publishes a composite of all its radars every 10 minutes as an HDF5 file
(ODIM, 500 m grid). From these files this module works out how much it rains at
the location, where the nearest rain is, how the rain moves, and when it will
arrive. It also keeps the radar frames of the last hour (or up to 6 hours) for drawing
a map.

    from pydmi.radar import DMIRadar              # needs numpy and pyfive
    from pydmi.radar_async import DMIRadarAsync   # and aiohttp

    pip install "pydmi-weather[radar]"
"""

from __future__ import annotations

import io
import logging
import math
import threading
import time
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

try:
    import numpy as np
    import pyfive
except ImportError as err:  # pragma: no cover
    raise ImportError(
        "Radar needs numpy and pyfive: pip install 'pydmi-weather[radar]'"
    ) from err

from . import const as c
from ._base import _FairUseMixin
from .client_sync import _SyncRequester
from .exceptions import (
    DMIError,
    DMIInvalidLocationError,
    DMIParseError,
    DMIRateLimitError,
)

_LOGGER = logging.getLogger(__name__)

NODATA = 255  # frames are normalised to these raw values
UNDETECT = 0


# --- ODIM HDF5 ------------------------------------------------------------


def _attrs(obj: Any) -> dict[str, Any]:
    """Attributes as plain values (pyfive returns scalars as 1-element arrays)."""
    out: dict[str, Any] = {}
    for key, raw in obj.attrs.items():
        value = raw.tolist() if hasattr(raw, "tolist") else raw
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if isinstance(value, bytes):
            value = value.decode(errors="replace")
        out[key] = value
    return out


def _group_attrs(node: Any, name: str) -> dict[str, Any]:
    return _attrs(node[name]) if name in node.keys() else {}


def read_odim(blob: bytes) -> tuple[np.ndarray, dict[str, Any], dict[str, Any]]:
    """(raw uint8 grid, merged `what`, `where`) from a composite file.

    DMI puts gain/offset/nodata/undetect in the ROOT `what` and the quantity on
    the data group, so all levels are merged, the most specific last.
    """
    try:
        f = pyfive.File(io.BytesIO(blob))
        root_what, where = _group_attrs(f, "what"), _group_attrs(f, "where")
        for ds in sorted(k for k in f.keys() if k.startswith("dataset")):
            for dk in sorted(k for k in f[ds].keys() if k.startswith("data")):
                node = f[ds][dk]
                if "data" not in node.keys():
                    continue
                what = {
                    **root_what,
                    **_group_attrs(f[ds], "what"),
                    **_attrs(node),
                    **_group_attrs(node, "what"),
                }
                grid = np.asarray(node["data"][()])
                if grid.ndim != 2 or grid.dtype != np.uint8:
                    raise DMIParseError(f"Unexpected radar grid: {grid.shape} {grid.dtype}")
                return grid, what, where
    except DMIError:
        raise
    except Exception as err:  # pyfive raises many types on a damaged file
        raise DMIParseError(f"Unreadable radar file from DMI: {err!r}") from err
    raise DMIParseError("No data in radar file from DMI")


# --- Projection -----------------------------------------------------------

_A = 6378137.0
_F = 1 / 298.257223563
_E = math.sqrt(_F * (2 - _F))


class _Stereographic:
    """Oblique stereographic on WGS84 (Snyder 1987, eq. 21-27).

    Identical to PROJ on DMI's grid, so pyproj is not needed.
    """

    def __init__(self, projdef: str) -> None:
        p = dict(
            part[1:].split("=", 1)
            for part in projdef.split()
            if part.startswith("+") and "=" in part
        )
        if p.get("proj") != "stere" or p.get("ellps", "WGS84") != "WGS84":
            raise DMIParseError(f"Unsupported radar projection: {projdef}")
        self._lam0 = math.radians(float(p["lon_0"]))
        phi0 = math.radians(float(p["lat_0"]))
        k0 = float(p.get("k", p.get("k_0", 1.0)))
        chi0 = float(self._chi(phi0))
        self._sin0, self._cos0 = math.sin(chi0), math.cos(chi0)
        m0 = math.cos(phi0) / math.sqrt(1 - (_E * math.sin(phi0)) ** 2)
        self._scale = 2 * _A * k0 * m0 / self._cos0

    @staticmethod
    def _chi(phi: Any) -> Any:
        """Conformal latitude."""
        es = _E * np.sin(phi)
        return (
            2 * np.arctan(np.tan(np.pi / 4 + phi / 2) * ((1 - es) / (1 + es)) ** (_E / 2))
            - np.pi / 2
        )

    def xy(self, lat: Any, lon: Any) -> tuple[Any, Any]:
        """Metres east and north of the projection centre."""
        chi = self._chi(np.radians(lat))
        dl = np.radians(lon) - self._lam0
        sin, cos = np.sin(chi), np.cos(chi)
        k = self._scale / (1 + self._sin0 * sin + self._cos0 * cos * np.cos(dl))
        return k * cos * np.sin(dl), k * (self._cos0 * sin - self._sin0 * cos * np.cos(dl))


@dataclass(frozen=True, slots=True)
class RadarGrid:
    """Where the pixels of the frames are. Rows count from the north."""

    projdef: str
    x0: float  # metres, west edge of the first column
    y0: float  # metres, north edge of the first row
    pixel_m: float
    shape: tuple[int, int]

    def to_pixels(self, lat: Any, lon: Any) -> tuple[Any, Any]:
        """(column, row) as floats, for a point or for arrays of points."""
        x, y = _Stereographic(self.projdef).xy(np.asarray(lat), np.asarray(lon))
        return (x - self.x0) / self.pixel_m, (self.y0 - y) / self.pixel_m

    def north_deg(self, lat: float, lon: float) -> float:
        """Clockwise angle from "up" in the grid to true north at a point."""
        (c0, r0), (c1, r1) = self.to_pixels(lat, lon), self.to_pixels(lat + 0.01, lon)
        return math.degrees(math.atan2(float(c1 - c0), float(r0 - r1)))


class RadarFrame:
    """One radar image around the location.

    Kept compressed: a frame is 1.4 MB, but mostly dry. `raw` unpacks it every
    time (a few ms), so hold on to the array when using it more than once.
    """

    __slots__ = ("_packed", "_shape", "forecast", "gain", "offset", "time")

    def __init__(
        self,
        time: datetime,
        raw: np.ndarray,
        gain: float,
        offset: float,
        forecast: bool = False,
    ) -> None:
        self.time = time
        self.gain = gain
        self.offset = offset
        self.forecast = forecast  # extrapolated from the newest frame, not measured
        self._shape = raw.shape
        self._packed = zlib.compress(raw.astype(np.uint8).tobytes(), 1)

    @property
    def raw(self) -> np.ndarray:
        """uint8 per pixel; 0 = no echo, 255 = no radar coverage. Read-only."""
        return np.frombuffer(zlib.decompress(self._packed), dtype=np.uint8).reshape(self._shape)

    @property
    def dbz_table(self) -> np.ndarray:
        """dBZ for each of the 256 raw values: -inf = no echo, NaN = no coverage."""
        table = np.arange(256, dtype=np.float32) * self.gain + self.offset
        table[UNDETECT], table[NODATA] = -np.inf, np.nan
        return table

    @property
    def rain_rate(self) -> np.ndarray:
        """mm/h per pixel (Marshall-Palmer, a=200 b=1.6); NaN = no coverage."""
        dbz = self.dbz_table
        rate = np.power(np.power(10.0, dbz / 10.0) / 200.0, 1 / 1.6)
        rate[dbz < c.RADAR_MIN_DBZ] = 0.0
        return rate.astype(np.float32)[self.raw]


@dataclass(frozen=True, slots=True)
class RainMotion:
    """How the rain moves, from the two newest frames."""

    speed_kmh: float
    from_deg: float | None  # direction the rain comes FROM (None = not moving)
    quality: float  # correlation 0..1
    vx: float = field(repr=False)  # pixels per minute, east
    vy: float = field(repr=False)  # pixels per minute, south


@dataclass(slots=True, eq=False)
class Radar:
    """Rain at and around the location. Frames are oldest first."""

    fetched_at: datetime
    latitude: float
    longitude: float
    grid: RadarGrid
    frames: list[RadarFrame]
    rain_rate_mmh: float | None = None  # mean of 1.5 x 1.5 km; None = no coverage
    nearest_rain_km: float | None = None  # 0 = raining here, None = none within 100 km
    nearest_rain_bearing_deg: float | None = None  # 0 = north of the location
    motion: RainMotion | None = None
    rain_expected_at: datetime | None = None  # None = no rain in sight (2 h)
    clutter: np.ndarray | None = field(default=None, repr=False)
    attribution: str = c.ATTRIBUTION

    @property
    def time(self) -> datetime:
        """Scan time of the newest frame."""
        return self.frames[-1].time

    def rain_expected_in_min(self, now: datetime | None = None) -> int | None:
        """Minutes until rain, counted from `now`. 0 = raining, or due already."""
        if self.rain_expected_at is None:
            return None
        now = now or datetime.now(timezone.utc)
        return max(0, round((self.rain_expected_at - now).total_seconds() / 60))

    def forecast_frames(
        self, steps_min: tuple[int, ...] = (10, 20, 30, 40, 50, 60)
    ) -> list[RadarFrame]:
        """The newest frame moved along with the rain. Empty without a sure motion."""
        if self.motion is None:
            return []
        last = self.frames[-1]
        raw_now = last.raw
        nodata = raw_now == NODATA
        src = np.where(nodata, UNDETECT, raw_now).astype(np.uint8)
        if self.clutter is not None:
            src[self.clutter] = UNDETECT
        out = []
        for step in steps_min:
            raw = _shift(src, round(self.motion.vx * step), round(self.motion.vy * step))
            raw[nodata] = NODATA
            out.append(
                RadarFrame(
                    last.time + timedelta(minutes=step), raw, last.gain, last.offset, forecast=True
                )
            )
        return out

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready values, without the images."""
        expected = self.rain_expected_at
        return {
            "fetched_at": self.fetched_at.isoformat(),
            "time": self.time.isoformat(),
            "rain_rate_mmh": self.rain_rate_mmh,
            "nearest_rain_km": self.nearest_rain_km,
            "nearest_rain_bearing_deg": self.nearest_rain_bearing_deg,
            "motion_speed_kmh": self.motion.speed_kmh if self.motion else None,
            "motion_from_deg": self.motion.from_deg if self.motion else None,
            "motion_quality": self.motion.quality if self.motion else None,
            "rain_expected_at": expected.isoformat() if expected else None,
            "attribution": self.attribution,
        }


# --- Analysis -------------------------------------------------------------


def _shift(src: np.ndarray, dx: int, dy: int) -> np.ndarray:
    out = np.full_like(src, UNDETECT)
    h, w = src.shape
    if abs(dx) < w and abs(dy) < h:
        out[max(0, dy) : h + min(0, dy), max(0, dx) : w + min(0, dx)] = src[
            max(0, -dy) : h - max(0, dy), max(0, -dx) : w - max(0, dx)
        ]
    return out


def _solid(mask: np.ndarray) -> np.ndarray:
    """Drop speckle: keep pixels where at least 3 of the 3 x 3 pixels are set."""
    p = np.pad(mask.astype(np.uint8), 1)
    h, w = mask.shape
    count = sum(p[dy : dy + h, dx : dx + w] for dy in range(3) for dx in range(3))
    return mask & (count >= 3)


def _local_rate(rate: np.ndarray, col: float, row: float) -> float | None:
    """Mean of the 3 x 3 pixels around a point; None without radar coverage."""
    ci, ri = math.floor(col), math.floor(row)
    box = rate[max(0, ri - 1) : max(0, ri + 2), max(0, ci - 1) : max(0, ci + 2)]
    if box.size == 0 or np.isnan(box).all():
        return None
    return float(np.nanmean(box))


def _track(
    prev: np.ndarray, now: np.ndarray, minutes: float, col: float, row: float, pixel_m: float
) -> tuple[float, float, float] | None:
    """(vx, vy, quality): shift of the rain between two frames, pixels per minute.

    Plain cross-correlation of the rain fields, so big rain areas dominate. Phase
    correlation weighs every speck equally and locks onto echoes that never move.
    """
    half = int(c.RADAR_TRACK_WINDOW_KM * 1000 / pixel_m)
    ci, ri = math.floor(col), math.floor(row)
    window = (slice(max(0, ri - half), ri + half), slice(max(0, ci - half), ci + half))

    def rain(rate: np.ndarray) -> np.ndarray:
        f = np.nan_to_num(rate[window], nan=0.0)
        return np.log1p(np.where(_solid(f >= c.RADAR_RAIN_MMH), f, 0.0))

    a, b = rain(now), rain(prev)
    if min((a > 0).sum(), (b > 0).sum()) < 50:
        return None
    taper = np.outer(np.hanning(a.shape[0]), np.hanning(a.shape[1]))
    a, b = (a - a.mean()) * taper, (b - b.mean()) * taper
    shape = (a.shape[0] * 2, a.shape[1] * 2)
    corr = np.fft.irfft2(np.fft.rfft2(a, shape) * np.conj(np.fft.rfft2(b, shape)), shape)
    corr /= math.sqrt(float((a * a).sum() * (b * b).sum())) or 1.0
    reach = int(c.RADAR_MAX_SPEED_KMH * minutes / 60 * 1000 / pixel_m) + 1
    lags = np.arange(-reach, reach + 1)
    near = corr[np.ix_(lags % shape[0], lags % shape[1])]
    i, j = np.unravel_index(int(np.argmax(near)), near.shape)
    return float(lags[j]) / minutes, float(lags[i]) / minutes, float(near[i, j])


def analyse(
    frames: list[RadarFrame],
    grid: RadarGrid,
    latitude: float,
    longitude: float,
    now: datetime,
    clutter: np.ndarray | None = None,
) -> Radar:
    """Rain now, nearest rain, motion and arrival time from the newest frames."""
    radar = Radar(now, latitude, longitude, grid, frames, clutter=clutter)
    col, row = (float(v) for v in grid.to_pixels(latitude, longitude))
    north = grid.north_deg(latitude, longitude)

    def rain_rate(frame: RadarFrame) -> np.ndarray:
        rate = frame.rain_rate
        if clutter is not None:
            rate[clutter & ~np.isnan(rate)] = 0.0
        return rate

    rate = rain_rate(frames[-1])
    here = _local_rate(rate, col, row)
    if here is None:
        return radar  # no radar coverage at the location
    radar.rain_rate_mmh = round(here, 2)
    raining = here >= c.RADAR_RAIN_MMH

    if raining:
        radar.nearest_rain_km = 0.0
        radar.rain_expected_at = frames[-1].time
    else:
        rows, cols = np.nonzero(_solid(np.nan_to_num(rate, nan=0.0) >= c.RADAR_RAIN_MMH))
        if rows.size:
            dx, dy = cols + 0.5 - col, rows + 0.5 - row
            km = np.hypot(dx, dy) * grid.pixel_m / 1000
            k = int(np.argmin(km))
            if km[k] <= c.RADAR_NEAREST_MAX_KM:
                radar.nearest_rain_km = round(float(km[k]), 1)
                bearing = math.degrees(math.atan2(dx[k], -dy[k])) - north
                radar.nearest_rain_bearing_deg = round(bearing) % 360

    if len(frames) < 2:
        return radar
    minutes = (frames[-1].time - frames[-2].time).total_seconds() / 60
    if not 4 <= minutes <= 30:  # frames are missing in between
        return radar
    track = _track(rain_rate(frames[-2]), rate, minutes, col, row, grid.pixel_m)
    if track is None or track[2] < c.RADAR_MIN_TRACK_QUALITY:
        return radar
    vx, vy, quality = track
    speed = math.hypot(vx, vy) * grid.pixel_m * 60 / 1000
    from_deg = round(math.degrees(math.atan2(-vx, vy)) - north) % 360 if speed >= 1 else None
    radar.motion = RainMotion(round(speed, 1), from_deg, round(quality, 2), vx, vy)

    if not raining and speed >= 1:
        # Follow the motion back from the location: what is there arrives later.
        h, w = rate.shape
        for t in range(5, c.RADAR_ETA_MAX_MIN + 1, 5):
            pc, pr = col - vx * t, row - vy * t
            if not (0 <= pc < w and 0 <= pr < h):
                break
            if (_local_rate(rate, pc, pr) or 0.0) >= c.RADAR_RAIN_MMH:
                radar.rain_expected_at = frames[-1].time + timedelta(minutes=t)
                break
    return radar


# --- Client ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Item:
    """A radar file DMI has listed."""

    time: datetime
    href: str


class _RadarClientBase(_FairUseMixin):
    """Configuration, frame history and back-off for the radar clients."""

    def __init__(
        self,
        latitude: float,
        longitude: float,
        *,
        scan_type: str = "doppler",
        history: timedelta = c.RADAR_HISTORY,
        update_interval: timedelta = c.RADAR_UPDATE_INTERVAL,
        timeout: float = c.DEFAULT_TIMEOUT,
        base_url: str = c.RADAR_BASE_URL,
        user_agent: str | None = None,
    ) -> None:
        lon_min, lat_min, lon_max, lat_max = c.RADAR_BBOX
        if not (lat_min <= latitude <= lat_max and lon_min <= longitude <= lon_max):
            raise DMIInvalidLocationError(
                f"{latitude}, {longitude} is outside DMI's radar coverage"
            )
        if scan_type not in c.RADAR_SCAN_TYPES:
            raise ValueError(f"scan_type must be one of {c.RADAR_SCAN_TYPES}")
        self.latitude = round(latitude, 4)
        self.longitude = round(longitude, 4)
        if not timedelta(0) < history <= c.RADAR_MAX_HISTORY:
            raise ValueError(f"history must be at most {c.RADAR_MAX_HISTORY}")
        self.scan_type = scan_type
        self.history = history
        self.update_interval = max(update_interval, c.RADAR_MIN_UPDATE_INTERVAL)
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or c.USER_AGENT
        self.request_spacing = c.RADAR_REQUEST_SPACING_S
        self._cache: Radar | None = None
        self._blocked_until: datetime | None = None
        self._grid: RadarGrid | None = None
        self._frames: dict[datetime, RadarFrame] = {}
        # Packed "echo here" masks for the last hours, to find fixed echoes.
        self._echoes: dict[datetime, np.ndarray] = {}
        self._bad: set[datetime] = set()  # unreadable files, not fetched again

    @property
    def cached(self) -> Radar | None:
        return self._cache

    def _list_url(self, now: datetime) -> str:
        """Files for the history, and for the hours needed to recognise fixed echoes."""
        clutter = timedelta(minutes=10 * c.RADAR_CLUTTER_MIN_FRAMES)
        since = now - max(clutter, self.history) - timedelta(minutes=20)
        query = urlencode(
            {
                "scanType": self.scan_type,
                "datetime": f"{since:%Y-%m-%dT%H:%M:%SZ}/..",
                "limit": 100,
            }
        )
        return f"{self.base_url}/collections/composite/items?{query}"

    def _cache_valid(self, now: datetime) -> bool:
        return self._cache is not None and now - self._cache.fetched_at < self.update_interval

    def _check_blocked(self, now: datetime) -> Radar | None:
        if self._blocked_until and now < self._blocked_until:
            if self._cache is not None:
                return self._cache
            raise DMIRateLimitError((self._blocked_until - now).total_seconds())
        return None

    def _wanted(self, listing: Mapping[str, Any]) -> list[_Item]:
        """New files to fetch now, newest first.

        The first update takes the two newest (enough for all values); older files
        are then fetched a few at a time.
        """
        self._blocked_until = None
        items = []
        try:
            for feature in listing["features"]:
                when = datetime.fromisoformat(
                    feature["properties"]["datetime"].replace("Z", "+00:00")
                ).astimezone(timezone.utc)
                items.append(_Item(when, feature["asset"]["data"]["href"]))
        except (KeyError, TypeError, ValueError) as err:
            raise DMIParseError(f"Unexpected radar response: {err!r}") from err
        items.sort(key=lambda item: item.time, reverse=True)
        self._bad &= {item.time for item in items}
        missing = [i for i in items if i.time not in self._echoes and i.time not in self._bad]
        return missing[: c.RADAR_BACKFILL_PER_UPDATE if self._echoes else 2]

    def _add(self, item: _Item, blob: bytes) -> None:
        """Decode a file and keep the part around the location."""
        full, what, where = read_odim(blob)
        try:
            projdef, pixel_m = str(where["projdef"]), float(where["xscale"])
            if abs(pixel_m - float(where["yscale"])) > 0.01:
                raise DMIParseError("Radar pixels are not square")
            ul_x, ul_y = _Stereographic(projdef).xy(float(where["UL_lat"]), float(where["UL_lon"]))
            gain, offset = float(what["gain"]), float(what["offset"])
            nodata, undetect = int(what["nodata"]), int(what["undetect"])
        except (KeyError, TypeError, ValueError) as err:
            raise DMIParseError(f"Radar file without {err}") from err
        whole = RadarGrid(projdef, float(ul_x), float(ul_y), pixel_m, full.shape)
        col, row = (math.floor(v) for v in whole.to_pixels(self.latitude, self.longitude))
        half = int(c.RADAR_CROP_KM * 1000 / pixel_m)
        left, top = col - half, row - half
        # Outside the composite counts as no coverage, so the crop is always square.
        raw = np.full((2 * half, 2 * half), NODATA, dtype=np.uint8)
        r0, r1 = max(0, top), min(full.shape[0], top + 2 * half)
        c0, c1 = max(0, left), min(full.shape[1], left + 2 * half)
        if r0 < r1 and c0 < c1:
            part = full[r0:r1, c0:c1]
            raw[r0 - top : r1 - top, c0 - left : c1 - left] = np.where(
                part == nodata, NODATA, np.where(part == undetect, UNDETECT, part)
            )
        grid = RadarGrid(
            projdef, whole.x0 + left * pixel_m, whole.y0 - top * pixel_m, pixel_m, raw.shape
        )
        if grid != self._grid:  # first file, or DMI changed the composite
            self._grid = grid
            self._frames.clear()
            self._echoes.clear()
        frame = RadarFrame(item.time, raw, gain, offset)
        self._frames[item.time] = frame
        with np.errstate(invalid="ignore"):
            echo = (frame.dbz_table >= c.RADAR_MIN_DBZ)[raw]
        self._echoes[item.time] = np.packbits(echo)
        oldest = max(self._frames) - self.history
        for old in [t for t in self._frames if t < oldest]:
            del self._frames[old]
        # Also tells which files were fetched, so never shorter than the listing.
        for old in sorted(self._echoes)[: -c.RADAR_CLUTTER_FRAMES - 4]:
            del self._echoes[old]

    def _clutter(self) -> np.ndarray | None:
        """Pixels that (almost) always echo; None until there is enough history."""
        if self._grid is None or len(self._echoes) < c.RADAR_CLUTTER_MIN_FRAMES:
            return None
        h, w = self._grid.shape
        count = np.zeros((h, w), dtype=np.uint8)
        for packed in self._echoes.values():
            count += np.unpackbits(packed, count=h * w).reshape(h, w)
        return count >= c.RADAR_CLUTTER_FREQ * len(self._echoes)

    def _process(self, blobs: list[tuple[_Item, bytes]], now: datetime) -> Radar:
        """Decode new files and compute the values. CPU work, no I/O."""
        for item, blob in blobs:
            try:
                self._add(item, blob)
            except DMIParseError as err:
                _LOGGER.warning("Skipping DMI radar file from %s: %s", item.time, err)
                self._bad.add(item.time)
        if self._grid is None or not self._frames:
            raise DMIParseError("No usable radar files from DMI")
        frames = [self._frames[t] for t in sorted(self._frames)]
        radar = analyse(frames, self._grid, self.latitude, self.longitude, now, self._clutter())
        self._cache = radar
        return radar

    def _unchanged(self, now: datetime) -> Radar | None:
        """Nothing new at DMI: keep the values, they say themselves how old they are."""
        if self._cache is not None:
            self._cache.fetched_at = now
        return self._cache


class DMIRadar(_SyncRequester, _RadarClientBase):
    """Synchronous client for the rain radar near a location (thread-safe)."""

    def __init__(self, latitude: float, longitude: float, **kwargs: Any) -> None:
        super().__init__(latitude, longitude, **kwargs)
        self._lock = threading.Lock()

    def get_radar(self, *, force: bool = False) -> Radar:
        """Newest radar values and frames, cached for `update_interval` (5 min)."""
        with self._lock:
            now = datetime.now(timezone.utc)
            if (blocked := self._check_blocked(now)) is not None:
                return blocked
            if not force and self._cache_valid(now):
                assert self._cache is not None
                return self._cache
            wanted = self._wanted(self._request(self._list_url(now)))
            if not wanted and (same := self._unchanged(now)) is not None:
                return same
            blobs: list[tuple[_Item, bytes]] = []
            for item in wanted:
                time.sleep(self.request_spacing)
                try:
                    blobs.append((item, self._request_bytes(item.href)))
                except DMIError:
                    if not blobs:
                        raise
                    break  # use what we have; the rest is fetched next time
            return self._process(blobs, now)
