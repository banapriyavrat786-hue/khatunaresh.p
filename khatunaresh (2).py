"""
GRK SNIPER V15.2 — LIVE TRADE PLAN + TODAY'S REPLAY + AUTO-AI ENGINE (Single-File)
- Safe startup (title renders immediately, no blank screen)
- Angel One SmartAPI (2 paced calls/cycle, verified tokens & FULL schema)
- Pure-Python Black-Scholes Greeks & signed GEX proxy (no scipy needed)
- Fixed Momentum (3-min + day_move from session open) & 62/38 Quant thresholds
- Autonomous Gemini AI Risk Officer (default gemini-3.5-flash-lite, 5-min interval)
- Two separate clear views:
    1) Live Trade Plan (Which trade & exact PASS/FAIL conditions)
    2) Aaj Ka Trade Replay (What time, which trade, Profit/Loss simulation for today)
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

st.set_page_config(page_title="GRK AI Trader V15.2", page_icon="🤖", layout="wide")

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
        "default_lot": 75,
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
    "<h2 style='margin-bottom:0'>🤖 GRK AI TRADER V15.2 "
    "<span style='font-size:0.6em;color:#888'>| Live Plan + Today's Replay + Auto-AI</span></h2>",
    unsafe_allow_html=True,
)
st.caption("Angel One SmartAPI (2-Call Batched) • Pure-Python Greeks • Gemini Auto-Brain • Risk-Guarded Execution")

if not SMARTAPI_OK:
    st.error(f"smartapi-python load error: {SMARTAPI_ERR}")
    st.stop()


# ============================================================
# HELPERS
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
# SCRIP MASTER (Cached 12 Hours)
# ============================================================
@st.cache_data(ttl=43200, show_spinner=False)
def load_master_options(index_key: str) -> pd.DataFrame:
    resp = requests.get(MASTER_URL, timeout=30)
    resp.raise_for_status()
    df = pd.DataFrame(resp.json())
    sub = df[
        (df["name"].astype(str).str.upper() == index_key)
        & (df["exch_seg"].astype(str).str.upper() == "NFO")
        & (df["instrumenttype"].astype(str).str.upper() == "OPTIDX")
    ].copy()
    sub["expiry_dt"] = pd.to_datetime(sub["expiry"], format="%d%b%Y", errors="coerce")
    sub["strike_num"] = pd.to_numeric(sub["strike"], errors="coerce") / 100.0
    sub["lot_num"] = pd.to_numeric(sub.get("lotsize", 0), errors="coerce")
    return sub.dropna(subset=["expiry_dt", "strike_num"])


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


def place_broker_order(api: SmartConnect, symbol: str, token: str, side: str, qty: int, exchange: str = "NFO") -> str:
    params = {
        "variety": "NORMAL",
        "tradingsymbol": str(symbol),
        "symboltoken": str(token),
        "transactiontype": str(side),
        "exchange": str(exchange),
        "ordertype": "MARKET",
        "producttype": "INTRADAY",
        "duration": "DAY",
        "price": "0",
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
# 2-CALL FAST LIVE MARKET SNAPSHOT
# ============================================================
def fetch_live_snapshot(api: SmartConnect, cfg: dict, index_key: str, wings: int, min_gap: float):
    opt_df = load_master_options(index_key)

    pace_api(min_gap)
    spot = np.nan
    vix = np.nan
    res_idx = api.getMarketData("FULL", {"NSE": [cfg["token"], cfg["vix_token"]]})
    if not isinstance(res_idx, dict) or not res_idx.get("status"):
        msg = str((res_idx or {}).get("message", "Empty NSE quote response"))
        if "rate" in msg.lower() or "denied" in msg.lower():
            raise RuntimeError("RATE_LIMIT: " + msg)
        pace_api(min_gap)
        fb = api.ltpData("NSE", cfg["symbol"], cfg["fallback_token"])
        if isinstance(fb, dict) and fb.get("status"):
            spot = to_float(fb["data"].get("ltp"))
    else:
        for row in (res_idx.get("data") or {}).get("fetched", []):
            tok = str(row.get("symbolToken", row.get("token", "")))
            if tok == cfg["token"]:
                spot = to_float(row.get("ltp"))
            elif tok == cfg["vix_token"]:
                vix = to_float(row.get("ltp"))

    if not np.isfinite(spot) or spot <= 0:
        raise RuntimeError("Invalid spot price received from Angel One.")

    contracts, expiry, atm = select_contracts(opt_df, spot, cfg["step"], wings)
    if contracts.empty:
        raise RuntimeError("No option contracts matched around ATM.")

    lot_vals = contracts["lot_num"].dropna()
    lot_size = int(lot_vals.iloc[0]) if not lot_vals.empty and lot_vals.iloc[0] > 0 else cfg["default_lot"]

    tokens = contracts["token"].astype(str).tolist()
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
    hrs_left = max(0.5, (exp_close - now_ist()).total_seconds() / 3600.0)
    t_years = hrs_left / (365.0 * 24.0)

    by_strike: dict[int, dict] = {}
    quote_lookup: dict[str, dict] = {}
    total_ce_oi = 0.0
    total_pe_oi = 0.0
    total_gex_m = 0.0

    for row in fetched:
        tok = str(row.get("symbolToken", row.get("token", "")))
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
        else:
            total_ce_oi += oi
        total_gex_m += strike_gex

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
    pcr = (total_pe_oi / total_ce_oi) if total_ce_oi > 0 else np.nan
    call_wall = int(chain_df.loc[chain_df["CE OI"].idxmax(), "Strike"]) if not chain_df.empty and chain_df["CE OI"].max() > 0 else None
    put_wall = int(chain_df.loc[chain_df["PE OI"].idxmax(), "Strike"]) if not chain_df.empty and chain_df["PE OI"].max() > 0 else None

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

    hist = st.session_state.setdefault("spot_history", {})
    buf = hist.setdefault(index_key, [])
    now_str = now_ist().strftime("%H:%M:%S")
    buf.append({"time": now_str, "spot": spot, "gex": round(total_gex_m, 2)})
    if len(buf) > 200:
        del buf[:-200]

    # Fixed Day Move & 3-Min Momentum
    day_open_map = st.session_state.setdefault("day_open", {})
    if index_key not in day_open_map:
        day_open_map[index_key] = spot
    day_move = round(spot - day_open_map[index_key], 2)

    momentum = "FLAT"
    move_3m = 0.0
    if len(buf) >= 15:
        move_3m = round(buf[-1]["spot"] - buf[-15]["spot"], 2)
        if move_3m >= 20 or day_move >= 60:
            momentum = "UP"
        elif move_3m <= -20 or day_move <= -60:
            momentum = "DOWN"
    elif abs(day_move) >= 60:
        momentum = "UP" if day_move > 0 else "DOWN"

    # Quant Score (0-100) with practical 62/38 thresholds
    score = 50
    reasons = []
    if np.isfinite(pcr):
        if pcr >= 1.15:
            score += 18
            reasons.append(f"PCR Bullish ({pcr:.2f})")
        elif pcr <= 0.85:
            score -= 18
            reasons.append(f"PCR Bearish ({pcr:.2f})")
    if total_gex_m > 0:
        score += 12
        reasons.append(f"GEX +ve ({total_gex_m:+.1f})")
    elif total_gex_m < 0:
        score -= 12
        reasons.append(f"GEX -ve ({total_gex_m:+.1f})")
    if momentum == "UP":
        score += 10
        reasons.append(f"Momentum UP (day {day_move:+.1f})")
    elif momentum == "DOWN":
        score -= 10
        reasons.append(f"Momentum DOWN (day {day_move:+.1f})")
    if np.isfinite(atm_iv) and atm_iv > 30.0:
        reasons.append(f"High IV warning ({atm_iv:.1f}%)")
    score = max(0, min(100, score))

    verdict = "BUY_CE" if score >= 62 else ("BUY_PE" if score <= 38 else "WAIT")

    return {
        "ts": now_str,
        "index": index_key,
        "spot": spot,
        "vix": vix,
        "atm": atm,
        "expiry": expiry.strftime("%d%b%Y").upper(),
        "lot_size": lot_size,
        "pcr": pcr,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "total_gex": round(total_gex_m, 2),
        "atm_straddle": atm_straddle,
        "atm_iv": atm_iv,
        "momentum": momentum,
        "move_3m": move_3m,
        "day_move": day_move,
        "score": score,
        "verdict": verdict,
        "reasons": reasons,
        "chain": chain_df,
        "quotes": quote_lookup,
        "recent_spots": [round(x["spot"], 2) for x in buf[-12:]],
    }


# ============================================================
# TODAY'S INTRADAY REPLAY / SIMULATION (Separate On-Demand Call)
# ============================================================
def run_today_replay(api: SmartConnect, cfg: dict, index_key: str, lot_size: int, step: int, lots_qty: int):
    """Fetches today's 5-min candles once (on button click) and simulates trades."""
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
        # Graceful fallback to in-memory session ticks if getCandleData is rate-limited
        buf = st.session_state.get("spot_history", {}).get(index_key, [])
        if len(buf) >= 6:
            source_note = f"In-Memory Session Ticks (getCandleData skipped: {str(exc)[:60]})"
            candles = [[f"{today}T{x['time']}+05:30", x["spot"], x["spot"], x["spot"], x["spot"], 0] for x in buf]
        else:
            return pd.DataFrame(), f"Candle API error: {exc}. (Live ticks jama hone par retry karein.)"

    if len(candles) < 4:
        return pd.DataFrame(), "Aaj ka replay chalane ke liye kam se kam 4 candles/ticks chahiye."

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
    est_delta = 0.50  # ATM option delta estimate for spot-to-option P&L simulation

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
                est_opt_pts = round(spot_pts * est_delta, 2)
                est_pnl = round(est_opt_pts * qty, 2)
                trades.append({
                    "Entry Time": pos["Entry Time"],
                    "Exit Time": tstr,
                    "Trade": pos["Trade"],
                    "Entry Spot": pos["Entry Spot"],
                    "Exit Spot": round(px, 2),
                    "Spot Pts": round(spot_pts, 1),
                    "Est. Opt P&L (₹)": est_pnl,
                    "Result": "PROFIT" if est_pnl > 0 else ("LOSS" if est_pnl < 0 else "FLAT"),
                    "Exit Reason": "TARGET" if hit_tgt else ("SL" if hit_sl else "EOD"),
                })
                pos = None

    return pd.DataFrame(trades), source_note


