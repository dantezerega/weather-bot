"""Configuration is the safety boundary, so it has to fail closed.

Two properties are tested here. First: an environment variable may tighten a frozen limit
and may never loosen one, because config.yaml's sha256 is what every order is logged
against and a machine-local loosening would be invisible in that record. Second: live mode
cannot start without the credentials it needs -- not "starts and then errors on the first
order", but refuses at construction.
"""
from __future__ import annotations

import dataclasses
import os

import pytest

from wxbot import arming
from wxbot import config as cfgmod
from wxbot.env import apply_overrides, env_bool, load_dotenv, refuse_inline_secrets
from wxbot.kalshi import KalshiClient, KalshiError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ------------------------------------------------------------------ .env

def test_dotenv_does_not_override_the_real_environment(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text("TRADING_MODE=live\nDASHBOARD_PORT=9999\n")
    monkeypatch.setenv("TRADING_MODE", "demo")
    load_dotenv(str(p))
    assert os.environ["TRADING_MODE"] == "demo"      # the shell wins
    assert os.environ["DASHBOARD_PORT"] == "9999"    # the file fills the gap


def test_dotenv_handles_quotes_comments_and_export(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text('# a comment\nexport A="one"\nB=\'two\'\n\nC=three # not stripped\n')
    for k in "ABC":
        monkeypatch.delenv(k, raising=False)
    load_dotenv(str(p))
    assert os.environ["A"] == "one" and os.environ["B"] == "two"


def test_missing_dotenv_is_not_an_error(tmp_path):
    assert load_dotenv(str(tmp_path / "nope")) == 0


def test_a_key_value_in_the_environment_is_refused(monkeypatch):
    """The loader wants a path. A PEM in the environment is visible to `ps e`, to every
    child process and to any crash dump, so it is an error, not a convenience."""
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----")
    with pytest.raises(ValueError) as e:
        refuse_inline_secrets()
    assert "KALSHI_PRIVATE_KEY_PATH" in str(e.value) and "rotate" in str(e.value)


def test_only_the_exact_string_is_true(monkeypatch):
    for v, want in [("true", True), ("True", False), ("TRUE", False), ("1", False),
                    ("yes", False), ("", False), (" true ", True)]:
        monkeypatch.setenv("X", v)
        assert env_bool("X") is want, v


# ------------------------------------------------------------------ tighten only

@pytest.mark.parametrize("var,path,tighter,looser", [
    ("MAX_CONTRACTS_PER_SIGNAL", ("risk", "per_fire_contracts"), "10", "500"),
    ("MAX_CITY_DAY_CONTRACTS", ("risk", "per_city_day_contracts"), "100", "5000"),
    ("MAX_DAILY_NOTIONAL", ("risk", "per_day_notional_usd"), "100", "50000"),
    ("MAX_DAILY_LOSS", ("risk", "daily_loss_breaker_usd"), "50", "5000"),
    ("STALE_SIGNAL_SECONDS", ("risk", "max_signal_age_s"), "30", "3600"),
])
def test_overrides_may_tighten_but_never_loosen(cfg, monkeypatch, var, path, tighter, looser):
    raw = {"risk": dict(cfg.raw["risk"])}
    monkeypatch.setenv(var, tighter)
    applied = apply_overrides(raw)
    assert applied and float(raw[path[0]][path[1]]) == float(tighter)

    raw = {"risk": dict(cfg.raw["risk"])}
    monkeypatch.setenv(var, looser)
    with pytest.raises(ValueError) as e:
        apply_overrides(raw)
    assert "would loosen" in str(e.value) and "config.yaml" in str(e.value)


def test_a_tightened_limit_actually_binds(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_CONTRACTS_PER_SIGNAL", "7")
    tight = cfgmod.load(os.path.join(ROOT, "config.yaml"), mode="demo")
    assert tight.risk.per_fire_contracts == 7
    assert any("MAX_CONTRACTS_PER_SIGNAL" in o for o in tight.env_overrides)


def test_overrides_are_recorded_for_the_log_not_folded_into_the_hash(cfg, monkeypatch):
    monkeypatch.setenv("MAX_DAILY_LOSS", "150")
    tight = cfgmod.load(os.path.join(ROOT, "config.yaml"))
    assert tight.sha256 == cfg.sha256, "the hash names the file, not the environment"
    assert tight.risk.daily_loss_breaker_usd == 150.0
    assert tight.env_overrides


def test_a_tightening_that_breaks_an_invariant_is_still_refused(monkeypatch):
    """Tighter is not automatically safer. A $25 loss breaker against a 50-contract cap
    trips on two ordinary losses, which is a stop button wearing a circuit breaker's
    name -- the existing validator catches it whether the number came from the file or
    from the environment."""
    monkeypatch.setenv("MAX_DAILY_LOSS", "25")
    with pytest.raises(ValueError) as e:
        cfgmod.load(os.path.join(ROOT, "config.yaml"))
    assert "two ordinary losses" in str(e.value)


def test_trading_mode_env_selects_the_mode(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "paper")
    assert cfgmod.load(os.path.join(ROOT, "config.yaml")).mode == "paper"


def test_an_unknown_mode_is_refused(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "yolo")
    with pytest.raises(ValueError) as e:
        cfgmod.load(os.path.join(ROOT, "config.yaml"))
    assert "unknown mode" in str(e.value)


def test_the_shipped_default_mode_is_demo():
    """The one that matters. Whatever else is true of a fresh checkout, it is not live."""
    fresh = cfgmod.load(os.path.join(ROOT, "config.yaml"), env_overrides=False)
    assert fresh.mode == "demo" and fresh.simulated is True


# ------------------------------------------------------------------ credentials

def test_live_mode_will_not_start_without_credentials(cfg, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH", raising=False)
    with pytest.raises(KalshiError) as e:
        KalshiClient.from_config(cfg, trading=True)
    assert "KALSHI_KEY_ID" in str(e.value)


def test_half_a_credential_is_no_credential(cfg, monkeypatch):
    monkeypatch.setenv("KALSHI_KEY_ID", "k")
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH", raising=False)
    with pytest.raises(KalshiError):
        KalshiClient.from_config(cfg, trading=True)


def test_demo_mode_needs_no_credentials_at_all(cfg, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH", raising=False)
    c = KalshiClient.from_config(dataclasses.replace(cfg, mode="demo"))
    assert c.can_trade is False and c.allow_orders is False


# ------------------------------------------------------------------ the gate summary

def test_live_gate_names_every_lock(cfg, tmp_path, monkeypatch):
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"arm_file": str(tmp_path / "a.json"),
                                                        "halt_file": str(tmp_path / "H")}})
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)
    open_, passed, blocked = arming.live_gate(live, "demo", can_trade=False)
    assert open_ is False
    joined = " | ".join(blocked)
    for expected in ("live requires mode=live", "LIVE_TRADING_ENABLED",
                     "arming token", "credentials"):
        assert expected in joined


def test_halt_is_a_file_so_it_survives_a_crash(cfg, tmp_path):
    live = dataclasses.replace(cfg, raw={**cfg.raw,
                                         "live": {"halt_file": str(tmp_path / "HALT"),
                                                  "arm_file": str(tmp_path / "a.json")}})
    assert arming.halted(live)[0] is False
    p = arming.halt(live, "because I said so")
    assert os.path.exists(p)
    halted, why = arming.halted(live)
    assert halted and "because I said so" in why
    assert arming.resume(live) is True
    assert arming.halted(live)[0] is False
    assert arming.resume(live) is False


def test_halting_also_disarms_live(cfg, tmp_path):
    """Pulling the stop should not leave a live arming valid behind it."""
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"halt_file": str(tmp_path / "HALT"),
                                                        "arm_file": str(tmp_path / "a.json")}})
    arming.write_token(live, 1.0, "test", {})
    assert arming.token_state(live)[0] is True
    import run
    run.main(["halt", "--config", os.path.join(ROOT, "config.yaml")])   # writes repo halt
    arming.halt(live, "cli")
    arming.disarm(live)
    assert arming.token_state(live)[0] is False
    arming.resume(live)
    run.main(["resume", "--config", os.path.join(ROOT, "config.yaml")])
