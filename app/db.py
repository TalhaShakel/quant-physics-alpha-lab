"""SQLite persistence layer for Quant Physics Alpha Lab (isolated DB on port 8086)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.config import DB_PATH


class Database:
    """Thread-safe SQLite store for active universe, locked trades, cooldowns, and flight recorder."""

    def __init__(self, db_path: Path | str = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS active_coins (
                    symbol TEXT PRIMARY KEY,
                    assigned_model TEXT NOT NULL,
                    pf_1y REAL NOT NULL,
                    pf_6m REAL NOT NULL,
                    trades_1y INTEGER NOT NULL,
                    trades_6m INTEGER NOT NULL,
                    win_rate_1y REAL NOT NULL,
                    is_tokenized_stock INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'WATCHING', -- WATCHING or OPEN
                    direction TEXT,                           -- LONG or SHORT
                    is_locked INTEGER NOT NULL DEFAULT 0,
                    entry_price REAL,
                    stop_loss REAL,
                    initial_stop_loss REAL,
                    tp1 REAL,
                    tp2 REAL,
                    tp3_trail_dist REAL,
                    tp1_hit INTEGER NOT NULL DEFAULT 0,
                    tp2_hit INTEGER NOT NULL DEFAULT 0,
                    peak_price REAL,
                    trailing_stop REAL,
                    live_price REAL,
                    sigma_bv REAL,
                    confirmations_pct INTEGER NOT NULL DEFAULT 0,
                    confirmations_json TEXT NOT NULL DEFAULT '[]',
                    gate_state TEXT NOT NULL DEFAULT 'IDLE',
                    status_reason TEXT NOT NULL DEFAULT 'Awaiting 4H physics signal',
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    added_at REAL NOT NULL,
                    opened_at REAL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cooldowns (
                    symbol TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,        -- FAILED or MISSED_TP1
                    expires_at REAL NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS trade_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    assigned_model TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    exit_price REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp2 REAL NOT NULL,
                    tp1_hit INTEGER NOT NULL DEFAULT 0,
                    tp2_hit INTEGER NOT NULL DEFAULT 0,
                    exit_reason TEXT NOT NULL,
                    net_pnl_pct REAL NOT NULL,
                    opened_at REAL NOT NULL,
                    closed_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS discovery_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at REAL NOT NULL,
                    finished_at REAL NOT NULL,
                    duration_sec REAL NOT NULL,
                    total_5m_pairs INTEGER NOT NULL,
                    skipped_active INTEGER NOT NULL,
                    skipped_spike INTEGER NOT NULL,
                    skipped_failed_cd INTEGER NOT NULL,
                    skipped_missed_cd INTEGER NOT NULL,
                    skipped_filtered INTEGER NOT NULL,
                    skipped_funding INTEGER NOT NULL DEFAULT 0,
                    evaluated_count INTEGER NOT NULL,
                    passed_symbols_json TEXT NOT NULL,
                    top_rejected_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS universe_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    event_type TEXT NOT NULL,    -- ADDED, REMOVED_MISSED_TP1, TRADE_OPEN, TRADE_CLOSE, TP1_HIT, TP2_HIT, MANUAL_REMOVE
                    symbol TEXT NOT NULL,
                    model TEXT,
                    detail TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS error_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    source TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                """
            )
            # Default setting: exclude tokenized *BUSDT stocks by default
            for k, v in (
                ("exclude_tokenized_stocks", "true"),
                ("wa_enabled", "true"),
                ("wa_target_type", "self"),
                ("wa_target_value", ""),
                ("wa_target_label", "My Own Number (Self-Chat)"),
            ):
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, v),
                )
            try:
                conn.execute("ALTER TABLE discovery_runs ADD COLUMN skipped_funding INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass

    # --- Settings ---
    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- Active Coins ---
    def list_active_coins(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM active_coins
                ORDER BY CASE WHEN status = 'OPEN' THEN 0 ELSE 1 END,
                         confirmations_pct DESC,
                         pf_1y DESC
                """
            ).fetchall()
            return [self._hydrate_coin(dict(r)) for r in rows]

    def get_active_coin(self, symbol: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM active_coins WHERE symbol = ?", (symbol.upper(),)
            ).fetchone()
            return self._hydrate_coin(dict(row)) if row else None

    def _hydrate_coin(self, row: dict[str, Any]) -> dict[str, Any]:
        row["confirmations"] = json.loads(row.pop("confirmations_json", "[]") or "[]")
        row["metrics"] = json.loads(row.pop("metrics_json", "{}") or "{}")
        row["is_locked"] = bool(row.get("is_locked", 0))
        row["is_tokenized_stock"] = bool(row.get("is_tokenized_stock", 0))
        row["tp1_hit"] = bool(row.get("tp1_hit", 0))
        row["tp2_hit"] = bool(row.get("tp2_hit", 0))
        return row

    def upsert_active_coin(self, coin: dict[str, Any]) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO active_coins (
                    symbol, assigned_model, pf_1y, pf_6m, trades_1y, trades_6m, win_rate_1y,
                    is_tokenized_stock, status, direction, is_locked,
                    entry_price, stop_loss, initial_stop_loss, tp1, tp2, tp3_trail_dist,
                    tp1_hit, tp2_hit, peak_price, trailing_stop, live_price, sigma_bv,
                    confirmations_pct, confirmations_json, gate_state, status_reason, metrics_json,
                    added_at, opened_at, updated_at
                ) VALUES (
                    :symbol, :assigned_model, :pf_1y, :pf_6m, :trades_1y, :trades_6m, :win_rate_1y,
                    :is_tokenized_stock, :status, :direction, :is_locked,
                    :entry_price, :stop_loss, :initial_stop_loss, :tp1, :tp2, :tp3_trail_dist,
                    :tp1_hit, :tp2_hit, :peak_price, :trailing_stop, :live_price, :sigma_bv,
                    :confirmations_pct, :confirmations_json, :gate_state, :status_reason, :metrics_json,
                    :added_at, :opened_at, :updated_at
                )
                ON CONFLICT(symbol) DO UPDATE SET
                    assigned_model = excluded.assigned_model,
                    pf_1y = excluded.pf_1y,
                    pf_6m = excluded.pf_6m,
                    trades_1y = excluded.trades_1y,
                    trades_6m = excluded.trades_6m,
                    win_rate_1y = excluded.win_rate_1y,
                    is_tokenized_stock = excluded.is_tokenized_stock,
                    status = excluded.status,
                    direction = excluded.direction,
                    is_locked = excluded.is_locked,
                    entry_price = excluded.entry_price,
                    stop_loss = excluded.stop_loss,
                    initial_stop_loss = excluded.initial_stop_loss,
                    tp1 = excluded.tp1,
                    tp2 = excluded.tp2,
                    tp3_trail_dist = excluded.tp3_trail_dist,
                    tp1_hit = excluded.tp1_hit,
                    tp2_hit = excluded.tp2_hit,
                    peak_price = excluded.peak_price,
                    trailing_stop = excluded.trailing_stop,
                    live_price = excluded.live_price,
                    sigma_bv = excluded.sigma_bv,
                    confirmations_pct = excluded.confirmations_pct,
                    confirmations_json = excluded.confirmations_json,
                    gate_state = excluded.gate_state,
                    status_reason = excluded.status_reason,
                    metrics_json = excluded.metrics_json,
                    opened_at = excluded.opened_at,
                    updated_at = excluded.updated_at
                """,
                {
                    "symbol": coin["symbol"].upper(),
                    "assigned_model": coin["assigned_model"],
                    "pf_1y": float(coin["pf_1y"]),
                    "pf_6m": float(coin["pf_6m"]),
                    "trades_1y": int(coin["trades_1y"]),
                    "trades_6m": int(coin.get("trades_6m", 0)),
                    "win_rate_1y": float(coin.get("win_rate_1y", 0.0)),
                    "is_tokenized_stock": 1 if coin.get("is_tokenized_stock") else 0,
                    "status": coin.get("status", "WATCHING"),
                    "direction": coin.get("direction"),
                    "is_locked": 1 if coin.get("is_locked") else 0,
                    "entry_price": coin.get("entry_price"),
                    "stop_loss": coin.get("stop_loss"),
                    "initial_stop_loss": coin.get("initial_stop_loss"),
                    "tp1": coin.get("tp1"),
                    "tp2": coin.get("tp2"),
                    "tp3_trail_dist": coin.get("tp3_trail_dist"),
                    "tp1_hit": 1 if coin.get("tp1_hit") else 0,
                    "tp2_hit": 1 if coin.get("tp2_hit") else 0,
                    "peak_price": coin.get("peak_price"),
                    "trailing_stop": coin.get("trailing_stop"),
                    "live_price": coin.get("live_price"),
                    "sigma_bv": coin.get("sigma_bv"),
                    "confirmations_pct": int(coin.get("confirmations_pct", 0)),
                    "confirmations_json": json.dumps(coin.get("confirmations", [])),
                    "gate_state": coin.get("gate_state", "IDLE"),
                    "status_reason": coin.get("status_reason", ""),
                    "metrics_json": json.dumps(coin.get("metrics", {})),
                    "added_at": float(coin.get("added_at", now)),
                    "opened_at": coin.get("opened_at"),
                    "updated_at": now,
                },
            )

    def remove_active_coin(self, symbol: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM active_coins WHERE symbol = ?", (symbol.upper(),))
            return cur.rowcount > 0

    # --- Cooldowns ---
    def set_cooldown(self, symbol: str, reason: str, duration_sec: float, details: dict[str, Any] | None = None) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cooldowns (symbol, reason, expires_at, details_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    reason = excluded.reason,
                    expires_at = excluded.expires_at,
                    details_json = excluded.details_json,
                    updated_at = excluded.updated_at
                """,
                (symbol.upper(), reason, now + duration_sec, json.dumps(details or {}), now),
            )

    def get_active_cooldowns(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        ts = now if now is not None else time.time()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM cooldowns WHERE expires_at <= ?", (ts,))
            rows = conn.execute("SELECT * FROM cooldowns WHERE expires_at > ?", (ts,)).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d.pop("details_json", "{}") or "{}")
                out[d["symbol"]] = d
            return out

    # --- Trade History ---
    def record_closed_trade(self, trade: dict[str, Any]) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO trade_history (
                    symbol, assigned_model, direction, entry_price, exit_price,
                    stop_loss, tp1, tp2, tp1_hit, tp2_hit, exit_reason, net_pnl_pct,
                    opened_at, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade["symbol"].upper(),
                    trade["assigned_model"],
                    trade["direction"],
                    float(trade["entry_price"]),
                    float(trade["exit_price"]),
                    float(trade["stop_loss"]),
                    float(trade["tp1"]),
                    float(trade["tp2"]),
                    1 if trade.get("tp1_hit") else 0,
                    1 if trade.get("tp2_hit") else 0,
                    trade["exit_reason"],
                    float(trade["net_pnl_pct"]),
                    float(trade["opened_at"]),
                    float(trade["closed_at"]),
                ),
            )
            return int(cur.lastrowid)

    def list_trade_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trade_history ORDER BY closed_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Discovery Telemetry ---
    def record_discovery_run(self, run: dict[str, Any]) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO discovery_runs (
                    started_at, finished_at, duration_sec, total_5m_pairs,
                    skipped_active, skipped_spike, skipped_failed_cd, skipped_missed_cd,
                    skipped_filtered, skipped_funding, evaluated_count, passed_symbols_json, top_rejected_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(run["started_at"]),
                    float(run["finished_at"]),
                    float(run["duration_sec"]),
                    int(run["total_5m_pairs"]),
                    int(run["skipped_active"]),
                    int(run["skipped_spike"]),
                    int(run["skipped_failed_cd"]),
                    int(run["skipped_missed_cd"]),
                    int(run.get("skipped_filtered", 0)),
                    int(run.get("skipped_funding", 0)),
                    int(run["evaluated_count"]),
                    json.dumps(run.get("passed_symbols", [])),
                    json.dumps(run.get("top_rejected", [])),
                ),
            )
            return int(cur.lastrowid)

    def get_latest_discovery_run(self) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_runs ORDER BY finished_at DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["passed_symbols"] = json.loads(d.pop("passed_symbols_json", "[]") or "[]")
            d["top_rejected"] = json.loads(d.pop("top_rejected_json", "[]") or "[]")
            return d

    # --- Universe Events ---
    def log_universe_event(self, event_type: str, symbol: str, detail: str, model: str | None = None) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO universe_events (ts, event_type, symbol, model, detail) VALUES (?, ?, ?, ?, ?)",
                (time.time(), event_type, symbol.upper(), model, detail),
            )

    def list_universe_events(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM universe_events ORDER BY ts DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Error Logs ---
    def log_error(self, source: str, message: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO error_logs (ts, source, message) VALUES (?, ?, ?)",
                (time.time(), source, str(message)[:1000]),
            )

    def list_errors(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM error_logs ORDER BY ts DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
