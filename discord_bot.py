#!/usr/bin/env python3
"""Discord control surface for weathertest.

    python3 discord_bot.py

Runs as its **own process** (`deploy/weathertest-discord.service`), separate from the
trading loop, for two reasons: `discord.py` is a dependency the process that places orders
should not carry, and a chat client crash-looping must not take the trader with it.

## What this can and cannot do

It can **start a simulation**, **stop anything**, and **read everything**.
It cannot start real-money trading. `/start` and `/mode` refuse any mode outside
`config.SIMULATED_MODES` (see `wxbot/control.py`), so the worst a stolen bot token buys an
attacker is a paper trader they started or a real one they halted -- both recoverable, both
loud. Arming live needs an SSH session, `LIVE_TRADING_ENABLED=true` in the host's
environment file, and an unexpired token bound to `config.yaml`'s sha256. None of those is
reachable from here, and there is deliberately no `/arm-live` command.

Every command is gated on `DISCORD_OWNER_ID`. That is authentication, not authorisation:
it establishes who is asking, and the mode restriction above is what limits what the
answer can do.

## Environment

    DISCORD_BOT_TOKEN   required. Hard crash if missing -- a bot that silently does not
                        start is a control surface you think you have and do not.
    DISCORD_OWNER_ID    optional, defaults below. Gates every command.
    DISCORD_GUILD_ID    optional, defaults below. Commands are registered guild-scoped so
                        they appear instantly instead of waiting out global propagation.
    DISCORD_WEBHOOK_URL optional. Read by the *trading* process, not by this one.

Read straight from `os.environ` rather than through `Config`: they are credentials for a
chat service and have nothing to do with the frozen trading configuration whose hash is
stamped on every order.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys

import discord
from discord import app_commands

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from wxbot import arming                                          # noqa: E402
from wxbot import config as cfgmod                                # noqa: E402
from wxbot.control import ControlError, TraderControl             # noqa: E402
from wxbot.env import load_dotenv                                 # noqa: E402
from wxbot.execution import journal_modes                         # noqa: E402
from wxbot.notify import BLUE, GREEN, RED, STATUS_COLOR, YELLOW   # noqa: E402
from wxbot.portfolio import pnl_summary                           # noqa: E402
from wxbot.status import booklog_health, read_snapshot            # noqa: E402
from wxbot.store import Store                                     # noqa: E402

load_dotenv(os.environ.get("WX_ENV_FILE", ".env"))

TOKEN = os.environ["DISCORD_BOT_TOKEN"]          # required, by design
OWNER_ID = int(os.environ.get("DISCORD_OWNER_ID", "933534519322116106"))
GUILD_ID = int(os.environ.get("DISCORD_GUILD_ID", "1498486481986261084"))
CONFIG_PATH = os.environ.get("WX_CONFIG", "config.yaml")

# No privileged intents: this bot reads no message content and enumerates no members.
# Nothing needs toggling in the Developer Portal.
intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


def cfg():
    """Reloaded per command so a config edit on the host is picked up without a restart."""
    return cfgmod.load(CONFIG_PATH)


def control(c=None) -> TraderControl:
    return TraderControl(c or cfg())


async def owner_only(interaction: discord.Interaction) -> bool:
    if interaction.user.id == OWNER_ID:
        return True
    await interaction.response.send_message("Not authorised.", ephemeral=True)
    return False


def embed(title: str, description: str = "", colour: int = BLUE,
          fields: list[tuple[str, str]] | None = None,
          footer: str = "") -> discord.Embed:
    e = discord.Embed(title=title[:256], description=description[:4096], color=colour,
                      timestamp=dt.datetime.now(dt.UTC))
    for name, value in (fields or [])[:25]:
        e.add_field(name=str(name)[:256], value=(str(value) or "-")[:1024], inline=True)
    if footer:
        e.set_footer(text=footer[:2048])
    return e


def code_block(text: str, limit: int = 3900) -> str:
    text = (text or "(nothing)").strip()
    if len(text) > limit:
        text = "…(truncated)\n" + text[-limit:]
    return f"```\n{text}\n```"


def mode_banner(c) -> tuple[str, int]:
    """The one line that must never be wrong: can this configuration place a real order?"""
    if c.simulated:
        return f"● {c.mode.upper()} — simulated, no path to the order endpoint", BLUE
    return f"⚠ {c.mode.upper()} — REAL MONEY MODE", RED


# ---------------------------------------------------------------- read-only

@tree.command(name="status", description="Health, limits, P&L and mode on one card")
async def cmd_status(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()
    snap = await asyncio.to_thread(read_snapshot, c)
    ctl = control(c)
    active, detail = await asyncio.to_thread(ctl.is_active)
    comp = snap.get("components", {})
    r = snap.get("risk", {})
    p = snap.get("pnl", {}) or {}
    ct = snap.get("counters", {}) or {}
    banner, colour = mode_banner(c)
    if r.get("halted"):
        banner, colour = "⛔ HALTED — no order can be approved in any mode", RED

    e = embed(f"weathertest · {str(snap.get('status', '?')).upper()}", banner,
              STATUS_COLOR.get(snap.get("status"), colour),
              [("process", f"{'running' if active else 'stopped'} ({detail})"),
               ("weather feed", str(comp.get("weather_feed", {}).get("status", "?")).upper()),
               ("kalshi api", str(comp.get("kalshi_api", {}).get("status", "?")).upper()),
               ("booklog", f"{str(comp.get('booklog', {}).get('status', '?')).upper()} "
                           f"({comp.get('booklog', {}).get('days_collected')}/14 days)"),
               ("signal engine", str(comp.get("signal_engine", {}).get("status", "?")).upper()),
               ("trader snapshot", str(snap.get("trader", {}).get("status", "?")).upper()),
               ("signals", f"{ct.get('signals', 0)} ({ct.get('signals_tradeable', 0)} tradeable)"),
               ("orders", f"{ct.get('orders', 0)} filled / {ct.get('orders_rejected', 0)} rejected"),
               ("risk refusals", str(ct.get("risk_refusals", 0))),
               ("errors", str(ct.get("errors", 0))),
               ("realised today", f"${p.get('realized_today_usd', 0)}"),
               ("wins / losses", f"{p.get('wins', 0)} / {p.get('losses', 0)}"),
               ("kill switch", str(r.get("kill_switch_level", "?")).upper()),
               ("remaining capacity", f"${r.get('notional_remaining_usd')}"),
               ("uptime", str(snap.get("uptime", "-")))],
              footer=f"config {str(snap.get('config_sha256', ''))[:12]} · "
                     f"executor {snap.get('executor', '-')} · "
                     f"real orders {'ENABLED' if snap.get('can_place_real_orders') else 'impossible'}")
    await interaction.followup.send(embed=e)


@tree.command(name="health", description="Per-component health with detail")
async def cmd_health(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()
    snap = await asyncio.to_thread(read_snapshot, c)
    lines = []
    for name, comp in (snap.get("components") or {}).items():
        lines.append(f"{name:<16} {str(comp.get('status', '?')).upper():<9} "
                     f"{comp.get('detail', '')}")
    t = snap.get("trader", {})
    lines.append(f"{'trader':<16} {str(t.get('status', '?')).upper():<9} {t.get('detail', '')}")
    await interaction.followup.send(embed=embed(
        f"health · {str(snap.get('status', '?')).upper()}",
        code_block("\n".join(lines)),
        STATUS_COLOR.get(snap.get("status"), BLUE),
        footer="`/status` for limits and P&L · `/booklog` for the depth gate"))


@tree.command(name="booklog", description="Order-book collection against the 14-day gate")
async def cmd_booklog(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    b = await asyncio.to_thread(booklog_health, cfg())
    await interaction.followup.send(embed=embed(
        f"booklog · {str(b['status']).upper()}", b.get("detail", ""),
        STATUS_COLOR.get(b["status"], BLUE),
        [("days collected", f"{b['days_collected']} / {b['days_required']}"),
         ("days remaining", str(b["days_remaining"])),
         ("today", f"{(b.get('today_bytes') or 0) / 1e6:.1f} MB"),
         ("last write", str(b.get("last_write"))),
         ("quiet window", "yes (03:00–13:00Z)" if b.get("quiet_window") else "no"),
         ("free disk", f"{b.get('free_gb')} GB")],
        footer="this dataset gates every open research question; it cannot be rushed"))


@tree.command(name="logs", description="Recent trader log lines")
@app_commands.describe(lines="how many lines (default 20, max 200)")
async def cmd_logs(interaction: discord.Interaction, lines: int = 20) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    ctl = control()
    out = await asyncio.to_thread(ctl.logs, lines)
    await interaction.followup.send(embed=embed(
        f"logs · last {min(max(lines, 1), 200)}", code_block(out), BLUE,
        footer=f"backend: {ctl.backend}"))


@tree.command(name="signals", description="Most recent rule fires and why they were blocked")
@app_commands.describe(count="how many (default 10, max 25)")
async def cmd_signals(interaction: discord.Interaction, count: int = 10) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()
    count = max(1, min(count, 25))

    def read():
        import run
        store = Store(run.db_path(c))
        rows = store.recent_signals(journal_modes(c.mode), count)
        out = []
        for r in rows:
            blocked = json.loads(r["blocked_by"] or "[]")
            out.append(f"{r['fire_valid_time'][5:16].replace('T', ' ')}Z "
                       f"{r['ticker']:<26} {r['side']:<3} {r['entry_cost_cents']:5.1f}c "
                       + ("TRADEABLE" if r["tradeable"] else "blocked: " + ",".join(blocked)))
        return out

    rows = await asyncio.to_thread(read)
    await interaction.followup.send(embed=embed(
        f"last {len(rows)} signals · {c.mode.upper()}",
        code_block("\n".join(rows) or "no fires journalled yet in this mode"), BLUE,
        footer="every fire is journalled, blocked ones included — they are the kill "
               "switch's denominator"))


@tree.command(name="positions", description="Open positions")
async def cmd_positions(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()

    def read():
        import run
        return pnl_summary(Store(run.db_path(c)), c, journal_modes(c.mode))

    p = await asyncio.to_thread(read)
    pos = p.get("positions", [])
    if not pos:
        await interaction.followup.send(embed=embed(
            f"positions · {c.mode.upper()}", "No open positions.", BLUE,
            footer=f"{p.get('settled_trades', 0)} settled trades on record"))
        return
    def row(x: dict) -> str:
        mark = "    -" if x["mark_cents"] is None else f"{x['mark_cents']:>5.1f}c"
        unreal = "" if x["unrealized_usd"] is None else f"  {x['unrealized_usd']:>+8.2f}"
        return (f"{x['ticker']:<26} {x['side']:<3} {x['contracts']:>4.0f} @ "
                f"{x['avg_cost_cents']:>5.1f}c  mark {mark}{unreal}")

    lines = [row(x) for x in pos]
    await interaction.followup.send(embed=embed(
        f"positions · {c.mode.upper()}", code_block("\n".join(lines)), BLUE,
        [("open", str(p["open_positions"])),
         ("deployed", f"${p['open_deployed_usd']}"),
         ("unrealised", f"${p['unrealized_usd']}")],
        footer="marked at the bid on our own side, not the mid" if c.simulated else ""))


@tree.command(name="pnl", description="Realised and unrealised P&L")
async def cmd_pnl(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()

    def read():
        import run
        return pnl_summary(Store(run.db_path(c)), c, journal_modes(c.mode))

    p = await asyncio.to_thread(read)
    total = p["realized_total_usd"]
    colour = GREEN if total > 0 else (RED if total < 0 else BLUE)
    note = ("Simulated. Fills assume displayed size was available to us and that we were "
            "first in the queue — this is not evidence about the strategy."
            if c.simulated else "Real money.")
    await interaction.followup.send(embed=embed(
        f"P&L · {c.mode.upper()}", note, colour,
        [("realised today", f"${p['realized_today_usd']}"),
         ("realised total", f"${p['realized_total_usd']}"),
         ("unrealised", f"${p['unrealized_usd']}"),
         ("settled trades", str(p["settled_trades"])),
         ("wins / losses", f"{p['wins']} / {p['losses']}"),
         ("open deployed", f"${p['open_deployed_usd']}")],
        footer=f"portfolio day {p['portfolio_day']}"))


@tree.command(name="mode", description="Show the trading mode, or switch to a simulated one")
@app_commands.describe(set_to="demo or paper only — real-money modes are set over SSH")
@app_commands.choices(set_to=[app_commands.Choice(name="demo", value="demo"),
                             app_commands.Choice(name="paper", value="paper")])
async def cmd_mode(interaction: discord.Interaction,
                   set_to: app_commands.Choice[str] | None = None) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()
    ctl = control(c)
    changed = ""
    if set_to is not None:
        try:
            await asyncio.to_thread(ctl.set_mode, set_to.value)
            changed = (f"Mode set to **{set_to.value}**. Restart the trader "
                       f"(`/stop` then `/start`) for it to take effect.\n")
        except ControlError as e:
            await interaction.followup.send(embed=embed("Refused", str(e), RED))
            return
    armed, why = await asyncio.to_thread(arming.token_state, c)
    halted, halt_why = await asyncio.to_thread(arming.halted, c)
    banner, colour = mode_banner(c)
    await interaction.followup.send(embed=embed(
        "mode", changed + banner, RED if halted else colour,
        [("config mode", c.mode),
         ("resolved mode", ctl.resolved_mode()),
         ("can place real orders", "NO" if c.simulated else "YES"),
         ("live armed", "YES" if armed else "no"),
         ("arming detail", why),
         ("halted", halt_why if halted else "no"),
         ("LIVE_TRADING_ENABLED", os.environ.get("LIVE_TRADING_ENABLED", "unset"))],
        footer="live cannot be armed from Discord: SSH + `run.py arm-live` only"))


# ---------------------------------------------------------------- control

@tree.command(name="start", description="Start the trader (simulated modes only)")
@app_commands.describe(mode="demo (default) or paper — real-money modes are refused here")
@app_commands.choices(mode=[app_commands.Choice(name="demo", value="demo"),
                            app_commands.Choice(name="paper", value="paper")])
async def cmd_start(interaction: discord.Interaction,
                    mode: app_commands.Choice[str] | None = None) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()
    ctl = control(c)

    halted, halt_why = await asyncio.to_thread(arming.halted, c)
    if halted:
        await interaction.followup.send(embed=embed(
            "Halt file present", f"The trader will start but refuse every order.\n"
                                 f"`{halt_why}`\n\nClear it with `/resume` first.", YELLOW))
        return
    try:
        result = await asyncio.to_thread(ctl.start, mode.value if mode else None)
    except ControlError as e:
        await interaction.followup.send(embed=embed("Refused", str(e), RED))
        return
    target = (mode.value if mode else ctl.resolved_mode()).upper()
    await interaction.followup.send(embed=embed(
        f"started · {target}", result, GREEN,
        [("backend", ctl.backend), ("real orders", "impossible in this mode"),
         ("dashboard", f"http://127.0.0.1:{c.get('dashboard', 'port', default=8787)}/")],
        footer="`/status` in a minute for the first sweep"))


@tree.command(name="stop", description="EMERGENCY STOP: halt file, then stop the trader")
async def cmd_stop(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    ctl = control()
    result = await asyncio.to_thread(
        ctl.stop, True, f"stopped from Discord by {interaction.user}")
    await interaction.followup.send(embed=embed(
        "STOPPED", result, RED,
        footer="`/resume` clears the halt file; it does not re-arm live trading"))


@tree.command(name="halt", description="Write the halt file: refuse orders, leave the process up")
async def cmd_halt(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    c = cfg()
    path = await asyncio.to_thread(arming.halt, c, f"halted from Discord by {interaction.user}")
    disarmed = await asyncio.to_thread(arming.disarm, c)
    await interaction.followup.send(embed=embed(
        "HALTED", "No order will be approved in any mode. Takes effect on the next risk "
                  "decision — no restart needed, and it survives one.", RED,
        [("halt file", path), ("live arming", "removed" if disarmed else "was not set")]))


@tree.command(name="resume", description="Clear the halt file (does not arm live)")
async def cmd_resume(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    await interaction.response.defer()
    ctl = control()
    result = await asyncio.to_thread(ctl.resume)
    await interaction.followup.send(embed=embed(
        "resumed", result, YELLOW,
        footer="live trading stays disarmed until `run.py arm-live` is run over SSH"))


@tree.command(name="ping", description="Is the control bot alive?")
async def cmd_ping(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    c = cfg()
    await interaction.response.send_message(embed=embed(
        "pong", f"gateway {client.latency * 1000:.0f} ms", GREEN,
        [("config", c.sha256[:12]), ("mode", c.mode),
         ("commands", str(len(tree.get_commands())))]), ephemeral=True)


# ---------------------------------------------------------------- lifecycle

_synced_once = False


@client.event
async def on_ready() -> None:
    """Register the commands, and be loud about it either way.

    The first version of this awaited `tree.sync()` and threw the result away, then printed
    a cheerful "13 commands" line that was counting the *local* tree. Discord had
    registered nothing and there was no way to tell from the log. `sync()` returns what the
    API actually accepted; that is the only number worth printing.
    """
    global _synced_once
    c = cfg()
    print(f"[discord] connected as {client.user} (id {client.user.id}) · "
          f"guild {GUILD_ID} · owner {OWNER_ID} · config {c.sha256[:12]} · mode {c.mode}",
          flush=True)
    print(f"[discord] guilds this bot is in: "
          f"{[(g.id, g.name) for g in client.guilds]}", flush=True)

    if _synced_once:                       # on_ready fires again on every reconnect
        return
    guild = discord.Object(id=GUILD_ID)
    local = [cmd.name for cmd in tree.get_commands()]
    try:
        # Guild-scoped: registers instantly instead of waiting out global propagation.
        tree.copy_global_to(guild=guild)
        synced = await tree.sync(guild=guild)
    except discord.Forbidden as e:
        print(f"[discord] SYNC REFUSED (403): {e}\n"
              f"          The bot is in the guild but was invited without the "
              f"`applications.commands` scope. Re-invite with BOTH scopes:\n"
              f"          https://discord.com/api/oauth2/authorize?client_id="
              f"{client.user.id}&scope=bot%20applications.commands&permissions=274877990912",
              file=sys.stderr, flush=True)
        return
    except Exception as e:                                        # noqa: BLE001
        print(f"[discord] SYNC FAILED: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return

    _synced_once = True
    names = sorted(cmd.name for cmd in synced)
    if len(synced) != len(local):
        print(f"[discord] WARNING: {len(local)} commands defined locally but Discord "
              f"accepted {len(synced)}. Defined: {sorted(local)}", file=sys.stderr,
              flush=True)
    print(f"[discord] registered {len(synced)} slash commands in guild {GUILD_ID}: "
          f"{', '.join('/' + n for n in names)}", flush=True)
    await client.change_presence(activity=discord.Game(name=f"weathertest {c.mode.upper()}"))


def main() -> int:
    if not TOKEN:
        print("DISCORD_BOT_TOKEN is empty", file=sys.stderr)
        return 2
    client.run(TOKEN, log_handler=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
