from __future__ import annotations

import numpy as np
import pandas as pd


def _num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s, errors="coerce")


def enrich_candles(frame: pd.DataFrame | None) -> pd.DataFrame:
    """Add standard indicators. VWAP is left NaN when index volume is unavailable/zero."""
    if frame is None or frame.empty:
        return pd.DataFrame()
    x = frame.copy()
    for col in ("open", "high", "low", "close", "volume"):
        if col not in x:
            x[col] = np.nan
        x[col] = _num(x[col])
    x = x.dropna(subset=["high", "low", "close"])
    if "time" in x.columns:
        x = x.sort_values("time")
    x = x.reset_index(drop=True)
    if x.empty:
        return x

    close = x["close"]
    for n in (9, 21, 50, 200):
        x[f"ema{n}"] = close.ewm(span=n, adjust=False, min_periods=min(n, 5)).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rs = gain / loss.replace(0, np.nan)
    x["rsi"] = 100 - (100 / (1 + rs))
    x.loc[(loss == 0) & (gain > 0), "rsi"] = 100

    prev_close = close.shift(1)
    tr = pd.concat([
        x["high"] - x["low"],
        (x["high"] - prev_close).abs(),
        (x["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    x["atr"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    vol = x["volume"].fillna(0).clip(lower=0)
    x["volume_sma20"] = vol.rolling(20, min_periods=20).mean()
    x["relative_volume"] = vol / x["volume_sma20"].replace(0, np.nan)

    up_move = x["high"].diff()
    down_move = -x["low"].diff()
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
    atr_safe = x["atr"].replace(0, np.nan)
    plus_di = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / atr_safe
    minus_di = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / atr_safe
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    x["plus_di"] = plus_di
    x["minus_di"] = minus_di
    x["adx"] = dx.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    x["macd"] = ema12 - ema26
    x["macd_signal"] = x["macd"].ewm(span=9, adjust=False).mean()
    x["macd_hist"] = x["macd"] - x["macd_signal"]
    mid = close.rolling(20, min_periods=20).mean()
    std = close.rolling(20, min_periods=20).std(ddof=0)
    x["bb_mid"] = mid
    x["bb_upper"] = mid + 2 * std
    x["bb_lower"] = mid - 2 * std

    # Session VWAP. Index volume may legitimately be zero; in that case VWAP stays blank.
    vol = x["volume"].fillna(0).clip(lower=0)
    typical = (x["high"] + x["low"] + close) / 3
    if "time" in x:
        parsed = pd.to_datetime(x["time"], errors="coerce")
        session = parsed.dt.date.astype("string")
        pv = typical * vol
        cum_pv = pv.groupby(session).cumsum()
        cum_vol = vol.groupby(session).cumsum().replace(0, np.nan)
        x["vwap"] = cum_pv / cum_vol
    else:
        x["vwap"] = (typical * vol).cumsum() / vol.cumsum().replace(0, np.nan)

    # Supertrend (ATR-based). Positive direction = bullish, negative = bearish.
    factor = 3.0
    hl2 = (x["high"] + x["low"]) / 2
    basic_upper = hl2 + factor * x["atr"]
    basic_lower = hl2 - factor * x["atr"]
    final_upper = basic_upper.copy()
    final_lower = basic_lower.copy()
    st_line = pd.Series(index=x.index, dtype=float)
    st_dir = pd.Series(index=x.index, dtype=float)
    for i in range(len(x)):
        if i == 0 or not np.isfinite(x.loc[i, "atr"]):
            st_line.iloc[i] = np.nan
            st_dir.iloc[i] = 0
            continue
        if i > 1:
            final_upper.iloc[i] = min(basic_upper.iloc[i], final_upper.iloc[i - 1]) if close.iloc[i - 1] <= final_upper.iloc[i - 1] else basic_upper.iloc[i]
            final_lower.iloc[i] = max(basic_lower.iloc[i], final_lower.iloc[i - 1]) if close.iloc[i - 1] >= final_lower.iloc[i - 1] else basic_lower.iloc[i]
        prev_dir = st_dir.iloc[i - 1]
        if prev_dir >= 0:
            direction = -1 if close.iloc[i] < final_lower.iloc[i] else 1
        else:
            direction = 1 if close.iloc[i] > final_upper.iloc[i] else -1
        st_dir.iloc[i] = direction
        st_line.iloc[i] = final_lower.iloc[i] if direction > 0 else final_upper.iloc[i]
    x["supertrend"] = st_line
    x["supertrend_dir"] = st_dir
    return x


def drop_forming_candle(frame: pd.DataFrame, interval_minutes: int, now=None) -> pd.DataFrame:
    """Return completed bars only. If timestamp parsing fails, keep input unchanged."""
    if frame is None or frame.empty or "time" not in frame:
        return frame if frame is not None else pd.DataFrame()
    parsed = pd.to_datetime(frame["time"], errors="coerce")
    if parsed.isna().all():
        return frame
    now_ts = pd.Timestamp.now(tz="Asia/Kolkata") if now is None else pd.Timestamp(now)
    last_ts = parsed.iloc[-1]
    if last_ts.tzinfo is None:
        last_ts = last_ts.tz_localize("Asia/Kolkata")
    else:
        last_ts = last_ts.tz_convert("Asia/Kolkata")
    if last_ts + pd.Timedelta(minutes=interval_minutes) > now_ts:
        return frame.iloc[:-1].copy()
    return frame.copy()
