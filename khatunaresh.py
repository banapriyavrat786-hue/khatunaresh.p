import os
import time
from datetime import datetime, date
from zoneinfo import ZoneInfo

import pandas as pd
import pyotp
import requests
import streamlit as st
from SmartApi import SmartConnect

# ============================================================
# GRK SNIPER - PAPER TRADING EDITION
# Live index spot + option premium dashboard.
# No real order placement functions are included in this file.
# ============================================================

IST = ZoneInfo("Asia/Kolkata")
SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/"
    "OpenAPI_File/files/OpenAPIScripMaster.json"
)
INDEX_CONFIG = {
    "NIFTY": {"exchange": "NSE", "symbol": "NIFTY", "token": "26000", "strike_step": 50},
    "BANKNIFTY": {"exchange": "NSE", "symbol": "BANKNIFTY", "token": "26009", "strike_step": 100},
}

st.set_page_config(page_title="GRK Sniper | Paper Trading", layout="wide")

st.markdown("""
<style>
    .stApp {background-color: #0e1117;}
    div[data-testid="stMetricValue"] {font-size: 1.55rem; color: #00e6b8;}
    .small-note {color: #9ca3af; font-size: 0.85rem;}
</style>
""", unsafe_allow_html=True)

# ----------------------- SESSION STATE -----------------------
defaults = {
    "api": None,
    "connected": False,
    "token_df": None,
    "active_trade": None,
    "trade_history": [],
    "last_refresh": None,
}
for k, v in defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v


def now_ist():
    return datetime.now(IST)


def safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@st.cache_data(ttl=3600, show_spinner=False)
def load_scrip_master():
    response = requests.get(SCRIP_MASTER_URL, timeout=25)
    response.raise_for_status()
    data = response.json()
    frame = pd.DataFrame(data)
    required = {"exch_seg", "symbol", "token"}
    if not required.issubset(frame.columns):
        raise ValueError("Angel One Scrip Master format unexpected.")
    return frame


def get_expiries(token_df, index_name):
    df = token_df[
        (token_df["exch_seg"] == "NFO")
        & (token_df["name"].astype(str).str.upper() == index_name)
        & (token_df["instrumenttype"].astype(str).str.upper().str.contains("OPT", na=False))
    ].copy()
    if df.empty:
        return []
    dates = pd.to_datetime(df["expiry"], errors="coerce").dropna().dt.date
    return sorted(d for d in dates.unique() if d >= now_ist().date())


def expiry_label(expiry_date):
    return expiry_date.strftime("%d%b%y").upper()


def get_option_contracts(token_df, index_name, expiry_date, atm, step, wings=7):
    expiry_text = expiry_label(expiry_date)
    df = token_df[
        (token_df["exch_seg"] == "NFO")
        & (token_df["name"].astype(str).str.upper() == index_name)
        & (token_df["expiry"].astype(str).str.upper() == expiry_text)
        & (token_df["instrumenttype"].astype(str).str.upper().str.contains("OPT", na=False))
    ].copy()

    contracts = []
    for _, row in df.iterrows():
        symbol = str(row.get("symbol", ""))
        option_type = "CE" if symbol.endswith("CE") else ("PE" if symbol.endswith("PE") else "")
        if not option_type:
            continue
        try:
            strike_raw = safe_float(row.get("strike"))
            # Angel scrip master commonly stores option strikes multiplied by 100.
            strike = strike_raw / 100 if strike_raw > 100000 else strike_raw
            strike = int(round(strike / step) * step) if strike else 0
            if abs(strike - atm) > wings * step:
                continue
            contracts.append({
                "symbol": symbol,
                "token": str(row["token"]),
                "strike": strike,
                "type": option_type,
                "lot_size": int(safe_float(row.get("lotsize"), 0) or 0),
            })
        except Exception:
            continue
    return contracts


def get_market_quotes(api, tokens):
    if not tokens:
        return {}
    result = {}
    # Angel One market data requests have practical limits; use small batches.
    for start in range(0, len(tokens), 50):
        batch = tokens[start:start + 50]
        response = api.getMarketData("FULL", {"NFO": batch})
        if response and response.get("status"):
            fetched = (response.get("data") or {}).get("fetched") or []
            for item in fetched:
                result[str(item.get("symbolToken"))] = item
    return result


def get_depth_qty(item, side):
    key = "totalBuyQty" if side == "buy" else "totalSellQty"
    qty = safe_float(item.get(key))
    if qty == 0:
        depth = item.get("depth") or {}
        orders = depth.get("buy" if side == "buy" else "sell") or []
        qty = sum(safe_float(x.get("quantity")) for x in orders)
    return qty


