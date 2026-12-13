from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def _last_completed(frame: pd.DataFrame, interval_minutes: int) -> pd.Series | None:
    if frame is None or frame.empty:
        return None
    x = frame.copy()
    if "time" in x:
        parsed = pd.to_datetime(x["time"], errors="coerce")
        now = pd.Timestamp.now(tz=IST)
        if not parsed.isna().all():
            last_time = parsed.iloc[-1]
            if last_time.tzinfo is None:
                last_time = last_time.tz_localize(IST)
            else:
                last_time = last_time.tz_convert(IST)
            if last_time + pd.Timedelta(minutes=interval_minutes) > now:
                x = x.iloc[:-1]
    return None if x.empty else x.iloc[-1]


def market_structure(frame: pd.DataFrame) -> dict:
    """Basic BOS/liquidity-sweep scan using the prior 20 completed bars."""
    if frame is None or len(frame) < 25:
        return {"bias": "UNKNOWN", "bos": "NOT_ENOUGH_DATA", "sweep": "UNKNOWN",
                "swing_high": np.nan, "swing_low": np.nan}
    last = frame.iloc[-1]
    prior = frame.iloc[-21:-1]
    swing_high = float(pd.to_numeric(prior.high, errors="coerce").max())
    swing_low = float(pd.to_numeric(prior.low, errors="coerce").min())
    close, high, low = float(last.close), float(last.high), float(last.low)
    if close > swing_high:
        bos = "BULLISH"
    elif close < swing_low:
        bos = "BEARISH"
    else:
        bos = "NONE"
    sweep = "NONE"
    if high > swing_high and close < swing_high:
        sweep = "BUY_SIDE_LIQUIDITY_SWEEP"
    elif low < swing_low and close > swing_low:
        sweep = "SELL_SIDE_LIQUIDITY_SWEEP"
    if last.get("ema9", np.nan) > last.get("ema21", np.nan) > last.get("ema50", np.nan):
        bias = "BULLISH"
    elif last.get("ema9", np.nan) < last.get("ema21", np.nan) < last.get("ema50", np.nan):
        bias = "BEARISH"
    else:
        bias = "MIXED"
    return {"bias": bias, "bos": bos, "sweep": sweep,
            "swing_high": swing_high, "swing_low": swing_low}


def market_regime(row: pd.Series, vix: float | None) -> str:
    close = float(row.get("close", np.nan))
    atr = float(row.get("atr", np.nan))
    atr_pct = (atr / close * 100) if np.isfinite(atr) and np.isfinite(close) and close > 0 else np.nan
    if vix is not None and np.isfinite(vix) and vix >= 22:
        return "HIGH_VOLATILITY"
    if np.isfinite(atr_pct) and atr_pct > 0.45:
        return "HIGH_VOLATILITY"
    ema9, ema21, ema50 = (float(row.get(k, np.nan)) for k in ("ema9", "ema21", "ema50"))
    if np.isfinite(close) and close > 0 and np.isfinite(ema9) and np.isfinite(ema21):
        if abs(ema9 - ema21) / close * 100 < 0.04:
            return "SIDEWAYS"
    if ema9 > ema21 > ema50:
        return "TRENDING_BULLISH"
    if ema9 < ema21 < ema50:
        return "TRENDING_BEARISH"
    return "MIXED"


