"""Kalshi API client: public market data always, signed endpoints only when trading.

The arb bot at ~/all_repos/arb-bot-dz has no RSA-PSS signer to reuse -- its Kalshi block
is an empty api_key/api_secret pair against the retired trading-api.kalshi.com host, and
the only request signing in that repo is Polymarket EIP-712. So the signer below is new,
written to Kalshi's documented scheme: sign(timestamp_ms + METHOD + path) with RSA-PSS,
SHA-256, salt length = digest length.

Credentials come from the environment, never from config.yaml:
    KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .types import MarketState, Strike
from .strikes import parse_strike
from .util import now_utc, parse_utc

DEFAULT_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ORDERS_PATH = "/portfolio/events/orders"     # v1 /portfolio/orders returns HTTP 410
UA = "kalshi-wx-nowcast/0.1 (phase0)"


class KalshiError(RuntimeError):
    def __init__(self, status: int, body: str, code: str | None = None) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body
        self.code = code


class RateLimiter:
    """Shared token bucket. Kalshi answers a burst of unauthenticated reads with 429s,
    and a sweep that half-fails is a sweep that silently stops watching markets."""

    def __init__(self, per_second: float) -> None:
        self.interval = 1.0 / per_second if per_second > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def acquire(self) -> None:
        if not self.interval:
            return
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + self.interval
        if wait:
            time.sleep(wait)


class KalshiClient:
    def __init__(self, base_url: str = DEFAULT_BASE, key_id: str | None = None,
                 private_key_path: str | None = None, timeout: int = 20,
                 requests_per_second: float = 8.0, retries_429: int = 3,
                 allow_orders: bool = False) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.limiter = RateLimiter(requests_per_second)
        self.retries_429 = retries_429
        self.demo = "demo" in self.base
        self.allow_orders = bool(allow_orders)
        """Last line of defence under the executor split. A client built for market data
        refuses to send an order even if some future caller reaches past DemoExecutor and
        calls create_order() directly. Set only by from_config(trading=True)."""
        self.key_id = key_id
        self._key = None
        if key_id and private_key_path:
            from cryptography.hazmat.primitives import serialization
            with open(os.path.expanduser(private_key_path), "rb") as f:
                self._key = serialization.load_pem_private_key(f.read(), password=None)

    @classmethod
    def from_config(cls, cfg, trading: bool = False, demo: bool = False) -> "KalshiClient":
        """Build a client for one exchange. Demo and production never share credentials.

        Demo is a different exchange with a different account behind it. Falling back to
        production credentials because the demo ones are missing would send real orders
        while every log line said "demo", so this refuses instead.
        """
        rps = float(cfg.get("kalshi", "requests_per_second", default=8.0))
        if demo:
            base = cfg.get("kalshi", "demo_base_url")
            id_env = cfg.get("kalshi", "demo_key_id_env", default="KALSHI_DEMO_KEY_ID")
            key_env = cfg.get("kalshi", "demo_private_key_path_env",
                              default="KALSHI_DEMO_PRIVATE_KEY_PATH")
        else:
            base = cfg.get("kalshi", "base_url", default=DEFAULT_BASE)
            id_env = cfg.get("kalshi", "key_id_env", default="KALSHI_KEY_ID")
            key_env = cfg.get("kalshi", "private_key_path_env", default="KALSHI_PRIVATE_KEY_PATH")
        kid, pkp = os.environ.get(id_env), os.environ.get(key_env)
        if trading and not (kid and pkp):
            where = "demo" if demo else "production"
            raise KalshiError(0, f"trading requested against {where} but {id_env} / {key_env} "
                                 f"are not both set (demo and production keys are separate; "
                                 f"a demo key will not authenticate against production)")
        c = cls(base, kid, pkp, requests_per_second=rps, allow_orders=trading)
        c.demo = demo
        return c

    @property
    def can_trade(self) -> bool:
        return self._key is not None

    # ---------------------------------------------------------------- transport
    def _headers(self, method: str, path: str) -> dict[str, str]:
        h = {"User-Agent": UA, "Accept": "application/json"}
        if self._key is None:
            return h
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        ts = str(int(now_utc().timestamp() * 1000))
        msg = (ts + method.upper() + path).encode()
        sig = self._key.sign(msg,
                             padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                         salt_length=padding.PSS.DIGEST_LENGTH),
                             hashes.SHA256())
        h.update({"KALSHI-ACCESS-KEY": self.key_id or "",
                  "KALSHI-ACCESS-TIMESTAMP": ts,
                  "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()})
        return h

    def build_request(self, method: str, path: str, params: dict | None = None,
                      body: dict | None = None, reveal_signature: bool = False) -> dict:
        """Construct and SIGN a request without sending it.

        This is the dry run: everything the live path does, stopping at the socket. The
        signature is truncated unless asked for -- it is derived from the private key, and
        a log file is not where it belongs by default.
        """
        sign_path = urllib.parse.urlparse(self.base).path + path
        headers = dict(self._headers(method, sign_path))
        if not reveal_signature and "KALSHI-ACCESS-SIGNATURE" in headers:
            sig = headers["KALSHI-ACCESS-SIGNATURE"]
            headers["KALSHI-ACCESS-SIGNATURE"] = f"{sig[:12]}...({len(sig)} chars)"
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        return {"method": method.upper(), "url": self.base + path + qs,
                "signed_path": sign_path, "headers": headers, "body": body,
                "signed": self._key is not None}

    def _request(self, method: str, path: str, params: dict | None = None,
                 body: dict | None = None) -> dict:
        """`path` is relative to the API root (e.g. "/markets").

        Kalshi signs the full request path including the /trade-api/v2 prefix and
        excluding the query string, so that is built explicitly here.
        """
        sign_path = urllib.parse.urlparse(self.base).path + path
        headers = self._headers(method, sign_path)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        for attempt in range(self.retries_429 + 1):
            self.limiter.acquire()
            req = urllib.request.Request(self.base + path + qs, data=data,
                                         headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                raw = e.read().decode()
                code = None
                try:
                    code = json.loads(raw).get("error", {}).get("code")
                except Exception:                               # noqa: BLE001
                    pass
                # An order POST is never retried: a 429 on a send could still have landed,
                # and a duplicate send is worse than a missed fill.
                if e.code == 429 and method.upper() == "GET" and attempt < self.retries_429:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise KalshiError(e.code, raw, code) from None
        raise KalshiError(429, "rate limited after retries", "too_many_requests")

    # ---------------------------------------------------------------- public data
    def markets(self, series_ticker: str, status: str = "open", limit: int = 200) -> list[dict]:
        out, cursor, page = [], "", 0
        while page < 12:
            p = {"series_ticker": series_ticker, "status": status, "limit": limit}
            if cursor:
                p["cursor"] = cursor
            d = self._request("GET", "/markets", p)
            out += d.get("markets", [])
            cursor = d.get("cursor") or ""
            page += 1
            if not cursor:
                break
        return out

    def orderbook(self, ticker: str) -> dict:
        return self._request("GET", f"/markets/{ticker}/orderbook")

    def market(self, ticker: str) -> dict:
        """One market, unauthenticated. `status` and `result` are how demo mode settles a
        simulated position without an account: the exchange publishes the outcome whether
        or not anybody held it."""
        return self._request("GET", f"/markets/{ticker}").get("market", {})

    # ---------------------------------------------------------------- trading
    def create_order(self, ticker: str, side: str, count: int, price_cents: int,
                     client_order_id: str, action: str = "buy",
                     time_in_force: str = "immediate_or_cancel",
                     dry_run: bool = False, reveal_signature: bool = False) -> dict:
        """Place an order through the v2 endpoint.

        `POST /portfolio/orders` returns HTTP 410 `deprecated_v1_order_endpoint`; the live
        endpoint is `POST /portfolio/events/orders` and its contract is materially
        different, so this is not a path rename:

        * `side` is **bid/ask on the YES leg**, not yes/no. Buying NO is selling YES, so
          our "no" becomes `ask` and its price is the YES price, 1 - our cost.
        * `count` and `price` are fixed-point *strings* in contracts and **dollars**
          ("1.00", "0.0100"), not integers and cents.
        * `self_trade_prevention_type` is required.
        * The GTC spelling is `good_till_canceled`, one L.

        `client_order_id` survives into v2, so idempotency is unchanged.
        """
        if side not in ("yes", "no"):
            raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
        if action != "buy":
            raise ValueError("only buying is implemented; selling is not part of the strategy")
        tif = {"good_till_cancelled": "good_till_canceled"}.get(time_in_force, time_in_force)
        if tif not in ("fill_or_kill", "good_till_canceled", "immediate_or_cancel"):
            raise ValueError(f"unsupported time_in_force {time_in_force!r}")
        # Buying NO at c cents == selling YES at (100 - c) cents.
        yes_side = "bid" if side == "yes" else "ask"
        yes_price_cents = price_cents if side == "yes" else 100 - price_cents
        body = {"ticker": ticker, "side": yes_side,
                "count": f"{int(count)}.00", "price": f"{yes_price_cents / 100:.4f}",
                "time_in_force": tif, "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": client_order_id}
        if dry_run:
            return {"dry_run": self.build_request("POST", ORDERS_PATH, body=body,
                                                  reveal_signature=reveal_signature)}
        if not self.allow_orders:
            raise KalshiError(0, "this KalshiClient was not built for trading "
                                 "(allow_orders is False): a market-data client cannot "
                                 "place an order. Build it with from_config(trading=True).",
                              "orders_not_allowed")
        return self._request("POST", ORDERS_PATH, body=body)

    def cancel_order(self, order_id: str) -> dict:
        return self._request("DELETE", f"{ORDERS_PATH}/{order_id}")

    def get_order(self, order_id: str) -> dict:
        """v2 does not document a single-order read; fall back to the v1 path, which is
        still live for reads (only the order POST returns 410)."""
        try:
            return self._request("GET", f"{ORDERS_PATH}/{order_id}")
        except KalshiError as e:
            if e.status in (404, 405, 410):
                return self._request("GET", f"/portfolio/orders/{order_id}")
            raise

    def orders(self, ticker: str | None = None, status: str | None = None,
               limit: int = 100) -> list[dict]:
        p = {"limit": limit}
        if ticker:
            p["ticker"] = ticker
        if status:
            p["status"] = status
        return self._request("GET", "/portfolio/orders", p).get("orders", [])

    def balance(self) -> dict:
        return self._request("GET", "/portfolio/balance")

    def positions(self, limit: int = 200) -> list[dict]:
        return self._request("GET", "/portfolio/positions",
                             {"limit": limit, "count_filter": "position"}).get("market_positions", [])


# -------------------------------------------------------------------- shaping

def book_levels(book: dict) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """(yes_levels, no_levels) as (price_dollars, contracts), best price first.

    Accepts either a raw /orderbook response or the inner book that MarketState carries,
    and normalises Kalshi's two shapes: `*_dollars` levels are already in dollars, the
    legacy `yes`/`no` levels are in cents. Both sides are *bids* -- Kalshi has no ask
    book; an offer to sell YES is a bid on NO.
    """
    ob = book.get("orderbook_fp") or book.get("orderbook") or book or {}
    scale = 1.0 if ("yes_dollars" in ob or "no_dollars" in ob) else 100.0
    def side(*names):
        raw = None
        for n in names:
            if ob.get(n):
                raw = ob[n]
                break
        out = [(float(p) / scale, float(q)) for p, q in (raw or []) if float(q) > 0]
        out.sort(key=lambda pq: -pq[0])
        return out
    return side("yes_dollars", "yes"), side("no_dollars", "no")


def best_prices(book: dict) -> tuple[float, float]:
    """(yes_bid, yes_ask) in dollars from a Kalshi orderbook.

    Kalshi quotes both sides as bids; the yes ask is 1 - best no bid. An empty offer side
    prices at 1.0, exactly as probe.py:quote_series treated a missing ask -- so a market
    with nothing offered fails the entry-cost ceiling instead of looking free.
    """
    ob = book.get("orderbook_fp") or book.get("orderbook") or {}
    yes = ob.get("yes_dollars") or ob.get("yes") or []
    no = ob.get("no_dollars") or ob.get("no") or []
    scale = 1.0 if ("yes_dollars" in ob or "no_dollars" in ob) else 100.0
    yb = max((float(p) / scale for p, _q in yes), default=0.0)
    nb = max((float(p) / scale for p, _q in no), default=0.0)
    ya = (1.0 - nb) if nb > 0 else 1.0
    return yb, ya


def market_state(market: dict, book: dict, station: str, quote_time: dt.datetime) -> MarketState | None:
    strike = parse_strike(market.get("title", ""))
    if strike is None:
        return None
    yb, ya = best_prices(book)
    close = market.get("close_time")
    return MarketState(
        ticker=market["ticker"],
        series=market.get("event_ticker", market["ticker"]).split("-")[0],
        station=station,
        strike=strike,
        yes_bid=yb,
        yes_ask=ya,
        quote_time=quote_time,
        volume=float(market.get("volume_fp") or market.get("volume") or 0),
        book=book.get("orderbook_fp") or book.get("orderbook"),
        close_time=parse_utc(close) if close else None,
    )
