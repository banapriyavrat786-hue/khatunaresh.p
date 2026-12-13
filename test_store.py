from core.store import Store


def _trade(tag="test-tag"):
    return {
        "client_tag": tag, "idx": "NIFTY", "exchange_segment": "NFO", "symbol": "NIFTYTESTCE",
        "token": "999", "side": "BUY_CALL", "lot_size": 25, "lots": 1, "qty": 25,
        "entry": 100.0, "entry_bid": 99.0, "entry_ask": 101.0, "sl": 75.0,
        "target": 140.0, "trail_sl": 75.0, "high_water": 100.0, "current_ltp": 100.0,
        "current_pnl": 0.0, "fees": 20.0, "fee_per_order": 20.0,
        "score": 80, "reason": "unit test", "fill_mode": "ask", "opened_at": "2026-01-01T10:00:00+05:30",
    }


def test_store_idempotency_and_close(tmp_path):
    db = tmp_path / "grk_test.sqlite3"
    store = Store(url=f"sqlite:///{db}")
    trade = _trade()
    first_id = store.open_trade(trade)
    second_id = store.open_trade(trade)
    assert first_id == second_id
    assert len(store.get_open_trades("NIFTY")) == 1
    store.close_trade(first_id, 120.0, "TARGET", fee_per_order=20.0)
    assert store.get_open_trade("NIFTY") is None
    history = store.history()
    assert len(history) == 1
    assert history.iloc[0]["status"] == "CLOSED"
    assert history.iloc[0]["net_pnl"] == 460.0  # (120-100)*25 - 40 fees
