"""Config as code. One file, hashed, loaded once, never edited at runtime.

PyYAML is not installed and the machine's disk is at 100% capacity, so this parses the
strict subset of YAML that config.yaml uses (nested maps, scalars, flat lists, comments)
and raises on anything it does not recognise rather than guessing. If PyYAML is present
it is used instead and the two parsers are cross-checked in tests/test_config.py.
"""
from __future__ import annotations

import datetime as dt
import os
import zoneinfo
from dataclasses import dataclass
from typing import Any

from .env import apply_overrides, apply_path_overrides, refuse_inline_secrets
from .util import file_sha256


# ---------------------------------------------------------------- parsing

def _scalar(tok: str) -> Any:
    t = tok.strip()
    if t.startswith("#"):
        return None
    if t.startswith("[") and t.endswith("]"):
        inner = t[1:-1].strip()
        return [] if not inner else [_scalar(x) for x in inner.split(",")]
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        return t[1:-1]
    low = t.lower()
    if low in ("null", "~", ""):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        pass
    return t


def _strip_comment(line: str) -> str:
    out, quote = [], None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def parse_yaml_subset(text: str) -> dict:
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if body.startswith("- "):
            raise ValueError(f"config.yaml:{lineno}: block sequences are not supported "
                             f"(use inline [a, b]); got {body!r}")
        if ":" not in body:
            raise ValueError(f"config.yaml:{lineno}: unparseable line {body!r}")
        key, _, rest = body.partition(":")
        key = key.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise ValueError(f"config.yaml:{lineno}: bad indentation")
        parent = stack[-1][1]
        if rest.strip() == "":
            child: dict = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(rest)
    return root


def load_yaml(path: str) -> dict:
    with open(path) as f:
        text = f.read()
    try:
        import yaml  # type: ignore
    except ImportError:
        return parse_yaml_subset(text)
    return yaml.safe_load(text)


# ---------------------------------------------------------------- typed view

@dataclass(frozen=True)
class SignalConfig:
    despike_n: int
    despike_m: int
    haircut_f: int
    entry_cost_max_cents: float
    gap_filter_enabled: bool
    gap_filter_max_f: int
    gap_filter_requires_metar: bool
    metar_dissemination_lag_s: int
    min_market_volume: float


@dataclass(frozen=True)
class ErrorTripwireConfig:
    assumed_error_rate: float
    min_settled_fires: int
    halve_alpha: float
    stop_alpha: float


@dataclass(frozen=True)
class RiskConfig:
    per_fire_contracts: int
    per_city_day_contracts: int
    per_day_notional_usd: float | None
    daily_loss_breaker_usd: float
    max_signal_age_s: int
    daily_loss_breaker_degraded_usd: float
    micro_pilot_per_fire_contracts: int
    micro_pilot_total_notional_usd: float


@dataclass(frozen=True)
class KillSwitchConfig:
    halve_size_below: float
    stop_trading_below: float
    consecutive_weeks: int
    restore_consecutive_weeks: int
    baseline_weekly: tuple[float, ...]
    week_anchor: dt.date


@dataclass(frozen=True)
class Config:
    path: str
    sha256: str
    raw: dict
    mode: str
    signal: SignalConfig
    risk: RiskConfig
    kill_switch: KillSwitchConfig
    error_tripwire: ErrorTripwireConfig
    cities: dict[str, tuple[str, str]]
    env_overrides: tuple[str, ...] = ()
    """Tighten-only environment overrides applied on top of the hashed file, for the log."""

    @property
    def simulated(self) -> bool:
        """True when this configuration cannot place a real order, whatever else fails."""
        return self.mode in SIMULATED_MODES

    # --- convenience passthroughs (kept raw so nothing silently defaults) ---
    def get(self, *keys: str, default: Any = KeyError) -> Any:
        node: Any = self.raw
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                if default is KeyError:
                    raise KeyError(f"config missing {'.'.join(keys)}")
                return default
            node = node[k]
        return node

    @property
    def station_to_series(self) -> dict[str, str]:
        return {sta: series for series, (sta, _tz) in self.cities.items()}

    @property
    def station_tz(self) -> dict[str, str]:
        return {sta: tz for _series, (sta, tz) in self.cities.items()}

    def city_day(self, station: str, when: dt.datetime) -> str:
        """The calendar day Kalshi settles this city's market on."""
        mode = self.get("boundaries", "city_day_tz", default="local")
        if mode != "local":
            zone = zoneinfo.ZoneInfo(mode)
        else:
            tz = self.station_tz.get(station)
            if tz is None:
                raise KeyError(f"no timezone configured for station {station!r}")
            zone = zoneinfo.ZoneInfo(tz)
        return when.astimezone(zone).date().isoformat()

    def portfolio_day(self, when: dt.datetime) -> str:
        """One clock for portfolio-wide daily limits across 20 cities."""
        zone = zoneinfo.ZoneInfo(self.get("boundaries", "portfolio_day_tz"))
        return when.astimezone(zone).date().isoformat()


