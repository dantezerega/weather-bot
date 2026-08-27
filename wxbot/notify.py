"""Discord webhook notifications, from inside the trading process.

Three properties this has to have, in order of how expensive getting them wrong is:

1. **It can never raise into the trading loop.** A webhook is a nice-to-have; a sweep that
   dies because Discord 500'd is not. Every failure here is a log line and nothing else.
2. **It can never block a sweep.** Sends go onto a queue and out on a daemon thread. The
   trading loop's call is a `put_nowait` and returns immediately; if the queue is full the
   message is dropped and counted, because backing up a trading loop behind a chat server
   is worse than losing a notification.
3. **It never logs the webhook URL.** The URL *is* the credential — anyone holding it can
   post as the bot. Only the webhook id (the part before the token) is ever logged.

Deliberately stdlib, not `httpx`. The source project this pattern came from used
`httpx.AsyncClient` inside an async app; this trading loop is synchronous and its only
third-party dependency is `cryptography`. Adding an HTTP client to the process that places
orders, to send chat messages, is not a trade worth making. `discord.py` is a dependency
of `discord_bot.py`, which is a **separate process** — see `deploy/weathertest-discord.service`.

Rate limit: Discord allows ~5 requests per webhook per 2s. The worker holds >=1s between
sends, which is the same budget the source project used and leaves headroom for a burst.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .util import now_utc

GREEN = 0x00FF00
YELLOW = 0xFFFF00
RED = 0xFF0000
BLUE = 0x0099FF

STATUS_COLOR = {"healthy": GREEN, "sleeping": GREEN, "unknown": BLUE,
                "degraded": YELLOW, "stale": RED, "down": RED}

UA = "weathertest-notifier/1.0"
WEBHOOK_RE = re.compile(r"/webhooks/(\d+)/")


def webhook_id(url: str | None) -> str:
    """The loggable half of a webhook URL. The trailing token is the credential."""
    if not url:
        return "-"
    m = WEBHOOK_RE.search(url)
    return m.group(1) if m else "unparseable"


@dataclass(frozen=True)
class DiscordPayload:
    """One embed. `fields` are `{"name": ..., "value": ...}`, rendered inline."""
    title: str
    description: str = ""
    color: int = BLUE
    fields: tuple[dict, ...] = ()
    footer: str = ""

    def to_embed(self) -> dict:
        embed: dict = {"title": self.title[:256], "color": self.color,
                       "timestamp": now_utc().isoformat()}
        if self.description:
            embed["description"] = self.description[:4096]
        if self.fields:
            # Discord caps an embed at 25 fields and 1024 chars per value; truncating here
            # rather than letting the API 400 keeps a long risk rationale from silently
            # costing us the whole notification.
            embed["fields"] = [{"name": str(f.get("name", ""))[:256],
                                "value": (str(f.get("value", "")) or "-")[:1024],
                                "inline": True}
                               for f in self.fields[:25]]
        if self.footer:
            embed["footer"] = {"text": self.footer[:2048]}
        return embed


class Notifier:
    """Fire-and-forget Discord webhook sender.

    `Notifier(None)` is a working no-op, which is the default everywhere: a checkout with
    no webhook configured behaves exactly like one with a broken network.
    """

    def __init__(self, webhook_url: str | None, min_interval_s: float = 1.0,
                 timeout_s: float = 5.0, queue_size: int = 200, log=None,
                 username: str = "weathertest") -> None:
        self.url = (webhook_url or "").strip() or None
        self.min_interval = float(min_interval_s)
        self.timeout = float(timeout_s)
        self.username = username
        self.log = log
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self._q: queue.Queue = queue.Queue(maxsize=queue_size)
        self._last_send = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if self.url:
            self._thread = threading.Thread(target=self._worker, name="discord-notifier",
                                            daemon=True)
            self._thread.start()

    # ------------------------------------------------------------------ api
    @property
    def enabled(self) -> bool:
        return self.url is not None

    def send(self, payload: DiscordPayload) -> bool:
        """Queue one embed. Returns False if dropped or disabled. Never raises."""
        if not self.url:
            return False
        try:
            self._q.put_nowait(payload)
            return True
        except queue.Full:
            self.dropped += 1
            self._note(f"discord queue full, dropped {payload.title!r} "
                       f"({self.dropped} dropped total)")
            return False

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until every queued message has actually been *sent*, not merely dequeued.

        `Queue.empty()` is the wrong condition and was a real bug here: the worker pops an
        item before it posts it, so an empty queue means "the last message is in flight",
        and a `close()` on that signal exits the process mid-request. `unfinished_tasks`
        is only decremented by the `task_done()` after the POST returns.
        """
        if not self.url:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.02)
        return self._q.unfinished_tasks == 0

    def close(self, timeout: float = 5.0) -> None:
        self.flush(timeout)
        self._stop.set()

    # ------------------------------------------------------------------ worker
    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                payload = self._q.get(timeout=0.25)
            except queue.Empty:
                continue
            wait = self.min_interval - (time.monotonic() - self._last_send)
            if wait > 0:
                time.sleep(wait)
            self._post(payload)
            self._last_send = time.monotonic()
            self._q.task_done()

    def _post(self, payload: DiscordPayload) -> None:
        body = json.dumps({"username": self.username,
                           "embeds": [payload.to_embed()]}).encode()
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                r.read()
            self.sent += 1
        except urllib.error.HTTPError as e:
            self.failed += 1
            # 429 is the one worth naming: it means min_interval is too aggressive for
            # however many processes share this webhook.
            self._note(f"discord webhook {webhook_id(self.url)} returned HTTP {e.code} "
                       f"for {payload.title!r}"
                       + (" (rate limited)" if e.code == 429 else ""))
        except Exception as e:                                    # noqa: BLE001
            self.failed += 1
            self._note(f"discord webhook {webhook_id(self.url)} failed for "
                       f"{payload.title!r}: {type(e).__name__}: {e}")

    def _note(self, msg: str) -> None:
        if self.log is not None:
            try:
                self.log.note(msg, component="discord")
            except Exception:                                     # noqa: BLE001
                pass

    def stats(self) -> dict:
        return {"enabled": self.enabled, "webhook_id": webhook_id(self.url),
                "sent": self.sent, "failed": self.failed, "dropped": self.dropped,
                "queued": self._q.qsize()}


