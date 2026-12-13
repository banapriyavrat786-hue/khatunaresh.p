from __future__ import annotations

import hashlib
from datetime import datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def choose_contract(chain: pd.DataFrame, decision: str, atm: float, max_spread_pct: float):
    """Select ATM CE/PE with a valid quote; do not silently treat missing depth as zero spread."""
    if chain is None or chain.empty or decision not in ("BUY_CALL", "BUY_PUT"):
        return None, "No eligible signal/chain"
    option_type = "CE" if decision == "BUY_CALL" else "PE"
    rows = chain[chain.option_type == option_type].copy()
    if rows.empty:
        return None, f"No {option_type} contract in selected expiry"
    rows["distance"] = (pd.to_numeric(rows["strike"], errors="coerce") - float(atm)).abs()
    rows = rows.sort_values("distance")
    for _, row in rows.iterrows():
        ltp = _f(row.get("ltp"))
        bid = _f(row.get("bid"))
        ask = _f(row.get("ask"))
        spread = _f(row.get("spread_pct"))
        if not np.isfinite(ltp) or ltp <= 0:
            continue
        if np.isfinite(bid) and np.isfinite(ask) and ask >= bid > 0:
            if np.isfinite(spread) and spread <= max_spread_pct:
                return row.to_dict(), "Entry at ask; exit at bid"
        # LTP fallback is permitted only when spread depth is missing, with visible warning.
        if not np.isfinite(bid) or not np.isfinite(ask):
            return row.to_dict(), "LTP fallback (bid/ask depth unavailable)"
    return None, f"No {option_type} contract passed spread/quote checks"


def make_paper_trade(index_key: str, exchange_segment: str, contract: dict, decision: str,
                     score: float, reason: str, virtual_capital: float, risk_pct: float,
                     stop_pct: float, target_pct: float, max_lots: int, fee_per_order: float,
                     fill_mode: str) -> dict:
    entry_ask = _f(contract.get("ask"))
    entry = entry_ask if np.isfinite(entry_ask) and entry_ask > 0 else _f(contract.get("ltp"))
    bid = _f(contract.get("bid"))
    lot_size = int(_f(contract.get("lot_size"), 0))
    if lot_size <= 0:
        raise ValueError("Lot size is missing/invalid in Angel One's current contract master. No trade opened.")
    if not np.isfinite(entry) or entry <= 0:
        raise ValueError("Invalid entry quote.")
    if stop_pct <= 0 or target_pct <= 0 or risk_pct <= 0:
        raise ValueError("Risk, stop and target percentages must be positive.")
    stop = entry * (1 - stop_pct / 100.0)
    target = entry * (1 + target_pct / 100.0)
    risk_budget = float(virtual_capital) * float(risk_pct) / 100.0
    risk_per_lot = (entry - stop) * lot_size + (2.0 * float(fee_per_order))
    lots_by_risk = int(risk_budget // risk_per_lot) if risk_per_lot > 0 else 0
    lots_by_capital = int(float(virtual_capital) // (entry * lot_size + float(fee_per_order))) if entry * lot_size > 0 else 0
    lots = min(int(max_lots), lots_by_risk, lots_by_capital)
    if lots < 1:
        raise ValueError(
            f"One lot exceeds the risk/capital cap. Risk budget ₹{risk_budget:,.0f}; "
            f"estimated one-lot stop risk ₹{risk_per_lot:,.0f}; one-lot premium ₹{entry*lot_size:,.0f}."
        )
    qty = lots * lot_size
    now = datetime.now(IST)
    contract_symbol = str(contract.get("symbol", ""))
    token = str(contract.get("token", ""))
    bucket = f"{now.hour:02d}-{(now.minute // 15) * 15:02d}"
    tag_raw = f"{index_key}|{contract_symbol}|{decision}|{now.date()}|{bucket}|{int(score)}"
    tag = hashlib.sha256(tag_raw.encode("utf-8")).hexdigest()[:32]
    return {
        "client_tag": tag, "idx": index_key, "exchange_segment": exchange_segment,
        "symbol": contract_symbol, "token": token, "side": decision,
        "lot_size": lot_size, "lots": lots, "qty": qty, "entry": float(entry),
        "entry_bid": bid if np.isfinite(bid) else None,
        "entry_ask": entry_ask if np.isfinite(entry_ask) else None,
        "sl": float(stop), "target": float(target), "trail_sl": float(stop),
        "high_water": float(entry), "current_ltp": float(entry), "current_pnl": 0.0,
        "fees": float(fee_per_order), "fee_per_order": float(fee_per_order),
        "score": float(score), "reason": reason, "fill_mode": fill_mode,
        "opened_at": now.isoformat(timespec="seconds"),
    }


def monitor_position(store, trade: dict, quote: dict | None, trail_activation_pct: float = 20.0,
                     trail_gap_pct: float = 12.0, fee_per_order: float = 20.0):
    """Update one open virtual position from an actual quote; no broker order is sent."""
    if not quote:
        return "NO_QUOTE"
    ltp = _f(quote.get("ltp"))
    bid = _f(quote.get("bid"))
    # Conservative exit simulation uses bid when available; otherwise marks LTP fallback.
    exit_mark = bid if np.isfinite(bid) and bid > 0 else ltp
    if not np.isfinite(exit_mark) or exit_mark <= 0:
        return "INVALID_QUOTE"
    high = max(float(trade.get("high_water") or trade["entry"]), ltp if np.isfinite(ltp) else exit_mark)
    current_stop = float(trade.get("trail_sl") or trade["sl"])
    activation = float(trade["entry"]) * (1 + trail_activation_pct / 100.0)
    if high >= activation:
        current_stop = max(current_stop, high * (1 - trail_gap_pct / 100.0))
    mark = exit_mark
    gross_mark_pnl = (mark - float(trade["entry"])) * int(trade["qty"])
    open_fee = float(trade.get("fees") or 0)
    net_mark_pnl = gross_mark_pnl - open_fee
    store.update_open_trade(int(trade["id"]), float(ltp if np.isfinite(ltp) else mark), net_mark_pnl, high, current_stop)

    reason = None
    now = datetime.now(IST).time()
    if mark <= current_stop:
        reason = "TRAIL_SL" if current_stop > float(trade["sl"]) else "STOP_LOSS"
    elif mark >= float(trade["target"]):
        reason = "TARGET"
    elif now >= time(15, 20):
        reason = "EOD_EXIT"
    if reason:
        store.close_trade(int(trade["id"]), float(mark), reason)
        return reason
    return "OPEN"


def _f(value, default=np.nan):
    try:
        out = float(value)
        return out if np.isfinite(out) else default
    except (TypeError, ValueError):
        return default
