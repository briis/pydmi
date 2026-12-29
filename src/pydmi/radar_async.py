"""Async rain radar client (aiohttp) - for Home Assistant and other asyncio code."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from .client_async import _AsyncRequester, aiohttp
from .exceptions import DMIError
from .radar import Radar, _Item, _RadarClientBase


class DMIRadarAsync(_AsyncRequester, _RadarClientBase):
    """Async client for the rain radar near a location.

    Pass Home Assistant's shared session; without one the client owns a session.
    Decoding and analysis run in a worker thread.
    """

    def __init__(
        self,
        latitude: float,
        longitude: float,
        *,
        session: aiohttp.ClientSession | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(latitude, longitude, **kwargs)
        self._init_session(session)

    async def get_radar(self, *, force: bool = False) -> Radar:
        """Newest radar values and frames, cached for `update_interval` (5 min)."""
        async with self._lock:
            now = datetime.now(timezone.utc)
            if (blocked := self._check_blocked(now)) is not None:
                return blocked
            if not force and self._cache_valid(now):
                assert self._cache is not None
                return self._cache
            wanted = self._wanted(await self._request(self._list_url(now)))
            if not wanted and (same := self._unchanged(now)) is not None:
                return same
            blobs: list[tuple[_Item, bytes]] = []
            for item in wanted:
                await asyncio.sleep(self.request_spacing)
                try:
                    blobs.append((item, await self._request_bytes(item.href)))
                except DMIError:
                    if not blobs:
                        raise
                    break  # use what we have; the rest is fetched next time
            return await asyncio.to_thread(self._process, blobs, now)
