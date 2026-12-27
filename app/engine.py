"""15-Minute Auto-Discovery Engine, 60s Live Monitor, Trade Lock, and Flight Recorder."""

from __future__ import annotations

import asyncio
import datetime
import math
import time
from typing import Any

import numpy as np

from app.backtester import evaluate_coin_all_models
from app.binance_client import BinanceVisionClient
from app.config import (
    APP_NAME,
    APP_VERSION,
    BIPOWER_JUMP_SHARE_MIN,
    DISCOVERY_INTERVAL_SEC,
    FAILED_COOLDOWN_SEC,
    FUNDING_CROWDING_LIMIT,
    KALMAN_OU_HALF_LIFE_MAX,
    KALMAN_VR_MAX,
    KALMAN_Z_THRESHOLD,
    MAX_24H_SPIKE_PCT,
    MAX_ACTIVE_SLOTS,
    MAX_EVAL_PER_TICK,
    MIN_24H_VOLUME_USD,
    MIN_CONFIRMATIONS_TO_OPEN,
    MISSED_COOLDOWN_SEC,
    PORT,
    ROUND_TRIP_FEE,
    SHANNON_ENTROPY_MAX,
    STABLECOIN_BASES,
)
from app.db import Database
from app.whatsapp_client import (
    WhatsAppBridgeClient,
    format_tp_hit_msg,
    format_trade_close_msg,
    format_trade_open_msg,
    format_universe_update_msg,
)
from app.physics_models import (
    compute_15m_ofi,
    compute_btc_beta_residual,
    compute_physics_arrays,
    compute_trade_levels,
    evaluate_model_signal_at_bar,
    extract_latest_metrics,
)


def is_stablecoin_pair(symbol: str) -> bool:
    if not symbol.endswith("USDT"):
        return True
    base = symbol[:-4]
    return base in STABLECOIN_BASES


def is_tokenized_stock_pair(symbol: str) -> bool:
    """Detect Binance *BUSDT tokenized stock symbols (e.g. GOOGLBUSDT, AAPLBUSDT)."""
    if not symbol.endswith("BUSDT"):
        return False
    # Exclude normal crypto bases that naturally end in B like BNB, SHIB, ARB, CRV, etc.
    known_crypto_b = {"BNBUSDT", "SHIBUSDT", "ARBUSDT", "CYBERUSDT", "MOBUSDT", "AMBUSDT", "VIBUSDT", "SNTUSDT", "XDBUSDT"}
    return symbol not in known_crypto_b and len(symbol) >= 8


