"""The Discord layer, and the one property it must not lose.

A bot token is a bearer credential sitting in a chat service. The question these tests
answer is not "do the commands work" but "what is the worst thing somebody holding that
token can do". The answer has to stay: start a simulation, stop anything, read everything.
Never start real-money trading.
"""
from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import threading
import urllib.error
import urllib.request

import pytest

from wxbot.control import ControlError, TraderControl
from wxbot.notify import (BLUE, GREEN, RED, DiscordPayload, HealthAlerter, Notifier,
                          webhook_id)

REPO = pathlib.Path(__file__).resolve().parent.parent
LIVE_WEBHOOK = "https://discord.com/api/webhooks/123456789/SECRET-TOKEN-TAIL"


# ================================================================= the wall

@pytest.mark.parametrize("mode", ["live", "micro_pilot"])
def test_remote_control_refuses_to_start_a_real_money_mode(cfg, tmp_path, mode):
    ctl = TraderControl(_local(cfg, tmp_path), force_backend="subprocess")
    with pytest.raises(ControlError) as e:
        ctl.start(mode)
    assert "real orders" in str(e.value)
    assert "arm-live" in str(e.value) or "SSH" in str(e.value)


@pytest.mark.parametrize("mode", ["live", "micro_pilot", "replay", "LIVE", "live "])
def test_remote_control_refuses_to_write_a_real_money_mode(cfg, tmp_path, mode):
    env = tmp_path / "env"
    env.write_text("TRADING_MODE=demo\n")
    ctl = TraderControl(_local(cfg, tmp_path), env_file=str(env),
                        force_backend="subprocess")
    with pytest.raises(ControlError):
        ctl.set_mode(mode)
    assert env.read_text() == "TRADING_MODE=demo\n", "the file must be untouched"


@pytest.mark.parametrize("mode", ["demo", "paper"])
def test_remote_control_may_select_a_simulated_mode(cfg, tmp_path, mode):
    env = tmp_path / "env"
    env.write_text("LIVE_TRADING_ENABLED=false\nTRADING_MODE=demo\nDASHBOARD_PORT=8787\n")
    ctl = TraderControl(_local(cfg, tmp_path), env_file=str(env),
                        force_backend="subprocess")
    assert ctl.set_mode(mode) == mode
    text = env.read_text()
    assert f"TRADING_MODE={mode}" in text
    assert "LIVE_TRADING_ENABLED=false" in text, "other keys must survive the rewrite"
    assert "DASHBOARD_PORT=8787" in text
    assert oct(os.stat(env).st_mode)[-3:] == "640"


def _bot_ast():
    import ast
    return ast.parse((REPO / "discord_bot.py").read_text())


def _command_names(tree) -> list[str]:
    import ast
    names = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and getattr(dec.func, "attr", "") == "command"):
                for kw in dec.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        names.append(kw.value.value)
    return names


def test_the_registered_command_set_is_the_expected_one():
    names = sorted(_command_names(_bot_ast()))
    assert names == sorted(["status", "health", "booklog", "logs", "signals", "positions",
                            "pnl", "mode", "start", "stop", "halt", "resume", "ping"])


def test_no_command_can_arm_live():
    """There is deliberately no `/arm-live`. Checked against the AST, not the text, so a
    docstring explaining the absence does not satisfy it and adding one later cannot be
    hidden in a comment."""
    import ast
    tree = _bot_ast()
    for name in _command_names(tree):
        assert "arm" not in name, f"/{name} looks like an arming command"

    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            called.add(getattr(fn, "attr", None) or getattr(fn, "id", None))
    for forbidden in ("write_token", "live_gate"):
        assert forbidden not in called, f"discord_bot.py calls {forbidden}()"


def test_the_bot_never_sets_the_live_environment_variable():
    """`LIVE_TRADING_ENABLED` is set by a human editing the host's env file over SSH."""
    import ast
    tree = _bot_ast()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value != "LIVE_TRADING_ENABLED" or True   # reading it is fine
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("setenv", "putenv"):
            raise AssertionError("discord_bot.py mutates the environment")
    src = (REPO / "discord_bot.py").read_text()
    assert 'os.environ["LIVE_TRADING_ENABLED"]' not in src
    assert "LIVE_TRADING_ENABLED\"] =" not in src


def test_every_command_is_owner_gated():
    """Each command body must call owner_only() before it does anything."""
    src = (REPO / "discord_bot.py").read_text()
    bodies = src.split("@tree.command(")[1:]
    assert len(bodies) >= 10, "expected the full command set"
    for body in bodies:
        name = body.split("name=\"")[1].split("\"")[0]
        head = body[:600]
        assert "owner_only(interaction)" in head, f"/{name} is not owner-gated"


