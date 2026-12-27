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
from app.whatsapp_client import WhatsAppBridgeClient, format_test_msg


class SettingsPayload(BaseModel):
    exclude_tokenized_stocks: bool


class WhatsAppConfigPayload(BaseModel):
    enabled: bool = True
    target_type: str = 'self'
    target_value: str = ''
    target_label: str = 'My Own Number (Self-Chat)'


class WhatsAppInvitePayload(BaseModel):
    invite_link: str


def create_app(
    db: Database | None = None,
    client: BinanceVisionClient | None = None,
    wa_client: WhatsAppBridgeClient | None = None,
) -> FastAPI:
    database = db or Database()
    binance_client = client or BinanceVisionClient()
    whatsapp = wa_client or WhatsAppBridgeClient()
    engine = QuantPhysicsEngine(database, binance_client, wa_client=whatsapp)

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
    app.state.wa_client = whatsapp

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


    # --- WhatsApp QR & Trade Journal Routes (Zero Message Limits) ---
    @app.get("/api/whatsapp/status")
    async def get_whatsapp_status(refresh_groups: int = 0) -> dict[str, Any]:
        bridge = await whatsapp.get_status(refresh_groups=bool(refresh_groups))
        return {
            **bridge,
            "enabled": database.get_setting("wa_enabled", "true").lower() == "true",
            "target_type": database.get_setting("wa_target_type", "self"),
            "target_value": database.get_setting("wa_target_value", ""),
            "target_label": database.get_setting("wa_target_label", "My Own Number (Self-Chat)"),
        }

    @app.post("/api/whatsapp/config")
    async def post_whatsapp_config(payload: WhatsAppConfigPayload) -> dict[str, Any]:
        t_type = payload.target_type.strip().lower()
        if t_type not in ("self", "group_jid", "group_invite", "phone"):
            raise HTTPException(status_code=400, detail="Invalid target_type")
        database.set_setting("wa_enabled", "true" if payload.enabled else "false")
        database.set_setting("wa_target_type", t_type)
        database.set_setting("wa_target_value", payload.target_value.strip())
        database.set_setting("wa_target_label", payload.target_label.strip() or t_type)
        return {
            "ok": True,
            "enabled": payload.enabled,
            "target_type": t_type,
            "target_value": payload.target_value.strip(),
            "target_label": payload.target_label.strip() or t_type,
        }

    @app.post("/api/whatsapp/resolve-group")
    async def post_whatsapp_resolve_group(payload: WhatsAppInvitePayload) -> dict[str, Any]:
        link = payload.invite_link.strip()
        if not link:
            raise HTTPException(status_code=400, detail="Invite link required")
        try:
            res = await whatsapp.resolve_group(link)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        gid = res["group_id"]
        subject = res.get("subject") or gid
        database.set_setting("wa_target_type", "group_jid")
        database.set_setting("wa_target_value", gid)
        database.set_setting("wa_target_label", subject)
        return {"ok": True, "group_id": gid, "subject": subject}

    @app.post("/api/whatsapp/test")
    async def post_whatsapp_test() -> dict[str, Any]:
        t_type = database.get_setting("wa_target_type", "self")
        t_val = database.get_setting("wa_target_value", "")
        try:
            res = await whatsapp.send_message(format_test_msg(), target_type=t_type, target_value=t_val)
            if not res.get("ok"):
                raise HTTPException(status_code=400, detail=res.get("error", "Send failed"))
            return {"ok": True, **res}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"WhatsApp send failed: {exc}") from exc

    @app.post("/api/whatsapp/logout")
    async def post_whatsapp_logout() -> dict[str, Any]:
        try:
            res = await whatsapp.logout()
            return {"ok": True, **res}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"WhatsApp logout failed: {exc}") from exc

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False)
