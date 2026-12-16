"""Pure-math quantitative physics and microstructure equations.

Strictly ZERO retail indicators. All signals derive exclusively from state-space
Kalman filtering, Lo-MacKinlay variance ratios, Ornstein-Uhlenbeck half-life,
Barndorff-Nielsen & Shephard bipower variation, Shannon entropy, and taker
orderflow imbalance (OFI).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from app.config import (
    BIPOWER_JUMP_SHARE_MIN,
    BIPOWER_JUMP_SIGMA_MULT,
    BIPOWER_OFI_LONG_MIN,
    BIPOWER_OFI_SHORT_MAX,
    BIPOWER_WINDOW,
    KALMAN_OU_HALF_LIFE_MAX,
    KALMAN_VR_MAX,
    KALMAN_VR_WINDOW,
    KALMAN_Z_THRESHOLD,
    SHANNON_BINS,
    SHANNON_ENTROPY_MAX,
    SHANNON_OFI_THRESHOLD,
    SHANNON_OFI_WINDOW,
    SHANNON_WINDOW,
    SL_SIGMA_MULT,
    TP1_SIGMA_MULT,
    TP2_SIGMA_MULT,
    TP3_TRAIL_SIGMA_MULT,
)

PI_OVER_2 = math.pi / 2.0
LN_2 = math.log(2.0)
LN_8 = math.log(float(SHANNON_BINS))


@dataclass(slots=True)
class PhysicsArrays:
    """Precomputed bar-by-bar pure-math series for a 4H OHLCV + taker-buy sequence."""

    close: np.ndarray
    high: np.ndarray
    low: np.ndarray
    volume: np.ndarray
    taker_buy: np.ndarray
    log_p: np.ndarray
    ret: np.ndarray

    # Shared Bipower Diffusion Volatility
    rv_24: np.ndarray
    bv_24: np.ndarray
    j_share: np.ndarray
    sigma_bv: np.ndarray          # In price units: sqrt(BV/24) * Price
    sigma_bv_ret: np.ndarray      # In log-return units: sqrt(BV/24)

    # Model 1: KALMAN_VR
    x_hat: np.ndarray
    s_var: np.ndarray
    z_kalman: np.ndarray
    vr_4: np.ndarray
    ou_half_life: np.ndarray

    # Model 2 & 3: Orderflow & Entropy
    ofi_1: np.ndarray
    ofi_6: np.ndarray
    drift_6: np.ndarray
    shannon_h: np.ndarray


def _compute_kalman_1d(log_p: np.ndarray, ret: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """1D Random-Walk State-Space Kalman Filter on log-price.

    State:       x_t = x_{t-1} + w_t,   Var(w_t) = Q_t
    Observation: y_t = x_t     + v_t,   Var(v_t) = R_t
    Innovation:  nu_t = y_t - x_{t|t-1}, S_t = P_{t|t-1} + R_t
    Z-score:     Z_kalman = nu_t / sqrt(S_t)
    """
    n = len(log_p)
    x_hat_prior = np.full(n, np.nan, dtype=np.float64)
    s_var = np.full(n, np.nan, dtype=np.float64)
    z_kalman = np.full(n, np.nan, dtype=np.float64)
    if n == 0:
        return x_hat_prior, s_var, z_kalman

    # Scale-invariant baseline variance calibrated from expanding/rolling log-return variance
    r2 = ret * ret
    x_post = float(log_p[0])
    base_var = float(np.nanmedian(r2[1:min(n, 49)])) if n > 2 else 1e-4
    if not math.isfinite(base_var) or base_var <= 1e-10:
        base_var = 1e-4
    p_post = base_var

    x_hat_prior[0] = x_post
    s_var[0] = base_var
    z_kalman[0] = 0.0

    for t in range(1, n):
        # Local variance scale from recent 48-bar window (strictly causal: uses returns up to t-1)
        if t >= 12:
            w_start = max(1, t - 48)
            local_var = float(np.mean(r2[w_start:t]))
            if not math.isfinite(local_var) or local_var <= 1e-10:
                local_var = base_var
        else:
            local_var = base_var

        q_t = 0.08 * local_var   # Process noise (state drift)
        r_t = 1.00 * local_var   # Measurement noise (microstructure dispersion)

        # Predict
        x_pred = x_post
        p_pred = p_post + q_t

        # Innovation
        nu = float(log_p[t]) - x_pred
        s_t = p_pred + r_t
        std_s = math.sqrt(max(s_t, 1e-14))

        x_hat_prior[t] = x_pred
        s_var[t] = s_t
        z_kalman[t] = nu / std_s

        # Update
        k_gain = p_pred / max(s_t, 1e-14)
        x_post = x_pred + k_gain * nu
        p_post = (1.0 - k_gain) * p_pred

    return x_hat_prior, s_var, z_kalman


def _compute_vr4_and_ou(log_p: np.ndarray, ret: np.ndarray, window: int = KALMAN_VR_WINDOW) -> tuple[np.ndarray, np.ndarray]:
    """Compute Lo-MacKinlay Variance Ratio VR(4) and OU Half-Life tau_1/2 over 48 bars."""
    n = len(log_p)
    vr_4 = np.full(n, np.nan, dtype=np.float64)
    ou_hl = np.full(n, np.inf, dtype=np.float64)
    q = 4
    if n <= window:
        return vr_4, ou_hl

    # Degrees-of-freedom factor for overlapping q-period returns in Lo-MacKinlay (1988)
    m_dof = q * (window - q + 1) * (1.0 - q / float(window))

    for t in range(window, n):
        r_win = ret[t - window + 1 : t + 1]
        mu = float(np.mean(r_win))
        var_1 = float(np.sum((r_win - mu) ** 2)) / float(window - 1)
        if var_1 > 1e-14:
            # 4-bar overlapping log returns inside the same window
            lp_win = log_p[t - window : t + 1]  # length window + 1
            r_q = lp_win[q:] - lp_win[:-q]      # length window - q + 1
            var_q = float(np.sum((r_q - q * mu) ** 2)) / m_dof
            vr_4[t] = var_q / var_1

        # Ornstein-Uhlenbeck Half-Life via AR(1) on demeaned log-price: u_t = phi * u_{t-1} + eps
        lp_ou = log_p[t - window + 1 : t + 1]
        u = lp_ou - float(np.mean(lp_ou))
        u_lag = u[:-1]
        u_cur = u[1:]
        denom = float(np.dot(u_lag, u_lag))
        if denom > 1e-14:
            phi = float(np.dot(u_cur, u_lag)) / denom
            if 0.0 < phi < 0.9999:
                ou_hl[t] = -LN_2 / math.log(phi)
            else:
                ou_hl[t] = np.inf

    return vr_4, ou_hl


def _compute_shannon_entropy(ret: np.ndarray, window: int = SHANNON_WINDOW, bins: int = SHANNON_BINS) -> np.ndarray:
    """Normalized 8-bin Shannon Entropy H = -sum(p * ln(p)) / ln(8) over 36 bars."""
    n = len(ret)
    h_arr = np.full(n, np.nan, dtype=np.float64)
    if n <= window:
        return h_arr

    log_bins = math.log(float(bins))
    for t in range(window, n):
        w = ret[t - window + 1 : t + 1]
        lo = float(np.min(w))
        hi = float(np.max(w))
        if hi - lo <= 1e-14:
            h_arr[t] = 0.0
            continue
        counts, _ = np.histogram(w, bins=bins, range=(lo, hi))
        probs = counts[counts > 0].astype(np.float64) / float(window)
        h_val = -float(np.sum(probs * np.log(probs))) / log_bins
        h_arr[t] = max(0.0, min(1.0, h_val))

    return h_arr


def compute_physics_arrays(klines: list[dict[str, float]]) -> PhysicsArrays:
    """Compute all pure-math physics & microstructure arrays from Binance 4H klines."""
    n = len(klines)
    close = np.array([float(k["close"]) for k in klines], dtype=np.float64)
    high = np.array([float(k["high"]) for k in klines], dtype=np.float64)
    low = np.array([float(k["low"]) for k in klines], dtype=np.float64)
    volume = np.array([float(k["volume"]) for k in klines], dtype=np.float64)
    taker_buy = np.array([float(k["taker_buy_base"]) for k in klines], dtype=np.float64)

    safe_close = np.maximum(close, 1e-12)
    log_p = np.log(safe_close)
    ret = np.zeros(n, dtype=np.float64)
    if n > 1:
        ret[1:] = np.diff(log_p)

    # Realized Variance RV & Bipower Variation BV over 24 bars
    rv_24 = np.full(n, np.nan, dtype=np.float64)
    bv_24 = np.full(n, np.nan, dtype=np.float64)
    j_share = np.full(n, np.nan, dtype=np.float64)
    sigma_bv_ret = np.full(n, np.nan, dtype=np.float64)
    sigma_bv = np.full(n, np.nan, dtype=np.float64)

    abs_ret = np.abs(ret)
    r2 = ret * ret
    adj_prod = np.zeros(n, dtype=np.float64)
    if n > 1:
        adj_prod[1:] = abs_ret[1:] * abs_ret[:-1]

    for t in range(BIPOWER_WINDOW, n):
        rv = float(np.sum(r2[t - BIPOWER_WINDOW + 1 : t + 1]))
        bv = PI_OVER_2 * float(np.sum(adj_prod[t - BIPOWER_WINDOW + 2 : t + 1]))
        rv_24[t] = rv
        bv_24[t] = bv
        if rv > 1e-14:
            j_share[t] = max(0.0, rv - bv) / rv
        else:
            j_share[t] = 0.0
        sig_ret = math.sqrt(max(bv, 0.0) / float(BIPOWER_WINDOW))
        # Numerical floor so zero-vol flat ticks don't collapse SL/TP to entry
        sig_ret = max(sig_ret, 0.002)
        sigma_bv_ret[t] = sig_ret
        sigma_bv[t] = sig_ret * close[t]

    # Model 1: Kalman + VR(4) + OU Half-Life
    x_hat, s_var, z_kalman = _compute_kalman_1d(log_p, ret)
    vr_4, ou_half_life = _compute_vr4_and_ou(log_p, ret, KALMAN_VR_WINDOW)

    # Taker Orderflow Imbalance: OFI_1 and OFI_6
    signed_vol = 2.0 * taker_buy - volume
    ofi_1 = np.where(volume > 1e-12, signed_vol / np.maximum(volume, 1e-12), 0.0)
    ofi_1 = np.clip(ofi_1, -1.0, 1.0)

    ofi_6 = np.full(n, np.nan, dtype=np.float64)
    drift_6 = np.full(n, np.nan, dtype=np.float64)
    for t in range(SHANNON_OFI_WINDOW, n):
        v_sum = float(np.sum(volume[t - SHANNON_OFI_WINDOW + 1 : t + 1]))
        sv_sum = float(np.sum(signed_vol[t - SHANNON_OFI_WINDOW + 1 : t + 1]))
        ofi_6[t] = max(-1.0, min(1.0, sv_sum / v_sum)) if v_sum > 1e-12 else 0.0
        drift_6[t] = log_p[t] - log_p[t - SHANNON_OFI_WINDOW]

    # Model 3: Normalized 8-bin Shannon Entropy over 36 bars
    shannon_h = _compute_shannon_entropy(ret, SHANNON_WINDOW, SHANNON_BINS)

    return PhysicsArrays(
        close=close,
        high=high,
        low=low,
        volume=volume,
        taker_buy=taker_buy,
        log_p=log_p,
        ret=ret,
        rv_24=rv_24,
        bv_24=bv_24,
        j_share=j_share,
        sigma_bv=sigma_bv,
        sigma_bv_ret=sigma_bv_ret,
        x_hat=x_hat,
        s_var=s_var,
        z_kalman=z_kalman,
        vr_4=vr_4,
        ou_half_life=ou_half_life,
        ofi_1=ofi_1,
        ofi_6=ofi_6,
        drift_6=drift_6,
        shannon_h=shannon_h,
    )


def evaluate_model_signal_at_bar(pa: PhysicsArrays, model: str, t: int) -> str | None:
    """Return 'LONG', 'SHORT', or None for the specified pure-math model at bar index t."""
    if model == "KALMAN_VR":
        vr = pa.vr_4[t]
        hl = pa.ou_half_life[t]
        z = pa.z_kalman[t]
        if not (math.isfinite(vr) and math.isfinite(hl) and math.isfinite(z)):
            return None
        if vr < KALMAN_VR_MAX and hl <= KALMAN_OU_HALF_LIFE_MAX:
            if z >= KALMAN_Z_THRESHOLD:
                return "SHORT"
            if z <= -KALMAN_Z_THRESHOLD:
                return "LONG"
        return None

    if model == "BIPOWER_JUMP":
        js = pa.j_share[t]
        sig_ret = pa.sigma_bv_ret[t]
        r_t = pa.ret[t]
        ofi = pa.ofi_1[t]
        if not (math.isfinite(js) and math.isfinite(sig_ret) and math.isfinite(ofi)):
            return None
        if js >= BIPOWER_JUMP_SHARE_MIN and abs(r_t) >= BIPOWER_JUMP_SIGMA_MULT * sig_ret:
            if r_t > 0.0 and ofi < BIPOWER_OFI_SHORT_MAX:
                return "SHORT"
            if r_t < 0.0 and ofi > BIPOWER_OFI_LONG_MIN:
                return "LONG"
        return None

    if model == "SHANNON_OFI":
        h = pa.shannon_h[t]
        o6 = pa.ofi_6[t]
        d6 = pa.drift_6[t]
        if not (math.isfinite(h) and math.isfinite(o6) and math.isfinite(d6)):
            return None
        if h <= SHANNON_ENTROPY_MAX:
            if o6 >= SHANNON_OFI_THRESHOLD and d6 > 0.0:
                return "LONG"
            if o6 <= -SHANNON_OFI_THRESHOLD and d6 < 0.0:
                return "SHORT"
        return None

    raise ValueError(f"Unknown physics model: {model}")


def compute_trade_levels(
    pa: PhysicsArrays,
    model: str,
    direction: str,
    t: int,
    live_price: float | None = None,
) -> dict[str, float]:
    """Compute exact Entry, SL, TP1, TP2, and TP3 trailing distance in sigma_BV units."""
    price = float(live_price) if live_price is not None and live_price > 0 else float(pa.close[t])
    sig = float(pa.sigma_bv[t]) if math.isfinite(pa.sigma_bv[t]) and pa.sigma_bv[t] > 0 else 0.01 * price

    # Entry: exact trigger price, or Kalman extreme exp(x_hat +/- 2.0*sqrt(S_t)) for reversion
    entry = price
    kalman_fair = None
    if model == "KALMAN_VR" and math.isfinite(pa.x_hat[t]) and math.isfinite(pa.s_var[t]):
        std_s = math.sqrt(max(float(pa.s_var[t]), 1e-14))
        kalman_fair = math.exp(float(pa.x_hat[t]))
        kalman_short_ext = math.exp(float(pa.x_hat[t]) + KALMAN_Z_THRESHOLD * std_s)
        kalman_long_ext = math.exp(float(pa.x_hat[t]) - KALMAN_Z_THRESHOLD * std_s)
        if direction == "SHORT":
            entry = max(price, kalman_short_ext) if price < kalman_short_ext else price
        else:
            entry = min(price, kalman_long_ext) if price > kalman_long_ext else price

    if direction == "LONG":
        sl = max(entry - SL_SIGMA_MULT * sig, entry * 0.05)
        tp1 = entry + TP1_SIGMA_MULT * sig
        default_tp2 = entry + TP2_SIGMA_MULT * sig
        tp2 = kalman_fair if (model == "KALMAN_VR" and kalman_fair and kalman_fair > tp1) else default_tp2
    else:
        sl = entry + SL_SIGMA_MULT * sig
        tp1 = max(entry - TP1_SIGMA_MULT * sig, entry * 0.05)
        default_tp2 = max(entry - TP2_SIGMA_MULT * sig, entry * 0.05)
        tp2 = kalman_fair if (model == "KALMAN_VR" and kalman_fair and kalman_fair < tp1) else default_tp2

    tp3_trail_dist = TP3_TRAIL_SIGMA_MULT * sig
    return {
        "entry": round(entry, 8),
        "stop_loss": round(sl, 8),
        "tp1": round(tp1, 8),
        "tp2": round(tp2, 8),
        "tp3_trail_dist": round(tp3_trail_dist, 8),
        "sigma_bv": round(sig, 8),
    }


def compute_15m_ofi(klines_15m: list[dict[str, float]], lookback: int = 4) -> float:
    """Compute closed-candle 15m Taker Orderflow Imbalance over the last `lookback` closed bars."""
    if not klines_15m:
        return 0.0
    # Drop the still-forming last candle if we have more than lookback bars
    closed = klines_15m[:-1] if len(klines_15m) > lookback else klines_15m
    recent = closed[-lookback:]
    total_vol = sum(float(k["volume"]) for k in recent)
    if total_vol <= 1e-12:
        return 0.0
    signed = sum(2.0 * float(k["taker_buy_base"]) - float(k["volume"]) for k in recent)
    return max(-1.0, min(1.0, signed / total_vol))


def compute_btc_beta_residual(coin_ret: np.ndarray, btc_ret: np.ndarray, window: int = 48) -> dict[str, float]:
    """Compute OLS beta vs BTC and latest idiosyncratic residual return & z-score."""
    n = min(len(coin_ret), len(btc_ret))
    if n < 12:
        return {"beta": 1.0, "residual": 0.0, "residual_z": 0.0}
    w = min(window, n)
    c = coin_ret[-w:]
    b = btc_ret[-w:]
    var_b = float(np.var(b))
    if var_b <= 1e-14:
        return {"beta": 0.0, "residual": float(c[-1]), "residual_z": 0.0}
    cov_cb = float(np.cov(c, b, ddof=0)[0, 1])
    beta = cov_cb / var_b
    residuals = c - beta * b
    res_std = float(np.std(residuals))
    latest_res = float(residuals[-1])
    res_z = latest_res / res_std if res_std > 1e-12 else 0.0
    return {
        "beta": round(beta, 4),
        "residual": round(latest_res, 6),
        "residual_z": round(res_z, 3),
    }


def extract_latest_metrics(pa: PhysicsArrays, t: int | None = None) -> dict[str, Any]:
    """Extract clean, JSON-serializable physics readouts for the latest bar."""
    idx = (len(pa.close) - 1) if t is None else t
    if idx < 0 or len(pa.close) == 0:
        return {}

    def _safe(val: float, digits: int = 4) -> float | None:
        return round(float(val), digits) if math.isfinite(float(val)) else None

    return {
        "close": _safe(pa.close[idx], 8),
        "ret_4h_pct": _safe(pa.ret[idx] * 100.0, 3),
        "sigma_bv": _safe(pa.sigma_bv[idx], 8),
        "sigma_bv_pct": _safe(pa.sigma_bv_ret[idx] * 100.0, 3),
        "z_kalman": _safe(pa.z_kalman[idx], 3),
        "kalman_fair": _safe(math.exp(pa.x_hat[idx]), 8) if math.isfinite(pa.x_hat[idx]) else None,
        "vr_4": _safe(pa.vr_4[idx], 3),
        "ou_half_life": _safe(pa.ou_half_life[idx], 2),
        "j_share": _safe(pa.j_share[idx], 3),
        "ofi_1": _safe(pa.ofi_1[idx], 3),
        "ofi_6": _safe(pa.ofi_6[idx], 3),
        "drift_6_pct": _safe(pa.drift_6[idx] * 100.0, 3),
        "shannon_h": _safe(pa.shannon_h[idx], 3),
    }
