"""Feed selection. Config picks the implementation; callers never name one."""
from __future__ import annotations

from ..config import Config
from .base import Feed, ObsStore
from .iem import IEMArchiveFeed, IEMCurrentsFeed, STATION_NETWORK
from .synoptic import SynopticFeed

__all__ = ["Feed", "ObsStore", "IEMArchiveFeed", "IEMCurrentsFeed", "SynopticFeed",
           "STATION_NETWORK", "build_feed"]


def build_feed(cfg: Config, stations: tuple[str, ...] | None = None) -> Feed:
    kind = cfg.get("feeds", "obs")
    timeout = int(cfg.get("feeds", "http_timeout_s", default=25))
    if kind == "iem_archive":
        return IEMArchiveFeed(
            cache_dir=cfg.get("feeds", "cache_dir", default=None),
            timeout=timeout,
            high_rate_lag_s=int(cfg.get("feeds", "replay", "high_rate_lag_s", default=0)),
            metar_lag_s=cfg.signal.metar_dissemination_lag_s,
        )
    if kind == "iem_currents":
        return IEMCurrentsFeed(timeout=timeout, stations=stations)
    if kind == "synoptic":
        return SynopticFeed(token=cfg.get("feeds", "synoptic", "token", default=None),
                            timeout=timeout)
    raise ValueError(f"unknown feeds.obs = {kind!r}")
