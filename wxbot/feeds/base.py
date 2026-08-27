"""Feed interface. Nothing upstream of this knows which implementation it holds."""
from __future__ import annotations

import datetime as dt
from typing import Protocol

from ..types import Obs


class Feed(Protocol):
    name: str

    def get_obs(self, station: str, since: dt.datetime) -> list[Obs]:
        """Observations for `station` with valid_time >= since, ascending.

        Implementations must never return an Obs the caller could not have known about
        at the feed's current clock: fetch_time <= now (live) or <= the replay clock.
        """
        ...


class ObsStore:
    """Accumulates a station's observations across polls, deduped by (source, valid_time).

    The first fetch_time seen for an observation wins: that is when this process could
    first have known it, and re-polling must not rewrite history in our favour.
    """

    def __init__(self) -> None:
        self._by_key: dict[tuple[str, str, dt.datetime], Obs] = {}

    def add(self, obs_list: list[Obs]) -> int:
        added = 0
        for o in obs_list:
            key = (o.station, o.source, o.valid_time)
            if key not in self._by_key:
                self._by_key[key] = o
                added += 1
        return added

    def obs(self, station: str, sources: tuple[str, ...], since: dt.datetime | None = None,
            as_of: dt.datetime | None = None) -> tuple[Obs, ...]:
        out = [o for (sta, src, _vt), o in self._by_key.items()
               if sta == station and src in sources
               and (since is None or o.valid_time >= since)
               and (as_of is None or o.fetch_time <= as_of)]
        out.sort(key=lambda o: (o.valid_time, o.fetch_time))
        return tuple(out)

    def __len__(self) -> int:
        return len(self._by_key)