def build_signal(candles: dict[str, pd.DataFrame], metrics: dict, spot: float, vix: float | None,
                 min_score: int = 70) -> dict:
    """Explainable multi-timeframe score. It never guarantees a profitable trade."""
    warnings: list[str] = []
    reasons: list[str] = []
    df1 = candles.get("ONE_MINUTE", pd.DataFrame())
    df5 = candles.get("FIVE_MINUTE", pd.DataFrame())
    df15 = candles.get("FIFTEEN_MINUTE", pd.DataFrame())
    r1 = _last_completed(df1, 1)
    r5 = _last_completed(df5, 5)
    r15 = _last_completed(df15, 15)
    if r5 is None or r15 is None or len(df5) < 35 or len(df15) < 35:
        return {"decision": "WAIT", "score": 0, "direction": "NEUTRAL", "regime": "INSUFFICIENT DATA",
                "reasons": [], "warnings": ["Completed 5m/15m candle history is insufficient; entry blocked."],
                "bull_points": 0, "bear_points": 0, "structure": market_structure(df5)}

    bull = 0.0
    bear = 0.0

    # V8 multi-timeframe confirmation retained, with softer weighted contributions.
    if r15.get("close", np.nan) > r15.get("ema21", np.nan) > r15.get("ema50", np.nan):
        bull += 2.0; reasons.append("15m trend: close > EMA21 > EMA50")
    elif r15.get("close", np.nan) < r15.get("ema21", np.nan) < r15.get("ema50", np.nan):
        bear += 2.0; reasons.append("15m trend: close < EMA21 < EMA50")

    if r5.get("ema9", np.nan) > r5.get("ema21", np.nan) > r5.get("ema50", np.nan) and r5.get("close", np.nan) > r5.get("ema9", np.nan):
        bull += 1.5; reasons.append("5m momentum bullish")
    elif r5.get("ema9", np.nan) < r5.get("ema21", np.nan) < r5.get("ema50", np.nan) and r5.get("close", np.nan) < r5.get("ema9", np.nan):
        bear += 1.5; reasons.append("5m momentum bearish")

    if r5.get("macd_hist", np.nan) > 0:
        bull += 0.75; reasons.append("5m MACD histogram positive")
    elif r5.get("macd_hist", np.nan) < 0:
        bear += 0.75; reasons.append("5m MACD histogram negative")

    if r5.get("supertrend_dir", 0) > 0:
        bull += 0.75; reasons.append("5m Supertrend bullish")
    elif r5.get("supertrend_dir", 0) < 0:
        bear += 0.75; reasons.append("5m Supertrend bearish")

    rsi = r5.get("rsi", np.nan)
    if np.isfinite(rsi) and 52 <= rsi <= 70:
        bull += 0.75; reasons.append(f"5m RSI supportive ({rsi:.1f})")
    elif np.isfinite(rsi) and 30 <= rsi <= 48:
        bear += 0.75; reasons.append(f"5m RSI supportive for downside ({rsi:.1f})")
    elif np.isfinite(rsi) and (rsi > 78 or rsi < 22):
        warnings.append(f"5m RSI extreme ({rsi:.1f}); avoid chasing")

    adx = r5.get("adx", np.nan)
    if np.isfinite(adx) and adx >= 20:
        if r5.get("plus_di", 0) > r5.get("minus_di", 0):
            bull += 0.75; reasons.append("ADX confirms positive directional pressure")
        elif r5.get("minus_di", 0) > r5.get("plus_di", 0):
            bear += 0.75; reasons.append("ADX confirms negative directional pressure")
    elif np.isfinite(adx):
        warnings.append(f"ADX {adx:.1f}: trend strength is weak")

    # Relative volume is supporting evidence only; many index candle feeds report zero volume.
    relative_volume = r5.get("relative_volume", np.nan)
    if np.isfinite(relative_volume) and relative_volume >= 1.5:
        if bull > bear:
            bull += 0.5; reasons.append(f"Relative volume expansion ({relative_volume:.2f}x) supports upside")
        elif bear > bull:
            bear += 0.5; reasons.append(f"Relative volume expansion ({relative_volume:.2f}x) supports downside")

    # Market structure: break of structure and liquidity sweeps from the V8 quant layer.
    structure = market_structure(df5)
    if structure["bos"] == "BULLISH":
        bull += 1.0; reasons.append("5m bullish break of structure")
    elif structure["bos"] == "BEARISH":
        bear += 1.0; reasons.append("5m bearish break of structure")
    if structure["sweep"] == "SELL_SIDE_LIQUIDITY_SWEEP":
        bull += 0.5; reasons.append("5m sell-side liquidity sweep and reclaim")
    elif structure["sweep"] == "BUY_SIDE_LIQUIDITY_SWEEP":
        bear += 0.5; reasons.append("5m buy-side liquidity sweep and rejection")

    pcr = metrics.get("pcr_oi", np.nan)
    if np.isfinite(pcr):
        if pcr >= 1.20:
            bull += 0.5; reasons.append("OI PCR leans bullish (supporting factor only)")
        elif pcr <= 0.80:
            bear += 0.5; reasons.append("OI PCR leans bearish (supporting factor only)")

    call_change = metrics.get("call_oi_change", np.nan)
    put_change = metrics.get("put_oi_change", np.nan)
    if np.isfinite(call_change) and np.isfinite(put_change):
        if put_change > 0 and put_change > call_change * 1.15:
            bull += 0.5; reasons.append("Observed put OI addition exceeds call OI addition")
        elif call_change > 0 and call_change > put_change * 1.15:
            bear += 0.5; reasons.append("Observed call OI addition exceeds put OI addition")

    call_wall, put_wall = metrics.get("call_wall"), metrics.get("put_wall")
    if call_wall and put_wall and put_wall < spot < call_wall:
        warnings.append("Spot is between observed call/put OI walls; breakout not confirmed")
    elif call_wall and spot > call_wall:
        bull += 0.5; reasons.append("Spot is above observed call OI wall")
    elif put_wall and spot < put_wall:
        bear += 0.5; reasons.append("Spot is below observed put OI wall")

    if vix is None or not np.isfinite(vix):
        warnings.append("India VIX unavailable")

    regime = market_regime(r5, vix)
    if regime == "HIGH_VOLATILITY":
        warnings.append("High-volatility regime; fresh option buying blocked")
    elif regime == "SIDEWAYS":
        warnings.append("Sideways regime; directional option buying blocked")

    if r1 is not None:
        if r1.get("ema9", np.nan) > r1.get("ema21", np.nan):
            bull += 0.25
        elif r1.get("ema9", np.nan) < r1.get("ema21", np.nan):
            bear += 0.25
    else:
        warnings.append("1m trigger candles unavailable")

    diff = bull - bear
    direction = "BULLISH" if diff > 0.75 else "BEARISH" if diff < -0.75 else "NEUTRAL"
    strength = max(bull, bear)
    score = int(min(95, max(50, round(50 + strength * 7))))
    if direction == "BULLISH" and score >= min_score:
        decision = "BUY_CALL"
    elif direction == "BEARISH" and score >= min_score:
        decision = "BUY_PUT"
    else:
        decision = "WAIT"
    if regime in ("HIGH_VOLATILITY", "SIDEWAYS", "INSUFFICIENT_DATA"):
        decision = "WAIT"
    now = pd.Timestamp.now(tz=IST)
    if not (time(9, 20) <= now.time() <= time(15, 10)):
        decision = "WAIT"
        warnings.append("Outside new-entry window (09:20–15:10 IST)")
    return {"decision": decision, "score": score, "direction": direction, "regime": regime,
            "reasons": reasons, "warnings": warnings, "bull_points": round(bull, 2),
            "bear_points": round(bear, 2), "structure": structure}
