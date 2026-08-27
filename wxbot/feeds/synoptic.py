"""Synoptic Data 1-minute ASOS. The seam exists; the feed does not.

PRECOMMIT.md: token unresolved (401 on open access), budget up to $1,500/quarter,
decision deadline 2026-09-25. If no source delivers 1-minute ASOS at <15 min latency
inside that budget by then, this project is a research artifact, not a bot.

Everything above this class is already written against the Feed interface, so wiring a
real Synoptic client in later is this file and a config line -- nothing else.
"""
from __future__ import annotations

import datetime as dt

from ..types import Obs


class SynopticFeed:
    name = "synoptic"

    def __init__(self, token: str | None = None, timeout: int = 25) -> None:
        self.token = token
        self.timeout = timeout

    def get_obs(self, station: str, since: dt.datetime) -> list[Obs]:
        raise NotImplementedError(
            "SynopticFeed is a stub: no verified real-time 1-minute ASOS source yet "
            "(PRECOMMIT.md 'Synoptic decision', deadline 2026-09-25). Set feeds.synoptic.token "
            "and implement stations/timeseries parsing before selecting this feed."
        )
