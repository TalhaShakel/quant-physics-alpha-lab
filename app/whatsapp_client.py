"""WhatsApp QR Bridge client & Trade Journal message formatters (Zero message caps)."""

from __future__ import annotations

import datetime
import math
from typing import Any

import httpx

from app.config import APP_NAME, APP_VERSION, WA_BRIDGE_URL


def _fmt_px(val: float | None) -> str:
    if val is None or not math.isfinite(float(val)):
        return "-"
    v = float(val)
    if v >= 1000:
        return f"{v:,.2f}"
    if v >= 1:
        return f"{v:.4f}"
    return f"{v:.6f}"


def _now_pkt() -> str:
    pkt = datetime.timezone(datetime.timedelta(hours=5))
    return datetime.datetime.now(tz=pkt).strftime("%d %b %Y %I:%M %p PKT")


def _safe_lev_summary(entry: float | None, sl: float | None) -> tuple[int, float]:
    if not entry or not sl or entry <= 0:
        return 1, 0.0
    sl_dist = abs(float(entry) - float(sl)) / float(entry)
    if sl_dist <= 0.0005:
        return 1, 0.0
    safe_lev = max(1, min(20, int(0.45 // sl_dist)))
    return safe_lev, round(sl_dist * 100.0, 2)


def _simple_model(model: str) -> str:
    if model == "KALMAN_VR":
        return "Snap-Back (KALMAN_VR)"
    if model == "BIPOWER_JUMP":
        return "Spike Fade (BIPOWER_JUMP)"
    if model == "SHANNON_OFI":
        return "Squeeze Move (SHANNON_OFI)"
    return model


def format_trade_open_msg(
    symbol: str,
    model: str,
    direction: str,
    entry: float,
    sl: float,
    tp1: float,
    tp2: float,
    tp3_trail_dist: float,
    conf_pct: int,
    pf_1y: float,
    pf_6m: float,
    win_rate_1y: float,
) -> str:
    side = "BUY / LONG" if direction == "LONG" else "SELL / SHORT"
    lev, sl_pct = _safe_lev_summary(entry, sl)
    return "\n".join(
        [
            f"*NEW TRADE OPENED — {symbol}*",
            f"Direction: *{side}*",
            f"Strategy: {_simple_model(model)}",
            f"Time: {_now_pkt()}",
            "",
            "*EXACT LEVELS (LOCKED)*",
            f"Entry: `{_fmt_px(entry)}`",
            f"Stop Loss: `{_fmt_px(sl)}` ({sl_pct:.2f}%)",
            f"Target 1 (40% + BE): `{_fmt_px(tp1)}`",
            f"Target 2 (30%): `{_fmt_px(tp2)}`",
            f"TP3 Trail Dist (30%): `{_fmt_px(tp3_trail_dist)}`",
            "",
            f"Safe Leverage: *{lev}x* (liq >= 2x beyond SL)",
            f"Confirmations: {conf_pct}% | 1Y PF {pf_1y:.2f} | 6M PF {pf_6m:.2f} | Win {win_rate_1y:.0f}%",
        ]
    )


def format_tp_hit_msg(
    symbol: str,
    model: str,
    direction: str,
    stage: str,
    hit_price: float,
    new_sl: float,
    live_price: float,
) -> str:
    if stage == "TP1":
        action = "40% profit booked & Stop Loss moved to Entry (Breakeven)."
    else:
        action = "30% profit booked & remaining 30% trailing by 2.2x sigma_BV."
    return "\n".join(
        [
            f"*{stage} HIT — {symbol} ({direction})*",
            f"Strategy: {_simple_model(model)}",
            f"Hit Level: `{_fmt_px(hit_price)}` | Live: `{_fmt_px(live_price)}`",
            f"Updated SL: `{_fmt_px(new_sl)}`",
            f"Action: {action}",
            f"Time: {_now_pkt()}",
        ]
    )


def format_trade_close_msg(
    symbol: str,
    model: str,
    direction: str,
    entry: float,
    exit_price: float,
    exit_reason: str,
    net_pnl_pct: float,
    tp1_hit: bool,
    tp2_hit: bool,
    total_trades: int,
    wins: int,
    win_rate_pct: float,
    cum_net_pnl_pct: float,
) -> str:
    outcome = "WIN" if net_pnl_pct > 0 else "LOSS"
    pnl_sign = "+" if net_pnl_pct >= 0 else ""
    cum_sign = "+" if cum_net_pnl_pct >= 0 else ""
    targets_note = "TP1+TP2" if tp2_hit else ("TP1" if tp1_hit else "None")
    return "\n".join(
        [
            f"*TRADE JOURNAL CLOSE — {symbol} ({outcome})*",
            f"Direction: {direction} | Strategy: {_simple_model(model)}",
            f"Entry: `{_fmt_px(entry)}` -> Exit: `{_fmt_px(exit_price)}`",
            f"Reason: {exit_reason} | Targets Hit: {targets_note}",
            f"Net PnL (after 0.10% fee): *{pnl_sign}{net_pnl_pct:.2f}%*",
            "",
            "*UPDATED JOURNAL STATS*",
            f"Closed Trades: {total_trades} (Wins: {wins}, Losses: {total_trades - wins})",
            f"Win Rate: {win_rate_pct:.1f}%",
            f"Cumulative Net PnL: *{cum_sign}{cum_net_pnl_pct:.2f}%*",
            f"Time: {_now_pkt()}",
        ]
    )


def format_universe_update_msg(event_type: str, symbol: str, model: str | None, detail: str) -> str:
    return "\n".join(
        [
            f"*UNIVERSE UPDATE — {symbol}*",
            f"Event: {event_type}" + (f" | Model: {model}" if model else ""),
            f"{detail}",
            f"Time: {_now_pkt()}",
        ]
    )


def format_test_msg() -> str:
    return "\n".join(
        [
            f"*{APP_NAME} v{APP_VERSION} — TEST CONNECTED*",
            "WhatsApp Trade Journal bridge is live!",
            "Every OPEN signal, TP1/TP2 hit, Closed Trade Journal, and Universe update will arrive here with zero message limits.",
            f"Time: {_now_pkt()}",
        ]
    )


class WhatsAppBridgeClient:
    """Async HTTP client talking to the local Baileys QR bridge (127.0.0.1:8096)."""

    def __init__(self, base_url: str = WA_BRIDGE_URL) -> None:
        self.base_url = base_url.rstrip("/")

    async def get_status(self, refresh_groups: bool = False) -> dict[str, Any]:
        params = {"refresh_groups": "1"} if refresh_groups else None
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(f"{self.base_url}/status", params=params)
                if resp.status_code == 200:
                    return resp.json()
                return {
                    "ok": False,
                    "bridge_online": True,
                    "connected": False,
                    "state": "ERROR",
                    "last_error": f"Bridge HTTP {resp.status_code}",
                }
        except Exception as exc:
            return {
                "ok": False,
                "bridge_online": False,
                "connected": False,
                "state": "BRIDGE_OFFLINE",
                "qr_data_url": "",
                "self_number": "",
                "groups": [],
                "sent_count": 0,
                "last_error": f"WhatsApp bridge offline ({exc})",
            }

    async def resolve_group(self, invite_link: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                f"{self.base_url}/resolve-group",
                json={"invite_link": invite_link},
            )
            data = resp.json()
            if resp.status_code != 200 or not data.get("ok"):
                raise RuntimeError(data.get("error", f"HTTP {resp.status_code}"))
            return data

    async def send_message(
        self,
        message: str,
        target_type: str = "self",
        target_value: str = "",
    ) -> dict[str, Any]:
        """Send immediately with zero rate caps / zero daily limits."""
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                f"{self.base_url}/send",
                json={
                    "message": message,
                    "target_type": target_type,
                    "target_value": target_value,
                },
            )
            return resp.json()

    async def logout(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{self.base_url}/logout")
            return resp.json()