def quote_bid_ask(item):
    depth = item.get("depth") or {}
    buys = depth.get("buy") or []
    sells = depth.get("sell") or []
    bid = safe_float(buys[0].get("price")) if buys else 0.0
    ask = safe_float(sells[0].get("price")) if sells else 0.0
    return bid, ask


# -------------------------- SIDEBAR --------------------------
st.sidebar.title("🏹 GRK Sniper")
st.sidebar.caption("Live market data • Paper trading only")

index_name = st.sidebar.selectbox("Index", ["NIFTY", "BANKNIFTY"])
refresh_seconds = st.sidebar.slider("Refresh interval (seconds)", 5, 30, 10)
lots = st.sidebar.number_input("Lots", min_value=1, max_value=20, value=1, step=1)
wing_count = st.sidebar.slider("Option-chain strikes each side", 3, 10, 7)

st.sidebar.divider()
st.sidebar.subheader("🔐 Angel One Login")
st.sidebar.caption("Set ANGEL_CLIENT_ID, ANGEL_API_KEY and ANGEL_TOTP_SECRET in .env / environment variables.")
mpin = st.sidebar.text_input("MPIN", type="password")

if st.sidebar.button("Connect to Angel One", use_container_width=True):
    client_id = os.getenv("ANGEL_CLIENT_ID", "").strip()
    api_key = os.getenv("ANGEL_API_KEY", "").strip()
    totp_secret = os.getenv("ANGEL_TOTP_SECRET", "").replace(" ", "").strip()

    if not all([client_id, api_key, totp_secret, mpin]):
        st.sidebar.error("Missing login details. Configure .env and enter MPIN.")
    else:
        try:
            token_df = load_scrip_master()
            otp = pyotp.TOTP(totp_secret).now()
            api = SmartConnect(api_key=api_key)
            login = api.generateSession(client_id, mpin, otp)
            if login and login.get("status"):
                st.session_state.api = api
                st.session_state.token_df = token_df
                st.session_state.connected = True
                st.sidebar.success("Connected successfully.")
            else:
                st.sidebar.error(f"Login failed: {(login or {}).get('message', 'Unknown error')}")
        except Exception as exc:
            st.sidebar.error(f"Connection error: {exc}")

if st.sidebar.button("Disconnect", use_container_width=True):
    st.session_state.api = None
    st.session_state.connected = False
    st.session_state.token_df = None
    st.rerun()

st.sidebar.divider()
st.sidebar.warning("PAPER MODE: This app does not send buy/sell orders to Angel One.")


# --------------------------- MAIN ----------------------------
st.title("🏹 GRK Sniper — Spot + Option Premium Monitor")
st.caption("Index spot price and selected option premiums are displayed separately. Paper P&L is calculated from option premium.")

if not st.session_state.connected or st.session_state.api is None:
    st.info("Connect to Angel One from the sidebar to start the live dashboard.")
    st.stop()

api = st.session_state.api
token_df = st.session_state.token_df
cfg = INDEX_CONFIG[index_name]

