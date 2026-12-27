"""Verification test suite for Quant Physics Alpha Lab (Port 8086).

Covers:
1. Zero retail indicators static audit across app/ and static/.
2. Pure-math equation verification (Kalman VR, Bipower Jump, Shannon OFI, sigma_BV, 15m OFI, BTC Beta-Residual).
3. 1Y (2190) & 6M (1095) backtest engine + single highest-PF passing model selection.
4. 15m Discovery Engine skip telemetry, missed WATCHING auto-removal (4h CD), and strict OPEN trade lock.
5. FastAPI TestClient end-to-end API & PWA route verification.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

os.environ["QPAL_DISABLE_BG"] = "1"

from app.backtester import evaluate_coin_all_models, run_single_model_backtest
from app.config import PORT
from app.db import Database
from app.engine import QuantPhysicsEngine, is_stablecoin_pair, is_tokenized_stock_pair
from app.main import create_app
from app.physics_models import (
    compute_15m_ofi,
    compute_btc_beta_residual,
    compute_physics_arrays,
    compute_trade_levels,
    evaluate_model_signal_at_bar,
)


def make_synthetic_klines(
    n: int = 2250,
    mode: str = "mean_revert",
    seed: int = 42,
) -> list[dict[str, float]]:
    """Generate deterministic synthetic 4H klines tailored to exercise each physics model."""
    rng = np.random.default_rng(seed)
    prices = np.zeros(n, dtype=np.float64)
    prices[0] = 100.0
    vols = np.full(n, 1000.0, dtype=np.float64)
    taker_buy = np.full(n, 500.0, dtype=np.float64)

    if mode == "mean_revert":
        # Strong Ornstein-Uhlenbeck mean-reverting log-price with clean reversion swings
        x = math.log(100.0)
        mu = math.log(100.0)
        phi = 0.78  # tau_1/2 = -ln(2)/ln(0.78) ~ 2.8 bars <= 25
        for t in range(1, n):
            shock = rng.normal(0.0, 0.014)
            if t % 37 == 0:
                shock += 0.055 if (t % 74 == 0) else -0.055
            x = mu + phi * (x - mu) + shock
            prices[t] = math.exp(x)
            taker_buy[t] = 500.0 + rng.uniform(-120.0, 120.0)
    elif mode == "jump_fade":
        # Low-diffusion baseline with sharp 4-sigma jumps that fade over the next 2-4 bars
        lp = math.log(100.0)
        pending_fade = 0.0
        for t in range(1, n):
            if pending_fade != 0.0:
                step = pending_fade
                pending_fade = 0.0
                taker_buy[t] = 480.0
            elif t % 45 == 0:
                direction = 1.0 if (t % 90 == 0) else -1.0
                step = direction * 0.065
                pending_fade = -direction * 0.045
                # Exhaustion OFI: positive jump with weak taker buy (<0.15) or negative jump with >-0.15
                taker_buy[t] = 510.0 if direction > 0 else 490.0
            else:
                step = rng.normal(0.0, 0.004)
                taker_buy[t] = 500.0 + rng.uniform(-50.0, 50.0)
            lp += step
            prices[t] = math.exp(lp)
    else:  # entropy_breakout
        # Compressed low-entropy regimes followed by strong OFI-driven directional bursts
        lp = math.log(100.0)
        for t in range(1, n):
            phase = t % 60
            if phase < 36:
                step = rng.normal(0.0, 0.0008)
                taker_buy[t] = 500.0
            elif phase < 48:
                direction = 1.0 if ((t // 60) % 2 == 0) else -1.0
                step = direction * 0.012
                taker_buy[t] = 760.0 if direction > 0 else 240.0
            else:
                step = rng.normal(0.0, 0.003)
                taker_buy[t] = 500.0
            lp += step
            prices[t] = math.exp(lp)

    klines: list[dict[str, float]] = []
    base_ts = 1_700_000_000_000.0
    for t in range(n):
        c = float(prices[t])
        o = float(prices[t - 1]) if t > 0 else c
        hi = max(o, c) * 1.004
        lo = min(o, c) * 0.996
        klines.append(
            {
                "open_time": base_ts + t * 14_400_000.0,
                "open": o,
                "high": hi,
                "low": lo,
                "close": c,
                "volume": float(vols[t]),
                "close_time": base_ts + (t + 1) * 14_400_000.0 - 1.0,
                "quote_volume": float(vols[t] * c),
                "trades": 150.0,
                "taker_buy_base": float(taker_buy[t]),
                "taker_buy_quote": float(taker_buy[t] * c),
            }
        )
    return klines


class MockBinanceClient:
    """Offline deterministic Binance Vision stub for fast unit & TestClient integration tests."""

    def __init__(self) -> None:
        self.mr_klines = make_synthetic_klines(2250, mode="mean_revert", seed=7)
        self.jump_klines = make_synthetic_klines(2250, mode="jump_fade", seed=11)
        self.flat_klines = make_synthetic_klines(2250, mode="entropy_breakout", seed=19)
        self.live_price_override: dict[str, float] = {}
        self.klines_4h_override: dict[str, list[dict[str, float]]] = {}

    async def close(self) -> None:
        return None

    async def fetch_24h_tickers(self) -> list[dict[str, Any]]:
        return [
            {"symbol": "BTCUSDT", "quoteVolume": "900000000", "priceChangePercent": "1.2", "lastPrice": "95000"},
            {"symbol": "MEANUSDT", "quoteVolume": "85000000", "priceChangePercent": "2.4", "lastPrice": str(self.mr_klines[-1]["close"])},
            {"symbol": "JUMPUSDT", "quoteVolume": "65000000", "priceChangePercent": "-3.1", "lastPrice": str(self.jump_klines[-1]["close"])},
            {"symbol": "SPIKEUSDT", "quoteVolume": "50000000", "priceChangePercent": "24.5", "lastPrice": "12.0"},
            {"symbol": "USDCUSDT", "quoteVolume": "400000000", "priceChangePercent": "0.01", "lastPrice": "1.0"},
            {"symbol": "GOOGLBUSDT", "quoteVolume": "25000000", "priceChangePercent": "1.5", "lastPrice": "190.0"},
            {"symbol": "HIGHFUNDUSDT", "quoteVolume": "45000000", "priceChangePercent": "1.5", "lastPrice": "2.0"},
            {"symbol": "SMALLUSDT", "quoteVolume": "1200000", "priceChangePercent": "1.0", "lastPrice": "0.5"},
        ]

    async def fetch_4h_history(self, symbol: str, total_bars: int = 2250) -> list[dict[str, float]]:
        sym = symbol.upper()
        if sym in self.klines_4h_override:
            return self.klines_4h_override[sym][-total_bars:]
        if sym == "MEANUSDT":
            return self.mr_klines[-total_bars:]
        if sym == "JUMPUSDT":
            return self.jump_klines[-total_bars:]
        return self.flat_klines[-total_bars:]

    async def fetch_klines(self, symbol: str, interval: str = "4h", limit: int = 120, end_time: int | None = None) -> list[dict[str, float]]:
        data = await self.fetch_4h_history(symbol, total_bars=max(limit, 120))
        return data[-limit:]

    async def fetch_15m_klines(self, symbol: str, limit: int = 24) -> list[dict[str, float]]:
        sym = symbol.upper()
        base_px = self.live_price_override.get(sym)
        if base_px is None:
            hist = await self.fetch_4h_history(sym, total_bars=5)
            base_px = hist[-1]["close"]
        bars = []
        for i in range(limit):
            bars.append(
                {
                    "open_time": 1_700_000_000_000.0 + i * 900_000.0,
                    "open": base_px,
                    "high": base_px * 1.001,
                    "low": base_px * 0.999,
                    "close": base_px,
                    "volume": 500.0,
                    "close_time": 1_700_000_000_000.0 + (i + 1) * 900_000.0,
                    "quote_volume": 500.0 * base_px,
                    "trades": 40.0,
                    "taker_buy_base": 320.0,  # Positive OFI_15m = +0.28
                    "taker_buy_quote": 320.0 * base_px,
                }
            )
        return bars

    async def fetch_funding_rate(self, symbol: str) -> tuple[float | None, str]:
        return 0.0001, "fapi_funding"

    async def fetch_all_funding_rates(self) -> dict[str, float]:
        return {"HIGHFUNDUSDT": -0.0015}


class QuantPhysicsAlphaLabTests(unittest.TestCase):
    def test_port_strictly_8086(self) -> None:
        self.assertEqual(PORT, 8086)

    def test_zero_retail_indicators_in_source(self) -> None:
        """Audit all app/ and static/ files to verify zero retail indicator implementations."""
        root = Path(__file__).resolve().parent.parent
        forbidden = re.compile(r"\b(rsi|macd|bollinger|donchian|ema_cross|ema crossover)\b", re.IGNORECASE)
        for folder in ("app", "static"):
            for path in (root / folder).rglob("*"):
                if path.is_file() and path.suffix in {".py", ".js", ".html", ".css"}:
                    content = path.read_text(encoding="utf-8")
                    match = forbidden.search(content)
                    self.assertIsNone(match, f"Forbidden retail indicator term '{match.group(0) if match else ''}' found in {path}")

    def test_symbol_filters(self) -> None:
        self.assertTrue(is_stablecoin_pair("USDCUSDT"))
        self.assertTrue(is_stablecoin_pair("FDUSDUSDT"))
        self.assertFalse(is_stablecoin_pair("BTCUSDT"))
        self.assertTrue(is_tokenized_stock_pair("GOOGLBUSDT"))
        self.assertFalse(is_tokenized_stock_pair("BNBUSDT"))
        self.assertFalse(is_tokenized_stock_pair("ARBUSDT"))

    def test_physics_equations_and_backtester(self) -> None:
        klines = make_synthetic_klines(2250, mode="mean_revert", seed=7)
        pa = compute_physics_arrays(klines)
        self.assertEqual(len(pa.close), 2250)
        self.assertTrue(np.isfinite(pa.z_kalman[-1]))
        self.assertTrue(np.isfinite(pa.vr_4[-1]))
        self.assertTrue(np.isfinite(pa.sigma_bv[-1]) and pa.sigma_bv[-1] > 0)
        self.assertTrue(0.0 <= pa.shannon_h[-1] <= 1.0)
        self.assertTrue(-1.0 <= pa.ofi_1[-1] <= 1.0)

        res = evaluate_coin_all_models(klines)
        self.assertEqual(len(res["models"]), 3)
        # Verify single highest-PF passing model assignment logic
        if res["passed"]:
            passing = [m for m in res["models"] if m["passed"]]
            highest_pf = max(m["pf_1y"] for m in passing)
            self.assertEqual(res["best_qualification"]["pf_1y"], highest_pf)

        # Verify 15m OFI & BTC Beta-Residual helpers
        ofi_15m = compute_15m_ofi(klines[-10:], lookback=4)
        self.assertTrue(-1.0 <= ofi_15m <= 1.0)
        beta_info = compute_btc_beta_residual(pa.ret, pa.ret)
        self.assertAlmostEqual(beta_info["beta"], 1.0, places=2)

    def test_discovery_lock_and_missed_tp1(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "test.db")
            client = MockBinanceClient()
            engine = QuantPhysicsEngine(db, client)

            # 1. Run 15m Discovery tick
            run = asyncio.run(engine.run_discovery_tick())
            self.assertEqual(run["total_5m_pairs"], 7)       # Excludes SMALLUSDT (<$5M)
            self.assertEqual(run["skipped_spike"], 1)        # SPIKEUSDT (+24.5%)
            self.assertEqual(run["skipped_filtered"], 2)     # USDCUSDT + GOOGLBUSDT
            self.assertEqual(run["skipped_funding"], 1)      # HIGHFUNDUSDT (-0.15%)
            self.assertEqual(run["evaluated_count"], 3)      # BTCUSDT, MEANUSDT, JUMPUSDT

            # 2. Test strict OPEN trade lock & TP1 breakeven lock
            db.upsert_active_coin(
                {
                    "symbol": "LOCKUSDT",
                    "assigned_model": "KALMAN_VR",
                    "pf_1y": 1.85,
                    "pf_6m": 1.45,
                    "trades_1y": 24,
                    "trades_6m": 12,
                    "win_rate_1y": 62.5,
                    "status": "OPEN",
                    "direction": "LONG",
                    "is_locked": True,
                    "entry_price": 100.0,
                    "stop_loss": 96.4,
                    "initial_stop_loss": 96.4,
                    "tp1": 102.4,
                    "tp2": 104.0,
                    "tp3_trail_dist": 4.4,
                    "live_price": 100.5,
                    "sigma_bv": 2.0,
                    "peak_price": 100.5,
                }
            )
            client.live_price_override["LOCKUSDT"] = 102.8  # Crosses TP1 (102.4)
            asyncio.run(engine.run_live_scan())
            locked = db.get_active_coin("LOCKUSDT")
            self.assertIsNotNone(locked)
            self.assertEqual(locked["status"], "OPEN")
            self.assertTrue(locked["is_locked"])
            self.assertEqual(locked["entry_price"], 100.0)   # Entry strictly unchanged
            self.assertEqual(locked["tp1"], 102.4)           # TP1 strictly unchanged
            self.assertTrue(locked["tp1_hit"])
            self.assertGreaterEqual(locked["stop_loss"], 100.0)  # Moved to breakeven

            # 3. Test Missed WATCHING coin past TP1 auto-removal + 4h cooldown
            db.upsert_active_coin(
                {
                    "symbol": "MISSUSDT",
                    "assigned_model": "BIPOWER_JUMP",
                    "pf_1y": 1.55,
                    "pf_6m": 1.30,
                    "trades_1y": 18,
                    "trades_6m": 10,
                    "win_rate_1y": 55.0,
                    "status": "WATCHING",
                    "direction": "LONG",
                    "is_locked": False,
                    "entry_price": 50.0,
                    "stop_loss": 48.0,
                    "initial_stop_loss": 48.0,
                    "tp1": 52.0,
                    "tp2": 54.0,
                    "tp3_trail_dist": 2.2,
                    "live_price": 50.2,
                    "sigma_bv": 1.0,
                    "gate_state": "PASS",
                }
            )
            client.live_price_override["MISSUSDT"] = 53.0  # Moved past TP1 (52.0) while WATCHING
            asyncio.run(engine.run_live_scan())
            self.assertIsNone(db.get_active_coin("MISSUSDT"))
            cds = db.get_active_cooldowns()
            self.assertIn("MISSUSDT", cds)
            self.assertEqual(cds["MISSUSDT"]["reason"], "MISSED_TP1")

    def test_fastapi_testclient_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "api.db")
            client_stub = MockBinanceClient()
            app = create_app(db=db, client=client_stub)

            with TestClient(app) as tc:
                r_index = tc.get("/")
                self.assertEqual(r_index.status_code, 200)
                self.assertIn("Quant Physics Alpha Lab", r_index.text)

                r_manifest = tc.get("/manifest.json")
                self.assertEqual(r_manifest.status_code, 200)
                self.assertEqual(r_manifest.json()["name"], "Quant Physics Alpha Lab")

                r_sw = tc.get("/sw.js")
                self.assertEqual(r_sw.status_code, 200)

                r_health = tc.get("/api/health")
                self.assertEqual(r_health.status_code, 200)
                self.assertEqual(r_health.json()["port"], 8086)

                r_disc = tc.post("/api/discover-now")
                self.assertEqual(r_disc.status_code, 200)
                self.assertTrue(r_disc.json()["ok"])

                r_scan = tc.post("/api/scan-now")
                self.assertEqual(r_scan.status_code, 200)
                self.assertTrue(r_scan.json()["ok"])

                r_radar = tc.get("/api/radar")
                self.assertEqual(r_radar.status_code, 200)
                self.assertIn("active_coins", r_radar.json())

                r_sys = tc.get("/api/system-status")
                self.assertEqual(r_sys.status_code, 200)
                sys_json = r_sys.json()
                self.assertEqual(sys_json["port"], 8086)
                self.assertIn("FLIGHT RECORDER REPORT", sys_json["diagnostic_report"])
                self.assertIn("15-MINUTE DISCOVERY TELEMETRY", sys_json["diagnostic_report"])
                self.assertIn("ACTIVE COINS LIVE SNAPSHOT", sys_json["diagnostic_report"])
                self.assertIn("RECENT UNIVERSE EVENTS", sys_json["diagnostic_report"])

                r_bt = tc.post("/api/backtest/MEANUSDT")
                self.assertEqual(r_bt.status_code, 200)
                self.assertEqual(len(r_bt.json()["models"]), 3)

                r_trades = tc.get("/api/trades")
                self.assertEqual(r_trades.status_code, 200)
                self.assertIn("summary", r_trades.json())

                r_set = tc.post("/api/settings", json={"exclude_tokenized_stocks": False})
                self.assertEqual(r_set.status_code, 200)
                self.assertFalse(r_set.json()["exclude_tokenized_stocks"])



    def test_hard_funding_veto(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "funding_veto.db")
            client = MockBinanceClient()
            engine = QuantPhysicsEngine(db, client)

            # Force a clean KALMAN_VR SHORT signal on the latest bar
            klines = make_synthetic_klines(120, mode="mean_revert", seed=7)
            pa = compute_physics_arrays(klines)
            # Find a bar where KALMAN_VR fires SHORT, slice up to that bar
            fire_idx = next(
                i for i in range(60, len(klines))
                if evaluate_model_signal_at_bar(pa, "KALMAN_VR", i) == "SHORT"
            )
            client.klines_4h_override["CFGVETO"] = klines[: fire_idx + 1]

            # Override funding rate to -0.15% (crowded short, must veto SHORT)
            async def _bad_funding(sym: str) -> tuple[float | None, str]:
                return -0.0015, "fapi_funding"

            client.fetch_funding_rate = _bad_funding  # type: ignore[method-assign]
            db.upsert_active_coin(
                {
                    "symbol": "CFGVETO",
                    "assigned_model": "KALMAN_VR",
                    "pf_1y": 1.50,
                    "pf_6m": 2.20,
                    "trades_1y": 30,
                    "trades_6m": 15,
                    "win_rate_1y": 60.0,
                    "status": "WATCHING",
                }
            )
            asyncio.run(engine.run_live_scan())
            c = db.get_active_coin("CFGVETO")
            self.assertIsNotNone(c)
            self.assertEqual(c["status"], "WATCHING")
            self.assertFalse(c["is_locked"])
            self.assertEqual(c["gate_state"], "FUNDING_VETO")
            self.assertIn("FUNDING VETO", c["status_reason"])



    def test_whatsapp_trade_journal_and_group_target(self) -> None:
        from app.whatsapp_client import format_trade_open_msg, format_tp_hit_msg, format_trade_close_msg

        open_msg = format_trade_open_msg(
            "EDENUSDT", "SHANNON_OFI", "SHORT",
            0.05923, 0.064, 0.05595, 0.053, 0.005, 80, 1.34, 1.98, 65.0
        )
        self.assertIn("NEW TRADE OPENED", open_msg)
        self.assertIn("EDENUSDT", open_msg)
        self.assertIn("Safe Leverage", open_msg)

        tp_msg = format_tp_hit_msg("EDENUSDT", "SHANNON_OFI", "SHORT", "TP1", 0.05595, 0.05923, 0.0558)
        self.assertIn("TP1 HIT", tp_msg)

        close_msg = format_trade_close_msg(
            "EDENUSDT", "SHANNON_OFI", "SHORT", 0.05923, 0.05002,
            "CLOSED_TP3_TRAIL", 11.4, True, True, 6, 4, 66.7, 7.9
        )
        self.assertIn("TRADE JOURNAL CLOSE", close_msg)
        self.assertIn("Cumulative Net PnL", close_msg)

        class MockWAClient:
            def __init__(self) -> None:
                self.sent: list[dict[str, str]] = []

            async def get_status(self, refresh_groups: bool = False) -> dict[str, Any]:
                return {
                    "ok": True, "bridge_online": True, "connected": True,
                    "state": "CONNECTED", "qr_data_url": "", "self_number": "923001234567",
                    "groups": [{"id": "123456@g.us", "subject": "Alpha Signals", "participants": 3}],
                    "sent_count": len(self.sent), "last_error": "",
                }

            async def resolve_group(self, invite_link: str) -> dict[str, Any]:
                return {"ok": True, "group_id": "123456@g.us", "subject": "Alpha Signals"}

            async def send_message(self, message: str, target_type: str = "self", target_value: str = "") -> dict[str, Any]:
                self.sent.append({"message": message, "target_type": target_type, "target_value": target_value})
                return {"ok": True, "sent_count": len(self.sent)}

            async def logout(self) -> dict[str, Any]:
                return {"ok": True}

        with tempfile.TemporaryDirectory() as tmpdir:
            db = Database(Path(tmpdir) / "wa.db")
            wa_mock = MockWAClient()
            app = create_app(db=db, client=MockBinanceClient(), wa_client=wa_mock)
            with TestClient(app) as tc:
                st = tc.get("/api/whatsapp/status")
                self.assertEqual(st.status_code, 200)
                self.assertTrue(st.json()["connected"])

                rg = tc.post("/api/whatsapp/resolve-group", json={"invite_link": "https://chat.whatsapp.com/ABC123DEF456GHI789"})
                self.assertEqual(rg.status_code, 200)
                self.assertEqual(rg.json()["group_id"], "123456@g.us")

                # Verify zero rate caps: send 5 back-to-back messages immediately
                for _ in range(5):
                    r = tc.post("/api/whatsapp/test")
                    self.assertEqual(r.status_code, 200)
                self.assertEqual(len(wa_mock.sent), 5)
                self.assertEqual(wa_mock.sent[0]["target_value"], "123456@g.us")


if __name__ == "__main__":
    unittest.main(verbosity=2)