# ============================================================
# GEMINI AI BRAIN
# ============================================================
def run_gemini_ai(snap: dict, trade_log: list) -> dict:
    if not GENAI_OK:
        raise RuntimeError("google-genai package missing in requirements.txt.")
    key = get_secret("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing in Streamlit Secrets.")
    model_name = get_secret("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=key)

    packet = {
        "time_ist": snap["ts"],
        "index": snap["index"],
        "spot": snap["spot"],
        "day_move_pts": snap.get("day_move", 0),
        "move_3m_pts": snap.get("move_3m", 0),
        "recent_spots": snap["recent_spots"],
        "vix": None if not np.isfinite(snap["vix"]) else round(snap["vix"], 2),
        "atm": snap["atm"],
        "expiry": snap["expiry"],
        "pcr": None if not np.isfinite(snap["pcr"]) else round(snap["pcr"], 2),
        "call_wall": snap["call_wall"],
        "put_wall": snap["put_wall"],
        "net_gex_proxy": snap["total_gex"],
        "atm_straddle": None if not np.isfinite(snap["atm_straddle"]) else snap["atm_straddle"],
        "atm_iv_pct": None if not np.isfinite(snap["atm_iv"]) else snap["atm_iv"],
        "momentum": snap["momentum"],
        "quant_score": snap["score"],
        "quant_verdict": snap["verdict"],
        "last_5_trades": trade_log[:5],
    }

    prompt = (
        "Tum Indian index options ke senior institutional risk officer aur trader ho. "
        "Is live snapshot (day_move_pts, move_3m_pts samet) aur last_5_trades memory ko dekh kar STRICT JSON do "
        "with keys: decision (BUY_CE / BUY_PE / WAIT), confidence (0-100 integer), "
        "sl_pct (10-30), target_pct (20-60), summary (short Hinglish, max 2 lines), "
        "risk_note (1 line). Sideways ya conflicting data par WAIT do. "
        "Missing data guess mat karo. Data: " + json.dumps(packet)
    )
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
        data = json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if not m:
            raise RuntimeError(f"Non-JSON AI response: {raw[:200]}")
        data = json.loads(m.group(0))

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
    "active_pos": None,
    "trade_log": [],
    "daily_pnl": 0.0,
    "trade_date": "",
    "replay_df": None,
    "replay_note": "",
}.items():
    if k not in st.session_state:
        st.session_state[k] = v

