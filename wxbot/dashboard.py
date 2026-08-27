"""The dashboard and the health endpoint. stdlib only -- no framework, no build step.

    GET /               operator view, auto-refreshing
    GET /health         one JSON object; 200 when healthy or degraded, 503 when not
    GET /api/status     the full snapshot
    GET /api/booklog    booklog health on its own, for a cron/uptime check

It reads `state/status.json`, which the trading loop rewrites after every sweep, rather
than reaching into the trading process. Two consequences worth having: the dashboard can
run as its own systemd unit and survive a trader restart, and a trader that has stopped
writing shows up as `trader: stale` instead of a page that hangs.

Binds to 127.0.0.1 by default. The intended remote access is an SSH tunnel:

    ssh -N -L 8787:127.0.0.1:8787 root@YOUR_VPS

so nothing about the bot is on the public internet. `DASHBOARD_TOKEN` adds a bearer check
for the case where it must be bound wider; it is not a substitute for the firewall.
"""
from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
import urllib.parse

from .status import DEGRADED, DOWN, HEALTHY, SLEEPING, STALE, UNKNOWN, booklog_health, read_snapshot

OK_STATES = (HEALTHY, SLEEPING, DEGRADED, UNKNOWN)

PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WEATHERTRADER</title>
<style>
:root{--bg:#0f1113;--panel:#16191d;--line:#262b31;--fg:#e6e9ec;--dim:#8b949e;
--ok:#3fb950;--warn:#d29922;--bad:#f85149;--accent:#58a6ff;--sim:#a371f7}
@media (prefers-color-scheme:light){:root{--bg:#f6f7f9;--panel:#fff;--line:#e2e5e9;
--fg:#1a1d21;--dim:#616b76;--ok:#1a7f37;--warn:#9a6700;--bad:#cf222e;--accent:#0969da;--sim:#8250df}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
header{padding:14px 18px;border-bottom:1px solid var(--line);display:flex;
align-items:baseline;gap:16px;flex-wrap:wrap}
h1{font-size:15px;margin:0;letter-spacing:.16em}
.wrap{padding:18px;display:grid;gap:14px;
grid-template-columns:repeat(auto-fit,minmax(310px,1fr));max-width:1500px}
section{background:var(--panel);border:1px solid var(--line);border-radius:7px;padding:13px 15px}
h2{font-size:10px;letter-spacing:.19em;color:var(--dim);margin:0 0 10px;font-weight:600}
.row{display:flex;justify-content:space-between;gap:12px;padding:3px 0;
border-bottom:1px dotted var(--line)}
.row:last-child{border-bottom:0}
.k{color:var(--dim)}.v{text-align:right;word-break:break-word}
.badge{display:inline-block;padding:2px 9px;border-radius:99px;font-size:11px;
letter-spacing:.1em;border:1px solid currentColor}
.healthy,.sleeping{color:var(--ok)}.degraded,.unknown{color:var(--warn)}
.stale,.down{color:var(--bad)}
.mode-DEMO,.mode-PAPER{color:var(--sim)}.mode-LIVE,.mode-MICRO_PILOT{color:var(--bad)}
.big{font-size:23px;letter-spacing:.05em;margin:2px 0 8px}
.pos{color:var(--ok)}.neg{color:var(--bad)}
.dim{color:var(--dim)}
pre{margin:6px 0 0;white-space:pre-wrap;color:var(--dim);font-size:11.5px}
ul{margin:6px 0 0;padding-left:16px;color:var(--dim);font-size:11.5px}
table{width:100%;border-collapse:collapse;font-size:11.5px}
td,th{text-align:left;padding:3px 6px 3px 0;border-bottom:1px dotted var(--line)}
th{color:var(--dim);font-weight:600}
.banner{padding:9px 15px;border-radius:6px;margin:0 18px;border:1px solid currentColor}
footer{padding:10px 18px;color:var(--dim);font-size:11px}
</style>
<header>
  <h1>WEATHERTRADER</h1>
  <span id="mode" class="badge">…</span>
  <span id="overall" class="badge">…</span>
  <span class="dim" id="clock"></span>
</header>
<div id="banner"></div>
<div class="wrap" id="wrap"></div>
<footer id="foot"></footer>
<script>
const $=(id)=>document.getElementById(id);
const esc=(s)=>String(s==null?"":s).replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
const usd=(v)=>v==null?"—":(v<0?"-":"+")+"$"+Math.abs(v).toFixed(2);   // signed: P&L
const amt=(v)=>v==null?"—":"$"+Number(v).toFixed(2);                   // unsigned: sizes
const cls=(v)=>v==null?"":(v>0?"pos":v<0?"neg":"");
const ago=(iso)=>{if(!iso)return"never";const s=(Date.now()-new Date(iso))/1000;
  return s<90?Math.round(s)+"s ago":s<5400?Math.round(s/60)+"m ago":Math.round(s/3600)+"h ago";};
function rows(pairs){return pairs.map(([k,v,c])=>
  `<div class="row"><span class="k">${esc(k)}</span><span class="v ${c||""}">${v}</span></div>`).join("");}
function comp(name,c){if(!c)return "";const st=(c.status||"unknown");
  return `<div class="row"><span class="k">${esc(name)}</span>
  <span class="v ${st}">${st.toUpperCase()}</span></div>
  <div class="dim" style="font-size:11px;margin:-2px 0 7px">${esc(c.detail||"")}</div>`;}
async function tick(){
  let d; try{ d=await (await fetch("api/status",{cache:"no-store"})).json(); }
  catch(e){ $("overall").textContent="UNREACHABLE"; $("overall").className="badge down"; return; }
  const c=d.components||{},r=d.risk||{},p=d.pnl||{},s=d.last_signal||{},o=d.last_order||{};
  $("mode").textContent="● "+(d.mode||"?"); $("mode").className="badge mode-"+(d.mode||"");
  $("overall").textContent=(d.status||"unknown").toUpperCase();
  $("overall").className="badge "+(d.status||"unknown");
  $("clock").textContent="updated "+ago(d.generated_at)+" · uptime "+(d.uptime||"—")
    +(d.replay?" · REPLAY SNAPSHOT (archived observations, not live)":"");
  let banner="";
  if(r.halted) banner=`<div class="banner down"><b>HALTED</b> — ${esc(r.halt_reason||"halt file present")}. No order will be approved in any mode.</div>`;
  else if(!d.can_place_real_orders) banner=`<div class="banner" style="color:var(--sim)"><b>SIMULATED</b> — executor <b>${esc(d.executor)}</b> has no code path to Kalshi's order endpoint. Nothing here places a real order.</div>`;
  else banner=`<div class="banner down"><b>LIVE — REAL MONEY</b> — executor ${esc(d.executor)} can place real orders.</div>`;
  $("banner").innerHTML=banner;

  const sections=[];
  sections.push(["SYSTEM", comp("Weather Feed",c.weather_feed)+comp("Kalshi API",c.kalshi_api)
    +comp("Booklogger",c.booklog)+comp("Signal Engine",c.signal_engine)
    +comp("Trader",d.trader)]);
  sections.push(["FEEDS & FRESHNESS", rows([
    ["feed",esc((c.weather_feed||{}).feed)],
    ["last observation",ago((c.weather_feed||{}).last_observation)],
    ["stations reporting",esc((c.weather_feed||{}).stations_reporting)],
    ["observations",esc((c.weather_feed||{}).observations)],
    ["last Kalshi success",ago((c.kalshi_api||{}).last_success)],
    ["markets tracked",esc((c.kalshi_api||{}).markets_tracked)],
    ["last market refresh",ago((c.kalshi_api||{}).last_market_update)],
    ["Kalshi errors",esc((c.kalshi_api||{}).errors)]])]);
  const st=(c.weather_feed||{}).stations||[];
  if(st.length) sections.push(["CURRENT OBSERVATIONS",
    `<table><tr><th>station</th><th>temp</th><th>valid</th><th>age</th></tr>`+
    st.map(o=>`<tr><td>${esc(o.station)}</td><td><b>${Number(o.tmpf).toFixed(0)}°F</b></td>
    <td class="dim">${esc((o.valid_time||"").slice(11,16))}Z</td>
    <td class="dim">${ago(o.valid_time)}</td></tr>`).join("")+`</table>`]);

  const b=c.booklog||{};
  sections.push(["BOOKLOG (depth gate)", rows([
    ["status",`<span class="${b.status}">${esc((b.status||"").toUpperCase())}</span>`],
    ["days collected",esc(b.days_collected)+" / "+esc(b.days_required)],
    ["days remaining",esc(b.days_remaining)],
    ["today",b.today_bytes==null?"—":(b.today_bytes/1e6).toFixed(1)+" MB"],
    ["last write",ago(b.last_write)],
    ["quiet window",b.quiet_window?"yes (03:00–13:00Z)":"no"],
    ["free disk",b.free_gb==null?"—":b.free_gb+" GB"],
    ["directory",`<span class="dim">${esc(b.dir)}</span>`]])]);

  let sig=`<div class="dim">no signal yet this run</div>`;
  if(s.ticker){
    sig=`<div class="big">${esc(s.ticker)}</div>`+rows([
      ["station",esc(s.station)],
      ["bucket locks at",esc(s.threshold)+"°F"],
      ["confirmed floor",esc(s.confirmed_floor)+"°F"],
      ["verdict",`<b>${esc((s.side||"").toUpperCase())}</b> — settled side`],
      ["why",`<span class="dim">${esc(s.reason)}</span>`],
      ["METAR gap",s.metar_gap==null?"none published":esc(s.metar_gap)],
      ["market", s.yes_bid==null?`<span class="dim">not recorded (replayed from candles)</span>`
        :`bid ${(s.yes_bid*100).toFixed(0)}c / ask ${(s.yes_ask*100).toFixed(0)}c · vol ${esc(s.volume)}`],
      ["entry cost",esc(s.entry_cost_cents)+"c"],
      ["fired at",esc(s.fire_valid_time)+" ("+ago(s.fire_valid_time)+")"],
      ["tradeable",s.tradeable?`<span class="pos">YES</span>`:`<span class="neg">NO — ${esc((s.blocked_by||[]).join(", "))}</span>`]]);
    if(s.risk) sig+=`<h2 style="margin-top:12px">RISK DECISION</h2>`+rows([
      ["verdict",s.risk.approved?`<span class="pos">APPROVED</span>`:`<span class="neg">REFUSED</span>`],
      ["approved quantity",esc(s.risk.contracts)],
      ["limit price",esc(s.risk.limit_cents)+"c"],
      ["size multiplier",esc(s.risk.size_multiplier)]])
      +`<ul>${(s.risk.reasons||[]).map(x=>`<li>${esc(x)}</li>`).join("")}</ul>`;
  }
  sections.push(["LATEST SIGNAL",sig]);

  let ord=`<div class="dim">no order yet this run</div>`;
  if(o.client_order_id) ord=rows([
    ["action",(o.simulated?"SIMULATED ":"")+"BUY "+esc((o.side||"").toUpperCase())],
    ["market",esc(o.ticker)],
    ["price",esc(o.limit_cents)+"c ($"+((o.limit_cents||0)/100).toFixed(2)+")"],
    ["quantity",esc(o.contracts)],
    ["notional",amt(o.notional_usd)],
    ["status",`<b>${esc((o.status||"").toUpperCase())}</b>`],
    ["filled",esc(o.filled_contracts)+(o.avg_fill_cents?" @ "+Number(o.avg_fill_cents).toFixed(1)+"c":"")],
    ["executor",esc(o.executor)],
    ["reject code",esc(o.reject_code||"—")],
    ["id",`<span class="dim">${esc(o.client_order_id)}</span>`]]);
  sections.push(["LATEST EXECUTION",ord]);

  const head=d.replay?p.realized_total_usd:p.realized_today_usd;
  sections.push(["P&L "+(d.replay?"(replay, all days)":(p.portfolio_day?"("+p.portfolio_day+")":"")),
    `<div class="big ${cls(head)}">${usd(head)}</div>`+rows([
    ["realised today",`<span class="${cls(p.realized_today_usd)}">${usd(p.realized_today_usd)}</span>`],
    ["realised total",`<span class="${cls(p.realized_total_usd)}">${usd(p.realized_total_usd)}</span>`],
    ["unrealised",`<span class="${cls(p.unrealized_usd)}">${usd(p.unrealized_usd)}</span>`+
      (p.unrealized_marked?` <span class="dim">(${p.unrealized_marked} marked)</span>`:"")],
    ["open positions",esc(p.open_positions)],
    ["capital deployed (open)",amt(p.open_deployed_usd)],
    ["settled trades",esc(p.settled_trades)],
    ["wins / losses",esc(p.wins)+" / "+esc(p.losses)]])]);

  sections.push(["RISK LIMITS", rows([
    ["max per signal",esc(r.per_signal_contracts)+" contracts"],
    ["max per city-day",esc(r.per_city_day_contracts)+" contracts"],
    ["daily notional cap",r.daily_notional_cap_usd==null?`<span class="neg">unset — refuses</span>`:"$"+r.daily_notional_cap_usd],
    ["notional used",amt(r.notional_used_usd)],
    ["remaining capacity",r.notional_remaining_usd==null?"—":"$"+r.notional_remaining_usd],
    ["daily loss breaker","$"+esc(r.daily_loss_breaker_usd)],
    ["degraded breaker","$"+esc(r.daily_loss_breaker_degraded_usd)],
    ["stale signal timeout",esc(r.stale_signal_seconds)+"s"],
    ["kill switch",`<b>${esc((r.kill_switch_level||"?").toUpperCase())}</b>`],
    ["error tripwire",esc(r.error_fires)+" errors in "+esc(r.settled_fires)+" settled"],
    ["emergency stop",r.halted?`<span class="neg">HALTED</span>`:`<span class="pos">clear</span>`]])]);

  const ct=d.counters||{};
  sections.push(["COUNTERS", rows([
    ["signals",esc(ct.signals)],["tradeable signals",esc(ct.signals_tradeable)],
    ["orders",esc(ct.orders)],["rejected",esc(ct.orders_rejected)],
    ["risk refusals",esc(ct.risk_refusals)],
    ["wins / losses",esc(ct.wins)+" / "+esc(ct.losses)],
    ["errors",`<span class="${ct.errors?"neg":""}">${esc(ct.errors)}</span>`],
    ["sweeps",esc((c.signal_engine||{}).sweeps)],
    ["sweep errors",esc((c.signal_engine||{}).sweep_errors)]])]);

  if((p.positions||[]).length) sections.push(["OPEN POSITIONS",
    `<table><tr><th>market</th><th>side</th><th>qty</th><th>cost</th><th>mark</th><th>unreal</th></tr>`+
    p.positions.map(x=>`<tr><td>${esc(x.ticker)}</td><td>${esc(x.side)}</td>
    <td>${esc(x.contracts)}</td><td>${esc(x.avg_cost_cents)}c</td>
    <td>${x.mark_cents==null?"—":esc(x.mark_cents)+"c"}</td>
    <td class="${cls(x.unrealized_usd)}">${usd(x.unrealized_usd)}</td></tr>`).join("")+`</table>`]);

  if((d.recent||[]).length) sections.push(["RECENT EVENTS",
    `<table>`+d.recent.map(e=>`<tr><td class="dim">${esc((e.t||"").slice(11,19))}</td>
    <td>${esc(e.kind)}</td><td>${esc(e.summary)}</td></tr>`).join("")+`</table>`]);

  $("wrap").innerHTML=sections.map(([h,b])=>`<section><h2>${esc(h)}</h2>${b}</section>`).join("");
  $("foot").textContent=`version ${d.version} · config ${String(d.config_sha256||"").slice(0,12)} `
    +`· executor ${d.executor} · real orders ${d.can_place_real_orders?"ENABLED":"impossible"}`
    +(d.env_overrides&&d.env_overrides.length?` · overrides: ${d.env_overrides.join("; ")}`:"");
}
tick(); setInterval(tick,5000);
</script>
"""


def make_handler(cfg):
    token = os.environ.get("DASHBOARD_TOKEN") or cfg.get("dashboard", "token", default=None)

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "weathertest-dashboard"

        def _authorised(self) -> bool:
            if not token:
                return True
            hdr = self.headers.get("Authorization", "")
            if hdr == f"Bearer {token}":
                return True
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return q.get("token", [None])[0] == token

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, indent=1, default=str).encode(),
                       "application/json; charset=utf-8")

        def do_HEAD(self) -> None:                                # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:                                 # noqa: N802
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            if not self._authorised():
                self._json(401, {"error": "unauthorised"})
                return
            if path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._json(200, read_snapshot(cfg))
            elif path == "/api/booklog":
                b = booklog_health(cfg)
                self._json(200 if b["status"] in OK_STATES else 503, b)
            elif path == "/health":
                snap = read_snapshot(cfg)
                body = {
                    "status": snap.get("status"),
                    "mode": snap.get("mode"),
                    "simulated": snap.get("simulated"),
                    "can_place_real_orders": snap.get("can_place_real_orders"),
                    "weather_feed": snap.get("components", {}).get("weather_feed", {}).get("status"),
                    "kalshi_api": snap.get("components", {}).get("kalshi_api", {}).get("status"),
                    "booklog": snap.get("components", {}).get("booklog", {}).get("status"),
                    "signal_engine": snap.get("components", {}).get("signal_engine", {}).get("status"),
                    "trader": snap.get("trader", {}).get("status"),
                    "halted": snap.get("risk", {}).get("halted"),
                    "last_observation": snap.get("components", {}).get(
                        "weather_feed", {}).get("last_observation"),
                    "last_market_update": snap.get("components", {}).get(
                        "kalshi_api", {}).get("last_market_update"),
                    "uptime": snap.get("uptime"),
                    "version": snap.get("version"),
                    "config_sha256": snap.get("config_sha256"),
                    "generated_at": snap.get("generated_at"),
                }
                self._json(200 if body["status"] in OK_STATES else 503, body)
            else:
                self._json(404, {"error": "not found",
                                 "paths": ["/", "/health", "/api/status", "/api/booklog"]})

        def log_message(self, fmt: str, *args) -> None:
            """Silence per-request stdout: journald already timestamps, and a 1-second
            dashboard poll would bury every real log line."""

    return Handler


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(cfg, host: str | None = None, port: int | None = None,
          background: bool = False):
    host = host or os.environ.get("DASHBOARD_HOST") or cfg.get(
        "dashboard", "host", default="127.0.0.1")
    port = int(port or os.environ.get("DASHBOARD_PORT")
               or cfg.get("dashboard", "port", default=8787))
    httpd = _Server((host, port), make_handler(cfg))
    if background:
        t = threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard")
        t.start()
        return httpd, f"http://{host}:{port}/"
    return httpd, f"http://{host}:{port}/"
