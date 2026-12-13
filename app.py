from __future__ import annotations

import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyotp
import streamlit as st
from dotenv import load_dotenv
from SmartApi import SmartConnect

try:
    from streamlit_autorefresh import st_autorefresh
except Exception:
    st_autorefresh = None

from core.config import INDICES
from core.data import AngelData, find_option_contracts, load_master, normalize_option_quotes
from core.indicators import drop_forming_candle, enrich_candles
from core.options import apply_greeks, option_metrics
from core.paper import choose_contract, make_paper_trade, monitor_position
from core.store import Store
from core.strategy import build_signal

load_dotenv()
IST = ZoneInfo("Asia/Kolkata")

st.set_page_config(page_title="GRK SNIPER V10", page_icon="🎯", layout="wide")
st.markdown("""
<style>
[data-testid="stMetric"] { background: rgba(90, 100, 120, .07); border: 1px solid rgba(120, 130, 150, .2); padding: 10px 12px; border-radius: 10px; }
.block-container { padding-top: 1.1rem; }
</style>
""", unsafe_allow_html=True)

st.title("🎯 GRK SNIPER V10 | Quant + Options + Paper Desk")
st.caption("Data → Quant → Risk → Paper execution. No live broker orders are present in this project.")
st.warning("PAPER-ONLY BUILD: the application does not call Angel One placeOrder/modifyOrder/cancelOrder. All positions are virtual.")


def secret(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name, os.getenv(name, default))
        return str(value or default).strip()
    except Exception:
        return str(os.getenv(name, default) or default).strip()


def connect_angel(client_id: str, api_key: str, totp_secret: str, pin: str):
    if not all((client_id, api_key, totp_secret, pin)):
        raise ValueError("Client ID, API Key, TOTP Secret aur MPIN chaaron required hain.")
    broker = SmartConnect(api_key=api_key)
    otp = pyotp.TOTP("".join(totp_secret.split()).upper()).now()
    result = broker.generateSession(client_id, pin, otp)
    if not result or not result.get("status"):
        raise RuntimeError((result or {}).get("message", "Angel One login failed"))
    return broker


def cached_candles(data: AngelData, cfg, interval: str, days: int, ttl: int) -> pd.DataFrame:
    cache = st.session_state.setdefault("candle_cache", {})
    key = f"{cfg.key}:{interval}"
    now = time.monotonic()
    existing = cache.get(key)
    if existing and now - existing["at"] < ttl:
        return existing["frame"].copy()
    raw = data.candles(cfg.exchange, cfg.token, interval, days)
    enriched = enrich_candles(raw)
    cache[key] = {"at": now, "frame": enriched.copy()}
    return enriched


def market_quote_row(data: AngelData, exchange_segment: str, token: str) -> dict | None:
    raw = data.quotes(exchange_segment, [token])
    if raw.empty:
        return None
    row = raw.iloc[0].to_dict()
    ltp = _float(row.get("ltp"))
    depth = row.get("depth")
    bid = ask = np.nan
    if isinstance(depth, dict):
        try:
            buy = depth.get("buy") or []
            sell = depth.get("sell") or []
            if buy:
                bid = _float(buy[0].get("price"))
            if sell:
                ask = _float(sell[0].get("price"))
        except Exception:
            pass
    return {"ltp": ltp, "bid": bid, "ask": ask}


def _float(value, default=np.nan):
    try:
        result = float(value)
        return result if np.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def add_observed_oi_changes(store: Store, index_key: str, chain: pd.DataFrame) -> pd.DataFrame:
    if chain is None or chain.empty:
        return pd.DataFrame() if chain is None else chain
    out = chain.copy()
    tokens = out.token.astype(str).tolist()
    prior = store.prior_option_snapshots(index_key, tokens, min_age_seconds=120)
    oi_delta, vol_delta = [], []
    for _, row in out.iterrows():
        old = prior.get(str(row.token))
        if old is None:
            oi_delta.append(np.nan)
            vol_delta.append(np.nan)
        else:
            oi_delta.append(_float(row.get("openInterest")) - _float(old.get("oi")))
            vol_delta.append(_float(row.get("volume")) - _float(old.get("volume")))
    out["oi_change_since_observation"] = oi_delta
    out["volume_change_since_observation"] = vol_delta
    store.save_option_snapshots(index_key, out)
    return out


