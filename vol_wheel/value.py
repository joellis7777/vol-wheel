"""Value scan across expiries (Jordan, 2026-12-06): flag any option that is priced well above the volatility the
underlying has actually been delivering, whatever its expiry (weeklies to ~2 months), not only the ~45-DTE monthly.

The edge a seller can expect comes from implied vol above the realized vol that follows (the backtests: at IV = 1.0x
realized the MSTR put book made ~0%, at 1.15x 16%/yr, at 1.3x 31%/yr), not from the premium's size or its theta:
theta is the market's charge for the moves it expects, and it is earned only if the moves come in smaller. So each
option is compared with its fair price at a realized-vol forecast, and the difference is the edge.

  fair vol   rv = HAR-style blend sqrt(0.35 HV5^2 + 0.35 HV20^2 + 0.30 HV60^2): on SPY 2011-26 it forecast the
             next 6 and 21 days' realized vol better than HV10, HV20, HV60 or max(HV20, HV60) (lowest error, ~no
             bias at 21 days). It keeps today's turbulence in (vol clusters: right after a crash day, the next week's
             options aren't rich just because the month before was calm). Turned into a calendar-time vol for each
             expiry by its trading days: fair = rv x sqrt((trading days / 252) / (calendar days / 365)). A Friday quote on a Monday
             expiry covers 3 calendar days but 1 trading day, so its quoted IV looks ~30% low; this undoes that.
  ratio      ATM IV of the expiry / fair vol. The skew is kept: each strike's fair IV = its IV x fair / ATM IV, so
             a put is "rich" only by the expiry's overall premium, not by the crash insurance in the skew.
  edge       sell price (mid minus a quarter of the spread and the commission) minus the fair price, as % of the
             collateral (strike for puts, price for calls), per trade and annualized (x 365 / DTE).
  filters    DTE window, delta band, spread and open interest; expiries that span an earnings report are skipped
             (single stocks); a candidate needs the expiry's ratio and its own per-trade edge above the minimums.
Annualized edge favors short expiries (edge per year ~ 1/sqrt(DTE) for the same vol gap) and so does their risk per
day (gamma); the card shows both the per-trade and the annualized figure. Config: `value_scan` in rules.yaml.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd

from .levels import spans_report


def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S: float, K: float, T: float, iv: float, cp: str, r: float = 0.0) -> float:
    if T <= 0 or iv <= 0:
        return max(S - K, 0.0) if cp == "C" else max(K - S, 0.0)
    d1 = (math.log(S / K) + (r + iv * iv / 2) * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    if cp == "C":
        return S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1)


def har_rv(close: pd.Series, weights=(0.35, 0.35, 0.30), windows=(5, 20, 60)) -> float:
    """Realized-vol forecast (annualized, decimal): blend of 5-, 20- and 60-day realized variance."""
    r = np.log(close.astype(float)).diff().dropna()
    if len(r) < max(windows):
        return float("nan")
    var = sum(w * float((r.iloc[-n:] ** 2).mean()) * 252 for w, n in zip(weights, windows))
    return math.sqrt(var)


def trading_days(asof: date, expiry: date) -> int:
    """Weekday sessions from the close of `asof` to the close of `expiry` (holidays not removed)."""
    return int(np.busday_count(asof + timedelta(days=1), expiry + timedelta(days=1)))


def fair_vol(rv: float, dte: int, tdays: int) -> float:
    """Realized vol per trading year expressed per calendar year for this expiry, so it compares with quoted IV."""
    if dte <= 0 or tdays <= 0:
        return float("nan")
    return rv * math.sqrt((tdays / 252.0) / (dte / 365.0))


def atm_iv(exp_opts: pd.DataFrame, price: float) -> float:
    """IV at the strike nearest the price (mean of the put and call there)."""
    o = exp_opts[np.isfinite(exp_opts["iv"]) & (exp_opts["iv"] > 0)]
    if o.empty:
        return float("nan")
    k = o.iloc[(o["strike"] - price).abs().argsort()[:1]]["strike"].iloc[0]
    return float(o[o["strike"] == k]["iv"].mean())


def value_scan(opts: pd.DataFrame, price: float, rv: float, asof: date, cfg: dict,
               report: str | None = None, timing: str | None = None) -> dict:
    """{rv, expiries: [{expiry, dte, tdays, atm_iv, fair_vol, ratio, skipped}], puts: [...], calls: [...],
    flagged: {P: bool, C: bool}}. Candidates are the best strike per expiry, top `top_n` by annualized edge."""
    out = {"rv": rv, "expiries": [], "puts": [], "calls": [], "flagged": {"P": False, "C": False}, "note": None}
    if opts.empty or not (np.isfinite(rv) and rv > 0) or not price > 0:
        out["note"] = "no chain or no realized vol"
        return out
    lo, hi = cfg["dte"]
    dlo, dhi = cfg["delta"]
    r = cfg.get("rate", 0.04)
    comm = cfg.get("commission", 0.65) / 100.0
    best = {"P": [], "C": []}
    for exp, eo in opts[(opts["dte"] >= lo) & (opts["dte"] <= hi)].groupby("expiry"):
        dte = int(eo["dte"].iloc[0])
        td = trading_days(asof, exp)
        row = {"expiry": exp.isoformat(), "dte": dte, "tdays": td, "atm_iv": None, "fair_vol": None,
               "ratio": None, "skipped": None}
        out["expiries"].append(row)
        if spans_report(report, timing, exp):
            row["skipped"] = f"spans earnings {report}"
            continue
        a = atm_iv(eo, price)
        fv = fair_vol(rv, dte, td)
        if not (np.isfinite(a) and a > 0 and np.isfinite(fv) and fv > 0):
            row["skipped"] = "no ATM IV"
            continue
        ratio = a / fv
        row.update(atm_iv=a, fair_vol=fv, ratio=ratio)
        if ratio < cfg["min_ratio"]:
            continue
        T = dte / 365.0
        for side in ("P", "C"):
            o = eo[(eo["type"] == side) & ((eo["strike"] < price) if side == "P" else (eo["strike"] > price))]
            o = o[(o["delta"].abs() * 100 >= dlo) & (o["delta"].abs() * 100 <= dhi)]
            picks = []
            for _, x in o.iterrows():
                bid, ask, mid = x["bid"], x["ask"], x["mid"]
                if not (np.isfinite(bid) and np.isfinite(ask)) or bid <= 0 or mid <= 0 or x["oi"] < cfg["min_open_interest"]:
                    continue
                spread = ask - bid
                if spread > cfg["max_spread_pct"] / 100 * mid and spread > cfg["max_spread_abs"] + 1e-9:
                    continue
                if not (np.isfinite(x["iv"]) and x["iv"] > 0):
                    continue
                K = float(x["strike"])
                net = mid - cfg.get("spread_cost_frac", 0.25) * spread - comm
                fair = bs(price, K, T, float(x["iv"]) * fv / a, side, r)
                base = K if side == "P" else price
                edge_pct = (net - fair) / base * 100
                if edge_pct < cfg["min_edge_pct"]:
                    continue
                picks.append({"side": side, "expiry": exp.isoformat(), "dte": dte, "strike": K,
                              "delta": float(x["delta"]), "bid": float(bid), "ask": float(ask), "mid": float(mid),
                              "iv": float(x["iv"]), "oi": float(x["oi"]), "spread_pct": spread / mid * 100,
                              "yield_pct": net / base * 100, "yield_ann_pct": net / base * 100 * 365 / dte,
                              "fair": fair, "edge_pct": edge_pct, "edge_ann_pct": edge_pct * 365 / dte,
                              "ratio": ratio, "atm_iv": a, "fair_vol": fv,
                              "breakeven": K - net if side == "P" else K + net})
            if picks:
                best[side].append(max(picks, key=lambda c: c["edge_ann_pct"]))
    for side, key in (("P", "puts"), ("C", "calls")):
        cands = [_round(c) for c in sorted(best[side], key=lambda c: -c["edge_ann_pct"])[: cfg.get("top_n", 3)]]
        out[key] = cands
        out["flagged"][side] = any(c["ratio"] >= cfg["flag_ratio"] and c["edge_ann_pct"] >= cfg["flag_edge_ann_pct"]
                                   for c in cands)
    out["expiries"] = [_round(e) for e in out["expiries"]]
    return out


def _round(d: dict, nd: int = 4) -> dict:
    """latest.json is committed every 15 minutes: keep it small."""
    return {k: (round(v, nd) if isinstance(v, float) and np.isfinite(v) else v) for k, v in d.items()}
