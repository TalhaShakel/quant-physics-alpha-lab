"""FastAPI entrypoint for Quant Physics Alpha Lab (strictly port 8086)."""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.backtester import evaluate_coin_all_models
from app.binance_client import BinanceVisionClient
from app.config import (
    APP_NAME,
    APP_VERSION,
    DISCOVERY_INTERVAL_SEC,
    HOST,
    LIVE_SCAN_INTERVAL_SEC,
    PORT,
    STATIC_DIR,
)
from app.db import Database
from app.engine import QuantPhysicsEngine
from app.physics_models import extract_latest_metrics


class SettingsPayload(BaseModel):
    exclude_tokenized_stocks: bool


def create_app(db: Database | None = None, client: BinanceVisionClient | None = None) -> FastAPI:
    database = db or Database()
    binance_client = client or BinanceVisionClient()
    engine = QuantPhysicsEngine(database, binance_client)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        bg_tasks: list[asyncio.Task[Any]] = []
        disable_bg = os.environ.get("QPAL_DISABLE_BG", "0") == "1"

        async def _live_scan_loop() -> None:
            await asyncio.sleep(3)
            while True:
                try:
                    await engine.run_live_scan()
                except Exception as exc:
                    database.log_error("scheduler.live_scan", str(exc))
                await asyncio.sleep(LIVE_SCAN_INTERVAL_SEC)

        async def _discovery_loop() -> None:
            await asyncio.sleep(5)
            while True:
                try:
                    await engine.run_discovery_tick()
                except Exception as exc:
                    database.log_error("scheduler.discovery", str(exc))
                await asyncio.sleep(DISCOVERY_INTERVAL_SEC)

        if not disable_bg:
            bg_tasks.append(asyncio.create_task(_live_scan_loop()))
            bg_tasks.append(asyncio.create_task(_discovery_loop()))

        try:
            yield
        finally:
            for t in bg_tasks:
                t.cancel()
            for t in bg_tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await t
            await binance_client.close()

    app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)
    app.state.db = database
    app.state.client = binance_client
    app.state.engine = engine

    # Mount static assets
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # --- PWA Shell Routes ---
    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/manifest.json", include_in_schema=False)
    async def serve_manifest() -> FileResponse:
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    async def serve_sw() -> FileResponse:
        return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")

    # --- REST API Endpoints ---
    @app.get("/api/health")
    async def get_health() -> dict[str, Any]:
        coins = database.list_active_coins()
        return {
            "status": "ok",
            "app": APP_NAME,
            "version": APP_VERSION,
            "port": PORT,
            "active_coins": len(coins),
            "open_trades": sum(1 for c in coins if c["status"] == "OPEN"),
        }

    @app.get("/api/radar")
    async def get_radar() -> dict[str, Any]:
        coins = database.list_active_coins()
        return {
            "active_coins": coins,
            "counts": {
                "total": len(coins),
                "open": sum(1 for c in coins if c["status"] == "OPEN"),
                "watching": sum(1 for c in coins if c["status"] == "WATCHING"),
            },
            "last_scan_duration_sec": engine.last_live_scan_duration,
            "next_discovery_sec": max(0, int(engine.next_discovery_at - __import__("time").time())),
        }

    @app.get("/api/system-status")
    async def get_system_status() -> dict[str, Any]:
        return engine.build_system_status()

    @app.get("/api/trades")
    async def get_trades(limit: int = 50) -> dict[str, Any]:
        trades = database.list_trade_history(limit=min(max(1, limit), 200))
        wins = sum(1 for t in trades if float(t["net_pnl_pct"]) > 0)
        total_pnl = round(sum(float(t["net_pnl_pct"]) for t in trades), 3)
        win_rate = round((wins / len(trades)) * 100.0, 1) if trades else 0.0
        return {
            "trades": trades,
            "summary": {
                "count": len(trades),
                "wins": wins,
                "losses": len(trades) - wins,
                "win_rate_pct": win_rate,
                "total_net_pnl_pct": total_pnl,
            },
        }

    @app.post("/api/scan-now")
    async def post_scan_now() -> dict[str, Any]:
        res = await engine.run_live_scan()
        return {"ok": True, **res}

    @app.post("/api/discover-now")
    async def post_discover_now() -> dict[str, Any]:
        try:
            run = await engine.run_discovery_tick()
            return {"ok": True, "run": run}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Discovery failed: {exc}") from exc

    @app.post("/api/backtest/{symbol}")
    async def post_backtest_symbol(symbol: str) -> dict[str, Any]:
        sym = symbol.upper().strip()
        if not sym.endswith("USDT"):
            sym += "USDT"
        try:
            klines_4h = await binance_client.fetch_4h_history(sym)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Binance Vision fetch failed for {sym}: {exc}") from exc

        if len(klines_4h) < 120:
            raise HTTPException(status_code=400, detail=f"Insufficient 4H history for {sym} ({len(klines_4h)} bars)")

        res = evaluate_coin_all_models(klines_4h)
        pa = res.pop("physics_arrays")
        latest = extract_latest_metrics(pa)
        return {
            "symbol": sym,
            "bars_available": res["bars_available"],
            "passed": res["passed"],
            "assigned_model": res["assigned_model"],
            "best_qualification": res["best_qualification"],
            "models": res["models"],
            "latest_physics": latest,
        }

    @app.delete("/api/coins/{symbol}")
    async def delete_active_coin(symbol: str) -> JSONResponse:
        sym = symbol.upper().strip()
        coin = database.get_active_coin(sym)
        if not coin:
            raise HTTPException(status_code=404, detail=f"{sym} not found in active universe")
        database.remove_active_coin(sym)
        database.log_universe_event("MANUAL_REMOVE", sym, "Removed manually from UI", model=coin["assigned_model"])
        return JSONResponse({"ok": True, "removed": sym})

    @app.post("/api/settings")
    async def update_settings(payload: SettingsPayload) -> dict[str, Any]:
        database.set_setting("exclude_tokenized_stocks", "true" if payload.exclude_tokenized_stocks else "false")
        return {"ok": True, "exclude_tokenized_stocks": payload.exclude_tokenized_stocks}

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False)
