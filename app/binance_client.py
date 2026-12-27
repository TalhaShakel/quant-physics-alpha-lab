"""Async Binance Vision REST client with automatic Spot v3 mirror failover on 403/451."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.config import (
    BARS_1Y_4H,
    BINANCE_FAPI_BASE_URL,
    BINANCE_SPOT_MIRRORS,
    BINANCE_VISION_BASE_URL,
    HTTP_TIMEOUT_SEC,
    USER_AGENT,
    WARMUP_BARS_4H,
)


def parse_binance_klines(raw_rows: list[list[Any]]) -> list[dict[str, float]]:
    """Normalize Binance kline arrays into typed dictionaries."""
    out: list[dict[str, float]] = []
    for row in raw_rows:
        if len(row) < 11:
            continue
        out.append(
            {
                "open_time": float(row[0]),
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
                "close_time": float(row[6]),
                "quote_volume": float(row[7]),
                "trades": float(row[8]),
                "taker_buy_base": float(row[9]),
                "taker_buy_quote": float(row[10]),
            }
        )
    return out


class BinanceVisionClient:
    """Async market data client targeting Binance Vision with automatic Spot v3 mirror failover."""

    def __init__(
        self,
        base_url: str = BINANCE_VISION_BASE_URL,
        mirrors: tuple[str, ...] = BINANCE_SPOT_MIRRORS,
    ) -> None:
        primary = base_url.rstrip("/")
        ordered = [primary] + [m.rstrip("/") for m in mirrors if m.rstrip("/") != primary]
        self.mirrors: list[str] = ordered
        self.active_base_url: str = primary
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=HTTP_TIMEOUT_SEC,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                    "Accept-Language": "en-US,en;q=0.9",
                },
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET JSON from active mirror, automatically failing over on 403/451/429/5xx/network errors."""
        client = await self._get_client()
        # Try currently active mirror first, then remaining mirrors
        candidates = [self.active_base_url] + [m for m in self.mirrors if m != self.active_base_url]
        last_exc: Exception | None = None

        for base in candidates:
            url = f"{base}{path}"
            try:
                resp = await client.get(url, params=params)
                if resp.status_code in (403, 451, 418, 429, 500, 502, 503, 504):
                    last_exc = httpx.HTTPStatusError(
                        f"HTTP {resp.status_code} on {url}",
                        request=resp.request,
                        response=resp,
                    )
                    continue
                resp.raise_for_status()
                self.active_base_url = base
                return resp.json()
            except httpx.HTTPStatusError as exc:
                # 400 Bad Request (e.g. invalid symbol) should fail immediately without cycling mirrors
                if exc.response is not None and exc.response.status_code == 400:
                    raise
                last_exc = exc
            except (httpx.RequestError, ValueError) as exc:
                last_exc = exc

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"All Binance mirrors failed for {path}")

    async def fetch_24h_tickers(self) -> list[dict[str, Any]]:
        """Fetch all 24h ticker statistics."""
        data = await self._get_json("/ticker/24hr")
        if not isinstance(data, list):
            return []
        return data

    async def fetch_klines(
        self,
        symbol: str,
        interval: str = "4h",
        limit: int = 500,
        end_time: int | None = None,
    ) -> list[dict[str, float]]:
        """Fetch klines from Binance Vision Spot, falling back to Binance Futures (fapi) for Futures-only pairs."""
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "interval": interval,
            "limit": min(max(1, limit), 1000),
        }
        if end_time is not None:
            params["endTime"] = int(end_time)
        try:
            data = await self._get_json("/klines", params=params)
            return parse_binance_klines(data if isinstance(data, list) else [])
        except httpx.HTTPStatusError as exc:
            if exc.response is not None and exc.response.status_code == 400:
                # Coin may be Futures-only (e.g. FIGHTUSDT) — fallback to identical-schema fapi/v1/klines
                client = await self._get_client()
                f_resp = await client.get(f"{BINANCE_FAPI_BASE_URL}/klines", params=params)
                if f_resp.status_code == 200:
                    f_data = f_resp.json()
                    return parse_binance_klines(f_data if isinstance(f_data, list) else [])
            raise

    async def fetch_4h_history(
        self,
        symbol: str,
        total_bars: int = BARS_1Y_4H + WARMUP_BARS_4H,
    ) -> list[dict[str, float]]:
        """Fetch up to `total_bars` 4H klines via backward pagination (3 requests for ~2250 bars)."""
        collected: list[dict[str, float]] = []
        end_time: int | None = None
        remaining = total_bars

        while remaining > 0:
            batch_limit = min(1000, remaining)
            batch = await self.fetch_klines(symbol, interval="4h", limit=batch_limit, end_time=end_time)
            if not batch:
                break
            collected = batch + collected
            remaining -= len(batch)
            if len(batch) < batch_limit:
                break
            end_time = int(batch[0]["open_time"]) - 1
            await asyncio.sleep(0.05)

        seen: set[float] = set()
        deduped: list[dict[str, float]] = []
        for k in sorted(collected, key=lambda x: x["open_time"]):
            ot = k["open_time"]
            if ot not in seen:
                seen.add(ot)
                deduped.append(k)
        return deduped[-total_bars:]

    async def fetch_15m_klines(self, symbol: str, limit: int = 32) -> list[dict[str, float]]:
        """Fetch recent 15m klines for OFI micro-confirmation & wick tracking."""
        return await self.fetch_klines(symbol, interval="15m", limit=limit)

    async def fetch_funding_rate(self, symbol: str) -> tuple[float | None, str]:
        """Fetch latest Binance Futures funding rate for Crowding Guard, with graceful fallback."""
        try:
            client = await self._get_client()
            resp = await client.get(
                f"{BINANCE_FAPI_BASE_URL}/premiumIndex",
                params={"symbol": symbol.upper()},
                timeout=4.0,
            )
            if resp.status_code == 200:
                payload = resp.json()
                rate = payload.get("lastFundingRate")
                if rate is not None:
                    return float(rate), "fapi_funding"
        except Exception:
            pass
        return None, "spot_crowding_proxy"

    async def fetch_all_funding_rates(self) -> dict[str, float]:
        """Bulk-fetch all Binance Futures funding rates in one call for Discovery filtering."""
        try:
            client = await self._get_client()
            resp = await client.get(f"{BINANCE_FAPI_BASE_URL}/premiumIndex", timeout=6.0)
            if resp.status_code == 200:
                rows = resp.json()
                if isinstance(rows, list):
                    out: dict[str, float] = {}
                    for r in rows:
                        sym = str(r.get("symbol", "")).upper()
                        rate = r.get("lastFundingRate")
                        if sym and rate is not None:
                            try:
                                out[sym] = float(rate)
                            except (TypeError, ValueError):
                                continue
                    return out
        except Exception:
            pass
        return {}