today_str = now_ist().strftime("%Y-%m-%d")
if st.session_state.trade_date != today_str:
    st.session_state.daily_pnl = 0.0
    st.session_state.trade_date = today_str
    st.session_state.day_open = {}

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
    ai_gap_sec = st.slider("AI Interval (sec)", 120, 600, 300, step=30)
    min_ai_conf = st.slider("Min AI Confidence (%)", 60, 95, 70)
    require_quant_match = st.toggle("Quant + AI Dono Agree Karein", value=True)

    st.divider()
    st.header("3️⃣ Auto-Trade & Risk Guard")
    auto_trade_on = st.toggle("⚡ Auto Execute on Final Decision", value=True)
    lots = st.number_input("Lots", 1, 20, 1)
    max_trades_day = st.number_input("Max Trades / Day", 1, 10, 3)
    max_daily_loss = st.number_input("Daily Max Loss Lock (₹)", 500, 100000, 3000, step=500)
    auto_trail = st.toggle("Auto Trailing SL", value=True)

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
        try:
            order_id = place_broker_order(api, q["symbol"], tok, "BUY", qty, cfg["opt_exch"])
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
        "highest": float(entry),
        "sl": round(entry * (1 - sl_pct / 100.0), 2),
        "target": round(entry * (1 + tgt_pct / 100.0), 2),
        "opened": snap["ts"],
        "source": source_label,
    }
    return True, f"{mode_tag} BUY executed: {q['symbol']} Qty {qty} @ ₹{entry:.2f} (ID: {order_id})"


