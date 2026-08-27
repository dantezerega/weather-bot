"""Start, stop and inspect the trading process — from the CLI or from Discord.

**The rule this module exists to enforce: a remote control can start a simulation and can
always stop, but can never start real-money trading.** `start()` refuses any mode that is
not in `config.SIMULATED_MODES`, and `set_mode()` refuses to write one into the
environment file. Arming live needs an SSH session, an unexpired token bound to the config
hash, and `LIVE_TRADING_ENABLED=true` — none of which is reachable from a chat message.

That asymmetry is deliberate. The Discord bot token is a bearer credential in a chat
service; if it leaks, the worst outcome should be someone starting a paper trader and
halting a real one. Both are recoverable. "Someone with the bot token started live
trading" is not.

Two backends, auto-detected:

  systemd     the VPS. `systemctl start|stop|is-active weathertest-trader`, restart-on-
              crash, logs in journald. Mode comes from /etc/weathertest/env.
  subprocess  a laptop with no systemd. Child process, pidfile, output to a log file.
              Same interface, no supervision -- it is for demoing, not for running a pilot.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time

from .config import SIMULATED_MODES
from .util import now_utc

UNIT = os.environ.get("WX_SYSTEMD_UNIT", "weathertest-trader")
ENV_FILE = os.environ.get("WX_ENV_FILE_SYSTEM", "/etc/weathertest/env")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ControlError(RuntimeError):
    pass


def have_systemd() -> bool:
    return bool(shutil.which("systemctl")) and os.path.isdir("/run/systemd/system")


def _run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(cmd)}: timed out after {timeout:.0f}s"


class TraderControl:
    def __init__(self, cfg, unit: str = UNIT, env_file: str = ENV_FILE,
                 repo: str = REPO, force_backend: str | None = None) -> None:
        self.cfg = cfg
        self.unit = unit
        self.env_file = env_file
        self.repo = repo
        self.backend = force_backend or ("systemd" if have_systemd() else "subprocess")
        state = os.path.dirname(os.path.abspath(os.path.expanduser(
            cfg.get("storage", "status_path", default="state/status.json"))))
        self.pidfile = os.path.join(state, "trader.pid")
        self.outfile = os.path.join(
            os.path.abspath(os.path.expanduser(
                cfg.get("storage", "log_dir", default="logs"))), "trader.out")

    # ------------------------------------------------------------------ mode
    def resolved_mode(self) -> str:
        """What the trader would start in right now."""
        return (os.environ.get("TRADING_MODE") or self.cfg.mode or "demo").strip()

    def set_mode(self, mode: str) -> str:
        """Rewrite TRADING_MODE in the systemd environment file. SIMULATED MODES ONLY.

        A remote control that could write `live` here would have turned the five-lock gate
        into a four-lock gate the moment somebody also set LIVE_TRADING_ENABLED once.
        """
        if mode not in SIMULATED_MODES or mode == "replay":
            raise ControlError(
                f"refusing to set mode={mode!r} remotely. Only {', '.join(m for m in SIMULATED_MODES if m != 'replay')} "
                f"can be selected this way; real-money modes are set by editing "
                f"{self.env_file} over SSH, and live additionally needs an arming token.")
        if not os.path.exists(self.env_file):
            raise ControlError(f"{self.env_file} does not exist (not a systemd deployment); "
                               f"pass the mode to start() instead")
        with open(self.env_file) as f:
            lines = f.read().splitlines()
        out, seen = [], False
        for line in lines:
            if line.strip().startswith("TRADING_MODE="):
                out.append(f"TRADING_MODE={mode}")
                seen = True
            else:
                out.append(line)
        if not seen:
            out.append(f"TRADING_MODE={mode}")
        tmp = self.env_file + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o640)
        os.replace(tmp, self.env_file)
        return mode

    # ------------------------------------------------------------------ state
    def _pid(self) -> int | None:
        try:
            with open(self.pidfile) as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            return None
        try:
            os.kill(pid, 0)
        except (OSError, ProcessLookupError):
            return None
        return pid

    def is_active(self) -> tuple[bool, str]:
        if self.backend == "systemd":
            rc, out = _run(["systemctl", "is-active", self.unit])
            return rc == 0 and out == "active", out or "unknown"
        pid = self._pid()
        return (pid is not None), (f"pid {pid}" if pid else "not running")

    # ------------------------------------------------------------------ start
    def start(self, mode: str | None = None) -> str:
        """Start the trader. Refuses any mode that could place a real order."""
        target = (mode or self.resolved_mode()).strip()
        if target not in SIMULATED_MODES or target == "replay":
            raise ControlError(
                f"refusing to start mode={target!r} from a remote control: it can place "
                f"real orders. Start it from an SSH session on the host "
                f"(`systemctl start {self.unit}`), and note that live additionally "
                f"requires `run.py arm-live`.")
        active, detail = self.is_active()
        if active:
            return f"already running ({detail}) in {self.resolved_mode().upper()}"

        if self.backend == "systemd":
            if mode and mode != self.resolved_mode():
                self.set_mode(mode)
            rc, out = _run(["systemctl", "start", self.unit])
            if rc != 0:
                raise ControlError(f"systemctl start {self.unit} failed: {out}")
            time.sleep(1.5)
            active, detail = self.is_active()
            return (f"started {self.unit} in {target.upper()} ({detail})" if active
                    else f"systemctl accepted the start but the unit is {detail}")

        os.makedirs(os.path.dirname(self.pidfile), exist_ok=True)
        os.makedirs(os.path.dirname(self.outfile), exist_ok=True)
        env = {**os.environ, "TRADING_MODE": target}
        with open(self.outfile, "a") as log:
            log.write(f"\n=== {now_utc().isoformat()} start {target} ===\n")
            log.flush()
            proc = subprocess.Popen(
                [sys.executable, os.path.join(self.repo, "run.py"), "trade"],
                cwd=self.repo, env=env, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        with open(self.pidfile, "w") as f:
            f.write(str(proc.pid))
        time.sleep(1.0)
        if proc.poll() is not None:
            raise ControlError(f"trader exited immediately with code {proc.returncode}; "
                               f"see {self.outfile}")
        return f"started {target.upper()} as pid {proc.pid} (no supervision: {self.outfile})"

    # ------------------------------------------------------------------ stop
    def stop(self, halt: bool = True, reason: str = "stopped via remote control") -> str:
        """Halt file first, then stop the process.

        The order matters. The halt file takes effect on the next risk decision without a
        restart and survives one, so a stop that races a fill still refuses the order. The
        process stop is the second layer, not the first.
        """
        from . import arming
        notes = []
        if halt:
            arming.halt(self.cfg, reason)
            if arming.disarm(self.cfg):
                notes.append("live arming token removed")
            notes.append("halt file written (no order can be approved in any mode)")

        if self.backend == "systemd":
            rc, out = _run(["systemctl", "stop", self.unit])
            notes.append(f"systemctl stop {self.unit}: "
                         + ("ok" if rc == 0 else f"failed: {out}"))
        else:
            pid = self._pid()
            if pid is None:
                notes.append("no trader process was running")
            else:
                try:
                    os.kill(pid, signal.SIGTERM)
                    for _ in range(40):
                        time.sleep(0.1)
                        if self._pid() is None:
                            break
                    notes.append(f"sent SIGTERM to pid {pid}")
                except OSError as e:                              # noqa: BLE001
                    notes.append(f"could not signal pid {pid}: {e}")
                if os.path.exists(self.pidfile):
                    os.remove(self.pidfile)
        return "; ".join(notes)

    def resume(self) -> str:
        """Clear the halt file. Does not start anything and does not arm live."""
        from . import arming
        cleared = arming.resume(self.cfg)
        return ("halt file removed; trading modes can approve orders again. "
                "Live stays disarmed." if cleared else "no halt file was present")

    # ------------------------------------------------------------------ logs
    def logs(self, lines: int = 20) -> str:
        lines = max(1, min(int(lines), 200))
        if self.backend == "systemd":
            rc, out = _run(["journalctl", "-u", self.unit, "-n", str(lines),
                            "--no-pager", "--output=cat"])
            if rc == 0 and out:
                return out
        # Fall back to the structured run log, which exists in both deployments and is
        # the same information journald would be carrying.
        log_dir = os.path.abspath(os.path.expanduser(
            self.cfg.get("storage", "log_dir", default="logs")))
        import glob
        import json
        files = sorted(glob.glob(os.path.join(log_dir, "run-*.jsonl")))
        if not files:
            return f"no journal for {self.unit} and no run-*.jsonl in {log_dir}"
        rows = []
        with open(files[-1]) as f:
            for raw in f.readlines()[-lines:]:
                try:
                    rec = json.loads(raw)
                    rows.append(f"[{rec.get('t', '')[11:19]}] {rec.get('summary', '')}")
                except ValueError:
                    continue
        return "\n".join(rows) or "(log file is empty)"
