# Quant Physics Alpha Lab (Port 8086)

Standalone Python (**FastAPI** + **SQLite**) and **Vanilla JS PWA** strictly running on **http://127.0.0.1:8086**, completely isolated from any application on port 8085.

## Core Architecture
- **Zero Retail Indicators**: Exclusively uses state-space Kalman filtering, Lo-MacKinlay Variance Ratio `VR(4)`, Ornstein-Uhlenbeck half-life `tau_1/2`, Barndorff-Nielsen & Shephard Realized/Bipower Variation (`RV`, `BV`, `J_share`, `sigma_BV`), normalized 8-bin Shannon Entropy `H`, and Taker Orderflow Imbalance (`OFI_1`, `OFI_6`, `OFI_15m`) on **Binance Vision** (`https://data-api.binance.vision/api/v3`).
- **3 Pure-Math Signal Models (4H)** with 1-Year (`2190` bars) & 6-Month (`1095` bars) backtesting (`0.10%` round-trip fee, pass criteria `1Y_PF >= 1.30`, `6M_PF >= 1.15`, `Trades >= 10`) assigning only the single highest-PF passing model per coin:
  1. `KALMAN_VR` — State-Space Mean Reversion
  2. `BIPOWER_JUMP` — Jump-Diffusion Fade
  3. `SHANNON_OFI` — Entropy Compression + Orderflow Phase Transition
- **Strict Trade Lock**: Once a coin transitions from `WATCHING` to `OPEN`, `Entry`, `SL`, `TP1`, `TP2`, and `TP3` trailing distance (`2.2 * sigma_BV`) are strictly locked in SQLite until `SL` or final trailing `TP` hits (with breakeven stop lock on `TP1`).
- **15-Minute Auto-Discovery Engine**: Scans all Binance Vision USDT pairs with `>= $5M` 24h volume, evaluates up to 25 untried coins per tick, adds top-PF coins up to 20 active slots, auto-removes missed `WATCHING` coins past `TP1` (4h cooldown), and cools down failed coins for 24h.
- **Flight Recorder & System Tab**: Dedicated `System` tab + `GET /api/system-status` with 1-Click **Copy Report** diagnostic telemetry.

## Quick Start (Windows)
1. Extract this folder anywhere **outside** your port 8085 folder (e.g. `D:\quant_physics_alpha_lab`).
2. Double-click `start_app.bat`.
3. The app creates its own isolated `.venv`, installs dependencies, and opens `http://127.0.0.1:8086`.