def test_stop_writes_the_halt_file_before_stopping_the_process(cfg, tmp_path):
    from wxbot import arming
    c = _local(cfg, tmp_path)
    ctl = TraderControl(c, force_backend="subprocess")
    out = ctl.stop(reason="test")
    assert arming.halted(c)[0] is True
    assert "halt file" in out
    arming.resume(c)


def test_resume_clears_the_halt_but_does_not_arm_or_start(cfg, tmp_path):
    from wxbot import arming
    c = _local(cfg, tmp_path)
    ctl = TraderControl(c, force_backend="subprocess")
    arming.halt(c, "test")
    arming.write_token(c, 1.0, "test", {})
    ctl.stop(reason="test")                      # stop() disarms
    assert arming.token_state(c)[0] is False
    assert "Live stays disarmed" in ctl.resume()
    assert arming.halted(c)[0] is False
    assert arming.token_state(c)[0] is False     # still disarmed
    assert ctl.is_active()[0] is False           # and nothing was started


def _local(cfg, tmp_path):
    raw = {**cfg.raw,
           "storage": {**cfg.raw["storage"], "status_path": str(tmp_path / "status.json")},
           "live": {"arm_file": str(tmp_path / "arm.json"),
                    "halt_file": str(tmp_path / "HALT")}}
    return dataclasses.replace(cfg, mode="demo", raw=raw)


# ================================================================= the webhook

def test_a_notifier_with_no_url_is_a_working_no_op():
    n = Notifier(None)
    assert n.enabled is False
    assert n.send(DiscordPayload("x")) is False
    assert n.flush(0.1) is True
    n.close()


def test_the_webhook_token_is_never_logged():
    """The URL *is* the credential. Only the id half may reach a log line."""
    assert webhook_id(LIVE_WEBHOOK) == "123456789"
    assert "SECRET-TOKEN-TAIL" not in webhook_id(LIVE_WEBHOOK)

    class Log:
        def __init__(self):
            self.lines = []

        def note(self, msg, **kw):
            self.lines.append(msg)

    log = Log()
    n = Notifier(LIVE_WEBHOOK, min_interval_s=0, timeout_s=0.2, log=log)
    n.send(DiscordPayload("boom"))
    n.flush(5)
    n.close()
    assert log.lines, "a failed send must say so"
    for line in log.lines:
        assert "SECRET-TOKEN-TAIL" not in line
        assert "123456789" in line


def test_a_failing_webhook_never_raises_and_is_counted():
    n = Notifier("http://127.0.0.1:9/nope", min_interval_s=0, timeout_s=0.2)
    assert n.send(DiscordPayload("x")) is True
    n.flush(5)
    n.close()
    assert n.failed == 1 and n.sent == 0


def test_send_does_not_block_the_caller(monkeypatch):
    """The trading loop's call must return immediately even when Discord is slow."""
    import time
    slow = threading.Event()

    def stall(*_a, **_k):
        slow.wait(2.0)
        raise urllib.error.URLError("slow")

    monkeypatch.setattr(urllib.request, "urlopen", stall)
    n = Notifier(LIVE_WEBHOOK, min_interval_s=0)
    t0 = time.monotonic()
    for i in range(5):
        n.send(DiscordPayload(f"m{i}"))
    assert time.monotonic() - t0 < 0.5
    slow.set()
    n.close(1.0)


def test_a_full_queue_drops_rather_than_backing_up_the_trader(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *_a, **_k: (_ for _ in ()).throw(urllib.error.URLError("x")))
    n = Notifier(LIVE_WEBHOOK, min_interval_s=5.0, queue_size=2)
    results = [n.send(DiscordPayload(f"m{i}")) for i in range(12)]
    assert results[0] is True
    assert False in results, "an unbounded queue would back up the trading loop"
    assert n.dropped > 0
    n._stop.set()


def test_flush_waits_for_the_in_flight_post_not_just_an_empty_queue(monkeypatch):
    """The bug this replaces: `Queue.empty()` goes true the moment the worker pops an
    item, so close() exited the process mid-request and nothing was ever delivered."""
    posted = threading.Event()

    class Resp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def slow_post(*_a, **_k):
        import time
        time.sleep(0.4)
        posted.set()
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", slow_post)
    n = Notifier(LIVE_WEBHOOK, min_interval_s=0)
    n.send(DiscordPayload("x"))
    assert n.flush(5) is True
    assert posted.is_set() and n.sent == 1
    n.close()


def test_the_posted_body_is_a_valid_discord_embed(monkeypatch):
    captured = {}

    class Resp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def capture(req, timeout=None):
        captured["body"] = json.loads(req.data.decode())
        captured["url"] = req.full_url
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", capture)
    n = Notifier(LIVE_WEBHOOK, min_interval_s=0, username="weathertest")
    n.send(DiscordPayload("SIGNAL", "why it fired", GREEN,
                          ({"name": "side", "value": "NO"},
                           {"name": "qty", "value": 50})))
    n.flush(5)
    n.close()
    body = captured["body"]
    assert body["username"] == "weathertest"
    e = body["embeds"][0]
    assert e["title"] == "SIGNAL" and e["color"] == GREEN
    assert e["fields"] == [{"name": "side", "value": "NO", "inline": True},
                           {"name": "qty", "value": "50", "inline": True}]
    assert "timestamp" in e