MODES = ("demo", "paper", "micro_pilot", "live", "replay")
"""Every mode the bot can be in.

  demo        full pipeline, simulated execution, no credentials required. THE DEFAULT.
  paper       Phase 0 mode: journal the intent, invent no fill.
  micro_pilot real orders, hard-capped at 5 contracts and $250 lifetime notional.
  live        the pilot at the frozen cap. Gated by wxbot/arming.py; off by default.
  replay      the frozen backtest, driven by wxbot/replay.py.
"""
SIMULATED_MODES = ("demo", "paper", "replay")


def load(path: str = "config.yaml", mode: str | None = None,
         env_overrides: bool = True) -> Config:
    """Load, hash and validate the frozen configuration.

    The sha256 is of the file on disk, before any environment override, because that is
    the number PRECOMMIT.md's addenda are written against. Overrides are recorded
    separately in `env_overrides` and logged at start-up -- and they may only tighten a
    limit (see wxbot/env.py).
    """
    path = os.path.abspath(os.path.expanduser(path))
    raw = load_yaml(path)
    applied: list[str] = []
    if env_overrides:
        refuse_inline_secrets()
        env_mode = os.environ.get("TRADING_MODE", "").strip()
        if env_mode:
            raw["mode"] = env_mode
            applied.append(f"TRADING_MODE -> mode={env_mode}")
        applied += apply_path_overrides(raw)
        applied += apply_overrides(raw)
    if mode:
        raw["mode"] = mode
    s, r, k = raw["signal"], raw["risk"], raw["kill_switch"]
    b = raw["boundaries"]
    mp = r["micro_pilot"]
    cfg = Config(
        path=path,
        sha256=file_sha256(path),
        raw=raw,
        mode=raw["mode"],
        signal=SignalConfig(
            despike_n=int(s["despike_n"]),
            despike_m=int(s["despike_m"]),
            haircut_f=int(s["haircut_f"]),
            entry_cost_max_cents=float(s["entry_cost_max_cents"]),
            gap_filter_enabled=bool(s["gap_filter_enabled"]),
            gap_filter_max_f=int(s["gap_filter_max_f"]),
            gap_filter_requires_metar=bool(s["gap_filter_requires_metar"]),
            metar_dissemination_lag_s=int(s["metar_dissemination_lag_s"]),
            min_market_volume=float(s["min_market_volume"]),
        ),
        risk=RiskConfig(
            per_fire_contracts=int(r["per_fire_contracts"]),
            per_city_day_contracts=int(r["per_city_day_contracts"]),
            per_day_notional_usd=(None if r["per_day_notional_usd"] is None
                                  else float(r["per_day_notional_usd"])),
            daily_loss_breaker_usd=float(r["daily_loss_breaker_usd"]),
            max_signal_age_s=int(r["max_signal_age_s"]),
            daily_loss_breaker_degraded_usd=float(r["daily_loss_breaker_degraded_usd"]),
            micro_pilot_per_fire_contracts=int(mp["per_fire_contracts"]),
            micro_pilot_total_notional_usd=float(mp["total_notional_usd"]),
        ),
        kill_switch=KillSwitchConfig(
            halve_size_below=float(k["halve_size_below"]),
            stop_trading_below=float(k["stop_trading_below"]),
            consecutive_weeks=int(k["consecutive_weeks"]),
            restore_consecutive_weeks=int(k.get("restore_consecutive_weeks",
                                                k["consecutive_weeks"])),
            baseline_weekly=tuple(float(x) for x in k["baseline_weekly"]),
            week_anchor=dt.date.fromisoformat(str(b["kill_switch_week_anchor"])),
        ),
        error_tripwire=ErrorTripwireConfig(
            assumed_error_rate=float(raw["error_tripwire"]["assumed_error_rate"]),
            min_settled_fires=int(raw["error_tripwire"]["min_settled_fires"]),
            halve_alpha=float(raw["error_tripwire"]["halve_alpha"]),
            stop_alpha=float(raw["error_tripwire"]["stop_alpha"]),
        ),
        cities={series: (v[0], v[1]) for series, v in raw["cities"].items()},
        env_overrides=tuple(applied),
    )
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    s = cfg.signal
    if not (1 <= s.despike_n <= s.despike_m):
        raise ValueError("despike_n must be in 1..despike_m")
    if not (0 < s.entry_cost_max_cents < 100):
        raise ValueError("entry_cost_max_cents must be inside (0,100)")
    if s.haircut_f < 0:
        raise ValueError("haircut must be >= 0")
    if cfg.mode not in MODES:
        raise ValueError(f"unknown mode {cfg.mode!r}; expected one of {', '.join(MODES)}")
    k = cfg.kill_switch
    if not (0 < k.stop_trading_below <= k.halve_size_below < 1):
        raise ValueError("kill-switch thresholds must satisfy 0 < stop <= halve < 1")
    if not cfg.cities:
        raise ValueError("no cities configured")
    for series, (sta, tz) in cfg.cities.items():
        if not sta or not tz:
            raise ValueError(f"city {series} missing station or tz")
        try:
            zoneinfo.ZoneInfo(tz)
        except Exception as e:                                    # noqa: BLE001
            raise ValueError(f"city {series} has an unusable timezone {tz!r}: {e}") from None
    zoneinfo.ZoneInfo(cfg.get("boundaries", "portfolio_day_tz"))   # assert it resolves
    if k.restore_consecutive_weeks < 1 or k.consecutive_weeks < 1:
        raise ValueError("kill-switch week counts must be >= 1")

    # Portfolio limits have to be consistent with the per-fire cap, or one of them is dead
    # code. Both of these were live misconfigurations at some point today.
    r = cfg.risk
    two_full_losses = 2 * r.per_fire_contracts * 0.65      # a 65c entry, twice, total loss
    if r.daily_loss_breaker_usd < two_full_losses:
        raise ValueError(
            f"daily_loss_breaker_usd {r.daily_loss_breaker_usd} would trip on two ordinary "
            f"losses at per_fire_contracts={r.per_fire_contracts} (~${two_full_losses:,.0f}). "
            f"A circuit breaker calibrated to ordinary variance is a stop button.")
    e = cfg.error_tripwire
    if not (0 < e.assumed_error_rate < 1):
        raise ValueError("error_tripwire.assumed_error_rate must be inside (0,1)")
    if not (0 < e.stop_alpha <= e.halve_alpha < 1):
        raise ValueError("error_tripwire alphas must satisfy 0 < stop <= halve < 1")
    if r.daily_loss_breaker_degraded_usd < r.daily_loss_breaker_usd:
        raise ValueError(
            "daily_loss_breaker_degraded_usd must be at least the realised-P&L threshold: "
            "the fallback reads committed capital, which is a larger number for the same day")
    if r.per_day_notional_usd is not None and r.per_day_notional_usd < r.daily_loss_breaker_usd:
        raise ValueError(
            f"per_day_notional_usd {r.per_day_notional_usd} is below daily_loss_breaker_usd "
            f"{r.daily_loss_breaker_usd}: while the breaker reads committed capital, the "
            f"notional cap would always bind first and the breaker could never fire.")
