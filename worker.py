"""Optional separate paper-position monitor.

Run on an always-on machine/VPS with the same DATABASE_URL as the Streamlit app.
This worker never calls any order-placement endpoint.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pyotp
from dotenv import load_dotenv
from SmartApi import SmartConnect

from core.data import AngelData
from core.paper import monitor_position
from core.store import Store

load_dotenv()
IST = ZoneInfo("Asia/Kolkata")


def env(name: str) -> str:
    return str(os.getenv(name, "")).strip()


def login():
    client_id, api_key, totp_secret, pin = (env("ANGEL_CLIENT_ID"), env("ANGEL_API_KEY"), env("ANGEL_TOTP_SECRET"), env("ANGEL_MPIN"))
    if not all((client_id, api_key, totp_secret, pin)):
        raise RuntimeError("Set ANGEL_CLIENT_ID, ANGEL_API_KEY, ANGEL_TOTP_SECRET and ANGEL_MPIN in the worker environment.")
    api = SmartConnect(api_key=api_key)
    result = api.generateSession(client_id, pin, pyotp.TOTP("".join(totp_secret.split()).upper()).now())
    if not result or not result.get("status"):
        raise RuntimeError((result or {}).get("message", "Angel One worker login failed"))
    return AngelData(api, min_interval=0.35, retries=2)


def extract_quote(row: dict) -> dict:
    import numpy as np
    ltp = _float(row.get("ltp"))
    bid = ask = np.nan
    depth = row.get("depth")
    if isinstance(depth, dict):
        try:
            buy = depth.get("buy") or []
            sell = depth.get("sell") or []
            if buy: bid = _float(buy[0].get("price"))
            if sell: ask = _float(sell[0].get("price"))
        except Exception:
            pass
    return {"ltp": ltp, "bid": bid, "ask": ask}


def _float(value):
    try:
        import numpy as np
        value = float(value)
        return value if np.isfinite(value) else np.nan
    except (TypeError, ValueError):
        import numpy as np
        return np.nan


def main():
    poll_seconds = max(3, int(env("GRK_WORKER_POLL_SECONDS") or "5"))
    trail_activation = float(env("GRK_TRAIL_ACTIVATION_PCT") or "20")
    trail_gap = float(env("GRK_TRAIL_GAP_PCT") or "12")
    store = Store()
    data = login()
    login_at = time.monotonic()
    print(f"[{datetime.now(IST).isoformat()}] GRK paper monitor started; poll={poll_seconds}s")
    while True:
        try:
            # Refresh the broker session periodically before it naturally expires.
            if time.monotonic() - login_at >= 6 * 60 * 60:
                data = login()
                login_at = time.monotonic()
            open_trades = store.get_open_trades()
            grouped: dict[str, list[dict]] = {}
            for trade in open_trades:
                grouped.setdefault(str(trade["exchange_segment"]), []).append(trade)
            for exchange, trades in grouped.items():
                tokens = [str(t["token"]) for t in trades]
                raw = data.quotes(exchange, tokens)
                if raw.empty:
                    continue
                token_col = "symbolToken" if "symbolToken" in raw.columns else "token"
                if token_col not in raw.columns:
                    continue
                raw[token_col] = raw[token_col].astype(str)
                by_token = {str(row[token_col]): row.to_dict() for _, row in raw.iterrows()}
                for trade in trades:
                    q = by_token.get(str(trade["token"]))
                    if q:
                        status = monitor_position(store, trade, extract_quote(q), trail_activation, trail_gap)
                        print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] {trade['idx']} {trade['symbol']}: {status}")
        except Exception as exc:
            print(f"[{datetime.now(IST).isoformat()}] monitor error: {exc}")
            low = str(exc).lower()
            if any(word in low for word in ("session", "token", "unauthorized", "jwt", "401")):
                try:
                    data = login()
                    login_at = time.monotonic()
                    print("Broker session renewed.")
                except Exception as login_exc:
                    print(f"Session renewal failed: {login_exc}")
        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