def close_active_position(pos: dict, exit_price: float, reason: str):
    pnl = round((exit_price - pos["entry"]) * pos["qty"], 2)
    exit_id = "VIRTUAL"
    if pos["mode"] == "LIVE":
        try:
            exit_id = place_broker_order(api, pos["symbol"], pos["token"], "SELL", pos["qty"], cfg["opt_exch"])
        except Exception as exc:
            st.error(f"CRITICAL: LIVE Exit failed ({exc}) — Broker app se manually square off karein!")
            return
    st.session_state.daily_pnl = round(st.session_state.daily_pnl + pnl, 2)
    st.session_state.trade_log.insert(0, {
        "Date": today_str,
        "Mode": pos["mode"],
        "Symbol": pos["symbol"],
        "Qty": pos["qty"],
        "Entry": round(pos["entry"], 2),
        "Exit": round(exit_price, 2),
        "P&L (₹)": pnl,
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

    if ai_auto and (time.monotonic() - st.session_state.ai_last_run >= ai_gap_sec):
        st.session_state.ai_last_run = time.monotonic()
        try:
            st.session_state.ai_result = run_gemini_ai(snap, st.session_state.trade_log)
            st.session_state.ai_error = ""
        except Exception as aex:
            st.session_state.ai_error = str(aex)

    pos = st.session_state.active_pos
    if pos is not None and pos.get("index") == index_key:
        live_q = snap["quotes"].get(pos["token"], {})
        bid_val = to_float(live_q.get("bid"))
        mark = bid_val if (np.isfinite(bid_val) and bid_val > 0) else to_float(live_q.get("ltp"), pos["entry"])
        if auto_trail and mark > pos["highest"]:
            pos["highest"] = mark
            gain_pct = (pos["highest"] - pos["entry"]) / pos["entry"] * 100.0
            if gain_pct >= 35.0:
                pos["sl"] = max(pos["sl"], round(pos["highest"] * 0.88, 2))
            elif gain_pct >= 20.0:
                pos["sl"] = max(pos["sl"], round(pos["entry"], 2))
            st.session_state.active_pos = pos

        if mark <= pos["sl"]:
            close_active_position(pos, mark, "AUTO_TRAILING_SL")
        elif mark >= pos["target"]:
            close_active_position(pos, mark, "AUTO_TARGET_HIT")
        elif now_ist().time() >= dtime(15, 20):
            close_active_position(pos, mark, "EOD_SQUARE_OFF")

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
    c1.metric(f"{cfg['display']} Spot", f"₹{snap['spot']:,.2f}", f"Day {snap['day_move']:+.1f} • {snap['momentum']}")
    c2.metric("Net GEX Proxy", f"{snap['total_gex']:+.2f}", "Bullish" if snap["total_gex"] > 0 else "Bearish")
    pcr_txt = "—" if not np.isfinite(snap["pcr"]) else f"{snap['pcr']:.2f}"
    vix_txt = f"VIX {snap['vix']:.2f}" if np.isfinite(snap["vix"]) else f"Exp {snap['expiry']}"
    c3.metric("OI PCR", pcr_txt, vix_txt)
    c4.metric("Quant Score", f"{snap['score']}/100", snap["verdict"])
    c5.metric("Day P&L (₹)", f"₹{st.session_state.daily_pnl:+,.0f}", f"Tick {snap['ts']}")

    if final_decision == "BUY_CE":
        st.success(f"🔥 FINAL DECISION: **BUY CALL (CE)** | Quant {snap['score']} + AI {ai_res['confidence']}%")
    elif final_decision == "BUY_PE":
        st.error(f"📉 FINAL DECISION: **BUY PUT (PE)** | Quant {snap['score']} + AI {ai_res['confidence']}%")
    else:
        st.warning(f"⏳ FINAL DECISION: **WAIT** — Blocked by: `{', '.join(blocks)}`")

    # ---- SEPARATE SECTION TABS ----
    t_plan, t_replay, t_ai, t_chain, t_log = st.tabs([
        "🎯 Live Trade Plan",
        "⏪ Aaj Ka Trade Replay",
        "🧠 Gemini AI",
        "⛓️ Option Chain & Chart",
        "📒 Trade Ledger",
    ])

    # TAB 1: LIVE TRADE PLAN & EXACT CONDITIONS
    with t_plan:
        planned_side = "CE" if snap["score"] >= 50 else "PE"
        planned_sym = f"{index_key} {snap['atm']} {planned_side}"
        st.subheader(f"Live Trade Plan: Agar market live move de toh bot `{planned_sym}` lega")
        pcr_val = round(snap["pcr"], 2) if np.isfinite(snap["pcr"]) else None
        ai_dec = ai_res["decision"] if ai_res else "NOT_RUN"
        ai_conf = ai_res["confidence"] if ai_res else 0

        checklist = [
            {"Condition": "Market Hours (9:15–15:30 IST)", "Current": "OPEN" if is_market_open() else "CLOSED", "Rule": "Mon–Fri open", "Status": "PASS" if is_market_open() else "BLOCKED"},
            {"Condition": "Quant Score (62/38)", "Current": f"{snap['score']}/100 ({snap['verdict']})", "Rule": ">=62 CE | <=38 PE", "Status": "PASS" if snap["verdict"] != "WAIT" else "WAIT"},
            {"Condition": "OI PCR", "Current": str(pcr_val) if pcr_val is not None else "—", "Rule": ">=1.15 CE | <=0.85 PE", "Status": "PASS" if (pcr_val is not None and (pcr_val >= 1.15 or pcr_val <= 0.85)) else "NEUTRAL"},
            {"Condition": "Momentum / Day Move", "Current": f"{snap['momentum']} (3m: {snap['move_3m']:+.1f}, Day: {snap['day_move']:+.1f})", "Rule": "±20 (3m) or ±60 (Day)", "Status": "PASS" if snap["momentum"] != "FLAT" else "WAIT"},
            {"Condition": "Gemini AI Decision", "Current": f"{ai_dec} ({ai_conf}%)", "Rule": f"Not WAIT & >={min_ai_conf}%", "Status": "PASS" if (ai_dec != "WAIT" and ai_conf >= min_ai_conf) else "WAIT"},
            {"Condition": "Quant + AI Match", "Current": f"{snap['verdict']} vs {ai_dec}", "Rule": "Same direction" if require_quant_match else "OFF (AI only)", "Status": "PASS" if (not require_quant_match or (snap["verdict"] == ai_dec and ai_dec != "WAIT")) else "WAIT"},
        ]
        st.dataframe(pd.DataFrame(checklist), use_container_width=True, hide_index=True)

        pos_now = st.session_state.active_pos
        if pos_now is not None and pos_now.get("index") == index_key:
            live_q = snap["quotes"].get(pos_now["token"], {})
            bid_val = to_float(live_q.get("bid"))
            mark = bid_val if (np.isfinite(bid_val) and bid_val > 0) else to_float(live_q.get("ltp"), pos_now["entry"])
            pnl = (mark - pos_now["entry"]) * pos_now["qty"]
            m1, m2, m3, m4, m5 = st.columns([2, 1, 1, 1, 1])
            m1.metric(f"OPEN ({pos_now['mode']})", pos_now["symbol"], f"Qty {pos_now['qty']} @ ₹{pos_now['entry']:.2f}")
            m2.metric("Live Bid/LTP", f"₹{mark:.2f}", f"Peak ₹{pos_now['highest']:.2f}")
            m3.metric("Live P&L", f"₹{pnl:+,.0f}")
            m4.metric("SL / TGT", f"{pos_now['sl']:.1f} / {pos_now['target']:.1f}")
            if m5.button("Exit Now", type="primary", use_container_width=True):
                close_active_position(pos_now, mark, "MANUAL_EXIT")
                st.rerun()

    # TAB 2: TODAY'S SIMULATED TRADE REPLAY
    with t_replay:
        st.subheader("Aaj Ke Din Bhar Ka Simulated Trade Replay")
        st.caption("Yeh alag simulated replay hai (ATM delta ~0.50 estimate) — batata hai aaj ke momentum mein kis time kaunsa trade banta aur profit/loss kya hota.")
        if st.button("⏪ Aaj Ka Replay Chalayein", type="primary"):
            with st.spinner("Aaj ke intraday candles analyze ho rahe hain..."):
                rdf, rnote = run_today_replay(api, cfg, index_key, snap["lot_size"], cfg["step"], int(lots))
                st.session_state.replay_df = rdf
                st.session_state.replay_note = rnote

        if st.session_state.replay_note:
            st.caption(f"Source: {st.session_state.replay_note}")
        rdf = st.session_state.replay_df
        if isinstance(rdf, pd.DataFrame) and not rdf.empty:
            tot_pnl = float(rdf["Est. Opt P&L (₹)"].sum())
            wins = int((rdf["Est. Opt P&L (₹)"] > 0).sum())
            k1, k2, k3 = st.columns(3)
            k1.metric("Simulated Total P&L", f"₹{tot_pnl:+,.0f}")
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
        a1.markdown("**🧠 Gemini AI Risk Officer (Continuous Memory)**")
        if a2.button("Run AI Now", use_container_width=True):
            try:
                with st.spinner("Gemini analyzing..."):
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

    # TAB 4: OPTION CHAIN & LIVE CHART
    with t_chain:
        iv_txt = f"{snap['atm_iv']}%" if np.isfinite(snap["atm_iv"]) else "—"
        st.caption(
            f"Expiry: **{snap['expiry']}** | Call Wall: **{snap['call_wall']}** | "
            f"Put Wall: **{snap['put_wall']}** | ATM IV: **{iv_txt}** | "
            f"Straddle: **₹{snap['atm_straddle'] if np.isfinite(snap['atm_straddle']) else '—'}**"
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
