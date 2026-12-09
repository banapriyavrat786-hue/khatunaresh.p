"""
GRK SNIPER V8 — Hybrid Quant AI (PAPER TRADING + HISTORICAL BACKTESTER)
Angel One SmartAPI (Rate-Limit Safe + Auto-Retry + Smart Caching) + Clean Hindi/English UI
+ Black-Scholes Greeks + Trailing SL + Gemini Memory & Veto.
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

st.set_page_config(page_title="GRK SNIPER V8", page_icon="🎯", layout="wide")

st.markdown("""
<style>
div[data-testid="stMetric"] {
    background-color: rgba(28, 35, 51, 0.06);
    border: 1px solid rgba(128, 128, 128, 0.22);
    padding: 12px 14px;
    border-radius: 10px;
}
</style>
""", unsafe_allow_html=True)

st.title("🎯 GRK SNIPER V8 — HYBRID QUANT AI")
st.caption("Rate-Limit Safe Angel One Engine • Black-Scholes Greeks • Auto-Trailing SL • Gemini AI Veto")
st.info("🛡️ **PAPER TRADING MODE:** Is app se koi real broker order nahi lagta. Sabhi trades virtual capital par test hote hain.")

# ---------------------------- GENERAL & RATE-LIMIT HELPERS ---------------------------- #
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

def smart_call(fn, *args, retries=4, base_delay=0.55, **kwargs):
    """Angel One rate-limit safe wrapper with pacing and automatic retry."""
    last_err = None
    for attempt in range(retries):
        time.sleep(base_delay + attempt * 0.45)
        try:
            res = fn(*args, **kwargs)
            if not isinstance(res, dict):
                raise RuntimeError("Empty or non-JSON response from Angel One.")
            if res.get("status") is False:
                msg = str(res.get("message", "Angel One API returned status=false"))
                if "rate" in msg.lower() or "access denied" in msg.lower() or "too many" in msg.lower():
                    last_err = RuntimeError(msg)
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(msg)
            return res.get("data")
        except Exception as exc:
            last_err = exc
            err_txt = str(exc).lower()
            if any(k in err_txt for k in ("access rate", "exceeding", "json", "timeout", "connection", "too many")):
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"Angel One API busy after {retries} retries: {last_err}")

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

# ---------------------------- ANGEL ONE DATA (CACHED & SAFE) ---------------------------- #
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
    clean_secret = "".join(str(totp_secret).split()).upper()
    broker = SmartConnect(api_key=api_key)
    otp = pyotp.TOTP(clean_secret).now()
    result = broker.generateSession(client_id, pin, otp)
    if not result or not result.get("status"):
        raise RuntimeError((result or {}).get("message", "Angel One login failed"))
    return broker

def get_ltp(api, exchange, symbol, token):
    data = smart_call(api.ltpData, exchange, symbol, str(token), base_delay=0.45)
    if not data:
        raise RuntimeError(f"No LTP data for {symbol}")
    price = safe_float(data.get("ltp"))
    if not np.isfinite(price) or price <= 0:
        raise RuntimeError(f"Invalid LTP for {symbol}: {data.get('ltp')}")
    return price

@st.cache_data(ttl=45, show_spinner=False)
def get_candles_cached(_api, token, interval, days):
    end = now_ist()
    params = {
        "exchange": "NSE", "symboltoken": str(token), "interval": interval,
        "fromdate": (end - timedelta(days=days)).strftime("%Y-%m-%d %H:%M"),
        "todate": end.strftime("%Y-%m-%d %H:%M"),
    }
    rows = smart_call(_api.getCandleData, params, base_delay=0.65) or []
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
        rows = smart_call(api.getCandleData, params, base_delay=0.70) or []
        if rows:
            all_rows.extend(rows)
        cur_start = cur_end + timedelta(minutes=1)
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
        response = smart_call(api.getMarketData, "FULL", {"NFO": tokens[start:start+50]}, base_delay=0.65)
        if isinstance(response, dict):
            fetched.extend(response.get("fetched", []))
        elif isinstance(response, list):
            fetched.extend(response)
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
            "summary": {"type": "STRING"},
            "memory_lesson": {"type": "STRING"},
            "risks": {"type": "STRING"},
        },
        "required": ["veto_decision", "summary", "memory_lesson", "risks"],
    }
    prompt = (
        "You are an institutional risk officer for an Indian index options paper desk. "
        "Review the live snapshot AND recent closed trade memory. "
        "If recent closed trades show repeated losses in similar regimes or ATM IV is elevated, output VETO_WAIT. "
        "Reply in simple, clear Hinglish so a trader can quickly understand. "
        "Do not invent missing values. Snapshot & Memory: "
        + json.dumps(packet, default=str)
    )
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.15,
        ),
    )
    return json.loads(response.text)

# ---------------------------- PAPER ENGINE + TRAILING SL ---------------------------- #
def close_trade(trade, exit_price, status):
    pnl = (exit_price - trade["entry"]) * trade["qty"]
    with db() as con:
        con.execute(
            "UPDATE trades SET closed_at=?, exit=?, pnl=?, status=? WHERE id=?",
            (now_ist().isoformat(), exit_price, pnl, status, trade["id"]),
        )
    state_set("open_trade", None)

def open_paper_trade(index_name, strategy, symbol, token, side, qty, entry, sl_pct, target_pct, score, reason):
    sl = round(entry * (1 - sl_pct / 100), 2)
    target = round(entry * (1 + target_pct / 100), 2)
    with db() as con:
        cur = con.execute(
            """INSERT INTO trades(opened_at,idx,strategy,symbol,side,qty,entry,sl,target,status,score,reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now_ist().isoformat(), index_name, strategy, symbol, side, qty, entry, sl, target, "OPEN", score, reason),
        )
        trade_id = cur.lastrowid
    trade = {
        "id": trade_id, "index": index_name, "strategy": strategy, "symbol": symbol,
        "token": str(token), "side": side, "qty": int(qty), "entry": float(entry),
        "highest": float(entry), "sl": sl, "target": target, "score": score, "reason": reason,
    }
    state_set("open_trade", trade)
    return trade

