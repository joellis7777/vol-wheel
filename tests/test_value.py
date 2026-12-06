"""Value scan across expiries (vol_wheel/value.py)."""
from datetime import date, timedelta

import numpy as np
import pandas as pd

from vol_wheel import alerts, data, value
from conftest import ASOF, make_chain_payload


def _opts(atm_iv=0.30, expiries=(7, 14, 28, 49)):
    exps = [ASOF + timedelta(days=d) for d in expiries]
    return data.parse_chain(make_chain_payload(price=100.0, atm_iv=atm_iv, expiries=exps), asof=ASOF)["options"]


def test_trading_days_and_weekend_fair_vol():
    fri = date(2026, 10, 2)
    assert value.trading_days(fri, fri + timedelta(days=3)) == 1     # Friday -> Monday: one session
    assert value.trading_days(fri, fri + timedelta(days=7)) == 5
    # one session over three calendar days: the quoted (calendar) vol that matches it is ~31% lower
    assert abs(value.fair_vol(0.20, 3, 1) - 0.20 * np.sqrt((1 / 252) / (3 / 365))) < 1e-12


def test_har_rv_blends_windows():
    rng = np.random.default_rng(0)
    r = np.r_[rng.normal(0, 0.01, 60), rng.normal(0, 0.03, 5)]      # calm, then a rough week
    close = pd.Series(100 * np.exp(np.cumsum(r)))
    hv5 = np.sqrt((r[-5:] ** 2).mean() * 252)
    hv60 = np.sqrt((r[-60:] ** 2).mean() * 252)
    assert hv60 < value.har_rv(close) < hv5


def test_rich_chain_is_flagged_and_cheap_one_is_not(rules):
    cfg = rules["value_scan"]
    rich = value.value_scan(_opts(0.30), 100.0, 0.20, ASOF, cfg)         # IV 30 vs realized 20
    assert rich["flagged"]["P"] and rich["puts"]
    c = rich["puts"][0]
    assert c["ratio"] > 1.2 and c["edge_pct"] > 0 and c["strike"] < 100
    assert [x["edge_ann_pct"] for x in rich["puts"]] == sorted((x["edge_ann_pct"] for x in rich["puts"]), reverse=True)
    assert len({x["expiry"] for x in rich["puts"]}) == len(rich["puts"])  # best strike per expiry
    cheap = value.value_scan(_opts(0.30), 100.0, 0.40, ASOF, cfg)        # IV below realized
    assert not cheap["flagged"]["P"] and not cheap["puts"]


def test_expiry_spanning_earnings_is_skipped(rules):
    report = (ASOF + timedelta(days=10)).isoformat()
    res = value.value_scan(_opts(0.30), 100.0, 0.20, ASOF, rules["value_scan"], report, "amc")
    skipped = [e for e in res["expiries"] if e["skipped"]]
    assert {e["dte"] for e in skipped} == {14, 28, 49}
    assert all(c["dte"] == 7 for c in res["puts"])


def _ticker(flag=True):
    v = value.value_scan(_opts(0.30), 100.0, 0.20, ASOF, {"dte": [5, 60], "delta": [10, 35], "max_spread_pct": 15,
                         "max_spread_abs": 0.05, "min_open_interest": 50, "min_ratio": 1.0, "min_edge_pct": 0.05,
                         "flag_ratio": 1.2 if flag else 9.0, "flag_edge_ann_pct": 5})
    return {"symbol": "SPY", "action": "NO_SHORT", "price": 100.0, "regime": "Mid", "ivr": 20,
            "ivr_source": "VIX", "value": v}


def test_value_alert_once_per_three_days(rules):
    msgs, st = alerts.evaluate({"tickers": [_ticker()]}, {}, "2026-10-02", rules)
    trig = sorted(m["trigger"] for m in msgs)
    assert trig == ["VALUE_CALL", "VALUE_PUT"]
    put = next(m for m in msgs if m["trigger"] == "VALUE_PUT")
    assert put["title"] == "VALUE PUT · SPY" and "→ Sell SPY" in put["body"] and "fair" in put["body"]
    call = next(m for m in msgs if m["trigger"] == "VALUE_CALL")
    assert "Covered only" in call["body"]
    for m in msgs:
        sym, t, rec = m["apply"]
        st["tickers"][sym]["alerts"][t] = rec
    assert alerts.evaluate({"tickers": [_ticker()]}, st, "2026-10-04", rules)[0] == []
    assert len(alerts.evaluate({"tickers": [_ticker()]}, st, "2026-10-05", rules)[0]) == 2
    assert alerts.evaluate({"tickers": [_ticker(flag=False)]}, {}, "2026-10-02", rules)[0] == []
