"""IEM feeds: the 1-minute ASOS archive (replay) and the METAR currents API (live).

IEMArchiveFeed is the replay/backtest feed. It lags hours in reality; for replay it is
handed a simulated clock and stamps every observation with the fetch_time the configured
latency model implies. `high_rate_lag_s: 0` reproduces the research scripts exactly (they
fired at the observation's valid_time); any other value is a what-if, not the frozen
backtest.

IEMCurrentsFeed is the live feed available today: METAR only, one row per station per
poll. It is what the paper harness runs on.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import urllib.parse

from ..types import Obs
from ..util import now_utc, parse_utc, utc
from .http import get

ASOS1MIN = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos1min.py"
ASOS = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
CURRENTS = "https://mesonet.agron.iastate.edu/api/1/currents.json"

# booklog.py NETS, mapped station -> network
STATION_NETWORK = {
    "NYC": "NY_ASOS", "MDW": "IL_ASOS", "PHL": "PA_ASOS", "DEN": "CO_ASOS",
    "AUS": "TX_ASOS", "LAX": "CA_ASOS", "MIA": "FL_ASOS", "HOU": "TX_ASOS",
    "OKC": "OK_ASOS", "BOS": "MA_ASOS", "PHX": "AZ_ASOS", "DCA": "VA_ASOS",
    "SFO": "CA_ASOS", "SAT": "TX_ASOS", "SEA": "WA_ASOS", "ATL": "GA_ASOS",
    "DFW": "TX_ASOS", "MSP": "MN_ASOS", "LAS": "NV_ASOS", "MSY": "LA_ASOS",
}


class IEMArchiveFeed:
    """1-minute ASOS archive. Replay only -- it lags >3h in production."""

    name = "iem_archive"

    def __init__(self, cache_dir: str | None = None, timeout: int = 25,
                 high_rate_lag_s: int = 0, metar_lag_s: int = 300,
                 clock: dt.datetime | None = None) -> None:
        self.cache_dir = os.path.expanduser(cache_dir) if cache_dir else None
        self.timeout = timeout
        self.high_rate_lag_s = high_rate_lag_s
        self.metar_lag_s = metar_lag_s
        self._clock = utc(clock) if clock else None

    # --- replay clock -------------------------------------------------
    def set_clock(self, t: dt.datetime) -> None:
        self._clock = utc(t)

    @property
    def clock(self) -> dt.datetime:
        return self._clock or now_utc()

    def _cache(self, *parts: str) -> str | None:
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, *parts)

    # --- 1-minute data (settle.py:one_min_range) ----------------------
    def _one_min_raw(self, station: str, d0: dt.date, d1: dt.date) -> list[tuple[dt.datetime, float]]:
        q = {"station": station, "vars": "tmpf", "tz": "UTC", "sample": "1min",
             "what": "download", "delim": "comma", "gis": "no",
             "year1": d0.year, "month1": d0.month, "day1": d0.day, "hour1": 0, "minute1": 0,
             "year2": d1.year, "month2": d1.month, "day2": d1.day, "hour2": 0, "minute2": 0}
        if d1 <= d0:
            raise ValueError(f"1-min range ends before it starts: {d0}..{d1}")
        body = get(f"{ASOS1MIN}?{urllib.parse.urlencode(q)}", timeout=self.timeout,
                   cache_path=self._cache("onemin", f"{station}_{d0}_{d1}.csv"),
                   min_cache_bytes=200)
        out = []
        for line in body.strip().split("\n")[1:]:
            p = line.split(",")
            if len(p) < 4 or not p[3].strip():
                continue
            try:
                out.append((parse_utc(p[2]), float(p[3])))
            except ValueError:
                pass
        out.sort()
        return out

    # --- METAR archive (fetch.py:metars_range) ------------------------
    def _metar_raw(self, station: str, d0: dt.date, d1: dt.date) -> list[tuple[dt.datetime, float]]:
        q = [("station", station), ("data", "tmpf"), ("data", "metar"),
             ("year1", d0.year), ("month1", d0.month), ("day1", d0.day),
             ("year2", d1.year), ("month2", d1.month), ("day2", d1.day),
             ("tz", "UTC"), ("format", "onlycomma"), ("missing", "M"), ("trace", "T"),
             ("report_type", "3"), ("report_type", "4"), ("direct", "no")]
        if d1 <= d0:
            raise ValueError(f"METAR range ends before it starts: {d0}..{d1}")
        body = get(f"{ASOS}?{urllib.parse.urlencode(q)}", timeout=self.timeout,
                   cache_path=self._cache("metar", f"{station}_{d0}_{d1}.csv"),
                   min_cache_bytes=200)
        rows = []
        for line in body.strip().split("\n")[1:]:
            parts = line.split(",", 3)
            if len(parts) < 4:
                continue
            _, valid, tmpf, raw = parts
            try:
                t = parse_utc(valid)
            except ValueError:
                continue
            f = None
            m = re.search(r"\bT([01])(\d{3})([01])(\d{3})\b", raw)   # tenths-precision T-group
            if m:
                c = int(m.group(2)) / 10.0 * (-1 if m.group(1) == "1" else 1)
                f = c * 9 / 5 + 32
            elif tmpf not in ("M", ""):
                f = float(tmpf)
            if f is None:
                continue
            rows.append((t, round(f, 2)))
        rows.sort()
        return rows

    @staticmethod
    def _chunks(d0: dt.date, d1: dt.date, days: int = 7) -> list[tuple[dt.date, dt.date]]:
        """Weekly chunks, as the research scripts fetched them: a 60-day 1-minute request
        is ~3.5MB per station and IEM is happier -- and more cacheable -- in weeks."""
        out, cur = [], d0
        while cur < d1:
            nxt = min(cur + dt.timedelta(days=days), d1)
            out.append((cur, nxt))
            cur = nxt
        return out

    # --- Feed interface ------------------------------------------------
    def get_obs(self, station: str, since: dt.datetime) -> list[Obs]:
        since = utc(since)
        end = self.clock
        d0, d1 = since.date(), end.date() + dt.timedelta(days=1)
        lag1 = dt.timedelta(seconds=self.high_rate_lag_s)
        lagm = dt.timedelta(seconds=self.metar_lag_s)
        out: list[Obs] = []
        for c0, c1 in self._chunks(d0, d1):
            for t, v in self._one_min_raw(station, c0, c1):
                if t < since or t + lag1 > end:
                    continue
                out.append(Obs(station, t, t + lag1, v, "iem_1min", modelled_fetch_time=True))
            for t, v in self._metar_raw(station, c0, c1):
                if t < since or t + lagm > end:
                    continue
                out.append(Obs(station, t, t + lagm, v, "iem_metar", modelled_fetch_time=True))
        out.sort(key=lambda o: (o.valid_time, o.source))
        return out


class IEMCurrentsFeed:
    """Live METAR, one network call per poll. This is what exists today."""

    name = "iem_currents"

    def __init__(self, timeout: int = 25, stations: tuple[str, ...] | None = None) -> None:
        self.timeout = timeout
        self.stations = set(stations or STATION_NETWORK)
        self._last: dict[str, list[Obs]] = {}

    def poll_networks(self) -> dict[str, list[Obs]]:
        """One call per distinct network; returns station -> [Obs]. fetch_time is the
        instant this process received the row, which is the number the whole strategy
        is a bet on."""
        wanted = {s: STATION_NETWORK[s] for s in self.stations if s in STATION_NETWORK}
        out: dict[str, list[Obs]] = {}
        for net in sorted(set(wanted.values())):
            body = get(f"{CURRENTS}?network={urllib.parse.quote(net)}", timeout=self.timeout)
            fetched = now_utc()
            for row in json.loads(body).get("data", []):
                sta = row.get("station")
                if sta not in wanted or not row.get("utc_valid") or row.get("tmpf") is None:
                    continue
                o = Obs(sta, parse_utc(row["utc_valid"]), fetched, float(row["tmpf"]), "iem_metar")
                out.setdefault(sta, []).append(o)
        self._last = out
        return out

    def get_obs(self, station: str, since: dt.datetime) -> list[Obs]:
        since = utc(since)
        if station not in self._last:
            self.poll_networks()
        return [o for o in self._last.get(station, []) if o.valid_time >= since]

    def backfill(self, station: str, since: dt.datetime, archive: "IEMArchiveFeed") -> list[Obs]:
        """Today's already-published METARs, so a restart is not blind for three hours.

        The despike window is ten *samples*; on an hourly feed a cold-started bot cannot
        fire until it has seen ten of them. Backfilled rows carry a modelled fetch_time
        (valid + dissemination lag) and are flagged as such, so they never pollute the
        measured-latency histogram.
        """
        archive.set_clock(now_utc())
        return [o for o in archive.get_obs(station, since) if o.source == "iem_metar"]
