"""
GRK SNIPER V15 — FINAL AUTO-AI TRADING ENGINE (Single-File)
- Angel One SmartAPI (2 paced calls/cycle, verified tokens & FULL schema)
- Pure-Python Black-Scholes Greeks & signed GEX proxy (no scipy needed)
- Autonomous Gemini AI Risk Officer (auto-runs on safe interval, default 5 min)
- Auto-Execution Engine: Default AUTO-PAPER | Optional Guarded LIVE (placeOrder)
- Trailing Stop-Loss, Daily Loss Lock, Max Trades/Day & Clean Mobile UI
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
from SmartApi import SmartConnect

try:
    from google import genai
    from google.genai import types as genai_types
    GENAI_OK = True
except Exception:
    GENAI_OK = False

IST = ZoneInfo("Asia/Kolkata")
MASTER_URL = "[https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json](https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json)"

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

st.set_page_config(page_title="GRK AI Trader V15", page_icon="🤖", layout="wide")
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


# ============================================================
# GENERAL HELPERS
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
# PURE-PYTHON BLACK-SCHOLES GREEKS (No SciPy Needed)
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
    api = SmartConnect(api_key=api_key)
    res = api.generateSession(client_id, mpin, otp)
    if not res or not res.get("status"):
        raise RuntimeError((res or {}).get("message", "Angel One login failed"))
    return api


def place_broker_order(api: SmartConnect, symbol: str, token: str, side: str, qty: int, exchange: str = "NFO") -> str:
    """Places a MARKET INTRADAY order via SmartAPI. Only called when LIVE mode is armed."""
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

    # Call 1: Spot + India VIX together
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
    # Max 50 tokens per batch (1 req/sec limit)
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
    if len(buf) > 120:
        del buf[:-120]

    momentum = "FLAT"
    if len(buf) >= 4:
        diff = buf[-1]["spot"] - buf[-4]["spot"]
        if diff >= (cfg["step"] * 0.25):
            momentum = "UP"
        elif diff <= -(cfg["step"] * 0.25):
            momentum = "DOWN"

    # Deterministic Quant Score (0-100)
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
        reasons.append("Momentum UP")
    elif momentum == "DOWN":
        score -= 10
        reasons.append("Momentum DOWN")
    if np.isfinite(atm_iv) and atm_iv > 30.0:
        reasons.append(f"High IV warning ({atm_iv:.1f}%)")
    score = max(0, min(100, score))

    if score >= 68:
        verdict = "BUY_CE"
    elif score <= 32:
        verdict = "BUY_PE"
    else:
        verdict = "WAIT"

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
        "score": score,
        "verdict": verdict,
        "reasons": reasons,
        "chain": chain_df,
        "quotes": quote_lookup,
        "recent_spots": [round(x["spot"], 2) for x in buf[-8:]],
    }


# ============================================================
# GEMINI AI BRAIN (With Closed-Trade Memory)
# ============================================================
def run_gemini_ai(snap: dict, trade_log: list) -> dict:
    if not GENAI_OK:
        raise RuntimeError("google-genai package missing in requirements.txt.")
    key = get_secret("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing in Streamlit Secrets.")
    model_name = get_secret("GEMINI_MODEL", "gemini-2.5-flash")
    client = genai.Client(api_key=key)

    packet = {
        "time_ist": snap["ts"],
        "index": snap["index"],
        "spot": snap["spot"],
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
        "Is live snapshot aur last_5_trades memory ko dekh kar STRICT JSON do "
        "with keys: decision (BUY_CE / BUY_PE / WAIT), confidence (0-100 integer), "
        "sl_pct (10-30), target_pct (20-60), summary (short Hinglish, max 2 lines), "
        "risk_note (1 line). Sideways, conflicting data, ya high-loss streak par WAIT do. "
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
# SESSION STATE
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
}.items():
    if k not in st.session_state:
        st.session_state[k] = v

today_str = now_ist().strftime("%Y-%m-%d")
if st.session_state.trade_date != today_str:
    st.session_state.daily_pnl = 0.0
    st.session_state.trade_date = today_str


# =================
