from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from .config import MASTER_URL

IST = ZoneInfo("Asia/Kolkata")


class RateLimiter:
    """Single-process REST pacing shared by all calls made through this client."""
    def __init__(self, min_interval: float = 0.35):
        self.min_interval = max(0.15, float(min_interval))
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            delay = self.min_interval - (time.monotonic() - self._last)
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


def _response_data(response: Any) -> Any:
    if not isinstance(response, dict):
        raise RuntimeError("Angel One returned an invalid response. Check session/API status.")
    if response.get("status") is False:
        message = response.get("message") or response.get("errorcode") or "Angel One API returned status=false"
        raise RuntimeError(str(message))
    return response.get("data")


class AngelData:
    def __init__(self, api, min_interval: float = 0.35, retries: int = 2):
        self.api = api
        self.limiter = RateLimiter(min_interval)
        # SmartAPI /quote (getMarketData) is limited to 1 request per second; keep a separate limiter.
        self.quote_limiter = RateLimiter(1.05)
        self.retries = max(1, int(retries))

    def call(self, fn, *args, limiter: RateLimiter | None = None):
        active_limiter = limiter or self.limiter
        last_error = None
        for attempt in range(self.retries):
            active_limiter.wait()
            try:
                return _response_data(fn(*args))
            except Exception as exc:
                last_error = exc
                low = str(exc).lower()
                retryable = any(word in low for word in ("rate", "too many", "timeout", "temporar", "connection", "busy", "access denied"))
                if not retryable or attempt >= self.retries - 1:
                    raise
                time.sleep(1.0 + attempt * 1.5)
        raise RuntimeError(f"Angel One request failed after retries: {last_error}")

    def ltp(self, exchange: str, symbol: str, token: str) -> float:
        payload = self.call(self.api.ltpData, exchange, symbol, str(token))
        if not isinstance(payload, dict):
            raise RuntimeError(f"No LTP payload for {symbol}")
        value = pd.to_numeric(payload.get("ltp"), errors="coerce")
        if pd.isna(value) or value <= 0:
            raise RuntimeError(f"Invalid LTP for {symbol}: {payload.get('ltp')}")
        return float(value)

    def try_ltp(self, exchange: str, symbol: str, token: str):
        try:
            return self.ltp(exchange, symbol, token)
        except Exception:
            return None

    def candles(self, exchange: str, token: str, interval: str, days: int = 5) -> pd.DataFrame:
        now = datetime.now(IST)
        params = {
            "exchange": exchange,
            "symboltoken": str(token),
            "interval": interval,
            "fromdate": (now - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M"),
            "todate": now.strftime("%Y-%m-%d %H:%M"),
        }
        rows = self.call(self.api.getCandleData, params) or []
        if not rows:
            return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
        frame = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
        frame["time"] = pd.to_datetime(frame["time"], errors="coerce")
        for column in ("open", "high", "low", "close", "volume"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        return frame.dropna(subset=["time", "high", "low", "close"]).sort_values("time").reset_index(drop=True)

    def quotes(self, exchange_segment: str, tokens: list[str]) -> pd.DataFrame:
        """Fetch FULL quotes in SmartAPI batches of at most 50 tokens."""
        rows: list[dict] = []
        clean = list(dict.fromkeys(str(token) for token in tokens if str(token)))
        for start in range(0, len(clean), 50):
            chunk = clean[start:start + 50]
            payload = self.call(self.api.getMarketData, "FULL", {exchange_segment: chunk}, limiter=self.quote_limiter) or {}
            if isinstance(payload, dict):
                rows.extend(payload.get("fetched") or [])
        return pd.DataFrame(rows)

    def option_greeks(self, underlying_name: str, expiry: str) -> pd.DataFrame:
        method = getattr(self.api, "optionGreek", None)
        if method is None:
            return pd.DataFrame()
        rows = self.call(method, {"name": underlying_name, "expirydate": expiry}) or []
        return pd.DataFrame(rows) if isinstance(rows, list) else pd.DataFrame()


def load_master(force: bool = False, cache_file: str = "angel_scrip_master.json", ttl_hours: int = 12) -> pd.DataFrame:
    """Cache the public Angel instrument master locally, refresh on TTL or force."""
    path = Path(cache_file)
    if path.exists() and not force:
        age = time.time() - path.stat().st_mtime
        if age < ttl_hours * 3600:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return pd.DataFrame(data)
            except Exception:
                pass
    response = requests.get(MASTER_URL, timeout=30, headers={"User-Agent": "GRK-SNIPER/10"})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("Angel One scrip master is empty or has an unexpected format.")
    path.write_text(json.dumps(payload), encoding="utf-8")
    return pd.DataFrame(payload)


def _normalise_expiry(series: pd.Series) -> pd.Series:
    # Angel master normally uses 26DEC2026; support ISO values too.
    raw = series.astype(str).str.strip().str.upper()
    parsed = pd.to_datetime(raw, format="%d%b%Y", errors="coerce")
    missing = parsed.isna()
    if missing.any():
        parsed.loc[missing] = pd.to_datetime(raw.loc[missing], errors="coerce")
    return parsed


def find_option_contracts(master: pd.DataFrame, index_key: str, option_exchange: str, spot: float, step: int,
                          full_expiry: bool = True, wings: int = 12):
    required = {"exch_seg", "name", "instrumenttype", "expiry", "strike", "symbol", "token"}
    missing = required - set(master.columns)
    if missing:
        raise RuntimeError(f"Instrument master missing columns: {sorted(missing)}")
    opt = master[
        (master["exch_seg"].astype(str).str.upper() == option_exchange.upper()) &
        (master["name"].astype(str).str.upper() == index_key.upper()) &
        (master["instrumenttype"].astype(str).str.upper() == "OPTIDX")
    ].copy()
    if opt.empty:
        # Some master variants use the display name as the contract family.
        opt = master[
            (master["exch_seg"].astype(str).str.upper() == option_exchange.upper()) &
            (master["name"].astype(str).str.upper().str.replace(" ", "") == index_key.upper().replace(" ", "")) &
            (master["instrumenttype"].astype(str).str.upper() == "OPTIDX")
        ].copy()
    if opt.empty:
        raise RuntimeError(f"No {index_key} index-option contracts found in {option_exchange} scrip master.")
    opt["expiry_dt"] = _normalise_expiry(opt["expiry"])
    today = pd.Timestamp.now(tz=IST).tz_localize(None).normalize()
    opt = opt[opt["expiry_dt"].notna() & (opt["expiry_dt"] >= today)]
    if opt.empty:
        raise RuntimeError(f"No unexpired {index_key} option contracts found.")
    expiry_dt = opt["expiry_dt"].min()
    opt = opt[opt["expiry_dt"] == expiry_dt].copy()
    opt["strike"] = pd.to_numeric(opt["strike"], errors="coerce")
    # Index-option strikes in Angel's master are generally scaled by 100.
    opt["strike"] = np.where(opt["strike"] > 100000, opt["strike"] / 100.0, opt["strike"])
    opt["option_type"] = opt["symbol"].astype(str).str[-2:].str.upper()
    opt = opt[opt["option_type"].isin(["CE", "PE"]) & opt["strike"].notna()].copy()
    atm = int(round(float(spot) / step) * step)
    if not full_expiry:
        opt = opt[opt["strike"].between(atm - wings * step, atm + wings * step)].copy()
    if "lotsize" in opt:
        opt["lot_size"] = pd.to_numeric(opt["lotsize"], errors="coerce")
    else:
        opt["lot_size"] = np.nan
    expiry_text = expiry_dt.strftime("%d%b%Y").upper()
    return opt.reset_index(drop=True), expiry_text, atm


def _depth_price(depth: Any, key: str) -> float:
    try:
        if not isinstance(depth, dict):
            return np.nan
        levels = depth.get(key) or depth.get("buy" if key == "buy" else "sell") or []
        if isinstance(levels, list) and levels:
            return float(levels[0].get("price", np.nan))
    except (TypeError, ValueError, AttributeError):
        pass
    return np.nan


def normalize_option_quotes(contracts: pd.DataFrame, quotes: pd.DataFrame) -> pd.DataFrame:
    """Join the full contract list to returned quotes; unfetched contracts remain visible with blanks."""
    if contracts is None or contracts.empty:
        return pd.DataFrame()
    c = contracts.copy()
    c["token"] = c["token"].astype(str)
    q = quotes.copy() if quotes is not None else pd.DataFrame()
    token_col = next((col for col in ("symbolToken", "token", "symboltoken") if col in q.columns), None)
    if token_col is None:
        q = pd.DataFrame(columns=["symbolToken", "ltp", "openInterest", "tradeVolume", "depth"])
        token_col = "symbolToken"
    q[token_col] = q[token_col].astype(str)
    merged = c.merge(q, left_on="token", right_on=token_col, how="left", suffixes=("", "_quote"))
    for col in ("ltp", "openInterest", "tradeVolume", "volume", "totalbuyqty", "totalsellqty"):
        if col in merged:
            merged[col] = pd.to_numeric(merged[col], errors="coerce")
    if "volume" not in merged and "tradeVolume" in merged:
        merged["volume"] = merged["tradeVolume"]
    if "openInterest" not in merged:
        merged["openInterest"] = np.nan
    if "volume" not in merged:
        merged["volume"] = np.nan
    if "ltp" not in merged:
        merged["ltp"] = np.nan
    if "depth" in merged:
        merged["bid"] = merged["depth"].apply(lambda value: _depth_price(value, "buy"))
        merged["ask"] = merged["depth"].apply(lambda value: _depth_price(value, "sell"))
    else:
        merged["bid"] = np.nan
        merged["ask"] = np.nan
    merged["spread_pct"] = np.where(
        (merged["ltp"] > 0) & merged["bid"].notna() & merged["ask"].notna() & (merged["ask"] >= merged["bid"]),
        100.0 * (merged["ask"] - merged["bid"]) / merged["ltp"], np.nan,
    )
    fetched = merged["ltp"].notna() & (merged["ltp"] > 0)
    stamp = datetime.now(IST).isoformat(timespec="seconds")
    merged["quote_time"] = np.where(fetched, stamp, None)
    merged["quote_status"] = np.where(fetched, "FETCHED", "NO_QUOTE")
    keep = ["symbol", "token", "lot_size", "strike", "option_type", "ltp", "openInterest", "volume",
            "bid", "ask", "spread_pct", "quote_time", "quote_status", "expiry"]
    return merged[[col for col in keep if col in merged.columns]].sort_values(["strike", "option_type"]).reset_index(drop=True)
