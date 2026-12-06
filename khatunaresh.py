"""
GRK SNIPER V7 — Hybrid Quant AI (PAPER TRADING + HISTORICAL BACKTESTER)
Angel One SmartAPI + Deterministic Quant & Black-Scholes Greeks + Trailing SL + Gemini Memory & Veto.
No live broker orders are ever placed.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import pyotp
import streamlit as st
from SmartApi import SmartConnect

try:
    from google import genai
    from google.genai import types
    GEMINI_AVAILABLE = True
except Exception:
    GEMINI_AVAILABLE = False

try:
    from streamlit_autorefresh import st_autorefresh
    AUTOREFRESH_AVAILABLE = True
except Exception:
    AUTOREFRESH_AVAILABLE = False

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = os.getenv("GRK_DB_PATH", "grk_sniper.sqlite3")
MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"

INDEX = {
    "NIFTY": {"token": "99926000", "symbol": "Nifty 50", "step": 50, "default_lot": 75},
    "BANKNIFTY": {"token": "99926009", "symbol": "Nifty Bank", "step": 100, "default_lot": 30},
}
VIX_TOKEN = "99926017"

st.set_page_config(page_title="GRK SNIPER V7", page_icon="🧠", layout="wide")
st.title("🧠 GRK SNIPER V7 — HYBRID QUANT AI SUITE")
st.caption("Black-Scholes Greeks • Trailing SL • Gemini Memory & Veto • Live Paper Desk & Backtester")
st.error("PAPER MODE ONLY — Zero real broker orders are placed. Simulated fills and backtests are for research only.")

# ---------------------------- GENERAL HELPERS ---------------------------- #
def now_ist():
    return datetime.now(IST)

def safe_float(x, default=np.nan):
    try:
        y = float(x)
        return y if np.isfinite(y) else default
    except (TypeError, ValueError):
        return default

def get_secret(name, default=""):
    try:
        return str(st.secrets.get(name, default)).strip()
    except Exception:
        return os.getenv(name, default).strip()

def api_data(response):
    if not isinstance(response, dict):
        raise RuntimeError("Empty or malformed Angel One response.")
    if response.get("status") is False:
        raise RuntimeError(response.get("message", "Angel One API returned status=false"))
    return response.get("data")

def db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS option_snapshots(
            ts TEXT NOT NULL, idx TEXT NOT NULL, token TEXT NOT NULL,
            symbol TEXT, ltp REAL, oi REAL, volume REAL,
            PRIMARY KEY(ts, idx, token))""")
        con.execute("""CREATE TABLE IF NOT EXISTS trades(
            id INTEGER PRIMARY KEY AUTOINCREMENT, opened_at TEXT, closed_at TEXT,
            idx TEXT, strategy TEXT, symbol TEXT, side TEXT, qty INTEGER,
            entry REAL, exit REAL, sl REAL, target REAL, pnl REAL,
            status TEXT, score REAL, reason TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS app_state(
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")

def state_get(key, default=None):
    with db() as con:
        row = con.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default

def state_set(key, value):
    with db() as con:
        con.execute(
            "INSERT INTO app_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

def log_snapshot(index_name, quotes):
    ts = now_ist().replace(second=0, microsecond=0).isoformat()
    rows = []
    for _, r in quotes.iterrows():
        rows.append((
            ts, index_name, str(r.get("token", "")), str(r.get("symbol", "")),
            safe_float(r.get("ltp"), 0), safe_float(r.get("openInterest"), 0),
            safe_float(r.get("volume"), 0),
        ))
    with db() as con:
        con.executemany("INSERT OR REPLACE INTO option_snapshots VALUES(?,?,?,?,?,?,?)", rows)

def prior_snapshot(index_name, token):
    with db() as con:
        row = con.execute(
            """SELECT ltp,oi,volume,ts FROM option_snapshots
               WHERE idx=? AND token=? ORDER BY ts DESC LIMIT 1 OFFSET 1""",
            (index_name, str(token)),
        ).fetchone()
    return dict(row) if row else None

# ---------------------------- BLACK-SCHOLES GREEKS ---------------------------- #
def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def _norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)

def bs_price_and_greeks(spot, strike, t_years, r, sigma, opt_type):
    if t_years <= 1e-6 or sigma <= 1e-4 or spot <= 0 or strike <= 0:
        intrinsic = max(0.0, spot - strike) if opt_type == "CE" else max(0.0, strike - spot)
        delta = (1.0 if spot > strike else 0.0) if opt_type == "CE" else (-1.0 if spot < strike else 0.0)
        return intrinsic, delta, 0.0
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * math.sqrt(t_years))
    d2 = d1 - sigma * math.sqrt(t_years)
    if opt_type == "CE":
        price = spot * _norm_cdf(d1) - strike * math.exp(-r * t_years) * _norm_cdf(d2)
        delta = _norm_cdf(d1)
        theta_annual = -(spot * _norm_pdf(d1) * sigma) / (2.0 * math.sqrt(t_years)) - r * strike * math.exp(-r * t_years) * _norm_cdf(d2)
    else:
        price = strike * math.exp(-r * t_years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
        theta_annual = -(spot * _norm_pdf(d1) * sigma) / (2.0 * math.sqrt(t_years)) + r * strike * math.exp(-r * t_years) * _norm_cdf(-d2)
    return price, delta, theta_annual / 365.0

def implied_vol_and_greeks(spot, strike, t_years, market_price, opt_type, r=0.07):
    if not np.isfinite(market_price) or market_price <= 0.5 or t_years <= 1e-6:
        return np.nan, np.nan, np.nan
    low, high = 0.02, 3.0
    iv = 0.18
    for _ in range(35):
        mid = 0.5 * (low + high)
        est, _, _ = bs_price_and_greeks(spot, strike, t_years, r, mid, opt_type)
        if abs(est - market_price) < 0.05:
            iv = mid
            break
        if est < market_price:
            low = mid
        else:
            high = mid
        iv = mid
    _, delta, theta_day = bs_price_and_greeks(spot, strike, t_years, r, iv, opt_type)
    return round(iv * 100, 2), round(delta, 3), round(theta_day, 2)

# ---------------------------- ANGEL ONE ---------------------------- #
@st.cache_data(ttl=3600, show_spinner=False)
def load_scrip_master():
    r = requests.get(MASTER_URL, timeout=30)
    r.raise_for_status()
    df = pd.DataFrame(r.json())
    required = {"exch_seg", "name", "instrumenttype", "expiry", "strike", "symbol", "token"}
    missing = required - set(df.columns)
    if missing:
        raise RuntimeError(f"Scrip master missing columns: {sorted(missing)}")
    return df

def connect_angel(client_id, api_key, totp_secret, pin):
    broker = SmartConnect(api_key=api_key)
    otp = pyotp.TOTP(totp_secret).now()
    result = broker.generateSession(client_id, pin, otp)
    if not result or not result.get("status"):
        raise RuntimeError((result or {}).get("message", "Angel One login failed"))
    return broker

def get_ltp(api, exchange, symbol, token):
    data = api_data(api.ltpData(exchange, symbol, str(token)))
    if not data:
        raise RuntimeError(f"No LTP data for {symbol}")
    price = safe_float(data.get("ltp"))
    if not np.isfinite(price) or price <= 0:
        raise RuntimeError(f"Invalid LTP for {symbol}: {data.get('ltp')}")
    return price

def get_candles(api, token, interval, days):
    end = now_ist()
    params = {
        "exchange": "NSE", "symboltoken": str(token), "interval": interval,
        "fromdate": (end - timedelta(days=days)).strftime("%Y-%m-%d %H:%M"),
        "todate": end.strftime("%Y-%m-%d %H:%M"),
    }
    rows = api_data(api.getCandleData(params)) or []
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["time", "open", "high", "low", "close"]).sort_values("time")
    df = df.drop_duplicates("time").reset_index(drop=True)
    return add_indicators(df)

def fetch_historical_chunked(api, token, interval, total_days):
    end_dt = now_ist()
    start_dt = end_dt - timedelta(days=total_days)
    all_rows = []
    cur_start = start_dt
    while cur_start < end_dt:
        cur_end = min(cur_start + timedelta(days=25), end_dt)
        params = {
            "exchange": "NSE", "symboltoken": str(token), "interval": interval,
            "fromdate": cur_start.strftime("%Y-%m-%d %H:%M"),
            "todate": cur_end.strftime("%Y-%m-%d %H:%M"),
        }
        res = api.getCandleData(params)
        if res and res.get("status") and res.get("data"):
            all_rows.extend(res["data"])
        cur_start = cur_end + timedelta(minutes=1)
        time.sleep(0.15)
    if not all_rows:
        raise RuntimeError("No historical candles returned.")
    df = pd.DataFrame(all_rows, columns=["time", "open", "high", "low", "close", "volume"])
    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["time", "open", "high", "low", "close"]).sort_values("time")
    df = df.drop_duplicates("time").reset_index(drop=True)
    return add_indicators(df)

def add_indicators(df):
    if df.empty:
        return df
    close = df["close"]
    df["ema9"] = close.ewm(span=9, adjust=False).mean()
    df["ema21"] = close.ewm(span=21, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - 100 / (1 + rs)
    prev_close = close.shift(1)
    tr = pd.concat([(df.high - df.low), (df.high - prev_close).abs(), (df.low - prev_close).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    typical = (df.high + df.low + df.close) / 3
    vol = df.volume.fillna(0)
    cumvol = vol.cumsum().replace(0, np.nan)
    df["vwap_proxy"] = (typical * vol).cumsum() / cumvol
    df["vol_sma20"] = vol.rolling(20).mean()
    df["relative_volume"] = vol / df.vol_sma20.replace(0, np.nan)
    return df

# ---------------------------- OPTION CHAIN ---------------------------- #
def build_option_chain(api, master, index_name, spot, step, wings):
    opts = master[
        (master.exch_seg.astype(str).str.upper() == "NFO") &
        (master.name.astype(str).str.upper() == index_name) &
        (master.instrumenttype.astype(str).str.upper() == "OPTIDX")
    ].copy()
    opts["expiry_dt"] = pd.to_datetime(opts.expiry, format="%d%b%Y", errors="coerce")
    today = pd.Timestamp(now_ist().date())
    opts = opts[opts.expiry_dt.notna() & (opts.expiry_dt >= today)]
    if opts.empty:
        raise RuntimeError(f"No valid future {index_name} option expiry found.")
    expiry = opts.expiry_dt.min()
    opts = opts[opts.expiry_dt == expiry].copy()
    opts["strike_num"] = pd.to_numeric(opts.strike, errors="coerce") / 100
    atm = int(round(spot / step) * step)
    wanted = {atm + n * step for n in range(-wings, wings + 1)}
    selected = opts[opts.strike_num.isin(wanted)].copy()
    selected = selected[selected.symbol.astype(str).str.endswith(("CE", "PE"))]
    if selected.empty:
        raise RuntimeError("No option contracts found around ATM.")
    tokens = selected.token.astype(str).tolist()
    fetched = []
    for start in range(0, len(tokens), 50):
        response = api_data(api.getMarketData("FULL", {"NFO": tokens[start:start+50]}))
        if isinstance(response, dict):
            fetched.extend(response.get("fetched", []))
        elif isinstance(response, list):
            fetched.extend(response)
        time.sleep(0.15)
    if not fetched:
        raise RuntimeError("Angel One returned no option quotes.")
    q = pd.DataFrame(fetched)
    token_col = "symbolToken" if "symbolToken" in q.columns else "token"
    q[token_col] = q[token_col].astype(str)
    selected["token"] = selected.token.astype(str)
    q = q.merge(selected[["token", "symbol", "strike_num"]], left_on=token_col, right_on="token", how="inner")
    for c in ["ltp", "openInterest", "volume", "totalBuyQty", "totalSellQty"]:
        if c not in q.columns:
            q[c] = np.nan
        q[c] = pd.to_numeric(q[c], errors="coerce")
    q["option_type"] = np.where(q.symbol.str.endswith("CE"), "CE", "PE")

    exp_close = datetime.combine(expiry.date(), dtime(15, 30), tzinfo=IST)
    hrs_left = max(0.5, (exp_close - now_ist()).total_seconds() / 3600.0)
    t_years = hrs_left / (365.0 * 24.0)

    ivs, deltas, thetas = [], [], []
    q["oi_change"] = np.nan
    q["ltp_change"] = np.nan
    for ix, row in q.iterrows():
        prev = prior_snapshot(index_name, row["token"])
        if prev:
            q.loc[ix, "oi_change"] = safe_float(row["openInterest"], 0) - safe_float(prev["oi"], 0)
            q.loc[ix, "ltp_change"] = safe_float(row["ltp"], 0) - safe_float(prev["ltp"], 0)
        iv_val, d_val, th_val = implied_vol_and_greeks(spot, row["strike_num"], t_years, row["ltp"], row["option_type"])
        ivs.append(iv_val)
        deltas.append(d_val)
        thetas.append(th_val)

    q["iv_pct"] = ivs
    q["delta"] = deltas
    q["theta_day"] = thetas
    log_snapshot(index_name, q)
    return q, atm, expiry.strftime("%d%b%Y").upper()

def summarize_chain(q, atm):
    ce = q[q.option_type == "CE"]
    pe = q[q.option_type == "PE"]
    ceoi = ce.openInterest.sum(skipna=True)
    peoi = pe.openInterest.sum(skipna=True)
    pcr = peoi / ceoi if ceoi > 0 else np.nan
    call_wall = ce.loc[ce.openInterest.idxmax(), "strike_num"] if not ce.empty and ce.openInterest.notna().any() else np.nan
    put_wall = pe.loc[pe.openInterest.idxmax(), "strike_num"] if not pe.empty and pe.openInterest.notna().any() else np.nan
    atm_ce_row = ce[ce.strike_num == atm]
    atm_pe_row = pe[pe.strike_num == atm]
    ce_ltp = safe_float(atm_ce_row.ltp.iloc[0], np.nan) if len(atm_ce_row) else np.nan
    pe_ltp = safe_float(atm_pe_row.ltp.iloc[0], np.nan) if len(atm_pe_row) else np.nan
    atm_iv = np.nanmean([
        safe_float(atm_ce_row.iv_pct.iloc[0], np.nan) if len(atm_ce_row) else np.nan,
        safe_float(atm_pe_row.iv_pct.iloc[0], np.nan) if len(atm_pe_row) else np.nan,
    ])
    return {
        "call_oi": float(ceoi), "put_oi": float(peoi),
        "pcr": float(pcr) if np.isfinite(pcr) else np.nan,
        "call_wall": safe_float(call_wall), "put_wall": safe_float(put_wall),
        "atm_ce": ce_ltp, "atm_pe": pe_ltp,
        "atm_iv_pct": round(float(atm_iv), 2) if np.isfinite(atm_iv) else np.nan,
        "straddle": ce_ltp + pe_ltp if np.isfinite(ce_ltp) and np.isfinite(pe_ltp) else np.nan,
        "call_oi_change": float(ce.oi_change.sum(skipna=True)),
        "put_oi_change": float(pe.oi_change.sum(skipna=True)),
    }

# ---------------------------- QUANT ENGINE ---------------------------- #
def market_structure(df):
    if len(df) < 25:
        return {"bias": "UNKNOWN", "bos": "NOT_ENOUGH_DATA", "sweep": "UNKNOWN"}
    recent = df.iloc[-1]
    prior = df.iloc[-21:-1]
    swing_high = prior.high.max()
    swing_low = prior.low.min()
    bos = "BULLISH" if recent.close > swing_high else "BEARISH" if recent.close < swing_low else "NONE"
    sweep = "NONE"
    if recent.high > swing_high and recent.close < swing_high:
        sweep = "BUY_SIDE_LIQUIDITY_SWEEP"
    elif recent.low < swing_low and recent.close > swing_low:
        sweep = "SELL_SIDE_LIQUIDITY_SWEEP"
    bias = "BULLISH" if recent.ema9 > recent.ema21 > recent.ema50 else "BEARISH" if recent.ema9 < recent.ema21 < recent.ema50 else "MIXED"
    return {"bias": bias, "bos": bos, "sweep": sweep, "swing_high": float(swing_high), "swing_low": float(swing_low)}

def timeframe_state(df):
    if len(df) < 25:
        return {"state": "INSUFFICIENT_DATA", "score": 0}
    r = df.iloc[-1]
    score = 0
    if r.ema9 > r.ema21: score += 1
    if r.ema21 > r.ema50: score += 1
    if r.close > r.ema21: score += 1
    if np.isfinite(r.rsi) and r.rsi > 55: score += 1
    if np.isfinite(r.rsi) and r.rsi < 45: score -= 1
    state = "BULLISH" if score >= 3 else "BEARISH" if score <= -1 else "NEUTRAL"
    return {"state": state, "score": score, "rsi": round(safe_float(r.rsi), 1), "atr": round(safe_float(r.atr), 1)}

def market_regime(df5, vix):
    if len(df5) < 30:
        return "INSUFFICIENT_DATA"
    r = df5.iloc[-1]
    atr_pct = (r.atr / r.close * 100) if r.close else np.nan
    if np.isfinite(vix) and vix >= 22:
        return "HIGH_VOLATILITY"
    if np.isfinite(atr_pct) and atr_pct > 0.45:
        return "HIGH_VOLATILITY"
    if abs(r.ema9 - r.ema21) / r.close * 100 < 0.04:
        return "SIDEWAYS"
    if r.ema9 > r.ema21 > r.ema50:
        return "TRENDING_BULLISH"
    if r.ema9 < r.ema21 < r.ema50:
        return "TRENDING_BEARISH"
    return "MIXED"

def quant_score(df1, df5, df15, chain_stats, regime, vix):
    parts = {}
    t1, t5, t15 = timeframe_state(df1), timeframe_state(df5), timeframe_state(df15)
    parts["trend_1m"] = 10 if t1["state"] == "BULLISH" else -10 if t1["state"] == "BEARISH" else 0
    parts["trend_5m"] = 15 if t5["state"] == "BULLISH" else -15 if t5["state"] == "BEARISH" else 0
    parts["trend_15m"] = 20 if t15["state"] == "BULLISH" else -20 if t15["state"] == "BEARISH" else 0
    pcr = chain_stats.get("pcr", np.nan)
    parts["pcr"] = 10 if np.isfinite(pcr) and pcr > 1.15 else -10 if np.isfinite(pcr) and pcr < 0.85 else 0
    ce_chg, pe_chg = chain_stats.get("call_oi_change", 0), chain_stats.get("put_oi_change", 0)
    parts["oi_change"] = 5 if pe_chg > ce_chg * 1.15 else -5 if ce_chg > pe_chg * 1.15 else 0
    smc = market_structure(df5)
    parts["structure"] = 10 if smc["bos"] == "BULLISH" else -10 if smc["bos"] == "BEARISH" else 0
    atm_iv = chain_stats.get("atm_iv_pct", np.nan)
    parts["iv_penalty"] = -8 if (np.isfinite(atm_iv) and atm_iv > 28.0) else 0
    parts["regime_penalty"] = -10 if regime in ("SIDEWAYS", "HIGH_VOLATILITY", "INSUFFICIENT_DATA") else 0
    raw = sum(parts.values())
    direction = "BULLISH" if raw >= 20 else "BEARISH" if raw <= -20 else "NEUTRAL"
    return max(0, min(100, 50 + raw)), direction, parts, {"1m": t1, "5m": t5, "15m": t15, "smc": smc}

def choose_strategy(regime, score, direction, df1):
    if direction == "NEUTRAL" or regime in ("SIDEWAYS", "HIGH_VOLATILITY", "INSUFFICIENT_DATA"):
        return "WAIT"
    if len(df1) and safe_float(df1.iloc[-1].relative_volume, 0) >= 1.5 and score >= 78:
        return "SCALPING"
    if score >= 75:
        return "INTRADAY"
    return "WAIT"

# ---------------------------- GEMINI MEMORY & VETO ---------------------------- #
def recent_closed_trades(limit=8):
    with db() as con:
        rows = con.execute(
            """SELECT closed_at, idx, strategy, symbol, side, entry, exit, pnl, status, score, reason
               FROM trades WHERE status != 'OPEN' ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]

def gemini_review(key, packet):
    if not GEMINI_AVAILABLE:
        raise RuntimeError("google-genai package not installed.")
    client = genai.Client(api_key=key)
    schema = {
        "type": "OBJECT",
        "properties": {
            "veto_decision": {"type": "STRING", "enum": ["APPROVE", "VETO_WAIT"]},
            "summary": {"type": "STR