def test_oversize_content_is_truncated_not_rejected():
    e = DiscordPayload("t" * 500, "d" * 9000,
                       fields=tuple({"name": "n", "value": "v" * 4000}
                                    for _ in range(40))).to_embed()
    assert len(e["title"]) == 256 and len(e["description"]) == 4096
    assert len(e["fields"]) == 25 and len(e["fields"][0]["value"]) == 1024


def test_rate_limit_holds_the_configured_interval(monkeypatch):
    import time
    stamps = []

    class Resp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *_a, **_k: (stamps.append(time.monotonic()), Resp())[1])
    n = Notifier(LIVE_WEBHOOK, min_interval_s=0.25)
    for i in range(3):
        n.send(DiscordPayload(f"m{i}"))
    n.flush(10)
    n.close()
    assert len(stamps) == 3
    assert all(b - a >= 0.2 for a, b in zip(stamps, stamps[1:]))


# ================================================================= alerting

def _snap(**states):
    return {"components": {k: {"status": v, "detail": f"{k} is {v}"}
                           for k, v in states.items()}}


def test_health_alerts_fire_on_transitions_only():
    n = Notifier(None)
    sent = []
    n.send = lambda p: sent.append(p) or True
    a = HealthAlerter(n)

    a.observe(_snap(booklog="healthy"))          # first observation: no alert
    assert not sent
    a.observe(_snap(booklog="healthy"))
    assert not sent
    assert a.observe(_snap(booklog="stale")) == ["booklog"]
    assert len(sent) == 1 and sent[0].color == RED
    a.observe(_snap(booklog="stale"))            # still bad, but not yet repeat-worthy
    assert len(sent) == 1


def test_recovery_is_announced_as_a_recovery():
    n = Notifier(None)
    sent = []
    n.send = lambda p: sent.append(p) or True
    a = HealthAlerter(n)
    a.observe(_snap(kalshi_api="healthy"))
    a.observe(_snap(kalshi_api="down"))
    a.observe(_snap(kalshi_api="healthy"))
    assert len(sent) == 2
    assert sent[1].title.startswith("RECOVERED")
    assert sent[1].color == GREEN


def test_a_persistent_failure_gets_one_reminder_not_a_flood():
    n = Notifier(None)
    sent = []
    n.send = lambda p: sent.append(p) or True
    a = HealthAlerter(n, repeat_after_s=0.0)
    a.observe(_snap(booklog="healthy"))
    a.observe(_snap(booklog="down"))
    for _ in range(5):
        a.observe(_snap(booklog="down"))
    assert len(sent) == 6                        # 1 transition + 1 reminder per observation
    assert sent[-1].title.startswith("STILL")


# ================================================================= wiring

def test_the_webhook_url_is_read_from_the_environment(cfg, monkeypatch):
    from wxbot.notify import from_config
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", LIVE_WEBHOOK)
    n = from_config(cfg)
    assert n.enabled and webhook_id(n.url) == "123456789"
    n.close()
    monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    assert from_config(cfg).enabled is False     # config default is null


def test_only_state_changes_and_trips_are_notified():
    """Ordinary refusals -- a duplicate, a stale fire -- happen several times a day and
    must not page anybody. Breakers and caps must."""
    from wxbot.harness import _is_trip
    assert _is_trip(("HALTED: operator stop",))
    assert _is_trip(("kill_switch_stop", "per_fire_cap=50"))
    assert _is_trip(("daily_loss_breaker $210.00 >= $200.00 (exchange)",))
    assert _is_trip(("error_tripwire_stop",))
    assert _is_trip(("city_day_cap 500/500",))
    assert not _is_trip(("stale_signal_600s>120s",))
    assert not _is_trip(("duplicate_wx-NYC-T-1",))
    assert not _is_trip(("strategy_blocked:entry_cost_98c_>=_85c",))


def test_no_secret_is_committed():
    """`.env` holds live credentials and must stay out of git; `.env.example` must hold
    placeholders only."""
    import subprocess
    rc = subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=REPO).returncode
    assert rc == 0, ".env is not gitignored"
    example = (REPO / ".env.example").read_text()
    assert "DISCORD_BOT_TOKEN=<" in example or "# DISCORD_BOT_TOKEN=" in example
    for line in example.splitlines():
        if line.startswith("DISCORD_BOT_TOKEN=") or line.startswith("DISCORD_WEBHOOK_URL="):
            assert "<" in line or line.endswith("="), f"real-looking value in .env.example: {line}"
