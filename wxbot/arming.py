"""Live-trading arming. Five independent locks, all of which must be open.

`LIVE=true` is not a safety mechanism -- it is one typo away from a real order, it
survives in a shell history, and it says nothing about whether the system was working when
it was set. So arming live trading requires all five of:

  1. `mode: live` in the resolved configuration (or `--mode live`)
  2. `LIVE_TRADING_ENABLED=true` in the environment, exactly that string
  3. a valid arming token: written by a human running `run.py arm-live`, bound to the
     sha256 of the frozen config, and expiring on a clock
  4. no halt file (`run.py halt` writes one; it is the emergency stop)
  5. credentials resolvable for the production exchange

The token binds to the config hash on purpose: arming is a statement about a specific
frozen configuration, so editing config.yaml disarms live trading. It expires on purpose
too -- an arming that outlives the operator's attention is a `LIVE=true` with extra steps.
"""
from __future__ import annotations

import datetime as dt
import json
import os

from .env import env_bool
from .util import now_utc

ARM_FILE = "state/live-arm.json"
HALT_FILE = "state/HALT"
DEFAULT_ARM_HOURS = 12
MAX_ARM_HOURS = 72


class ArmingError(RuntimeError):
    pass


def _path(cfg, key: str, default: str) -> str:
    return os.path.abspath(os.path.expanduser(cfg.get("live", key, default=default)))


def arm_path(cfg) -> str:
    return _path(cfg, "arm_file", ARM_FILE)


def halt_path(cfg) -> str:
    return _path(cfg, "halt_file", HALT_FILE)


# ------------------------------------------------------------------ halt (kill switch)

def halted(cfg) -> tuple[bool, str]:
    """The emergency stop. A file, because a file survives a crash, a restart, a full
    disk and an operator who cannot reach the process -- and because `ls` is a status
    check anybody can run."""
    p = halt_path(cfg)
    if not os.path.exists(p):
        return False, ""
    try:
        with open(p) as f:
            return True, f.read().strip()[:400] or "halt file present"
    except OSError as e:                                          # noqa: BLE001
        return True, f"halt file present but unreadable ({e})"


def halt(cfg, reason: str = "operator halt") -> str:
    p = halt_path(cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(f"{now_utc().isoformat()} {reason}\n")
    return p


def resume(cfg) -> bool:
    p = halt_path(cfg)
    if os.path.exists(p):
        os.remove(p)
        return True
    return False


# ------------------------------------------------------------------ arming token

def read_token(cfg) -> dict | None:
    p = arm_path(cfg)
    if not os.path.exists(p):
        return None
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_token(cfg, hours: float, operator: str, preflight: dict,
                note: str = "") -> dict:
    if not (0 < hours <= MAX_ARM_HOURS):
        raise ArmingError(f"arming window must be in (0, {MAX_ARM_HOURS}] hours")
    now = now_utc()
    tok = {
        "armed_at": now.isoformat(),
        "expires_at": (now + dt.timedelta(hours=hours)).isoformat(),
        "config_sha256": cfg.sha256,
        "config_path": cfg.path,
        "operator": operator,
        "note": note,
        "preflight": preflight,
    }
    p = arm_path(cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tok, f, indent=2)
    os.chmod(p, 0o600)
    return tok


def disarm(cfg) -> bool:
    p = arm_path(cfg)
    if os.path.exists(p):
        os.remove(p)
        return True
    return False


def token_state(cfg, as_of: dt.datetime | None = None) -> tuple[bool, str]:
    """(valid, why). `why` is always populated, including on success."""
    tok = read_token(cfg)
    if tok is None:
        return False, f"no arming token at {arm_path(cfg)} (run: run.py arm-live)"
    sha = tok.get("config_sha256")
    if sha != cfg.sha256:
        return False, (f"arming token is bound to config {str(sha)[:12]} but the running "
                       f"config is {cfg.sha256[:12]}: re-run preflight and re-arm")
    try:
        expires = dt.datetime.fromisoformat(tok["expires_at"])
    except (KeyError, ValueError):
        return False, "arming token has no readable expiry"
    now = as_of or now_utc()
    if expires <= now:
        return False, f"arming token expired at {expires.isoformat()}"
    mins = (expires - now).total_seconds() / 60
    return True, (f"armed by {tok.get('operator', '?')} at {tok.get('armed_at')}, "
                  f"{mins:.0f} min remaining")


# ------------------------------------------------------------------ the gate

def live_gate(cfg, mode: str, can_trade: bool) -> tuple[bool, list[str], list[str]]:
    """(open, passed, blocked). Never raises: callers decide what a closed gate means."""
    passed: list[str] = []
    blocked: list[str] = []

    (passed if mode == "live" else blocked).append(
        f"mode={mode}" + ("" if mode == "live" else " (live requires mode=live)"))

    if env_bool("LIVE_TRADING_ENABLED"):
        passed.append("LIVE_TRADING_ENABLED=true")
    else:
        blocked.append("LIVE_TRADING_ENABLED is not exactly 'true'")

    ok, why = token_state(cfg)
    (passed if ok else blocked).append(f"arming token: {why}")

    is_halted, reason = halted(cfg)
    if is_halted:
        blocked.append(f"HALT file present: {reason}")
    else:
        passed.append("no halt file")

    if can_trade:
        passed.append("production credentials resolved")
    else:
        blocked.append("no production credentials (KALSHI_KEY_ID / KALSHI_PRIVATE_KEY_PATH)")

    return (not blocked), passed, blocked