def trades_frame():
    with db() as con:
        return pd.read_sql_query("SELECT * FROM trades ORDER BY id DESC LIMIT 500", con)

# ---------------------------- HISTORICAL BACKTESTER ---------------------------- #
def run_historical_backtest(df5, df15, lot_qty, lots, min_score_bt, sl_pct, tgt_pct):
    d15 = df15[["time", "close", "ema9", "ema21", "ema50", "rsi"]].copy()
    d15["htf_bull"] = (d15.ema9 > d15.ema21) & (d15.ema21 > d15.ema50) & (d15.rsi > 55)
    d15["htf_bear"] = (d15.ema9 < d15.ema21) & (d15.ema21 < d15.ema50) & (d15.rsi < 45)
    d15["htf_bull"] = d15["htf_bull"].shift(1).fillna(False)
    d15["htf_bear"] = d15["htf_bear"].shift(1).fillna(False)

    df = pd.merge_asof(
        df5.sort_values("time"),
        d15[["time", "htf_bull", "htf_bear"]].sort_values("time"),
        on="time",
        direction="backward",
    )

    trades = []
    pos = None
    for i in range(30, len(df)):
        r = df.iloc[i]
        ts = r["time"]
        cur_t = ts.time()

        if pos:
            spot_move = (r["close"] - pos["entry"]) if pos["side"] == "BUY_CALL" else (pos["entry"] - r["close"])
            est_opt = max(1.0, pos["opt_entry"] + spot_move * 0.50 - (i - pos["idx"]) * 0.30)
            exit_reason = None
            if est_opt <= pos["opt_sl"]:
                exit_reason = "SL HIT"
            elif est_opt >= pos["opt_tgt"]:
                exit_reason = "TARGET HIT"
            elif cur_t >= dtime(15, 15):
                exit_reason = "EOD EXIT"

            if exit_reason:
                net_pnl = (est_opt - pos["opt_entry"]) * lot_qty - (65 * lots)
                trades.append({
                    "Date": str(ts.date()),
                    "Entry": pos["entry_time"].strftime("%H:%M"),
                    "Exit": ts.strftime("%H:%M"),
                    "Side": pos["side"],
                    "Est Opt Entry": round(pos["opt_entry"], 2),
                    "Est Opt Exit": round(est_opt, 2),
                    "Net P&L (₹)": round(net_pnl, 2),
                    "Status": exit_reason,
                })
                pos = None
            continue

        if not (dtime(9, 30) <= cur_t <= dtime(14, 45)):
            continue

        bull_5m = (r.ema9 > r.ema21 > r.ema50) and (r.rsi > 55)
        bear_5m = (r.ema9 < r.ema21 < r.ema50) and (r.rsi < 45)
        score = 50 + (20 if r.htf_bull else -20 if r.htf_bear else 0) + (25 if bull_5m else -25 if bear_5m else 0)

        if score >= min_score_bt:
            opt_px = max(80.0, round(r["atr"] * 3.5, 2))
            pos = {
                "side": "BUY_CALL", "entry": r["close"], "entry_time": ts, "idx": i,
                "opt_entry": opt_px, "opt_sl": opt_px * (1 - sl_pct / 100), "opt_tgt": opt_px * (1 + tgt_pct / 100),
            }
        elif (100 - score) >= min_score_bt:
            opt_px = max(80.0, round(r["atr"] * 3.5, 2))
            pos = {
                "side": "BUY_PUT", "entry": r["close"], "entry_time": ts, "idx": i,
                "opt_entry": opt_px, "opt_sl": opt_px * (1 - sl_pct / 100), "opt_tgt": opt_px * (1 + tgt_pct / 100),
            }

    return pd.DataFrame(trades)

