"""Boot reconciliation refuses to trade on an unexplained break."""
from __future__ import annotations

import datetime as dt

import pytest

from wxbot.oplog import OpLog
from wxbot.reconcile import local_positions, reconcile, reconcile_or_refuse
from wxbot.store import Store
from wxbot.types import Signal

T = dt.datetime(2026, 8, 20, 18, 0, tzinfo=dt.UTC)


class FakeClient:
    def __init__(self, positions, statuses=None):
        self._pos = positions
        self._status = statuses or {}

    def positions(self, limit=200):
        return [{"ticker": k, "position": v} for k, v in self._pos.items()]

    def _request(self, method, path, params=None, body=None):
        ticker = path.rsplit("/", 1)[-1]
        return {"market": {"status": self._status.get(ticker, "active")}}


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "r.sqlite3"))
    yield s
    s.close()


def seed_fill(store, cfg, ticker, side, contracts, mode="micro_pilot"):
    sig = Signal(ticker=ticker, series="KXHIGHNY", station="NYC", side=side,
                 target=1.0 if side == "yes" else 0.0, entry_cost_cents=40.0, threshold=81,
                 confirmed_floor=82.0, fire_valid_time=T, fire_fetch_time=T, signal_time=T,
                 market_quote_time=T, metar_gap=-5, tradeable=True)
    sid = store.record_signal(sig, mode, cfg.sha256, None)
    coid = f"{ticker}-{side}"
    store.record_intent(coid, sid, sig, contracts, 40.0, mode, cfg.sha256, "seed",
                        city_day=cfg.city_day("NYC", T), portfolio_day=cfg.portfolio_day(T))
    store.update_order(coid, status="filled", filled_contracts=contracts)


def test_clean_reconciliation(cfg, store):
    seed_fill(store, cfg, "KXHIGHNY-26AUG20-B80.5", "yes", 5)
    seed_fill(store, cfg, "KXHIGHMIA-26AUG20-T90", "no", 3)
    r = reconcile(store, FakeClient({"KXHIGHNY-26AUG20-B80.5": 5,
                                     "KXHIGHMIA-26AUG20-T90": -3}), cfg)
    assert r.ok and r.checked == 2 and not r.settled


def test_no_side_is_negative_locally(cfg, store):
    seed_fill(store, cfg, "KXHIGHMIA-26AUG20-T90", "no", 3)
    assert local_positions(store) == {"KXHIGHMIA-26AUG20-T90": -3}


def test_size_mismatch_refuses_to_trade(cfg, store, tmp_path):
    seed_fill(store, cfg, "KXHIGHNY-26AUG20-B80.5", "yes", 5)
    client = FakeClient({"KXHIGHNY-26AUG20-B80.5": 2})
    r = reconcile(store, client, cfg)
    assert not r.ok and r.unexplained[0].local == 5 and r.unexplained[0].remote == 2
    with pytest.raises(SystemExit) as e:
        reconcile_or_refuse(store, client, cfg, OpLog(str(tmp_path), echo=False))
    assert e.value.code == 3


def test_position_we_do_not_know_about_refuses_to_trade(cfg, store, tmp_path):
    """An exchange position with no local record is the dangerous direction."""
    client = FakeClient({"KXHIGHTATL-26AUG20-B94.5": 40})
    with pytest.raises(SystemExit):
        reconcile_or_refuse(store, client, cfg, OpLog(str(tmp_path), echo=False))


def test_settled_market_is_classified_not_fatal(cfg, store, tmp_path):
    seed_fill(store, cfg, "KXHIGHNY-26AUG20-B80.5", "yes", 5)
    client = FakeClient({}, statuses={"KXHIGHNY-26AUG20-B80.5": "settled"})
    r = reconcile(store, client, cfg)
    assert r.ok and len(r.settled) == 1
    reconcile_or_refuse(store, client, cfg, OpLog(str(tmp_path), echo=False))   # no exit


def test_open_market_with_no_exchange_position_is_fatal(cfg, store, tmp_path):
    seed_fill(store, cfg, "KXHIGHNY-26AUG20-B80.5", "yes", 5)
    client = FakeClient({}, statuses={"KXHIGHNY-26AUG20-B80.5": "active"})
    r = reconcile(store, client, cfg)
    assert not r.ok and "no position" in r.unexplained[0].reason
