from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from core.indicators import enrich_candles
from core.options import bs_price_greeks, implied_vol_and_greeks, option_metrics
from core.paper import make_paper_trade


def test_black_scholes_call_put_greeks_are_bounded():
    call = bs_price_greeks(spot=22000, strike=22000, years=0.04, rate=0.07, sigma=0.20, option_type="CE")
    put = bs_price_greeks(spot=22000, strike=22000, years=0.04, rate=0.07, sigma=0.20, option_type="PE")
    assert call[0] > 0 and put[0] > 0
    assert 0 <= call[1] <= 1
    assert -1 <= put[1] <= 0
    assert call[2] > 0 and put[2] > 0


def test_implied_vol_round_trip_is_model_estimate():
    theoretical = bs_price_greeks(22000, 22000, 0.05, 0.07, 0.22, "CE")[0]
    iv, delta, gamma, theta, vega = implied_vol_and_greeks(22000, 22000, 0.05, theoretical, "CE")
    assert 21.5 <= iv <= 22.5
    assert 0 < delta < 1 and gamma > 0 and vega > 0


def test_indicators_do_not_invent_vwap_when_volume_is_zero():
    n = 90
    close = np.linspace(100, 120, n)
    frame = pd.DataFrame({
        "time": pd.date_range("2026-01-01 09:15", periods=n, freq="5min"),
        "open": close - 0.2, "high": close + 0.5, "low": close - 0.5,
        "close": close, "volume": np.zeros(n),
    })
    out = enrich_candles(frame)
    assert "ema21" in out and "rsi" in out and "adx" in out and "supertrend" in out
    assert out["vwap"].isna().all()
    assert out["atr"].notna().any()


def test_option_metrics_calculate_pcr_walls_and_max_pain():
    chain = pd.DataFrame([
        {"strike": 100, "option_type": "CE", "openInterest": 10, "volume": 20, "ltp": 5, "gamma": .01, "lot_size": 10, "iv": 20},
        {"strike": 100, "option_type": "PE", "openInterest": 30, "volume": 40, "ltp": 6, "gamma": .01, "lot_size": 10, "iv": 22},
        {"strike": 110, "option_type": "CE", "openInterest": 40, "volume": 20, "ltp": 4, "gamma": .01, "lot_size": 10, "iv": 19},
        {"strike": 110, "option_type": "PE", "openInterest": 10, "volume": 10, "ltp": 7, "gamma": .01, "lot_size": 10, "iv": 21},
    ])
    m = option_metrics(chain, 105)
    assert m["pcr_oi"] == 0.8
    assert m["call_wall"] == 110
    assert m["put_wall"] == 100
    assert m["max_pain"] in (100.0, 110.0)
    assert np.isfinite(m["estimated_gex"])


def test_paper_sizing_respects_lot_and_risk_budget():
    contract = {"symbol": "NIFTYTESTCE", "token": "123", "lot_size": 25,
                "ltp": 100, "bid": 99, "ask": 101}
    trade = make_paper_trade("NIFTY", "NFO", contract, "BUY_CALL", 80, "test",
                             virtual_capital=100000, risk_pct=1.0, stop_pct=20,
                             target_pct=40, max_lots=2, fee_per_order=20,
                             fill_mode="ask")
    assert trade["entry"] == 101
    assert trade["qty"] == trade["lot_size"] * trade["lots"]
    assert trade["lots"] >= 1
    assert (trade["entry"] - trade["sl"]) * trade["qty"] <= 1000


def test_option_chain_keeps_unfetched_contract_rows_visible():
    from core.data import normalize_option_quotes
    contracts = pd.DataFrame([{
        "symbol": "NIFTYTESTCE", "token": "123", "lot_size": 65,
        "strike": 22000.0, "option_type": "CE", "expiry": "29DEC2026",
    }])
    out = normalize_option_quotes(contracts, pd.DataFrame())
    assert len(out) == 1
    assert out.iloc[0]["quote_status"] == "NO_QUOTE"
    assert pd.isna(out.iloc[0]["ltp"])


def test_market_structure_detects_bos_and_sweep():
    from core.strategy import market_structure
    frame = pd.DataFrame({
        "high": [101.0] * 24 + [103.0],
        "low": [99.0] * 24 + [100.0],
        "close": [100.0] * 24 + [102.0],
        "ema9": [100.0] * 25, "ema21": [99.9] * 25, "ema50": [99.8] * 25,
    })
    result = market_structure(frame)
    assert result["bos"] == "BULLISH"
    assert result["bias"] == "BULLISH"
