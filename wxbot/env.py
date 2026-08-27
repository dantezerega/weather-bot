"""Environment variables: the only place a secret or an operator override enters.

Two rules, both enforced here rather than by convention:

1. **Credentials are never read from config.yaml.** They arrive as environment variables
   naming a key id and a *path* to a private key. Nothing in this repo, its logs or its
   journal ever holds a credential value.
2. **An operator override may only tighten a limit, never loosen it.** `config.yaml` is
   the frozen research configuration; an environment variable that raised a cap would
   silently un-freeze it on one machine and nowhere else. A looser value is refused with
   the frozen number named in the error, so the operator has to edit the frozen file --
   and change its sha256, which is logged with every order.

`load_dotenv` exists because the deployment ships a `.env` file and adding a dependency to
read four lines of `KEY=value` is not worth it.
"""
from __future__ import annotations

import os

# name -> (config path, direction). "min" means a smaller value is the safer one.
TIGHTEN_ONLY: dict[str, tuple[tuple[str, ...], str]] = {
    "MAX_CONTRACTS_PER_SIGNAL": (("risk", "per_fire_contracts"), "min"),
    "MAX_CITY_DAY_CONTRACTS": (("risk", "per_city_day_contracts"), "min"),
    "MAX_DAILY_NOTIONAL": (("risk", "per_day_notional_usd"), "min"),
    "MAX_DAILY_LOSS": (("risk", "daily_loss_breaker_usd"), "min"),
    "STALE_SIGNAL_SECONDS": (("risk", "max_signal_age_s"), "min"),
}

SECRET_ENV = ("KALSHI_PRIVATE_KEY", "KALSHI_API_SECRET", "KALSHI_SECRET")
"""Variables that would hold a key *value* rather than a path. Their presence is an
operator error worth refusing over: the loader wants a path, and a PEM in the process
environment leaks into `ps e`, crash dumps and any child process."""


def load_dotenv(path: str = ".env", override: bool = False) -> int:
    """Read `KEY=value` lines into os.environ. Missing file is not an error.

    Real environment wins over the file by default: a systemd unit's `Environment=` and an
    operator's `KALSHI_KEY_ID=... run.py` must not be overwritten by a stale checkout.
    """
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        return 0
    n = 0
    with open(path) as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            if override or key not in os.environ:
                os.environ[key] = val
                n += 1
    return n


def refuse_inline_secrets() -> None:
    """A private key belongs in a mode-600 file, named by KALSHI_PRIVATE_KEY_PATH."""
    for name in SECRET_ENV:
        if os.environ.get(name):
            raise ValueError(
                f"{name} is set. This project never takes a key *value* from the "
                f"environment -- set KALSHI_PRIVATE_KEY_PATH to a mode-600 PEM file "
                f"instead. Unset {name} and rotate that key: it has been in a process "
                f"environment.")


def env_str(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


def env_bool(name: str, default: bool = False) -> bool:
    """Only the exact string `true` is true. `1`, `yes` and `TRUE` are not, because the
    variable this gates is `LIVE_TRADING_ENABLED` and a near-miss should fail closed."""
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip() == "true"


def apply_path_overrides(raw: dict) -> list[str]:
    """Relocate state and logs without editing the hashed config.

    On a VPS the journals, the status snapshot, the arming token and the halt file belong
    on a persistent path that a `git pull` cannot reach -- but config.yaml's sha256 is the
    number every order is logged against, so the deployment must not rewrite it to say so.
    `WX_STATE_DIR` and `WX_LOG_DIR` move the files; the frozen numbers stay frozen.
    """
    applied: list[str] = []
    state = env_str("WX_STATE_DIR")
    if state:
        state = os.path.abspath(os.path.expanduser(state))
        storage = raw.setdefault("storage", {})
        for key, name in (("db_path", "wxbot.sqlite3"),
                          ("demo_db_path", "wxbot-demo.sqlite3"),
                          ("sim_db_path", "wxbot-sim.sqlite3"),
                          ("status_path", "status.json")):
            storage[key] = os.path.join(state, os.path.basename(storage.get(key) or name))
        live = raw.setdefault("live", {})
        live["arm_file"] = os.path.join(state, "live-arm.json")
        live["halt_file"] = os.path.join(state, "HALT")
        applied.append(f"WX_STATE_DIR -> journals, status, arming and halt under {state}")
    log_dir = env_str("WX_LOG_DIR")
    if log_dir:
        raw.setdefault("storage", {})["log_dir"] = os.path.abspath(
            os.path.expanduser(log_dir))
        applied.append(f"WX_LOG_DIR -> storage.log_dir={raw['storage']['log_dir']}")
    return applied


def _num(raw: str, current):
    return float(raw) if isinstance(current, float) else int(raw)


def apply_overrides(raw: dict) -> list[str]:
    """Apply TIGHTEN_ONLY environment overrides to a parsed config dict, in place.

    Returns the human-readable list of what was applied, for the run log. Raises on an
    override that would loosen a frozen limit.
    """
    applied: list[str] = []
    for name, (path, direction) in TIGHTEN_ONLY.items():
        val = env_str(name)
        if val is None:
            continue
        node = raw
        for k in path[:-1]:
            node = node.setdefault(k, {})
        key = path[-1]
        current = node.get(key)
        if current is None:
            # An unset frozen limit means "refuse to trade" (per_day_notional_usd); an
            # environment variable may set it, since anything is tighter than refusing
            # nothing -- but it may not un-set it.
            node[key] = float(val)
            applied.append(f"{name} -> {'.'.join(path)}={node[key]} (was unset)")
            continue
        new = _num(val, current)
        tighter = new <= current if direction == "min" else new >= current
        if not tighter:
            raise ValueError(
                f"{name}={new} would loosen the frozen limit {'.'.join(path)}={current}. "
                f"Environment overrides may only tighten. To raise a frozen limit, edit "
                f"config.yaml -- its sha256 is logged with every order.")
        if new != current:
            node[key] = new
            applied.append(f"{name} -> {'.'.join(path)}={new} (frozen {current})")
    return applied
