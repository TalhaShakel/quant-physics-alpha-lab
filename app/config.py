"""Central configuration for Quant Physics Alpha Lab (Port 8086)."""

from pathlib import Path

APP_NAME = "Quant Physics Alpha Lab"
APP_VERSION = "1.0.9"
HOST = "127.0.0.1"
PORT = 8086

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "quant_physics_lab.db"
STATIC_DIR = BASE_DIR / "static"

# Primary Binance Vision API v3 + official identical-schema Binance Spot v3 failover mirrors
BINANCE_VISION_BASE_URL = "https://data-api.binance.vision/api/v3"
BINANCE_SPOT_MIRRORS = (
    "https://data-api.binance.vision/api/v3",
    "https://api.binance.com/api/v3",
    "https://api1.binance.com/api/v3",
    "https://api2.binance.com/api/v3",
    "https://api3.binance.com/api/v3",
    "https://api4.binance.com/api/v3",
    "https://api-gcp.binance.com/api/v3",
)
# Optional Binance Futures public premium index for Funding/Crowding Guard
BINANCE_FAPI_BASE_URL = "https://fapi.binance.com/fapi/v1"
HTTP_TIMEOUT_SEC = 15.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Backtest & Qualification Rules
BARS_1Y_4H = 2190       # 365 days * 6 bars/day
BARS_6M_4H = 1095       # 182.5 days * 6 bars/day
WARMUP_BARS_4H = 60     # Warmup before scoring signals
ROUND_TRIP_FEE = 0.0010  # 0.10% round-trip fee

MIN_1Y_PF = 1.30
MIN_6M_PF = 1.15
MIN_TRADES = 10

# Pure-Math Signal Model Thresholds
KALMAN_VR_WINDOW = 48
KALMAN_VR_MAX = 0.85
KALMAN_OU_HALF_LIFE_MAX = 25.0
KALMAN_Z_THRESHOLD = 2.0

BIPOWER_WINDOW = 24
BIPOWER_JUMP_SHARE_MIN = 0.35
BIPOWER_JUMP_SIGMA_MULT = 2.0
BIPOWER_OFI_SHORT_MAX = 0.15
BIPOWER_OFI_LONG_MIN = -0.15

SHANNON_WINDOW = 36
SHANNON_BINS = 8
SHANNON_ENTROPY_MAX = 0.72
SHANNON_OFI_WINDOW = 6
SHANNON_OFI_THRESHOLD = 0.08

# Risk & Targets (in units of Bipower Diffusion Volatility sigma_BV)
SL_SIGMA_MULT = 1.8
TP1_SIGMA_MULT = 1.2
TP2_SIGMA_MULT = 2.0
TP3_TRAIL_SIGMA_MULT = 2.2

# Confirmation & Trade Entry Thresholds
MIN_CONFIRMATIONS_TO_OPEN = 3  # 60% (3 of 5 confirmations) + active signal
FUNDING_CROWDING_LIMIT = 0.0005  # 0.05% per 8h funding rate guard

# 15-Minute Auto-Discovery Engine
DISCOVERY_INTERVAL_SEC = 900       # 15 minutes
LIVE_SCAN_INTERVAL_SEC = 60        # 60-second live monitor
MIN_24H_VOLUME_USD = 5_000_000.0   # $5M 24h quote volume floor
MAX_24H_SPIKE_PCT = 18.0           # Skip coins with |24h change| >= 18%
MAX_EVAL_PER_TICK = 25             # Up to 25 untried coins per 15m tick
MAX_ACTIVE_SLOTS = 20              # Up to 20 active coins
FAILED_COOLDOWN_SEC = 24 * 3600    # 24h cooldown for failed coins
MISSED_COOLDOWN_SEC = 4 * 3600     # 4h cooldown for missed WATCHING past TP1

# Stablecoins & Fiat-pegged base assets to exclude from discovery
STABLECOIN_BASES = frozenset({
    "USDC", "FDUSD", "TUSD", "BUSD", "USDP", "DAI", "EUR", "AEUR",
    "USDE", "USD1", "EURI", "XUSD", "BFUSD", "PAX", "UST", "USTC",
    "PYUSD", "GUSD", "SUSD", "LUSD", "FRAX", "RLUSD", "USDT", "GBP",
    "AUD", "TRY", "BRL", "ARS", "BIDR", "IDRT", "NGN", "RUB", "UAH",
    "PLN", "RON", "ZAR", "JPY", "MXN", "COP", "CZK",
})

MODEL_NAMES = ("KALMAN_VR", "BIPOWER_JUMP", "SHANNON_OFI")

# Local WhatsApp QR Bridge (zero message caps)
WA_BRIDGE_URL = "http://127.0.0.1:8096"