def _fmt_price(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "-"
    if val >= 1000:
        return f"{val:,.2f}"
    if val >= 1:
        return f"{val:.4f}"
    return f"{val:.6f}"


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


class QuantPhysicsEngine:
    """Coordinates 15m auto-discovery, 60s live tracking, strict trade locking, and Flight Recorder."""

    def __init__(self, db: Database, client: BinanceVisionClient, wa_client: WhatsAppBridgeClient | None = None) -> None:
        self.db = db
        self.client = client
        self.wa_client = wa_client
        self.started_at: float = time.time()
        self.last_live_scan_at: float | None = None
        self.last_live_scan_duration: float = 0.0
        self.next_discovery_at: float = time.time() + DISCOVERY_INTERVAL_SEC
        self._discovery_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self.is_discovering: bool = False
        self.is_scanning: bool = False


    def _wa_notify_bg(self, message: str) -> None:
        """Fire-and-forget WhatsApp alert with zero rate limits; never blocks trading loop."""
        if self.wa_client is None:
            return
        if self.db.get_setting("wa_enabled", "true").lower() != "true":
            return
        target_type = self.db.get_setting("wa_target_type", "self")
        target_value = self.db.get_setting("wa_target_value", "")

        async def _send() -> None:
            try:
                await self.wa_client.send_message(message, target_type=target_type, target_value=target_value)
            except Exception:
                # Bridge offline or not scanned yet — silently ignore so core engine stays HEALTHY
                pass

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_send())
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # 1. 15-MINUTE AUTO-DISCOVERY ENGINE
    # ------------------------------------------------------------------
    async def run_discovery_tick(self) -> dict[str, Any]:
        """Scan all Binance Vision $5M+ USDT pairs, evaluate up to 25 untried coins, add top-PF."""
        async with self._discovery_lock:
            self.is_discovering = True
            started = time.time()
            try:
                tickers = await self.client.fetch_24h_tickers()
            except Exception as exc:
                self.db.log_error("discovery.tickers", f"Failed to fetch 24h tickers: {exc}")
                self.is_discovering = False
                self.next_discovery_at = time.time() + DISCOVERY_INTERVAL_SEC
                raise

            funding_map: dict[str, float] = {}
            if hasattr(self.client, "fetch_all_funding_rates"):
                funding_map = await self.client.fetch_all_funding_rates()
            exclude_tokenized = self.db.get_setting("exclude_tokenized_stocks", "true").lower() == "true"
            active_coins = self.db.list_active_coins()
            active_symbols = {c["symbol"] for c in active_coins}
            cooldowns = self.db.get_active_cooldowns(now=started)

            total_5m_pairs = 0
            skipped_active = 0
            skipped_spike = 0
            skipped_failed_cd = 0
            skipped_missed_cd = 0
            skipped_filtered = 0
            skipped_funding = 0

            candidates: list[dict[str, Any]] = []
            for tk in tickers:
                sym = str(tk.get("symbol", "")).upper()
                if not sym.endswith("USDT"):
                    continue
                try:
                    qvol = float(tk.get("quoteVolume", 0.0))
                    chg_pct = float(tk.get("priceChangePercent", 0.0))
                    last_px = float(tk.get("lastPrice", 0.0))
                except (TypeError, ValueError):
                    continue

                if qvol < MIN_24H_VOLUME_USD or last_px <= 0:
                    continue
                total_5m_pairs += 1

                if is_stablecoin_pair(sym):
                    skipped_filtered += 1
                    continue

                tokenized = is_tokenized_stock_pair(sym)
                if tokenized and exclude_tokenized:
                    skipped_filtered += 1
                    continue

                if sym in active_symbols:
                    skipped_active += 1
                    continue

                if abs(chg_pct) >= MAX_24H_SPIKE_PCT:
                    skipped_spike += 1
                    continue

                f_rate = funding_map.get(sym)
                if f_rate is not None and abs(f_rate) >= FUNDING_CROWDING_LIMIT:
                    skipped_funding += 1
                    continue

                cd = cooldowns.get(sym)
                if cd:
                    if cd["reason"] == "MISSED_TP1":
                        skipped_missed_cd += 1
                    else:
                        skipped_failed_cd += 1
                    continue

                candidates.append(
                    {
                        "symbol": sym,
                        "quote_volume": qvol,
                        "change_pct": chg_pct,
                        "last_price": last_px,
                        "is_tokenized_stock": tokenized,
                    }
                )

            # Prioritize highest liquidity untried pairs, up to MAX_EVAL_PER_TICK (25)
            candidates.sort(key=lambda x: x["quote_volume"], reverse=True)
            batch = candidates[:MAX_EVAL_PER_TICK]

            passing_candidates: list[dict[str, Any]] = []
            rejected_records: list[dict[str, Any]] = []
            evaluated_count = 0

            for cand in batch:
                sym = cand["symbol"]
                try:
                    klines_4h = await self.client.fetch_4h_history(sym)
                    if len(klines_4h) < 120:
                        rejected_records.append(
                            {
                                "symbol": sym,
                                "best_model": "NONE",
                                "pf_1y": 0.0,
                                "pf_6m": 0.0,
                                "trades_1y": 0,
                                "reason": f"Insufficient 4H history ({len(klines_4h)} bars)",
                                "models": [],
                            }
                        )
                        self.db.set_cooldown(sym, "FAILED", FAILED_COOLDOWN_SEC, {"reason": "insufficient_history"})
                        evaluated_count += 1
                        continue

                    result = evaluate_coin_all_models(klines_4h)
                    evaluated_count += 1

                    if result["passed"]:
                        passing_candidates.append(
                            {
                                "symbol": sym,
                                "is_tokenized_stock": cand["is_tokenized_stock"],
                                "last_price": cand["last_price"],
                                "eval": result,
                            }
                        )
                    else:
                        closest = result["closest_qualification"]
                        rejected_records.append(
                            {
                                "symbol": sym,
                                "best_model": closest["model"],
                                "pf_1y": closest["pf_1y"],
                                "pf_6m": closest["pf_6m"],
                                "trades_1y": closest["trades_1y"],
                                "reason": closest["rejection_reason"],
                                "models": [
                                    {
                                        "model": m["model"],
                                        "pf_1y": m["pf_1y"],
                                        "pf_6m": m["pf_6m"],
                                        "trades_1y": m["trades_1y"],
                                        "reason": m["rejection_reason"],
                                    }
                                    for m in result["models"]
                                ],
                            }
                        )
                        self.db.set_cooldown(
                            sym,
                            "FAILED",
                            FAILED_COOLDOWN_SEC,
                            {"closest": closest},
                        )
                except Exception as exc:
                    self.db.log_error("discovery.evaluate", f"{sym}: {exc}")

            # Rank passing candidates by highest 1Y PF and fill remaining active slots (up to 20)
            passing_candidates.sort(
                key=lambda x: (
                    x["eval"]["best_qualification"]["pf_1y"],
                    x["eval"]["best_qualification"]["pf_6m"],
                ),
                reverse=True,
            )
            open_slots = max(0, MAX_ACTIVE_SLOTS - len(active_coins))
            added_symbols: list[dict[str, Any]] = []

            for item in passing_candidates[:open_slots]:
                sym = item["symbol"]
                best = item["eval"]["best_qualification"]
                pa = item["eval"]["physics_arrays"]
                latest_idx = len(pa.close) - 1
                sig_dir = evaluate_model_signal_at_bar(pa, best["model"], latest_idx)
                live_px = item["last_price"]
                levels = compute_trade_levels(
                    pa,
                    best["model"],
                    sig_dir or ("SHORT" if pa.z_kalman[latest_idx] >= 0 else "LONG"),
                    latest_idx,
                    live_price=live_px,
                )
                metrics = extract_latest_metrics(pa, latest_idx)
                self.db.upsert_active_coin(
                    {
                        "symbol": sym,
                        "assigned_model": best["model"],
                        "pf_1y": best["pf_1y"],
                        "pf_6m": best["pf_6m"],
                        "trades_1y": best["trades_1y"],
                        "trades_6m": best["trades_6m"],
                        "win_rate_1y": best["win_rate_1y"],
                        "is_tokenized_stock": item["is_tokenized_stock"],
                        "status": "WATCHING",
                        "direction": sig_dir,
                        "is_locked": False,
                        "entry_price": levels["entry"],
                        "stop_loss": levels["stop_loss"],
                        "initial_stop_loss": levels["stop_loss"],
                        "tp1": levels["tp1"],
                        "tp2": levels["tp2"],
                        "tp3_trail_dist": levels["tp3_trail_dist"],
                        "live_price": live_px,
                        "sigma_bv": levels["sigma_bv"],
                        "confirmations_pct": 0,
                        "confirmations": [],
                        "gate_state": "QUALIFIED",
                        "status_reason": f"Newly qualified ({best['model']} 1Y PF {best['pf_1y']:.2f}); awaiting live scan",
                        "metrics": metrics,
                    }
                )
                tag_note = " [TOKENIZED STOCK]" if item["is_tokenized_stock"] else ""
                self.db.log_universe_event(
                    "ADDED",
                    sym,
                    f"Added via {best['model']}{tag_note} (1Y PF={best['pf_1y']:.2f}, 6M PF={best['pf_6m']:.2f}, Trades={best['trades_1y']})",
                    model=best["model"],
                )
                self._wa_notify_bg(
                    format_universe_update_msg(
                        "ADDED",
                        sym,
                        best["model"],
                        f"Qualified via {best['model']}{tag_note} | 1Y PF={best['pf_1y']:.2f}, 6M PF={best['pf_6m']:.2f}, Trades={best['trades_1y']}",
                    )
                )
                added_symbols.append(
                    {
                        "symbol": sym,
                        "model": best["model"],
                        "pf_1y": best["pf_1y"],
                        "pf_6m": best["pf_6m"],
                        "trades_1y": best["trades_1y"],
                    }
                )

            # Keep top 10 closest rejected coins for Flight Recorder diagnostics
            rejected_records.sort(key=lambda r: (r["pf_1y"], r["pf_6m"], r["trades_1y"]), reverse=True)
            top_rejected = rejected_records[:10]

            finished = time.time()
            run_record = {
                "started_at": started,
                "finished_at": finished,
                "duration_sec": round(finished - started, 2),
                "total_5m_pairs": total_5m_pairs,
                "skipped_active": skipped_active,
                "skipped_spike": skipped_spike,
                "skipped_failed_cd": skipped_failed_cd,
                "skipped_missed_cd": skipped_missed_cd,
                "skipped_filtered": skipped_filtered,
                "skipped_funding": skipped_funding,
                "evaluated_count": evaluated_count,
                "passed_symbols": added_symbols,
                "top_rejected": top_rejected,
            }
            self.db.record_discovery_run(run_record)
            self.next_discovery_at = finished + DISCOVERY_INTERVAL_SEC
            self.is_discovering = False
            return run_record

    # ------------------------------------------------------------------
    # 2. 60-SECOND LIVE MONITOR, CONFIRMATIONS & STRICT TRADE LOCK
    # ------------------------------------------------------------------
    def _evaluate_confirmations(
        self,
        model: str,
        direction: str,
        pa: Any,
        latest_idx: int,
        signal_active: bool,
        ofi_15m: float,
        btc_beta_info: dict[str, float],
        funding_rate: float | None,
        funding_source: str,
    ) -> tuple[int, list[dict[str, Any]], str]:
        """Compute 5-point Live Confirmations Checklist (0%–100%, 20% each)."""
        checks: list[dict[str, Any]] = []

        # (1) Assigned Physics Model Passed
        checks.append(
            {
                "name": "Assigned Physics Model",
                "passed": bool(signal_active),
                "detail": f"{model} {direction} fired" if signal_active else f"{model} trigger inactive",
            }
        )

        # (2) OU Half-Life / Entropy / Jump Gate
        gate_passed = False
        gate_detail = ""
        if model == "KALMAN_VR":
            vr = float(pa.vr_4[latest_idx]) if math.isfinite(pa.vr_4[latest_idx]) else 9.9
            hl = float(pa.ou_half_life[latest_idx]) if math.isfinite(pa.ou_half_life[latest_idx]) else 999.0
            gate_passed = vr < KALMAN_VR_MAX and hl <= KALMAN_OU_HALF_LIFE_MAX
            gate_detail = f"VR(4)={vr:.2f} (<0.85), tau_1/2={hl:.1f} (<=25)"
        elif model == "BIPOWER_JUMP":
            js = float(pa.j_share[latest_idx]) if math.isfinite(pa.j_share[latest_idx]) else 0.0
            gate_passed = js >= BIPOWER_JUMP_SHARE_MIN
            gate_detail = f"J_share={js:.2f} (>=0.35)"
        else:  # SHANNON_OFI
            h = float(pa.shannon_h[latest_idx]) if math.isfinite(pa.shannon_h[latest_idx]) else 1.0
            gate_passed = h <= SHANNON_ENTROPY_MAX
            gate_detail = f"H={h:.2f} (<=0.72)"
        checks.append({"name": "OU Half-Life / Entropy Gate", "passed": gate_passed, "detail": gate_detail})

        # (3) 15m Taker OFI Micro-Confirmation
        if model == "BIPOWER_JUMP":
            ofi_ok = (ofi_15m < 0.10) if direction == "SHORT" else (ofi_15m > -0.10)
        else:
            ofi_ok = (ofi_15m >= 0.04) if direction == "LONG" else (ofi_15m <= -0.04)
        checks.append(
            {
                "name": "15m Taker OFI Micro-Confirmation",
                "passed": ofi_ok,
                "detail": f"OFI_15m={ofi_15m:+.3f}",
            }
        )

        # (4) BTC Beta-Residual (Idiosyncratic Move vs BTC)
        res_z = float(btc_beta_info.get("residual_z", 0.0))
        beta = float(btc_beta_info.get("beta", 1.0))
        # For mean-reversion/jump fade, we want an idiosyncratic extension opposite to fade direction;
        # for SHANNON_OFI breakout, residual aligns with breakout direction.
        if model == "SHANNON_OFI":
            beta_ok = (res_z >= 0.35) if direction == "LONG" else (res_z <= -0.35)
        else:
            beta_ok = abs(res_z) >= 0.50
        checks.append(
            {
                "name": "BTC Beta-Residual",
                "passed": beta_ok,
                "detail": f"beta={beta:.2f}, resid_Z={res_z:+.2f}",
            }
        )

        # (5) Funding / Crowding Guard
        if funding_rate is not None:
            crowd_ok = (funding_rate < FUNDING_CROWDING_LIMIT) if direction == "LONG" else (funding_rate > -FUNDING_CROWDING_LIMIT)
            crowd_detail = f"Funding={funding_rate*100:+.4f}% ({funding_source})"
        else:
            # Spot crowding proxy via 6-bar OFI extremity
            o6 = float(pa.ofi_6[latest_idx]) if math.isfinite(pa.ofi_6[latest_idx]) else 0.0
            crowd_ok = (o6 < 0.45) if direction == "LONG" else (o6 > -0.45)
            crowd_detail = f"OFI_6={o6:+.2f} ({funding_source})"
        checks.append({"name": "Funding / Crowding Guard", "passed": crowd_ok, "detail": crowd_detail})

        passed_count = sum(1 for c in checks if c["passed"])
        pct = passed_count * 20
        gate_state = "PASS" if gate_passed else "BLOCKED"
        return pct, checks, gate_state

    async def run_live_scan(self) -> dict[str, Any]:
        """Refresh all active coins, enforce strict OPEN trade locks, and auto-remove missed WATCHING."""
        async with self._scan_lock:
            self.is_scanning = True
            t0 = time.time()
            active_coins = self.db.list_active_coins()
            if not active_coins:
                self.last_live_scan_at = time.time()
                self.last_live_scan_duration = round(self.last_live_scan_at - t0, 2)
                self.is_scanning = False
                return {"scanned": 0, "duration_sec": self.last_live_scan_duration}

            # Fetch BTCUSDT 4H baseline once for BTC Beta-Residual
            btc_ret = np.array([], dtype=np.float64)
            try:
                btc_klines = await self.client.fetch_klines("BTCUSDT", interval="4h", limit=120)
                if len(btc_klines) >= 20:
                    btc_pa = compute_physics_arrays(btc_klines)
                    btc_ret = btc_pa.ret
            except Exception as exc:
                self.db.log_error("live_scan.btc", f"BTCUSDT baseline fetch error: {exc}")

            scanned = 0
            for coin in active_coins:
                sym = coin["symbol"]
                try:
                    klines_4h = await self.client.fetch_klines(sym, interval="4h", limit=120)
                    klines_15m = await self.client.fetch_15m_klines(sym, limit=24)
                    if len(klines_4h) < 60 or not klines_15m:
                        continue

                    pa = compute_physics_arrays(klines_4h)
                    latest_idx = len(pa.close) - 1
                    live_px = float(klines_15m[-1]["close"])
                    last_15m_high = float(klines_15m[-1]["high"])
                    last_15m_low = float(klines_15m[-1]["low"])
                    ofi_15m = compute_15m_ofi(klines_15m, lookback=4)
                    btc_beta_info = compute_btc_beta_residual(pa.ret, btc_ret)
                    funding_rate, funding_src = await self.client.fetch_funding_rate(sym)
                    metrics = extract_latest_metrics(pa, latest_idx)
                    metrics["ofi_15m"] = round(ofi_15m, 3)
                    metrics["btc_beta"] = btc_beta_info["beta"]
                    metrics["btc_resid_z"] = btc_beta_info["residual_z"]
                    if funding_rate is not None:
                        metrics["funding_pct"] = round(funding_rate * 100.0, 4)

                    model = coin["assigned_model"]
                    sig_dir = evaluate_model_signal_at_bar(pa, model, latest_idx)

                    # ========================================================
                    # CASE A: OPEN & STRICTLY LOCKED TRADE
                    # ========================================================
                    if coin["status"] == "OPEN" and coin["is_locked"]:
                        direction = coin["direction"]
                        entry = float(coin["entry_price"])
                        sl = float(coin["stop_loss"])
                        tp1 = float(coin["tp1"])
                        tp2 = float(coin["tp2"])
                        trail_dist = float(coin["tp3_trail_dist"])
                        tp1_hit = bool(coin["tp1_hit"])
                        tp2_hit = bool(coin["tp2_hit"])
                        peak = float(coin["peak_price"] or entry)
                        trailing_stop = coin["trailing_stop"]

                        pct, checks, gate_state = self._evaluate_confirmations(
                            model, direction, pa, latest_idx, sig_dir == direction,
                            ofi_15m, btc_beta_info, funding_rate, funding_src,
                        )

                        closed_reason = None
                        exit_px = live_px

                        if direction == "LONG":
                            if tp1_hit:
                                peak = max(peak, last_15m_high, live_px)
                                new_trail = max(entry, peak - trail_dist)
                                trailing_stop = max(float(trailing_stop or entry), new_trail)
                                sl = max(sl, trailing_stop)

                            if last_15m_low <= sl or live_px <= sl:
                                exit_px = sl
                                closed_reason = "CLOSED_TP3_TRAIL" if tp1_hit else "CLOSED_SL"
                            else:
                                if not tp1_hit and (last_15m_high >= tp1 or live_px >= tp1):
                                    tp1_hit = True
                                    sl = max(sl, entry)  # Breakeven lock
                                    peak = max(peak, last_15m_high, live_px)
                                    trailing_stop = max(entry, peak - trail_dist)
                                    self.db.log_universe_event(
                                        "TP1_HIT", sym,
                                        f"TP1 hit at {_fmt_price(tp1)}; partial booked & SL locked at BE ({_fmt_price(entry)})",
                                        model=model,
                                    )
                                    self._wa_notify_bg(format_tp_hit_msg(sym, model, direction, "TP1", tp1, sl, live_px))
                                if tp1_hit and not tp2_hit and (last_15m_high >= tp2 or live_px >= tp2):
                                    tp2_hit = True
                                    self.db.log_universe_event(
                                        "TP2_HIT", sym,
                                        f"TP2 hit at {_fmt_price(tp2)}; runner trailing by 2.2*sigma_BV",
                                        model=model,
                                    )
                                    self._wa_notify_bg(format_tp_hit_msg(sym, model, direction, "TP2", tp2, sl, live_px))
                        else:  # SHORT
                            if tp1_hit:
                                peak = min(peak, last_15m_low, live_px)
                                new_trail = min(entry, peak + trail_dist)
                                trailing_stop = min(float(trailing_stop or entry), new_trail)
                                sl = min(sl, trailing_stop)

                            if last_15m_high >= sl or live_px >= sl:
                                exit_px = sl
                                closed_reason = "CLOSED_TP3_TRAIL" if tp1_hit else "CLOSED_SL"
                            else:
                                if not tp1_hit and (last_15m_low <= tp1 or live_px <= tp1):
                                    tp1_hit = True
                                    sl = min(sl, entry)  # Breakeven lock
                                    peak = min(peak, last_15m_low, live_px)
                                    trailing_stop = min(entry, peak + trail_dist)
                                    self.db.log_universe_event(
                                        "TP1_HIT", sym,
                                        f"TP1 hit at {_fmt_price(tp1)}; partial booked & SL locked at BE ({_fmt_price(entry)})",
                                        model=model,
                                    )
                                    self._wa_notify_bg(format_tp_hit_msg(sym, model, direction, "TP1", tp1, sl, live_px))
                                if tp1_hit and not tp2_hit and (last_15m_low <= tp2 or live_px <= tp2):
                                    tp2_hit = True
                                    self.db.log_universe_event(
                                        "TP2_HIT", sym,
                                        f"TP2 hit at {_fmt_price(tp2)}; runner trailing by 2.2*sigma_BV",
                                        model=model,
                                    )
                                    self._wa_notify_bg(format_tp_hit_msg(sym, model, direction, "TP2", tp2, sl, live_px))

                        if closed_reason:
                            # Compute weighted net PnL (40% TP1, 30% TP2, 30% final runner) minus 0.10% RT fee
                            sign = 1.0 if direction == "LONG" else -1.0
                            rem_w = 1.0
                            gross = 0.0
                            if tp1_hit:
                                gross += 0.40 * sign * ((tp1 - entry) / entry)
                                rem_w -= 0.40
                            if tp2_hit:
                                gross += 0.30 * sign * ((tp2 - entry) / entry)
                                rem_w -= 0.30
                            gross += rem_w * sign * ((exit_px - entry) / entry)
                            net_pnl_pct = round((gross - ROUND_TRIP_FEE) * 100.0, 3)

                            self.db.record_closed_trade(
                                {
                                    "symbol": sym,
                                    "assigned_model": model,
                                    "direction": direction,
                                    "entry_price": entry,
                                    "exit_price": exit_px,
                                    "stop_loss": coin["initial_stop_loss"] or sl,
                                    "tp1": tp1,
                                    "tp2": tp2,
                                    "tp1_hit": tp1_hit,
                                    "tp2_hit": tp2_hit,
                                    "exit_reason": closed_reason,
                                    "net_pnl_pct": net_pnl_pct,
                                    "opened_at": coin["opened_at"] or coin["added_at"],
                                    "closed_at": time.time(),
                                }
                            )
                            self.db.log_universe_event(
                                "TRADE_CLOSE", sym,
                                f"{direction} closed ({closed_reason}) @ {_fmt_price(exit_px)} | Net PnL: {net_pnl_pct:+.2f}%",
                                model=model,
                            )
                            all_hist = self.db.list_trade_history(limit=500)
                            tot_t = len(all_hist)
                            wins_t = sum(1 for tr in all_hist if float(tr["net_pnl_pct"]) > 0)
                            wr_t = (wins_t / tot_t * 100.0) if tot_t else 0.0
                            cum_pnl = sum(float(tr["net_pnl_pct"]) for tr in all_hist)
                            self._wa_notify_bg(
                                format_trade_close_msg(
                                    sym, model, direction, entry, exit_px, closed_reason,
                                    net_pnl_pct, tp1_hit, tp2_hit, tot_t, wins_t, wr_t, cum_pnl,
                                )
                            )
                            # Unlock and return to WATCHING
                            coin.update(
                                {
                                    "status": "WATCHING",
                                    "is_locked": False,
                                    "tp1_hit": False,
                                    "tp2_hit": False,
                                    "peak_price": None,
                                    "trailing_stop": None,
                                    "opened_at": None,
                                    "live_price": live_px,
                                    "confirmations_pct": pct,
                                    "confirmations": checks,
                                    "gate_state": gate_state,
                                    "status_reason": f"Last trade closed ({closed_reason}, {net_pnl_pct:+.2f}%); awaiting next {model} setup",
                                    "metrics": metrics,
                                }
                            )
                            self.db.upsert_active_coin(coin)
                        else:
                            # Remain strictly locked; only live_price, tp1/tp2 flags, BE/trailing stop, and telemetry update
                            stage = "TP2 HIT — TP3 TRAILING" if tp2_hit else ("TP1 HIT — BE LOCKED" if tp1_hit else "LOCKED ENTRY → TP1")
                            coin.update(
                                {
                                    "stop_loss": round(sl, 8),
                                    "tp1_hit": tp1_hit,
                                    "tp2_hit": tp2_hit,
                                    "peak_price": round(peak, 8),
                                    "trailing_stop": round(trailing_stop, 8) if trailing_stop else None,
                                    "live_price": live_px,
                                    "confirmations_pct": pct,
                                    "confirmations": checks,
                                    "gate_state": "IN_TRADE_LOCKED",
                                    "status_reason": f"OPEN {direction} (LOCKED) | {stage} | Conf {pct}%",
                                    "metrics": metrics,
                                }
                            )
                            self.db.upsert_active_coin(coin)
                        scanned += 1
                        continue

                    # ========================================================
                    # CASE B: WATCHING COIN
                    # ========================================================
                    # Determine candidate direction for preview levels even before signal fires
                    preview_dir = sig_dir
                    if preview_dir is None:
                        if model == "KALMAN_VR":
                            preview_dir = "SHORT" if (metrics.get("z_kalman") or 0.0) >= 0 else "LONG"
                        elif model == "BIPOWER_JUMP":
                            preview_dir = "SHORT" if (metrics.get("ret_4h_pct") or 0.0) >= 0 else "LONG"
                        else:
                            preview_dir = "LONG" if (metrics.get("ofi_6") or 0.0) >= 0 else "SHORT"

                    # Check Missed WATCHING past TP1 (if coin already had an active watching level)
                    prev_dir = coin.get("direction")
                    prev_tp1 = coin.get("tp1")
                    if coin.get("gate_state") == "PASS" and prev_dir and prev_tp1 and coin.get("entry_price"):
                        missed = (prev_dir == "LONG" and live_px >= float(prev_tp1)) or (
                            prev_dir == "SHORT" and live_px <= float(prev_tp1)
                        )
                        if missed and sig_dir is None:
                            self.db.remove_active_coin(sym)
                            self.db.set_cooldown(
                                sym,
                                "MISSED_TP1",
                                MISSED_COOLDOWN_SEC,
                                {"direction": prev_dir, "tp1": prev_tp1, "live_price": live_px},
                            )
                            self.db.log_universe_event(
                                "REMOVED_MISSED_TP1",
                                sym,
                                f"Missed WATCHING {prev_dir} moved past TP1 ({_fmt_price(prev_tp1)}) @ {_fmt_price(live_px)}; 4h cooldown",
                                model=model,
                            )
                            self._wa_notify_bg(
                                format_universe_update_msg(
                                    "REMOVED_MISSED_TP1",
                                    sym,
                                    model,
                                    f"Armed WATCHING {prev_dir} moved past TP1 ({_fmt_price(prev_tp1)}) @ {_fmt_price(live_px)}; 4h cooldown.",
                                )
                            )
                            scanned += 1
                            continue

                    levels = compute_trade_levels(pa, model, preview_dir, latest_idx, live_price=live_px)
                    pct, checks, gate_state = self._evaluate_confirmations(
                        model, preview_dir, pa, latest_idx, sig_dir is not None,
                        ofi_15m, btc_beta_info, funding_rate, funding_src,
                    )

                    funding_check = next((c for c in checks if c["name"] == "Funding / Crowding Guard"), {"passed": True, "detail": ""})
                    funding_ok = bool(funding_check.get("passed", True))

                    # Open & strictly lock trade ONLY if signal fired, confirmations >= 60%, AND Funding Guard passes (Hard Veto)
                    if sig_dir is not None and pct >= MIN_CONFIRMATIONS_TO_OPEN * 20 and funding_ok:
                        now_ts = time.time()
                        coin.update(
                            {
                                "status": "OPEN",
                                "direction": sig_dir,
                                "is_locked": True,
                                "entry_price": live_px,
                                "stop_loss": levels["stop_loss"],
                                "initial_stop_loss": levels["stop_loss"],
                                "tp1": levels["tp1"],
                                "tp2": levels["tp2"],
                                "tp3_trail_dist": levels["tp3_trail_dist"],
                                "tp1_hit": False,
                                "tp2_hit": False,
                                "peak_price": live_px,
                                "trailing_stop": None,
                                "live_price": live_px,
                                "sigma_bv": levels["sigma_bv"],
                                "confirmations_pct": pct,
                                "confirmations": checks,
                                "gate_state": "IN_TRADE_LOCKED",
                                "status_reason": f"OPEN {sig_dir} (LOCKED) | {model} fired with {pct}% confirmations",
                                "metrics": metrics,
                                "opened_at": now_ts,
                            }
                        )
                        self.db.upsert_active_coin(coin)
                        self.db.log_universe_event(
                            "TRADE_OPEN",
                            sym,
                            f"OPENED & LOCKED {sig_dir} via {model} @ {_fmt_price(live_px)} (SL {_fmt_price(levels['stop_loss'])}, TP1 {_fmt_price(levels['tp1'])}, Conf {pct}%)",
                            model=model,
                        )
                        self._wa_notify_bg(
                            format_trade_open_msg(
                                sym, model, sig_dir, live_px,
                                levels["stop_loss"], levels["tp1"], levels["tp2"], levels["tp3_trail_dist"],
                                pct, float(coin["pf_1y"]), float(coin["pf_6m"]), float(coin.get("win_rate_1y", 0.0)),
                            )
                        )
                    else:
                        # Exact human-readable reason why it is still WATCHING
                        missing = [c["name"] for c in checks if not c["passed"]]
                        if sig_dir is not None and not funding_ok:
                            gate_state = "FUNDING_VETO"
                            reason_txt = f"FUNDING VETO: {sig_dir} blocked ({funding_check.get('detail', '')}) — avoids heavy funding/squeeze"
                        elif sig_dir is None:
                            reason_txt = self._explain_watching_reason(model, metrics, missing)
                        else:
                            reason_txt = f"Signal {sig_dir} active, but Conf {pct}% < {MIN_CONFIRMATIONS_TO_OPEN*20}% (missing: {', '.join(missing)})"

                        coin.update(
                            {
                                "status": "WATCHING",
                                "direction": preview_dir,
                                "is_locked": False,
                                "entry_price": levels["entry"],
                                "stop_loss": levels["stop_loss"],
                                "initial_stop_loss": levels["stop_loss"],
                                "tp1": levels["tp1"],
                                "tp2": levels["tp2"],
                                "tp3_trail_dist": levels["tp3_trail_dist"],
                                "live_price": live_px,
                                "sigma_bv": levels["sigma_bv"],
                                "confirmations_pct": pct,
                                "confirmations": checks,
                                "gate_state": gate_state,
                                "status_reason": reason_txt,
                                "metrics": metrics,
                            }
                        )
                        self.db.upsert_active_coin(coin)

                    scanned += 1
                except Exception as exc:
                    self.db.log_error("live_scan.coin", f"{sym}: {exc}")

            self.last_live_scan_at = time.time()
            self.last_live_scan_duration = round(self.last_live_scan_at - t0, 2)
            self.is_scanning = False
            return {"scanned": scanned, "duration_sec": self.last_live_scan_duration}

    def _explain_watching_reason(self, model: str, m: dict[str, Any], missing: list[str]) -> str:
        if model == "KALMAN_VR":
            z = m.get("z_kalman")
            vr = m.get("vr_4")
            hl = m.get("ou_half_life")
            parts = []
            if vr is None or vr >= KALMAN_VR_MAX:
                parts.append(f"VR(4)={vr} (>=0.85)")
            if hl is None or hl > KALMAN_OU_HALF_LIFE_MAX:
                parts.append(f"tau_1/2={hl} (>25)")
            if z is None or abs(z) < KALMAN_Z_THRESHOLD:
                parts.append(f"|Z_kalman|={abs(z) if z is not None else '-'} (<2.0)")
            return "WATCHING: " + (", ".join(parts) if parts else f"missing {', '.join(missing)}")
        if model == "BIPOWER_JUMP":
            js = m.get("j_share")
            o1 = m.get("ofi_1")
            parts = []
            if js is None or js < BIPOWER_JUMP_SHARE_MIN:
                parts.append(f"J_share={js} (<0.35)")
            parts.append(f"OFI_1={o1}")
            return "WATCHING: " + ", ".join(parts) + " — awaiting 2.0*sigma_BV jump + OFI exhaustion"
        # SHANNON_OFI
        h = m.get("shannon_h")
        o6 = m.get("ofi_6")
        parts = []
        if h is None or h > SHANNON_ENTROPY_MAX:
            parts.append(f"H={h} (>0.72)")
        if o6 is None or abs(o6) < 0.08:
            parts.append(f"OFI_6={o6} (|OFI|<0.08)")
        return "WATCHING: " + (", ".join(parts) if parts else "awaiting aligned 6-bar drift")

    # ------------------------------------------------------------------
    # 3. FLIGHT RECORDER & SYSTEM STATUS REPORT (ZERO GUESSWORK)
    # ------------------------------------------------------------------
    def build_system_status(self) -> dict[str, Any]:
        """Return structured System tab payload + 1-Click Copy Report plain-text diagnostic."""
        now = time.time()
        active_coins = self.db.list_active_coins()
        open_coins = [c for c in active_coins if c["status"] == "OPEN"]
        watching_coins = [c for c in active_coins if c["status"] == "WATCHING"]
        latest_disc = self.db.get_latest_discovery_run()
        events = self.db.list_universe_events(limit=15)
        errors = self.db.list_errors(limit=20)
        cooldowns = self.db.get_active_cooldowns(now=now)
        exclude_tokenized = self.db.get_setting("exclude_tokenized_stocks", "true").lower() == "true"

        next_disc_sec = max(0, int(self.next_discovery_at - now))
        recent_errors = [e for e in errors if (now - float(e["ts"])) < 3600]
        latest_err_ts = max((float(e["ts"]) for e in recent_errors), default=0.0)
        recovered = bool(self.last_live_scan_at and self.last_live_scan_at > latest_err_ts)
        if not recent_errors or recovered:
            health = "HEALTHY"
        elif len(recent_errors) < 5:
            health = "DEGRADED"
        else:
            health = "ERROR"

        active_snapshot = [
            {
                "symbol": c["symbol"],
                "assigned_model": c["assigned_model"],
                "status": c["status"],
                "direction": c["direction"] or "-",
                "is_locked": c["is_locked"],
                "live_price": c["live_price"],
                "entry_price": c["entry_price"],
                "stop_loss": c["stop_loss"],
                "tp1": c["tp1"],
                "confirmations_pct": c["confirmations_pct"],
                "gate_state": c["gate_state"],
                "status_reason": c["status_reason"],
            }
            for c in active_coins
        ]

        # Build 1-Click Copy plain-text Flight Recorder Diagnostic Report
        lines: list[str] = [
            f"=== {APP_NAME} v{APP_VERSION} — FLIGHT RECORDER REPORT ===",
            f"Health: {health} | Port: {PORT} | Server Time: {_fmt_ts(now)}",
            f"Market Data Feed: {getattr(self.client, 'active_base_url', 'binance')}",
            f"Last Live Scan: {_fmt_ts(self.last_live_scan_at)} ({self.last_live_scan_duration:.2f}s)",
            f"Active Universe: {len(active_coins)}/{MAX_ACTIVE_SLOTS} (OPEN: {len(open_coins)}, WATCHING: {len(watching_coins)})",
            f"Next 15m Discovery In: {next_disc_sec // 60}m {next_disc_sec % 60:02d}s | Active Cooldowns: {len(cooldowns)} | Exclude *BUSDT: {exclude_tokenized}",
            "",
            "--- 1. 15-MINUTE DISCOVERY TELEMETRY ---",
        ]

        if latest_disc:
            lines.extend(
                [
                    f"Last Run: {_fmt_ts(latest_disc['finished_at'])} (Duration: {latest_disc['duration_sec']:.2f}s)",
                    f"Total $5M+ USDT Pairs: {latest_disc['total_5m_pairs']}",
                    f"Skips -> Active: {latest_disc['skipped_active']} | Spike>=18%: {latest_disc['skipped_spike']} | FailedCD(24h): {latest_disc['skipped_failed_cd']} | MissedCD(4h): {latest_disc['skipped_missed_cd']} | Funding>=0.05%: {latest_disc.get('skipped_funding', 0)} | Filtered: {latest_disc['skipped_filtered']}",
                    f"Evaluated: {latest_disc['evaluated_count']} | Passed/Added: {len(latest_disc['passed_symbols'])}",
                ]
            )
            if latest_disc["passed_symbols"]:
                passed_str = ", ".join(
                    f"{p['symbol']}({p['model']} 1Y:{p['pf_1y']:.2f} 6M:{p['pf_6m']:.2f} T:{p['trades_1y']})"
                    for p in latest_disc["passed_symbols"]
                )
                lines.append(f"Added Symbols: {passed_str}")
            else:
                lines.append("Added Symbols: None")

            lines.append("Top Rejected Coins (per-model 1Y_PF / 6M_PF / Trades / Reason):")
            if latest_disc["top_rejected"]:
                for rej in latest_disc["top_rejected"]:
                    model_bits = " | ".join(
                        f"{m['model']}: 1Y={m['pf_1y']:.2f} 6M={m['pf_6m']:.2f} T={m['trades_1y']} [{m['reason']}]"
                        for m in rej.get("models", [])
                    )
                    if not model_bits:
                        model_bits = f"{rej['best_model']}: 1Y={rej['pf_1y']:.2f} 6M={rej['pf_6m']:.2f} T={rej['trades_1y']} [{rej['reason']}]"
                    lines.append(f"  - {rej['symbol']}: {model_bits}")
            else:
                lines.append("  (No rejected coins in last tick)")
        else:
            lines.append("No discovery tick completed yet.")

        lines.extend(["", "--- 2. ACTIVE COINS LIVE SNAPSHOT ---"])
        if active_snapshot:
            for s in active_snapshot:
                lock_lbl = " [LOCKED]" if s["is_locked"] else ""
                lines.append(
                    f"  - {s['symbol']} | {s['assigned_model']} | {s['status']}{lock_lbl} {s['direction']} | "
                    f"Live={_fmt_price(s['live_price'])} E={_fmt_price(s['entry_price'])} SL={_fmt_price(s['stop_loss'])} TP1={_fmt_price(s['tp1'])} | "
                    f"Conf={s['confirmations_pct']}% Gate={s['gate_state']} | {s['status_reason']}"
                )
        else:
            lines.append("  (No active coins in universe yet)")

        lines.extend(["", "--- 3. RECENT UNIVERSE EVENTS (LAST 15) ---"])
        if events:
            for ev in events:
                lines.append(f"  [{_fmt_ts(ev['ts'])}] {ev['event_type']} {ev['symbol']}: {ev['detail']}")
        else:
            lines.append("  (No universe events logged)")

        lines.extend(["", "--- 4. RECENT ERRORS ---"])
        if errors:
            for err in errors[:10]:
                lines.append(f"  [{_fmt_ts(err['ts'])}] {err['source']}: {err['message']}")
        else:
            lines.append("  (Zero errors)")

        return {
            "health": health,
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "port": PORT,
            "server_time_utc": _fmt_ts(now),
            "server_ts": now,
            "uptime_sec": int(now - self.started_at),
            "last_scan_utc": _fmt_ts(self.last_live_scan_at),
            "last_scan_duration_sec": self.last_live_scan_duration,
            "is_scanning": self.is_scanning,
            "is_discovering": self.is_discovering,
            "active_count": len(active_coins),
            "max_active_slots": MAX_ACTIVE_SLOTS,
            "open_count": len(open_coins),
            "watching_count": len(watching_coins),
            "next_discovery_sec": next_disc_sec,
            "active_cooldowns_count": len(cooldowns),
            "exclude_tokenized_stocks": exclude_tokenized,
            "discovery_telemetry": latest_disc,
            "active_snapshot": active_snapshot,
            "universe_events": events,
            "recent_errors": errors,
            "diagnostic_report": "\n".join(lines),
        }
