"""Config is the contract with PRECOMMIT.md: the doc and the bot must not drift."""
from __future__ import annotations

import os

import pytest

from wxbot import config as cfgmod
from wxbot.config import parse_yaml_subset

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_frozen_numbers_match_precommit(cfg):
    """The frozen rule is unchanged. The two numbers PRECOMMIT's addendum A8 supersedes --
    the gap filter and the per-fire cap -- are asserted at their superseding values, so a
    silent drift back is still a test failure."""
    s = cfg.signal
    assert (s.despike_n, s.despike_m) == (3, 10)        # 3-of-10min despike
    assert s.haircut_f == 0                             # haircut 0
    assert s.entry_cost_max_cents == 85                 # entry cost < 85c
    assert s.gap_filter_max_f == -4                     # when enabled, the ceiling is frozen
    assert s.gap_filter_enabled is False                # SUPERSEDED: pilot is unfiltered
    assert cfg.risk.per_fire_contracts == 50            # SUPERSEDED: PRECOMMIT's 500 is the
                                                        # scale target, gated on booklog
    assert cfg.risk.per_city_day_contracts == 500       # PRECOMMIT, unchanged
    k = cfg.kill_switch
    assert (k.stop_trading_below, k.halve_size_below, k.consecutive_weeks) == (0.20, 0.24, 2)
    assert k.baseline_weekly == (0.26, 0.32, 0.31, 0.29, 0.27, 0.27, 0.32, 0.30, 0.29)
    assert cfg.risk.micro_pilot_per_fire_contracts == 5
    assert cfg.risk.micro_pilot_total_notional_usd == 250


def test_config_hash_is_the_file_hash(cfg):
    import hashlib
    with open(cfg.path, "rb") as f:
        assert cfg.sha256 == hashlib.sha256(f.read()).hexdigest()


def test_parser_matches_pyyaml_when_available(cfg):
    yaml = pytest.importorskip("yaml")
    with open(cfg.path) as f:
        text = f.read()
    assert parse_yaml_subset(text) == yaml.safe_load(text)


def test_parser_rejects_what_it_cannot_represent():
    with pytest.raises(ValueError):
        parse_yaml_subset("list:\n  - a\n  - b\n")
    with pytest.raises(ValueError):
        parse_yaml_subset("bare line without a colon\n")


def test_validation_rejects_broken_configs(cfg, tmp_path):
    import dataclasses
    bad = dataclasses.replace(cfg, signal=dataclasses.replace(cfg.signal, entry_cost_max_cents=120))
    with pytest.raises(ValueError):
        cfgmod.validate(bad)
    bad = dataclasses.replace(cfg, kill_switch=dataclasses.replace(cfg.kill_switch,
                                                                   stop_trading_below=0.5))
    with pytest.raises(ValueError):
        cfgmod.validate(bad)


def test_cities_cover_the_research_universe(cfg):
    stations = {sta for sta, _tz in cfg.cities.values()}
    assert len(cfg.cities) == 20
    assert {"NYC", "MDW", "PHL", "DEN", "AUS", "LAX", "MIA"} <= stations      # in-sample 7
    assert {"HOU", "OKC", "BOS", "PHX", "DCA", "SFO", "SAT", "SEA", "ATL",
            "DFW", "MSP", "LAS", "MSY"} <= stations                            # OOS 13
