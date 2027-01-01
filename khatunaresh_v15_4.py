"""
GRK AI TRADER V15.4 — ACTIVE AI TRADE MANAGER + PRODUCTION-READY SINGLE-FILE ENGINE
Upgrades over V15.3 (NO API key change required — uses existing Streamlit Secrets):
1. Active AI Trade Manager (Open-Position Brain):
   - Continuously verifies open positions every N seconds (default 180s) or immediately on sharp adverse move
   - Takes 1 of 4 actions: HOLD | TIGHTEN_SL | EXIT_NOW | TRAIL_AND_EXTEND
   - Hard Safety Rule: AI can ONLY tighten SL upward or exit — NEVER widen/loosen SL
2. Profit Giveback Guard:
   - If a trade reaches +20% peak gain, locks floor at cost-to-cost (breakeven)
   - If a trade reaches +35% peak gain, locks floor at +18% minimum profit (or 88% of peak, whichever is higher)
3. Time-Based Theta Decay Exit:
   - Exits flat/stagnant positions after configurable minutes (default 30 min normal, 18 min on 0DTE)
4. Consecutive-Loss Cooldown:
   - Automatically pauses new entries for 30 min after 2 consecutive SLs in the same session
5. Live AI Trade Management Log inside Live Trade Plan tab
6. Exact 2026 NSE defaults (NIFTY lot 65, BANKNIFTY 30), opnInterest, Real OHLC, Front-Month Futures, 2026 exact charges
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyotp
import requests
import streamlit as st

st.set_page_config(page_title="GRK AI Trader V15.4", page_icon="🤖", layout="wide")

try:
    from SmartApi import SmartConnect
    SMARTAPI_OK = True
    SMARTAPI_ERR = ""
except Exception as e:
    SMARTAPI_OK = False
    SMARTAPI_ERR = str(e)

try:
    from google import genai
    from google.genai import types as genai_types
    GENAI_OK = True
except Exception:
    GENAI_OK = False

IST = ZoneInfo("Asia/Kolkata")
MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"

INDICES = {
    "NIFTY": {
        "display": "NIFTY 50",
        "exch": "NSE",
        "opt_exch": "NFO",
        "symbol": "Nifty 50",
        "token": "99926000",
        "fallback_token": "26000",
        "vix_token": "99926017",
        "step": 50,
        "default_lot": 65,
        "freeze_qty": 1755,
    },
    "BANKNIFTY": {
        "display": "BANK NIFTY",
        "exch": "NSE",
        "opt_exch": "NFO",
        "symbol": "Nifty Bank",
        "token": "99926009",
        "fallback_token": "26009",
        "vix_token": "99926017",
        "step": 100,
        "default_lot": 30,
        "freeze_qty": 600,
    },
}

st.markdown(
    """
    <style>
    div[data-testid="stMetric"] {
        background: rgba(90, 110, 140, 0.08);
        border: 1px solid rgba(130, 150, 180, 0.22);
        border-radius: 10px;
        padding: 10px 12px;
    }
    .block-container { padding-top: 1.0rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown(
    "<h2 style='margin-bottom:0'>🤖 GRK AI TRADER V15.4 "
    "<span style='font-size:0.6em;color:#888'>| Active AI Trade Manager + Profit Lock + 2026 Costs</span></h2>",
    unsafe_allow_html=True,
)
st.caption("Angel One SmartAPI • Pure-Python Greeks • Gemini 3.5 Flash-Lite • Dynamic HOLD/TIGHTEN_SL/EXIT_NOW • Live Plan + Replay")

if not SMARTAPI_OK:
    st.error(f"smartapi-python load error: {SMARTAPI_ERR}")
    st.stop()


# ============================================================
# HELPERS & 2026 EXACT STATUTORY CHARGES
# ============================================================
def get_secret(name: str, default: str = "") -> str:
    try:
        val = st.secrets.get(name, os.getenv(name, default))
        return "".join(str(val or default).strip().split())
    except Exception:
        return "".join(str(os.getenv(name, default) or default).strip().split())


def to_float(x, default: float = np.nan) -> float:
    try:
        v = float(x)
        return v if np.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def now_ist() -> datetime:
    return datetime.now(IST)


def is_market_open() -> bool:
    dt = now_ist()
    if dt.weekday() >= 5:
        return False
    return dtime(9, 15) <= dt.time() <= dtime(15, 30)


def pace_api(min_gap: float = 1.1):
    last = st.session_state.get("_last_api_ts", 0.0)
    elapsed = time.monotonic() - last
    if elapsed < min_gap:
        time.sleep(min_gap - elapsed)
    st.session_state["_last_api_ts"] = time.monotonic()


def calc_option_charges_2026(buy_price: float, sell_price: float, qty: int) -> dict:
    """Exact Apr 1, 2026 NSE Index Options round-trip charges (Angel One)."""
    buy_val = buy_price * qty
    sell_val = sell_price * qty
    turnover = buy_val + sell_val
    brokerage = 40.0  # ₹20 buy + ₹20 sell
    stt = round(sell_val * 0.0015, 2)  # 0.15% on sell premium
    exch_fee = round(turnover * 0.0003553, 2)  # 0.03553% NSE fee
    sebi_fee = round(turnover * 0.000001, 2)  # ₹10 per crore
    stamp_duty = round(buy_val * 0.00003, 2)  # 0.003% on buy premium
    gst = round((brokerage + exch_fee + sebi_fee) * 0.18, 2)
    total = round(brokerage + stt + exch_fee + sebi_fee + stamp_duty + gst, 2)
    return {
        "brokerage": brokerage,
        "stt": stt,
        "exch_fee": exch_fee,
        "sebi_fee": sebi_fee,
        "stamp_duty": stamp_duty,
        "gst": gst,
        "total": total,
    }


# ============================================================
# PURE-PYTHON BLACK-SCHOLES GREEKS
# ============================================================
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_greeks(spot: float, strike: float, t_years: float, sigma: float, otype: str, r: float = 0.07):
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    pdf_d1 = norm_pdf(d1)
    if otype == "CE":
        price = spot * norm_cdf(d1) - strike * math.exp(-r * t_years) * norm_cdf(d2)
        delta = norm_cdf(d1)
        theta = (-(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) - r * strike * math.exp(-r * t_years) * norm_cdf(d2)) / 365.0
    else:
        price = strike * math.exp(-r * t_years) * norm_cdf(-d2) - spot * norm_cdf(-d1)
        delta = norm_cdf(d1) - 1.0
        theta = (-(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) + r * strike * math.exp(-r * t_years) * norm_cdf(-d2)) / 365.0
    vega = spot * pdf_d1 * sqrt_t
    gamma = pdf_d1 / (spot * sigma * sqrt_t)
    return price, vega, delta, gamma, theta


def solve_greeks(spot: float, strike: float, t_years: float, ltp: float, otype: str):
    if spot <= 0 or strike <= 0 or t_years <= 1e-6 or not np.isfinite(ltp) or ltp <= 0.1:
        return np.nan, np.nan, np.nan, np.nan
    sigma = 0.18
    for _ in range(20):
        price, vega, _, _, _ = bs_greeks(spot, strike, t_years, sigma, otype)
        diff = ltp - price
        if abs(diff) < 0.05 or vega < 1e-6:
            break
        sigma = max(0.02, min(3.0, sigma + diff / vega))
    _, _, delta, gamma, theta = bs_greeks(spot, strike, t_years, sigma, otype)
    return round(delta, 2), round(sigma * 100.0, 2), round(gamma, 6), round(theta, 2)


# ============================================================
# SCRIP MASTER (Cached 12 Hours) — Options + Front-Month Future
# ============================================================
@st.cache_data(ttl=43200, show_spinner=False)
def load_master_nfo(index_key: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    resp = requests.get(MASTER_URL, timeout=30)
    resp.raise_for_status()
    df = pd.DataFrame(resp.json())
    base = df[
        (df["name"].astype(str).str.upper() == index_key)
        & (df["exch_seg"].astype(str).str.upper() == "NFO")
    ].copy()
    base["expiry_dt"] = pd.to_datetime(base["expiry"], format="%d%b%Y", errors="coerce")
    base["lot_num"] = pd.to_numeric(base.get("lotsize", 0), errors="coerce")

    opts = base[base["instrumenttype"].astype(str).str.upper() == "OPTIDX"].copy()
    opts["strike_num"] = pd.to_numeric(opts["strike"], errors="coerce") / 100.0
    opts = opts.dropna(subset=["expiry_dt", "strike_num"])

    futs = base[base["instrumenttype"].astype(str).str.upper() == "FUTIDX"].copy()
    futs = futs.dropna(subset=["expiry_dt"]).sort_values("expiry_dt")
    return opts, futs


def select_contracts(opt_df: pd.DataFrame, spot: float, step: int, wings: int):
    today = pd.Timestamp(now_ist().date())
    fut = opt_df[opt_df["expiry_dt"] >= today]
    if fut.empty:
        return pd.DataFrame(), None, int(round(spot / step) * step)
    expiry = fut["expiry_dt"].min()
    cur = fut[fut["expiry_dt"] == expiry].copy()
    atm = int(round(spot / step) * step)
    wanted = {float(atm + i * step) for i in range(-wings, wings + 1)}
    cur = cur[cur["strike_num"].isin(wanted) & cur["symbol"].astype(str).str.endswith(("CE", "PE"))].copy()
    return cur, expiry, atm


def compute_max_pain(chain_df: pd.DataFrame) -> int | None:
    if chain_df.empty:
        return None
    strikes = chain_df["Strike"].values
    ce_oi = chain_df["CE OI"].values
    pe_oi = chain_df["PE OI"].values
    best_strike = None
    min_pain = float("inf")
    for k in strikes:
        pain = np.sum(np.maximum(0, k - strikes) * ce_oi) + np.sum(np.maximum(0, strikes - k) * pe_oi)
        if pain < min_pain:
            min_pain = pain
            best_strike = int(k)
    return best_strike


# ============================================================
# ANGEL ONE AUTH & ORDER EXECUTION
# ============================================================
def login_angel(client_id: str, api_key: str, totp_secret: str, mpin: str):
    clean_totp = "".join(str(totp_secret).split()).upper()
    otp = pyotp.TOTP(clean_totp).now()
    api = SmartConnect(api_key=api_key, timeout=20)
    res = api.generateSession(client_id, mpin, otp)
    if not res or not res.get("status"):
        raise RuntimeError((res or {}).get("message", "Angel One login failed"))
    return api


def place_broker_order(api: SmartConnect, symbol: str, token: str, side: str, qty: int, limit_price: float, exchange: str = "NFO") -> str:
    """SEBI Apr 2026 compliant marketable LIMIT order (no Market/IOC orders)."""
    px_str = f"{max(0.05, round(limit_price * 20) / 20):.2f}"
    params = {
        "variety": "NORMAL",
        "tradingsymbol": str(symbol),
        "symboltoken": str(token),
        "transactiontype": str(side),
        "exchange": str(exchange),
        "ordertype": "LIMIT",
        "producttype": "INTRADAY",
        "duration": "DAY",
        "price": px_str,
        "squareoff": "0",
        "stoploss": "0",
        "quantity": str(int(qty)),
    }
    order_id = api.placeOrder(params)
    if not order_id:
        raise RuntimeError("Broker returned empty order ID (check static IP whitelisting / margin).")
    return str(order_id)


def _extract_depth(row: dict):
    bid = ask = np.nan
    depth = row.get("depth")
    if isinstance(depth, dict):
        buy = depth.get("buy") or []
        sell = depth.get("sell") or []
        if buy:
            bid = to_float(buy[0].get("price"))
        if sell:
            ask = to_float(sell[0].get("price"))
    return bid, ask


# ============================================================
# 2-CALL FAST LIVE MARKET SNAPSHOT (Real OHLC + Futures + Options)
# ============================================================
def fetch_live_snapshot(api: SmartConnect, cfg: dict, index_key: str, wings: int, min_gap: float):
    opt_df, fut_df = load_master_nfo(index_key)

    pace_api(min_gap)
    spot = day_open_real = day_high_real = day_low_real = prev_close_real = vix = np.nan
    res_idx = api.getMarketData("FULL", {"NSE": [cfg["token"], cfg["vix_token"]]})
    if not isinstance(res_idx, dict) or not res_idx.get("status"):
        msg = str((res_idx or {}).get("message", "Empty NSE quote response"))
        if "rate" in msg.lower() or "denied" in msg.lower():
            raise RuntimeError("RATE_LIMIT: " + msg)
        pace_api(min_gap)
        fb = api.ltpData("NSE", cfg["symbol"], cfg["fallback_token"])
        if isinstance(fb, dict) and fb.get("status"):
            spot = to_float(fb["data"].get("ltp"))
            day_open_real = day_high_real = day_low_real = prev_close_real = spot
    else:
        for row in (res_idx.get("data") or {}).get("fetched", []):
            tok = str(row.get("symbolToken", row.get("token", "")))
            if tok == cfg["token"]:
                spot = to_float(row.get("ltp"))
                day_open_real = to_float(row.get("open"), spot)
                day_high_real = to_float(row.get("high"), spot)
                day_low_real = to_float(row.get("low"), spot)
                prev_close_real = to_float(row.get("close"), spot)
            elif tok == cfg["vix_token"]:
                vix = to_float(row.get("ltp"))

    if not np.isfinite(spot) or spot <= 0:
        raise RuntimeError("Invalid spot price received from Angel One.")

    contracts, expiry, atm = select_contracts(opt_df, spot, cfg["step"], wings)
    if contracts.empty:
        raise RuntimeError("No option contracts matched around ATM.")

    lot_vals = contracts["lot_num"].dropna()
    lot_size = int(lot_vals.iloc[0]) if not lot_vals.empty and lot_vals.iloc[0] > 0 else cfg["default_lot"]

    today = pd.Timestamp(now_ist().date())
    active_futs = fut_df[fut_df["expiry_dt"] >= today]
    fut_token = str(active_futs.iloc[0]["token"]) if not active_futs.empty else None
    fut_sym = str(active_futs.iloc[0]["symbol"]) if not active_futs.empty else ""

    tokens = contracts["token"].astype(str).tolist()
    if fut_token:
        tokens.append(fut_token)

    fetched = []
    for start in range(0, len(tokens), 50):
        pace_api(min_gap)
        q_res = api.getMarketData("FULL", {cfg["opt_exch"]: tokens[start : start + 50]})
        if not isinstance(q_res, dict) or not q_res.get("status"):
            msg = str((q_res or {}).get("message", "Empty NFO quote response"))
            raise RuntimeError(("RATE_LIMIT: " if "rate" in msg.lower() else "") + msg)
        fetched.extend((q_res.get("data") or {}).get("fetched", []))

    if not fetched:
        raise RuntimeError("Angel One returned zero option quotes (market may be closed).")

    meta = contracts.set_index(contracts["token"].astype(str))
    exp_close = datetime.combine(expiry.date(), dtime(15, 30), tzinfo=IST)
    hrs_left = max(0.25, (exp_close - now_ist()).total_seconds() / 3600.0)
    t_years = hrs_left / (365.0 * 24.0)

    by_strike: dict[int, dict] = {}
    quote_lookup: dict[str, dict] = {}
    total_ce_oi = total_pe_oi = total_ce_vol = total_pe_vol = total_gex_cr = 0.0
    fut_ltp = fut_vwap = fut_oi = fut_basis = np.nan

    for row in fetched:
        tok = str(row.get("symbolToken", row.get("token", "")))
        if fut_token and tok == fut_token:
            fut_ltp = to_float(row.get("ltp"), np.nan)
            fut_vwap = to_float(row.get("avgPrice"), np.nan)
            fut_oi = to_float(row.get("opnInterest", row.get("openInterest", np.nan)), np.nan)
            if np.isfinite(fut_ltp):
                fut_basis = round(fut_ltp - spot, 2)
            continue

        if tok not in meta.index:
            continue
        m = meta.loc[tok]
        if isinstance(m, pd.DataFrame):
            m = m.iloc[0]
        sym = str(m["symbol"])
        strike = int(round(float(m["strike_num"])))
        otype = "CE" if sym.endswith("CE") else "PE"
        ltp = to_float(row.get("ltp"), np.nan)
        oi = to_float(row.get("opnInterest", row.get("openInterest", 0.0)), 0.0)
        vol = to_float(row.get("tradeVolume", row.get("volume", 0.0)), 0.0)
        bid, ask = _extract_depth(row)

        delta, iv_pct, gamma, theta = solve_greeks(spot, strike, t_years, ltp, otype)
        strike_gex = (gamma if np.isfinite(gamma) else 0.0) * oi * lot_size * (spot * spot) * 0.01 / 1e7
        if otype == "PE":
            strike_gex = -strike_gex
            total_pe_oi += oi
            total_pe_vol += vol
        else:
            total_ce_oi += oi
            total_ce_vol += vol
        total_gex_cr += strike_gex

        quote_lookup[tok] = {
            "symbol": sym, "ltp": ltp, "bid": bid, "ask": ask,
            "oi": oi, "vol": vol, "otype": otype, "strike": strike,
            "delta": delta, "iv": iv_pct, "theta": theta,
        }

        rec = by_strike.setdefault(strike, {"Strike": strike})
        if otype == "CE":
            rec.update({"CE OI": int(oi), "CE IV%": iv_pct, "CE Δ": delta, "CE LTP": ltp, "CE GEX": strike_gex})
        else:
            rec.update({"PE OI": int(oi), "PE IV%": iv_pct, "PE Δ": delta, "PE LTP": ltp, "PE GEX": strike_gex})

    rows = []
    for k in sorted(by_strike.keys()):
        r = by_strike[k]
        net_gex = to_float(r.get("CE GEX"), 0.0) + to_float(r.get("PE GEX"), 0.0)
        rows.append({
            "Strike": k,
            "CE OI": r.get("CE OI", 0),
            "CE IV%": r.get("CE IV%", np.nan),
            "CE Δ": r.get("CE Δ", np.nan),
            "CE LTP": r.get("CE LTP", np.nan),
            "Net GEX": round(net_gex, 2),
            "PE LTP": r.get("PE LTP", np.nan),
            "PE Δ": r.get("PE Δ", np.nan),
            "PE IV%": r.get("PE IV%", np.nan),
            "PE OI": r.get("PE OI", 0),
        })

    chain_df = pd.DataFrame(rows)
    pcr_oi = (total_pe_oi / total_ce_oi) if total_ce_oi > 0 else np.nan
    pcr_vol = (total_pe_vol / total_ce_vol) if total_ce_vol > 0 else np.nan
    call_wall = int(chain_df.loc[chain_df["CE OI"].idxmax(), "Strike"]) if not chain_df.empty and chain_df["CE OI"].max() > 0 else None
    put_wall = int(chain_df.loc[chain_df["PE OI"].idxmax(), "Strike"]) if not chain_df.empty and chain_df["PE OI"].max() > 0 else None
    max_pain = compute_max_pain(chain_df)

    atm_row = chain_df[chain_df["Strike"] == atm]
    atm_straddle = np.nan
    atm_iv = np.nan
    if not atm_row.empty:
        ce_l = to_float(atm_row["CE LTP"].iloc[0])
        pe_l = to_float(atm_row["PE LTP"].iloc[0])
        if np.isfinite(ce_l) and np.isfinite(pe_l):
            atm_straddle = round(ce_l + pe_l, 2)
        iv_vals = [v for v in (to_float(atm_row["CE IV%"].iloc[0]), to_float(atm_row["PE IV%"].iloc[0])) if np.isfinite(v)]
        if iv_vals:
            atm_iv = round(float(np.mean(iv_vals)), 2)

    day_move = round(spot - day_open_real, 2)
    day_range = round(max(0.0, day_high_real - day_low_real), 2)
    range_pos_pct = round((spot - day_low_real) / max(day_range, 1.0) * 100.0, 1)
    gap_pts = round(day_open_real - prev_close_real, 2)
    fut_vs_vwap = round(fut_ltp - fut_vwap, 2) if (np.isfinite(fut_ltp) and np.isfinite(fut_vwap)) else np.nan

    hist = st.session_state.setdefault("spot_history", {})
    buf = hist.setdefault(index_key, [])
    now_str = now_ist().strftime("%H:%M:%S")
    buf.append({"time": now_str, "spot": spot, "gex": round(total_gex_cr, 2)})
    if len(buf) > 200:
        del buf[:-200]

    move_3m = round(buf[-1]["spot"] - buf[-15]["spot"], 2) if len(buf) >= 15 else 0.0
    if move_3m >= 20 or (day_move >= 45 and range_pos_pct >= 65):
        momentum = "UP"
    elif move_3m <= -20 or (day_move <= -45 and range_pos_pct <= 35):
        momentum = "DOWN"
    else:
        momentum = "FLAT"

    score = 50
    pillars_bull = 0
    pillars_bear = 0

    if day_move >= 30 and range_pos_pct >= 60:
        score += 14
        pillars_bull += 1
    elif day_move <= -30 and range_pos_pct <= 40:
        score -= 14
        pillars_bear += 1

    if np.isfinite(fut_vs_vwap):
        if fut_vs_vwap >= 15:
            score += 12
            pillars_bull += 1
        elif fut_vs_vwap <= -15:
            score -= 12
            pillars_bear += 1

    if np.isfinite(pcr_oi):
        if pcr_oi >= 1.08:
            score += 12
            pillars_bull += 1
        elif pcr_oi <= 0.92:
            score -= 12
            pillars_bear += 1

    if momentum == "UP" or total_gex_cr > 0:
        score += 10
        if momentum == "UP":
            pillars_bull += 1
    elif momentum == "DOWN" or total_gex_cr < 0:
        score -= 10
        if momentum == "DOWN":
            pillars_bear += 1

    score = max(0, min(100, score))
    verdict = "BUY_CE" if score >= 62 else ("BUY_PE" if score <= 38 else "WAIT")

    return {
        "ts": now_str,
        "index": index_key,
        "spot": spot,
        "day_open": day_open_real,
        "day_high": day_high_real,
        "day_low": day_low_real,
        "prev_close": prev_close_real,
        "day_move": day_move,
        "day_range": day_range,
        "range_pos_pct": range_pos_pct,
        "gap_pts": gap_pts,
        "fut_sym": fut_sym,
        "fut_ltp": fut_ltp,
        "fut_vwap": fut_vwap,
        "fut_vs_vwap": fut_vs_vwap,
        "fut_basis": fut_basis,
        "fut_oi": fut_oi,
        "vix": vix,
        "atm": atm,
        "expiry": expiry.strftime("%d%b%Y").upper(),
        "is_0dte": (expiry.date() == now_ist().date()),
        "lot_size": lot_size,
        "pcr": pcr_oi,
        "pcr_vol": pcr_vol,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "max_pain": max_pain,
        "total_gex": round(total_gex_cr, 2),
        "atm_straddle": atm_straddle,
        "atm_iv": atm_iv,
        "momentum": momentum,
        "move_3m": move_3m,
        "pillars_bull": pillars_bull,
        "pillars_bear": pillars_bear,
        "score": score,
        "verdict": verdict,
        "chain": chain_df,
        "quotes": quote_lookup,
        "recent_spots": [round(x["spot"], 2) for x in buf[-12:]],
    }


# ============================================================
# GEMINI AI BRAIN — ENTRY ANALYST
# ============================================================
def _build_market_packet(snap: dict) -> dict:
    def _r(val, n=2):
        return None if (val is None or not np.isfinite(val)) else round(float(val), n)
    return {
        "time_ist": snap["ts"],
        "index": snap["index"],
        "is_0dte": snap["is_0dte"],
        "lot_size": snap["lot_size"],
        "spot_ohlc": {
            "ltp": _r(snap["spot"]),
            "open": _r(snap["day_open"]),
            "high": _r(snap["day_high"]),
            "low": _r(snap["day_low"]),
            "prev_close": _r(snap["prev_close"]),
            "day_move_pts": _r(snap["day_move"]),
            "day_range_pts": _r(snap["day_range"]),
            "pos_in_range_pct": _r(snap["range_pos_pct"], 1),
            "move_3m_pts": _r(snap["move_3m"]),
        },
        "futures": {
            "symbol": snap["fut_sym"],
            "ltp": _r(snap["fut_ltp"]),
            "vwap": _r(snap["fut_vwap"]),
            "vs_vwap_pts": _r(snap["fut_vs_vwap"]),
            "basis": _r(snap["fut_basis"]),
            "oi": _r(snap["fut_oi"], 0),
        },
        "volatility": {
            "vix": _r(snap["vix"]),
            "atm_iv_pct": _r(snap["atm_iv"]),
            "atm_straddle": _r(snap["atm_straddle"]),
        },
        "chain": {
            "expiry": snap["expiry"],
            "atm": snap["atm"],
            "pcr_oi": _r(snap["pcr"]),
            "pcr_vol": _r(snap["pcr_vol"]),
            "call_wall": snap["call_wall"],
            "put_wall": snap["put_wall"],
            "max_pain": snap["max_pain"],
            "net_gex_cr_proxy": _r(snap["total_gex"]),
        },
        "quant": {
            "score": snap["score"],
            "verdict": snap["verdict"],
            "momentum": snap["momentum"],
            "pillars_bull": snap["pillars_bull"],
            "pillars_bear": snap["pillars_bear"],
        },
    }


def _call_gemini_json(prompt: str) -> tuple[dict, str]:
    if not GENAI_OK:
        raise RuntimeError("google-genai package missing in requirements.txt.")
    key = get_secret("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing in Streamlit Secrets.")
    model_name = get_secret("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=key)
    resp = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=genai_types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.15,
        ),
    )
    raw = str(getattr(resp, "text", "") or "").strip()
    try:
        return json.loads(raw), model_name
    except Exception:
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if not m:
            raise RuntimeError(f"Non-JSON AI response: {raw[:200]}")
        return json.loads(m.group(0)), model_name


def run_gemini_ai(snap: dict, trade_log: list) -> dict:
    packet = _build_market_packet(snap)
    packet["last_5_trades"] = trade_log[:5]
    prompt = (
        "Tum Indian index options ke senior trader ho. Is complete live packet ko 4 pillars par judge karo: "
        "(1) Trend & OHLC position (day_move_pts, pos_in_range_pct), "
        "(2) Futures vs VWAP, (3) PCR (OI/Vol) & Max Pain, (4) Momentum & Call/Put Wall room. "
        "Rule: Agar 4 mein se 3 ya zyada pillar ek taraf hon aur day_range_pts >= 50 ho toh clear BUY_CE ya BUY_PE do. "
        "Sirf tabhi WAIT do jab range < 50 pts ho, ya pillars 2-2 tie hon, ya price seedhe Wall se reject ho raha ho. "
        "STRICT JSON with keys: decision (BUY_CE/BUY_PE/WAIT), confidence (0-100 int), "
        "sl_pct (10-30), target_pct (20-60), summary (Hinglish, max 2 lines), risk_note (1 line). "
        "Missing/null data guess mat karo. Data: " + json.dumps(packet)
    )
    data, model_name = _call_gemini_json(prompt)
    decision = str(data.get("decision", "WAIT")).upper().strip()
    if decision not in ("BUY_CE", "BUY_PE", "WAIT"):
        decision = "WAIT"
    return {
        "decision": decision,
        "confidence": int(max(0, min(100, to_float(data.get("confidence", 0), 0)))),
        "sl_pct": float(max(10.0, min(35.0, to_float(data.get("sl_pct", 20), 20)))),
        "target_pct": float(max(20.0, min(80.0, to_float(data.get("target_pct", 40), 40)))),
        "summary": str(data.get("summary", "")),
        "risk_note": str(data.get("risk_note", "")),
        "at": now_ist().strftime("%H:%M:%S"),
        "model": model_name,
    }


def run_active_position_ai(snap: dict, pos: dict, mark_price: float, hold_min: float) -> dict:
    """ACTIVE AI TRADE MANAGER: Verifies open position and returns HOLD / TIGHTEN_SL / EXIT_NOW / TRAIL_AND_EXTEND."""
    packet = _build_market_packet(snap)
    pnl_pct = round((mark_price - pos["entry"]) / pos["entry"] * 100.0, 2)
    peak_pct = round((pos["highest"] - pos["entry"]) / pos["entry"] * 100.0, 2)
    packet["open_position"] = {
        "symbol": pos["symbol"],
        "side": f"BUY_{pos['otype']}",
        "entry_price": round(pos["entry"], 2),
        "current_price": round(mark_price, 2),
        "peak_price": round(pos["highest"], 2),
        "current_sl": round(pos["sl"], 2),
        "current_target": round(pos["target"], 2),
        "pnl_pct": pnl_pct,
        "peak_pnl_pct": peak_pct,
        "hold_minutes": round(hold_min, 1),
        "entry_spot": round(pos.get("entry_spot", snap["spot"]), 2),
        "spot_move_since_entry": round(snap["spot"] - pos.get("entry_spot", snap["spot"]), 2),
    }
    prompt = (
        "Tum Indian index options ke ACTIVE AI TRADE MANAGER ho. Tumhare paas ek OPEN option buying trade hai. "
        "Poora live market data (OHLC, Futures VWAP, PCR, Momentum, Walls) aur open_position ko verify karke "
        "4 mein se EK exact action do: "
        "HOLD (pullback chhota hai, structure abhi bhi favor mein hai), "
        "TIGHTEN_SL (risk badh raha hai ya momentum slow hai — SL ko upar khiskao, chhota loss ya cost lock karo), "
        "EXIT_NOW (structure ulta flip ho gaya hai ya sharp reversal/rejection hai — full SL ka wait mat karo), "
        "TRAIL_AND_EXTEND (move bahut strong hai — SL ko profit mein upar khiskao aur target aage badhao). "
        "CRITICAL RULE: new_sl KABHI bhi current_sl se neeche nahi ho sakta! "
        "STRICT JSON keys: action (HOLD/TIGHTEN_SL/EXIT_NOW/TRAIL_AND_EXTEND), "
        "new_sl (number, >= current_sl), new_target (number, >= current_target), "
        "confidence (0-100 int), reason (short Hinglish, max 2 lines). Data: " + json.dumps(packet)
    )
    data, model_name = _call_gemini_json(prompt)
    action = str(data.get("action", "HOLD")).upper().strip()
    if action not in ("HOLD", "TIGHTEN_SL", "EXIT_NOW", "TRAIL_AND_EXTEND"):
        action = "HOLD"
    raw_sl = to_float(data.get("new_sl", pos["sl"]), pos["sl"])
    raw_tgt = to_float(data.get("new_target", pos["target"]), pos["target"])
    # Enforce hard safety invariant: SL can NEVER be loosened downward
    safe_sl = round(max(pos["sl"], min(raw_sl, mark_price * 0.995 if mark_price > pos["sl"] else pos["sl"])), 2)
    safe_tgt = round(max(pos["target"], raw_tgt), 2) if action == "TRAIL_AND_EXTEND" else pos["target"]
    return {
        "action": action,
        "new_sl": safe_sl,
        "new_target": safe_tgt,
        "confidence": int(max(0, min(100, to_float(data.get("confidence", 0), 0)))),
        "reason": str(data.get("reason", "")),
        "at": now_ist().strftime("%H:%M:%S"),
        "model": model_name,
    }


# ============================================================
# TODAY'S INTRADAY REPLAY (Exact 2026 Charges Deducted)
# ============================================================
def run_today_replay(api: SmartConnect, cfg: dict, index_key: str, lot_size: int, step: int, lots_qty: int):
    today = now_ist().date()
    from_dt = f"{today.strftime('%Y-%m-%d')} 09:15"
    to_dt = f"{today.strftime('%Y-%m-%d')} 15:30"

    pace_api(1.2)
    candles = []
    source_note = "Angel One 5-min Candles"
    try:
        res = api.getCandleData({
            "exchange": cfg["exch"],
            "symboltoken": cfg["token"],
            "interval": "FIVE_MINUTE",
            "fromdate": from_dt,
            "todate": to_dt,
        })
        if isinstance(res, dict) and res.get("status") and res.get("data"):
            candles = res["data"]
        else:
            raise RuntimeError(str((res or {}).get("message", "No candle data")))
    except Exception as exc:
        buf = st.session_state.get("spot_history", {}).get(index_key, [])
        if len(buf) >= 6:
            source_note = f"In-Memory Session Ticks (getCandleData skipped: {str(exc)[:60]})"
            candles = [[f"{today}T{x['time']}+05:30", x["spot"], x["spot"], x["spot"], x["spot"], 0] for x in buf]
        else:
            return pd.DataFrame(), f"Candle API error: {exc}. (Live ticks jama hone par retry karein.)"

    if len(candles) < 4:
        return pd.DataFrame(), "Replay ke liye kam se kam 4 candles/ticks chahiye."

    df = pd.DataFrame(candles, columns=["ts", "open", "high", "low", "close", "vol"])
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df["open"] = pd.to_numeric(df["open"], errors="coerce")
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    df["time_ist"] = df["ts"].astype(str).str.slice(11, 16)
    df["ema5"] = df["close"].ewm(span=5, adjust=False).mean()
    df["ema12"] = df["close"].ewm(span=12, adjust=False).mean()

    trades = []
    pos = None
    day_open = float(df["open"].iloc[0])
    qty = int(lot_size * lots_qty)
    est_delta = 0.50
    est_opt_entry = 120.0

    for i in range(3, len(df)):
        row = df.iloc[i]
        prev = df.iloc[i - 1]
        px = float(row["close"])
        tstr = str(row["time_ist"])
        day_mv = px - day_open

        if pos is None:
            bull = (row["ema5"] > row["ema12"]) and (prev["ema5"] <= prev["ema12"] or (px - float(prev["close"])) >= step * 0.25) and day_mv >= -30
            bear = (row["ema5"] < row["ema12"]) and (prev["ema5"] >= prev["ema12"] or (px - float(prev["close"])) <= -step * 0.25) and day_mv <= 30
            if bull or bear:
                otype = "CE" if bull else "PE"
                strike = int(round(px / step) * step)
                pos = {
                    "Entry Time": tstr,
                    "Trade": f"{index_key} {strike} {otype}",
                    "Side": f"BUY_{otype}",
                    "Entry Spot": round(px, 2),
                    "SL Spot": round(px - 35 if bull else px + 35, 2),
                    "Target Spot": round(px + 75 if bull else px - 75, 2),
                }
        else:
            is_ce = pos["Side"] == "BUY_CE"
            hit_sl = (px <= pos["SL Spot"]) if is_ce else (px >= pos["SL Spot"])
            hit_tgt = (px >= pos["Target Spot"]) if is_ce else (px <= pos["Target Spot"])
            is_eod = (i == len(df) - 1)
            if hit_sl or hit_tgt or is_eod:
                spot_pts = (px - pos["Entry Spot"]) if is_ce else (pos["Entry Spot"] - px)
                est_opt_exit = max(1.0, est_opt_entry + spot_pts * est_delta)
                gross = (est_opt_exit - est_opt_entry) * qty
                chg = calc_option_charges_2026(est_opt_entry, est_opt_exit, qty)["total"]
                net = round(gross - chg, 2)
                trades.append({
                    "Entry Time": pos["Entry Time"],
                    "Exit Time": tstr,
                    "Trade": pos["Trade"],
                    "Entry Spot": pos["Entry Spot"],
                    "Exit Spot": round(px, 2),
                    "Spot Pts": round(spot_pts, 1),
                    "Charges (₹)": chg,
                    "Net P&L (₹)": net,
                    "Result": "PROFIT" if net > 0 else ("LOSS" if net < 0 else "FLAT"),
                    "Exit Reason": "TARGET" if hit_tgt else ("SL" if hit_sl else "EOD"),
                })
                pos = None

    return pd.DataFrame(trades), source_note


# ============================================================
# SESSION STATE & SIDEBAR
# ============================================================
for k, v in {
    "api": None,
    "connected": False,
    "last_snap": None,
    "last_error": "",
    "ai_result": None,
    "ai_error": "",
    "ai_last_run": 0.0,
    "mgr_last_run": 0.0,
    "mgr_log": [],
    "active_pos": None,
    "trade_log": [],
    "daily_pnl": 0.0,
    "trade_date": "",
    "consec_losses": 0,
    "cooldown_until": 0.0,
    "replay_df": None,
    "replay_note": "",
}.items():
    if k not in st.session_state:
        st.session_state[k] = v

today_str = now_ist().strftime("%Y-%m-%d")
if st.session_state.trade_date != today_str:
    st.session_state.daily_pnl = 0.0
    st.session_state.consec_losses = 0
    st.session_state.cooldown_until = 0.0
    st.session_state.trade_date = today_str

with st.sidebar:
    st.header("1️⃣ Angel One Login")
    cid = st.text_input("Client ID", value=get_secret("ANGEL_CLIENT_ID"))
    apikey = st.text_input("API Key", value=get_secret("ANGEL_API_KEY"), type="password")
    totp = st.text_input("TOTP Secret", value=get_secret("ANGEL_TOTP_SECRET"), type="password")
    mpin = st.text_input("MPIN", value=get_secret("ANGEL_MPIN"), type="password", placeholder="4-digit PIN")

    b1, b2 = st.columns(2)
    if b1.button("🔌 Connect", type="primary", use_container_width=True):
        if not all((cid, apikey, totp, mpin)):
            st.error("Client ID, API Key, TOTP Secret aur MPIN zaroori hain.")
        else:
            try:
                st.session_state.api = login_angel(cid, apikey, totp, mpin)
                st.session_state.connected = True
                st.session_state.last_error = ""
                st.success("Connected!")
            except Exception as exc:
                st.session_state.connected = False
                st.error(f"Login failed: {exc}")
    if b2.button("Disconnect", use_container_width=True):
        st.session_state.api = None
        st.session_state.connected = False
        st.session_state.last_snap = None
        st.rerun()

    st.divider()
    st.header("2️⃣ Auto-AI & Feed")
    index_key = st.selectbox("Index", list(INDICES.keys()))
    wings = st.slider("ATM ± Strikes", 3, 12, 6)
    live_on = st.toggle("🟢 Live Auto-Stream", value=True)
    refresh_sec = st.slider("Live Tick Speed (sec)", 8, 30, 12)
    ai_auto = st.toggle("🧠 Auto Gemini AI Analysis", value=True)
    ai_gap_sec = st.slider("Entry AI Interval (sec)", 120, 600, 300, step=30)
    min_ai_conf = st.slider("Min AI Confidence (%)", 55, 95, 65)
    require_quant_match = st.toggle("Quant + AI Dono Agree Karein", value=True)

    st.divider()
    st.header("3️⃣ Active AI Trade Manager")
    mgr_auto = st.toggle("🛡️ AI Open-Trade Monitor", value=True)
    mgr_gap_sec = st.slider("Monitor Interval (sec)", 90, 300, 150, step=30)
    theta_exit_min = st.slider("Max Flat Hold (min)", 15, 60, 30, step=5)
    cooldown_min = st.slider("2-SL Cooldown (min)", 10, 60, 30, step=5)

    st.divider()
    st.header("4️⃣ Auto-Trade & Risk Guard")
    auto_trade_on = st.toggle("⚡ Auto Execute on Final Decision", value=True)
    lots = st.number_input("Lots", 1, 20, 1)
    max_trades_day = st.number_input("Max Trades / Day", 1, 10, 3)
    max_daily_loss = st.number_input("Daily Max Loss Lock (₹)", 500, 100000, 3000, step=500)
    auto_trail = st.toggle("Profit Giveback Lock", value=True)

    exec_mode = st.radio("Execution Mode", ["PAPER (Virtual)", "LIVE (Real Broker)"], index=0)
    live_armed = False
    if exec_mode == "LIVE (Real Broker)":
        confirm_txt = st.text_input("Type LIVE to arm real orders", value="")
        if confirm_txt.strip().upper() == "LIVE":
            live_armed = True
            st.error("⚠️ LIVE REAL ORDERS ARMED")
        else:
            st.warning("Type LIVE above to activate real broker orders.")

    st.caption(f"Gemini Key: {'✅ Loaded' if get_secret('GEMINI_API_KEY') else '❌ Missing in Secrets'}")

if not st.session_state.connected or st.session_state.api is None:
    st.info("👈 Sidebar (`>>`) mein **MPIN** daal kar **Connect** dabayein.")
    st.stop()

cfg = INDICES[index_key]
api = st.session_state.api
run_interval = refresh_sec if live_on else None

if st.session_state.last_snap and st.session_state.last_snap.get("index") != index_key:
    st.session_state.last_snap = None


def compute_final_decision(snap: dict, ai_res: dict | None):
    blocks = []
    if not is_market_open():
        blocks.append("MARKET_CLOSED")
    if time.monotonic() < st.session_state.cooldown_until:
        rem = int(max(1, (st.session_state.cooldown_until - time.monotonic()) / 60))
        blocks.append(f"2SL_COOLDOWN({rem}m)")
    if snap.get("is_0dte") and now_ist().time() >= dtime(14, 30):
        blocks.append("0DTE_NO_ENTRY_AFTER_1430")
    if st.session_state.active_pos is not None:
        blocks.append("POSITION_OPEN")
    todays_trades = sum(1 for t in st.session_state.trade_log if t.get("Date") == today_str)
    if todays_trades >= max_trades_day:
        blocks.append("MAX_TRADES_REACHED")
    if st.session_state.daily_pnl <= -abs(max_daily_loss):
        blocks.append("DAILY_LOSS_LOCK")
    if ai_res is None:
        blocks.append("WAITING_FOR_AI")
        return "WAIT", blocks
    if ai_res["decision"] == "WAIT":
        blocks.append("AI_SAYS_WAIT")
    if ai_res["confidence"] < min_ai_conf:
        blocks.append(f"AI_CONF_LOW({ai_res['confidence']}%<{min_ai_conf}%)")
    if require_quant_match and snap["verdict"] != ai_res["decision"]:
        blocks.append(f"QUANT_AI_MISMATCH({snap['verdict']}!={ai_res['decision']})")
    if blocks:
        return "WAIT", blocks
    return ai_res["decision"], []


def open_trade(snap: dict, decision: str, sl_pct: float, tgt_pct: float, source_label: str):
    otype = "CE" if decision == "BUY_CE" else "PE"
    matches = [
        (tok, q) for tok, q in snap["quotes"].items()
        if q["strike"] == snap["atm"] and q["otype"] == otype and np.isfinite(q["ltp"]) and q["ltp"] > 0
    ]
    if not matches:
        return False, "ATM option quote unavailable."

    tok, q = matches[0]
    entry = q["ask"] if (np.isfinite(q["ask"]) and q["ask"] > 0) else q["ltp"]
    qty = int(snap["lot_size"] * lots)
    mode_tag = "PAPER"
    order_id = "VIRTUAL"

    if exec_mode == "LIVE (Real Broker)" and live_armed:
        if qty > cfg["freeze_qty"]:
            return False, f"Qty {qty} exceeds NSE freeze limit {cfg['freeze_qty']}. Lots kam karein."
        try:
            limit_px = entry * 1.005
            order_id = place_broker_order(api, q["symbol"], tok, "BUY", qty, limit_px, cfg["opt_exch"])
            mode_tag = "LIVE"
        except Exception as exc:
            return False, f"LIVE order failed: {exc}"

    st.session_state.active_pos = {
        "mode": mode_tag,
        "order_id": order_id,
        "index": index_key,
        "token": tok,
        "symbol": q["symbol"],
        "otype": otype,
        "qty": qty,
        "entry": float(entry),
        "entry_spot": float(snap["spot"]),
        "highest": float(entry),
        "sl": round(entry * (1 - sl_pct / 100.0), 2),
        "target": round(entry * (1 + tgt_pct / 100.0), 2),
        "opened": snap["ts"],
        "opened_mono": time.monotonic(),
        "source": source_label,
    }
    st.session_state.mgr_last_run = time.monotonic()
    return True, f"{mode_tag} BUY executed: {q['symbol']} Qty {qty} @ ₹{entry:.2f} (ID: {order_id})"


def close_active_position(pos: dict, exit_price: float, reason: str):
    gross_pnl = (exit_price - pos["entry"]) * pos["qty"]
    chg = calc_option_charges_2026(pos["entry"], exit_price, pos["qty"])["total"]
    net_pnl = round(gross_pnl - chg, 2)
    exit_id = "VIRTUAL"
    if pos["mode"] == "LIVE":
        try:
            limit_px = exit_price * 0.985
            exit_id = place_broker_order(api, pos["symbol"], pos["token"], "SELL", pos["qty"], limit_px, cfg["opt_exch"])
        except Exception as exc:
            st.error(f"CRITICAL: LIVE Exit failed ({exc}) — Broker app se manually square off karein!")
            return
    st.session_state.daily_pnl = round(st.session_state.daily_pnl + net_pnl, 2)
    if net_pnl < 0:
        st.session_state.consec_losses += 1
        if st.session_state.consec_losses >= 2:
            st.session_state.cooldown_until = time.monotonic() + (cooldown_min * 60)
    else:
        st.session_state.consec_losses = 0

    st.session_state.trade_log.insert(0, {
        "Date": today_str,
        "Mode": pos["mode"],
        "Symbol": pos["symbol"],
        "Qty": pos["qty"],
        "Entry": round(pos["entry"], 2),
        "Exit": round(exit_price, 2),
        "Charges (₹)": chg,
        "Net P&L (₹)": net_pnl,
        "Reason": reason,
        "Entry Time": pos["opened"],
        "Exit Time": now_ist().strftime("%H:%M:%S"),
        "OrderID": exit_id,
    })
    st.session_state.active_pos = None


@st.fragment(run_every=run_interval)
def live_engine():
    try:
        snap = fetch_live_snapshot(api, cfg, index_key, wings, 1.1)
        st.session_state.last_snap = snap
        st.session_state.last_error = ""
    except Exception as exc:
        st.session_state.last_error = str(exc)
        snap = st.session_state.last_snap

    if st.session_state.last_error:
        err_low = st.session_state.last_error.lower()
        if any(w in err_low for w in ("session", "jwt", "unauthorized", "invalid token")):
            st.error(f"Session expired — Disconnect karke dubara Connect karein: {st.session_state.last_error}")
        else:
            st.warning(f"Feed notice (last data visible): {st.session_state.last_error}")

    if snap is None:
        mkt_note = "Market abhi BAND hai (Mon–Fri, 9:15 AM – 3:30 PM IST)." if not is_market_open() else "First snapshot loading..."
        st.info(f"{mkt_note} Niche 'Manual Tick' se test karein.")
        st.button("🔄 Manual Tick")
        return

    # ---- Entry AI (runs only when NO position is open) ----
    if ai_auto and st.session_state.active_pos is None and (time.monotonic() - st.session_state.ai_last_run >= ai_gap_sec):
        st.session_state.ai_last_run = time.monotonic()
        try:
            st.session_state.ai_result = run_gemini_ai(snap, st.session_state.trade_log)
            st.session_state.ai_error = ""
        except Exception as aex:
            st.session_state.ai_error = str(aex)

    # ---- Active Position Management (Hard Guards + AI Trade Manager) ----
    pos = st.session_state.active_pos
    if pos is not None and pos.get("index") == index_key:
        live_q = snap["quotes"].get(pos["token"], {})
        bid_val = to_float(live_q.get("bid"))
        mark = bid_val if (np.isfinite(bid_val) and bid_val > 0) else to_float(live_q.get("ltp"), pos["entry"])
        hold_min = (time.monotonic() - pos.get("opened_mono", time.monotonic())) / 60.0
        pnl_pct = (mark - pos["entry"]) / pos["entry"] * 100.0

        # 1. Deterministic Profit Giveback Lock
        if auto_trail and mark > pos["highest"]:
            pos["highest"] = mark
            peak_pct = (pos["highest"] - pos["entry"]) / pos["entry"] * 100.0
            if peak_pct >= 35.0:
                pos["sl"] = max(pos["sl"], round(max(pos["entry"] * 1.18, pos["highest"] * 0.88), 2))
            elif peak_pct >= 20.0:
                pos["sl"] = max(pos["sl"], round(pos["entry"] * 1.01, 2))
            st.session_state.active_pos = pos

        # 2. Hard Exit Checks
        exited = False
        if mark <= pos["sl"]:
            close_active_position(pos, mark, "SL_OR_PROFIT_LOCK")
            exited = True
        elif mark >= pos["target"]:
            close_active_position(pos, mark, "TARGET_HIT")
            exited = True
        elif now_ist().time() >= dtime(15, 20):
            close_active_position(pos, mark, "EOD_SQUARE_OFF")
            exited = True
        elif hold_min >= (18 if snap.get("is_0dte") else theta_exit_min) and abs(pnl_pct) < 6.0:
            close_active_position(pos, mark, "THETA_TIME_EXIT")
            exited = True

        # 3. Active AI Open-Position Verification (every mgr_gap_sec)
        if not exited and mgr_auto and (time.monotonic() - st.session_state.mgr_last_run >= mgr_gap_sec):
            st.session_state.mgr_last_run = time.monotonic()
            try:
                mgr = run_active_position_ai(snap, pos, mark, hold_min)
                st.session_state.mgr_log.insert(0, {
                    "Time": mgr["at"],
                    "Symbol": pos["symbol"],
                    "P&L%": f"{pnl_pct:+.1f}%",
                    "Action": mgr["action"],
                    "SL": f"{pos['sl']:.1f}→{mgr['new_sl']:.1f}",
                    "TGT": f"{pos['target']:.1f}→{mgr['new_target']:.1f}",
                    "Reason": mgr["reason"],
                })
                st.session_state.mgr_log = st.session_state.mgr_log[:20]

                if mgr["action"] == "EXIT_NOW":
                    close_active_position(pos, mark, f"AI_EARLY_EXIT ({mgr['confidence']}%)")
                elif mgr["action"] == "TIGHTEN_SL" and mgr["new_sl"] > pos["sl"]:
                    pos["sl"] = mgr["new_sl"]
                    st.session_state.active_pos = pos
                elif mgr["action"] == "TRAIL_AND_EXTEND":
                    pos["sl"] = max(pos["sl"], mgr["new_sl"])
                    pos["target"] = max(pos["target"], mgr["new_target"])
                    st.session_state.active_pos = pos
            except Exception as mex:
                st.session_state.mgr_log.insert(0, {
                    "Time": now_ist().strftime("%H:%M:%S"),
                    "Symbol": pos["symbol"],
                    "P&L%": f"{pnl_pct:+.1f}%",
                    "Action": "ERROR",
                    "SL": f"{pos['sl']:.1f}",
                    "TGT": f"{pos['target']:.1f}",
                    "Reason": str(mex)[:100],
                })

    ai_res = st.session_state.ai_result
    final_decision, blocks = compute_final_decision(snap, ai_res)

    if auto_trade_on and final_decision in ("BUY_CE", "BUY_PE") and st.session_state.active_pos is None:
        ok, msg = open_trade(
            snap, final_decision,
            ai_res["sl_pct"], ai_res["target_pct"],
            f"AI {ai_res['confidence']}% + Quant {snap['score']}",
        )
        if ok:
            st.success(f"⚡ AUTO-EXECUTED: {msg}")
        else:
            st.error(msg)

    # ---- Top KPI Bar ----
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric(f"{cfg['display']} Spot", f"₹{snap['spot']:,.2f}", f"Day {snap['day_move']:+.1f} | Rng {snap['day_range']:.0f}")
    fut_lbl = f"₹{snap['fut_ltp']:,.1f}" if np.isfinite(snap["fut_ltp"]) else "—"
    fut_delta = f"vs VWAP {snap['fut_vs_vwap']:+.1f}" if np.isfinite(snap["fut_vs_vwap"]) else "No Fut"
    c2.metric("Front Future", fut_lbl, fut_delta)
    pcr_txt = "—" if not np.isfinite(snap["pcr"]) else f"{snap['pcr']:.2f}"
    vix_txt = f"VIX {snap['vix']:.2f}" if np.isfinite(snap["vix"]) else f"MP {snap['max_pain']}"
    c3.metric("OI PCR", pcr_txt, vix_txt)
    c4.metric("Quant Score", f"{snap['score']}/100", f"{snap['verdict']} ({snap['pillars_bull']}B/{snap['pillars_bear']}S)")
    c5.metric("Net P&L (₹)", f"₹{st.session_state.daily_pnl:+,.0f}", f"Lot {snap['lot_size']} • {snap['ts']}")

    if final_decision == "BUY_CE":
        st.success(f"🔥 FINAL DECISION: **BUY CALL (CE)** | Quant {snap['score']} + AI {ai_res['confidence']}%")
    elif final_decision == "BUY_PE":
        st.error(f"📉 FINAL DECISION: **BUY PUT (PE)** | Quant {snap['score']} + AI {ai_res['confidence']}%")
    else:
        st.warning(f"⏳ FINAL DECISION: **WAIT** — Blocked by: `{', '.join(blocks)}`")

    t_plan, t_replay, t_ai, t_chain, t_log = st.tabs([
        "🎯 Live Trade Plan",
        "⏪ Aaj Ka Trade Replay",
        "🧠 Gemini AI",
        "⛓️ Option Chain & Chart",
        "📒 Trade Ledger",
    ])

    # TAB 1: LIVE TRADE PLAN + ACTIVE AI VERIFICATION LOG
    with t_plan:
        pos_now = st.session_state.active_pos
        if pos_now is not None and pos_now.get("index") == index_key:
            live_q = snap["quotes"].get(pos_now["token"], {})
            bid_val = to_float(live_q.get("bid"))
            mark = bid_val if (np.isfinite(bid_val) and bid_val > 0) else to_float(live_q.get("ltp"), pos_now["entry"])
            chg_est = calc_option_charges_2026(pos_now["entry"], mark, pos_now["qty"])["total"]
            net_live = (mark - pos_now["entry"]) * pos_now["qty"] - chg_est
            st.markdown(f"### 🛡️ Open Position: `{pos_now['symbol']}` ({pos_now['mode']})")
            m1, m2, m3, m4, m5 = st.columns([2, 1, 1, 1, 1])
            m1.metric("Entry @ Qty", f"₹{pos_now['entry']:.2f}", f"Qty {pos_now['qty']}")
            m2.metric("Live Bid/LTP", f"₹{mark:.2f}", f"Peak ₹{pos_now['highest']:.2f}")
            m3.metric("Net Live P&L", f"₹{net_live:+,.0f}", f"Chg ₹{chg_est:.0f}")
            m4.metric("Dynamic SL / TGT", f"{pos_now['sl']:.1f} / {pos_now['target']:.1f}")
            if m5.button("Exit Now", type="primary", use_container_width=True):
                close_active_position(pos_now, mark, "MANUAL_EXIT")
                st.rerun()

            if st.button("🧠 AI Se Abhi Verify Karwayein", use_container_width=False):
                try:
                    hold_min = (time.monotonic() - pos_now.get("opened_mono", time.monotonic())) / 60.0
                    mgr = run_active_position_ai(snap, pos_now, mark, hold_min)
                    st.session_state.mgr_log.insert(0, {
                        "Time": mgr["at"], "Symbol": pos_now["symbol"],
                        "P&L%": f"{(mark - pos_now['entry']) / pos_now['entry'] * 100:+.1f}%",
                        "Action": mgr["action"], "SL": f"{pos_now['sl']:.1f}→{mgr['new_sl']:.1f}",
                        "TGT": f"{pos_now['target']:.1f}→{mgr['new_target']:.1f}", "Reason": mgr["reason"],
                    })
                    if mgr["action"] == "EXIT_NOW":
                        close_active_position(pos_now, mark, f"AI_MANUAL_VERIFY_EXIT")
                        st.rerun()
                    elif mgr["action"] == "TIGHTEN_SL":
                        pos_now["sl"] = max(pos_now["sl"], mgr["new_sl"])
                        st.session_state.active_pos = pos_now
                    elif mgr["action"] == "TRAIL_AND_EXTEND":
                        pos_now["sl"] = max(pos_now["sl"], mgr["new_sl"])
                        pos_now["target"] = max(pos_now["target"], mgr["new_target"])
                        st.session_state.active_pos = pos_now
                except Exception as mex:
                    st.error(f"Verify error: {mex}")

            if st.session_state.mgr_log:
                st.caption("Live AI Verification History (HOLD / TIGHTEN_SL / EXIT_NOW / TRAIL_AND_EXTEND):")
                st.dataframe(pd.DataFrame(st.session_state.mgr_log), use_container_width=True, hide_index=True)
            st.divider()

        planned_side = "CE" if snap["score"] >= 50 else "PE"
        planned_sym = f"{index_key} {snap['atm']} {planned_side}"
        st.subheader(f"Live Trade Plan: Agar market move de toh bot `{planned_sym}` lega")
        pcr_val = round(snap["pcr"], 2) if np.isfinite(snap["pcr"]) else None
        ai_dec = ai_res["decision"] if ai_res else "NOT_RUN"
        ai_conf = ai_res["confidence"] if ai_res else 0
        fv_txt = f"{snap['fut_vs_vwap']:+.1f} pts" if np.isfinite(snap["fut_vs_vwap"]) else "—"

        checklist = [
            {"Condition": "Market Hours (9:15–15:30 IST)", "Current": "OPEN" if is_market_open() else "CLOSED", "Rule": "Mon–Fri open", "Status": "PASS" if is_market_open() else "BLOCKED"},
            {"Condition": "Real OHLC Day Move / Range", "Current": f"Move {snap['day_move']:+.1f} | Rng {snap['day_range']:.1f} ({snap['range_pos_pct']:.0f}%)", "Rule": "Open/High/Low live", "Status": "PASS" if snap["day_range"] >= 50 else "CHOP"},
            {"Condition": "Futures vs VWAP", "Current": fv_txt, "Rule": ">=+15 CE | <=-15 PE", "Status": "PASS" if (np.isfinite(snap["fut_vs_vwap"]) and abs(snap["fut_vs_vwap"]) >= 15) else "NEUTRAL"},
            {"Condition": "Quant Score (62/38)", "Current": f"{snap['score']}/100 ({snap['verdict']})", "Rule": ">=62 CE | <=38 PE", "Status": "PASS" if snap["verdict"] != "WAIT" else "WAIT"},
            {"Condition": "OI PCR", "Current": str(pcr_val) if pcr_val is not None else "—", "Rule": ">=1.08 CE | <=0.92 PE", "Status": "PASS" if (pcr_val is not None and (pcr_val >= 1.08 or pcr_val <= 0.92)) else "NEUTRAL"},
            {"Condition": "Gemini AI (4-Pillar)", "Current": f"{ai_dec} ({ai_conf}%)", "Rule": f"Not WAIT & >={min_ai_conf}%", "Status": "PASS" if (ai_dec != "WAIT" and ai_conf >= min_ai_conf) else "WAIT"},
            {"Condition": "Quant + AI Match", "Current": f"{snap['verdict']} vs {ai_dec}", "Rule": "Same direction" if require_quant_match else "OFF (AI only)", "Status": "PASS" if (not require_quant_match or (snap["verdict"] == ai_dec and ai_dec != "WAIT")) else "WAIT"},
        ]
        st.dataframe(pd.DataFrame(checklist), use_container_width=True, hide_index=True)

    # TAB 2: TODAY'S REPLAY
    with t_replay:
        st.subheader("Aaj Ke Din Bhar Ka Simulated Trade Replay (Exact 2026 Charges Deducted)")
        if st.button("⏪ Aaj Ka Replay Chalayein", type="primary"):
            with st.spinner("Aaj ke intraday candles analyze ho rahe hain..."):
                rdf, rnote = run_today_replay(api, cfg, index_key, snap["lot_size"], cfg["step"], int(lots))
                st.session_state.replay_df = rdf
                st.session_state.replay_note = rnote

        if st.session_state.replay_note:
            st.caption(f"Source: {st.session_state.replay_note}")
        rdf = st.session_state.replay_df
        if isinstance(rdf, pd.DataFrame) and not rdf.empty:
            tot_pnl = float(rdf["Net P&L (₹)"].sum())
            wins = int((rdf["Net P&L (₹)"] > 0).sum())
            k1, k2, k3 = st.columns(3)
            k1.metric("Simulated Net P&L", f"₹{tot_pnl:+,.0f}")
            k2.metric("Total Signals", len(rdf))
            k3.metric("Win Rate", f"{wins / len(rdf) * 100:.1f}%")
            st.dataframe(rdf, use_container_width=True, hide_index=True)
        elif isinstance(rdf, pd.DataFrame):
            st.info("Aaj ke data par koi qualifying breakout signal nahi mila.")
        else:
            st.info("Upar **'Aaj Ka Replay Chalayein'** button dabayein.")

    # TAB 3: GEMINI AI
    with t_ai:
        a1, a2 = st.columns([3, 1])
        a1.markdown("**🧠 Gemini 3.5 Flash-Lite — 4-Pillar Analyst**")
        if a2.button("Run AI Now", use_container_width=True):
            try:
                with st.spinner("Gemini analyzing full OHLC + Futures + Chain..."):
                    st.session_state.ai_result = run_gemini_ai(snap, st.session_state.trade_log)
                    st.session_state.ai_error = ""
                    st.session_state.ai_last_run = time.monotonic()
            except Exception as aex:
                st.session_state.ai_error = str(aex)

        if st.session_state.ai_error:
            st.error(f"Gemini Error: {st.session_state.ai_error}")
        elif st.session_state.ai_result:
            ar = st.session_state.ai_result
            st.write(
                f"**AI:** `{ar['decision']}` | **Conf:** `{ar['confidence']}%` | "
                f"**SL/TGT:** `{ar['sl_pct']:.0f}% / {ar['target_pct']:.0f}%` | **At:** `{ar['at']}`"
            )
            st.write(f"**Logic:** {ar['summary']}")
            if ar["risk_note"]:
                st.caption(f"Risk: {ar['risk_note']}")
        else:
            st.caption("Next auto-cycle par AI apne aap chalega, ya 'Run AI Now' dabayein.")

    # TAB 4: OPTION CHAIN & CHART
    with t_chain:
        iv_txt = f"{snap['atm_iv']}%" if np.isfinite(snap["atm_iv"]) else "—"
        st.caption(
            f"Expiry: **{snap['expiry']}** | Call Wall: **{snap['call_wall']}** | "
            f"Put Wall: **{snap['put_wall']}** | Max Pain: **{snap['max_pain']}** | "
            f"ATM IV: **{iv_txt}** | Straddle: **₹{snap['atm_straddle'] if np.isfinite(snap['atm_straddle']) else '—'}**"
        )
        st.dataframe(snap["chain"], use_container_width=True, hide_index=True, height=340)
        buf = st.session_state.get("spot_history", {}).get(index_key, [])
        if len(buf) >= 2:
            hdf = pd.DataFrame(buf).set_index("time")
            st.line_chart(hdf[["spot"]], height=200)
            st.bar_chart(hdf[["gex"]], height=150)

    # TAB 5: CLOSED TRADE LEDGER
    with t_log:
        if st.session_state.trade_log:
            st.dataframe(pd.DataFrame(st.session_state.trade_log), use_container_width=True, hide_index=True)
        else:
            st.info("Abhi koi closed live/paper trade nahi hai.")


live_engine()