# ---------------------------- SIDEBAR (CLEAN & ORGANIZED) ---------------------------- #
init_db()
for key, default in {"api": None, "connected": False, "ai_review": None}.items():
    if key not in st.session_state:
        st.session_state[key] = default

with st.sidebar:
    st.header("1️⃣ Broker Login")
    mpin = st.text_input("Angel One PIN / MPIN", type="password", placeholder="4-digit PIN daalein")
    c_btn1, c_btn2 = st.columns(2)
    if c_btn1.button("🔌 Connect", type="primary", use_container_width=True):
        creds = [get_secret("ANGEL_CLIENT_ID"), get_secret("ANGEL_API_KEY"), get_secret("ANGEL_TOTP_SECRET"), mpin]
        if not all(creds):
            st.error("Secrets mein Client ID, API Key, TOTP Secret save karein aur PIN daalein.")
        else:
            try:
                st.session_state.api = connect_angel(*creds)
                st.session_state.connected = True
                st.success("Connected!")
            except Exception as e:
                st.session_state.connected = False
                st.error(f"Login failed: {e}")

    if c_btn2.button("🔄 Refresh Data", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

    st.divider()
    st.header("2️⃣ Index & Risk Settings")
    index_name = st.selectbox("Index Chunein", list(INDEX.keys()))
    cfg = INDEX[index_name]
    lot_size = st.number_input("Lot Size (Qty)", min_value=1, value=int(cfg["default_lot"]), step=1)
    capital = st.number_input("Virtual Capital (₹)", min_value=1000, value=100000, step=5000)
    risk_pct = st.slider("Ek Trade Ka Risk (%)", 0.1, 2.0, 0.5, 0.1)
    daily_loss_pct = st.slider("Daily Max Loss Stop (%)", 0.5, 5.0, 2.0, 0.5)
    min_score = st.slider("Minimum Quant Score", 60, 95, 78)

    with st.expander("⚙️ Advanced Options & Backup"):
        wings = st.slider("Option Chain Strikes (Each Side)", 3, 10, 6)
        auto_trail = st.toggle("Auto Trailing SL Active", value=True)
        refresh = st.toggle("Auto Refresh (30s)", value=False)
        if os.path.exists(DB_PATH):
            with open(DB_PATH, "rb") as dbf:
                st.download_button("💾 Download Trade Backup", dbf, file_name="grk_sniper_backup.sqlite3", use_container_width=True)

if not st.session_state.connected or st.session_state.api is None:
    st.warning("👈 Sidebar (left side `>>` icon) kholkar apna 4-digit **Angel One MPIN** daalein aur **Connect** dabayein.")
    st.stop()

api = st.session_state.api
tab_live, tab_bt = st.tabs(["📡 Live Signal & Paper Desk", "🧪 Historical Backtester"])

# ===================================================================== #
# TAB 1: LIVE QUANT & AI PAPER DESK
# ===================================================================== #
with tab_live:
    try:
        with st.spinner("Angel One se safe speed par live data load ho raha hai (5-8 sec)..."):
            master = load_scrip_master()
            spot = get_ltp(api, "NSE", cfg["symbol"], cfg["token"])
            vix = get_ltp(api, "NSE", "INDIA VIX", VIX_TOKEN)
            df1 = get_candles_cached(api, cfg["token"], "ONE_MINUTE", 2)
            df5 = get_candles_cached(api, cfg["token"], "FIVE_MINUTE", 4)
            df15 = get_candles_cached(api, cfg["token"], "FIFTEEN_MINUTE", 8)
            if min(len(df1), len(df5), len(df15)) < 30:
                raise RuntimeError("Kam se kam 30 completed candles chahiye (market hours mein try karein).")
            chain, atm, expiry = build_option_chain(api, master, index_name, spot, cfg["step"], wings)
            chain_stats = summarize_chain(chain, atm)
            regime = market_regime(df5, vix)
            score, direction, score_parts, states = quant_score(df1, df5, df15, chain_stats, regime, vix)
            strategy = choose_strategy(regime, score, direction, df1)
            data_age = max(0.0, (now_ist() - pd.Timestamp(df1.iloc[-1]["time"]).to_pydatetime().replace(tzinfo=IST)).total_seconds())
            feed_ok = data_age <= 180 and spot > 0 and len(chain) > 0
    except Exception as e:
        st.error(f"⚠️ Data Load Ruk Gaya: {e}")
        if st.button("🔁 Dobara Try Karein (Retry)"):
            st.rerun()
        st.stop()

    # Top Summary Cards
    a, b, c, d, e = st.columns(5)
    a.metric(f"{index_name} Spot", f"₹{spot:,.2f}", f"ATM: {atm}")
    b.metric("India VIX", f"{vix:.2f}", f"ATM IV: {chain_stats.get('atm_iv_pct', 0):.1f}%")
    c.metric("PCR Ratio", f"{chain_stats['pcr']:.2f}" if np.isfinite(chain_stats["pcr"]) else "N/A", f"Expiry: {expiry}")
    d.metric("Market Trend", direction, regime)
    e.metric("Quant Score", f"{score} / 100", strategy)

    # Clear Action Signal Box
    reasons = []
    if not feed_ok: reasons.append("Purana Data (Market Band / Delay)")
    if strategy == "WAIT": reasons.append("Abhi Strong Setup Nahi Hai")
    if score < min_score: reasons.append(f"Score {score} < {min_score} Threshold")
    if regime in ("SIDEWAYS", "HIGH_VOLATILITY", "INSUFFICIENT_DATA"): reasons.append(f"Market {regime} Hai")
    if direction == "NEUTRAL": reasons.append("Clear Direction Nahi Hai")

    today = now_ist().date().isoformat()
    with db() as con:
        daily = con.execute("SELECT COALESCE(SUM(pnl),0) AS pnl FROM trades WHERE status!='OPEN' AND substr(closed_at,1,10)=?", (today,)).fetchone()
    daily_pnl = safe_float(daily["pnl"], 0)
    if daily_pnl <= -(capital * daily_loss_pct / 100):
        reasons.append("Aaj Ki Daily Loss Limit Poori Ho Gayi")

    open_trade = state_get("open_trade")
    if open_trade:
        reasons.append("Ek Paper Trade Pehle Se Chal Raha Hai")

    # Gemini Risk Officer
    gemini_key = get_secret("GEMINI_API_KEY")
    if gemini_key and GEMINI_AVAILABLE:
        if st.button("🧠 Gemini AI Se Market & Memory Check Karwayein"):
            packet = {
                "timestamp": now_ist().isoformat(), "index": index_name, "spot": spot, "vix": vix,
                "regime": regime, "direction": direction, "strategy": strategy, "score": score,
                "option_chain": chain_stats, "recent_closed_trades": recent_closed_trades(8),
            }
            try:
                with st.spinner("Gemini AI live chart aur purane trades check kar raha hai..."):
                    st.session_state.ai_review = gemini_review(gemini_key, packet)
            except Exception as ex:
                st.error(f"Gemini error: {ex}")

    if st.session_state.ai_review:
        rev = st.session_state.ai_review
        st.info(f"🤖 **Gemini AI ({rev['veto_decision']}):** {rev['summary']} | 📚 **Purane Trades Ka Sabak:** {rev['memory_lesson']}")
        if rev["veto_decision"] == "VETO_WAIT":
            reasons.append("Gemini AI Ne Veto (WAIT) Diya Hai")

    decision = "WAIT (NO TRADE)" if reasons else ("BUY CALL (CE)" if direction == "BULLISH" else "BUY PUT (PE)")
    st.subheader(f"🚦 Final Signal: {decision}")
    if reasons:
        st.warning("Abhi Trade Kyon Nahi Lena Hai: " + " • ".join(reasons))
    else:
        st.success(f"✅ Sabhi Conditions Pass! Strategy: {strategy} | Direction: {direction} | Score: {score}/100")

    # Paper Execution Button
    if not reasons and not open_trade:
        option_type = "CE" if direction == "BULLISH" else "PE"
        candidates = chain[(chain.option_type == option_type) & (chain.strike_num == atm) & (chain.ltp > 0)]
        if not candidates.empty:
            selected = candidates.iloc[0]
            entry = safe_float(selected.ltp)
            sl_pct, target_pct = 20.0, 45.0
            max_qty = int((capital * risk_pct / 100) / (entry * sl_pct / 100))
            qty = (min(int(lot_size), max_qty) // int(lot_size)) * int(lot_size)
            if qty >= lot_size:
                st.write(f"🎯 **Selected Option:** `{selected.symbol}` | Premium: **₹{entry:.2f}** | Delta: `{selected.delta}` | IV: `{selected.iv_pct}%` | Qty: **{qty}**")
                if st.button("🚀 Confirm PAPER Trade", type="primary"):
                    open_paper_trade(index_name, strategy, selected.symbol, selected.token, decision, qty, entry, sl_pct, target_pct, score, f"Score {score}; {regime}")
                    st.rerun()
            else:
                st.warning("Risk budget ke hisab se 1 lot ke liye premium zyada hai.")

    # Open Position Monitor
    open_trade = state_get("open_trade")
    if open_trade:
        st.subheader("📌 Active Paper Position (Auto-Trailing SL On)")
        try:
            live_opt = get_ltp(api, "NFO", open_trade["symbol"], open_trade["token"])
        except Exception as ex:
            live_opt = np.nan
            st.error(f"Option price fetch error: {ex}")

        if np.isfinite(live_opt):
            entry_px = open_trade["entry"]
            highest_px = max(open_trade.get("highest", entry_px), live_opt)
            cur_sl = open_trade["sl"]

            if auto_trail and highest_px > entry_px:
                gain_pct = (highest_px - entry_px) / entry_px * 100
                if gain_pct >= 35.0:
                    cur_sl = max(cur_sl, round(highest_px * 0.88, 2))
                elif gain_pct >= 20.0:
                    cur_sl = max(cur_sl, entry_px)

            if highest_px != open_trade.get("highest") or cur_sl != open_trade["sl"]:
                open_trade["highest"] = highest_px
                open_trade["sl"] = cur_sl
                state_set("open_trade", open_trade)

            pnl = (live_opt - entry_px) * open_trade["qty"]
            p1, p2, p3, p4 = st.columns(4)
            p1.metric(open_trade["symbol"], f"₹{live_opt:.2f}", f"Entry: ₹{entry_px:.2f}")
            p2.metric("Live Profit / Loss", f"₹{pnl:+,.2f}", f"Peak: ₹{highest_px:.2f}")
            p3.metric("Trailing Stop-Loss", f"₹{cur_sl:.2f}")
            p4.metric("Target", f"₹{open_trade['target']:.2f}")

            if live_opt <= cur_sl:
                close_trade(open_trade, live_opt, "PAPER_TRAILING_SL")
                st.rerun()
            elif live_opt >= open_trade["target"]:
                close_trade(open_trade, live_opt, "PAPER_TARGET")
                st.rerun()
            elif st.button("❌ Position Manually Close Karein"):
                close_trade(open_trade, live_opt, "PAPER_MANUAL_EXIT")
                st.rerun()

    # Organized Sub-tabs for Charts, Option Chain & Trade History
    sub_chart, sub_chain, sub_ledger = st.tabs(["📈 Chart & Timeframes", "⛓️ Option Chain & Greeks", "📒 Paper Trade History"])

    with sub_chart:
        tf1, tf2, tf3, tf4 = st.columns(4)
        tf1.metric("1-Min Trend", states["1m"]["state"], f"RSI: {states['1m'].get('rsi', '-')}")
        tf2.metric("5-Min Trend", states["5m"]["state"], f"RSI: {states['5m'].get('rsi', '-')}")
        tf3.metric("15-Min Trend", states["15m"]["state"], f"RSI: {states['15m'].get('rsi', '-')}")
        tf4.metric("Structure (BOS)", states["smc"]["bos"], states["smc"]["bias"])
        st.line_chart(df5.tail(90).set_index("time")[["close", "ema9", "ema21", "ema50"]])

    with sub_chain:
        st.caption(f"Call Wall (Resistance): **{chain_stats['call_wall']}** | Put Wall (Support): **{chain_stats['put_wall']}** | ATM Straddle: **₹{chain_stats['straddle']:.1f}**")
        view_cols = ["symbol", "strike_num", "option_type", "ltp", "iv_pct", "delta", "theta_day", "openInterest", "oi_change"]
        clean_chain = chain[view_cols].sort_values(["strike_num", "option_type"]).rename(columns={
            "symbol": "Contract", "strike_num": "Strike", "option_type": "Type",
            "ltp": "LTP (₹)", "iv_pct": "IV %", "delta": "Delta",
            "theta_day": "Theta/Day", "openInterest": "Total OI", "oi_change": "OI Change"
        })
        st.dataframe(clean_chain, use_container_width=True, hide_index=True, height=420)

    with sub_ledger:
        ledger = trades_frame()
        if ledger.empty:
            st.info("Abhi tak koi paper trade record nahi hua hai.")
        else:
            st.dataframe(ledger, use_container_width=True, hide_index=True)

# ===================================================================== #
# TAB 2: HISTORICAL BACKTESTER
# ===================================================================== #
with tab_bt:
    st.subheader("🧪 Purane Data Par Strategy Test Karein")
    b1, b2, b3 = st.columns(3)
    bt_days = b1.slider("Kitne Dinon Ka Data", 15, 120, 45, step=15)
    bt_sl = b2.slider("Option Stop-Loss (%)", 10, 35, 20)
    bt_tgt = b3.slider("Option Target (%)", 20, 80, 45)

    if st.button("🚀 Backtest Chalayein", type="primary"):
        try:
            with st.spinner(f"Pichhle {bt_days} dinon ka data safe speed par fetch ho raha hai..."):
                h5 = fetch_historical_chunked(api, cfg["token"], "FIVE_MINUTE", bt_days)
                h15 = fetch_historical_chunked(api, cfg["token"], "FIFTEEN_MINUTE", bt_days + 5)
            bt_df = run_historical_backtest(h5, h15, int(lot_size), 1, min_score, bt_sl, bt_tgt)
            if bt_df.empty:
                st.warning("Is Minimum Quant Score par koi trade trigger nahi hua.")
            else:
                bt_df["Cum P&L (₹)"] = bt_df["Net P&L (₹)"].cumsum()
                wins = (bt_df["Net P&L (₹)"] > 0).sum()
                k1, k2, k3 = st.columns(3)
                k1.metric("Net P&L (Charges Ke Baad)", f"₹{bt_df['Net P&L (₹)'].sum():+,.2f}")
                k2.metric("Total Trades", len(bt_df))
                k3.metric("Win Rate", f"{wins / len(bt_df) * 100:.1f}%")
                st.line_chart(bt_df.set_index(bt_df.index + 1)["Cum P&L (₹)"])
                st.dataframe(bt_df, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(f"Backtest error: {e}")

if refresh and AUTOREFRESH_AVAILABLE:
    st_autorefresh(interval=30_000, key="grk_v8_refresh")