def run_gemini_review(packet: dict) -> dict:
    """AI is a second-opinion risk veto only; it cannot open or direct trades."""
    api_key = secret("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    try:
        from google import genai
    except Exception as exc:
        raise RuntimeError("google-genai package is not installed. Add it from requirements.txt.") from exc
    model = secret("GEMINI_MODEL", "gemini-2.5-flash")
    client = genai.Client(api_key=api_key)
    prompt = (
        "You are a cautious risk reviewer, not a signal generator. Review this market snapshot. "
        "Return concise JSON only with keys veto (true/false), summary, risks. "
        "Veto if data is contradictory, volatility is extreme, or evidence is insufficient. "
        "Never recommend a trade direction. Snapshot: " + json.dumps(packet, default=str)
    )
    response = client.models.generate_content(model=model, contents=prompt)
    raw = str(getattr(response, "text", "") or "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError(f"AI response was not valid JSON: {raw[:300]}")
    result = json.loads(raw[start:end + 1])
    return {"veto": bool(result.get("veto", True)), "summary": str(result.get("summary", "No summary")),
            "risks": result.get("risks", [])}


# Optional simple app gate. For a multi-user commercial app, replace this with proper user auth/RBAC.
app_password = secret("GRK_APP_PASSWORD")
if app_password and not st.session_state.get("app_authenticated", False):
    st.subheader("App access")
    entered = st.text_input("GRK app password", type="password")
    if st.button("Unlock", type="primary"):
        if entered == app_password:
            st.session_state.app_authenticated = True
            st.rerun()
        else:
            st.error("Incorrect password.")
    st.stop()

for key, default in {
    "angel_api": None, "angel_data": None, "connected": False,
    "greek_cache": {}, "last_gemini_review": None,
}.items():
    if key not in st.session_state:
        st.session_state[key] = default

try:
    store = Store(url=secret("DATABASE_URL") or None)
except Exception as exc:
    st.error(f"Database initialization failed: {exc}")
    st.info("Local SQLite is used when DATABASE_URL is blank. For persistent cloud history, configure a managed PostgreSQL DATABASE_URL.")
    st.stop()

with st.sidebar:
    st.header("1. Angel One connection")
    client_id = st.text_input("Client ID", value=secret("ANGEL_CLIENT_ID"))
    api_key = st.text_input("API Key", value=secret("ANGEL_API_KEY"), type="password")
    totp_secret = st.text_input("TOTP Secret", value=secret("ANGEL_TOTP_SECRET"), type="password")
    mpin = st.text_input("MPIN", type="password")
    c1, c2 = st.columns(2)
    if c1.button("Connect", type="primary", use_container_width=True):
        try:
            api = connect_angel(client_id, api_key, totp_secret, mpin)
            st.session_state.angel_api = api
            st.session_state.angel_data = AngelData(api, min_interval=0.35, retries=2)
            st.session_state.connected = True
            st.session_state.candle_cache = {}
            st.success("Angel One connected for market data.")
        except Exception as exc:
            st.session_state.connected = False
            st.error(f"Login failed: {exc}")
    if c2.button("Disconnect", use_container_width=True):
        st.session_state.angel_api = None
        st.session_state.angel_data = None
        st.session_state.connected = False
        st.rerun()

    st.divider()
    st.header("2. Market & data")
    index_key = st.selectbox("Index", list(INDICES.keys()), format_func=lambda x: INDICES[x].display)
    full_expiry = st.toggle("Full selected-expiry chain", value=True,
                            help="All currently listed strikes in the nearest expiry. API quotes are requested in batches of 50.")
    wings = st.slider("Strikes either side of ATM (when full chain off)", 3, 25, 10, disabled=full_expiry)
    refresh_sec = st.slider("Auto refresh seconds", 15, 120, 30)
    auto_refresh = st.toggle("Auto refresh dashboard", value=False)

    st.divider()
    st.header("3. Paper risk controls")
    virtual_capital = st.number_input("Virtual capital (₹)", min_value=10000, max_value=100000000, value=500000, step=25000)
    risk_pct = st.slider("Risk budget per trade (%)", 0.1, 2.0, 0.5, 0.1)
    daily_loss_pct = st.slider("Daily max loss stop (%)", 0.5, 5.0, 2.0, 0.5)
    stop_pct = st.slider("Initial option SL (%)", 10, 50, 25, 1)
    target_pct = st.slider("Option target (%)", 15, 100, 40, 5)
    trail_activation = st.slider("Trailing activates after profit (%)", 5, 50, 20, 1)
    trail_gap = st.slider("Trailing gap from high (%)", 5, 25, 12, 1)
    max_lots = st.number_input("Maximum lots per trade", 1, 20, 1)
    fee_per_order = st.number_input("Estimated charges per side (₹)", 0.0, 250.0, 20.0, 5.0)
    max_spread = st.slider("Maximum allowed spread (%)", 0.5, 15.0, 4.0, 0.5)
    min_score = st.slider("Minimum quant score", 55, 95, 75)
    auto_entry = st.toggle("Auto PAPER entry (strict filters)", value=False)
    st.caption("Auto-entry is OFF by default. No broker order can be placed by this build.")

if not st.session_state.connected or st.session_state.angel_data is None:
    st.info("Sidebar mein Angel One API credentials + MPIN daalkar Connect karein. Keys ko public GitHub repository mein kabhi upload na karein.")
    st.stop()

cfg = INDICES[index_key]
data: AngelData = st.session_state.angel_data

if auto_refresh and st_autorefresh is not None:
    st_autorefresh(interval=refresh_sec * 1000, key="grk_refresh")

refresh_now = st.button("🔄 Refresh market snapshot", type="primary")
if refresh_now:
    st.session_state.candle_cache = {}
    st.session_state.greek_cache = {}

try:
    with st.spinner("Angel One se market data safely fetch ho raha hai..."):
        spot = data.ltp(cfg.exchange, cfg.symbol, cfg.token)
        vix = data.try_ltp("NSE", cfg.vix_symbol, cfg.vix_token)
        # Candles are cached at interval-appropriate TTLs to avoid repeated API calls.
        candle_days = {"ONE_MINUTE": 3, "FIVE_MINUTE": 8, "FIFTEEN_MINUTE": 20}
        candle_ttls = {"ONE_MINUTE": 35, "FIVE_MINUTE": 45, "FIFTEEN_MINUTE": 90}
        candles = {
            interval: cached_candles(data, cfg, interval, candle_days[interval], candle_ttls[interval])
            for interval in ("ONE_MINUTE", "FIVE_MINUTE", "FIFTEEN_MINUTE")
        }
        master = load_master(force=refresh_now)
        contracts, expiry, atm = find_option_contracts(
            master, cfg.key, cfg.option_exchange, spot, cfg.strike_step,
            full_expiry=full_expiry, wings=wings,
        )
        tokens = contracts.token.astype(str).tolist()
        # A bounded request count protects the account from accidental huge master files.
        if len(tokens) > 600:
            raise RuntimeError(f"Selected expiry has {len(tokens)} option tokens. Refusing >600 tokens in one refresh; turn off full chain and narrow wings.")
        raw_quotes = data.quotes(cfg.option_exchange, tokens)
        chain = normalize_option_quotes(contracts, raw_quotes)
        if chain.empty or not pd.to_numeric(chain["ltp"], errors="coerce").notna().any():
            raise RuntimeError("Angel One returned no valid option LTP quotes for the selected expiry. No trade is permitted.")

        # The official Greeks endpoint is NSE-only. Cache it for five minutes; SENSEX uses labelled model estimates.
        greeks = pd.DataFrame()
        if cfg.option_exchange == "NFO":
            cache = st.session_state.greek_cache.get(f"{index_key}:{expiry}")
            if cache and time.monotonic() - cache["at"] < 300:
                greeks = cache["frame"]
            else:
                try:
                    greeks = data.option_greeks(cfg.underlying_name, expiry)
                    st.session_state.greek_cache[f"{index_key}:{expiry}"] = {"at": time.monotonic(), "frame": greeks}
                except Exception as exc:
                    st.caption(f"Angel One Greeks endpoint unavailable on this refresh: {exc}. Using labelled model estimates where possible.")
        chain = apply_greeks(chain, spot, expiry, greeks)
        chain = add_observed_oi_changes(store, index_key, chain)
        metrics = option_metrics(chain, spot)

        # Fetch a front-month future only as an optional context datapoint.
        futures = master[
            (master.exch_seg.astype(str).str.upper() == cfg.option_exchange) &
            (master.name.astype(str).str.upper() == cfg.key) &
            (master.instrumenttype.astype(str).str.upper() == "FUTIDX")
        ].copy()
        future_ltp = None
        if not futures.empty:
            futures["expiry_dt"] = pd.to_datetime(futures.expiry, format="%d%b%Y", errors="coerce")
            valid = futures[futures.expiry_dt >= pd.Timestamp.now().normalize()].sort_values("expiry_dt")
            if not valid.empty:
                front = valid.iloc[0]
                future_ltp = data.try_ltp(cfg.option_exchange, str(front.symbol), str(front.token))

except Exception as exc:
    st.error(f"Market data update failed: {exc}")
    st.warning("Incomplete/stale market data = NO TRADE. Check API session, index token, market hours, contract master and Angel One permissions.")
    st.stop()

# Completed candle frames for decision only; raw/enriched data remains visible in the UI.
completed = {
    "ONE_MINUTE": drop_forming_candle(candles["ONE_MINUTE"], 1),
    "FIVE_MINUTE": drop_forming_candle(candles["FIVE_MINUTE"], 5),
    "FIFTEEN_MINUTE": drop_forming_candle(candles["FIFTEEN_MINUTE"], 15),
}
signal = build_signal(completed, metrics, spot, vix, min_score=min_score)

# Data freshness veto: never create new paper positions from a stale candle feed.
data_age = None
if not candles["FIVE_MINUTE"].empty:
    latest = pd.to_datetime(candles["FIVE_MINUTE"].iloc[-1]["time"], errors="coerce")
    if pd.notna(latest):
        now_ts = pd.Timestamp.now(tz=IST)
        latest = latest.tz_localize(IST) if latest.tzinfo is None else latest.tz_convert(IST)
        data_age = max(0.0, (now_ts - (latest + pd.Timedelta(minutes=5))).total_seconds())
if data_age is None or data_age > 900:
    signal["decision"] = "WAIT"
    signal["warnings"].append("5m candle data is stale (>15 minutes) or timestamp missing; entry blocked.")

# Monitor existing paper position using a conservative bid-side mark if depth exists.
open_trade = store.get_open_trade(index_key)
monitor_status = "No open position"
if open_trade:
    try:
        quote = market_quote_row(data, open_trade["exchange_segment"], open_trade["token"])
        monitor_status = monitor_position(store, open_trade, quote, trail_activation, trail_gap, fee_per_order)
        open_trade = store.get_open_trade(index_key)
    except Exception as exc:
        monitor_status = f"Monitor error: {exc}"

# Daily loss guard and optional AI risk veto.
daily_pnl = store.daily_realized_pnl(index_key)
daily_loss_limit = float(virtual_capital) * float(daily_loss_pct) / 100.0
risk_locked = daily_pnl <= -daily_loss_limit
if risk_locked:
    signal["decision"] = "WAIT"
    signal["warnings"].append(f"Daily loss limit reached: ₹{daily_pnl:,.0f}; new entries locked.")

# If selected, Gemini is allowed to veto only. It cannot choose CE/PE or place trades.
with st.expander("Optional AI risk officer (second opinion only)"):
    if st.button("Run Gemini risk review"):
        packet = {
            "index": index_key, "spot": spot, "vix": vix, "signal": signal,
            "option_metrics": {k: v for k, v in metrics.items() if k != "strike_table"},
            "warnings": signal["warnings"], "timestamp_ist": datetime.now(IST).isoformat(),
        }
        try:
            review = run_gemini_review(packet)
            st.session_state.last_gemini_review = {**review, "at": datetime.now(IST).isoformat()}
        except Exception as exc:
            st.error(f"Gemini review failed: {exc}")
    review = st.session_state.last_gemini_review
    if review:
        st.write(f"**AI review ({review['at']}):** {review['summary']}")
        if review.get("risks"):
            st.write("Risks:", review["risks"])
        if review.get("veto"):
            st.warning("Gemini has vetoed this snapshot. New paper entries are blocked until a fresh review clears risk.")

review = st.session_state.last_gemini_review
review_fresh = False
if review:
    try:
        review_fresh = (datetime.now(IST) - datetime.fromisoformat(review["at"])).total_seconds() <= 180
    except Exception:
        review_fresh = False
if review_fresh and review.get("veto"):
    signal["decision"] = "WAIT"
    signal["warnings"].append("Gemini risk veto active (review age ≤3 minutes).")

# Decision summary
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric(f"{cfg.display} Spot", f"{spot:,.2f}")
c2.metric("ATM strike", f"{atm:,.0f}")
c3.metric("India VIX", "—" if vix is None else f"{vix:.2f}")
c4.metric("Quant score", f"{signal['score']}/100")
c5.metric("Decision", signal["decision"])

c6, c7, c8, c9 = st.columns(4)
c6.metric("OI PCR", "N/A" if not np.isfinite(metrics["pcr_oi"]) else f"{metrics['pcr_oi']:.2f}")
c7.metric("Volume PCR", "N/A" if not np.isfinite(metrics["pcr_volume"]) else f"{metrics['pcr_volume']:.2f}")
c8.metric("Call wall", "—" if metrics["call_wall"] is None else f"{metrics['call_wall']:,.0f}")
c9.metric("Put wall", "—" if metrics["put_wall"] is None else f"{metrics['put_wall']:,.0f}")
c10, c11, c12 = st.columns(3)
c10.metric("Observed Call OI Δ", "—" if not np.isfinite(metrics["call_oi_change"]) else f"{metrics['call_oi_change']:+,.0f}")
c11.metric("Observed Put OI Δ", "—" if not np.isfinite(metrics["put_oi_change"]) else f"{metrics['put_oi_change']:+,.0f}")
c12.metric("ATM Straddle", "—" if not np.isfinite(metrics["straddle_premium"]) else f"₹{metrics['straddle_premium']:.2f}")
st.caption(f"Nearest expiry: {expiry} | Front future: {'—' if future_ltp is None else f'{future_ltp:,.2f}'} | 5m data age: {'N/A' if data_age is None else f'{data_age:.0f}s'} | Time: {datetime.now(IST).strftime('%d-%b-%Y %H:%M:%S IST')}")

if signal["reasons"]:
    st.success("Quant evidence: " + " · ".join(signal["reasons"]))
if signal["warnings"]:
    st.warning("Risk / data warnings: " + " · ".join(signal["warnings"]))

# Paper entry gates
contract, fill_description = choose_contract(chain, signal["decision"], atm, max_spread)
entry_blockers = []
if signal["decision"] == "WAIT": entry_blockers.append("Quant decision is WAIT")
if signal["score"] < min_score: entry_blockers.append("Score below threshold")
if open_trade: entry_blockers.append("An open paper position already exists for this index")
if risk_locked: entry_blockers.append("Daily loss lock is active")
if contract is None: entry_blockers.append(fill_description)
if signal["warnings"]: entry_blockers.append("Data/market warnings must be reviewed")

entry_plan = None
if contract is not None and not open_trade and not risk_locked and signal["decision"] != "WAIT" and signal["score"] >= min_score and not signal["warnings"]:
    try:
        entry_plan = make_paper_trade(
            index_key, cfg.option_exchange, contract, signal["decision"], signal["score"],
            "; ".join(signal["reasons"]), virtual_capital, risk_pct, stop_pct, target_pct,
            int(max_lots), fee_per_order, fill_description,
        )
    except Exception as exc:
        entry_blockers.append(str(exc))

with st.container(border=True):
    st.subheader("Paper desk")
    if entry_plan:
        a, b, c, d = st.columns(4)
        a.metric("Contract", entry_plan["symbol"])
        b.metric("Entry assumption", f"₹{entry_plan['entry']:.2f}")
        c.metric("Qty", f"{entry_plan['qty']} ({entry_plan['lots']} lot)")
        d.metric("SL / Target", f"₹{entry_plan['sl']:.2f} / ₹{entry_plan['target']:.2f}")
        st.caption(f"Fill model: {entry_plan['fill_mode']} | Stop-risk budget: ₹{(entry_plan['entry']-entry_plan['sl'])*entry_plan['qty']:,.0f} | No live order sent.")
        if st.button("✅ Open PAPER trade now", type="primary"):
            try:
                new_id = store.open_trade(entry_plan)
                entry_plan["id"] = new_id
                st.success(f"Virtual position opened in ledger (ID {new_id}).")
                st.rerun()
            except Exception as exc:
                st.error(f"Paper entry blocked: {exc}")
        if auto_entry:
            try:
                new_id = store.open_trade(entry_plan)
                st.success(f"Auto PAPER entry recorded (ID {new_id}).")
                st.rerun()
            except Exception as exc:
                st.error(f"Auto paper entry blocked: {exc}")
    else:
        st.info("New paper position is not eligible on this snapshot.")
        if entry_blockers:
            st.write("Entry gates: " + " · ".join(dict.fromkeys(entry_blockers)))

    open_trade = store.get_open_trade(index_key)
    if open_trade:
        st.markdown("**OPEN VIRTUAL POSITION**")
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Contract", open_trade["symbol"])
        m2.metric("Entry", f"₹{float(open_trade['entry']):.2f}")
        m3.metric("Live mark", "—" if open_trade.get("current_ltp") is None else f"₹{float(open_trade['current_ltp']):.2f}")
        m4.metric("Virtual P&L", f"₹{float(open_trade.get('current_pnl') or 0):+,.0f}")
        m5.metric("Trail SL", f"₹{float(open_trade['trail_sl']):.2f}")
        st.caption(f"Qty {open_trade['qty']} | Initial SL ₹{float(open_trade['sl']):.2f} | Target ₹{float(open_trade['target']):.2f} | Monitor: {monitor_status}")
        if st.button("Close virtual position at current quote"):
            quote = market_quote_row(data, open_trade["exchange_segment"], open_trade["token"])
            exit_px = _float(quote.get("bid")) if quote else np.nan
            if not np.isfinite(exit_px) or exit_px <= 0:
                exit_px = _float(quote.get("ltp")) if quote else np.nan
            if np.isfinite(exit_px) and exit_px > 0:
                store.close_trade(int(open_trade["id"]), float(exit_px), "MANUAL")
                st.success("Virtual position closed in ledger.")
                st.rerun()
            else:
                st.error("Valid exit quote unavailable; position not marked closed.")
    else:
        st.caption("No open virtual position for this index.")

# Detailed views
tabs = st.tabs(["Option chain", "OI / Greeks / Exposure", "Indicators", "Trade history", "Diagnostics & Backtest notes"])
with tabs[0]:
    st.caption("Full selected expiry is shown when enabled. This is not every expiry in the market. Missing quote/depth values remain blank, never replaced with zero.")
    columns = [c for c in ["symbol", "strike", "option_type", "ltp", "bid", "ask", "spread_pct", "openInterest", "oi_change_since_observation", "volume", "volume_change_since_observation", "iv", "delta", "gamma", "theta", "vega", "greeks_source", "lot_size", "quote_time", "quote_status"] if c in chain.columns]
    st.dataframe(chain[columns], use_container_width=True, hide_index=True)
with tabs[1]:
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Max pain (quoted strikes)", "—" if metrics["max_pain"] is None else f"{metrics['max_pain']:,.0f}")
    p2.metric("ATM IV", "—" if not np.isfinite(metrics["atm_iv"]) else f"{metrics['atm_iv']:.2f}%")
    p3.metric("Estimated GEX proxy", "—" if not np.isfinite(metrics["estimated_gex"]) else f"{metrics['estimated_gex']:,.0f}")
    p4.metric("Greeks source", "Angel API + model" if "Angel One API" in set(chain.get("greeks_source", [])) else "Model estimate")
    st.caption("GEX is an indicative model proxy using displayed OI, lot sizes and gamma; it is not exchange-published dealer positioning. Max pain is only across strikes included in this expiry view.")
    if not metrics["strike_table"].empty:
        st.dataframe(metrics["strike_table"], use_container_width=True, hide_index=True)
with tabs[2]:
    for interval, frame in candles.items():
        st.markdown(f"**{interval.replace('_', ' ')}**")
        if frame.empty:
            st.warning("No candles returned.")
        else:
            cols = [c for c in ["time", "open", "high", "low", "close", "volume", "ema9", "ema21", "ema50", "rsi", "adx", "macd_hist", "atr", "vwap", "supertrend", "supertrend_dir"] if c in frame]
            st.dataframe(frame[cols].tail(12), use_container_width=True, hide_index=True)
with tabs[3]:
    history = store.history(300)
    if history.empty:
        st.info("No paper trades recorded yet.")
    else:
        st.dataframe(history, use_container_width=True, hide_index=True)
        closed = history[history.status == "CLOSED"]
        if not closed.empty:
            wins = int((pd.to_numeric(closed.net_pnl, errors="coerce") > 0).sum())
            gross_profit = pd.to_numeric(closed.loc[closed.net_pnl > 0, "net_pnl"], errors="coerce").sum()
            gross_loss = abs(pd.to_numeric(closed.loc[closed.net_pnl < 0, "net_pnl"], errors="coerce").sum())
            win_rate = wins / len(closed) * 100
            profit_factor = gross_profit / gross_loss if gross_loss > 0 else np.nan
            s1, s2, s3 = st.columns(3)
            s1.metric("Closed trades", len(closed))
            s2.metric("Win rate", f"{win_rate:.1f}%")
            s3.metric("Profit factor", "N/A" if not np.isfinite(profit_factor) else f"{profit_factor:.2f}")
        st.download_button("Download paper ledger CSV", history.to_csv(index=False).encode("utf-8"), "grk_paper_trades.csv", "text/csv")
with tabs[4]:
    st.write({
        "mode": "PAPER ONLY", "connected": st.session_state.connected,
        "database": "PostgreSQL" if store.engine.dialect.name == "postgresql" else "Local SQLite",
        "chain_rows": len(chain), "expiry": expiry, "quote_batch_size": 50,
        "option_greeks_api": "Angel One API when available for NSE; otherwise labelled Black-Scholes estimates",
        "oi_change": "Observed local snapshots (requires at least 2 minutes between observations)",
        "five_minute_candle_age_seconds": data_age,
        "paper_monitor": monitor_status,
    })
    st.markdown("""
**Backtest integrity:** this build does not report spot-derived option premiums as real historical option P&L. A genuine options backtest requires historical option-contract candles/ticks for the same strikes and expiries. Angel's public forum has stated expired option-contract history is not provided through its instrument master/history workflow; therefore no synthetic option backtest is presented here.

**Always-on limitation:** the dashboard monitors positions when it is running and refreshing. If a free hosting service sleeps or the process is stopped, its in-app monitor cannot evaluate SL/target during that downtime. PostgreSQL can preserve the ledger, but database persistence alone does not keep a worker alive. `worker.py` is included for a separate always-on machine/VPS later.
""")

st.caption("Risk disclosure: indicators, Greeks, option OI and rule scores can be wrong, delayed or incomplete. Paper results do not prove live profitability. Verify fills, charges, expiry rules and lot sizes independently before any live use.")
