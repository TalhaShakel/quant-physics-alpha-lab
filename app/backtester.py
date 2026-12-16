"""1-Year (2190 x 4H) and 6-Month (1095 x 4H) pure-math backtester & model selector."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from app.config import (
    BARS_1Y_4H,
    BARS_6M_4H,
    MIN_1Y_PF,
    MIN_6M_PF,
    MIN_TRADES,
    MODEL_NAMES,
    ROUND_TRIP_FEE,
    WARMUP_BARS_4H,
)
from app.physics_models import (
    PhysicsArrays,
    compute_physics_arrays,
    compute_trade_levels,
    evaluate_model_signal_at_bar,
)


@dataclass(slots=True)
class BacktestMetrics:
    model: str
    window_label: str
    bars_tested: int
    trades: int
    wins: int
    losses: int
    win_rate_pct: float
    profit_factor: float
    net_return_pct: float
    max_drawdown_pct: float
    avg_trade_pct: float


@dataclass(slots=True)
class ModelQualification:
    model: str
    passed: bool
    pf_1y: float
    pf_6m: float
    trades_1y: int
    trades_6m: int
    win_rate_1y: float
    win_rate_6m: float
    net_return_1y_pct: float
    max_drawdown_1y_pct: float
    rejection_reason: str


def run_single_model_backtest(
    pa: PhysicsArrays,
    model: str,
    start_idx: int,
    end_idx: int,
    window_label: str = "1Y",
    fee: float = ROUND_TRIP_FEE,
) -> BacktestMetrics:
    """Deterministic candle-by-candle backtest with TP1 partial+BE, TP2 partial, TP3 2.2*sigma_BV trail."""
    start_idx = max(start_idx, WARMUP_BARS_4H)
    end_idx = min(end_idx, len(pa.close))
    bars_tested = max(0, end_idx - start_idx)

    trade_returns: list[float] = []
    in_pos = False
    direction = ""
    entry = 0.0
    sl = 0.0
    tp1 = 0.0
    tp2 = 0.0
    trail_dist = 0.0
    tp1_hit = False
    tp2_hit = False
    peak_price = 0.0
    rem_weight = 1.0
    realized_gross = 0.0

    for t in range(start_idx, end_idx):
        h = float(pa.high[t])
        l = float(pa.low[t])
        c = float(pa.close[t])

        if in_pos:
            # Conservative intrabar order: check Stop Loss first before favorable targets
            if direction == "LONG":
                # Update trailing stop if TP1 already booked
                if tp1_hit:
                    if h > peak_price:
                        peak_price = h
                    trail_sl = peak_price - trail_dist
                    if trail_sl > sl:
                        sl = trail_sl

                if l <= sl:
                    realized_gross += rem_weight * ((sl - entry) / entry)
                    trade_returns.append(realized_gross - fee)
                    in_pos = False
                    continue

                if not tp1_hit and h >= tp1:
                    realized_gross += 0.40 * ((tp1 - entry) / entry)
                    rem_weight -= 0.40
                    tp1_hit = True
                    sl = max(sl, entry)  # Breakeven lock on TP1
                    peak_price = max(peak_price, h)

                if tp1_hit and not tp2_hit and h >= tp2:
                    realized_gross += 0.30 * ((tp2 - entry) / entry)
                    rem_weight -= 0.30
                    tp2_hit = True

            else:  # SHORT
                if tp1_hit:
                    if l < peak_price:
                        peak_price = l
                    trail_sl = peak_price + trail_dist
                    if trail_sl < sl:
                        sl = trail_sl

                if h >= sl:
                    realized_gross += rem_weight * ((entry - sl) / entry)
                    trade_returns.append(realized_gross - fee)
                    in_pos = False
                    continue

                if not tp1_hit and l <= tp1:
                    realized_gross += 0.40 * ((entry - tp1) / entry)
                    rem_weight -= 0.40
                    tp1_hit = True
                    sl = min(sl, entry)  # Breakeven lock on TP1
                    peak_price = min(peak_price, l)

                if tp1_hit and not tp2_hit and l <= tp2:
                    realized_gross += 0.30 * ((entry - tp2) / entry)
                    rem_weight -= 0.30
                    tp2_hit = True
            continue

        # Flat: check if signal fires on bar t close
        sig_dir = evaluate_model_signal_at_bar(pa, model, t)
        if sig_dir is not None and c > 0:
            levels = compute_trade_levels(pa, model, sig_dir, t, live_price=c)
            in_pos = True
            direction = sig_dir
            entry = c  # Executed at bar close trigger price
            sl = levels["stop_loss"]
            tp1 = levels["tp1"]
            tp2 = levels["tp2"]
            trail_dist = levels["tp3_trail_dist"]
            tp1_hit = False
            tp2_hit = False
            peak_price = c
            rem_weight = 1.0
            realized_gross = 0.0

    # Mark-to-market close any open position at end of window
    if in_pos and end_idx > 0:
        last_c = float(pa.close[end_idx - 1])
        if direction == "LONG":
            realized_gross += rem_weight * ((last_c - entry) / entry)
        else:
            realized_gross += rem_weight * ((entry - last_c) / entry)
        trade_returns.append(realized_gross - fee)

    n_trades = len(trade_returns)
    if n_trades == 0:
        return BacktestMetrics(
            model=model,
            window_label=window_label,
            bars_tested=bars_tested,
            trades=0,
            wins=0,
            losses=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            net_return_pct=0.0,
            max_drawdown_pct=0.0,
            avg_trade_pct=0.0,
        )

    wins = sum(1 for r in trade_returns if r > 0)
    losses = n_trades - wins
    gross_win = sum(r for r in trade_returns if r > 0)
    gross_loss = abs(sum(r for r in trade_returns if r < 0))
    if gross_loss > 1e-12:
        pf = gross_win / gross_loss
    elif gross_win > 0:
        pf = 9.99
    else:
        pf = 0.0

    equity = 1.0
    peak_eq = 1.0
    max_dd = 0.0
    for r in trade_returns:
        equity *= max(0.01, 1.0 + r)
        if equity > peak_eq:
            peak_eq = equity
        dd = (peak_eq - equity) / peak_eq
        if dd > max_dd:
            max_dd = dd

    net_ret_pct = (equity - 1.0) * 100.0
    avg_trade_pct = (sum(trade_returns) / n_trades) * 100.0
    win_rate_pct = (wins / n_trades) * 100.0

    return BacktestMetrics(
        model=model,
        window_label=window_label,
        bars_tested=bars_tested,
        trades=n_trades,
        wins=wins,
        losses=losses,
        win_rate_pct=round(win_rate_pct, 2),
        profit_factor=round(min(pf, 9.99), 3),
        net_return_pct=round(net_ret_pct, 2),
        max_drawdown_pct=round(max_dd * 100.0, 2),
        avg_trade_pct=round(avg_trade_pct, 3),
    )


def evaluate_coin_all_models(klines_4h: list[dict[str, float]]) -> dict[str, Any]:
    """Run 1Y (2190) and 6M (1095) backtests across all 3 models and pick single highest-PF passing model."""
    n = len(klines_4h)
    pa = compute_physics_arrays(klines_4h)

    # 1Y window: up to last 2190 bars (after warmup)
    start_1y = max(WARMUP_BARS_4H, n - BARS_1Y_4H)
    # 6M window: last 1095 bars (warmup precedes start_6m inside full array)
    start_6m = max(WARMUP_BARS_4H, n - BARS_6M_4H)

    qualifications: list[ModelQualification] = []
    passing: list[ModelQualification] = []

    for model in MODEL_NAMES:
        m1y = run_single_model_backtest(pa, model, start_1y, n, window_label="1Y")
        m6m = run_single_model_backtest(pa, model, start_6m, n, window_label="6M")

        reasons: list[str] = []
        if m1y.trades < MIN_TRADES:
            reasons.append(f"Trades {m1y.trades}<{MIN_TRADES}")
        if m1y.profit_factor < MIN_1Y_PF:
            reasons.append(f"1Y_PF {m1y.profit_factor:.2f}<{MIN_1Y_PF:.2f}")
        if m6m.profit_factor < MIN_6M_PF:
            reasons.append(f"6M_PF {m6m.profit_factor:.2f}<{MIN_6M_PF:.2f}")

        passed = len(reasons) == 0
        q = ModelQualification(
            model=model,
            passed=passed,
            pf_1y=m1y.profit_factor,
            pf_6m=m6m.profit_factor,
            trades_1y=m1y.trades,
            trades_6m=m6m.trades,
            win_rate_1y=m1y.win_rate_pct,
            win_rate_6m=m6m.win_rate_pct,
            net_return_1y_pct=m1y.net_return_pct,
            max_drawdown_1y_pct=m1y.max_drawdown_pct,
            rejection_reason="PASS" if passed else "; ".join(reasons),
        )
        qualifications.append(q)
        if passed:
            passing.append(q)

    best: ModelQualification | None = None
    if passing:
        # Assign ONLY its single highest-PF passing model (tie-break on 6M PF then trades)
        passing.sort(key=lambda x: (x.pf_1y, x.pf_6m, x.trades_1y), reverse=True)
        best = passing[0]

    # Also find the closest model for rejection telemetry
    best_overall = max(qualifications, key=lambda x: (x.pf_1y, x.pf_6m, x.trades_1y))

    return {
        "bars_available": n,
        "passed": best is not None,
        "assigned_model": best.model if best else None,
        "best_qualification": asdict(best) if best else None,
        "closest_qualification": asdict(best_overall),
        "models": [asdict(q) for q in qualifications],
        "physics_arrays": pa,
    }