try:
    spot_response = api.ltpData(cfg["exchange"], cfg["symbol"], cfg["token"])
    if not spot_response or not spot_response.get("status"):
        raise RuntimeError(f"Could not fetch {index_name} spot quote.")
    spot = safe_float((spot_response.get("data") or {}).get("ltp"))
    if spot <= 0:
        raise RuntimeError("Spot quote is zero or invalid.")

    vix_response = api.ltpData("NSE", "INDIA VIX", "26017")
    vix = safe_float((vix_response.get("data") or {}).get("ltp")) if vix_response and vix_response.get("status") else None

    step = cfg["strike_step"]
    atm = int(round(spot / step) * step)
    expiries = get_expiries(token_df, index_name)
    if not expiries:
        raise RuntimeError(f"No future option expiry found for {index_name} in Scrip Master.")

    expiry_choice = st.sidebar.selectbox(
        "Expiry (auto-detected)",
        expiries,
        format_func=lambda d: d.strftime("%d %b %Y"),
    )

    contracts = get_option_contracts(token_df, index_name, expiry_choice, atm, step, wing_count)
    if not contracts:
        raise RuntimeError("No matching option contracts found for selected expiry/ATM range.")

    token_to_contract = {c["token"]: c for c in contracts}
    quotes = get_market_quotes(api, list(token_to_contract.keys()))

    rows = []
    for token, contract in token_to_contract.items():
        q = quotes.get(token, {})
        bid, ask = quote_bid_ask(q)
        ltp = safe_float(q.get("ltp"))
        oi = safe_float(q.get("opnInterest"))
        rows.append({
            "Strike": contract["strike"],
            "Type": contract["type"],
            "Symbol": contract["symbol"],
            "Token": token,
            "LTP": ltp,
            "Bid": bid,
            "Ask": ask,
            "Spread": round(ask - bid, 2) if bid and ask else None,
            "OI": oi,
            "Buy Qty": get_depth_qty(q, "buy"),
            "Sell Qty": get_depth_qty(q, "sell"),
            "Lot Size": contract["lot_size"],
        })

    chain = pd.DataFrame(rows)
    if chain.empty:
        raise RuntimeError("Option-chain quote response is empty.")

    # Aggregate PCR is based only on the strikes fetched in this dashboard.
    ce_oi = chain.loc[chain["Type"] == "CE", "OI"].sum()
    pe_oi = chain.loc[chain["Type"] == "PE", "OI"].sum()
    pcr = round(pe_oi / ce_oi, 2) if ce_oi > 0 else None

    ce_chain = chain[chain["Type"] == "CE"]
    pe_chain = chain[chain["Type"] == "PE"]
    max_ce_oi = int(ce_chain.loc[ce_chain["OI"].idxmax(), "Strike"]) if not ce_chain.empty and ce_chain["OI"].max() > 0 else None
    max_pe_oi = int(pe_chain.loc[pe_chain["OI"].idxmax(), "Strike"]) if not pe_chain.empty and pe_chain["OI"].max() > 0 else None

    atm_ce = chain[(chain["Strike"] == atm) & (chain["Type"] == "CE")]
    atm_pe = chain[(chain["Strike"] == atm) & (chain["Type"] == "PE")]
    atm_ce_row = atm_ce.iloc[0] if not atm_ce.empty else None
    atm_pe_row = atm_pe.iloc[0] if not atm_pe.empty else None

    st.session_state.last_refresh = now_ist()

    # Top-level live prices: underlying spot + ATM option premiums.
    st.subheader("📍 Live Market Prices")
    a, b, c, d = st.columns(4)
    a.metric(f"{index_name} Spot", f"₹{spot:,.2f}")
    b.metric(f"ATM {atm} CE Premium", f"₹{atm_ce_row['LTP']:,.2f}" if atm_ce_row is not None else "Unavailable")
    c.metric(f"ATM {atm} PE Premium", f"₹{atm_pe_row['LTP']:,.2f}" if atm_pe_row is not None else "Unavailable")
    d.metric("India VIX", f"{vix:.2f}" if vix is not None else "Unavailable")

    st.caption(
        f"Expiry: {expiry_choice.strftime('%d %b %Y')} • ATM strike: {atm} • "
        f"Last refresh: {st.session_state.last_refresh.strftime('%H:%M:%S IST')}"
    )

    st.divider()
    st.subheader("🎯 ATM Contract Details")
    left, right = st.columns(2)
    for col, label, row in [(left, "CALL (CE)", atm_ce_row), (right, "PUT (PE)", atm_pe_row)]:
        with col:
            st.markdown(f"**{label} — {atm}**")
            if row is None:
                st.warning("ATM contract quote unavailable.")
            else:
                x1, x2, x3 = st.columns(3)
                x1.metric("Premium / LTP", f"₹{row['LTP']:,.2f}")
                x2.metric("Best Bid", f"₹{row['Bid']:,.2f}" if row["Bid"] else "—")
                x3.metric("Best Ask", f"₹{row['Ask']:,.2f}" if row["Ask"] else "—")
                st.caption(f"OI: {row['OI']:,.0f} | Buy qty: {row['Buy Qty']:,.0f} | Sell qty: {row['Sell Qty']:,.0f}")
                st.caption(f"Symbol: {row['Symbol']}")

    st.divider()
    st.subheader("📊 Market Overview")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("PCR (Fetched strikes)", f"{pcr:.2f}" if pcr is not None else "N/A")
    m2.metric("Max CE OI strike", str(max_ce_oi) if max_ce_oi else "N/A")
    m3.metric("Max PE OI strike", str(max_pe_oi) if max_pe_oi else "N/A")
    m4.metric("ATM Straddle Premium",
              f"₹{(safe_float(atm_ce_row['LTP']) + safe_float(atm_pe_row['LTP'])):,.2f}"
              if atm_ce_row is not None and atm_pe_row is not None else "N/A")

    st.divider()
    st.subheader("⛓️ Option Chain")
    display_chain = chain[["Strike", "Type", "LTP", "Bid", "Ask", "Spread", "OI", "Buy Qty", "Sell Qty", "Lot Size"]].copy()
    display_chain = display_chain.sort_values(["Strike", "Type"], ascending=[True, True])
    st.dataframe(
        display_chain.style.format({
            "LTP": "₹{:.2f}", "Bid": "₹{:.2f}", "Ask": "₹{:.2f}",
            "Spread": "₹{:.2f}", "OI": "{:,.0f}", "Buy Qty": "{:,.0f}", "Sell Qty": "{:,.0f}",
        }, na_rep="—"),
        use_container_width=True,
        hide_index=True,
    )

    # ---------------------- PAPER TRADING ----------------------
    st.divider()
    st.subheader("🧪 Paper Trading — Option Premium Based")
    st.info("Paper trade only. No broker order is placed. Entry uses Ask when available; exit uses Bid when available.")

    if st.session_state.active_trade is None:
        trade_col1, trade_col2 = st.columns(2)
        for col, option_type, row in [
            (trade_col1, "CE", atm_ce_row),
            (trade_col2, "PE", atm_pe_row),
        ]:
            with col:
                st.markdown(f"**Paper Buy {option_type} — ATM {atm}**")
                if row is None or safe_float(row["LTP"]) <= 0:
                    st.warning("Live premium not available.")
                else:
                    entry_estimate = safe_float(row["Ask"]) or safe_float(row["LTP"])
                    lot_size = int(row["Lot Size"]) if safe_float(row["Lot Size"]) > 0 else 0
                    quantity = lot_size * int(lots) if lot_size else 0
                    st.write(f"Estimated entry premium: **₹{entry_estimate:.2f}**")
                    st.write(f"Quantity: **{quantity if quantity else 'Lot size unavailable'}**")
                    if st.button(f"Start {option_type} Paper Trade", key=f"paper_{option_type}", use_container_width=True):
                        if quantity <= 0:
                            st.error("Lot size unavailable in Scrip Master. Cannot start paper trade.")
                        else:
                            st.session_state.active_trade = {
                                "type": option_type,
                                "symbol": row["Symbol"],
                                "strike": int(atm),
                                "expiry": expiry_choice.strftime("%d-%b-%Y"),
                                "entry_premium": entry_estimate,
                                "entry_spot": spot,
                                "entry_time": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
                                "quantity": quantity,
                                "lot_size": lot_size,
                                "lots": int(lots),
                            }
                            st.rerun()
    else:
        trade = st.session_state.active_trade
        current_row_df = chain[chain["Symbol"] == trade["symbol"]]
        if not current_row_df.empty:
            current_row = current_row_df.iloc[0]
            current_ltp = safe_float(current_row["LTP"])
            exit_estimate = safe_float(current_row["Bid"]) or current_ltp
            premium_change = exit_estimate - trade["entry_premium"]
            pnl = round(premium_change * trade["quantity"], 2)
            pct = (premium_change / trade["entry_premium"] * 100) if trade["entry_premium"] else 0

            st.warning(f"🟡 PAPER TRADE OPEN: {trade['symbol']}")
            q1, q2, q3, q4, q5 = st.columns(5)
            q1.metric("Entry Premium", f"₹{trade['entry_premium']:.2f}")
            q2.metric("Current LTP", f"₹{current_ltp:.2f}")
            q3.metric("Estimated Exit Bid", f"₹{exit_estimate:.2f}")
            q4.metric("Premium Change", f"₹{premium_change:.2f}")
            q5.metric("Paper P&L", f"₹{pnl:,.2f}", delta=f"{pct:.2f}%")
            st.caption(
                f"Entry spot: ₹{trade['entry_spot']:.2f} | Current spot: ₹{spot:.2f} | "
                f"Qty: {trade['quantity']} | Entry time: {trade['entry_time']}"
            )
            if st.button("Close Paper Trade at Current Bid", use_container_width=True):
                st.session_state.trade_history.append({
                    **trade,
                    "exit_time": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
                    "exit_premium": exit_estimate,
                    "exit_spot": spot,
                    "premium_change": round(premium_change, 2),
                    "gross_pnl": pnl,
                    "result": "Manual paper exit",
                })
                st.session_state.active_trade = None
                st.rerun()
        else:
            st.error("Open trade contract is not present in the currently fetched chain. Keep the same index and expiry selected to monitor it.")
            if st.button("Clear Paper Trade"):
                st.session_state.active_trade = None
                st.rerun()

    if st.session_state.trade_history:
        st.divider()
        st.subheader("📚 Paper Trade History")
        st.dataframe(pd.DataFrame(st.session_state.trade_history), use_container_width=True, hide_index=True)
        csv = pd.DataFrame(st.session_state.trade_history).to_csv(index=False).encode("utf-8")
        st.download_button("Download paper trade history CSV", csv, "grk_paper_trades.csv", "text/csv")

    st.caption("Note: Gross paper P&L excludes brokerage, taxes, slippage beyond bid/ask, and partial-fill effects. Quotes may be delayed or unavailable.")
    time.sleep(refresh_seconds)
    st.rerun()

except Exception as exc:
    st.error(f"Live data error: {exc}")
    st.caption("Check internet, Angel One session, market hours, selected expiry, and SmartAPI response. Reconnect if session expired.")