# ---------------------------------------------------------------- construction

def from_config(cfg, log=None) -> Notifier:
    """`DISCORD_WEBHOOK_URL` wins over config.yaml. Absent means a silent no-op.

    The URL is a credential, so it is read from the environment and the config key exists
    only so a deployment can point at a different channel without touching the environment
    file. Neither is ever written to a log.
    """
    url = (os.environ.get("DISCORD_WEBHOOK_URL")
           or cfg.get("discord", "webhook_url", default=None))
    return Notifier(url,
                    min_interval_s=float(cfg.get("discord", "min_interval_s", default=1.0)),
                    timeout_s=float(cfg.get("discord", "timeout_s", default=5.0)),
                    log=log,
                    username=cfg.get("discord", "username", default="weathertest"))


# ---------------------------------------------------------------- alerting

class HealthAlerter:
    """Notify on component health *transitions*, not on every sweep.

    A sweep runs every 30 seconds. Posting "booklog is stale" 120 times an hour trains the
    operator to mute the channel, which is the same outcome as having no alerting and
    costs more. So this remembers the last state per component and speaks only when it
    changes -- with one exception: a component that is still bad after `repeat_after_s`
    gets one reminder, because a stale booklog at hour six is more urgent than at hour one,
    not less.
    """

    BAD = ("degraded", "stale", "down")

    def __init__(self, notifier: Notifier, repeat_after_s: float = 3600.0) -> None:
        self.n = notifier
        self.repeat_after = repeat_after_s
        self._state: dict[str, str] = {}
        self._since: dict[str, float] = {}
        self._last_alert: dict[str, float] = {}

    def observe(self, snapshot: dict) -> list[str]:
        """Compare a status snapshot against the last one. Returns what it announced."""
        announced: list[str] = []
        now = time.monotonic()
        for name, comp in (snapshot.get("components") or {}).items():
            state = comp.get("status", "unknown")
            prev = self._state.get(name)
            self._state[name] = state
            if prev is None:                      # first observation is not a transition
                self._since[name] = now
                continue
            if state != prev:
                self._since[name] = now
                self._last_alert[name] = now
                self._announce(name, comp, prev)
                announced.append(name)
            elif state in self.BAD and now - self._last_alert.get(name, 0) > self.repeat_after:
                self._last_alert[name] = now
                mins = (now - self._since.get(name, now)) / 60
                self._announce(name, comp, prev, still_for_min=mins)
                announced.append(name)
        return announced

    def _announce(self, name: str, comp: dict, prev: str,
                  still_for_min: float | None = None) -> None:
        state = comp.get("status", "unknown")
        pretty = name.replace("_", " ")
        if still_for_min is not None:
            title = f"STILL {state.upper()}: {pretty}"
            desc = f"{comp.get('detail', '')}\nUnchanged for {still_for_min:.0f} minutes."
        else:
            recovered = state in ("healthy", "sleeping") and prev in self.BAD
            title = (f"RECOVERED: {pretty}" if recovered
                     else f"{state.upper()}: {pretty}")
            desc = f"{comp.get('detail', '')}\nWas `{prev}`, now `{state}`."
        fields = [{"name": k, "value": str(comp[k])}
                  for k in ("days_collected", "days_remaining", "last_write",
                            "stations_reporting", "last_observation", "last_success",
                            "errors", "sweeps")
                  if k in comp]
        self.n.send(DiscordPayload(title, desc, STATUS_COLOR.get(state, BLUE),
                                   tuple(fields)))
