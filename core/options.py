from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_price_greeks(spot: float, strike: float, years: float, rate: float, sigma: float, option_type: str):
    """Black-Scholes theoretical value and Greeks; these are model estimates, not exchange quotes."""
    if min(spot, strike, years, sigma) <= 0:
        return (np.nan,) * 5
    root_t = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * years) / (sigma * root_t)
    d2 = d1 - sigma * root_t
    disc = math.exp(-rate * years)
    gamma = _pdf(d1) / (spot * sigma * root_t)
    vega = spot * _pdf(d1) * root_t / 100.0  # per 1 volatility point
    if option_type == "CE":
        price = spot * _cdf(d1) - strike * disc * _cdf(d2)
        delta = _cdf(d1)
        theta = (-(spot * _pdf(d1) * sigma) / (2 * root_t) - rate * strike * disc * _cdf(d2)) / 365.0
    else:
        price = strike * disc * _cdf(-d2) - spot * _cdf(-d1)
        delta = _cdf(d1) - 1.0
        theta = (-(spot * _pdf(d1) * sigma) / (2 * root_t) + rate * strike * disc * _cdf(-d2)) / 365.0
    return price, delta, gamma, theta, vega


def implied_vol_and_greeks(spot: float, strike: float, years: float, market_price: float,
                           option_type: str, rate: float = 0.07):
    """Infer model IV from LTP by bisection; result is an estimate with simplifying assumptions."""
    try:
        if not np.isfinite(market_price) or market_price <= 0 or years <= 1e-6:
            return (np.nan,) * 5
        intrinsic = max(spot - strike, 0.0) if option_type == "CE" else max(strike - spot, 0.0)
        if market_price + 1e-6 < intrinsic:
            return (np.nan,) * 5
        low, high = 0.01, 4.0
        for _ in range(64):
            mid = (low + high) / 2
            model_price = bs_price_greeks(spot, strike, years, rate, mid, option_type)[0]
            if not np.isfinite(model_price):
                return (np.nan,) * 5
            if model_price > market_price:
                high = mid
            else:
                low = mid
        iv = (low + high) / 2
        _, delta, gamma, theta, vega = bs_price_greeks(spot, strike, years, rate, iv, option_type)
        return iv * 100, delta, gamma, theta, vega
    except (ValueError, ZeroDivisionError, OverflowError):
        return (np.nan,) * 5


def apply_greeks(chain: pd.DataFrame, spot: float, expiry_text: str, exchange_greeks: pd.DataFrame | None = None,
                 rate: float = 0.07) -> pd.DataFrame:
    """Use Angel's Greeks when returned; otherwise label model-derived IV/Greeks explicitly."""
    if chain is None or chain.empty:
        return pd.DataFrame() if chain is None else chain
    out = chain.copy()
    for col in ("iv", "delta", "gamma", "theta", "vega"):
        out[col] = np.nan
    out["greeks_source"] = "Model estimate"

    if exchange_greeks is not None and not exchange_greeks.empty:
        g = exchange_greeks.copy()
        aliases = {
            "strikePrice": "strike", "optionType": "option_type", "impliedVolatility": "iv",
            "delta": "delta", "gamma": "gamma", "theta": "theta", "vega": "vega",
        }
        g = g.rename(columns={k: v for k, v in aliases.items() if k in g.columns})
        if {"strike", "option_type"}.issubset(g.columns):
            g["strike"] = pd.to_numeric(g["strike"], errors="coerce")
            g["option_type"] = g["option_type"].astype(str).str.upper()
            for col in ("iv", "delta", "gamma", "theta", "vega"):
                if col in g:
                    g[col] = pd.to_numeric(g[col], errors="coerce")
            keys = ["strike", "option_type"]
            g = g.drop_duplicates(keys, keep="last")
            out = out.drop(columns=[c for c in ("iv", "delta", "gamma", "theta", "vega", "greeks_source") if c in out])
            out = out.merge(g[keys + [c for c in ("iv", "delta", "gamma", "theta", "vega") if c in g]], on=keys, how="left")
            exchange_cols = [c for c in ("iv", "delta", "gamma", "theta", "vega") if c in out]
            out["greeks_source"] = np.where(out[exchange_cols].notna().any(axis=1), "Angel One API", "Model estimate")

    expiry = pd.to_datetime(expiry_text, format="%d%b%Y", errors="coerce")
    if pd.isna(expiry):
        return out
    expiry = expiry.tz_localize(IST)
    now = datetime.now(IST)
    years = max((expiry + pd.Timedelta(hours=15, minutes=30) - now).total_seconds(), 60.0) / (365.0 * 24 * 3600)
    missing = out["iv"].isna() | out["delta"].isna() | out["gamma"].isna() | out["theta"].isna() | out["vega"].isna()
    for i in out.index[missing]:
        row = out.loc[i]
        values = implied_vol_and_greeks(float(spot), float(row["strike"]), years,
                                        float(row["ltp"]), str(row["option_type"]), rate)
        for col, value in zip(("iv", "delta", "gamma", "theta", "vega"), values):
            if pd.isna(out.at[i, col]):
                out.at[i, col] = value
    return out


def option_metrics(chain: pd.DataFrame, spot: float) -> dict:
    empty = {
        "pcr_oi": np.nan, "pcr_volume": np.nan, "call_oi": 0.0, "put_oi": 0.0,
        "call_wall": None, "put_wall": None, "max_pain": None, "atm_iv": np.nan,
        "call_oi_change": np.nan, "put_oi_change": np.nan, "straddle_premium": np.nan,
        "atm_call_ltp": np.nan, "atm_put_ltp": np.nan,
        "estimated_gex": np.nan, "strike_table": pd.DataFrame(),
    }
    if chain is None or chain.empty:
        return empty
    x = chain.copy()
    for col in ("openInterest", "volume", "ltp", "strike", "gamma"):
        if col not in x:
            x[col] = np.nan
        x[col] = pd.to_numeric(x[col], errors="coerce")
    ce = x[x.option_type == "CE"]
    pe = x[x.option_type == "PE"]
    coi = float(ce.openInterest.fillna(0).sum())
    poi = float(pe.openInterest.fillna(0).sum())
    cv = float(ce.volume.fillna(0).sum())
    pv = float(pe.volume.fillna(0).sum())
    table = x.pivot_table(index="strike", columns="option_type", values="openInterest", aggfunc="sum").fillna(0)
    for name in ("CE", "PE"):
        if name not in table:
            table[name] = 0.0
    table["total_oi"] = table["CE"] + table["PE"]
    call_wall = float(ce.loc[ce.openInterest.idxmax(), "strike"]) if not ce.empty and ce.openInterest.fillna(0).max() > 0 else None
    put_wall = float(pe.loc[pe.openInterest.idxmax(), "strike"]) if not pe.empty and pe.openInterest.fillna(0).max() > 0 else None

    # Max pain over quoted strikes for this selected expiry/window.
    strikes = np.array(sorted(x.strike.dropna().unique()), dtype=float)
    max_pain = None
    if len(strikes) and len(table):
        call_oi = table["CE"].reindex(strikes).fillna(0).to_numpy()
        put_oi = table["PE"].reindex(strikes).fillna(0).to_numpy()
        payouts = []
        for settlement in strikes:
            call_pay = np.maximum(settlement - strikes, 0) * call_oi
            put_pay = np.maximum(strikes - settlement, 0) * put_oi
            payouts.append(float(call_pay.sum() + put_pay.sum()))
        max_pain = float(strikes[int(np.argmin(payouts))])

    # Approximate spot gamma exposure proxy, not exchange-published dealer GEX.
    lot_col = pd.to_numeric(x.get("lot_size", pd.Series(index=x.index, dtype=float)), errors="coerce")
    if x.gamma.notna().any() and x.openInterest.notna().any() and lot_col.notna().all() and (lot_col > 0).all():
        sign = np.where(x.option_type.eq("CE"), 1.0, -1.0)
        gex = x.gamma.fillna(0) * x.openInterest.fillna(0) * lot_col * (float(spot) ** 2) * 0.01 * sign
        estimated_gex = float(gex.sum())
    else:
        estimated_gex = np.nan
    atm_distance = (x.strike - float(spot)).abs()
    atm_strike = x.loc[atm_distance.idxmin(), "strike"] if atm_distance.notna().any() else np.nan
    atm_rows = x[x.strike == atm_strike]
    atm_iv = float(atm_rows.iv.mean()) if "iv" in atm_rows and atm_rows.iv.notna().any() else np.nan
    atm_ce = atm_rows[atm_rows.option_type == "CE"]
    atm_pe = atm_rows[atm_rows.option_type == "PE"]
    atm_call_ltp = float(atm_ce.ltp.iloc[0]) if not atm_ce.empty and pd.notna(atm_ce.ltp.iloc[0]) else np.nan
    atm_put_ltp = float(atm_pe.ltp.iloc[0]) if not atm_pe.empty and pd.notna(atm_pe.ltp.iloc[0]) else np.nan
    call_change = pd.to_numeric(ce.get("oi_change_since_observation", pd.Series(index=ce.index, dtype=float)), errors="coerce").sum(min_count=1)
    put_change = pd.to_numeric(pe.get("oi_change_since_observation", pd.Series(index=pe.index, dtype=float)), errors="coerce").sum(min_count=1)
    return {
        "pcr_oi": poi / coi if coi > 0 else np.nan,
        "pcr_volume": pv / cv if cv > 0 else np.nan,
        "call_oi": coi, "put_oi": poi, "call_volume": cv, "put_volume": pv,
        "call_wall": call_wall, "put_wall": put_wall, "max_pain": max_pain,
        "atm_iv": atm_iv, "atm_call_ltp": atm_call_ltp, "atm_put_ltp": atm_put_ltp,
        "straddle_premium": (atm_call_ltp + atm_put_ltp) if np.isfinite(atm_call_ltp) and np.isfinite(atm_put_ltp) else np.nan,
        "call_oi_change": float(call_change) if pd.notna(call_change) else np.nan,
        "put_oi_change": float(put_change) if pd.notna(put_change) else np.nan,
        "estimated_gex": estimated_gex,
        "strike_table": table.reset_index(),
    }
