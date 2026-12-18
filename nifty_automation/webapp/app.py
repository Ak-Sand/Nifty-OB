import sys
import os
import re
import threading
import time
import sqlite3
import requests
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from typing import Dict, Optional, Set, Any, List
from datetime import datetime, timedelta, timezone
import asyncio
import json
import numpy as np
import pandas as pd
from loguru import logger

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Allow importing project modules
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.append(str(PROJECT_ROOT))

from integrations.dhan_client import DhanAPIClient, DhanConfig
from integrations.dhan_websocket import DhanWebSocket, ExchangeSegment, InstrumentType, TickData
from integrations.dhan_order_client import DhanOrderClient
from integrations.option_chain_features import OptionChainFeatures
from integrations.orderbook_features import OrderBookFeatures
from config.instrument_config import InstrumentManager
from gann import calculator as gann_calculator
from gann import order_block as gann_order_block
from gann import trade_strategy as gann_trade_strategy
from ml_models.trading_levels_generator import TradingLevelsGenerator
from ml_models.level_tracker import LevelTracker
from backtesting.engine import BacktestEngine
from ml_models.model_retraining_pipeline import ModelRetrainingPipeline
from services.pattern_analyzer import PatternService
from intelligence.news_agent import get_news_agent
from webapp.routers.gann import router as gann_router, register_state as _gann_register_state

# ── Shared constants (defined early — used throughout module) ──
IST = timezone(timedelta(hours=5, minutes=30))   # IST timezone object (UTC+5:30)
DB_PATH = "data/trading_metrics.db"              # Single source of truth for DB path


@contextmanager
def get_db(commit: bool = False):
    """Context manager for SQLite connections. Auto-closes; commits if commit=True."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        if commit:
            conn.commit()
    finally:
        conn.close()


app = FastAPI(title="NIFTY/SENSEX Levels Dashboard", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).parent / "static"


class _NoCacheStaticFiles(StaticFiles):
    """Always revalidate static assets so cockpit CSS/JS updates show after refresh."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp


app.mount("/static", _NoCacheStaticFiles(directory=STATIC_DIR), name="static")
app.include_router(gann_router, prefix="/api/gann")


# Initialize clients with error handling
try:
    dhan_client = DhanAPIClient()
    print("DhanAPIClient initialized successfully")
except Exception as e:
    print(f"ERROR: Failed to initialize DhanAPIClient: {e}")
    print(f"DhanAPIClient type: {type(dhan_client)}")
    raise

levels_generator = TradingLevelsGenerator(dhan_client=dhan_client)
level_tracker = LevelTracker(db_path=DB_PATH)
oc_feature_extractor = OptionChainFeatures(dhan_client)  # Real option chain features
ob_feature_extractor = OrderBookFeatures()                # Order book imbalance features
pattern_service = PatternService()                        # TA-Lib pattern analysis
LEVEL_CACHE: Dict[str, Dict[str, Any]] = {}
PATTERN_CACHE: Dict[str, Dict[str, Any]] = {}             # Cache for pattern analysis results
ACTIVE_SIGNALS: Dict[str, Dict[str, Any]] = {}  # Track active signals for outcome checking
HOLD_WINDOW_SECONDS = 3 * 60  # 3-minute cadence — scalping needs faster refresh

# ── Real-time option tick state ──
_dhan_ws: Optional[DhanWebSocket] = None          # global reference to Dhan WS
_event_loop = None                                 # asyncio event loop reference
OPTION_LTP_CACHE: Dict[str, float] = {}            # security_id → live LTP
OPTION_TICK_TS: Dict[str, float] = {}              # security_id → monotonic receipt time
INDEX_LTP_CACHE: Dict[str, float] = {}             # NIFTY/SENSEX/BANKNIFTY → live index
INDEX_TICK_TS: Dict[str, float] = {}                # symbol → monotonic receipt time
_FUTURES_META: Dict[str, Dict[str, Any]] = {}       # symbol → front-month fut contract
_FUTURES_SEC_TO_SYMBOL: Dict[str, str] = {}         # fut security_id → symbol
_FUTURES_LTP: Dict[str, float] = {}                 # symbol → live futures LTP
_FUTURES_TICK_TS: Dict[str, float] = {}             # symbol → monotonic receipt time
_oc_sec_id_meta: Dict[str, dict] = {}              # security_id → {strike, type, symbol}
_oc_ws_clients: Set[WebSocket] = set()             # option-stream WS clients
_oc_subscribed_ids: set = set()                    # currently subscribed option security IDs
_oc_pending_subscribe: Optional[dict] = None       # pending subscription request
_oc_focus_sec_ids_by_symbol: Dict[str, Set[str]] = {}  # symbol -> explicitly pinned MMM strike security IDs

# ── Risk Management State ──
_KILL_SWITCH_ENABLED: bool = False  # Operator-disabled; SL line remains the close path
_DAILY_LOSS_LIMIT: float = 5000.0   # Max daily loss allowed (₹) — kill switch triggers after this
_KILL_SWITCH_ACTIVE: bool = False   # When True, blocks new entries
_LIVE_REALIZED_LOSS_LIMIT: float = 1000.0
_LIVE_UNREALIZED_LOSS_LIMIT: float = 1500.0
_KILL_SWITCH_REASON: str = ""
_KILL_SWITCH_TRIGGER_DATE: str = ""
_KILL_SWITCH_CONTEXT: Dict[str, Any] = {}
_HARD_STOP_KILL_REASONS: Set[str] = {
    "LIVE_REALIZED_LOSS_LIMIT",
    "LIVE_UNREALIZED_LOSS_LIMIT",
    "LIVE_DAILY_LOSS_LIMIT",
}
# ── Trailing stop parameters (tuned for Indian index option premiums) ──
# Weekly NIFTY/BANKNIFTY/SENSEX premiums spike and mean-revert within seconds, so
# the stop arms late, locks only a quarter of the move, and keeps a wide buffer
# under the last print. Without this the first ratchet lands on top of price and
# gets tagged on the very next pullback.
_TRAILING_SL_PCT: float = 0.0      # 0 = auto-trail off; set via /api/set-trail-pct to re-enable
_TRAIL_ARM_PCT: float = 0.15       # Need +15% of entry in profit before trailing arms
_TRAIL_ARM_ABS: float = 8.0        # Or at least ₹8 premium move
_TRAIL_BUFFER_PCT: float = 0.08    # Keep trail at least 8% below live LTP
_TRAIL_CONFIRM_TICKS: int = 3      # A new high must hold this many fresh ticks
_TRAIL_STEP_FRACTION: float = 0.50 # Each raise closes only half the remaining gap
_TRAIL_MIN_STEP: float = 0.05      # Ignore sub-tick raises (one option tick)
_TICK_STALE_SECONDS: float = 3.0   # Trail/exit only on ticks newer than this
_EXPIRY_CACHE: Dict[str, Dict[str, Any]] = {}
_EXPIRY_CACHE_TTL_SECONDS: int = 4 * 60 * 60

# ── Live Trading State ──
_TRADING_MODE: str = "paper"        # "paper" or "live"
_TRADING_MODE_FILE = Path("data/trading_mode.json")
_POSITION_RISK_FILE = Path("data/position_risk.json")
_TRADE_LEDGER_LAST_TS: float = 0.0  # throttle Dhan trade-book ingest
dhan_order_client: Optional["DhanOrderClient"] = None
try:
    dhan_order_client = DhanOrderClient()
    logger.info("✓ DhanOrderClient ready for live trading")
except Exception as _oc_err:
    dhan_order_client = None
    logger.warning(f"DhanOrderClient init failed (live trading unavailable): {_oc_err}")
    import traceback; traceback.print_exc()

# ── Position SL/Target tracking ──
# posId → {"sl": float, "target": float, "trail_high": float, "high_streak": int,
#          "trail_armed": bool, "first_step_done": bool, "sl_manual": bool}
# "sl" is the single canonical active stop: the protective stop before any profit
# lock and the trailed stop afterwards. There is no separate trailing_sl value.
_POSITION_RISK: Dict[int, dict] = {}

# Positions with an exit already in flight, so SL / target / manual / kill-switch
# paths can never submit two SELL orders for the same position.
_EXIT_CLAIMS: Set[int] = set()
_EXIT_CLAIM_TS: Dict[int, float] = {}
_EXIT_CLAIMS_LOCK = threading.Lock()
# If a managed exit hangs (broker poll), release so the SL line can fire again.
_EXIT_CLAIM_MAX_SEC: float = float(os.environ.get("EXIT_CLAIM_MAX_SEC", "30") or 30)
# posId → monotonic time before which a failed exit must not be retried
_EXIT_RETRY_AFTER: Dict[int, float] = {}

# Index bracket setup execution claims (prevents double ATM trigger across 1s ticks)
_INDEX_BRACKET_CLAIMS: Set[int] = set()
_INDEX_BRACKET_CLAIMS_LOCK = threading.Lock()


def _claim_index_bracket(bracket_id: int) -> bool:
    with _INDEX_BRACKET_CLAIMS_LOCK:
        if bracket_id in _INDEX_BRACKET_CLAIMS:
            return False
        _INDEX_BRACKET_CLAIMS.add(bracket_id)
        return True


def _release_index_bracket(bracket_id: int) -> None:
    with _INDEX_BRACKET_CLAIMS_LOCK:
        _INDEX_BRACKET_CLAIMS.discard(bracket_id)


def _claim_exit(pos_id: int) -> bool:
    """Reserve a position for exit. Returns False when an exit is already running."""
    with _EXIT_CLAIMS_LOCK:
        if pos_id in _EXIT_CLAIMS:
            return False
        _EXIT_CLAIMS.add(pos_id)
        _EXIT_CLAIM_TS[pos_id] = time.monotonic()
        return True


def _release_exit(pos_id: int) -> None:
    with _EXIT_CLAIMS_LOCK:
        _EXIT_CLAIMS.discard(pos_id)
        _EXIT_CLAIM_TS.pop(pos_id, None)


def _exit_in_flight(pos_id: int) -> bool:
    with _EXIT_CLAIMS_LOCK:
        return pos_id in _EXIT_CLAIMS


def _release_stale_exit_claims(max_age: Optional[float] = None) -> list:
    """Force-drop hung exit claims so SL monitoring can resume."""
    age_lim = float(max_age if max_age is not None else _EXIT_CLAIM_MAX_SEC)
    now = time.monotonic()
    released: list = []
    with _EXIT_CLAIMS_LOCK:
        for pid, started in list(_EXIT_CLAIM_TS.items()):
            held = now - float(started or now)
            if held >= age_lim:
                _EXIT_CLAIMS.discard(pid)
                _EXIT_CLAIM_TS.pop(pid, None)
                released.append((pid, round(held, 1)))
    for pid, held in released:
        logger.error(
            f"Force-released stale exit claim for position {pid} after {held}s "
            f"— SL engine can fire again"
        )
        _EXIT_RETRY_AFTER.pop(pid, None)
    return released


# Per-tick min/max watermarks since last evaluation pass (prevents missing sub-second wicks)
_OPTION_TICK_EXTREMES: Dict[str, tuple[float, float]] = {}
_INDEX_TICK_EXTREMES: Dict[str, tuple[float, float]] = {}
_TICK_EXTREMES_LOCK = threading.Lock()
_INDEX_EVAL_TASK: Optional[asyncio.Task] = None
_MANAGED_EVAL_TASK: Optional[asyncio.Task] = None


def _update_tick_extreme(store: Dict[str, tuple[float, float]], key: str, price: float) -> None:
    with _TICK_EXTREMES_LOCK:
        cur = store.get(key)
        if cur is None:
            store[key] = (price, price)
        else:
            store[key] = (min(cur[0], price), max(cur[1], price))


def _pop_tick_extreme(store: Dict[str, tuple[float, float]], key: str, fallback: float) -> tuple[float, float]:
    with _TICK_EXTREMES_LOCK:
        cur = store.pop(key, None)
    if cur is None:
        return (fallback, fallback)
    return (min(cur[0], fallback), max(cur[1], fallback))


def _schedule_index_bracket_eval_from_tick() -> None:
    """Wake index bracket evaluator immediately on incoming index ticks (single-flight)."""
    global _INDEX_EVAL_TASK
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _INDEX_EVAL_TASK is not None and not _INDEX_EVAL_TASK.done():
        return
    _INDEX_EVAL_TASK = loop.create_task(_evaluate_index_brackets())


def _schedule_managed_eval_from_tick() -> None:
    """Wake managed SL/Target evaluator immediately on incoming option ticks (single-flight)."""
    global _MANAGED_EVAL_TASK
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _MANAGED_EVAL_TASK is not None and not _MANAGED_EVAL_TASK.done():
        return
    _MANAGED_EVAL_TASK = loop.create_task(_evaluate_managed_positions())


def _record_option_tick(sec_id: str, ltp: float) -> None:
    """Store the latest option premium together with its receipt time and range watermark."""
    try:
        price = float(ltp)
    except (TypeError, ValueError):
        return
    if price <= 0:
        return
    OPTION_LTP_CACHE[sec_id] = price
    OPTION_TICK_TS[sec_id] = time.monotonic()
    _update_tick_extreme(_OPTION_TICK_EXTREMES, str(sec_id), price)
    if _POSITION_RISK:
        _schedule_managed_eval_from_tick()


def _record_index_tick(symbol: str, ltp: float) -> None:
    """Store a fresh index print, update range watermark, and wake bracket checks."""
    try:
        price = float(ltp)
    except (TypeError, ValueError):
        return
    symbol = str(symbol or "").upper()
    if symbol and price > 0:
        INDEX_LTP_CACHE[symbol] = price
        INDEX_TICK_TS[symbol] = time.monotonic()
        _update_tick_extreme(_INDEX_TICK_EXTREMES, symbol, price)
        _schedule_index_bracket_eval_from_tick()


def _index_quote(symbol: str) -> tuple:
    symbol = str(symbol or "").upper()
    ltp = INDEX_LTP_CACHE.get(symbol)
    ts = INDEX_TICK_TS.get(symbol)
    if ltp is None:
        return None, None
    age = None if ts is None else max(0.0, time.monotonic() - ts)
    return float(ltp), age


def _futures_context(symbol: str) -> Dict[str, Any]:
    """Live front-month futures LTP + basis vs index for order-flow mapping."""
    sym = str(symbol or "").upper()
    meta = _FUTURES_META.get(sym) or {}
    fut_ltp = _FUTURES_LTP.get(sym)
    index_ltp = INDEX_LTP_CACHE.get(sym)
    fut_ts = _FUTURES_TICK_TS.get(sym)
    basis = None
    if fut_ltp is not None and index_ltp is not None:
        basis = round(float(fut_ltp) - float(index_ltp), 2)
    age = None if fut_ts is None else max(0.0, time.monotonic() - fut_ts)
    sec_id = str(meta.get("security_id") or "")
    return {
        "available": bool(sec_id),
        "security_id": sec_id,
        "fut_ltp": round(float(fut_ltp), 2) if fut_ltp is not None else None,
        "index_ltp": round(float(index_ltp), 2) if index_ltp is not None else None,
        "basis": basis,
        "age_seconds": age,
        "trading_symbol": meta.get("trading_symbol"),
        "expiry": meta.get("expiry"),
        "exchange_segment": meta.get("exchange_segment"),
    }


def _option_quote(sec_id: str) -> tuple:
    """Return (ltp, age_seconds) for a contract. age is None when never ticked."""
    ltp = OPTION_LTP_CACHE.get(sec_id)
    if ltp is None:
        return None, None
    ts = OPTION_TICK_TS.get(sec_id)
    age = None if ts is None else max(0.0, time.monotonic() - ts)
    return float(ltp), age


def _is_fresh_quote(age: Optional[float], max_age: float = _TICK_STALE_SECONDS) -> bool:
    return age is not None and age <= max_age


def compute_trailed_sl(
    entry: float,
    current_sl: float,
    ltp: float,
    trail_high: float,
    pending_high: float = 0.0,
    high_streak: int = 0,
    first_step_done: bool = False,
    lock_pct: Optional[float] = None,
    arm_pct: float = _TRAIL_ARM_PCT,
    arm_abs: float = _TRAIL_ARM_ABS,
    buffer_pct: float = _TRAIL_BUFFER_PCT,
    confirm_ticks: int = _TRAIL_CONFIRM_TICKS,
    step_fraction: float = _TRAIL_STEP_FRACTION,
    min_step: float = _TRAIL_MIN_STEP,
) -> Dict[str, Any]:
    """
    Indian-options trailing stop: ratchet one canonical stop upward only.

    Three guards keep the stop off the back of price, which is what caused exits
    on the very first trail:
      * a new high must hold for `confirm_ticks` consecutive fresh ticks, so a
        single spike print cannot lift the stop;
      * the lock is a small fraction of the move measured from entry, and is
        additionally capped `buffer_pct` under the last traded premium;
      * every raise closes only `step_fraction` of the remaining gap, so the stop
        eases upward instead of jumping onto price in one tick.

    Returns the updated trail state; "sl" is None when nothing should change.
    """
    entry = float(entry or 0.0)
    ltp = float(ltp or 0.0)
    current_sl = float(current_sl or 0.0)
    trail_high = float(trail_high or entry)
    pending_high = float(pending_high or 0.0)
    high_streak = int(high_streak or 0)

    state: Dict[str, Any] = {
        "sl": None,
        "trail_high": trail_high,
        "pending_high": pending_high,
        "high_streak": high_streak,
        "trail_armed": bool(first_step_done),
        "first_step_done": bool(first_step_done),
    }
    if entry <= 0 or ltp <= 0:
        return state

    # ── Confirm a new high before trusting it ──
    if ltp > trail_high:
        state["high_streak"] = high_streak + 1
        # Confirm the level that actually held, not the spike tip: the lowest
        # print of the streak is the part of the move price sustained.
        state["pending_high"] = ltp if pending_high <= 0 else min(pending_high, ltp)
        if state["high_streak"] >= max(1, int(confirm_ticks)):
            state["trail_high"] = state["pending_high"]
            state["pending_high"] = 0.0
            state["high_streak"] = 0
    else:
        # Spike rejected — price fell back to/below the confirmed high.
        state["high_streak"] = 0
        state["pending_high"] = 0.0

    confirmed_high = float(state["trail_high"])
    move = confirmed_high - entry
    arm_need = max(float(arm_abs), entry * float(arm_pct))
    if move < arm_need:
        return state

    fraction = _TRAILING_SL_PCT if lock_pct is None else float(lock_pct)
    raw_lock = entry + (move * fraction)
    max_by_ltp = ltp * (1.0 - float(buffer_pct))
    target = min(raw_lock, max_by_ltp)

    # Ease toward the target instead of jumping the whole distance at once.
    candidate = round(current_sl + float(step_fraction) * max(0.0, target - current_sl), 2)

    # Sub-tick raises would churn state and broadcasts without changing risk.
    if candidate - current_sl >= float(min_step) and candidate < ltp:
        state["sl"] = candidate
        state["trail_armed"] = True
        state["first_step_done"] = True

    return state


def _save_trading_mode_state() -> None:
    try:
        _TRADING_MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _TRADING_MODE_FILE.write_text(json.dumps({"mode": _TRADING_MODE}), encoding="utf-8")
    except Exception as e:
        logger.debug(f"trading mode save skipped: {e}")


def _load_trading_mode_state() -> None:
    global _TRADING_MODE
    try:
        if not _TRADING_MODE_FILE.exists():
            return
        data = json.loads(_TRADING_MODE_FILE.read_text(encoding="utf-8") or "{}")
        mode = str((data or {}).get("mode") or "paper").strip().lower()
        if mode in ("paper", "live"):
            if mode == "live" and dhan_order_client is None:
                _TRADING_MODE = "paper"
            else:
                _TRADING_MODE = mode
            logger.info(f"Restored trading mode → {_TRADING_MODE.upper()}")
    except Exception as e:
        logger.debug(f"trading mode load skipped: {e}")


def _save_position_risk_state() -> None:
    try:
        _POSITION_RISK_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {str(k): v for k, v in _POSITION_RISK.items()}
        _POSITION_RISK_FILE.write_text(json.dumps(payload), encoding="utf-8")
    except Exception as e:
        logger.debug(f"position risk save skipped: {e}")


def _migrate_risk_entry(risk: dict) -> dict:
    """Fold the legacy separate trailing_sl into the single canonical `sl`."""
    entry = dict(risk or {})
    legacy_trail = entry.pop("trailing_sl", None)
    try:
        legacy_val = float(legacy_trail or 0.0)
    except (TypeError, ValueError):
        legacy_val = 0.0
    try:
        current = float(entry.get("sl") or 0.0)
    except (TypeError, ValueError):
        current = 0.0
    if legacy_val > current:
        entry["sl"] = round(legacy_val, 2)
    entry.setdefault("high_streak", 0)
    entry.setdefault("pending_high", 0.0)
    entry.setdefault("first_step_done", legacy_val > 0)
    # First Target auto-exit: default ON when target stamped and flag absent
    try:
        tgt = float(entry.get("target") or 0.0)
    except (TypeError, ValueError):
        tgt = 0.0
    if tgt > 0 and "auto_target_exit" not in entry:
        entry["auto_target_exit"] = True
    return entry


def _load_position_risk_state() -> None:
    """Restore SL/target map and drop entries for already-closed positions."""
    global _POSITION_RISK
    try:
        if not _POSITION_RISK_FILE.exists():
            return
        data = json.loads(_POSITION_RISK_FILE.read_text(encoding="utf-8") or "{}")
        loaded: Dict[int, dict] = {}
        for key, val in (data or {}).items():
            try:
                loaded[int(key)] = _migrate_risk_entry(val)
            except Exception:
                continue
        if not loaded:
            _POSITION_RISK = {}
            return
        open_ids = set()
        try:
            conn = sqlite3.connect(DB_PATH)
            cur = conn.cursor()
            cur.execute("SELECT id FROM option_positions WHERE status = 'OPEN'")
            open_ids = {int(r[0]) for r in cur.fetchall()}
            conn.close()
        except Exception:
            open_ids = set(loaded.keys())
        _POSITION_RISK = {pid: risk for pid, risk in loaded.items() if pid in open_ids}
        # Persist immediately so the migrated (canonical `sl`) shape is on disk.
        _save_position_risk_state()
        logger.info(f"Restored position risk for {len(_POSITION_RISK)} open position(s)")
    except Exception as e:
        logger.debug(f"position risk load skipped: {e}")

# ── Model Retraining State ──
_RETRAIN_STATUS: Dict = {"last_run": None, "running": False, "result": None, "schedule": "09:00"}
_BACKTEST_CACHE: Dict = {}  # symbol → last backtest result
_OI_SNAPSHOTS: Dict[str, list] = {}  # recent OI snapshots for heatmap per symbol (max 60 each)
_LIVE_POSITIONS_CACHE: Dict = {"ts": 0.0, "positions": []}
_LIVE_POSITIONS_CACHE_TTL_SECONDS = 5.0

# ── News Agent State ──
_NEWS_ALERTED_URLS: set = set()  # URLs already sent to Telegram (avoid duplicate alerts)

# ── Gann State ──
_GANN_SEEDS: Dict[str, Dict] = {}      # {"NIFTY": {"price": 23843.0, "date": "2026-04-26"}}
_GANN_BREAKEVEN: Dict[str, Dict] = {}  # {"NIFTY": {"atm_strike": 23800, "ce_ltp": 120.0, ...}}
_GANN_PREMIUM_SEC_IDS: Dict[str, Set[str]] = {}  # symbol -> ATM CE/PE security IDs kept subscribed for chart persistence
_GANN_TRADE_ALERTED_KEYS: Set[str] = set()  # same-day de-dupe keys for Telegram-only Gann trade alerts
_COCKPIT_TELEGRAM_LAST: Dict[str, Dict[str, Any]] = {}  # symbol → {key, ts}


# ── Lot size lookup from Dhan security master ──
_LOT_SIZE_MAP: Dict[str, int] = {}  # security_id (str) → lot_size


def _normalize_trade_mode(mode: Optional[str]) -> str:
    return "live" if str(mode or "").strip().lower() == "live" else "paper"


def _requested_trade_mode(mode: Optional[str] = None) -> str:
    return _normalize_trade_mode(mode if mode is not None else _TRADING_MODE)


def _default_symbol_lot_size(symbol: str) -> int:
    # Keep in sync with gann.cockpit_view.LOT_SIZES (exchange current lots).
    return {
        "NIFTY": 65,
        "BANKNIFTY": 15,
        "SENSEX": 20,
    }.get((symbol or "").upper(), 1)


def _resolve_order_lot_size(symbol: str, security_id, requested_lot_size: int = 0) -> int:
    if requested_lot_size and int(requested_lot_size) > 0:
        return int(requested_lot_size)
    sec_id = str(security_id or "").strip()
    lot_size = _LOT_SIZE_MAP.get(sec_id)
    if lot_size and int(lot_size) > 0:
        return int(lot_size)
    return _default_symbol_lot_size(symbol)



def _load_lot_sizes():
    """Download Dhan compact security master and build security_id → lot_size map."""
    global _LOT_SIZE_MAP
    if _LOT_SIZE_MAP:
        return
    try:
        url = "https://images.dhan.co/api-data/api-scrip-master.csv"
        logger.info("Downloading Dhan security master for lot sizes...")
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        df = pd.read_csv(StringIO(resp.text), usecols=["SEM_SMST_SECURITY_ID", "SEM_LOT_UNITS"],
                         dtype={"SEM_SMST_SECURITY_ID": str, "SEM_LOT_UNITS": float},
                         low_memory=False)
        df = df.dropna(subset=["SEM_LOT_UNITS"])
        _LOT_SIZE_MAP = dict(zip(df["SEM_SMST_SECURITY_ID"], df["SEM_LOT_UNITS"].astype(int)))
        logger.info(f"✓ Loaded lot sizes for {len(_LOT_SIZE_MAP)} instruments")
    except Exception as e:
        logger.error(f"Failed to load lot sizes: {e}")


def load_pending_signals_from_db():
    """Load pending signals (no outcome yet) from DB into ACTIVE_SIGNALS on startup"""
    try:
        ist = IST
        today_ist = datetime.now(ist).strftime('%Y-%m-%d')
        yesterday_ist = (datetime.now(ist) - timedelta(days=1)).strftime('%Y-%m-%d')

        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        # Get recent IST-day pending signals (today + yesterday) with no outcome
        cursor.execute("""
            SELECT id, symbol, direction, entry_price, target_price, sl_price, timestamp
            FROM level_signals 
            WHERE outcome IS NULL 
            AND date(timestamp) IN (?, ?)
            ORDER BY id DESC
        """, (today_ist, yesterday_ist))
        rows = cursor.fetchall()
        conn.close()
        
        for row in rows:
            sig_id, symbol, direction, entry, target, sl, timestamp = row
            symbol = symbol or "NIFTY"  # Default to NIFTY if null
            if symbol not in ACTIVE_SIGNALS:
                ACTIVE_SIGNALS[symbol] = {
                    "id": sig_id,
                    "direction": direction,
                    "entry": entry,
                    "target": target,
                    "stoploss": sl,
                    "logged_at": timestamp,
                }
                print(f"✓ Loaded pending signal: {symbol} {direction} @ {entry}")
        
        print(f"✓ Loaded {len(ACTIVE_SIGNALS)} pending signals from DB")
    except Exception as e:
        print(f"Error loading pending signals: {e}")


# Load pending signals on module load
load_pending_signals_from_db()


class StreamHub:
    def __init__(self):
        self.connections: Dict[str, Set[WebSocket]] = {}

    async def register(self, symbol: str, ws: WebSocket):
        await ws.accept()
        self.connections.setdefault(symbol, set()).add(ws)

    def unregister(self, symbol: str, ws: WebSocket):
        if symbol in self.connections and ws in self.connections[symbol]:
            self.connections[symbol].remove(ws)

    async def broadcast(self, symbol: str, payload: Dict):
        if symbol not in self.connections:
            return
        dead = []
        for ws in self.connections[symbol]:
            try:
                await ws.send_text(json.dumps(payload))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.unregister(symbol, ws)


stream_hub = StreamHub()


def _instrument_lookup():
    mapping = {}
    for key in ["NIFTY", "SENSEX", "BANKNIFTY"]:
        inst = InstrumentManager.get_instrument(key)
        if inst:
            mapping[inst.security_id] = inst.symbol
    return mapping


SECURITY_ID_TO_SYMBOL = _instrument_lookup()


async def _subscribe_index_futures(ws: DhanWebSocket) -> None:
    """Subscribe ticker + 20-level depth for front-month index futures."""
    global _FUTURES_META, _FUTURES_SEC_TO_SYMBOL
    try:
        from integrations.futures_resolver import warm_cache

        seg_map = {
            "NSE_FNO": ExchangeSegment.NSE_FNO,
            "BSE_FNO": ExchangeSegment.BSE_FNO,
        }
        for sym, fut in warm_cache(["NIFTY", "SENSEX", "BANKNIFTY"]).items():
            sec_id = str(fut.get("security_id") or "")
            if not sec_id or sec_id == "0":
                continue
            _FUTURES_META[sym] = fut
            _FUTURES_SEC_TO_SYMBOL[sec_id] = sym
            exc = seg_map.get(str(fut.get("exchange_segment") or "NSE_FNO"), ExchangeSegment.NSE_FNO)
            try:
                await ws.subscribe_full(
                    security_id=sec_id,
                    exchange_segment=exc,
                    instrument_type=InstrumentType.FUTIDX,
                )
                logger.info(f"✓ Subscribed futures full feed: {sym} {fut.get('trading_symbol')} ({sec_id})")
            except Exception as sub_err:
                logger.warning(f"Futures subscribe failed for {sym}: {sub_err}")
    except Exception as e:
        logger.warning(f"Index futures setup skipped: {e}")


async def _start_dhan_stream():
    """Connect to Dhan WebSocket with auto-reconnect on disconnect/error."""
    global _dhan_ws
    config = DhanConfig.from_env()

    def on_tick(tick: TickData):
        sec_id = str(tick.security_id)

        # CVD-lite: signed LTQ from LTP vs bid/ask (futures + options + index)
        try:
            from gann import cvd_lite
            _cvd_sym = (
                SECURITY_ID_TO_SYMBOL.get(sec_id)
                or _FUTURES_SEC_TO_SYMBOL.get(sec_id)
                or ""
            )
            # Mirror futures ticks onto sym:NIFTY so CPR signal readers see them
            _is_fut = sec_id in _FUTURES_SEC_TO_SYMBOL
            cvd_lite.ingest_tick(
                security_id=sec_id,
                symbol=_cvd_sym or (_FUTURES_SEC_TO_SYMBOL.get(sec_id) or ""),
                ltp=float(tick.ltp or 0),
                ltq=float(tick.ltq or 0),
                bid=float(tick.bid or 0),
                ask=float(tick.ask or 0),
                mirror_symbol=_is_fut,
            )
        except Exception:
            pass

        # ── Option contract ticks ──
        if sec_id in _oc_sec_id_meta:
            _record_option_tick(sec_id, tick.ltp)
            meta = _oc_sec_id_meta[sec_id]
            payload = {
                "type": "option_tick",
                "security_id": sec_id,
                "ltp": tick.ltp,
                "strike": meta["strike"],
                "option_type": meta["type"],
            }
            asyncio.create_task(_broadcast_option_tick(payload))

        # ── Index futures ticks (basis for liquidity mapping) ──
        fut_sym = _FUTURES_SEC_TO_SYMBOL.get(sec_id)
        if fut_sym:
            try:
                price = float(tick.ltp)
            except (TypeError, ValueError):
                price = 0.0
            if price > 0:
                _FUTURES_LTP[fut_sym] = price
                _FUTURES_TICK_TS[fut_sym] = time.monotonic()
            return

        # ── Index ticks (existing) ──
        symbol = SECURITY_ID_TO_SYMBOL.get(sec_id)
        if not symbol:
            return
        payload = {
            "symbol": symbol,
            "ltp": tick.ltp,
            "timestamp": tick.timestamp.isoformat(),
        }
        _record_index_tick(symbol, tick.ltp)
        asyncio.create_task(stream_hub.broadcast(symbol, payload))

    def on_depth(depth):
        """Feed market depth into order book feature extractor."""
        try:
            ob_feature_extractor.update_depth(
                bids=depth.bids if depth.bids else [],
                asks=depth.asks if depth.asks else [],
                security_id=str(getattr(depth, "security_id", "") or ""),
            )
        except Exception as e:
            logger.debug(f"Depth processing error: {e}")

    # Persistent reconnect loop
    while True:
        try:
            ws = DhanWebSocket(access_token=config.access_token, client_id=config.client_id)
            _dhan_ws = ws  # Store globally for option subscriptions
            ws.on_tick(on_tick)
            ws.on_depth(on_depth)  # Feed market depth into order book analyzer
            await ws.connect()

            for key in ["NIFTY", "SENSEX"]:
                inst = InstrumentManager.get_instrument(key)
                if not inst:
                    continue
                await ws.subscribe_ticker(
                    security_id=inst.security_id,
                    exchange_segment=ExchangeSegment.IDX_I,
                    instrument_type=InstrumentType.INDEX,
                )

            # BANKNIFTY index ticks are on IDX_I (security_id 25), same as the other index streams.
            bnf = InstrumentManager.get_instrument("BANKNIFTY")
            if bnf:
                await ws.subscribe_ticker(
                    security_id=bnf.security_id,
                    exchange_segment=ExchangeSegment.IDX_I,
                    instrument_type=InstrumentType.INDEX,
                )

            await _subscribe_index_futures(ws)
            await _resubscribe_tracked_option_contracts()

            logger.info("✓ Dhan WebSocket feed connected and subscribed")

            # Keep alive — wait until connection drops
            while ws.is_connected:
                await asyncio.sleep(5)

            logger.warning("Dhan WebSocket disconnected, will reconnect in 10s...")
        except Exception as e:
            logger.error(f"Dhan WebSocket error: {e}")

        await asyncio.sleep(10)
        logger.info("Reconnecting to Dhan WebSocket...")
        # Reload token in case it was updated in .env
        try:
            config = DhanConfig.from_env()
        except Exception:
            pass


# ══════════════════════════════════════════════════════════════════
# REAL-TIME OPTION TICK STREAMING
# ══════════════════════════════════════════════════════════════════

def _segment_for_symbol(symbol: str) -> str:
    return "BSE_FNO" if str(symbol or "").upper() == "SENSEX" else "NSE_FNO"


def _open_position_contracts() -> List[dict]:
    """Every open position's contract, across all symbols (SL depends on these ticks)."""
    contracts: List[dict] = []
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT security_id, strike, option_type, symbol
            FROM option_positions WHERE status = 'OPEN' AND security_id > 0
            """
        )
        for row in cur.fetchall():
            sec_id = str(row["security_id"] or "")
            if not sec_id or sec_id == "0":
                continue
            contracts.append({
                "security_id": sec_id,
                "strike": row["strike"],
                "option_type": row["option_type"],
                "symbol": str(row["symbol"] or "NIFTY").upper(),
            })
        conn.close()
    except Exception as e:
        logger.debug(f"open position contract lookup failed: {e}")
    return contracts


def _register_position_contract_meta(contracts: List[dict]) -> None:
    """Keep metadata for position contracts so their ticks are never dropped."""
    for c in contracts:
        sec_id = str(c["security_id"])
        existing = _oc_sec_id_meta.get(sec_id) or {}
        _oc_sec_id_meta[sec_id] = {
            "strike": c.get("strike", existing.get("strike")),
            "type": c.get("option_type", existing.get("type")),
            "symbol": c.get("symbol", existing.get("symbol")),
        }


async def _ensure_position_subscriptions() -> int:
    """Subscribe any open-position contract that is not currently subscribed."""
    if not _dhan_ws or not _dhan_ws.is_connected:
        return 0
    contracts = await asyncio.to_thread(_open_position_contracts)
    if not contracts:
        return 0
    _register_position_contract_meta(contracts)
    missing = [c for c in contracts if str(c["security_id"]) not in _oc_subscribed_ids]
    if not missing:
        return 0
    instruments = [
        {"exchange_segment": _segment_for_symbol(c["symbol"]), "security_id": str(c["security_id"])}
        for c in missing
    ]
    if await _dhan_ws.subscribe_batch_ticker(instruments):
        _oc_subscribed_ids.update(str(c["security_id"]) for c in missing)
        logger.info(f"✓ Subscribed {len(missing)} open-position contract(s) for SL tracking")
        return len(missing)
    logger.warning(f"Failed to subscribe {len(missing)} open-position contract(s) — will retry")
    return 0


_RESUBSCRIBE_NEXT_ATTEMPT: float = 0.0


def _request_position_resubscribe(min_interval: float = 5.0) -> bool:
    """Ask for a subscription repair, at most once every `min_interval` seconds."""
    global _RESUBSCRIBE_NEXT_ATTEMPT
    now = time.monotonic()
    if now < _RESUBSCRIBE_NEXT_ATTEMPT:
        return False
    _RESUBSCRIBE_NEXT_ATTEMPT = now + float(min_interval)
    asyncio.create_task(_ensure_position_subscriptions())
    return True


def _register_entry_contract(sec_id: str, symbol: str, strike, option_type: str, seed_price: float = 0.0) -> None:
    """Track a freshly entered contract and get it subscribed for SL ticks.

    Called from sync request handlers: metadata is registered immediately so ticks
    are accepted, and the actual subscribe runs on the event loop where only a
    successful send marks the contract as subscribed.
    """
    sec_id = str(sec_id or "")
    if not sec_id or sec_id == "0":
        return
    _register_position_contract_meta([{
        "security_id": sec_id,
        "strike": strike,
        "option_type": str(option_type or "").upper(),
        "symbol": str(symbol or "NIFTY").upper(),
    }])
    try:
        price = float(seed_price or 0.0)
    except (TypeError, ValueError):
        price = 0.0
    if price > 0:
        # Seed the display price only — no tick timestamp, so the stop waits for a
        # real market print before it can trigger anything.
        OPTION_LTP_CACHE.setdefault(sec_id, price)
    if _event_loop is not None:
        try:
            asyncio.run_coroutine_threadsafe(_ensure_position_subscriptions(), _event_loop)
        except Exception as e:
            logger.debug(f"entry subscribe skipped for {sec_id}: {e}")


async def _subscribe_option_strikes(symbol: str, ws_strikes: list, all_strikes: list = None):
    """Subscribe to option contract ticks via Dhan WebSocket.
    Subscribes near-ATM strikes + keeps open position strikes always subscribed."""
    global _oc_subscribed_ids, _oc_sec_id_meta

    if not _dhan_ws or not _dhan_ws.is_connected:
        logger.warning("Dhan WS not connected, cannot subscribe to options")
        return

    exc_seg_str = _segment_for_symbol(symbol)

    # Open positions across every symbol must stay subscribed — the SL/trailing
    # worker has no other price source, so switching the chain to another index
    # must never drop the contract we are actually holding.
    open_contracts = await asyncio.to_thread(_open_position_contracts)
    _register_position_contract_meta(open_contracts)
    position_sec_ids = {str(c["security_id"]) for c in open_contracts}

    gann_sec_ids = {sec_id for sec_ids in _GANN_PREMIUM_SEC_IDS.values() for sec_id in sec_ids}
    focused_sec_ids = set(_oc_focus_sec_ids_by_symbol.get(symbol.upper(), set()))
    preserve_sec_ids = position_sec_ids | gann_sec_ids | (_oc_subscribed_ids & focused_sec_ids)

    requested_ws_meta = {}
    requested_ws_ids = set()
    for s in ws_strikes:
        for otype, key in [("CE", "ce_security_id"), ("PE", "pe_security_id")]:
            sec_id = str(s.get(key, 0))
            if sec_id and sec_id != "0":
                requested_ws_ids.add(sec_id)
                requested_ws_meta[sec_id] = {"strike": s["strike"], "type": otype, "symbol": symbol}

    target_sec_ids = preserve_sec_ids | requested_ws_ids
    if target_sec_ids == _oc_subscribed_ids:
        _oc_sec_id_meta.update(requested_ws_meta)
        if all_strikes and (position_sec_ids or focused_sec_ids):
            for s in all_strikes:
                for otype, key in [("CE", "ce_security_id"), ("PE", "pe_security_id")]:
                    sec_id = str(s.get(key, 0))
                    if sec_id in position_sec_ids or sec_id in focused_sec_ids:
                        _oc_sec_id_meta[sec_id] = {"strike": s["strike"], "type": otype, "symbol": symbol}
        return

    # Unsubscribe old contracts EXCEPT position ones and Gann premium chart contracts
    old_to_unsub = _oc_subscribed_ids - preserve_sec_ids
    if old_to_unsub:
        old_instruments = [
            {
                "exchange_segment": _segment_for_symbol(
                    (_oc_sec_id_meta.get(sid) or {}).get("symbol") or symbol
                ),
                "security_id": sid,
            }
            for sid in old_to_unsub
        ]
        try:
            await _dhan_ws.unsubscribe_batch_ticker(old_instruments)
        except Exception as e:
            logger.error(f"Failed to unsubscribe old options: {e}")

    # Preserve metadata and LTP cache for position contracts and Gann premium chart contracts
    kept_meta = {k: v for k, v in _oc_sec_id_meta.items() if k in preserve_sec_ids}
    kept_ltp = {k: v for k, v in OPTION_LTP_CACHE.items() if k in preserve_sec_ids}
    kept_ts = {k: v for k, v in OPTION_TICK_TS.items() if k in preserve_sec_ids}
    _oc_subscribed_ids.clear()
    _oc_sec_id_meta.clear()
    _oc_sec_id_meta.update(kept_meta)
    _oc_subscribed_ids.update(preserve_sec_ids)
    OPTION_LTP_CACHE.clear()
    OPTION_LTP_CACHE.update(kept_ltp)  # Restore position LTPs — never lose live prices
    OPTION_TICK_TS.clear()
    OPTION_TICK_TS.update(kept_ts)

    # Build new instrument list from WS-range strikes
    new_instruments = []
    for s in ws_strikes:
        for otype, key in [("CE", "ce_security_id"), ("PE", "pe_security_id")]:
            sec_id = str(s.get(key, 0))
            if sec_id and sec_id != "0" and sec_id not in _oc_subscribed_ids:
                _oc_sec_id_meta[sec_id] = requested_ws_meta[sec_id]
                _oc_subscribed_ids.add(sec_id)
                new_instruments.append({"exchange_segment": exc_seg_str, "security_id": sec_id})

    # Ensure position strikes have metadata from full chain
    if all_strikes and (position_sec_ids or focused_sec_ids):
        for s in all_strikes:
            for otype, key in [("CE", "ce_security_id"), ("PE", "pe_security_id")]:
                sec_id = str(s.get(key, 0))
                if (sec_id in position_sec_ids or sec_id in focused_sec_ids) and sec_id not in kept_meta:
                    _oc_sec_id_meta[sec_id] = {"strike": s["strike"], "type": otype, "symbol": symbol}

    if new_instruments:
        try:
            await _dhan_ws.subscribe_batch_ticker(new_instruments)
            logger.info(f"✓ Subscribed to {len(new_instruments)} option contracts + {len(position_sec_ids)} positions for {symbol}")
            
            # Subscribe depth for ATM contracts (first 4 instruments = ATM CE+PE)
            # This feeds order book data into OrderBookFeatures for institutional signal
            exc_seg = ExchangeSegment.NSE_FNO if exc_seg_str == "NSE_FNO" else ExchangeSegment.BSE_FNO
            for depth_inst in new_instruments[:4]:
                try:
                    await _dhan_ws.subscribe_full(
                        security_id=depth_inst["security_id"],
                        exchange_segment=exc_seg,
                        instrument_type=InstrumentType.OPTIDX,
                    )
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Failed to subscribe to options: {e}")


async def _resubscribe_tracked_option_contracts():
    """Replay tracked option subscriptions after the Dhan WS reconnects."""
    global _oc_subscribed_ids

    if not _dhan_ws or not _dhan_ws.is_connected:
        return

    # A reconnect invalidates every server-side subscription, so rebuild from the
    # open position book first — those ticks drive SL and trailing.
    _register_position_contract_meta(await asyncio.to_thread(_open_position_contracts))
    _oc_subscribed_ids.clear()

    if not _oc_sec_id_meta:
        return

    instruments = []
    restored_ids = set()
    for sec_id, meta in list(_oc_sec_id_meta.items()):
        sec_id = str(sec_id or "")
        symbol = str((meta or {}).get("symbol") or "").upper()
        if not sec_id or sec_id == "0" or symbol not in ("NIFTY", "BANKNIFTY", "SENSEX"):
            continue
        instruments.append({"exchange_segment": _segment_for_symbol(symbol), "security_id": sec_id})
        restored_ids.add(sec_id)

    if not instruments:
        return

    if await _dhan_ws.subscribe_batch_ticker(instruments):
        _oc_subscribed_ids.update(restored_ids)
        logger.info(f"✓ Re-subscribed {len(instruments)} tracked option contracts after Dhan WS reconnect")
    else:
        logger.warning("Re-subscribe after reconnect failed — subscription watchdog will retry")


async def _option_subscription_worker():
    """Background worker: picks up pending option subscription requests."""
    global _oc_pending_subscribe
    tick = 0
    while True:
        if _oc_pending_subscribe and _dhan_ws and _dhan_ws.is_connected:
            data = _oc_pending_subscribe
            _oc_pending_subscribe = None
            await _subscribe_option_strikes(
                data["symbol"],
                data.get("ws_strikes", data.get("strikes", [])),
                data.get("all_strikes")
            )
        tick += 1
        # Watchdog: every ~10s make sure every open position is still subscribed,
        # regardless of which chain the UI is showing.
        if tick % 20 == 0:
            try:
                await _ensure_position_subscriptions()
            except Exception as e:
                logger.debug(f"position subscription watchdog skipped: {e}")
        await asyncio.sleep(0.5)


async def _broadcast_option_tick(payload: dict):
    """Broadcast option tick to all connected option-stream clients (concurrent)."""
    if not _oc_ws_clients:
        return
    msg = json.dumps(payload)
    dead = []

    async def _send(ws):
        try:
            await ws.send_text(msg)
        except Exception:
            dead.append(ws)

    await asyncio.gather(*[_send(ws) for ws in list(_oc_ws_clients)])
    for ws in dead:
        _oc_ws_clients.discard(ws)


@app.websocket("/ws/option-stream")
async def ws_option_stream(websocket: WebSocket):
    """WebSocket for real-time option LTP streaming to the frontend."""
    await websocket.accept()
    _oc_ws_clients.add(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _oc_ws_clients.discard(websocket)


async def _position_ltp_sync_worker():
    """Periodically sync OPTION_LTP_CACHE → DB for open positions (every 2s)."""
    while True:
        await asyncio.sleep(2)
        if not OPTION_LTP_CACHE:
            continue
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("SELECT id, security_id, entry_ltp, lot_size, num_lots FROM option_positions WHERE status = 'OPEN' AND security_id > 0")
            rows = cur.fetchall()
            if not rows:
                conn.close()
                continue
            for r in rows:
                cached_ltp = OPTION_LTP_CACHE.get(str(r["security_id"]))
                if cached_ltp is not None:
                    lot = r["lot_size"] if r["lot_size"] else 1
                    pnl = round((cached_ltp - r["entry_ltp"]) * lot, 2)
                    cur.execute("UPDATE option_positions SET current_ltp = ?, pnl = ? WHERE id = ?",
                                (cached_ltp, pnl, r["id"]))
                # Backfill num_lots if NULL
                if r["num_lots"] is None:
                    cur.execute("UPDATE option_positions SET num_lots = 1 WHERE id = ?", (r["id"],))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.debug(f"Position LTP sync error: {e}")


# ══════════════════════════════════════════════════════════════════
# TELEGRAM NOTIFICATIONS
# ══════════════════════════════════════════════════════════════════

async def _send_telegram(message: str):
    """Send a message via Telegram bot (non-blocking). Silently fails if not configured."""
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not bot_token or not chat_id:
        return
    try:
        import httpx
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"})
    except Exception as e:
        logger.debug(f"Telegram send error: {e}")


def _format_gann_trade_alert(setup: Dict[str, Any]) -> str:
    trigger = setup.get("index_trigger") or {}
    writer = setup.get("writer_dominance") or {}
    order_block = setup.get("order_block") or {}
    premium_center = setup.get("premium_center") or {}
    opposite = setup.get("opposite_resistance") or {}
    plan = setup.get("trade_plan") or {}
    targets = plan.get("targets") or []
    reasons = setup.get("reasons") or []

    lines = [
        f"<b>{setup.get('symbol', '--')} {setup.get('status', 'READY')}</b>",
        f"Confidence: <b>{setup.get('confidence', 'TOP CONFIDENT')}</b>",
        "",
        f"Index Trigger: {trigger.get('label', '--')} Rs {float(trigger.get('price', 0.0)):.2f} | {int(trigger.get('angle', 0) or 0)} deg {trigger.get('strength', '--')}",
        f"Spot: Rs {float(setup.get('spot', 0.0)):.2f} | Distance: {float(trigger.get('distance_pct', 0.0)):.3f}%",
        f"Writers: {writer.get('dominant_side', '--')} dominant | Ratio {float(writer.get('ratio', 0.0)):.2f}x | +{int(writer.get('positive_strikes', 0) or 0)}/{int(writer.get('cluster_size', 0) or 0)} buildup",
        f"Order Block: {order_block.get('label', '--')} @ Rs {float(order_block.get('midpoint', 0.0)):.2f} | {float(order_block.get('proximity_pct', 0.0)):.3f}% away",
        f"{setup.get('option_side', '--')} Center Entry: Rs {float(plan.get('entry', 0.0)):.2f} | LTP: Rs {float(premium_center.get('current_ltp', 0.0)):.2f}",
        f"Opp {setup.get('opposite_side', '--')} 360: {opposite.get('target_label', '--')} Rs {float(opposite.get('target_value', 0.0)):.2f} | LTP: Rs {float(opposite.get('current_ltp', 0.0)):.2f}",
        "",
        "<b>Trade Plan</b>",
        f"Entry: Rs {float(plan.get('entry', 0.0)):.2f}",
        f"SL: Rs {float(plan.get('sl', 0.0)):.2f}",
    ]

    for index, target in enumerate(targets[:3], start=1):
        lines.append(f"T{index}: Rs {float(target):.2f}")

    if reasons:
        lines.append("")
        lines.append("<b>Why</b>")
        lines.extend([f"- {reason}" for reason in reasons])

    return "\n".join(lines)


def _evaluate_gann_trade_candidates(symbol: str) -> list[Dict[str, Any]]:
    sym = symbol.upper()
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    seed_data = _GANN_SEEDS.get(sym) or {}
    be_data = _GANN_BREAKEVEN.get(sym) or {}
    if seed_data.get("date") != today_str or be_data.get("date") != today_str:
        return []

    oc_cfg = _OC_UNDERLYING.get(sym)
    expiry = _get_nearest_expiry(sym)
    if not oc_cfg or not expiry:
        return []

    raw_oc = dhan_client.get_option_chain(
        underlying_scrip=oc_cfg["scrip"],
        underlying_seg=oc_cfg["seg"],
        expiry=expiry,
    )
    oc_data = raw_oc.get("data", {}).get("oc", {})
    spot_price = float(raw_oc.get("data", {}).get("last_price") or 0.0)

    candles, last_close = _fetch_candles(sym, 5, 5)
    if not spot_price:
        spot_price = float(last_close or 0.0)
    if not spot_price or not candles:
        return []

    df = pd.DataFrame(candles)
    if df.empty:
        return []
    df["timestamp"] = pd.to_datetime(df["time"], unit="s")
    df = df.set_index("timestamp")

    index_levels = gann_calculator.get_levels(float(seed_data.get("price") or 0.0))
    if not index_levels:
        return []
    order_blocks = gann_order_block.detect(df, spot_price)
    premium_snapshot = _get_gann_premium_snapshot(sym) or {}
    premium_history = _get_gann_premium_history(sym, trade_date=be_data.get("date"), limit=20)

    return gann_trade_strategy.evaluate_trade_candidates(
        symbol=sym,
        spot=spot_price,
        index_levels=index_levels,
        oc_data=oc_data,
        order_blocks=order_blocks,
        ce_seed=float(be_data.get("ce_ltp") or 0.0),
        pe_seed=float(be_data.get("pe_ltp") or 0.0),
        ce_ltp=float(premium_snapshot.get("ce_ltp") or be_data.get("ce_ltp") or 0.0),
        pe_ltp=float(premium_snapshot.get("pe_ltp") or be_data.get("pe_ltp") or 0.0),
        premium_history=premium_history,
    )


async def _gann_trade_alert_worker():
    await asyncio.sleep(12)
    last_alert_day = None

    while True:
        sleep_seconds = 15
        try:
            now_ist = datetime.now(IST)
            today_str = now_ist.strftime("%Y-%m-%d")

            if last_alert_day != today_str:
                _GANN_TRADE_ALERTED_KEYS.clear()
                last_alert_day = today_str

            market_start = now_ist.replace(hour=9, minute=20, second=5, microsecond=0)
            market_end = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
            if now_ist.weekday() >= 5 or now_ist < market_start or now_ist > market_end:
                sleep_seconds = 60
            else:
                for sym in ["NIFTY", "SENSEX", "BANKNIFTY"]:
                    if (_GANN_SEEDS.get(sym) or {}).get("date") != today_str:
                        continue
                    if (_GANN_BREAKEVEN.get(sym) or {}).get("date") != today_str:
                        continue

                    try:
                        setups = await asyncio.to_thread(_evaluate_gann_trade_candidates, sym)
                    except Exception as sym_err:
                        logger.debug(f"[Gann Trade Worker] {sym} evaluation error: {sym_err}")
                        continue

                    for setup in setups:
                        alert_key = str(setup.get("alert_key") or "").strip()
                        if not alert_key or alert_key in _GANN_TRADE_ALERTED_KEYS:
                            continue
                        _GANN_TRADE_ALERTED_KEYS.add(alert_key)
                        asyncio.create_task(_send_telegram(_format_gann_trade_alert(setup)))
        except Exception as e:
            logger.debug(f"[Gann Trade Worker] Error: {e}")

        await asyncio.sleep(sleep_seconds)


async def _cockpit_telegram_worker():
    """Push thin cockpit strip snapshots to Telegram on real state change only."""
    await asyncio.sleep(18)
    symbols = ["NIFTY", "SENSEX", "BANKNIFTY"]
    booted = False

    while True:
        sleep_seconds = 25
        try:
            enabled = str(os.getenv("TELEGRAM_COCKPIT_STRIP", "1")).strip().lower()
            if enabled in ("0", "false", "off", "no"):
                await asyncio.sleep(60)
                continue
            if not os.getenv("TELEGRAM_BOT_TOKEN") or not os.getenv("TELEGRAM_CHAT_ID"):
                await asyncio.sleep(120)
                continue

            if not booted:
                booted = True
                asyncio.create_task(
                    _send_telegram(
                        "<b>Cockpit strip → Telegram</b>\n"
                        "Online. One alert per ARMED / BUY / NO TRADE / IN TRADE "
                        "(NIFTY · SENSEX · BANKNIFTY). No WAITING spam."
                    )
                )

            now_ist = datetime.now(IST)
            market_start = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
            market_end = now_ist.replace(hour=15, minute=35, second=0, microsecond=0)
            if now_ist.weekday() >= 5 or now_ist < market_start or now_ist > market_end:
                sleep_seconds = 60
            else:
                from gann import signal_orchestrator
                from gann.cockpit_telegram import (
                    ALERT_STATES,
                    cockpit_dedupe_key,
                    format_cockpit_message,
                    is_priority_transition,
                )

                try:
                    heartbeat_min = float(os.getenv("TELEGRAM_COCKPIT_HEARTBEAT_MIN", "0") or 0)
                except (TypeError, ValueError):
                    heartbeat_min = 0.0
                heartbeat_sec = max(0.0, heartbeat_min) * 60.0
                try:
                    cooldown_sec = float(os.getenv("TELEGRAM_COCKPIT_COOLDOWN_SEC", "120") or 120)
                except (TypeError, ValueError):
                    cooldown_sec = 120.0
                cooldown_sec = max(30.0, cooldown_sec)
                now_mono = time.monotonic()

                for sym in symbols:
                    try:
                        packet = signal_orchestrator.get_last_packet(sym)
                    except Exception:
                        packet = None
                    if not packet or not packet.get("available"):
                        continue
                    updated = float(packet.get("updated_at") or 0)
                    if updated > 0 and (time.time() - updated) > 120:
                        continue

                    cockpit = packet.get("cockpit") if isinstance(packet.get("cockpit"), dict) else None
                    if not cockpit:
                        continue

                    state = str(cockpit.get("state") or "WAITING").upper()
                    key = cockpit_dedupe_key(cockpit, sym)
                    prev = _COCKPIT_TELEGRAM_LAST.get(sym) or {}
                    prev_key = str(prev.get("key") or "")
                    prev_state = str(prev.get("state") or "")
                    prev_ts = float(prev.get("ts") or 0)
                    changed = key != prev_key

                    # Silence WAITING — only track key so return-to-WAIT doesn't re-spam
                    if state not in ALERT_STATES:
                        if changed:
                            _COCKPIT_TELEGRAM_LAST[sym] = {
                                "key": key,
                                "ts": prev_ts or now_mono,
                                "state": state,
                            }
                        continue

                    heartbeat = (
                        (not changed)
                        and heartbeat_sec > 0
                        and prev_ts > 0
                        and (now_mono - prev_ts) >= heartbeat_sec
                    )
                    if not changed and not heartbeat:
                        continue

                    # Same-ish alert within cooldown → drop (BUY / enter trade always pass)
                    if (
                        changed
                        and prev_ts > 0
                        and (now_mono - prev_ts) < cooldown_sec
                        and not is_priority_transition(prev_state, state)
                    ):
                        _COCKPIT_TELEGRAM_LAST[sym] = {
                            "key": key,
                            "ts": prev_ts,
                            "state": state,
                        }
                        continue

                    msg = format_cockpit_message(
                        cockpit,
                        symbol=sym,
                        spot=cockpit.get("spot") or packet.get("spot"),
                        feed=str(packet.get("feed") or cockpit.get("feed") or "LIVE"),
                        heartbeat=heartbeat,
                    )
                    _COCKPIT_TELEGRAM_LAST[sym] = {
                        "key": key,
                        "ts": now_mono,
                        "state": state,
                    }
                    asyncio.create_task(_send_telegram(msg))
        except Exception as e:
            logger.debug(f"[Cockpit Telegram] Error: {e}")

        await asyncio.sleep(sleep_seconds)


# ══════════════════════════════════════════════════════════════════
# AUTO SL/TARGET EXIT + TRAILING SL WORKER
# ══════════════════════════════════════════════════════════════════

async def _broker_reconcile_worker():
    """Every 5s: reconcile the local live book with Dhan (close ghosts + clear SL).

    Runs on its own task so a slow broker call can never delay the 1s SL loop.
    """
    while True:
        await asyncio.sleep(5)
        if dhan_order_client is None:
            continue
        try:
            sync_result = await asyncio.to_thread(_sync_live_positions_with_broker, False)
            if sync_result.get("closed"):
                logger.info(f"Dhan sync closed {sync_result['closed']} ghost position(s)")
        except Exception as sync_err:
            logger.debug(f"Dhan position sync skipped: {sync_err}")

        # Kill switch lives here too: it needs broker P&L, which must never be
        # fetched from the 1s stop loop.
        try:
            await _check_daily_loss_limit()
        except Exception as kill_err:
            logger.debug(f"Daily loss check skipped: {kill_err}")


async def _auto_sl_target_worker():
    """Every 1s: evaluate every open position against its stop / target / time exit.

    Kept deliberately thin: one deterministic pass per second, with all broker
    work moved off this task, so the stop check never drifts.
    """
    while True:
        await asyncio.sleep(1)
        try:
            await _evaluate_managed_positions()
        except Exception as e:
            logger.debug(f"Auto SL/Target worker error: {e}")


async def _evaluate_managed_positions():
    """One pass of the stop engine.
    - If LTP <= SL → auto-exit (SL hit)
    - If LTP >= Target and auto_target_exit (default ON when target set) → TARGET_HIT exit
    - Trailing: the single canonical `sl` ratchets up as price moves in favor
    - Time-based exit: advisory only (SL remains authoritative)

    Deliberately free of broker calls (the kill switch runs in
    `_broker_reconcile_worker`) so the stop check keeps a steady 1s cadence.

    Trailing and exits only act on ticks newer than _TICK_STALE_SECONDS; a stale
    or missing feed freezes the stop instead of firing on an old price.
    LTP for hit checks comes from the position's security_id quote only.
    """
    ist = IST
    # Hung broker exit must not permanently mute the SL line
    _release_stale_exit_claims()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("""
        SELECT id, symbol, option_type, strike, security_id, entry_ltp, entry_time,
               lot_size, num_lots, trade_mode, current_ltp
        FROM option_positions WHERE status = 'OPEN' AND security_id > 0
    """)
    rows = cur.fetchall()
    conn.close()

    if rows:
        now_ist = datetime.now(ist)

        for r in rows:
            row = dict(r)
            sec_id = str(row["security_id"])
            pos_id = int(row["id"])
            entry = row["entry_ltp"]
            lot_size = row["lot_size"] or 1
            risk = _POSITION_RISK.get(pos_id)

            if _exit_in_flight(pos_id):
                continue  # An exit is already being submitted for this position

            ltp, tick_age = _option_quote(sec_id)
            fresh = _is_fresh_quote(tick_age)
            if not fresh:
                # Never trail or exit off an old print: a frozen feed with a
                # stale low would fire a stop the market never actually hit.
                if risk is not None and not risk.get("feed_stale"):
                    risk["feed_stale"] = True
                    logger.warning(
                        f"Feed stale for position {pos_id} ({row['option_type']} {row['strike']}) "
                        f"— stop frozen at ₹{risk.get('sl')} until fresh ticks resume"
                    )
                if sec_id not in _oc_subscribed_ids:
                    _request_position_resubscribe()
                continue
            if risk is not None and risk.get("feed_stale"):
                risk["feed_stale"] = False
                logger.info(f"Feed recovered for position {pos_id} — stop tracking resumed")

            # ── Time-based exit (works even without SL/Target set) ──
            entry_time_str = row["entry_time"]
            if entry_time_str and _TIME_EXIT_MINUTES > 0:
                try:
                    entry_dt = datetime.strptime(str(entry_time_str), '%Y-%m-%d %H:%M:%S').replace(tzinfo=ist)
                    elapsed_min = (now_ist - entry_dt).total_seconds() / 60
                    pnl_per_lot = abs(ltp - entry)
                    if elapsed_min >= _TIME_EXIT_MINUTES and pnl_per_lot <= _TIME_EXIT_DEAD_ZONE:
                        pnl = round((ltp - entry) * lot_size, 2)
                        # Intelligence-only advisory.  Per operator policy, only
                        # the canonical SL line may auto-close a normal trade.
                        if risk is not None and risk.get("exit_advisory") != "TIME_EXIT":
                            risk["exit_advisory"] = "TIME_EXIT"
                            risk["exit_advisory_at"] = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
                            _save_position_risk_state()
                            logger.warning(
                                f"TIME EXIT advisory for position {pos_id} @ ₹{ltp} "
                                f"(no auto-exit; SL line remains authoritative)"
                            )
                except Exception:
                    pass  # entry_time parsing issue — skip time check

            if not risk:
                continue  # No SL/Target set for this position

            # ── One canonical stop: protective below entry, profit lock above ──
            sl = risk.get("sl")
            target = risk.get("target")

            if _TRAILING_SL_PCT > 0 and risk.get("sl_source") != "index_bracket":
                trail = compute_trailed_sl(
                    entry=float(entry or 0.0),
                    current_sl=float(sl or 0.0),
                    ltp=float(ltp),
                    trail_high=float(risk.get("trail_high") or entry or 0.0),
                    pending_high=float(risk.get("pending_high") or 0.0),
                    high_streak=int(risk.get("high_streak") or 0),
                    first_step_done=bool(risk.get("first_step_done")),
                )
                risk["trail_high"] = trail["trail_high"]
                risk["pending_high"] = trail["pending_high"]
                risk["high_streak"] = trail["high_streak"]
                if trail["sl"] is not None:
                    prev_sl = sl
                    risk["sl"] = trail["sl"]
                    risk["first_step_done"] = True
                    risk["trail_armed"] = True
                    risk["sl_source"] = "trailing"
                    risk["sl_updated_at"] = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
                    sl = risk["sl"]
                    _save_position_risk_state()
                    logger.info(
                        f"↗ Trail {row['option_type']} {row['strike']} (id {pos_id}): "
                        f"SL ₹{prev_sl} → ₹{sl} | high ₹{risk['trail_high']} | LTP ₹{ltp}"
                    )
                    asyncio.create_task(_broadcast_sl_update(pos_id, float(sl), float(ltp), risk))
            else:
                risk["trail_armed"] = False

            # Consume intrabar tick extremes so sub-second SL/Target spikes are never missed
            opt_low, opt_high = _pop_tick_extreme(_OPTION_TICK_EXTREMES, sec_id, float(ltp))

            # ── Check SL hit ──
            # The active stop may sit above entry (locked profit) — still valid.
            if sl and opt_low <= float(sl):
                sl_exec_ltp = float(ltp) if float(ltp) <= float(sl) else float(opt_low)
                pnl = round((sl_exec_ltp - float(entry)) * lot_size, 2)
                msg = (f"⛔ <b>SL HIT</b>\n{row['option_type']} {row['strike']} x{row['num_lots'] or 1}\n"
                       f"Entry: ₹{entry} → Exit: ₹{sl_exec_ltp}\nP&L: ₹{pnl:.2f}")
                _dispatch_managed_exit(row, sl_exec_ltp, pnl, "SL_HIT", msg)
                continue

            # ── Check Target hit ──
            if target and opt_high >= float(target):
                from gann.auto_live_entry import should_auto_exit_on_target

                if should_auto_exit_on_target(risk):
                    tgt_exec_ltp = float(ltp) if float(ltp) >= float(target) else float(opt_high)
                    pnl = round((tgt_exec_ltp - float(entry)) * lot_size, 2)
                    msg = (
                        f"🎯 <b>TARGET HIT</b>\n{row['option_type']} {row['strike']} "
                        f"x{row['num_lots'] or 1}\n"
                        f"Entry: ₹{entry} → Exit: ₹{tgt_exec_ltp}\nP&L: ₹{pnl:.2f}"
                    )
                    _dispatch_managed_exit(row, tgt_exec_ltp, pnl, "TARGET_HIT", msg)
                    continue
                # Manual / non-auto: target is advice only; SL remains the auto-close line.
                if risk.get("exit_advisory") != "TARGET_HIT":
                    risk["exit_advisory"] = "TARGET_HIT"
                    risk["exit_advisory_at"] = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
                    _save_position_risk_state()
                    logger.warning(
                        f"TARGET HIT advisory for position {pos_id} @ ₹{ltp} "
                        f"(no auto-exit; SL line remains authoritative)"
                    )

    await _evaluate_index_brackets()


async def _auto_exit_position(pos_id: int, exit_ltp: float, pnl: float, outcome: str):
    """Close a position automatically (SL/Target hit)."""
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM option_positions WHERE id = ? AND status = 'OPEN'", (pos_id,))
        pos_row = cur.fetchone()
        cur.execute("""
            UPDATE option_positions SET status = 'CLOSED', outcome = ?,
            exit_ltp = ?, exit_time = ?, pnl = ? WHERE id = ? AND status = 'OPEN'
        """, (outcome, exit_ltp, now_ist, pnl, pos_id))
        conn.commit()
        conn.close()
        # Clean up risk tracking
        _POSITION_RISK.pop(pos_id, None)
        _save_position_risk_state()
        if pos_row:
            _attach_exit_analytics(
                dict(pos_row),
                outcome=str(outcome or ""),
                exit_ltp=float(exit_ltp),
                exit_time=now_ist,
                pnl=float(pnl),
            )
        logger.info(f"✓ AUTO EXIT [{outcome}]: ID:{pos_id} | Exit: {exit_ltp} | P&L: ₹{pnl}")
    except Exception as e:
        logger.error(f"Auto exit error for pos {pos_id}: {e}")


def _link_intelligence_trade_outcome(
    pos: Dict[str, Any],
    exit_ltp: float,
    outcome: str,
    pnl: Optional[float] = None,
) -> None:
    """Best-effort journal linkage; a logging failure can never block an exit."""
    try:
        from gann.scalp_journal import link_scalp_outcome

        entry = float(pos.get("entry_ltp") or 0)
        link_scalp_outcome(
            symbol=str(pos.get("symbol") or ""),
            option_side=str(pos.get("option_type") or ""),
            strike=float(pos.get("strike") or 0),
            entry_ltp=entry,
            exit_ltp=float(exit_ltp or 0),
            pnl_points=round(float(exit_ltp or 0) - entry, 2),
            outcome=str(outcome or ""),
            position_id=int(pos.get("id") or 0) or None,
        )
    except Exception as e:
        logger.debug(f"intelligence outcome link skipped: {e}")


async def _broadcast_sl_update(pos_id: int, sl: float, ltp: float, risk: dict):
    """Push a trailed stop to the UI so the chart line and badge follow it live."""
    payload = {
        "type": "sl_update",
        "position_id": pos_id,
        "sl": round(float(sl), 2),
        "ltp": round(float(ltp), 2),
        "trail_high": round(float(risk.get("trail_high") or 0.0), 2),
        "trail_armed": bool(risk.get("trail_armed")),
        "source": "trailing",
    }
    await _broadcast_option_tick(payload)


async def _run_managed_exit(pos_row: dict, exit_ltp: float, pnl: float, outcome: str, message: str):
    """Execute a claimed exit off the 1s loop, then notify."""
    pos_id = int(pos_row["id"])
    try:
        if not await _auto_exit_managed_position(pos_row, exit_ltp, pnl, outcome, claimed=True):
            # Broker rejected — back off briefly instead of retrying every second.
            _EXIT_RETRY_AFTER[pos_id] = time.monotonic() + 5.0
            return
        _EXIT_RETRY_AFTER.pop(pos_id, None)
        _link_intelligence_trade_outcome(pos_row, exit_ltp, outcome, pnl)
        asyncio.create_task(_send_telegram(message))
        asyncio.create_task(_broadcast_alert(outcome, pos_id, pos_row, exit_ltp, pnl))
    except Exception as e:
        _EXIT_RETRY_AFTER[pos_id] = time.monotonic() + 5.0
        logger.error(f"Managed exit {outcome} failed for position {pos_id}: {e}")
    finally:
        _release_exit(pos_id)


def _dispatch_managed_exit(pos_row, exit_ltp: float, pnl: float, outcome: str, message: str) -> bool:
    """Claim the position and run its exit as a task (never blocks the SL loop)."""
    pos_id = int(pos_row["id"])
    retry_at = _EXIT_RETRY_AFTER.get(pos_id)
    if retry_at and time.monotonic() < retry_at:
        return False
    if not _claim_exit(pos_id):
        return False
    logger.info(f"⚡ {outcome} triggered for position {pos_id} @ ₹{exit_ltp}")
    asyncio.create_task(_run_managed_exit(dict(pos_row), float(exit_ltp), float(pnl), outcome, message))
    return True


async def _auto_exit_managed_position(pos_row, exit_ltp: float, pnl: float, outcome: str, claimed: bool = False) -> bool:
    trade_mode = _normalize_trade_mode(pos_row.get("trade_mode"))
    pos_id = int(pos_row["id"])
    if trade_mode != "live":
        await _auto_exit_position(pos_id, exit_ltp, pnl, outcome)
        return True

    sell_qty = _resolve_exit_sell_qty(
        lot_size=int(pos_row.get("lot_size") or 0),
        num_lots=int(pos_row.get("num_lots") or 1),
        symbol=str(pos_row.get("symbol") or "NIFTY"),
        security_id=str(pos_row.get("security_id") or ""),
        exit_lots=0,
    )
    if sell_qty <= 0:
        logger.error(f"Live auto exit skipped for pos {pos_id}: sell_qty=0")
        return False

    req = LiveExitReq(
        position_id=pos_id,
        security_id=str(pos_row.get("security_id") or ""),
        exchange_segment="BSE_FNO" if str(pos_row.get("symbol") or "").upper() == "SENSEX" else "NSE_FNO",
        quantity=sell_qty,
        symbol=str(pos_row.get("symbol") or "NIFTY"),
        option_type=str(pos_row.get("option_type") or "CE"),
        strike=float(pos_row.get("strike") or 0.0),
        exit_qty=0,
        order_type="MARKET",
        price=0.0,
    )
    try:
        result = await asyncio.to_thread(
            _execute_live_exit_order,
            req,
            False,
            f"auto_{outcome.lower()}_{pos_id}",
            f"Auto exit: {outcome}",
            not claimed,
        )
        if result.get("success"):
            return True
        err = str(result.get("error") or result.get("order_status") or "")
        logger.error(f"Live auto exit failed for pos {pos_id}: {result}")
        # Retry once with broker-capped qty if reject looks like size/funds mismatch
        broker_qty = _broker_open_qty_for_security(str(pos_row.get("security_id") or ""))
        if broker_qty > 0 and broker_qty != sell_qty:
            req.quantity = broker_qty
            logger.warning(f"Retrying auto exit pos {pos_id} with broker qty={broker_qty} (was {sell_qty})")
            result2 = await asyncio.to_thread(
                _execute_live_exit_order,
                req,
                False,
                f"auto_{outcome.lower()}_{pos_id}_retry",
                f"Auto exit retry: {outcome}",
                not claimed,
            )
            if result2.get("success"):
                return True
            logger.error(f"Live auto exit retry failed for pos {pos_id}: {result2} | prior={err}")
    except Exception as e:
        logger.error(f"Live auto exit error for pos {pos_id}: {e}")
    return False


async def _broadcast_alert(alert_type: str, pos_id: int, pos_row, ltp: float, pnl: float):
    """Broadcast alert to all option-stream WS clients."""
    payload = {
        "type": "alert",
        "alert_type": alert_type,
        "position_id": pos_id,
        "option_type": pos_row["option_type"],
        "strike": pos_row["strike"],
        "symbol": pos_row["symbol"],
        "ltp": ltp,
        "pnl": round(pnl, 2),
    }
    await _broadcast_option_tick(payload)


def _today_ist_date() -> str:
    return datetime.now(IST).strftime('%Y-%m-%d')


def _kill_switch_reason_label(reason: str) -> str:
    return {
        "LIVE_REALIZED_LOSS_LIMIT": "Live realized loss limit hit",
        "LIVE_UNREALIZED_LOSS_LIMIT": "Live unrealized loss limit hit",
        "LIVE_DAILY_LOSS_LIMIT": "Live daily loss limit hit",
        "MANUAL": "Manual kill switch",
    }.get(reason or "", "Kill switch active")


def _can_reset_kill_switch() -> bool:
    if not _KILL_SWITCH_ACTIVE:
        return True
    return not (
        _KILL_SWITCH_TRIGGER_DATE == _today_ist_date()
        and _KILL_SWITCH_REASON in _HARD_STOP_KILL_REASONS
    )


def _kill_switch_payload() -> Dict[str, Any]:
    context = dict(_KILL_SWITCH_CONTEXT or {})
    reason = _KILL_SWITCH_REASON or None
    payload = {
        "kill_switch_enabled": _KILL_SWITCH_ENABLED,
        "kill_switch_active": bool(_KILL_SWITCH_ENABLED and _KILL_SWITCH_ACTIVE),
        "daily_loss_limit": _DAILY_LOSS_LIMIT,
        "live_realized_loss_limit": _LIVE_REALIZED_LOSS_LIMIT,
        "live_unrealized_loss_limit": _LIVE_UNREALIZED_LOSS_LIMIT,
        "reason": reason,
        "reason_label": _kill_switch_reason_label(_KILL_SWITCH_REASON) if reason else None,
        "trigger_date": _KILL_SWITCH_TRIGGER_DATE or None,
        "can_reset": _can_reset_kill_switch(),
        "context": context,
    }
    for key in (
        "trigger_metric",
        "trigger_value",
        "trigger_limit",
        "realized_pnl",
        "realized_loss",
        "unrealized_pnl",
        "unrealized_loss",
        "open_live_positions",
    ):
        if key in context:
            payload[key] = context[key]
    return payload


def _kill_switch_http_detail() -> str:
    payload = _kill_switch_payload()
    parts = [f"🚨 KILL SWITCH ACTIVE: {payload['reason_label']}"]
    trigger_value = payload.get("trigger_value")
    trigger_limit = payload.get("trigger_limit")
    if trigger_value is not None and trigger_limit is not None:
        parts.append(f"Trigger ₹{float(trigger_value):.2f} / limit ₹{float(trigger_limit):.2f}")
    if not payload.get("can_reset") and payload.get("trigger_date"):
        parts.append(f"Live entries blocked for {payload['trigger_date']}")
    else:
        parts.append("Live entries blocked")
    return ". ".join(parts)


def _clear_kill_switch_state(persist: bool = True) -> None:
    global _KILL_SWITCH_ACTIVE, _KILL_SWITCH_REASON, _KILL_SWITCH_TRIGGER_DATE, _KILL_SWITCH_CONTEXT
    _KILL_SWITCH_ACTIVE = False
    _KILL_SWITCH_REASON = ""
    _KILL_SWITCH_TRIGGER_DATE = ""
    _KILL_SWITCH_CONTEXT = {}
    if persist:
        _persist_kill_switch(False)


def _refresh_kill_switch_state_for_today() -> None:
    if not _KILL_SWITCH_ACTIVE:
        return
    if _KILL_SWITCH_TRIGGER_DATE and _KILL_SWITCH_TRIGGER_DATE != _today_ist_date():
        logger.info("✓ Kill switch expired for new trading day")
        _clear_kill_switch_state(persist=True)


async def _activate_kill_switch(reason: str, context: Optional[Dict[str, Any]] = None) -> bool:
    global _KILL_SWITCH_ACTIVE, _KILL_SWITCH_REASON, _KILL_SWITCH_TRIGGER_DATE, _KILL_SWITCH_CONTEXT
    if not _KILL_SWITCH_ENABLED:
        logger.info("Kill switch disabled; ignoring activation (%s)", reason)
        return False

    _refresh_kill_switch_state_for_today()
    trigger_date = _today_ist_date()
    payload_context = dict(context or {})
    was_active = _KILL_SWITCH_ACTIVE and _KILL_SWITCH_TRIGGER_DATE == trigger_date and _KILL_SWITCH_REASON == reason

    _KILL_SWITCH_ACTIVE = True
    _KILL_SWITCH_REASON = reason
    _KILL_SWITCH_TRIGGER_DATE = trigger_date
    _KILL_SWITCH_CONTEXT = payload_context
    _persist_kill_switch(True, reason=reason, trigger_date=trigger_date, context=payload_context)

    if was_active:
        return False

    payload = _kill_switch_payload()
    logger.warning(_kill_switch_http_detail())

    lines = [
        "🚨 <b>KILL SWITCH ACTIVATED</b>",
        payload["reason_label"],
    ]
    if payload.get("realized_loss") is not None:
        lines.append(f"Realized loss: ₹{float(payload['realized_loss']):.2f}")
    if payload.get("unrealized_loss") is not None:
        lines.append(f"Unrealized loss: ₹{float(payload['unrealized_loss']):.2f}")
    if payload.get("trigger_limit") is not None:
        lines.append(f"Trigger limit: ₹{float(payload['trigger_limit']):.2f}")
    lines.append(f"Live entries blocked for {payload.get('trigger_date') or trigger_date}.")

    asyncio.create_task(_send_telegram("\n".join(lines)))
    await _broadcast_option_tick({"type": "alert", "alert_type": "KILL_SWITCH", **payload})
    return True


def _get_live_loss_snapshot() -> Dict[str, Any]:
    today_ist = _today_ist_date()
    # Always sync first so ghost OPEN + SL cannot inflate unrealized / trigger exits
    try:
        _sync_live_positions_with_broker(force=False)
    except Exception as e:
        logger.debug(f"live loss snapshot sync skipped: {e}")

    broker_snapshot = _get_live_broker_pnl_snapshot(force=False)
    broker_positions = broker_snapshot.get("positions", []) if broker_snapshot.get("success") else []
    broker_open_sec_ids = _broker_open_security_ids(broker_positions)

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT COALESCE(SUM(pnl), 0) AS total_pnl
            FROM option_positions
            WHERE status = 'CLOSED' AND trade_mode = 'live'
              AND outcome IN ('LIVE_EXIT','BROKER_EXIT','SL_HIT','TARGET_HIT','TIME_EXIT')
              AND exit_time IS NOT NULL AND date(exit_time) = ?
            """,
            (today_ist,),
        )
        realized_row = cur.fetchone()
        cur.execute(
            """
            SELECT id, symbol, option_type, strike, security_id, entry_ltp, current_ltp, lot_size, num_lots
            FROM option_positions
            WHERE status = 'OPEN' AND trade_mode = 'live'
            """
        )
        open_rows = [dict(r) for r in cur.fetchall()]

    if broker_snapshot.get("success"):
        open_rows = [
            row for row in open_rows
            if not str(row.get("security_id", "") or "").strip()
            or str(row.get("security_id", "") or "").strip() in broker_open_sec_ids
        ]

    realized_pnl = float((realized_row[0] if realized_row else 0) or 0.0)
    if broker_snapshot.get("success"):
        realized_pnl = float(broker_snapshot.get("realized_pnl") or 0.0)
    unrealized_pnl = 0.0
    open_positions = []

    for row in open_rows:
        symbol = str(row["symbol"] or "").upper()
        sec_id = str(row["security_id"] or "")
        entry_ltp = float(row["entry_ltp"] or 0.0)
        live_ltp = OPTION_LTP_CACHE.get(sec_id)
        current_ltp = float(live_ltp if live_ltp is not None else ((row["current_ltp"] or entry_ltp) or 0.0))
        quantity = int(row["lot_size"] or 0)
        if quantity <= 0:
            quantity = max(1, int(row["num_lots"] or 1)) * _default_symbol_lot_size(symbol)
        pnl = (current_ltp - entry_ltp) * quantity
        unrealized_pnl += pnl
        open_positions.append({
            "id": int(row["id"]),
            "symbol": symbol,
            "option_type": str(row["option_type"] or "").upper(),
            "strike": float(row["strike"] or 0.0),
            "security_id": sec_id,
            "exchange_segment": "BSE_FNO" if symbol == "SENSEX" else "NSE_FNO",
            "quantity": quantity,
            "num_lots": int(row["num_lots"] or 1),
            "entry_ltp": round(entry_ltp, 2),
            "current_ltp": round(current_ltp, 2),
            "pnl": round(pnl, 2),
        })

    if broker_snapshot.get("success"):
        unrealized_pnl = float(broker_snapshot.get("unrealized_pnl") or 0.0)

    realized_loss = abs(realized_pnl) if realized_pnl < 0 else 0.0
    unrealized_loss = abs(unrealized_pnl) if unrealized_pnl < 0 else 0.0
    return {
        "date": today_ist,
        "realized_pnl": round(realized_pnl, 2),
        "realized_loss": round(realized_loss, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "unrealized_loss": round(unrealized_loss, 2),
        "open_positions": open_positions,
        "open_live_positions": len(open_positions),
    }


async def _flatten_live_positions(trigger_reason: str, positions: Optional[list] = None) -> Dict[str, Any]:
    live_positions = list(positions or [])
    if not live_positions:
        live_positions = _get_live_loss_snapshot().get("open_positions", [])
    if not live_positions:
        return {"success": True, "closed": 0, "failed": 0, "results": []}

    results = []
    closed = 0
    failed = 0
    for pos in live_positions:
        req = LiveExitReq(
            position_id=int(pos["id"]),
            security_id=str(pos["security_id"]),
            exchange_segment=str(pos.get("exchange_segment") or "NSE_FNO"),
            quantity=int(pos.get("quantity") or 0),
            symbol=str(pos.get("symbol") or "NIFTY"),
            option_type=str(pos.get("option_type") or "CE"),
            strike=float(pos.get("strike") or 0.0),
            exit_qty=0,
        )
        try:
            result = await asyncio.to_thread(
                _execute_live_exit_order,
                req,
                False,
                f"hard_stop_{trigger_reason.lower()}_{pos['id']}",
                f"Hard stop exit: {trigger_reason}",
            )
        except Exception as e:
            logger.error(f"Hard stop exit failed for live position {pos['id']}: {e}")
            result = {"success": False, "position_id": pos["id"], "error": str(e)}

        results.append(result)
        if result.get("success"):
            closed += 1
        else:
            failed += 1

    return {"success": failed == 0, "closed": closed, "failed": failed, "results": results}


async def _check_daily_loss_limit():
    """Apply live-mode hard stop rules and keep the kill switch scoped to the current IST day."""
    try:
        _refresh_kill_switch_state_for_today()
        snapshot = _get_live_loss_snapshot()
        realized_loss = float(snapshot.get("realized_loss") or 0.0)
        unrealized_loss = float(snapshot.get("unrealized_loss") or 0.0)

        if realized_loss >= _LIVE_REALIZED_LOSS_LIMIT:
            await _activate_kill_switch(
                "LIVE_REALIZED_LOSS_LIMIT",
                {
                    "trigger_metric": "realized_loss",
                    "trigger_value": round(realized_loss, 2),
                    "trigger_limit": _LIVE_REALIZED_LOSS_LIMIT,
                    "realized_pnl": snapshot["realized_pnl"],
                    "realized_loss": round(realized_loss, 2),
                    "unrealized_pnl": snapshot["unrealized_pnl"],
                    "unrealized_loss": round(unrealized_loss, 2),
                    "open_live_positions": snapshot["open_live_positions"],
                },
            )
            return

        if realized_loss >= _DAILY_LOSS_LIMIT:
            await _activate_kill_switch(
                "LIVE_DAILY_LOSS_LIMIT",
                {
                    "trigger_metric": "realized_loss",
                    "trigger_value": round(realized_loss, 2),
                    "trigger_limit": _DAILY_LOSS_LIMIT,
                    "realized_pnl": snapshot["realized_pnl"],
                    "realized_loss": round(realized_loss, 2),
                    "unrealized_pnl": snapshot["unrealized_pnl"],
                    "unrealized_loss": round(unrealized_loss, 2),
                    "open_live_positions": snapshot["open_live_positions"],
                },
            )
            return

        if unrealized_loss >= _LIVE_UNREALIZED_LOSS_LIMIT:
            activated = await _activate_kill_switch(
                "LIVE_UNREALIZED_LOSS_LIMIT",
                {
                    "trigger_metric": "unrealized_loss",
                    "trigger_value": round(unrealized_loss, 2),
                    "trigger_limit": _LIVE_UNREALIZED_LOSS_LIMIT,
                    "realized_pnl": snapshot["realized_pnl"],
                    "realized_loss": round(realized_loss, 2),
                    "unrealized_pnl": snapshot["unrealized_pnl"],
                    "unrealized_loss": round(unrealized_loss, 2),
                    "open_live_positions": snapshot["open_live_positions"],
                },
            )
            if activated and snapshot["open_positions"]:
                await _flatten_live_positions("LIVE_UNREALIZED_LOSS_LIMIT", snapshot["open_positions"])
            return
    except Exception as e:
        logger.debug(f"Daily loss check error: {e}")


async def _auto_subscribe_open_positions():
    """On startup, auto-subscribe to WS for all open position security IDs.
    Waits for Dhan WS to connect first, then subscribes without needing option chain tab."""
    # Wait for Dhan WS to be ready (max 30s)
    for _ in range(60):
        if _dhan_ws and _dhan_ws.is_connected:
            break
        await asyncio.sleep(0.5)
    else:
        logger.warning("Auto-subscribe: Dhan WS not ready after 30s, skipping")
        return

    try:
        subscribed = await _ensure_position_subscriptions()
        if not subscribed:
            logger.info("Auto-subscribe: no new open-position contracts to subscribe")
    except Exception as e:
        logger.error(f"Auto-subscribe failed: {e}")


# ══════════════════════════════════════════════════════════════════
# AUTO MODEL RETRAINING SCHEDULER
# ══════════════════════════════════════════════════════════════════

async def _model_retrain_scheduler():
    """Runs daily at the configured time (default 09:00 IST, before market open).
    Only retrains if the model is >7 days old or accuracy drifted."""
    ist = IST

    while True:
        try:
            now_ist = datetime.now(ist)
            sched_parts = _RETRAIN_STATUS["schedule"].split(":")
            sched_hour, sched_min = int(sched_parts[0]), int(sched_parts[1])

            # Next scheduled time
            target = now_ist.replace(hour=sched_hour, minute=sched_min, second=0, microsecond=0)
            if now_ist >= target:
                target += timedelta(days=1)

            wait_secs = (target - now_ist).total_seconds()
            logger.info(f"[Retrain Scheduler] Next retrain at {target.strftime('%Y-%m-%d %H:%M IST')} ({wait_secs/3600:.1f}h)")
            await asyncio.sleep(wait_secs)

            # Check if model file is recent enough (skip if retrained < 3 days ago)
            model_path = Path(__file__).parent.parent / "models" / "xgboost_direction_model.pkl"
            if model_path.exists():
                model_age_days = (datetime.now() - datetime.fromtimestamp(model_path.stat().st_mtime)).days
                if model_age_days < 3:
                    logger.info(f"[Retrain Scheduler] Model is only {model_age_days}d old, skipping")
                    continue

            # Run retrain in thread pool to avoid blocking event loop
            _RETRAIN_STATUS["running"] = True
            _RETRAIN_STATUS["last_run"] = datetime.now(ist).isoformat()
            logger.info("[Retrain Scheduler] Starting auto-retrain...")

            loop = asyncio.get_event_loop()
            pipeline = ModelRetrainingPipeline()
            result = await loop.run_in_executor(None, pipeline.run_full_pipeline)

            _RETRAIN_STATUS["running"] = False
            _RETRAIN_STATUS["result"] = result

            if result.get("success"):
                # Reload model in the live predictor
                levels_generator.predictor.load_model(model_path)
                msg = (f"✅ <b>Model Retrained</b>\n"
                       f"Accuracy: {result['metrics'].get('accuracy', 0):.1%}\n"
                       f"F1: {result['metrics'].get('f1_score', 0):.4f}\n"
                       f"Duration: {result.get('duration', 0):.0f}s")
                asyncio.create_task(_send_telegram(msg))
                logger.info(f"[Retrain Scheduler] ✓ Retrain success: acc={result['metrics'].get('accuracy', 0):.1%}")
            else:
                msg = f"❌ <b>Model Retrain Failed</b>\n{result.get('error', 'Unknown error')}"
                asyncio.create_task(_send_telegram(msg))
                logger.error(f"[Retrain Scheduler] Retrain failed: {result.get('error')}")

        except Exception as e:
            _RETRAIN_STATUS["running"] = False
            logger.error(f"[Retrain Scheduler] Error: {e}")
            await asyncio.sleep(3600)  # retry in 1h


# ══════════════════════════════════════════════════════════════════
# OI SNAPSHOT COLLECTOR (for heatmap)
# ══════════════════════════════════════════════════════════════════

async def _oi_snapshot_collector():
    """Every 5 minutes during market hours, capture OI snapshot for heatmap."""
    ist = IST

    while True:
        await asyncio.sleep(300)  # 5 minutes
        try:
            now_ist = datetime.now(ist)
            # Only during market hours (9:15 - 15:30 IST)
            market_start = now_ist.replace(hour=9, minute=15, second=0)
            market_end = now_ist.replace(hour=15, minute=30, second=0)
            if now_ist < market_start or now_ist > market_end:
                continue
            if now_ist.weekday() >= 5:  # skip weekends
                continue

            for sym, oc_cfg in _OC_UNDERLYING.items():
                try:
                    raw = dhan_client.get_option_chain(
                        underlying_scrip=oc_cfg["scrip"],
                        underlying_seg=oc_cfg["seg"],
                        expiry=_get_nearest_expiry(sym)
                    )
                    oc_data = raw.get("data", {}).get("oc", {})
                    spot = raw.get("data", {}).get("last_price", 0)
                    if not oc_data or not spot:
                        continue

                    strike_round = oc_cfg["strike_round"]
                    atm = round(spot / strike_round) * strike_round

                    snapshot = {
                        "timestamp": now_ist.strftime("%H:%M"),
                        "spot": spot,
                        "atm": atm,
                        "strikes": {},
                    }

                    for s_str, s_data in oc_data.items():
                        try:
                            strike_val = float(s_str)
                        except (ValueError, TypeError):
                            continue
                        if abs(strike_val - atm) > 15 * strike_round:
                            continue
                        ce = s_data.get("ce", {})
                        pe = s_data.get("pe", {})
                        snapshot["strikes"][str(int(strike_val))] = {
                            "ce_oi": ce.get("oi", 0),
                            "pe_oi": pe.get("oi", 0),
                            "ce_change": ce.get("oi", 0) - ce.get("previous_oi", 0),
                            "pe_change": pe.get("oi", 0) - pe.get("previous_oi", 0),
                            "ce_vol": ce.get("volume", 0),
                            "pe_vol": pe.get("volume", 0),
                        }

                    snapshots = _OI_SNAPSHOTS.setdefault(sym, [])
                    snapshots.append(snapshot)
                    while len(snapshots) > 60:
                        snapshots.pop(0)
                except Exception as sym_err:
                    logger.debug(f"OI snapshot error for {sym}: {sym_err}")

        except Exception as e:
            logger.debug(f"OI snapshot error: {e}")


def _get_nearest_expiry(symbol: str = "NIFTY") -> str:
    """Return nearest valid expiry via Dhan expiry list with short-lived cache."""
    ist = IST
    today = datetime.now(ist).date()
    now_ts = datetime.now().timestamp()
    symbol_u = symbol.upper()

    cached = _EXPIRY_CACHE.get(symbol_u)
    if cached and (now_ts - float(cached.get("ts", 0.0)) < _EXPIRY_CACHE_TTL_SECONDS):
        cached_expiry = str(cached.get("expiry", "")).strip()
        if cached_expiry:
            return cached_expiry

    try:
        oc_cfg = _OC_UNDERLYING.get(symbol_u, _OC_UNDERLYING.get("NIFTY"))
        if oc_cfg:
            expiries = dhan_client.get_expiry_list(
                underlying_scrip=oc_cfg["scrip"],
                underlying_seg=oc_cfg["seg"]
            )
            if expiries:
                today_str = today.strftime("%Y-%m-%d")
                future = [e for e in sorted(expiries) if e >= today_str]
                if future:
                    selected = future[0]
                else:
                    selected = sorted(expiries)[-1]

                _EXPIRY_CACHE[symbol_u] = {"expiry": selected, "ts": now_ts}
                return selected
    except Exception as e:
        logger.debug(f"Expiry list fetch failed, using cache/fallback: {e}")

    # If API is temporarily down, return stale cache instead of generating invalid date.
    if cached:
        cached_expiry = str(cached.get("expiry", "")).strip()
        if cached_expiry:
            return cached_expiry

    # Last-resort fallback weekday per symbol.
    fallback_weekday = {
        "NIFTY": 1,      # Tuesday
        "BANKNIFTY": 1,  # Tuesday
        "SENSEX": 4,     # Friday
    }.get(symbol_u, 1)

    days_ahead = (fallback_weekday - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def _get_live_positions_snapshot(force: bool = False) -> Dict[str, Any]:
    now_ts = time.time()
    cached_positions = _LIVE_POSITIONS_CACHE.get("positions", [])
    if not force and cached_positions and (now_ts - float(_LIVE_POSITIONS_CACHE.get("ts", 0.0)) < _LIVE_POSITIONS_CACHE_TTL_SECONDS):
        return {"success": True, "positions": cached_positions, "cached": True}
    if dhan_order_client is None:
        return {"success": False, "positions": [], "error": "Live trading not available"}

    resp = dhan_order_client.get_positions()
    if resp.get("success"):
        _LIVE_POSITIONS_CACHE["ts"] = now_ts
        _LIVE_POSITIONS_CACHE["positions"] = resp.get("positions", []) or []
    return resp


def _get_live_broker_pnl_snapshot(force: bool = False) -> Dict[str, Any]:
    live_resp = _get_live_positions_snapshot(force=force)
    if not live_resp.get("success"):
        return {
            "success": False,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "open_count": 0,
            "closed_positions": [],
            "positions": [],
            "error": live_resp.get("error"),
        }

    realized_pnl = 0.0
    unrealized_pnl = 0.0
    open_count = 0
    closed_positions = []
    positions = live_resp.get("positions", []) or []

    for pos in positions:
        open_qty = _live_position_open_qty(pos)
        buy_qty = int(float(pos.get("buyQty", 0) or 0))
        sell_qty = int(float(pos.get("sellQty", 0) or 0))
        if open_qty <= 0 and buy_qty <= 0 and sell_qty <= 0:
            continue

        realized_value = float(pos.get("realizedProfit", 0) or 0.0)
        realized_pnl += realized_value

        if open_qty > 0 and str(pos.get("positionType", "") or "").upper() != "CLOSED":
            unrealized_pnl += float(pos.get("unrealizedProfit", 0) or 0.0)
            open_count += 1
            continue

        closed_positions.append({
            "symbol": _infer_symbol_from_live_position(pos),
            "option_type": _normalize_live_option_type(pos.get("drvOptionType")),
            "strike": float(pos.get("drvStrikePrice", 0) or 0.0),
            "entry_ltp": float(pos.get("buyAvg", 0) or pos.get("costPrice", 0) or 0.0),
            "exit_ltp": float(pos.get("sellAvg", 0) or 0.0),
            "pnl": round(realized_value, 2),
            "lot_size": max(buy_qty, sell_qty, open_qty, 0),
            "entry_time": None,
            "exit_time": None,
            "trade_mode": "live",
            "duration_mins": None,
        })

    closed_positions.sort(key=lambda row: abs(float(row.get("pnl") or 0.0)), reverse=True)
    return {
        "success": True,
        "realized_pnl": round(realized_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "open_count": open_count,
        "closed_positions": closed_positions,
        "positions": positions,
    }


def _record_live_trade_journal(
    *,
    order_id: Optional[str] = None,
    request_tag: Optional[str] = None,
    symbol: Optional[str] = None,
    option_type: Optional[str] = None,
    strike: Optional[float] = None,
    security_id: Optional[str] = None,
    exchange_segment: Optional[str] = None,
    transaction_type: Optional[str] = None,
    quantity: Optional[int] = None,
    lot_size_per_lot: Optional[int] = None,
    order_type: Optional[str] = None,
    product_type: Optional[str] = None,
    requested_price: Optional[float] = None,
    order_status: Optional[str] = None,
    avg_traded_price: Optional[float] = None,
    traded_qty: Optional[int] = None,
    message: Optional[str] = None,
    broker_time: Optional[str] = None,
    raw: Optional[Any] = None,
) -> None:
    try:
        now_ist = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
        raw_json = json.dumps(raw, default=str) if raw is not None else None
        with get_db(commit=True) as conn:
            conn.execute(
                """
                INSERT INTO live_trade_journal (
                    order_id, request_tag, symbol, option_type, strike, security_id,
                    exchange_segment, transaction_type, quantity, lot_size_per_lot,
                    order_type, product_type, requested_price, order_status,
                    avg_traded_price, traded_qty, message, broker_time,
                    created_at, updated_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    request_tag = CASE WHEN excluded.request_tag <> '' THEN excluded.request_tag ELSE live_trade_journal.request_tag END,
                    symbol = CASE WHEN excluded.symbol <> '' THEN excluded.symbol ELSE live_trade_journal.symbol END,
                    option_type = CASE WHEN excluded.option_type <> '' THEN excluded.option_type ELSE live_trade_journal.option_type END,
                    strike = CASE WHEN excluded.strike > 0 THEN excluded.strike ELSE live_trade_journal.strike END,
                    security_id = CASE WHEN excluded.security_id <> '' THEN excluded.security_id ELSE live_trade_journal.security_id END,
                    exchange_segment = CASE WHEN excluded.exchange_segment <> '' THEN excluded.exchange_segment ELSE live_trade_journal.exchange_segment END,
                    transaction_type = CASE WHEN excluded.transaction_type <> '' THEN excluded.transaction_type ELSE live_trade_journal.transaction_type END,
                    quantity = CASE WHEN excluded.quantity > 0 THEN excluded.quantity ELSE live_trade_journal.quantity END,
                    lot_size_per_lot = CASE WHEN excluded.lot_size_per_lot > 0 THEN excluded.lot_size_per_lot ELSE live_trade_journal.lot_size_per_lot END,
                    order_type = CASE WHEN excluded.order_type <> '' THEN excluded.order_type ELSE live_trade_journal.order_type END,
                    product_type = CASE WHEN excluded.product_type <> '' THEN excluded.product_type ELSE live_trade_journal.product_type END,
                    requested_price = CASE WHEN excluded.requested_price > 0 THEN excluded.requested_price ELSE live_trade_journal.requested_price END,
                    order_status = CASE WHEN excluded.order_status <> '' THEN excluded.order_status ELSE live_trade_journal.order_status END,
                    avg_traded_price = CASE WHEN excluded.avg_traded_price > 0 THEN excluded.avg_traded_price ELSE live_trade_journal.avg_traded_price END,
                    traded_qty = CASE WHEN excluded.traded_qty > 0 THEN excluded.traded_qty ELSE live_trade_journal.traded_qty END,
                    message = CASE WHEN excluded.message <> '' THEN excluded.message ELSE live_trade_journal.message END,
                    broker_time = CASE WHEN excluded.broker_time <> '' THEN excluded.broker_time ELSE live_trade_journal.broker_time END,
                    updated_at = excluded.updated_at,
                    raw_json = COALESCE(excluded.raw_json, live_trade_journal.raw_json)
                """,
                (
                    str(order_id or '').strip() or None,
                    str(request_tag or '').strip(),
                    str(symbol or '').strip().upper(),
                    str(option_type or '').strip().upper(),
                    float(strike or 0),
                    str(security_id or '').strip(),
                    str(exchange_segment or '').strip().upper(),
                    str(transaction_type or '').strip().upper(),
                    int(quantity or 0),
                    int(lot_size_per_lot or 0),
                    str(order_type or '').strip().upper(),
                    str(product_type or '').strip().upper(),
                    float(requested_price or 0),
                    str(order_status or '').strip().upper(),
                    float(avg_traded_price or 0),
                    int(traded_qty or 0),
                    str(message or '').strip(),
                    str(broker_time or '').strip(),
                    now_ist,
                    now_ist,
                    raw_json,
                ),
            )
    except Exception as e:
        logger.debug(f"Live trade journal error: {e}")


def _get_live_trade_journal_rows(limit: int = 30) -> list:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT order_id, request_tag, symbol, option_type, strike, security_id,
                   exchange_segment, transaction_type, quantity, lot_size_per_lot,
                   order_type, product_type, requested_price, order_status,
                   avg_traded_price, traded_qty, message, broker_time,
                   created_at, updated_at
            FROM live_trade_journal
            ORDER BY datetime(updated_at) DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]


def _normalize_live_option_type(option_type: Optional[str]) -> str:
    side = str(option_type or "").strip().upper()
    if side in ("CALL", "CE"):
        return "CE"
    if side in ("PUT", "PE"):
        return "PE"
    return side


def _live_position_open_qty(position: Dict[str, Any]) -> int:
    try:
        net_qty = int(float(position.get("netQty", 0) or 0))
    except Exception:
        net_qty = 0
    if net_qty:
        return net_qty
    try:
        buy_qty = int(float(position.get("buyQty", 0) or 0))
    except Exception:
        buy_qty = 0
    try:
        sell_qty = int(float(position.get("sellQty", 0) or 0))
    except Exception:
        sell_qty = 0
    return max(0, buy_qty - sell_qty)


def _broker_open_qty_for_security(security_id: str) -> int:
    """Current open qty on Dhan for a security_id (0 if unknown)."""
    sec = str(security_id or "").strip()
    if not sec or dhan_order_client is None:
        return 0
    try:
        snap = _get_live_positions_snapshot(force=False)
        if not snap.get("success"):
            return 0
        for pos in snap.get("positions") or []:
            if str(pos.get("securityId", "") or "").strip() != sec:
                continue
            if str(pos.get("positionType", "") or "").upper() == "CLOSED":
                return 0
            return max(0, int(_live_position_open_qty(pos)))
    except Exception:
        return 0
    return 0


def _resolve_exit_sell_qty(
    *,
    lot_size: int,
    num_lots: int,
    symbol: str,
    security_id: str = "",
    exit_lots: int = 0,
) -> int:
    """Sell qty = open units (never 2×). Cap to broker open when known."""
    total_lot_size = max(0, int(lot_size or 0))
    total_num_lots = max(1, int(num_lots or 1))
    lot_unit = max(1, _default_symbol_lot_size(symbol))
    expected = total_num_lots * lot_unit
    # If local lot_size looks doubled vs num_lots × lot unit, prefer expected
    if total_lot_size <= 0:
        total_lot_size = expected
    elif expected > 0 and total_lot_size > expected * 1.5:
        logger.warning(
            f"Exit qty corrected: local lot_size={total_lot_size} → expected={expected} "
            f"(num_lots={total_num_lots} × lot_unit={lot_unit})"
        )
        total_lot_size = expected
    per_lot = total_lot_size / total_num_lots if total_num_lots > 0 else total_lot_size
    lots = int(exit_lots) if int(exit_lots or 0) > 0 else total_num_lots
    is_full = lots >= total_num_lots
    sell_qty = int(total_lot_size if is_full else max(1, int(per_lot * lots)))
    broker_qty = _broker_open_qty_for_security(security_id)
    if broker_qty > 0:
        sell_qty = min(sell_qty, broker_qty)
    return max(0, int(sell_qty))


def _infer_symbol_from_live_position(position: Dict[str, Any]) -> str:
    trading_symbol = str(position.get("tradingSymbol", "") or "").strip().upper()
    for known in ("BANKNIFTY", "NIFTY", "SENSEX"):
        if trading_symbol.startswith(known):
            return known
    if trading_symbol:
        return re.split(r"[-_\s]", trading_symbol, maxsplit=1)[0].upper()
    return str(position.get("symbol", "") or "").strip().upper()


def _get_recent_live_journal_map(conn: sqlite3.Connection, security_ids: Set[str]) -> Dict[str, Dict[str, Any]]:
    if not security_ids:
        return {}
    placeholders = ",".join("?" for _ in security_ids)
    cur = conn.cursor()
    cur.execute(
        f"""
        SELECT security_id, symbol, option_type, strike, lot_size_per_lot,
               avg_traded_price, traded_qty, created_at, updated_at
        FROM live_trade_journal
        WHERE security_id IN ({placeholders}) AND transaction_type = 'BUY'
        ORDER BY datetime(updated_at) DESC, id DESC
        """,
        tuple(security_ids),
    )
    rows = [dict(r) for r in cur.fetchall()]
    journal_map: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        sec_id = str(row.get("security_id", "") or "").strip()
        if sec_id and sec_id not in journal_map:
            journal_map[sec_id] = row
    return journal_map


def _reconcile_live_positions_for_symbol(conn: sqlite3.Connection, symbol: str, broker_positions: list) -> int:
    requested_symbol = str(symbol or "").strip().upper()
    if not requested_symbol:
        return 0

    cursor = conn.cursor()
    cursor.execute(
        "SELECT security_id FROM option_positions WHERE UPPER(symbol) = ? AND status = 'OPEN' AND trade_mode = 'live'",
        (requested_symbol,),
    )
    existing_sec_ids = {
        str(row[0]).strip()
        for row in cursor.fetchall()
        if str(row[0]).strip()
    }

    relevant_positions = []
    security_ids: Set[str] = set()
    for pos in broker_positions or []:
        sec_id = str(pos.get("securityId", "") or "").strip()
        if not sec_id:
            continue
        if str(pos.get("positionType", "") or "").upper() == "CLOSED":
            continue
        open_qty = _live_position_open_qty(pos)
        if open_qty <= 0:
            continue
        pos_symbol = _infer_symbol_from_live_position(pos)
        if pos_symbol and pos_symbol != requested_symbol:
            continue
        relevant_positions.append(pos)
        security_ids.add(sec_id)

    if not relevant_positions:
        return 0

    journal_map = _get_recent_live_journal_map(conn, security_ids)
    inserted = 0
    now_ist = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')

    for pos in relevant_positions:
        sec_id = str(pos.get("securityId", "") or "").strip()
        if not sec_id or sec_id in existing_sec_ids:
            continue

        journal_row = journal_map.get(sec_id, {})
        symbol_value = str(journal_row.get("symbol") or _infer_symbol_from_live_position(pos) or requested_symbol).strip().upper()
        option_type = _normalize_live_option_type(
            journal_row.get("option_type")
            or pos.get("drvOptionType")
            or str(pos.get("tradingSymbol", "")).split("-")[-1]
        )
        try:
            strike = float(journal_row.get("strike") or pos.get("drvStrikePrice") or 0)
        except Exception:
            strike = 0.0
        try:
            entry_ltp = float(journal_row.get("avg_traded_price") or pos.get("buyAvg") or pos.get("costPrice") or 0)
        except Exception:
            entry_ltp = 0.0
        open_qty = _live_position_open_qty(pos)

        if symbol_value != requested_symbol or option_type not in ("CE", "PE") or strike <= 0 or open_qty <= 0 or entry_ltp <= 0:
            continue

        lot_size_per_lot = _resolve_order_lot_size(symbol_value, sec_id, journal_row.get("lot_size_per_lot") or 0)
        num_lots = max(1, int(round(open_qty / lot_size_per_lot))) if lot_size_per_lot > 0 else 1
        entry_time = str(journal_row.get("updated_at") or journal_row.get("created_at") or now_ist)
        try:
            current_ltp = float(OPTION_LTP_CACHE.get(sec_id) or entry_ltp)
        except Exception:
            current_ltp = entry_ltp

        cursor.execute(
            """
            INSERT INTO option_positions (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status, trade_mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live')
            """,
            (symbol_value, option_type, strike, int(sec_id), round(entry_ltp, 2), entry_time, round(current_ltp, 2), open_qty, num_lots),
        )
        existing_sec_ids.add(sec_id)
        inserted += 1
        logger.warning(f"Rebuilt missing live position from broker snapshot: {symbol_value} {option_type} {strike} | sec_id={sec_id} | qty={open_qty}")

    return inserted


def _broker_open_security_ids(broker_positions: list) -> Set[str]:
    """Security IDs that still have open quantity on Dhan."""
    open_ids: Set[str] = set()
    for pos in broker_positions or []:
        sec_id = str(pos.get("securityId", "") or "").strip()
        if not sec_id:
            continue
        if str(pos.get("positionType", "") or "").upper() == "CLOSED":
            continue
        if _live_position_open_qty(pos) > 0:
            open_ids.add(sec_id)
    return open_ids


def _broker_positions_by_security(broker_positions: list) -> Dict[str, Dict[str, Any]]:
    by_sec: Dict[str, Dict[str, Any]] = {}
    for pos in broker_positions or []:
        sec_id = str(pos.get("securityId", "") or "").strip()
        if sec_id:
            by_sec[sec_id] = pos
    return by_sec


def _close_live_positions_absent_from_broker(conn: sqlite3.Connection, broker_positions: list) -> int:
    """
    When a live position is gone from Dhan (manual exit on app/web), close the
    local OPEN row and clear its SL/target so the auto-exit worker cannot fire.
    """
    open_sec_ids = _broker_open_security_ids(broker_positions)
    by_sec = _broker_positions_by_security(broker_positions)
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, symbol, option_type, strike, security_id, entry_ltp, current_ltp, lot_size, num_lots
        FROM option_positions
        WHERE status = 'OPEN' AND trade_mode = 'live'
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    closed = 0
    risk_changed = False

    for row in rows:
        sec_id = str(row.get("security_id") or "").strip()
        if not sec_id:
            continue
        # Still open on broker → leave alone
        if sec_id in open_sec_ids:
            continue

        broker_pos = by_sec.get(sec_id) or {}
        entry = float(row.get("entry_ltp") or 0.0)
        lot = int(row.get("lot_size") or 0) or 1
        try:
            exit_ltp = float(
                broker_pos.get("sellAvg")
                or broker_pos.get("costPrice")
                or row.get("current_ltp")
                or OPTION_LTP_CACHE.get(sec_id)
                or entry
                or 0.0
            )
        except Exception:
            exit_ltp = entry
        try:
            if "realizedProfit" in broker_pos and broker_pos.get("realizedProfit") is not None:
                pnl = float(broker_pos.get("realizedProfit") or 0.0)
            else:
                pnl = (exit_ltp - entry) * lot
        except Exception:
            pnl = (exit_ltp - entry) * lot

        pos_id = int(row["id"])
        cur.execute(
            """
            UPDATE option_positions
            SET status = 'CLOSED', outcome = 'BROKER_EXIT',
                exit_ltp = ?, exit_time = ?, pnl = ?, current_ltp = ?
            WHERE id = ? AND status = 'OPEN'
            """,
            (round(exit_ltp, 2), now_ist, round(pnl, 2), round(exit_ltp, 2), pos_id),
        )
        if cur.rowcount:
            closed += 1
            if _POSITION_RISK.pop(pos_id, None) is not None:
                risk_changed = True
            logger.warning(
                f"Broker sync CLOSE: ID:{pos_id} {row.get('symbol')} {row.get('option_type')} "
                f"{row.get('strike')} | exit={exit_ltp} pnl={pnl:.2f} | SL cleared"
            )

    if risk_changed:
        _save_position_risk_state()
    return closed


def _sync_live_positions_with_broker(force: bool = True) -> Dict[str, Any]:
    """
    Full live sync: import opens from Dhan, close local ghosts, clear orphan SL.
    Safe to call from API routes and the background worker.
    """
    if dhan_order_client is None:
        return {"success": False, "closed": 0, "imported": 0, "error": "Live trading not available"}

    live_resp = _get_live_positions_snapshot(force=force)
    if not live_resp.get("success"):
        return {
            "success": False,
            "closed": 0,
            "imported": 0,
            "error": live_resp.get("error") or "Failed to fetch Dhan positions",
        }

    broker_positions = live_resp.get("positions", []) or []
    closed = imported = 0
    symbols: Set[str] = set()
    for pos in broker_positions:
        if _live_position_open_qty(pos) > 0 and str(pos.get("positionType", "") or "").upper() != "CLOSED":
            sym = _infer_symbol_from_live_position(pos)
            if sym:
                symbols.add(sym)
    if not symbols:
        symbols = {"NIFTY", "SENSEX", "BANKNIFTY"}

    with get_db(commit=True) as conn:
        closed = _close_live_positions_absent_from_broker(conn, broker_positions)
        for sym in symbols:
            imported += _reconcile_live_positions_for_symbol(conn, sym, broker_positions)

    if imported and _event_loop is not None:
        # Imported rows need live ticks before any stop can act on them.
        try:
            asyncio.run_coroutine_threadsafe(_ensure_position_subscriptions(), _event_loop)
        except Exception as e:
            logger.debug(f"post-import subscribe skipped: {e}")

    # Drop any risk rows whose position is no longer OPEN
    try:
        open_ids = set()
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id FROM option_positions WHERE status = 'OPEN'")
            open_ids = {int(r[0]) for r in cur.fetchall()}
        orphan_risk = [pid for pid in list(_POSITION_RISK.keys()) if pid not in open_ids]
        for pid in orphan_risk:
            _POSITION_RISK.pop(pid, None)
        if orphan_risk:
            _save_position_risk_state()
            logger.info(f"Cleared orphan SL risk entries: {orphan_risk}")
    except Exception as e:
        logger.debug(f"orphan risk prune skipped: {e}")

    trade_ledger = _reconcile_trade_ledger(force=force)

    return {
        "success": True,
        "closed": closed,
        "imported": imported,
        "broker_open": len(_broker_open_security_ids(broker_positions)),
        "broker_rows": len(broker_positions),
        "trade_ledger": trade_ledger,
    }


def _reconcile_trade_ledger(force: bool = False) -> Dict[str, Any]:
    """Ingest Dhan trade book into trade_fills / trade_rounds (throttled unless force)."""
    global _TRADE_LEDGER_LAST_TS
    now = time.monotonic()
    if not force and (now - float(_TRADE_LEDGER_LAST_TS or 0)) < 120.0:
        return {"success": True, "skipped": True, "reason": "throttle"}
    if dhan_order_client is None:
        return {"success": False, "error": "Live trading not available"}
    try:
        from gann.trade_reconcile import reconcile_from_client

        out = reconcile_from_client(dhan_order_client, db_path=DB_PATH)
        if out.get("success"):
            _TRADE_LEDGER_LAST_TS = now
        return out
    except Exception as e:
        logger.debug(f"trade ledger reconcile skipped: {e}")
        return {"success": False, "error": str(e)}


def _journal_history_and_book(trade_mode: str = "live") -> Dict[str, Any]:
    """Closed local trades → trade book, W/M/Y buckets, FY month strip, analytics."""
    start_capital = float(os.environ.get("TJ_START_CAPITAL", "10000") or 10000)
    fantasy_daily_pct = float(os.environ.get("TJ_FANTASY_DAILY_PCT", "1.0") or 1.0)
    charge_pct = float(os.environ.get("TJ_CHARGE_PCT", "0.05") or 0.05)  # ~0.05% of turnover estimate
    today = _today_ist_date()
    try:
        today_dt = datetime.strptime(today, "%Y-%m-%d").date()
    except Exception:
        today_dt = datetime.now(IST).date()

    # Only CLOSED trades on/after this date feed compounding + pace (ignore old paper history).
    # Default = today so the meter starts at start_capital until the first completed trade.
    compound_from_raw = str(os.environ.get("TJ_COMPOUND_FROM", "") or "").strip()
    if compound_from_raw:
        try:
            compound_from = datetime.strptime(compound_from_raw[:10], "%Y-%m-%d").date().isoformat()
        except Exception:
            compound_from = today
    else:
        compound_from = today

    week_start = (today_dt - timedelta(days=today_dt.weekday())).isoformat()
    month_start = today_dt.replace(day=1).isoformat()
    year_start = today_dt.replace(month=1, day=1).isoformat()

    # Indian FY: Apr → Mar
    fy_start_year = today_dt.year if today_dt.month >= 4 else today_dt.year - 1
    fy_label = f"FY{str(fy_start_year)[-2:]}-{str(fy_start_year + 1)[-2:]}"

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, symbol, option_type, strike, entry_ltp, exit_ltp, entry_time, exit_time,
               lot_size, num_lots, pnl, trade_mode
        FROM option_positions
        WHERE status = 'CLOSED' AND exit_time IS NOT NULL AND trade_mode = ?
        ORDER BY exit_time DESC
        LIMIT 800
        """,
        (trade_mode,),
    )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    def _parse_dt(s: str) -> Optional[datetime]:
        raw = str(s or "").strip()
        if not raw:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw[:19] if "T" in raw or " " in raw else raw[:10], fmt)
            except Exception:
                continue
        return None

    trade_book: List[Dict[str, Any]] = []
    for r in rows:
        entry = float(r.get("entry_ltp") or 0)
        exit_px = float(r.get("exit_ltp") or 0)
        qty = int(r.get("lot_size") or 0) or max(1, int(r.get("num_lots") or 1))
        invested = round(entry * qty, 2)
        pnl = float(r.get("pnl") or 0)
        pct = round((pnl / invested) * 100.0, 2) if invested > 0 else 0.0
        et = _parse_dt(r.get("entry_time") or "")
        xt = _parse_dt(r.get("exit_time") or "")
        hold_mins = 0.0
        if et and xt and xt >= et:
            hold_mins = (xt - et).total_seconds() / 60.0
        same_day = bool(et and xt and et.date() == xt.date())
        category = "intraday" if same_day or hold_mins < 360 else "carry"
        turnover = invested + abs(exit_px * qty)
        charges = round(turnover * (charge_pct / 100.0), 2)
        trade_book.append(
            {
                "id": r.get("id"),
                "symbol": r.get("symbol") or "--",
                "option_type": r.get("option_type") or "--",
                "strike": float(r.get("strike") or 0),
                "entry_time": r.get("entry_time") or "",
                "exit_time": r.get("exit_time") or "",
                "premium_buy": round(entry, 2),
                "premium_sell": round(exit_px, 2),
                "qty": qty,
                "invested": invested,
                "pnl": round(pnl, 2),
                "return_pct": pct,
                "hold_mins": round(hold_mins, 1),
                "category": category,
                "charges": charges,
                "net_pnl": round(pnl - charges, 2),
                "exit_date": str(r.get("exit_time") or "")[:10],
            }
        )

    # Compounding / pace only from completed trades on/after TJ_COMPOUND_FROM
    compound_book = [
        t for t in trade_book
        if str(t.get("exit_date") or "") >= compound_from
    ]
    has_completed = len(compound_book) > 0

    def _stats_for(subset: List[Dict[str, Any]]) -> Dict[str, Any]:
        pnls = [float(t["pnl"]) for t in subset]
        nets = [float(t["net_pnl"]) for t in subset]
        wins = sum(1 for p in pnls if p > 0)
        losses = sum(1 for p in pnls if p <= 0)
        n = len(subset)
        gross = round(sum(pnls), 2)
        charges = round(sum(float(t.get("charges") or 0) for t in subset), 2)
        net = round(sum(nets), 2)
        hold = [float(t.get("hold_mins") or 0) for t in subset if float(t.get("hold_mins") or 0) > 0]
        avg_hold = round(sum(hold) / len(hold), 1) if hold else 0.0
        gross_wins = sum(p for p in pnls if p > 0)
        gross_losses = abs(sum(p for p in pnls if p < 0))
        pf = round(gross_wins / gross_losses, 2) if gross_losses > 0 else (999.0 if gross_wins > 0 else 0.0)
        return {
            "trades": n,
            "wins": wins,
            "losses": losses,
            "win_rate": round((wins / n) * 100.0, 1) if n else 0.0,
            "pnl": gross,
            "gross_pnl": gross,
            "net_pnl": net,
            "charges": charges,
            "avg_hold_mins": avg_hold,
            "profit_factor": pf,
            "best": round(max(pnls), 2) if pnls else 0.0,
            "worst": round(min(pnls), 2) if pnls else 0.0,
            "rows": subset[:100],
        }

    def _bucket(start_iso: str) -> Dict[str, Any]:
        subset = [t for t in trade_book if str(t.get("exit_date") or "") >= start_iso]
        base = _stats_for(subset)
        intra = _stats_for([t for t in subset if t.get("category") == "intraday"])
        carry = _stats_for([t for t in subset if t.get("category") == "carry"])
        # Cumulative series (oldest → newest)
        chron = sorted(subset, key=lambda t: str(t.get("exit_time") or ""))
        cum = 0.0
        series = []
        for t in chron:
            cum += float(t.get("net_pnl") or t.get("pnl") or 0)
            series.append({
                "t": t.get("exit_time") or t.get("exit_date"),
                "pnl": float(t.get("net_pnl") or 0),
                "cumulative": round(cum, 2),
                "win": 1 if float(t.get("pnl") or 0) > 0 else 0,
            })
        base["breakdown"] = {
            "intraday": {k: intra[k] for k in ("trades", "pnl", "gross_pnl", "net_pnl", "win_rate", "avg_hold_mins", "profit_factor")},
            "carry": {k: carry[k] for k in ("trades", "pnl", "gross_pnl", "net_pnl", "win_rate", "avg_hold_mins", "profit_factor")},
            "total": {k: base[k] for k in ("trades", "pnl", "gross_pnl", "net_pnl", "win_rate", "avg_hold_mins", "profit_factor")},
        }
        base["series"] = series
        return base

    # FY month strip (Apr → Mar)
    month_names = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar"]
    months_out: List[Dict[str, Any]] = []
    for i, name in enumerate(month_names):
        m = 4 + i
        y = fy_start_year
        if m > 12:
            m -= 12
            y += 1
        key = f"{y:04d}-{m:02d}"
        subset = [t for t in trade_book if str(t.get("exit_date") or "").startswith(key)]
        pnl = round(sum(float(t["pnl"]) for t in subset), 2)
        months_out.append({
            "key": key,
            "label": name,
            "year": y,
            "month": m,
            "trades": len(subset),
            "pnl": pnl,
            "tone": "flat" if abs(pnl) < 0.01 else ("up" if pnl > 0 else "down"),
            "selected": (y == today_dt.year and m == today_dt.month),
        })

    selected_month = next((m["key"] for m in months_out if m.get("selected")), months_out[-1]["key"] if months_out else month_start[:7])

    # Per-month full buckets for client select
    month_buckets: Dict[str, Any] = {}
    for m in months_out:
        key = m["key"]
        subset = [t for t in trade_book if str(t.get("exit_date") or "").startswith(key)]
        base = _stats_for(subset)
        intra = _stats_for([t for t in subset if t.get("category") == "intraday"])
        carry = _stats_for([t for t in subset if t.get("category") == "carry"])
        chron = sorted(subset, key=lambda t: str(t.get("exit_time") or ""))
        cum = 0.0
        series = []
        for t in chron:
            cum += float(t.get("net_pnl") or t.get("pnl") or 0)
            series.append({
                "t": t.get("exit_time") or t.get("exit_date"),
                "pnl": float(t.get("net_pnl") or 0),
                "cumulative": round(cum, 2),
                "win": 1 if float(t.get("pnl") or 0) > 0 else 0,
            })
        base["breakdown"] = {
            "intraday": {k: intra[k] for k in ("trades", "pnl", "gross_pnl", "net_pnl", "win_rate", "avg_hold_mins", "profit_factor")},
            "carry": {k: carry[k] for k in ("trades", "pnl", "gross_pnl", "net_pnl", "win_rate", "avg_hold_mins", "profit_factor")},
            "total": {k: base[k] for k in ("trades", "pnl", "gross_pnl", "net_pnl", "win_rate", "avg_hold_mins", "profit_factor")},
        }
        base["series"] = series
        base["label"] = f"{m['label']} {m['year']}"
        month_buckets[key] = base

    total_pnl = round(sum(float(t["pnl"]) for t in compound_book), 2)
    current_equity = round(start_capital + total_pnl, 2)
    actual_return_pct = round((total_pnl / start_capital) * 100.0, 2) if start_capital > 0 else 0.0
    dates = sorted({str(t.get("exit_date") or "") for t in compound_book if t.get("exit_date")})
    day_span = 1
    if len(dates) >= 2:
        try:
            d0 = datetime.strptime(dates[0], "%Y-%m-%d").date()
            d1 = datetime.strptime(dates[-1], "%Y-%m-%d").date()
            day_span = max(1, (d1 - d0).days)
        except Exception:
            day_span = max(1, len(dates))
    elif dates:
        day_span = 1
    else:
        day_span = 0
    actual_daily_pct = round(
        (((current_equity / start_capital) ** (1.0 / max(day_span, 1))) - 1.0) * 100.0, 4
    ) if has_completed and start_capital > 0 and current_equity > 0 else 0.0

    # ── Fibonacci spiral compounding (fantasy) on top of current real capital ──
    # Classic fib ratios as monthly % steps (scaled). Spiral cycles: 0.382 → φ → φ² …
    PHI = 1.618033988749895
    fib_scale = float(os.environ.get("TJ_FIB_SCALE", "0.5") or 0.5)
    fib_monthly_raw = [0.382, 0.5, 0.618, 1.0, 1.618, 2.618]
    fib_monthly_pct = [round(x * fib_scale, 4) for x in fib_monthly_raw]

    def _fib_spiral_path(start_eq: float, months: int) -> List[Dict[str, Any]]:
        eq = float(start_eq)
        out = [{"month": 0, "equity": round(eq, 2), "rate_pct": 0.0}]
        for m in range(1, months + 1):
            rate = fib_monthly_pct[(m - 1) % len(fib_monthly_pct)]
            eq *= 1.0 + rate / 100.0
            out.append({"month": m, "equity": round(eq, 2), "rate_pct": rate})
        return out

    horizon_months = 60  # 5 years
    # Fantasy from NOW (current real capital) — user request
    fantasy_forward = _fib_spiral_path(current_equity, horizon_months)
    # What spiral would have produced from start over elapsed months (pace compare)
    elapsed_months = max(0, int(round(day_span / 30.0))) if has_completed else 0
    fantasy_from_start = _fib_spiral_path(start_capital, max(elapsed_months, horizon_months, 1))
    fantasy_should_be = (
        fantasy_from_start[min(elapsed_months, len(fantasy_from_start) - 1)]["equity"]
        if has_completed else start_capital
    )

    # Real forward projection at measured daily pace (capped so short streaks don't explode the chart)
    real_forward: List[Dict[str, Any]] = [{"month": 0, "equity": round(current_equity, 2)}]
    rd = max(0.0, actual_daily_pct) / 100.0
    rd = min(rd, 0.0025)  # cap ~0.25%/day for forward visualization only
    for m in range(1, horizon_months + 1):
        # ~21 trading days/month
        eq_m = current_equity * ((1.0 + rd) ** (21 * m)) if rd > 0 else current_equity
        real_forward.append({"month": m, "equity": round(eq_m, 2)})

    year_marks = []
    for y in (1, 2, 3, 4, 5):
        mi = y * 12
        year_marks.append({
            "year": y,
            "fantasy": fantasy_forward[mi]["equity"] if mi < len(fantasy_forward) else fantasy_forward[-1]["equity"],
            "real": real_forward[mi]["equity"] if mi < len(real_forward) else real_forward[-1]["equity"],
        })

    fantasy_equity = fantasy_should_be
    fantasy_return_pct = (
        round(((fantasy_should_be / start_capital) - 1.0) * 100.0, 2)
        if has_completed and start_capital > 0 else 0.0
    )
    pace = (
        ("ahead" if current_equity >= fantasy_should_be else "behind")
        if has_completed else "waiting"
    )

    # Fib spiral average rates (cycle mean → daily / weekly / yearly equivalents)
    fib_monthly_avg = (
        round(sum(fib_monthly_pct) / len(fib_monthly_pct), 4) if fib_monthly_pct else 0.0
    )
    fib_daily_avg = round(fib_monthly_avg / 21.0, 4)
    fib_weekly_avg = round(fib_daily_avg * 5.0, 4)
    fib_yearly_avg = round(((1.0 + fib_monthly_avg / 100.0) ** 12 - 1.0) * 100.0, 2)
    spiral_return_pct = fantasy_return_pct  # % gain spiral expects on start capital so far

    # ── Traders Diary (calendar daily PnL) — full book for history view ──
    daily_map: Dict[str, float] = {}
    for t in trade_book:
        d = str(t.get("exit_date") or "")
        if not d:
            continue
        daily_map[d] = round(daily_map.get(d, 0.0) + float(t.get("pnl") or 0), 2)

    # Pace averages ONLY from completed trades in the compound window
    pace_daily_map: Dict[str, float] = {}
    for t in compound_book:
        d = str(t.get("exit_date") or "")
        if not d:
            continue
        pace_daily_map[d] = round(pace_daily_map.get(d, 0.0) + float(t.get("pnl") or 0), 2)

    # Real average % on start capital (traded-day mean) vs spiral averages
    def _mean(vals: List[float]) -> float:
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    daily_pcts = [
        round((pnl / start_capital) * 100.0, 4)
        for pnl in pace_daily_map.values()
        if start_capital > 0
    ]
    avg_daily_pct = _mean(daily_pcts) if has_completed else None

    week_pnl: Dict[str, float] = {}
    for d, pnl in pace_daily_map.items():
        try:
            dt = datetime.strptime(d, "%Y-%m-%d").date()
            iso = dt.isocalendar()
            key = f"{iso.year}-W{iso.week:02d}"
        except Exception:
            key = d[:7]
        week_pnl[key] = round(week_pnl.get(key, 0.0) + float(pnl), 2)
    weekly_pcts = [
        round((pnl / start_capital) * 100.0, 4)
        for pnl in week_pnl.values()
        if start_capital > 0
    ]
    avg_weekly_pct = _mean(weekly_pcts) if has_completed else None

    year_pnl: Dict[str, float] = {}
    for d, pnl in pace_daily_map.items():
        y = d[:4] if len(d) >= 4 else "0000"
        year_pnl[y] = round(year_pnl.get(y, 0.0) + float(pnl), 2)
    yearly_pcts = [
        round((pnl / start_capital) * 100.0, 4)
        for pnl in year_pnl.values()
        if start_capital > 0
    ]
    avg_yearly_pct = (
        round(sum(yearly_pcts) / len(yearly_pcts), 2) if (has_completed and yearly_pcts) else None
    )

    def _delta(real_v: Optional[float], spiral_v: float) -> Dict[str, Any]:
        if real_v is None or not has_completed:
            return {
                "real": None,
                "spiral": spiral_v,
                "delta": None,
                "pace": "waiting",
                "ready": False,
            }
        dlt = round(float(real_v) - spiral_v, 4)
        return {
            "real": real_v,
            "spiral": spiral_v,
            "delta": dlt,
            "pace": "ahead" if dlt >= 0 else "behind",
            "ready": True,
        }

    pace_tracker = {
        "ready": has_completed,
        "waiting_reason": None if has_completed else "No completed trade yet — pace starts after your first closed trade",
        "compound_from": compound_from,
        "completed_trades": len(compound_book),
        "capital": _delta(actual_return_pct if has_completed else None, spiral_return_pct if has_completed else 0.0),
        "daily": _delta(avg_daily_pct, fib_daily_avg),
        "weekly": _delta(avg_weekly_pct, fib_weekly_avg),
        "yearly": _delta(avg_yearly_pct, fib_yearly_avg),
        "traded_days": len(daily_pcts),
        "traded_weeks": len(weekly_pcts),
        "traded_years": len(yearly_pcts),
    }

    def _month_diary(y: int, m: int) -> Dict[str, Any]:
        import calendar as _cal
        key = f"{y:04d}-{m:02d}"
        days_in = _cal.monthrange(y, m)[1]
        first_wd = _cal.monthrange(y, m)[0]  # Mon=0
        cells = []
        # leading blanks
        for _ in range(first_wd):
            cells.append({"day": 0, "pnl": None, "tone": "empty"})
        traded = 0
        profit_days = 0
        month_pnl = 0.0
        best_day = None
        best_pnl = None
        for day in range(1, days_in + 1):
            iso = f"{y:04d}-{m:02d}-{day:02d}"
            pnl = daily_map.get(iso)
            tone = "flat"
            if pnl is None:
                tone = "none"
            else:
                traded += 1
                month_pnl += pnl
                if pnl > 0:
                    profit_days += 1
                    tone = "up"
                elif pnl < 0:
                    tone = "down"
                else:
                    tone = "flat"
                if best_pnl is None or pnl > best_pnl:
                    best_pnl = pnl
                    best_day = iso
            cells.append({"day": day, "date": iso, "pnl": pnl, "tone": tone})
        # streak within month
        win_streak = 0
        cur_streak = 0
        max_win = 0
        for day in range(1, days_in + 1):
            iso = f"{y:04d}-{m:02d}-{day:02d}"
            pnl = daily_map.get(iso)
            if pnl is None:
                continue
            if pnl > 0:
                cur_streak += 1
                max_win = max(max_win, cur_streak)
            else:
                cur_streak = 0
        # trading days in month ≈ weekdays
        trading_days = sum(1 for day in range(1, days_in + 1) if datetime(y, m, day).weekday() < 5)
        return {
            "key": key,
            "label": datetime(y, m, 1).strftime("%b %Y"),
            "year": y,
            "month": m,
            "cells": cells,
            "month_pnl": round(month_pnl, 2),
            "traded_days": traded,
            "profit_days": profit_days,
            "trading_days": trading_days,
            "best_day": best_day,
            "best_pnl": round(best_pnl, 2) if best_pnl is not None else None,
            "max_win_streak": max_win,
            "insight": (
                f"{datetime(y, m, 1).strftime('%b %Y')}: profitable days "
                f"{profit_days}/{traded} traded days"
                if traded else f"{datetime(y, m, 1).strftime('%b %Y')}: no trades yet"
            ),
        }

    # 4-month window centered on current month (prev, current, next, next+1)
    diary_months = []
    for off in (-1, 0, 1, 2):
        mm = today_dt.month + off
        yy = today_dt.year
        while mm < 1:
            mm += 12
            yy -= 1
        while mm > 12:
            mm -= 12
            yy += 1
        diary_months.append(_month_diary(yy, mm))

    # All-time best day
    all_best_day = None
    all_best_pnl = None
    for d, pnl in daily_map.items():
        if all_best_pnl is None or pnl > all_best_pnl:
            all_best_pnl = pnl
            all_best_day = d
    cur_diary = diary_months[1] if len(diary_months) > 1 else diary_months[0]

    # Global current streak (from most recent traded day backward)
    sorted_days = sorted(daily_map.keys(), reverse=True)
    current_streak = 0
    for d in sorted_days:
        if daily_map[d] > 0:
            current_streak += 1
        else:
            break

    diary = {
        "selected_month": cur_diary["key"],
        "snapshot": {
            "label": cur_diary["label"],
            "net_pnl": cur_diary["month_pnl"],
            "most_profitable_period": {
                "pnl": cur_diary["best_pnl"],
                "date": cur_diary["best_day"],
            },
            "most_profitable_all_time": {
                "pnl": round(all_best_pnl, 2) if all_best_pnl is not None else None,
                "date": all_best_day,
            },
            "trading_days": cur_diary["trading_days"],
            "traded_on": cur_diary["traded_days"],
            "in_profit_days": cur_diary["profit_days"],
            "winning_streak": cur_diary["max_win_streak"],
            "current_streak": current_streak,
        },
        "calendars": diary_months,
        "summary_rows": [
            {
                "month": dm["label"],
                "overall_pnl": dm["month_pnl"],
                "net_pnl": dm["month_pnl"],
                "total_trades": sum(1 for t in trade_book if str(t.get("exit_date") or "").startswith(dm["key"])),
                "charges": round(sum(float(t.get("charges") or 0) for t in trade_book if str(t.get("exit_date") or "").startswith(dm["key"])), 2),
                "traded_days": dm["traded_days"],
                "profit_days": dm["profit_days"],
            }
            for dm in diary_months
        ],
    }

    return {
        "trade_book": trade_book[:100],
        "history": {
            "week": _bucket(week_start),
            "month": _bucket(month_start),
            "year": _bucket(year_start),
            "analytics": {
                "fy_label": fy_label,
                "selected_month": selected_month,
                "months": months_out,
                "month_buckets": month_buckets,
            },
        },
        "diary": diary,
        "compounding": {
            "start_capital": start_capital,
            "current_equity": current_equity,
            "total_pnl": total_pnl,
            "actual_return_pct": actual_return_pct if has_completed else None,
            "actual_daily_pct": actual_daily_pct if has_completed else None,
            "avg_daily_pct": avg_daily_pct,
            "avg_weekly_pct": avg_weekly_pct,
            "avg_yearly_pct": avg_yearly_pct,
            "fantasy_method": "fibonacci_spiral",
            "phi": PHI,
            "fib_monthly_pct": fib_monthly_pct,
            "fib_scale": fib_scale,
            "fib_monthly_avg": fib_monthly_avg,
            "fib_daily_avg": fib_daily_avg,
            "fib_weekly_avg": fib_weekly_avg,
            "fib_yearly_avg": fib_yearly_avg,
            "fantasy_should_be": round(fantasy_should_be, 2),
            "fantasy_equity": round(fantasy_should_be, 2),
            "fantasy_return_pct": fantasy_return_pct,
            "fantasy_daily_pct": fib_daily_avg,
            "day_span": day_span,
            "elapsed_months": elapsed_months,
            "horizon_months": horizon_months,
            "pace": pace,
            "gap_vs_spiral": round(current_equity - fantasy_should_be, 2) if has_completed else None,
            "ready": has_completed,
            "compound_from": compound_from,
            "completed_trades": len(compound_book),
            "pace_tracker": pace_tracker,
            "projection": {
                "fantasy": fantasy_forward,
                "real": real_forward,
                "year_marks": year_marks,
            },
        },
    }


def _build_live_trader_journal(force: bool = True) -> Dict[str, Any]:
    """
    Dhan-style Trader's Diary / Journal snapshot for the Performance page.
    Source of truth = Dhan positions + trade book (+ orders), after local sync.
    """
    if dhan_order_client is None:
        return {"success": False, "error": "Live trading not available", "source": "dhan"}

    sync = _sync_live_positions_with_broker(force=force)
    pos_resp = _get_live_positions_snapshot(force=False)
    trades_resp = dhan_order_client.get_trades()
    orders_resp = dhan_order_client.get_orders()
    funds_resp = {}
    try:
        funds_resp = dhan_order_client.get_funds() or {}
    except Exception:
        funds_resp = {"success": False}

    positions = pos_resp.get("positions", []) if pos_resp.get("success") else []
    raw_trades = trades_resp.get("trades", []) if trades_resp.get("success") else []
    raw_orders = orders_resp.get("orders", []) if orders_resp.get("success") else []

    buy_value = 0.0
    sell_value = 0.0
    realized_pnl = 0.0
    unrealized_pnl = 0.0
    open_positions: List[Dict[str, Any]] = []
    closed_positions: List[Dict[str, Any]] = []

    for pos in positions:
        try:
            buy_qty = float(pos.get("buyQty", 0) or 0)
            sell_qty = float(pos.get("sellQty", 0) or 0)
            buy_avg = float(pos.get("buyAvg", 0) or pos.get("costPrice", 0) or 0)
            sell_avg = float(pos.get("sellAvg", 0) or 0)
            buy_value += buy_qty * buy_avg
            sell_value += sell_qty * sell_avg
        except Exception:
            pass

        open_qty = _live_position_open_qty(pos)
        realized_value = float(pos.get("realizedProfit", 0) or 0.0)
        realized_pnl += realized_value
        symbol = _infer_symbol_from_live_position(pos)
        option_type = _normalize_live_option_type(pos.get("drvOptionType") or "")
        try:
            strike = float(pos.get("drvStrikePrice", 0) or 0)
        except Exception:
            strike = 0.0
        trading_symbol = str(pos.get("tradingSymbol", "") or "").strip()
        sec_id = str(pos.get("securityId", "") or "").strip()

        row_base = {
            "symbol": symbol or "--",
            "trading_symbol": trading_symbol,
            "option_type": option_type or "--",
            "strike": strike,
            "security_id": sec_id,
            "product": str(pos.get("productType", "") or pos.get("product", "") or ""),
            "buy_qty": int(float(pos.get("buyQty", 0) or 0)),
            "sell_qty": int(float(pos.get("sellQty", 0) or 0)),
            "buy_avg": round(float(pos.get("buyAvg", 0) or pos.get("costPrice", 0) or 0), 2),
            "sell_avg": round(float(pos.get("sellAvg", 0) or 0), 2),
            "ltp": round(float(pos.get("ltp", 0) or pos.get("lastTradedPrice", 0) or 0), 2),
            "realized_pnl": round(realized_value, 2),
        }

        if open_qty > 0 and str(pos.get("positionType", "") or "").upper() != "CLOSED":
            u_pnl = float(pos.get("unrealizedProfit", 0) or 0.0)
            unrealized_pnl += u_pnl
            open_positions.append({
                **row_base,
                "net_qty": int(open_qty),
                "unrealized_pnl": round(u_pnl, 2),
                "status": "OPEN",
            })
        elif buy_qty > 0 or sell_qty > 0 or abs(realized_value) > 0:
            closed_positions.append({
                **row_base,
                "net_qty": 0,
                "pnl": round(realized_value, 2),
                "status": "CLOSED",
            })

    # Past trades = individual fills from Dhan trade book
    past_trades: List[Dict[str, Any]] = []
    for t in raw_trades or []:
        if not isinstance(t, dict):
            continue
        try:
            qty = int(float(t.get("tradedQuantity") or t.get("quantity") or t.get("filledQty") or 0))
        except Exception:
            qty = 0
        try:
            price = float(t.get("tradedPrice") or t.get("price") or t.get("averageTradedPrice") or 0)
        except Exception:
            price = 0.0
        side = str(t.get("transactionType") or t.get("txnType") or "").upper()
        opt = _normalize_live_option_type(t.get("drvOptionType") or "")
        try:
            strike = float(t.get("drvStrikePrice") or 0)
        except Exception:
            strike = 0.0
        past_trades.append({
            "symbol": _infer_symbol_from_live_position(t) or str(t.get("tradingSymbol", "") or "--"),
            "trading_symbol": str(t.get("tradingSymbol", "") or "").strip(),
            "side": side,
            "option_type": opt or "--",
            "strike": strike,
            "qty": qty,
            "price": round(price, 2),
            "value": round(qty * price, 2),
            "order_id": str(t.get("orderId") or t.get("order_id") or ""),
            "exchange_time": str(
                t.get("exchangeTime")
                or t.get("createTime")
                or t.get("updateTime")
                or t.get("exchangeOrderTime")
                or ""
            ),
            "security_id": str(t.get("securityId", "") or "").strip(),
            "product": str(t.get("productType", "") or ""),
        })

    # Newest first when times exist
    def _time_key(row: Dict[str, Any]) -> str:
        return str(row.get("exchange_time") or "")

    past_trades.sort(key=_time_key, reverse=True)

    orders: List[Dict[str, Any]] = []
    for o in raw_orders or []:
        if not isinstance(o, dict):
            continue
        status = str(o.get("orderStatus") or o.get("status") or "").upper()
        orders.append({
            "symbol": _infer_symbol_from_live_position(o) or str(o.get("tradingSymbol", "") or "--"),
            "side": str(o.get("transactionType") or "").upper(),
            "option_type": _normalize_live_option_type(o.get("drvOptionType") or "") or "--",
            "strike": float(o.get("drvStrikePrice") or 0),
            "qty": int(float(o.get("quantity") or 0)),
            "traded_qty": int(float(o.get("tradedQuantity") or o.get("filledQty") or 0)),
            "price": round(float(o.get("price") or 0), 2),
            "avg": round(float(o.get("averageTradedPrice") or o.get("tradedPrice") or 0), 2),
            "status": status,
            "order_id": str(o.get("orderId") or ""),
            "time": str(o.get("createTime") or o.get("updateTime") or o.get("exchangeTime") or ""),
            "message": str(o.get("omsErrorDescription") or o.get("rejectedReason") or ""),
        })
    orders.sort(key=lambda r: str(r.get("time") or ""), reverse=True)

    closed_positions.sort(key=lambda r: abs(float(r.get("pnl") or 0)), reverse=True)
    open_positions.sort(key=lambda r: abs(float(r.get("unrealized_pnl") or 0)), reverse=True)

    wins = sum(1 for r in closed_positions if float(r.get("pnl") or 0) > 0)
    losses = sum(1 for r in closed_positions if float(r.get("pnl") or 0) <= 0)
    closed_n = len(closed_positions)
    win_rate = round((wins / closed_n) * 100.0, 1) if closed_n else 0.0
    pnls = [float(r.get("pnl") or 0) for r in closed_positions]

    hist = _journal_history_and_book("live")
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    avail = float(funds_resp.get("available_balance") or 0) if isinstance(funds_resp, dict) else 0.0
    sod = float(funds_resp.get("sod_limit") or funds_resp.get("collateral") or 0) if isinstance(funds_resp, dict) else 0.0
    utilized = float(
        funds_resp.get("utilized_amount")
        or funds_resp.get("utilized_margin")
        or funds_resp.get("used_margin")
        or 0
    ) if isinstance(funds_resp, dict) else 0.0

    compounding = hist.get("compounding") or {}
    start_cap = float(compounding.get("start_capital") or 10000) or 10000.0
    today_capital_pct = round((realized_pnl / start_cap) * 100.0, 2) if start_cap > 0 else 0.0

    return {
        "success": True,
        "source": "dhan",
        "verified": True,
        "as_of": now_ist,
        "trade_date": _today_ist_date(),
        "sync": sync,
        "funds": {
            "available_balance": round(avail, 2),
            "sod_limit": round(sod, 2),
            "utilized_margin": round(utilized, 2),
            "ok": bool(funds_resp.get("success", True)) if isinstance(funds_resp, dict) else False,
        },
        "summary": {
            "realized_pnl": round(realized_pnl, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "buy_value": round(buy_value, 2),
            "sell_value": round(sell_value, 2),
            "open_count": len(open_positions),
            "closed_count": closed_n,
            "fills_count": len(past_trades),
            "orders_count": len(orders),
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "best_trade": round(max(pnls), 2) if pnls else 0.0,
            "worst_trade": round(min(pnls), 2) if pnls else 0.0,
            "today_capital_pct": today_capital_pct,
            "start_capital": start_cap,
        },
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "past_trades": past_trades[:100],
        "orders": orders[:50],
        "trade_book": hist.get("trade_book") or [],
        "history": hist.get("history") or {},
        "diary": hist.get("diary") or {},
        "compounding": compounding,
        "errors": {
            "positions": None if pos_resp.get("success") else pos_resp.get("error"),
            "trades": None if trades_resp.get("success") else trades_resp.get("error"),
            "orders": None if orders_resp.get("success") else orders_resp.get("error"),
            "funds": None if (isinstance(funds_resp, dict) and funds_resp.get("success", True)) else (funds_resp.get("error") if isinstance(funds_resp, dict) else "funds_unavailable"),
        },
    }


def _build_paper_trader_journal() -> Dict[str, Any]:
    """Paper Trader Journal — same shape as live, sourced from local option_positions @ 10k capital."""
    start_cap = float(os.environ.get("TJ_START_CAPITAL", "10000") or 10000)
    hist = _journal_history_and_book("paper")
    compounding = hist.get("compounding") or {}
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    today = _today_ist_date()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, symbol, option_type, strike, security_id, entry_ltp, current_ltp,
               exit_ltp, entry_time, exit_time, lot_size, num_lots, pnl, status, outcome,
               context_json, trading_symbol
        FROM option_positions
        WHERE trade_mode = 'paper'
        ORDER BY COALESCE(exit_time, entry_time) DESC
        LIMIT 500
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    open_positions: List[Dict[str, Any]] = []
    closed_positions: List[Dict[str, Any]] = []
    realized_pnl = 0.0          # all-time (for equity)
    realized_today = 0.0        # hero "today" card
    unrealized_pnl = 0.0
    buy_value = 0.0
    sell_value = 0.0
    buy_value_today = 0.0
    sell_value_today = 0.0
    past_trades: List[Dict[str, Any]] = []
    wins_today = 0
    losses_today = 0
    closed_today: List[Dict[str, Any]] = []

    def _is_today(exit_time: Any) -> bool:
        raw = str(exit_time or "").strip()
        return bool(raw) and raw[:10] == today

    for r in rows:
        qty = int(r.get("lot_size") or 0) or max(1, int(r.get("num_lots") or 1))
        entry = float(r.get("entry_ltp") or 0)
        status = str(r.get("status") or "").upper()
        opt = str(r.get("option_type") or "").upper()
        sym = str(r.get("symbol") or "").upper()
        try:
            strike = float(r.get("strike") or 0)
        except Exception:
            strike = 0.0
        base = {
            "id": r.get("id"),
            "symbol": sym or "--",
            "trading_symbol": str(r.get("trading_symbol") or ""),
            "option_type": opt or "--",
            "strike": strike,
            "security_id": str(r.get("security_id") or ""),
            "product": "PAPER",
            "buy_qty": qty if status == "OPEN" else qty,
            "sell_qty": 0 if status == "OPEN" else qty,
            "buy_avg": round(entry, 2),
            "sell_avg": round(float(r.get("exit_ltp") or 0), 2),
            "ltp": round(float(r.get("current_ltp") or r.get("exit_ltp") or entry), 2),
            "status": status,
        }
        if status == "OPEN":
            cur_ltp = float(r.get("current_ltp") or entry)
            u_pnl = float(r.get("pnl") if r.get("pnl") is not None else (cur_ltp - entry) * qty)
            unrealized_pnl += u_pnl
            buy_value += entry * qty
            open_positions.append({
                **base,
                "net_qty": qty,
                "unrealized_pnl": round(u_pnl, 2),
                "entry_time": r.get("entry_time"),
            })
            past_trades.append({
                "symbol": sym,
                "side": "BUY",
                "option_type": opt,
                "strike": strike,
                "qty": qty,
                "price": round(entry, 2),
                "value": round(entry * qty, 2),
                "exchange_time": r.get("entry_time") or "",
                "security_id": str(r.get("security_id") or ""),
                "product": "PAPER",
            })
        else:
            exit_px = float(r.get("exit_ltp") or entry)
            pnl = float(r.get("pnl") or (exit_px - entry) * qty)
            realized_pnl += pnl
            buy_value += entry * qty
            sell_value += exit_px * qty
            row_closed = {
                **base,
                "net_qty": 0,
                "pnl": round(pnl, 2),
                "realized_pnl": round(pnl, 2),
                "entry_time": r.get("entry_time"),
                "exit_time": r.get("exit_time"),
                "outcome": r.get("outcome") or "",
            }
            closed_positions.append(row_closed)
            if _is_today(r.get("exit_time")):
                realized_today += pnl
                buy_value_today += entry * qty
                sell_value_today += exit_px * qty
                closed_today.append(row_closed)
                if pnl > 0:
                    wins_today += 1
                else:
                    losses_today += 1
            past_trades.append({
                "symbol": sym,
                "side": "BUY",
                "option_type": opt,
                "strike": strike,
                "qty": qty,
                "price": round(entry, 2),
                "value": round(entry * qty, 2),
                "exchange_time": r.get("entry_time") or "",
                "security_id": str(r.get("security_id") or ""),
                "product": "PAPER",
            })
            past_trades.append({
                "symbol": sym,
                "side": "SELL",
                "option_type": opt,
                "strike": strike,
                "qty": qty,
                "price": round(exit_px, 2),
                "value": round(exit_px * qty, 2),
                "exchange_time": r.get("exit_time") or "",
                "security_id": str(r.get("security_id") or ""),
                "product": "PAPER",
            })

    closed_positions.sort(key=lambda r: str(r.get("exit_time") or ""), reverse=True)
    open_positions.sort(key=lambda r: abs(float(r.get("unrealized_pnl") or 0)), reverse=True)
    past_trades.sort(key=lambda r: str(r.get("exchange_time") or ""), reverse=True)

    closed_n_today = len(closed_today)
    win_rate = round((wins_today / closed_n_today) * 100.0, 1) if closed_n_today else 0.0
    pnls_today = [float(r.get("pnl") or 0) for r in closed_today]
    today_capital_pct = round((realized_today / start_cap) * 100.0, 2) if start_cap > 0 else 0.0

    open_cost = sum(
        float(p.get("buy_avg") or 0) * int(p.get("net_qty") or 0) for p in open_positions
    )
    available = round(start_cap + realized_pnl - open_cost, 2)

    return {
        "success": True,
        "source": "paper",
        "mode": "paper",
        "verified": False,
        "as_of": now_ist,
        "trade_date": today,
        "sync": {"success": True, "skipped": True, "reason": "paper_mode"},
        "funds": {
            "available_balance": available,
            "sod_limit": round(start_cap, 2),
            "utilized_margin": round(open_cost, 2),
            "ok": True,
            "virtual": True,
            "start_capital": round(start_cap, 2),
        },
        "summary": {
            "realized_pnl": round(realized_today, 2),
            "realized_pnl_all": round(realized_pnl, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "buy_value": round(buy_value_today, 2),
            "sell_value": round(sell_value_today, 2),
            "open_count": len(open_positions),
            "closed_count": closed_n_today,
            "fills_count": len(past_trades),
            "orders_count": 0,
            "wins": wins_today,
            "losses": losses_today,
            "win_rate": win_rate,
            "best_trade": round(max(pnls_today), 2) if pnls_today else 0.0,
            "worst_trade": round(min(pnls_today), 2) if pnls_today else 0.0,
            "today_capital_pct": today_capital_pct,
            "start_capital": start_cap,
        },
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "past_trades": past_trades[:100],
        "orders": [],
        "trade_book": hist.get("trade_book") or [],
        "history": hist.get("history") or {},
        "diary": hist.get("diary") or {},
        "compounding": compounding,
        "errors": {},
    }


# ── Expiry Day Detection ──
def _detect_expiry_day(symbol: str = "NIFTY") -> Dict:
    """
    Detect if today is an expiry day for the given symbol.
    Uses the actual Dhan expiry date (from cache/API) — not hardcoded weekdays.
    This handles holiday-shifted expiries correctly.
    """
    ist = IST
    today = datetime.now(ist).date()
    sym = symbol.upper()

    result = {
        "is_expiry_day": False,
        "expiry_type": "weekly",
        "sl_multiplier": 1.0,
        "lot_multiplier": 1.0,
        "message": "",
        "symbol": sym,
    }

    try:
        nearest_expiry_str = _get_nearest_expiry(symbol)
        nearest_expiry = datetime.strptime(nearest_expiry_str, "%Y-%m-%d").date()
        if today == nearest_expiry:
            result["is_expiry_day"] = True
            result["sl_multiplier"] = 1.5
            result["lot_multiplier"] = 0.5
            result["message"] = f"⚠️ {sym} EXPIRY DAY ({nearest_expiry.strftime('%d %b')}) — SL widened 1.5x, Lots halved"
    except Exception as e:
        logger.debug(f"Expiry detection error: {e}")

    return result


# ── Time-based exit + Auto Trail settings ──
_TIME_EXIT_MINUTES: int = 0       # Disabled by default; opt-in flat-trade time exit
_TIME_EXIT_DEAD_ZONE: float = 5.0  # ± ₹5 per lot = "flat" P&L


def _init_gann_premium_history_table():
    with get_db(commit=True) as conn:
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE IF NOT EXISTS gann_premium_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            snapshot_epoch INTEGER NOT NULL,
            snapshot_time TEXT NOT NULL,
            atm_strike REAL NOT NULL,
            ce_ltp REAL NOT NULL,
            pe_ltp REAL NOT NULL,
            avg_premium REAL,
            upper_breakeven REAL,
            lower_breakeven REAL
        )
        """)
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_gann_premium_history_symbol_epoch ON gann_premium_history(symbol, snapshot_epoch)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_gann_premium_history_symbol_date_epoch ON gann_premium_history(symbol, trade_date, snapshot_epoch)"
        )


def _get_gann_premium_snapshot(symbol: str) -> Optional[Dict[str, Any]]:
    sym = symbol.upper()
    be_data = _GANN_BREAKEVEN.get(sym)
    if not be_data:
        return None

    atm = be_data.get("atm_strike")
    if atm is None:
        return None

    ce_sec_id = None
    pe_sec_id = None
    ce_ltp = None
    pe_ltp = None

    for sec_id, meta in _oc_sec_id_meta.items():
        if meta.get("symbol") != sym:
            continue
        try:
            if abs(float(meta.get("strike", 0)) - float(atm)) > 0.001:
                continue
        except Exception:
            continue

        if meta.get("type") == "CE":
            ce_sec_id = sec_id
            ce_ltp = OPTION_LTP_CACHE.get(sec_id)
        elif meta.get("type") == "PE":
            pe_sec_id = sec_id
            pe_ltp = OPTION_LTP_CACHE.get(sec_id)

    return {
        "symbol": sym,
        "date": be_data.get("date"),
        "atm_strike": atm,
        "ce_sec_id": ce_sec_id,
        "pe_sec_id": pe_sec_id,
        "ce_ltp": ce_ltp,
        "pe_ltp": pe_ltp,
        "avg_premium": be_data.get("avg_premium"),
        "upper_breakeven": be_data.get("upper_breakeven"),
        "lower_breakeven": be_data.get("lower_breakeven"),
        "straddle_cost": be_data.get("straddle_cost"),
    }


def _get_gann_premium_history(symbol: str, trade_date: Optional[str] = None, limit: int = 240):
    sym = symbol.upper()
    history_date = trade_date or datetime.now(IST).strftime("%Y-%m-%d")

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT snapshot_epoch, ce_ltp, pe_ltp
            FROM (
                SELECT snapshot_epoch, ce_ltp, pe_ltp
                FROM gann_premium_history
                WHERE symbol = ? AND trade_date = ?
                ORDER BY snapshot_epoch DESC
                LIMIT ?
            ) recent
            ORDER BY snapshot_epoch ASC
            """,
            (sym, history_date, limit),
        )
        rows = cur.fetchall()

    return [
        {"time": int(row["snapshot_epoch"]), "ce": float(row["ce_ltp"]), "pe": float(row["pe_ltp"])}
        for row in rows
    ]


def _dhan_mark_from_position(pos: Dict[str, Any], entry: float, open_qty: int, u_pnl: float) -> float:
    """Dhan often omits ltp on positions — derive mark from unrealized when needed."""
    mark = float(pos.get("ltp", 0) or pos.get("lastTradedPrice", 0) or 0)
    if mark > 0:
        return round(mark, 2)
    if entry > 0 and open_qty > 0:
        return round(entry + (u_pnl / open_qty), 2)
    return round(entry, 2) if entry > 0 else 0.0


def _dhan_open_position_for_symbol(symbol: str, *, force: bool = False) -> Optional[Dict[str, Any]]:
    """Live open position for symbol — Dhan positions API only (no local invent)."""
    sym = str(symbol or "").upper()
    if not sym or dhan_order_client is None:
        return None
    try:
        snap = _get_live_broker_pnl_snapshot(force=force)
        if not snap.get("success"):
            return None
        matches = []
        for pos in snap.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            open_qty = _live_position_open_qty(pos)
            if open_qty <= 0 or str(pos.get("positionType", "") or "").upper() == "CLOSED":
                continue
            pos_sym = _infer_symbol_from_live_position(pos)
            if pos_sym != sym:
                continue
            entry = float(pos.get("buyAvg", 0) or pos.get("costPrice", 0) or 0)
            u_pnl = float(pos.get("unrealizedProfit", 0) or 0)
            r_pnl = float(pos.get("realizedProfit", 0) or 0)
            mark = _dhan_mark_from_position(pos, entry, open_qty, u_pnl)
            lot_unit = max(1, _default_symbol_lot_size(sym))
            matches.append({
                "symbol": sym,
                "option_type": _normalize_live_option_type(pos.get("drvOptionType")),
                "strike": float(pos.get("drvStrikePrice", 0) or 0),
                "security_id": str(pos.get("securityId", "") or "").strip(),
                "entry_ltp": round(entry, 2),
                "current_ltp": mark,
                "pnl": round(u_pnl, 2),
                "realized_pnl": round(r_pnl, 2),
                "qty": int(open_qty),
                "lot_size": int(open_qty),
                "num_lots": max(1, int(round(open_qty / lot_unit))),
                "buy_qty": int(float(pos.get("buyQty", 0) or 0)),
                "sell_qty": int(float(pos.get("sellQty", 0) or 0)),
                "buy_avg": round(entry, 2),
                "sell_avg": round(float(pos.get("sellAvg", 0) or 0), 2),
                "product": str(pos.get("productType", "") or "").strip(),
                "position_type": str(pos.get("positionType", "") or "").strip(),
                "exchange_segment": str(pos.get("exchangeSegment", "") or "").strip(),
                "trade_mode": "live",
                "pnl_source": "dhan",
                "source": "dhan",
                "trading_symbol": str(pos.get("tradingSymbol", "") or "").strip(),
                # Merge app-managed SL/target when we have a local risk row
                "sl": None,
                "target": None,
            })
            # Attach local risk if this security is already tracked
            try:
                with get_db() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        """
                        SELECT id FROM option_positions
                        WHERE status='OPEN' AND trade_mode='live'
                          AND UPPER(symbol)=? AND CAST(security_id AS TEXT)=?
                        ORDER BY id DESC LIMIT 1
                        """,
                        (sym, str(pos.get("securityId", "") or "").strip()),
                    )
                    row = cur.fetchone()
                    if row:
                        lid = int(row["id"])
                        matches[-1]["id"] = lid
                        risk = _POSITION_RISK.get(lid) or {}
                        sl_v = float(risk.get("sl") or 0)
                        tg_v = float(risk.get("target") or 0)
                        if sl_v > 0:
                            matches[-1]["sl"] = round(sl_v, 2)
                        if tg_v > 0:
                            matches[-1]["target"] = round(tg_v, 2)
            except Exception:
                pass
        if not matches:
            return None
        matches.sort(key=lambda r: abs(float(r.get("pnl") or 0)), reverse=True)
        return matches[0]
    except Exception as e:
        logger.debug(f"Dhan open-position for strip skipped: {e}")
        return None


def _dhan_open_rows_for_symbol(symbol: str, *, force: bool = True) -> List[Dict[str, Any]]:
    """All open Dhan legs for symbol — used by active-positions panel."""
    sym = str(symbol or "").upper()
    if not sym or dhan_order_client is None:
        return []
    snap = _get_live_positions_snapshot(force=force)
    if not snap.get("success"):
        return []
    # Map security_id → local id for exit buttons only
    local_ids: Dict[str, int] = {}
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, security_id FROM option_positions
                WHERE status = 'OPEN' AND trade_mode = 'live' AND UPPER(symbol) = ?
                """,
                (sym,),
            )
            for row in cur.fetchall():
                sid = str(row["security_id"] or "").strip()
                if sid:
                    local_ids[sid] = int(row["id"])
    except Exception:
        pass

    rows: List[Dict[str, Any]] = []
    for pos in snap.get("positions") or []:
        if not isinstance(pos, dict):
            continue
        open_qty = _live_position_open_qty(pos)
        if open_qty <= 0 or str(pos.get("positionType", "") or "").upper() == "CLOSED":
            continue
        if _infer_symbol_from_live_position(pos) != sym:
            continue
        entry = float(pos.get("buyAvg", 0) or pos.get("costPrice", 0) or 0)
        u_pnl = float(pos.get("unrealizedProfit", 0) or 0)
        mark = _dhan_mark_from_position(pos, entry, open_qty, u_pnl)
        sec_id = str(pos.get("securityId", "") or "").strip()
        lot_unit = max(1, _default_symbol_lot_size(sym))
        local_id = local_ids.get(sec_id)
        sl_v = tg_v = None
        if local_id is not None:
            risk = _POSITION_RISK.get(int(local_id)) or {}
            if float(risk.get("sl") or 0) > 0:
                sl_v = round(float(risk["sl"]), 2)
            if float(risk.get("target") or 0) > 0:
                tg_v = round(float(risk["target"]), 2)
        rows.append({
            "id": local_id if local_id is not None else f"dhan-{sec_id or len(rows)}",
            "local_id": local_id,
            "symbol": sym,
            "option_type": _normalize_live_option_type(pos.get("drvOptionType")),
            "strike": float(pos.get("drvStrikePrice", 0) or 0),
            "security_id": sec_id,
            "entry_ltp": round(entry, 2),
            "current_ltp": mark,
            "pnl": round(u_pnl, 2),
            "realized_pnl": round(float(pos.get("realizedProfit", 0) or 0), 2),
            "status": "OPEN",
            "lot_size": int(open_qty),
            "num_lots": max(1, int(round(open_qty / lot_unit))),
            "qty": int(open_qty),
            "trade_mode": "live",
            "pnl_source": "dhan",
            "source": "dhan",
            "trading_symbol": str(pos.get("tradingSymbol", "") or "").strip(),
            "product": str(pos.get("productType", "") or "").strip(),
            "buy_qty": int(float(pos.get("buyQty", 0) or 0)),
            "sell_qty": int(float(pos.get("sellQty", 0) or 0)),
            "entry_time": None,
            "sl": sl_v,
            "target": tg_v,
        })
    rows.sort(key=lambda r: abs(float(r.get("pnl") or 0)), reverse=True)
    return rows


def _get_open_intelligence_position(
    symbol: str, mode: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Open position for strip/intelligence.

    LIVE: Dhan only (buyAvg / ltp-or-derived / unrealizedProfit / netQty).
    PAPER: local journal row.
    """
    trade_mode = _requested_trade_mode(mode)

    if trade_mode == "live":
        broker = _dhan_open_position_for_symbol(symbol, force=False)
        if not broker:
            return None
        # Attach local id only (for exit wiring) — never overlay fake SL/target/entry/pnl
        try:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute(
                    """
                    SELECT id, entry_time FROM option_positions
                    WHERE status = 'OPEN' AND trade_mode = 'live' AND UPPER(symbol) = ?
                      AND (
                        CAST(security_id AS TEXT) = ?
                        OR (ABS(strike - ?) < 0.1 AND UPPER(option_type) = ?)
                      )
                    ORDER BY id DESC LIMIT 1
                    """,
                    (
                        str(symbol or "").upper(),
                        str(broker.get("security_id") or ""),
                        float(broker.get("strike") or 0),
                        str(broker.get("option_type") or "").upper(),
                    ),
                )
                row = cur.fetchone()
                if row:
                    broker["id"] = row["id"]
                    broker["entry_time"] = row["entry_time"]
        except Exception as e:
            logger.debug(f"local id overlay skipped: {e}")
        return broker

    try:
        with get_db() as conn:
            cur = conn.cursor()
            _ensure_option_positions_schema(cur)
            try:
                if _consolidate_mode_open_nets(cur, symbol=symbol, trade_mode=trade_mode):
                    conn.commit()
                    _save_position_risk_state()
            except Exception:
                pass
            cur.execute(
                """
                SELECT id, symbol, option_type, strike, security_id, entry_ltp,
                       current_ltp, entry_time, trade_mode, lot_size, num_lots, pnl
                FROM option_positions
                WHERE status = 'OPEN' AND UPPER(symbol) = ? AND trade_mode = ?
                ORDER BY id DESC LIMIT 1
                """,
                (str(symbol or "").upper(), trade_mode),
            )
            row = cur.fetchone()
            if not row:
                return None
            local = dict(row)
            qty = int(local.get("lot_size") or 0)
            entry = float(local.get("entry_ltp") or 0)
            mark = float(local.get("current_ltp") or entry)
            local["qty"] = qty
            local["avg"] = round(entry, 2)
            local["entry_ltp"] = round(entry, 2)
            local["current_ltp"] = round(mark, 2)
            local["pnl"] = round((mark - entry) * qty, 2) if entry > 0 and qty > 0 else 0.0
            local["pnl_source"] = "local"
            local["source"] = "local"
            local["trade_mode"] = trade_mode
            pid = local.get("id")
            risk = _POSITION_RISK.get(int(pid)) if pid is not None else None
            if isinstance(risk, dict):
                if risk.get("sl") is not None:
                    local["sl"] = risk.get("sl")
                if risk.get("target") is not None:
                    local["target"] = risk.get("target")
            return local
    except Exception as e:
        logger.debug(f"intelligence open-position lookup skipped: {e}")
        return None


def _cleanup_stale_paper_positions() -> int:
    """Close orphaned paper OPEN rows from prior sessions (prevents ghost HOLD in LIVE mode)."""
    ist = IST
    today = datetime.now(ist).strftime("%Y-%m-%d")
    now_ist = datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S")
    closed = 0
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, entry_ltp, current_ltp, lot_size, num_lots, symbol, option_type, strike
                FROM option_positions
                WHERE status = 'OPEN' AND trade_mode = 'paper'
                  AND date(entry_time) < date(?)
                ORDER BY id ASC
                """,
                (today,),
            )
            rows = [dict(r) for r in cur.fetchall()]
            for row in rows:
                entry = float(row.get("entry_ltp") or 0)
                exit_ltp = float(row.get("current_ltp") or entry or 0)
                lot_size = int(row.get("lot_size") or 1)
                # lot_size is already total quantity — do not multiply by num_lots
                qty = lot_size
                pnl = round((exit_ltp - entry) * qty, 2) if entry > 0 else 0.0
                cur.execute(
                    """
                    UPDATE option_positions
                    SET status = 'CLOSED', outcome = 'STALE_CLEANUP',
                        exit_ltp = ?, exit_time = ?, pnl = ?
                    WHERE id = ? AND status = 'OPEN'
                    """,
                    (exit_ltp, now_ist, pnl, row["id"]),
                )
                if cur.rowcount:
                    closed += 1
                    _POSITION_RISK.pop(int(row["id"]), None)
            conn.commit()
        if closed:
            _save_position_risk_state()
            logger.info(f"Closed {closed} stale paper position(s) (STALE_CLEANUP)")
    except Exception as e:
        logger.warning(f"Stale paper position cleanup skipped: {e}")
    return closed


def _get_gann_ml_vote(symbol: str, candles: list, oc_data: Optional[dict] = None) -> Dict[str, Any]:
    """Best-effort ML timing vote; never blocks the deterministic rule engine."""
    try:
        import warnings

        df = pd.DataFrame(candles or [])
        if df.empty or len(df) < 220:
            return {"available": False, "reason": "Not enough candles for ML vote"}
        if "time" in df.columns:
            df["timestamp"] = pd.to_datetime(df["time"], unit="s")
            df = df.set_index("timestamp")
        # The existing feature builder inserts many columns and emits dozens of
        # pandas fragmentation warnings.  They are performance advice, not a
        # prediction failure, and would otherwise flood the dashboard log.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", pd.errors.PerformanceWarning)
            result = levels_generator.predictor.predict_direction(df, live_oc_data=oc_data or {})
        return {
            "available": True,
            "direction": str(result.get("direction") or "NEUTRAL").upper(),
            "confidence": round(float(result.get("confidence") or 0.0), 2),
            "reason": result.get("reason") or result.get("signal_reason") or "",
            "symbol": str(symbol or "").upper(),
        }
    except Exception as e:
        logger.debug(f"ML soft vote unavailable: {e}")
        return {"available": False, "reason": str(e)}


_init_gann_premium_history_table()


@app.on_event("startup")
async def startup_event():
    global _event_loop
    _event_loop = asyncio.get_event_loop()
    _load_kill_switch_state()  # Restore kill switch state from previous session
    _load_trading_mode_state()  # Keep LIVE/PAPER across restarts
    _load_position_risk_state()  # Keep SL/target for open positions
    _cleanup_stale_paper_positions()
    asyncio.create_task(asyncio.to_thread(_load_lot_sizes))
    asyncio.create_task(_start_dhan_stream())
    asyncio.create_task(_option_subscription_worker())
    asyncio.create_task(_position_ltp_sync_worker())
    asyncio.create_task(_auto_subscribe_open_positions())
    asyncio.create_task(_auto_sl_target_worker())
    asyncio.create_task(_broker_reconcile_worker())
    asyncio.create_task(_model_retrain_scheduler())
    asyncio.create_task(_oi_snapshot_collector())
    asyncio.create_task(_news_refresh_worker())
    asyncio.create_task(_gann_seed_worker())
    asyncio.create_task(_gann_premium_snapshot_worker())
    asyncio.create_task(_gann_trade_alert_worker())
    asyncio.create_task(_cockpit_telegram_worker())
    # Register Gann router state providers
    _gann_register_state(
        get_gann_seeds=lambda: _GANN_SEEDS,
        get_gann_breakeven=lambda: _GANN_BREAKEVEN,
        get_option_ltp_cache=lambda: OPTION_LTP_CACHE,
        get_option_tick_ts=lambda: OPTION_TICK_TS,
        get_index_quote_fn=_index_quote,
        get_oc_sec_id_meta=lambda: _oc_sec_id_meta,
        get_premium_snapshot_fn=_get_gann_premium_snapshot,
        get_premium_history_fn=_get_gann_premium_history,
        get_open_position_fn=_get_open_intelligence_position,
        get_ml_vote_fn=_get_gann_ml_vote,
        get_risk_guard_fn=_kill_switch_payload,
        fetch_candles_fn=_fetch_candles,
        fetch_first_session_close_fn=_fetch_first_session_close,
        dhan_client_ref=dhan_client,
        oc_underlying=_OC_UNDERLYING,
        get_nearest_expiry_fn=_get_nearest_expiry,
        get_today_str_fn=lambda: datetime.now(IST).strftime("%Y-%m-%d"),
        get_order_book_fn=lambda: ob_feature_extractor,
        get_futures_context_fn=_futures_context,
        auto_cockpit_buy_fn=_auto_cockpit_buy,
    )


@app.get("/")
def index():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/health")
def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


# ══════════════════════════════════════════════════════════════════
# NEWS AGENT API
# ══════════════════════════════════════════════════════════════════

@app.get("/api/news")
def get_news(force: bool = Query(False)):
    """Get latest market news with sentiment analysis."""
    try:
        agent = get_news_agent()
        return agent.get_news(force_refresh=force)
    except Exception as e:
        logger.error(f"News API error: {e}")
        return {"news": [], "mood": {"score": 0, "label": "NEUTRAL"}, "error": str(e)}


# ══════════════════════════════════════════════════════════════════
# GANN SEED + BREAKEVEN WORKERS
# ══════════════════════════════════════════════════════════════════

async def _gann_seed_worker():
    """
    Capture first 5-min candle close after 9:20 IST as today's Gann seed.
    Also captures ATM CE+PE premiums for breakeven calculation.
    Runs once per day at 9:20 IST, then sleeps until next trading day.
    """
    global _GANN_SEEDS, _GANN_BREAKEVEN
    from gann import calculator as _gcalc, breakeven as _gbe

    await asyncio.sleep(1)

    while True:
        try:
            ist = IST
            now = datetime.now(ist)
            market_open = now.replace(hour=9, minute=20, second=5, microsecond=0)

            # Wait until 9:20 IST
            if now < market_open:
                wait_sec = (market_open - now).total_seconds()
                await asyncio.sleep(max(0, wait_sec))

            # Skip weekends
            now = datetime.now(ist)
            if now.weekday() >= 5:
                await asyncio.sleep(3600)
                continue

            date_str = now.strftime("%Y-%m-%d")

            for sym in ["NIFTY", "SENSEX", "BANKNIFTY"]:
                # Skip if already captured today
                existing = _GANN_SEEDS.get(sym)
                if existing and existing.get("date") == date_str:
                    continue

                try:
                    seed_price = await asyncio.to_thread(_fetch_first_session_close, sym, 5)
                    if not seed_price:
                        continue
                    _GANN_SEEDS[sym] = {"price": seed_price, "date": date_str}
                    logger.info(f"[Gann] Seed captured: {sym} = {seed_price} on {date_str}")

                    # Capture ATM CE+PE premiums for breakeven
                    try:
                        expiry = await asyncio.to_thread(_get_nearest_expiry, sym)
                        oc_cfg = _OC_UNDERLYING.get(sym)
                        if oc_cfg and expiry:
                            raw_oc = await asyncio.to_thread(
                                dhan_client.get_option_chain,
                                underlying_scrip=oc_cfg["scrip"],
                                underlying_seg=oc_cfg["seg"],
                                expiry=expiry,
                            )
                            oc = raw_oc.get("data", {}).get("oc", {})
                            strike_round = float(oc_cfg["strike_round"])
                            atm = round(float(seed_price) / strike_round) * strike_round
                            atm_data = None
                            for fmt in [f"{atm:.6f}", str(int(atm)), str(atm)]:
                                if fmt in oc:
                                    atm_data = oc[fmt]
                                    break
                            if atm_data:
                                ce_sec_id = str(atm_data.get("ce", {}).get("security_id") or "0")
                                pe_sec_id = str(atm_data.get("pe", {}).get("security_id") or "0")
                                exchange_segment = "BSE_FNO" if sym == "SENSEX" else "NSE_FNO"

                                def _first_option_close(security_id: str) -> float:
                                    if not security_id or security_id == "0":
                                        return 0.0
                                    df = dhan_client.get_historical_candles(
                                        security_id=security_id,
                                        exchange_segment=exchange_segment,
                                        instrument="OPTIDX",
                                        interval=5,
                                        days=2,
                                    )
                                    if df is None or df.empty:
                                        return 0.0
                                    session_df = df[df.index.date == now.date()] if hasattr(df.index, "date") else df
                                    if not session_df.empty:
                                        df = session_df
                                    first_close = float(df.iloc[0]["close"])
                                    return first_close if first_close > 0 else 0.0

                                ce_ltp = await asyncio.to_thread(_first_option_close, ce_sec_id)
                                pe_ltp = await asyncio.to_thread(_first_option_close, pe_sec_id)
                                if ce_ltp > 0 and pe_ltp > 0:
                                    be = _gbe.compute(
                                        symbol=sym,
                                        seed_price=float(seed_price),
                                        ce_ltp=ce_ltp,
                                        pe_ltp=pe_ltp,
                                        date=date_str,
                                        captured_at=now.strftime("%H:%M"),
                                    )
                                    _GANN_BREAKEVEN[sym] = {
                                        "symbol": be.symbol,
                                        "atm_strike": be.atm_strike,
                                        "ce_ltp": be.ce_ltp,
                                        "pe_ltp": be.pe_ltp,
                                        "avg_premium": be.avg_premium,
                                        "straddle_cost": be.straddle_cost,
                                        "upper_breakeven": be.upper_breakeven,
                                        "lower_breakeven": be.lower_breakeven,
                                        "date": be.date,
                                        "captured_at": be.captured_at,
                                    }

                                    gann_sec_ids = {sid for sid in [ce_sec_id, pe_sec_id] if sid and sid != "0"}
                                    if gann_sec_ids:
                                        _GANN_PREMIUM_SEC_IDS[sym] = gann_sec_ids
                                        new_instruments = []
                                        exc_seg_str = "NSE_FNO" if sym in ("NIFTY", "BANKNIFTY") else "BSE_FNO"
                                        for sec_id, opt_type, ltp in [
                                            (ce_sec_id, "CE", ce_ltp),
                                            (pe_sec_id, "PE", pe_ltp),
                                        ]:
                                            if not sec_id or sec_id == "0":
                                                continue
                                            _oc_sec_id_meta[sec_id] = {"strike": atm, "type": opt_type, "symbol": sym}
                                            OPTION_LTP_CACHE.setdefault(sec_id, float(ltp))
                                            if sec_id not in _oc_subscribed_ids:
                                                _oc_subscribed_ids.add(sec_id)
                                                new_instruments.append({"exchange_segment": exc_seg_str, "security_id": sec_id})

                                        if new_instruments and _dhan_ws and _dhan_ws.is_connected:
                                            try:
                                                await _dhan_ws.subscribe_batch_ticker(new_instruments)
                                            except Exception as ws_err:
                                                logger.debug(f"[Gann] Premium WS subscribe error for {sym}: {ws_err}")

                                    logger.info(f"[Gann] Breakeven captured: {sym} ATM={atm} CE={ce_ltp} PE={pe_ltp}")
                    except Exception as be_err:
                        logger.debug(f"[Gann] Breakeven capture error for {sym}: {be_err}")

                except Exception as sym_err:
                    logger.debug(f"[Gann] Seed capture error for {sym}: {sym_err}")

        except Exception as e:
            logger.debug(f"[Gann Seed Worker] Error: {e}")

        # Sleep until next 9:20 IST (next trading day)
        await asyncio.sleep(3600)  # re-check every hour


async def _gann_premium_snapshot_worker():
    """Persist live ATM CE/PE premiums so the Gann premium chart survives page refreshes."""
    await asyncio.sleep(5)
    last_cleanup_day = None

    while True:
        try:
            now_ist = datetime.now(IST)
            today_str = now_ist.strftime("%Y-%m-%d")

            if last_cleanup_day != today_str:
                cutoff_epoch = int((now_ist - timedelta(days=7)).timestamp())
                with get_db(commit=True) as conn:
                    conn.execute("DELETE FROM gann_premium_history WHERE snapshot_epoch < ?", (cutoff_epoch,))
                last_cleanup_day = today_str

            rows_to_store = []
            for sym in list(_GANN_BREAKEVEN.keys()):
                snapshot = _get_gann_premium_snapshot(sym)
                if not snapshot:
                    continue

                ce_ltp = snapshot.get("ce_ltp")
                pe_ltp = snapshot.get("pe_ltp")
                if not ce_ltp or not pe_ltp:
                    continue

                rows_to_store.append((
                    snapshot["symbol"],
                    str(snapshot.get("date") or today_str),
                    int(now_ist.timestamp()),
                    now_ist.strftime("%Y-%m-%d %H:%M:%S"),
                    float(snapshot["atm_strike"]),
                    float(ce_ltp),
                    float(pe_ltp),
                    snapshot.get("avg_premium"),
                    snapshot.get("upper_breakeven"),
                    snapshot.get("lower_breakeven"),
                ))

            if rows_to_store:
                with get_db(commit=True) as conn:
                    cur = conn.cursor()
                    cur.executemany(
                        """
                        INSERT OR REPLACE INTO gann_premium_history (
                            symbol, trade_date, snapshot_epoch, snapshot_time,
                            atm_strike, ce_ltp, pe_ltp, avg_premium,
                            upper_breakeven, lower_breakeven
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_store,
                    )
        except Exception as e:
            logger.debug(f"[Gann Premium Worker] Error: {e}")

        await asyncio.sleep(3)


async def _news_refresh_worker():
    """Background task: refresh news every 10 minutes (UI only — no Telegram)."""
    global _NEWS_ALERTED_URLS
    await asyncio.sleep(15)  # Let other services start first
    agent = get_news_agent()
    logger.info("[News Worker] Started — refreshing every 10 minutes (Telegram news alerts off)")
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, agent._refresh)
            # News stays on the dashboard; Telegram digest intentionally disabled.
            _NEWS_ALERTED_URLS.clear()
        except Exception as e:
            logger.debug(f"News refresh error: {e}")
        await asyncio.sleep(600)  # 10 minutes


# ══════════════════════════════════════════════════════════════════
# RISK MANAGEMENT APIs
# ══════════════════════════════════════════════════════════════════

class SetRiskReq(BaseModel):
    position_id: int
    sl: Optional[float] = None
    target: Optional[float] = None
    auto_target_exit: Optional[bool] = None


class SetDailyLimitReq(BaseModel):
    limit: float


@app.post("/api/set-position-risk")
def set_position_risk(req: SetRiskReq):
    """Set SL and/or Target for a position for auto-exit monitoring."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, entry_ltp, security_id, current_ltp FROM option_positions WHERE id = ? AND status = 'OPEN'",
        (req.position_id,),
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Position not found or closed")

    entry = float(row["entry_ltp"] or 0.0)
    sec_id = str(row["security_id"] or "")
    live_ltp, tick_age = _option_quote(sec_id) if sec_id else (None, None)
    fresh_ltp = live_ltp if _is_fresh_quote(tick_age, 30.0) else None
    try:
        db_ltp = float(row["current_ltp"] or 0.0)
    except (TypeError, ValueError):
        db_ltp = 0.0
    reference_ltp = fresh_ltp or (db_ltp if db_ltp > 0 else None)

    existing = dict(_POSITION_RISK.get(req.position_id, {}) or {})
    existing.pop("trailing_sl", None)  # canonical stop lives in "sl" only

    if req.sl is not None:
        sl_val = round(float(req.sl), 2)
        if sl_val <= 0:
            raise HTTPException(status_code=400, detail="SL must be a positive premium")
        # The stop is one line that may be dragged above entry to lock profit; the
        # only hard rule is that it must stay below the current premium, otherwise
        # it is already hit and would exit the position instantly.
        if reference_ltp is None:
            if entry > 0 and sl_val >= entry:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"No live premium for this contract yet, so a profit lock at {sl_val} "
                        f"cannot be validated. Wait for a live price or keep SL below entry ({entry})."
                    ),
                )
        elif sl_val >= float(reference_ltp):
            raise HTTPException(
                status_code=400,
                detail=f"SL ({sl_val}) must be below the current premium ({round(float(reference_ltp), 2)})",
            )

        existing["sl"] = sl_val
        existing["sl_manual"] = True
        existing["sl_source"] = "manual"
        existing["sl_updated_at"] = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
        # Restart the trail from here so the worker cannot immediately overwrite a
        # manual level using an older peak, and so the first auto step is gentle.
        existing["trail_high"] = float(reference_ltp) if reference_ltp else entry
        existing["pending_high"] = 0.0
        existing["high_streak"] = 0
        existing["first_step_done"] = False
        existing["trail_armed"] = sl_val >= entry > 0

    if req.target is not None:
        tgt = float(req.target)
        if entry > 0 and tgt <= entry:
            raise HTTPException(
                status_code=400,
                detail=f"Target ({tgt}) must be above entry ({entry})",
            )
        existing["target"] = tgt
        # First Target → market exit by default (opt out only with explicit false)
        if req.auto_target_exit is None:
            existing["auto_target_exit"] = True
        else:
            existing["auto_target_exit"] = bool(req.auto_target_exit)
    elif req.auto_target_exit is not None:
        existing["auto_target_exit"] = bool(req.auto_target_exit)

    if "trail_high" not in existing:
        existing["trail_high"] = entry
    # If target already on risk and flag never set, arm auto exit
    try:
        if float(existing.get("target") or 0) > 0 and "auto_target_exit" not in existing:
            existing["auto_target_exit"] = True
    except (TypeError, ValueError):
        pass
    _POSITION_RISK[req.position_id] = existing
    _save_position_risk_state()

    logger.info(
        f"Risk set: ID:{req.position_id} | SL:{existing.get('sl')} "
        f"({existing.get('sl_source')}) | Target:{existing.get('target')} | "
        f"auto_target_exit:{existing.get('auto_target_exit')} | "
        f"entry:{entry} | ref LTP:{reference_ltp}"
    )
    return {"position_id": req.position_id, "risk": existing}


@app.post("/api/remove-position-risk")
def remove_position_risk(req: SetRiskReq):
    """Remove SL/Target monitoring for a position."""
    removed = _POSITION_RISK.pop(req.position_id, None)
    if removed is not None:
        _save_position_risk_state()
    return {"position_id": req.position_id, "removed": removed is not None}


@app.get("/api/risk-status")
def risk_status():
    """Return current risk management state."""
    _refresh_kill_switch_state_for_today()
    payload = _kill_switch_payload()

    # Feed health per managed position — the stop can only work while ticks flow.
    feed: Dict[str, Any] = {}
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT id, security_id FROM option_positions WHERE status = 'OPEN' AND security_id > 0")
        for r in cur.fetchall():
            pos_id = int(r["id"])
            if pos_id not in _POSITION_RISK:
                continue
            sec_id = str(r["security_id"])
            ltp, age = _option_quote(sec_id)
            feed[str(pos_id)] = {
                "security_id": sec_id,
                "ltp": ltp,
                "tick_age_seconds": None if age is None else round(age, 2),
                "subscribed": sec_id in _oc_subscribed_ids,
                "fresh": _is_fresh_quote(age),
                "exit_in_flight": _exit_in_flight(pos_id),
            }
        conn.close()
    except Exception as e:
        logger.debug(f"risk-status feed snapshot skipped: {e}")

    payload.update({
        "trailing_sl_pct": _TRAILING_SL_PCT,
        "trail_arm_pct": _TRAIL_ARM_PCT,
        "trail_arm_abs": _TRAIL_ARM_ABS,
        "trail_buffer_pct": _TRAIL_BUFFER_PCT,
        "trail_confirm_ticks": _TRAIL_CONFIRM_TICKS,
        "tick_stale_seconds": _TICK_STALE_SECONDS,
        "time_exit_minutes": _TIME_EXIT_MINUTES,
        "time_exit_dead_zone": _TIME_EXIT_DEAD_ZONE,
        "position_risks": {str(k): v for k, v in _POSITION_RISK.items()},
        "position_feed": feed,
        "ws_connected": bool(_dhan_ws and _dhan_ws.is_connected),
    })
    return payload


class TimeExitSettingsReq(BaseModel):
    minutes: int = 0       # 0 = disabled
    dead_zone: float = 5.0


@app.post("/api/set-time-exit")
def set_time_exit(req: TimeExitSettingsReq):
    """Configure time-based exit: auto-close if held > N minutes with P&L in dead zone."""
    global _TIME_EXIT_MINUTES, _TIME_EXIT_DEAD_ZONE
    _TIME_EXIT_MINUTES = max(0, req.minutes)
    _TIME_EXIT_DEAD_ZONE = max(0, req.dead_zone)
    logger.info(f"✓ Time exit: {_TIME_EXIT_MINUTES}min, dead zone ±₹{_TIME_EXIT_DEAD_ZONE}")
    return {"time_exit_minutes": _TIME_EXIT_MINUTES, "time_exit_dead_zone": _TIME_EXIT_DEAD_ZONE}


class TrailSettingsReq(BaseModel):
    trail_pct: float = _TRAILING_SL_PCT  # 0.0-1.0


@app.post("/api/set-trail-pct")
def set_trail_pct(req: TrailSettingsReq):
    """Configure trailing SL percentage (0.0-1.0). E.g. 0.5 = trail SL at 50% of profit."""
    global _TRAILING_SL_PCT
    _TRAILING_SL_PCT = max(0.0, min(1.0, req.trail_pct))
    if _TRAILING_SL_PCT <= 0:
        logger.info("✓ Auto-trail disabled")
    else:
        logger.info(f"✓ Trailing SL: {_TRAILING_SL_PCT*100:.0f}%")
    return {"trailing_sl_pct": _TRAILING_SL_PCT, "auto_trail": _TRAILING_SL_PCT > 0}


@app.get("/api/expiry-info")
def expiry_info(symbol: str = Query("NIFTY")):
    """Return whether today is expiry day + adjustment factors."""
    return _detect_expiry_day(symbol)


@app.post("/api/set-daily-limit")
def set_daily_limit(req: SetDailyLimitReq):
    """Update the daily loss limit for kill switch."""
    global _DAILY_LOSS_LIMIT
    _DAILY_LOSS_LIMIT = max(100, req.limit)
    logger.info(f"✓ Daily loss limit updated: ₹{_DAILY_LOSS_LIMIT}")
    return {"daily_loss_limit": _DAILY_LOSS_LIMIT}


def _persist_kill_switch(active: bool, reason: str = "", trigger_date: str = "", context: Optional[Dict[str, Any]] = None) -> None:
    """Persist kill switch state to DB so it survives server restarts."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            [
                ("kill_switch_active", '1' if active else '0'),
                ("kill_switch_reason", reason if active else ""),
                ("kill_switch_trigger_date", trigger_date if active else ""),
                ("kill_switch_context", json.dumps(context or {}) if active else "{}"),
            ],
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug(f"Kill switch persist error: {e}")


def _load_kill_switch_state() -> None:
    """Load kill switch state from DB on startup."""
    global _KILL_SWITCH_ACTIVE, _KILL_SWITCH_REASON, _KILL_SWITCH_TRIGGER_DATE, _KILL_SWITCH_CONTEXT
    if not _KILL_SWITCH_ENABLED:
        _KILL_SWITCH_ACTIVE = False
        logger.info("Kill switch is operator-disabled; live entries are not blocked by it")
        return
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.commit()
        cur = conn.cursor()
        cur.execute(
            "SELECT key, value FROM app_settings WHERE key IN ('kill_switch_active', 'kill_switch_reason', 'kill_switch_trigger_date', 'kill_switch_context')"
        )
        rows = cur.fetchall()
        conn.close()
        settings = {row[0]: row[1] for row in rows}
        if settings.get("kill_switch_active") == '1':
            _KILL_SWITCH_ACTIVE = True
            _KILL_SWITCH_REASON = settings.get("kill_switch_reason") or "MANUAL"
            _KILL_SWITCH_TRIGGER_DATE = settings.get("kill_switch_trigger_date") or _today_ist_date()
            try:
                _KILL_SWITCH_CONTEXT = json.loads(settings.get("kill_switch_context") or "{}")
            except Exception:
                _KILL_SWITCH_CONTEXT = {}
            _refresh_kill_switch_state_for_today()
            if _KILL_SWITCH_ACTIVE:
                logger.warning(f"⚠️ Kill switch restored for {_KILL_SWITCH_TRIGGER_DATE}: {_kill_switch_reason_label(_KILL_SWITCH_REASON)}")
    except Exception as e:
        logger.debug(f"Kill switch load error: {e}")


@app.post("/api/reset-kill-switch")
def reset_kill_switch():
    """Manually reset the kill switch."""
    _refresh_kill_switch_state_for_today()
    if not _can_reset_kill_switch():
        raise HTTPException(status_code=403, detail="Kill switch is locked for the current trading day after a live hard stop")
    _clear_kill_switch_state(persist=True)
    logger.info("✓ Kill switch manually reset")
    return _kill_switch_payload()


@app.get("/api/equity-curve")
def equity_curve(mode: Optional[str] = Query(None)):
    """Return daily P&L series for equity curve chart."""
    trade_mode = _requested_trade_mode(mode)
    if trade_mode == "live" and dhan_order_client is not None:
        try:
            _sync_live_positions_with_broker(force=False)
        except Exception:
            pass
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("""
        SELECT date(exit_time) as trade_date,
               SUM(pnl) as daily_pnl,
               COUNT(*) as trades
        FROM option_positions
        WHERE status = 'CLOSED' AND exit_time IS NOT NULL AND trade_mode = ?
        GROUP BY date(exit_time)
        ORDER BY date(exit_time) ASC
    """, (trade_mode,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    # Build cumulative equity
    cumulative = 0
    equity = []
    for r in rows:
        cumulative += r["daily_pnl"]
        equity.append({
            "date": r["trade_date"],
            "daily_pnl": round(r["daily_pnl"], 2),
            "cumulative": round(cumulative, 2),
            "trades": r["trades"],
        })
    return {"mode": trade_mode, "equity": equity}


# ══════════════════════════════════════════════════════════════════
# BACKTESTING APIs
# ══════════════════════════════════════════════════════════════════

class BacktestReq(BaseModel):
    symbol: str = "NIFTY"
    days: int = 30
    interval: int = 5
    initial_capital: float = 100000
    lot_size: int = 75
    sl_points: float = 20.0
    target_points: float = 40.0
    trailing_sl_pct: float = 0.50
    max_concurrent: int = 2


@app.post("/api/backtest/run")
def run_backtest(req: BacktestReq):
    """Run a full backtest with the given parameters. Returns trades, equity curve, and metrics."""
    try:
        engine = BacktestEngine(dhan_client=dhan_client)
        result = engine.run(
            symbol=req.symbol,
            days=req.days,
            interval=req.interval,
            initial_capital=req.initial_capital,
            lot_size=req.lot_size,
            sl_points=req.sl_points,
            target_points=req.target_points,
            trailing_sl_pct=req.trailing_sl_pct,
            max_concurrent=req.max_concurrent,
        )

        if "error" in result:
            raise HTTPException(status_code=400, detail=result["error"])

        # Cache result
        _BACKTEST_CACHE[req.symbol.upper()] = result
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Backtest error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/backtest/last")
def last_backtest(symbol: str = Query("NIFTY")):
    """Return the last cached backtest result."""
    cached = _BACKTEST_CACHE.get(symbol.upper())
    if not cached:
        return {"error": "No backtest run yet for this symbol"}
    return cached


# ══════════════════════════════════════════════════════════════════
# OI HEATMAP APIs
# ══════════════════════════════════════════════════════════════════

@app.get("/api/oi-heatmap")
def oi_heatmap(symbol: str = Query("NIFTY")):
    """
    Return OI heatmap data: current OI distribution + time-series snapshots.
    Includes max pain calculation.
    """
    symbol_u = symbol.upper()
    oc_cfg = _OC_UNDERLYING.get(symbol_u)
    if not oc_cfg:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    snapshots = _OI_SNAPSHOTS.get(symbol_u, [])

    # Get current option chain
    try:
        expiry = _get_nearest_expiry(symbol_u)
        raw = dhan_client.get_option_chain(
            underlying_scrip=oc_cfg["scrip"],
            underlying_seg=oc_cfg["seg"],
            expiry=expiry
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))

    oc_data = raw.get("data", {}).get("oc", {})
    spot = raw.get("data", {}).get("last_price", 0)

    if not oc_data:
        return {"symbol": symbol_u, "expiry": expiry, "spot": spot, "strikes": [], "max_pain": 0, "snapshots": snapshots[-30:]}

    strike_round = oc_cfg["strike_round"]
    atm = round(spot / strike_round) * strike_round

    # Build OI distribution
    strikes_list = []
    all_strikes_f = sorted([float(k) for k in oc_data.keys()])

    # Filter to ±20 strikes from ATM
    filtered = [s for s in all_strikes_f if abs(s - atm) <= 20 * strike_round]

    max_oi = 1  # avoid division by zero
    for s in filtered:
        sd = _get_strike_data(oc_data, s)
        ce_oi = sd.get("ce", {}).get("oi", 0)
        pe_oi = sd.get("pe", {}).get("oi", 0)
        max_oi = max(max_oi, ce_oi, pe_oi)

    for s in filtered:
        sd = _get_strike_data(oc_data, s)
        ce = sd.get("ce", {})
        pe = sd.get("pe", {})
        ce_oi = ce.get("oi", 0)
        pe_oi = pe.get("oi", 0)
        ce_prev = ce.get("previous_oi", 0)
        pe_prev = pe.get("previous_oi", 0)

        strikes_list.append({
            "strike": s,
            "ce_oi": ce_oi,
            "pe_oi": pe_oi,
            "ce_change": ce_oi - ce_prev,
            "pe_change": pe_oi - pe_prev,
            "ce_pct": round(ce_oi / max_oi * 100, 1) if max_oi else 0,
            "pe_pct": round(pe_oi / max_oi * 100, 1) if max_oi else 0,
            "pcr": round(pe_oi / ce_oi, 2) if ce_oi > 0 else 0,
            "ce_iv": round(ce.get("implied_volatility", 0), 2),
            "pe_iv": round(pe.get("implied_volatility", 0), 2),
        })

    # Max Pain calculation
    max_pain = _calculate_max_pain(oc_data, all_strikes_f)

    # Total PCR
    total_ce_oi = sum(s["ce_oi"] for s in strikes_list)
    total_pe_oi = sum(s["pe_oi"] for s in strikes_list)
    total_pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 0

    return {
        "symbol": symbol_u,
        "spot": spot,
        "atm": atm,
        "expiry": expiry,
        "max_pain": max_pain,
        "total_pcr": total_pcr,
        "total_ce_oi": total_ce_oi,
        "total_pe_oi": total_pe_oi,
        "strikes": strikes_list,
        "snapshots": snapshots[-30:],  # last 30 snapshots (2.5h)
    }


def _calculate_max_pain(oc_data: dict, strikes: list) -> float:
    """Calculate max-pain strike (strike where total option buyers lose most)."""
    if not strikes:
        return 0

    min_pain = float("inf")
    max_pain_strike = 0

    for test_strike in strikes:
        total_pain = 0
        for s in strikes:
            sd = _get_strike_data(oc_data, s)
            ce_oi = sd.get("ce", {}).get("oi", 0)
            pe_oi = sd.get("pe", {}).get("oi", 0)

            # CE buyers lose if expiry below strike
            if test_strike < s:
                total_pain += 0  # CE expires worthless, no pain to CE seller
            else:
                total_pain += (test_strike - s) * ce_oi  # CE buyer's intrinsic loss

            # PE buyers lose if expiry above strike
            if test_strike > s:
                total_pain += 0  # PE expires worthless
            else:
                total_pain += (s - test_strike) * pe_oi  # PE buyer's intrinsic loss

        if total_pain < min_pain:
            min_pain = total_pain
            max_pain_strike = test_strike

    return max_pain_strike


# ══════════════════════════════════════════════════════════════════
# MODEL RETRAINING APIs
# ══════════════════════════════════════════════════════════════════

class RetrainScheduleReq(BaseModel):
    schedule: str = "09:00"  # HH:MM IST


@app.get("/api/model/status")
def model_status():
    """Return current model info and retraining status."""
    model_path = Path(__file__).parent.parent / "models" / "xgboost_direction_model.pkl"
    metrics_path = Path(__file__).parent.parent / "models" / "model_metrics.json"

    model_info = {}
    if model_path.exists():
        stat = model_path.stat()
        model_info["file"] = model_path.name
        model_info["size_kb"] = round(stat.st_size / 1024, 1)
        model_info["last_modified"] = datetime.fromtimestamp(stat.st_mtime).isoformat()
        model_info["age_days"] = (datetime.now() - datetime.fromtimestamp(stat.st_mtime)).days

    if metrics_path.exists():
        import json as _json
        with open(metrics_path) as f:
            model_info["metrics"] = _json.load(f)

    return {
        "model": model_info,
        "retrain": _RETRAIN_STATUS,
    }


@app.post("/api/model/retrain")
async def trigger_retrain():
    """Manually trigger model retraining."""
    if _RETRAIN_STATUS["running"]:
        return {"status": "already_running"}

    _RETRAIN_STATUS["running"] = True
    _RETRAIN_STATUS["last_run"] = datetime.utcnow().isoformat()

    try:
        loop = asyncio.get_event_loop()
        pipeline = ModelRetrainingPipeline()
        result = await loop.run_in_executor(None, pipeline.run_full_pipeline)

        _RETRAIN_STATUS["running"] = False
        _RETRAIN_STATUS["result"] = result

        if result.get("success"):
            model_path = Path(__file__).parent.parent / "models" / "xgboost_direction_model.pkl"
            levels_generator.predictor.load_model(model_path)
            asyncio.create_task(_send_telegram(
                f"✅ <b>Manual Retrain Complete</b>\nAccuracy: {result['metrics'].get('accuracy', 0):.1%}"
            ))

        return result
    except Exception as e:
        _RETRAIN_STATUS["running"] = False
        logger.error(f"Manual retrain error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/model/set-schedule")
def set_retrain_schedule(req: RetrainScheduleReq):
    """Update the daily retrain schedule (HH:MM IST)."""
    if not re.match(r"^\d{2}:\d{2}$", req.schedule):
        raise HTTPException(status_code=400, detail="Invalid schedule format, use HH:MM")
    _RETRAIN_STATUS["schedule"] = req.schedule
    logger.info(f"✓ Retrain schedule updated: {req.schedule} IST")
    return {"schedule": req.schedule}


@app.get("/api/stats")
def stats(mode: Optional[str] = Query(None)):
    """Trading P&L stats from actual option positions (today + overall + performance)."""
    ist = IST
    today_ist = datetime.now(ist).strftime('%Y-%m-%d')
    trade_mode = _requested_trade_mode(mode)

    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        closed_condition = (
            "AND outcome IN ('LIVE_EXIT','BROKER_EXIT','SL_HIT','TARGET_HIT','TIME_EXIT','MANUAL_EXIT')"
            if trade_mode == "live"
            else ""
        )

        # ── Today's closed trades ──
        cur.execute(f"""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses,
                   COALESCE(SUM(pnl), 0) as total_pnl,
                   MAX(pnl) as best_trade,
                   MIN(pnl) as worst_trade
            FROM option_positions
            WHERE status = 'CLOSED' AND date(exit_time) = ? AND trade_mode = ? {closed_condition}
        """, (today_ist, trade_mode))
        today = dict(cur.fetchone())

        # Today's open positions — use live OPTION_LTP_CACHE for freshest prices
        cur.execute("""
            SELECT id, security_id, entry_ltp, current_ltp, lot_size
            FROM option_positions
            WHERE status = 'OPEN' AND date(entry_time) = ? AND trade_mode = ?
        """, (today_ist, trade_mode))
        today_open_rows = [dict(r) for r in cur.fetchall()]
        today_open_pnl = 0.0
        for row in today_open_rows:
            lot = row["lot_size"] or 1
            live = OPTION_LTP_CACHE.get(str(row["security_id"]))
            ltp = live if live is not None else (row.get("current_ltp") or row["entry_ltp"])
            today_open_pnl += (ltp - row["entry_ltp"]) * lot
        today_open = {"open_count": len(today_open_rows), "open_pnl": round(today_open_pnl, 2)}

        # ── Overall (all time) ──
        cur.execute(f"""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses,
                   COALESCE(SUM(pnl), 0) as total_pnl,
                   MAX(pnl) as best_trade,
                   MIN(pnl) as worst_trade
            FROM option_positions
            WHERE status = 'CLOSED' AND trade_mode = ? {closed_condition}
        """, (trade_mode,))
        overall = dict(cur.fetchone())

        # Overall open positions — use live OPTION_LTP_CACHE for freshest prices
        cur.execute("""
            SELECT id, security_id, entry_ltp, current_ltp, lot_size
            FROM option_positions
            WHERE status = 'OPEN' AND trade_mode = ?
        """, (trade_mode,))
        overall_open_rows = [dict(r) for r in cur.fetchall()]
        overall_open_pnl = 0.0
        for row in overall_open_rows:
            lot = row["lot_size"] or 1
            live = OPTION_LTP_CACHE.get(str(row["security_id"]))
            ltp = live if live is not None else (row.get("current_ltp") or row["entry_ltp"])
            overall_open_pnl += (ltp - row["entry_ltp"]) * lot
        overall_open = {"open_count": len(overall_open_rows), "open_pnl": round(overall_open_pnl, 2)}

        # ── Performance Metrics ──
        cur.execute(f"""
            SELECT
                AVG(CASE WHEN pnl > 0 THEN pnl ELSE NULL END) as avg_win,
                AVG(CASE WHEN pnl < 0 THEN pnl ELSE NULL END) as avg_loss,
                SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) as total_wins_pnl,
                SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END) as total_losses_pnl,
                SUM(CASE WHEN option_type = 'CE' THEN 1 ELSE 0 END) as ce_trades,
                SUM(CASE WHEN option_type = 'PE' THEN 1 ELSE 0 END) as pe_trades,
                AVG(
                    CASE WHEN exit_time IS NOT NULL AND entry_time IS NOT NULL
                    THEN (julianday(exit_time) - julianday(entry_time)) * 24 * 60
                    ELSE NULL END
                ) as avg_duration_mins
            FROM option_positions
            WHERE status = 'CLOSED' AND trade_mode = ? {closed_condition}
        """, (trade_mode,))
        perf_row = dict(cur.fetchone())

        # Max drawdown and win streak from sequential PnL
        cur.execute(f"""
            SELECT pnl FROM option_positions
            WHERE status = 'CLOSED' AND trade_mode = ? {closed_condition} ORDER BY id ASC
        """, (trade_mode,))
        all_pnls = [r['pnl'] for r in cur.fetchall() if r['pnl'] is not None]

        max_dd = 0
        peak = 0
        cumulative = 0
        max_win_streak = 0
        current_streak = 0
        for p in all_pnls:
            cumulative += p
            if cumulative > peak:
                peak = cumulative
            dd = peak - cumulative
            if dd > max_dd:
                max_dd = dd
            if p > 0:
                current_streak += 1
                if current_streak > max_win_streak:
                    max_win_streak = current_streak
            else:
                current_streak = 0

        total_wins_pnl = perf_row.get('total_wins_pnl') or 0
        total_losses_pnl = perf_row.get('total_losses_pnl') or 0
        profit_factor = round(total_wins_pnl / total_losses_pnl, 2) if total_losses_pnl > 0 else 0

        overall_total_closed = overall["total"] or 0
        wr = (overall["wins"] or 0) / overall_total_closed if overall_total_closed > 0 else 0
        avg_win = perf_row.get('avg_win') or 0
        avg_loss = abs(perf_row.get('avg_loss') or 0)
        expectancy = round(wr * avg_win - (1 - wr) * avg_loss, 2)

        # Recent closed trades (last 20) with duration
        cur.execute(f"""
            SELECT option_type, strike, entry_ltp, exit_ltp, pnl, lot_size,
                   entry_time, exit_time, symbol, trade_mode,
                   CASE WHEN exit_time IS NOT NULL AND entry_time IS NOT NULL
                   THEN ROUND((julianday(exit_time) - julianday(entry_time)) * 24 * 60, 1)
                   ELSE NULL END as duration_mins
            FROM option_positions
            WHERE status = 'CLOSED' AND trade_mode = ? {closed_condition}
            ORDER BY id DESC LIMIT 20
        """, (trade_mode,))
        recent = [dict(r) for r in cur.fetchall()]

        conn.close()

        ledger_source = "option_positions"
        if trade_mode == "live":
            try:
                from gann.trade_analytics import list_rounds, summary_from_rounds

                rounds_summary = summary_from_rounds(db_path=DB_PATH)
                if int(rounds_summary.get("total") or 0) > 0:
                    ledger_source = "trade_rounds"
                    overall = {
                        "total": rounds_summary.get("total") or 0,
                        "wins": rounds_summary.get("wins") or 0,
                        "losses": rounds_summary.get("losses") or 0,
                        "total_pnl": rounds_summary.get("total_pnl") or 0,
                        "best_trade": rounds_summary.get("best_trade"),
                        "worst_trade": rounds_summary.get("worst_trade"),
                    }
                    overall_total_closed = overall["total"] or 0
                    wr = (overall["wins"] or 0) / overall_total_closed if overall_total_closed > 0 else 0
                    avg_win = rounds_summary.get("avg_win") or 0
                    avg_loss = abs(rounds_summary.get("avg_loss") or 0)
                    profit_factor = rounds_summary.get("profit_factor") or 0
                    expectancy = rounds_summary.get("expectancy") or 0
                    max_dd = rounds_summary.get("max_drawdown") or 0
                    max_win_streak = rounds_summary.get("max_win_streak") or 0
                    perf_row["avg_duration_mins"] = rounds_summary.get("avg_duration_mins")
                    # Map rounds → recent_trades shape for UI
                    recent_rounds = list_rounds(limit=20, offset=0, db_path=DB_PATH)
                    recent = []
                    for r in recent_rounds:
                        eng = None
                        raw_ctx = r.get("context_json")
                        if raw_ctx:
                            try:
                                eng = (json.loads(raw_ctx) or {}).get("active_engine")
                            except Exception:
                                eng = None
                        recent.append({
                            "option_type": r.get("option_type"),
                            "strike": r.get("strike"),
                            "entry_ltp": r.get("entry_avg"),
                            "exit_ltp": r.get("exit_avg"),
                            "pnl": r.get("realized_pnl"),
                            "lot_size": r.get("qty"),
                            "entry_time": r.get("entry_time"),
                            "exit_time": r.get("exit_time"),
                            "symbol": r.get("symbol"),
                            "trade_mode": "live",
                            "outcome": r.get("outcome"),
                            "duration_mins": None,
                            "source": "trade_rounds",
                            "engine": eng,
                        })
            except Exception as e:
                logger.debug(f"stats trade_rounds overlay skipped: {e}")

        if trade_mode == "live":
            try:
                _sync_live_positions_with_broker(force=False)
            except Exception:
                pass
            broker_snapshot = _get_live_broker_pnl_snapshot(force=False)
            if broker_snapshot.get("success"):
                broker_recent = broker_snapshot.get("closed_positions") or []
                broker_wins = sum(1 for row in broker_recent if float(row.get("pnl") or 0.0) > 0)
                broker_losses = sum(1 for row in broker_recent if float(row.get("pnl") or 0.0) <= 0)
                broker_total = len(broker_recent)
                broker_pnls = [float(row.get("pnl") or 0.0) for row in broker_recent]
                today = {
                    "total": broker_total,
                    "wins": broker_wins,
                    "losses": broker_losses,
                    "total_pnl": float(broker_snapshot.get("realized_pnl") or 0.0),
                    "best_trade": max(broker_pnls) if broker_pnls else 0.0,
                    "worst_trade": min(broker_pnls) if broker_pnls else 0.0,
                }
                today_open = {
                    "open_count": int(broker_snapshot.get("open_count") or 0),
                    "open_pnl": float(broker_snapshot.get("unrealized_pnl") or 0.0),
                }
                # Prefer broker closed book for "today recent" only if no ledger rounds
                if broker_recent and ledger_source != "trade_rounds":
                    recent = broker_recent[:20]

        today_total_closed = today["total"] or 0

        return {
            "mode": trade_mode,
            "ledger_source": ledger_source,
            "today": {
                "closed_trades": today_total_closed,
                "wins": today["wins"] or 0,
                "losses": today["losses"] or 0,
                "win_rate": round((today["wins"] or 0) / today_total_closed * 100, 1) if today_total_closed > 0 else 0,
                "realized_pnl": round(today["total_pnl"] or 0, 2),
                "open_trades": today_open["open_count"] or 0,
                "unrealized_pnl": round(today_open["open_pnl"] or 0, 2),
                "best_trade": round(today["best_trade"] or 0, 2),
                "worst_trade": round(today["worst_trade"] or 0, 2),
            },
            "overall": {
                "closed_trades": overall_total_closed,
                "wins": overall["wins"] or 0,
                "losses": overall["losses"] or 0,
                "win_rate": round(wr * 100, 1),
                "realized_pnl": round(overall["total_pnl"] or 0, 2),
                "open_trades": overall_open["open_count"] or 0,
                "unrealized_pnl": round(overall_open["open_pnl"] or 0, 2),
                "best_trade": round(overall["best_trade"] or 0, 2) if overall.get("best_trade") is not None else 0,
                "worst_trade": round(overall["worst_trade"] or 0, 2) if overall.get("worst_trade") is not None else 0,
                "avg_duration_mins": round(perf_row.get('avg_duration_mins') or 0, 1),
            },
            "performance": {
                "avg_win": round(avg_win, 2) if avg_win else 0,
                "avg_loss": round(avg_loss, 2) if avg_loss else 0,
                "profit_factor": profit_factor,
                "expectancy": expectancy,
                "ce_trades": perf_row.get('ce_trades') or 0,
                "pe_trades": perf_row.get('pe_trades') or 0,
                "max_drawdown": round(max_dd, 2),
                "max_win_streak": max_win_streak,
            },
            "recent_trades": recent,
        }
    except Exception as e:
        logger.error(f"Stats error: {e}")
        return {"error": str(e)}


def _normalize_time_index(df: pd.DataFrame, interval: int) -> pd.DataFrame:
    if isinstance(df.index, pd.DatetimeIndex):
        return df

    # Rebuild a datetime index if missing (cache path)
    end = datetime.utcnow()
    freq = f"{interval}min"
    df = df.copy()
    df.index = pd.date_range(end=end, periods=len(df), freq=freq)
    return df


def _fetch_first_session_close(symbol: str, interval: int = 5) -> Optional[float]:
    instrument = InstrumentManager.get_instrument(symbol)
    if not instrument:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    df = dhan_client.get_historical_candles(
        security_id=instrument.security_id,
        exchange_segment=instrument.exchange_segment,
        instrument=instrument.instrument_type,
        interval=interval,
        days=2,
    )

    if df is None or df.empty:
        return None

    df = _normalize_time_index(df, interval)
    if isinstance(df.index, pd.DatetimeIndex):
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        session_df = df[df.index.strftime("%Y-%m-%d") == today_str]
        if not session_df.empty:
            df = session_df

    if df.empty:
        return None

    first_close = float(df.iloc[0]["close"])
    return first_close if first_close > 0 else None


def _fetch_candles(symbol: str, interval: int, days: int):
    instrument = InstrumentManager.get_instrument(symbol)
    if not instrument:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    df = dhan_client.get_historical_candles(
        security_id=instrument.security_id,
        exchange_segment=instrument.exchange_segment,
        instrument=instrument.instrument_type,
        interval=interval,
        days=days,
    )

    if df.empty:
        raise HTTPException(status_code=404, detail="No candle data returned")

    df = _normalize_time_index(df, interval)
    df = df.copy()
    df.reset_index(inplace=True)

    if "timestamp" not in df.columns:
        if "index" in df.columns:
            df["timestamp"] = pd.to_datetime(df["index"], errors="coerce")
        else:
            df["timestamp"] = pd.to_datetime(datetime.utcnow())

    # Convert to Unix epoch seconds properly
    df["time"] = df["timestamp"].apply(lambda x: int(x.timestamp()))

    raw = df[["time", "open", "high", "low", "close", "volume"]].to_dict(orient="records")
    # Ensure Python-native types (numpy.int64 is not JSON serializable)
    candles = [
        {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": float(r["volume"]),
        }
        for r in raw
    ]

    return candles, float(df["close"].iloc[-1])


def _is_levels_unchanged(new_levels: Dict[str, Any], prev_levels: Dict[str, Any]) -> bool:
    if not prev_levels:
        return False
    # Consider unchanged if direction same and entry/target/SL within small tolerance
    direction_same = new_levels.get("direction") == prev_levels.get("direction")

    def close_enough(a, b, pct=0.0005, points=0.2):
        if a is None or b is None:
            return False
        return abs(a - b) <= max(points, pct * max(abs(a), abs(b)))

    stable = (
        direction_same
        and close_enough(new_levels.get("entry"), prev_levels.get("entry"))
        and close_enough(new_levels.get("exit_target"), prev_levels.get("exit_target"))
        and close_enough(new_levels.get("stoploss"), prev_levels.get("stoploss"))
    )
    return stable


@app.get("/api/candles")
def candles(
    symbol: str = Query("NIFTY"),
    interval: int = Query(5, ge=1, le=60),
    days: int = Query(5, ge=1, le=90),
):
    try:
        data, last_price = _fetch_candles(symbol, interval, days)
        return {"symbol": symbol.upper(), "interval": interval, "last_price": last_price, "candles": data}
    except HTTPException:
        raise
    except ValueError as e:
        message = str(e)
        status_code = 401 if "Token expired" in message else 502
        raise HTTPException(status_code=status_code, detail=message)


@app.get("/api/market-info")
def market_info(
    symbol: str = Query("NIFTY"),
    interval: int = Query(5, ge=1, le=60),
    days: int = Query(5, ge=1, le=90),
):
    """
    Return previous day close, day change, CPR/pivot levels, and EMA values
    for chart overlay display (like brokerage apps).
    """
    instrument = InstrumentManager.get_instrument(symbol)
    if not instrument:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    df = dhan_client.get_historical_candles(
        security_id=instrument.security_id,
        exchange_segment=instrument.exchange_segment,
        instrument=instrument.instrument_type,
        interval=interval,
        days=days,
    )
    df = _normalize_time_index(df, interval)
    if len(df) < 20:
        return {"symbol": symbol.upper(), "error": "Not enough data"}

    current_price = float(df["close"].iloc[-1])

    # ── Previous day close ──
    if isinstance(df.index, pd.DatetimeIndex):
        day_col = df.index.date
    else:
        day_col = pd.to_datetime(df.index).date
    day_s = pd.Series(day_col, index=df.index)
    daily_agg = df.groupby(day_s).agg({"high": "max", "low": "min", "close": "last", "open": "first"})

    prev_day_close = None
    prev_day_high = None
    prev_day_low = None
    prev_day_open = None
    day_change_pts = None
    day_change_pct = None

    if len(daily_agg) >= 2:
        prev_row = daily_agg.iloc[-2]
        prev_day_close = round(float(prev_row["close"]), 2)
        prev_day_high = round(float(prev_row["high"]), 2)
        prev_day_low = round(float(prev_row["low"]), 2)
        prev_day_open = round(float(prev_row["open"]), 2)
        day_change_pts = round(current_price - prev_day_close, 2)
        day_change_pct = round((day_change_pts / prev_day_close) * 100, 2)

    # ── CPR + Pivot Levels (from previous day HLC) ──
    cpr_data = {}
    if prev_day_close is not None:
        ph, pl, pc = prev_day_high, prev_day_low, prev_day_close
        pivot = round((ph + pl + pc) / 3, 2)
        bc = round((ph + pl) / 2, 2)
        tc = round(2 * pivot - bc, 2)

        s1 = round(2 * pivot - ph, 2)
        s2 = round(pivot - (ph - pl), 2)
        s3 = round(pl - 2 * (ph - pivot), 2)
        r1 = round(2 * pivot - pl, 2)
        r2 = round(pivot + (ph - pl), 2)
        r3 = round(ph + 2 * (pivot - pl), 2)

        cpr_data = {
            "pivot": pivot, "tc": tc, "bc": bc,
            "s1": s1, "s2": s2, "s3": s3,
            "r1": r1, "r2": r2, "r3": r3,
        }

    # ── EMA values (latest) ──
    from indicators.technical import TechnicalIndicators
    ti = TechnicalIndicators()
    ema_data = {}
    for period in [5, 12, 20, 50, 100, 200]:
        ema_series = ti.calculate_ema(df["close"], period=period)
        if len(ema_series.dropna()) > 0:
            ema_data[f"ema_{period}"] = round(float(ema_series.iloc[-1]), 2)

    # ── EMA line series for chart (last N candles) ──
    ema_lines = {}
    for period in [5, 12, 20, 50, 200]:
        ema_s = ti.calculate_ema(df["close"], period=period).dropna()
        if len(ema_s) > 0:
            pts = []
            for ts, val in ema_s.items():
                t = int(ts.timestamp()) if hasattr(ts, "timestamp") else int(pd.Timestamp(ts).timestamp())
                pts.append({"time": t + 19800, "value": round(float(val), 2)})  # IST offset
            ema_lines[f"ema_{period}"] = pts

    # ── VWAP + Standard Deviation Bands (intraday only) ──
    vwap_line = []
    vwap_upper1 = []
    vwap_lower1 = []
    vwap_upper2 = []
    vwap_lower2 = []
    try:
        # Filter to today's candles only
        if isinstance(df.index, pd.DatetimeIndex):
            today_date = df.index[-1].date()
            today_df = df[df.index.date == today_date].copy()
        else:
            idx_dt = pd.to_datetime(df.index)
            today_date = idx_dt[-1].date()
            today_df = df[idx_dt.date == today_date].copy()

        if len(today_df) >= 2 and "volume" in today_df.columns:
            typical_price = (today_df["high"] + today_df["low"] + today_df["close"]) / 3
            vol = today_df["volume"].replace(0, 1)  # avoid div-by-zero
            cum_tp_vol = (typical_price * vol).cumsum()
            cum_vol = vol.cumsum()
            vwap = cum_tp_vol / cum_vol

            # Cumulative standard deviation of typical price around VWAP
            sq_diff = ((typical_price - vwap) ** 2 * vol).cumsum() / cum_vol
            std_dev = sq_diff ** 0.5

            for ts, v_val in vwap.items():
                t = int(ts.timestamp()) if hasattr(ts, "timestamp") else int(pd.Timestamp(ts).timestamp())
                t_ist = t + 19800
                sd = std_dev.loc[ts] if ts in std_dev.index else 0
                vwap_line.append({"time": t_ist, "value": round(float(v_val), 2)})
                vwap_upper1.append({"time": t_ist, "value": round(float(v_val + sd), 2)})
                vwap_lower1.append({"time": t_ist, "value": round(float(v_val - sd), 2)})
                vwap_upper2.append({"time": t_ist, "value": round(float(v_val + 2 * sd), 2)})
                vwap_lower2.append({"time": t_ist, "value": round(float(v_val - 2 * sd), 2)})
    except Exception as e:
        logger.debug(f"VWAP calc error: {e}")

    # ── Session-based Levels ──
    session_levels = {}
    try:
        if isinstance(df.index, pd.DatetimeIndex):
            today_date = df.index[-1].date()
            today_df = df[df.index.date == today_date].copy()
        else:
            idx_dt = pd.to_datetime(df.index)
            today_date = idx_dt[-1].date()
            today_df = df[idx_dt.date == today_date].copy()

        if len(today_df) >= 5:
            # Get IST hours for session detection
            if isinstance(today_df.index, pd.DatetimeIndex):
                hours = today_df.index.hour
            else:
                hours = pd.to_datetime(today_df.index).hour

            # Adjust for IST if UTC timestamps
            sample_h = int(hours[0])
            if sample_h < 4:  # Likely UTC, add 5.5h offset
                ist_hours = (pd.to_datetime(today_df.index) + pd.Timedelta(hours=5, minutes=30)).hour
            else:
                ist_hours = hours

            # Session 1: 9:15 - 10:30
            s1_mask = (ist_hours >= 9) & (ist_hours < 11)
            s1_df = today_df[s1_mask]

            # Session 2: 10:30 - 13:30
            s2_mask = (ist_hours >= 11) & (ist_hours < 14)
            s2_df = today_df[s2_mask]

            now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
            current_hour = now_ist.hour

            if len(s1_df) >= 3 and current_hour >= 11:
                # Session 1 complete — provide its high/low as intraday levels
                s1h = round(float(s1_df["high"].max()), 2)
                s1l = round(float(s1_df["low"].min()), 2)
                s1_mid = round((s1h + s1l) / 2, 2)
                session_levels["s1_high"] = s1h
                session_levels["s1_low"] = s1l
                session_levels["s1_mid"] = s1_mid
                session_levels["active_session"] = "MID" if current_hour < 14 else "CLOSE"

            if len(s2_df) >= 3 and current_hour >= 14:
                # Session 2 complete — provide breakout levels for Session 3
                s2h = round(float(s2_df["high"].max()), 2)
                s2l = round(float(s2_df["low"].min()), 2)
                s2_mid = round((s2h + s2l) / 2, 2)
                session_levels["s2_high"] = s2h
                session_levels["s2_low"] = s2l
                session_levels["s2_mid"] = s2_mid
                session_levels["active_session"] = "CLOSE"

            if not session_levels.get("active_session"):
                session_levels["active_session"] = "OPEN"
    except Exception as e:
        logger.debug(f"Session levels error: {e}")

    # ── Expiry Day Detection ──
    expiry_info = _detect_expiry_day(symbol)

    return {
        "symbol": symbol.upper(),
        "current_price": current_price,
        "prev_day_close": prev_day_close,
        "prev_day_high": prev_day_high,
        "prev_day_low": prev_day_low,
        "prev_day_open": prev_day_open,
        "day_change_pts": day_change_pts,
        "day_change_pct": day_change_pct,
        "cpr": cpr_data,
        "ema": ema_data,
        "ema_lines": ema_lines,
        "vwap_line": vwap_line,
        "vwap_upper1": vwap_upper1,
        "vwap_lower1": vwap_lower1,
        "vwap_upper2": vwap_upper2,
        "vwap_lower2": vwap_lower2,
        "session_levels": session_levels,
        "expiry_info": expiry_info,
    }


@app.get("/api/cached-levels")
def cached_levels(symbol: str = Query("NIFTY")):
    """Return already-generated levels from cache without regenerating.
    Used on browser refresh to restore the levels card + chart lines."""
    cache_entry = LEVEL_CACHE.get(symbol.upper())
    if cache_entry and cache_entry.get("data"):
        data = cache_entry["data"].copy()
        data["position_status"] = "CACHED"
        data["hold_reason"] = "Restored from session"
        return data
    return {"symbol": symbol.upper(), "direction": None}


# ══════════════════════════════════════════════════════════════════
# ZONE SCAN API  (lightweight — no ML pipeline)
# ══════════════════════════════════════════════════════════════════

@app.get("/api/zones")
def get_zones(
    symbol:   str = Query("NIFTY"),
    interval: int = Query(5, ge=1, le=60),
    days:     int = Query(5, ge=1, le=90),
):
    """
    Detect and return all S/R & Supply/Demand zones for a symbol.

    This endpoint runs only the zone-detection pipeline (no ML model call),
    making it fast enough to poll every 30–60 seconds for real-time chart
    zone overlays.

    Response fields:
        system_state   : "ZONE_TRIGGERED" | "SCANNING"
        is_zone_triggered: bool
        zones          : list of zone dicts (sorted nearest-first)
        zone_context   : nearest_support, nearest_resistance, etc.
        scan_message   : human-readable status
        current_price  : float
        atr            : float
    """
    instrument = InstrumentManager.get_instrument(symbol)
    if not instrument:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    try:
        df = dhan_client.get_historical_candles(
            security_id=instrument.security_id,
            exchange_segment=instrument.exchange_segment,
            instrument=instrument.instrument_type,
            interval=interval,
            days=days,
        )
        df = _normalize_time_index(df, interval)

        if len(df) < 50:
            return {
                "symbol":          symbol.upper(),
                "system_state":    "SCANNING",
                "is_zone_triggered": False,
                "zones":           [],
                "zone_context":    {},
                "scan_message":    "Insufficient candles for zone detection (need ≥ 50)",
                "current_price":   float(df["close"].iloc[-1]) if len(df) > 0 else 0,
                "atr":             0,
            }

        result = levels_generator.scan_zones(df)
        result["symbol"] = symbol.upper()
        return result

    except Exception as e:
        logger.error(f"/api/zones error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/levels")
def levels(
    symbol: str = Query("NIFTY"),
    interval: int = Query(5, ge=1, le=60),
    days: int = Query(5, ge=1, le=90),
    force: bool = Query(False),
):
    instrument = InstrumentManager.get_instrument(symbol)
    if not instrument:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    now = datetime.utcnow()
    
    # When force=true (Generate button), skip cache entirely and clear candle cache
    if force:
        dhan_client.clear_cache(pattern=f"candles_{instrument.security_id}")
    
    cache_entry = LEVEL_CACHE.get(symbol.upper())
    if cache_entry and not force:
        age = (now - cache_entry["generated_at"]).total_seconds()
        if age < HOLD_WINDOW_SECONDS:
            cached = cache_entry["data"].copy()
            cached["position_status"] = "HOLD"
            cached["hold_reason"] = f"Within {HOLD_WINDOW_SECONDS//60}-min window; next refresh in {int(HOLD_WINDOW_SECONDS - age)}s"
            return cached

    df = dhan_client.get_historical_candles(
        security_id=instrument.security_id,
        exchange_segment=instrument.exchange_segment,
        instrument=instrument.instrument_type,
        interval=interval,
        days=days,
    )

    df = _normalize_time_index(df, interval)

    if len(df) < 60:
        raise HTTPException(status_code=400, detail="Not enough candles for feature generation")

    # Fetch real option chain features (PCR, max pain, OI buildup)
    live_oc_data = None
    try:
        spot_price = float(df["close"].iloc[-1])
        live_oc_data = oc_feature_extractor.fetch_features(symbol=symbol.upper(), spot_price=spot_price)
    except Exception as e:
        logger.warning(f"Could not fetch option chain features: {e}")
    
    # Get order book features (if depth data available from WebSocket)
    ob_data = None
    if ob_feature_extractor.has_data:
        ob_data = ob_feature_extractor.get_features()

    # Run pattern analysis (TA-Lib candlestick + chart patterns)
    pattern_data = None
    try:
        pat_context = {
            'trend_direction': 'NEUTRAL',
            'current_price': float(df["close"].iloc[-1]),
            'nearest_support': float(df["low"].iloc[-20:].min()),
            'nearest_resistance': float(df["high"].iloc[-20:].max()),
            'atr': float((df["high"] - df["low"]).iloc[-14:].mean()),
        }
        pattern_data = pattern_service.analyze(df, context=pat_context)
        # Convert numpy types for JSON-safe caching
        def _np_safe(v):
            if isinstance(v, np.generic): return v.item()
            if isinstance(v, dict): return {k: _np_safe(val) for k, val in v.items()}
            if isinstance(v, list): return [_np_safe(i) for i in v]
            return v
        pattern_data = _np_safe(pattern_data)
        PATTERN_CACHE[symbol.upper()] = pattern_data
    except Exception as e:
        logger.warning(f"Pattern analysis failed: {e}")

    result = levels_generator.calculate_levels(df, live_oc_data=live_oc_data, ob_features=ob_data, pattern_data=pattern_data)
    result["symbol"] = symbol.upper()
    result["generated_at_utc"] = now.isoformat()

    def _to_python(value: Any):
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, dict):
            return {k: _to_python(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_to_python(v) for v in value]
        return value
    result_py = _to_python(result)

    # Compare with previous levels to decide HOLD vs NEW
    prev_entry = LEVEL_CACHE.get(symbol.upper())
    if prev_entry and _is_levels_unchanged(result_py, prev_entry["data"]):
        result_py["position_status"] = "HOLD"
        result_py["hold_reason"] = "Structure unchanged; keeping previous position"
        # Do not update cache timestamp so we still respect the 15-min cadence
        return result_py

    result_py["position_status"] = "NEW"
    result_py["hold_reason"] = None
    LEVEL_CACHE[symbol.upper()] = {
        "data": result_py,
        "generated_at": now,
    }

    # Log level to history (no auto SL/target tracking — exits are manual)
    try:
        level_tracker.log_signal(result_py)
    except Exception as e:
        print(f"Warning: Failed to log signal: {e}")

    return result_py


@app.get("/api/history")
def signal_history(symbol: str = Query("NIFTY")):
    """Return today's level signals for the given symbol (today only, IST)."""
    try:
        # Compute today's date in IST for accurate filtering
        ist = IST
        today_ist = datetime.now(ist).strftime('%Y-%m-%d')

        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, symbol, direction, entry_price, target_price, sl_price,
                   confidence, quality_score, timestamp, outcome, outcome_price, pnl_points
            FROM level_signals
            WHERE UPPER(COALESCE(symbol, 'NIFTY')) = ?
              AND date(timestamp) = ?
            ORDER BY id DESC
        """, (symbol.upper(), today_ist))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return {"symbol": symbol.upper(), "signals": rows}
    except Exception as e:
        return {"symbol": symbol.upper(), "signals": [], "error": str(e)}


# ══════════════════════════════════════════════════════════════════
# PATTERN ANALYSIS API
# ══════════════════════════════════════════════════════════════════

@app.get("/api/patterns")
def get_patterns(symbol: str = Query("NIFTY"), fresh: bool = Query(False)):
    """
    Return full pattern analysis for the given symbol.
    Includes TA-Lib candlestick patterns, chart patterns, scoring, and chart annotations.
    
    Query params:
        symbol: NIFTY (default)
        fresh:  If True, force re-analysis even if cache exists
    """
    sym = symbol.upper()

    # Return cached result if available and fresh=False
    if not fresh and sym in PATTERN_CACHE:
        cached = PATTERN_CACHE[sym]
        return {"symbol": sym, "status": "ok", **cached}

    # Need to run fresh analysis — fetch OHLCV data
    try:
        instrument = InstrumentManager.get_instrument(sym)
        if not instrument:
            return {"symbol": sym, "status": "error", "error": f"Unknown symbol: {sym}"}

        df = dhan_client.get_historical_candles(
            security_id=instrument.security_id,
            exchange_segment=instrument.exchange_segment,
            instrument=instrument.instrument_type,
            interval=5,
            days=5,
        )
        df = _normalize_time_index(df, 5)

        if df is None or df.empty or len(df) < 30:
            return {"symbol": sym, "status": "error", "error": "Insufficient data for pattern analysis"}

        pat_context = {
            'trend_direction': 'NEUTRAL',
            'current_price': float(df["close"].iloc[-1]),
            'nearest_support': float(df["low"].iloc[-20:].min()),
            'nearest_resistance': float(df["high"].iloc[-20:].max()),
            'atr': float((df["high"] - df["low"]).iloc[-14:].mean()),
        }
        pattern_data = pattern_service.analyze(df, context=pat_context)

        # Convert numpy types to native Python for JSON serialization
        def _to_python(value):
            if isinstance(value, np.generic):
                return value.item()
            if isinstance(value, dict):
                return {k: _to_python(v) for k, v in value.items()}
            if isinstance(value, list):
                return [_to_python(v) for v in value]
            return value

        pattern_data = _to_python(pattern_data)
        PATTERN_CACHE[sym] = pattern_data
        return {"symbol": sym, "status": "ok", **pattern_data}

    except Exception as e:
        logger.error(f"/api/patterns error: {e}")
        return {"symbol": sym, "status": "error", "error": str(e)}


# ══════════════════════════════════════════════════════════════════
# OPTION CHAIN APIs
# ══════════════════════════════════════════════════════════════════

# Map symbols to the underlyingScrip and seg Dhan expects for option chain
_OC_UNDERLYING = {
    "NIFTY": {"scrip": 13, "seg": "IDX_I", "strike_round": 50},
    "SENSEX": {"scrip": 51, "seg": "IDX_I", "strike_round": 100},
    "BANKNIFTY": {"scrip": 25, "seg": "IDX_I", "strike_round": 100},
}


def _get_strike_data(oc_data: dict, strike: float) -> dict:
    """Get strike data from Dhan OC dict, trying multiple key formats."""
    for fmt in [f"{strike:.6f}", str(int(strike)), str(strike), f"{strike:.2f}"]:
        if fmt in oc_data:
            return oc_data[fmt]
    return {}


def _compute_strike_strength(opt_data: dict, max_oi: float, max_volume: float, is_itm: bool) -> int:
    """
    Compute trading strength score (0-100) for one side (CE or PE) of a strike.
    Factors: OI concentration, OI buildup, Volume, IV, Delta, Bid-Ask spread.
    """
    if not opt_data:
        return 0
    score = 0.0

    # 1. OI Concentration (0-20): High OI = strong wall + good liquidity
    oi = opt_data.get('oi', 0)
    if max_oi > 0:
        score += 20 * min(1.0, oi / max_oi)

    # 2. OI Change / Buildup (0-20): Positive change = fresh interest
    prev_oi = opt_data.get('previous_oi', 0)
    if prev_oi > 0:
        change_pct = (oi - prev_oi) / prev_oi
        score += max(0, min(20, 10 + change_pct * 10))
    elif oi > 0:
        score += 10

    # 3. Volume Activity (0-20): Higher = more active
    vol = opt_data.get('volume', 0)
    if max_volume > 0:
        score += 20 * min(1.0, vol / max_volume)

    # 4. IV Quality (0-15): Sweet spot 12-35% for index options
    iv = opt_data.get('implied_volatility', 0)
    if 8 < iv < 60:
        iv_dist = abs(iv - 22)
        score += max(0, 15 - iv_dist * 0.4)
    elif iv > 0:
        score += 3

    # 5. Delta Proximity (0-10): |delta| near 0.5 = max gamma
    delta = abs(opt_data.get('greeks', {}).get('delta', 0))
    if delta > 0:
        score += max(0, 10 * (1 - abs(delta - 0.5) * 2))

    # 6. Bid-Ask Spread (0-15): Tighter = better execution
    bid = opt_data.get('top_bid_price', 0)
    ask = opt_data.get('top_ask_price', 0)
    if bid > 0 and ask > 0:
        mid = (bid + ask) / 2
        spread_pct = (ask - bid) / mid if mid > 0 else 1
        score += max(0, 15 * (1 - spread_pct * 20))

    return min(100, max(0, int(round(score))))


@app.get("/api/option-expiries")
def option_expiries(symbol: str = Query("NIFTY")):
    """Return available option expiry dates for a symbol."""
    oc_cfg = _OC_UNDERLYING.get(symbol.upper())
    if not oc_cfg:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")
    try:
        expiries = dhan_client.get_expiry_list(
            underlying_scrip=oc_cfg["scrip"],
            underlying_seg=oc_cfg["seg"]
        )
        return {"symbol": symbol.upper(), "expiries": expiries}
    except Exception as e:
        logger.error(f"Expiry list error: {e}")
        return {"symbol": symbol.upper(), "expiries": [], "error": str(e)}


@app.get("/api/option-chain")
def option_chain(symbol: str = Query("NIFTY"), expiry: str = Query(...), focus_strikes: str = Query("")):
    """
    Full option chain with all strikes, OI, Greeks, and strength scores.
    """
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', expiry):
        raise HTTPException(status_code=400, detail=f"Invalid expiry format: {expiry}")

    oc_cfg = _OC_UNDERLYING.get(symbol.upper())
    if not oc_cfg:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    try:
        raw = dhan_client.get_option_chain(
            underlying_scrip=oc_cfg["scrip"],
            underlying_seg=oc_cfg["seg"],
            expiry=expiry
        )
    except Exception as e:
        logger.error(f"Option chain fetch error: {e}")
        raise HTTPException(status_code=502, detail=str(e))

    oc_data = raw.get("data", {}).get("oc", {})
    spot_price = raw.get("data", {}).get("last_price", 0)

    if not spot_price:
        try:
            inst = InstrumentManager.get_instrument(symbol)
            if inst:
                df = dhan_client.get_historical_candles(
                    security_id=inst.security_id,
                    exchange_segment=inst.exchange_segment,
                    instrument=inst.instrument_type,
                    interval=1, days=1,
                )
                if not df.empty:
                    spot_price = float(df["close"].iloc[-1])
        except Exception:
            pass

    strike_round = oc_cfg["strike_round"]
    atm_strike = round(spot_price / strike_round) * strike_round

    all_strikes = sorted([float(k) for k in oc_data.keys()])
    if not all_strikes:
        return {"symbol": symbol.upper(), "spot_price": spot_price, "atm_strike": atm_strike, "strikes": []}

    # Use closest strike as ATM if exact match not found
    if atm_strike not in all_strikes:
        atm_strike = min(all_strikes, key=lambda s: abs(s - atm_strike))

    # ── Pre-compute max OI and max Volume for strength normalization ──
    max_ce_oi = max_pe_oi = max_ce_vol = max_pe_vol = 0
    for s in all_strikes:
        sd = _get_strike_data(oc_data, s)
        ce = sd.get("ce", {})
        pe = sd.get("pe", {})
        max_ce_oi = max(max_ce_oi, ce.get("oi", 0))
        max_pe_oi = max(max_pe_oi, pe.get("oi", 0))
        max_ce_vol = max(max_ce_vol, ce.get("volume", 0))
        max_pe_vol = max(max_pe_vol, pe.get("volume", 0))

    # ── Build complete option chain ──
    strikes_out = []
    for s in all_strikes:
        sd = _get_strike_data(oc_data, s)
        ce = sd.get("ce", {})
        pe = sd.get("pe", {})
        ce_sid = ce.get("security_id", 0)
        pe_sid = pe.get("security_id", 0)
        ce_live_ltp = OPTION_LTP_CACHE.get(str(ce_sid))
        pe_live_ltp = OPTION_LTP_CACHE.get(str(pe_sid))
        ce_ltp = float(ce_live_ltp) if ce_live_ltp not in (None, "") else (ce.get("last_price") or ce.get("ltp"))
        pe_ltp = float(pe_live_ltp) if pe_live_ltp not in (None, "") else (pe.get("last_price") or pe.get("ltp"))
        ce_oi = ce.get("oi", 0)
        pe_oi = pe.get("oi", 0)

        strikes_out.append({
            "strike": s,
            "ce_ltp": ce_ltp,
            "pe_ltp": pe_ltp,
            "ce_oi": ce_oi,
            "pe_oi": pe_oi,
            "ce_volume": ce.get("volume", 0),
            "pe_volume": pe.get("volume", 0),
            "ce_iv": round(ce.get("implied_volatility", 0), 2),
            "pe_iv": round(pe.get("implied_volatility", 0), 2),
            "ce_oi_change": ce_oi - ce.get("previous_oi", 0),
            "pe_oi_change": pe_oi - pe.get("previous_oi", 0),
            "ce_delta": round(ce.get("greeks", {}).get("delta", 0), 4),
            "pe_delta": round(pe.get("greeks", {}).get("delta", 0), 4),
            "ce_security_id": ce_sid,
            "pe_security_id": pe_sid,
            "ce_lot_size": _resolve_order_lot_size(symbol, ce_sid),
            "pe_lot_size": _resolve_order_lot_size(symbol, pe_sid),
            "ce_strength": _compute_strike_strength(ce, max_ce_oi, max_ce_vol, s < spot_price),
            "pe_strength": _compute_strike_strength(pe, max_pe_oi, max_pe_vol, s > spot_price),
            "pcr": round(pe_oi / ce_oi, 2) if ce_oi > 0 else 0,
        })

    # Position LTPs are now handled by _position_ltp_sync_worker via OPTION_LTP_CACHE
    # No need for redundant DB round-trip here

    focus_strike_values = set()
    focus_sec_ids = set()
    if focus_strikes:
        for raw_focus_strike in focus_strikes.split(","):
            raw_focus_strike = raw_focus_strike.strip()
            if not raw_focus_strike:
                continue
            try:
                focus_strike_values.add(float(raw_focus_strike))
            except ValueError:
                continue

    # WS subscription: near-ATM strikes + open positions + explicit MMM focus strikes
    atm_idx = next((i for i, st in enumerate(strikes_out) if st["strike"] == atm_strike), len(strikes_out) // 2)
    ws_range = 15
    ws_start = max(0, atm_idx - ws_range)
    ws_end = min(len(strikes_out), atm_idx + ws_range + 1)
    ws_strikes = strikes_out[ws_start:ws_end]
    if focus_strike_values:
        ws_seen = {float(st["strike"]) for st in ws_strikes}
        for strike_row in strikes_out:
            strike_value = float(strike_row["strike"])
            if strike_value in focus_strike_values and strike_value not in ws_seen:
                ws_strikes.append(strike_row)
                ws_seen.add(strike_value)
            if strike_value in focus_strike_values:
                for sec_key in ["ce_security_id", "pe_security_id"]:
                    sec_id = str(strike_row.get(sec_key, 0))
                    if sec_id and sec_id != "0":
                        focus_sec_ids.add(sec_id)

    if focus_strikes != "":
        _oc_focus_sec_ids_by_symbol[symbol.upper()] = focus_sec_ids

    global _oc_pending_subscribe
    _oc_pending_subscribe = {"symbol": symbol.upper(), "ws_strikes": ws_strikes, "all_strikes": strikes_out}

    return {
        "symbol": symbol.upper(),
        "expiry": expiry,
        "spot_price": spot_price,
        "atm_strike": atm_strike,
        "strikes": strikes_out,
        "max_ce_oi": max_ce_oi,
        "max_pe_oi": max_pe_oi,
    }


# ══════════════════════════════════════════════════════════════════
# POSITION TRACKING APIs
# ══════════════════════════════════════════════════════════════════

def _update_position_ltps(symbol: str, strikes_data: list):
    """Update current_ltp for all OPEN positions matching these strikes."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, option_type, strike FROM option_positions WHERE UPPER(symbol) = ? AND status = 'OPEN'",
            (symbol.upper(),)
        )
        open_positions = cursor.fetchall()
        if not open_positions:
            conn.close()
            return

        # Build strike -> ltp lookup
        ltp_map = {}
        for s in strikes_data:
            ltp_map[(s["strike"], "CE")] = s.get("ce_ltp")
            ltp_map[(s["strike"], "PE")] = s.get("pe_ltp")

        for pos in open_positions:
            new_ltp = ltp_map.get((pos["strike"], pos["option_type"]))
            if new_ltp is not None:
                entry_ltp = cursor.execute(
                    "SELECT entry_ltp, lot_size FROM option_positions WHERE id = ?", (pos["id"],)
                ).fetchone()
                lot = (entry_ltp[1] if entry_ltp[1] else 1) if len(entry_ltp) > 1 else 1
                pnl = (new_ltp - entry_ltp[0]) * lot
                cursor.execute(
                    "UPDATE option_positions SET current_ltp = ?, pnl = ? WHERE id = ?",
                    (new_ltp, pnl, pos["id"])
                )

        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Position LTP update error: {e}")

class EnterPositionReq(BaseModel):
    symbol: str
    option_type: str  # CE or PE
    strike: float
    entry_ltp: float
    security_id: int = 0
    lot_size: int = 1
    num_lots: int = 1  # user-facing lot count
    trade_mode: str = "paper"


class ExitPositionReq(BaseModel):
    position_id: int
    exit_ltp: float = None  # client-side live LTP (most accurate)
    exit_qty: int = 0       # 0 = exit all, >0 = partial exit N lots


class AddToPositionReq(BaseModel):
    position_id: int
    add_qty: int = 1  # number of lots to add


def _ensure_option_positions_schema(cursor) -> None:
    for col, ddl in [
        ("lot_size", "INTEGER DEFAULT 1"),
        ("num_lots", "INTEGER DEFAULT 1"),
        ("trade_mode", "TEXT DEFAULT 'paper'"),
        ("entry_order_id", "TEXT DEFAULT ''"),
        ("exit_order_id", "TEXT DEFAULT ''"),
        ("trading_symbol", "TEXT DEFAULT ''"),
        ("product", "TEXT DEFAULT ''"),
        ("context_json", "TEXT"),
    ]:
        try:
            cursor.execute(f"ALTER TABLE option_positions ADD COLUMN {col} {ddl}")
        except Exception:
            pass
    cursor.execute("UPDATE option_positions SET trade_mode = 'live' WHERE (trade_mode IS NULL OR TRIM(trade_mode) = '' OR trade_mode = 'paper') AND outcome = 'LIVE_EXIT'")
    cursor.execute("UPDATE option_positions SET trade_mode = 'paper' WHERE trade_mode IS NULL OR TRIM(trade_mode) = ''")


def _find_open_net_row(
    cursor,
    *,
    symbol: str,
    option_type: str,
    strike: float,
    trade_mode: str,
    security_id: int = 0,
) -> Optional[Dict[str, Any]]:
    """Same-mode net position key: symbol + CE/PE + strike (broker-style)."""
    sym = str(symbol or "").upper()
    side = str(option_type or "").upper()
    mode = _normalize_trade_mode(trade_mode)
    if not sym or side not in ("CE", "PE"):
        return None
    if int(security_id or 0) > 0:
        cursor.execute(
            """
            SELECT * FROM option_positions
            WHERE status = 'OPEN' AND trade_mode = ? AND UPPER(symbol) = ?
              AND CAST(security_id AS TEXT) = ?
            ORDER BY id ASC LIMIT 1
            """,
            (mode, sym, str(int(security_id))),
        )
        row = cursor.fetchone()
        if row:
            return dict(row)
    cursor.execute(
        """
        SELECT * FROM option_positions
        WHERE status = 'OPEN' AND trade_mode = ? AND UPPER(symbol) = ?
          AND UPPER(option_type) = ? AND ABS(strike - ?) < 0.1
        ORDER BY id ASC LIMIT 1
        """,
        (mode, sym, side, float(strike or 0)),
    )
    row = cursor.fetchone()
    return dict(row) if row else None


def _weighted_avg_entry(old_entry: float, old_units: int, add_entry: float, add_units: int) -> float:
    ou = max(0, int(old_units or 0))
    au = max(0, int(add_units or 0))
    if ou + au <= 0:
        return float(add_entry or old_entry or 0)
    return (float(old_entry or 0) * ou + float(add_entry or 0) * au) / (ou + au)


def _consolidate_mode_open_nets(cursor, *, symbol: str, trade_mode: str) -> int:
    """Merge duplicate OPEN rows (same mode+strike+side) into one averaged net. Returns merges."""
    mode = _normalize_trade_mode(trade_mode)
    sym = str(symbol or "").upper()
    cursor.execute(
        """
        SELECT id, option_type, strike, security_id, entry_ltp, current_ltp, lot_size, num_lots
        FROM option_positions
        WHERE status = 'OPEN' AND trade_mode = ? AND UPPER(symbol) = ?
        ORDER BY id ASC
        """,
        (mode, sym),
    )
    rows = [dict(r) for r in cursor.fetchall()]
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        key = f"{str(r.get('option_type') or '').upper()}|{float(r.get('strike') or 0):.0f}"
        groups.setdefault(key, []).append(r)
    merged = 0
    for _key, items in groups.items():
        if len(items) < 2:
            continue
        keep = items[0]
        entry = float(keep.get("entry_ltp") or 0)
        units = int(keep.get("lot_size") or 0)
        lots = int(keep.get("num_lots") or 1)
        mark = float(keep.get("current_ltp") or entry)
        for extra in items[1:]:
            eu = int(extra.get("lot_size") or 0)
            el = int(extra.get("num_lots") or 1)
            ee = float(extra.get("entry_ltp") or 0)
            em = float(extra.get("current_ltp") or ee)
            if eu <= 0:
                continue
            entry = _weighted_avg_entry(entry, units, ee, eu)
            units += eu
            lots += el
            if em > 0:
                mark = em
            cursor.execute(
                """
                UPDATE option_positions
                SET status = 'CLOSED', outcome = 'NET_MERGE', exit_ltp = ?, exit_time = ?, pnl = 0
                WHERE id = ? AND status = 'OPEN'
                """,
                (em or ee, datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"), int(extra["id"])),
            )
            _POSITION_RISK.pop(int(extra["id"]), None)
            merged += 1
        pnl = round((mark - entry) * units, 2) if entry > 0 and units > 0 else 0.0
        cursor.execute(
            """
            UPDATE option_positions
            SET entry_ltp = ?, lot_size = ?, num_lots = ?, current_ltp = ?, pnl = ?
            WHERE id = ?
            """,
            (round(entry, 2), units, max(1, lots), round(mark, 2), pnl, int(keep["id"])),
        )
    return merged


def _init_positions_table():
    """Create option_positions table if not exists."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS option_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        option_type TEXT NOT NULL,
        strike REAL NOT NULL,
        security_id INTEGER DEFAULT 0,
        num_lots INTEGER DEFAULT 1,
        entry_ltp REAL NOT NULL,
        entry_time TEXT NOT NULL,
        current_ltp REAL,
        exit_ltp REAL,
        exit_time TEXT,
        pnl REAL DEFAULT 0,
        status TEXT DEFAULT 'OPEN',
        outcome TEXT,
        trade_mode TEXT DEFAULT 'paper'
    )
    """)
    _ensure_option_positions_schema(cursor)
    conn.commit()
    conn.close()


def _init_live_trade_journal_table():
    with get_db(commit=True) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS live_trade_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT UNIQUE,
                request_tag TEXT DEFAULT '',
                symbol TEXT DEFAULT '',
                option_type TEXT DEFAULT '',
                strike REAL DEFAULT 0,
                security_id TEXT DEFAULT '',
                exchange_segment TEXT DEFAULT '',
                transaction_type TEXT DEFAULT '',
                quantity INTEGER DEFAULT 0,
                lot_size_per_lot INTEGER DEFAULT 0,
                order_type TEXT DEFAULT '',
                product_type TEXT DEFAULT '',
                requested_price REAL DEFAULT 0,
                order_status TEXT DEFAULT '',
                avg_traded_price REAL DEFAULT 0,
                traded_qty INTEGER DEFAULT 0,
                message TEXT DEFAULT '',
                broker_time TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                raw_json TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_live_trade_journal_updated_at ON live_trade_journal(updated_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_live_trade_journal_status ON live_trade_journal(order_status)")

_init_positions_table()
_init_live_trade_journal_table()
try:
    from gann.trade_analytics import init_trade_ledger as _init_trade_ledger

    _init_trade_ledger(DB_PATH)
except Exception as _ledger_err:
    logger.debug(f"trade ledger init skipped: {_ledger_err}")


@app.post("/api/enter-position")
def enter_position(req: EnterPositionReq):
    """Open or average into same-mode net position (broker-style). Never mixes paper/live."""
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
    # Prefer explicit req mode; fall back to global toggle — still never cross books
    trade_mode = _normalize_trade_mode(req.trade_mode or _TRADING_MODE)

    _refresh_kill_switch_state_for_today()
    if trade_mode == "live" and _KILL_SWITCH_ENABLED and _KILL_SWITCH_ACTIVE:
        raise HTTPException(status_code=403, detail=_kill_switch_http_detail())

    tag = "manual_paper" if trade_mode == "paper" else "manual_live"
    ctx = _snapshot_entry_context(req.symbol, tag=tag)
    ctx_json = json.dumps(ctx, default=str)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    _ensure_option_positions_schema(cursor)

    add_units = max(1, int(req.lot_size or 1))
    add_lots = max(1, int(req.num_lots or 1))
    add_entry = float(req.entry_ltp or 0)
    existing = _find_open_net_row(
        cursor,
        symbol=req.symbol,
        option_type=req.option_type,
        strike=float(req.strike or 0),
        trade_mode=trade_mode,
        security_id=int(req.security_id or 0),
    )

    if existing:
        old_units = int(existing.get("lot_size") or 0) or add_units
        old_lots = int(existing.get("num_lots") or 1)
        old_entry = float(existing.get("entry_ltp") or add_entry)
        new_units = old_units + add_units
        new_lots = old_lots + add_lots
        new_entry = _weighted_avg_entry(old_entry, old_units, add_entry, add_units)
        mark = (
            OPTION_LTP_CACHE.get(str(existing.get("security_id") or req.security_id or 0))
            or add_entry
        )
        pnl = round((float(mark) - new_entry) * new_units, 2)
        pos_id = int(existing["id"])
        cursor.execute(
            """
            UPDATE option_positions
            SET entry_ltp = ?, lot_size = ?, num_lots = ?, current_ltp = ?, pnl = ?,
                security_id = CASE WHEN ? > 0 THEN ? ELSE security_id END
            WHERE id = ? AND status = 'OPEN' AND trade_mode = ?
            """,
            (
                round(new_entry, 2), new_units, new_lots, float(mark), pnl,
                int(req.security_id or 0), int(req.security_id or 0),
                pos_id, trade_mode,
            ),
        )
        conn.commit()
        conn.close()
        logger.info(
            f"✓ Position AVERAGED ({trade_mode}): {req.option_type} {req.strike} "
            f"+{add_lots} @ {add_entry} → Avg {new_entry:.2f} x{new_lots} | ID:{pos_id}"
        )
        _register_entry_contract(req.security_id, req.symbol, req.strike, req.option_type, add_entry)
        if _event_loop:
            msg = (
                f"📈 <b>POSITION ADDED</b> ({trade_mode.upper()})\n"
                f"{req.option_type} {req.strike} +{add_lots}\n"
                f"Fill: ₹{add_entry} → Avg: ₹{new_entry:.2f} | Qty: {new_units}"
            )
            asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)
        return {
            "id": pos_id,
            "status": "OPEN",
            "trade_mode": trade_mode,
            "entry_ltp": round(new_entry, 2),
            "lot_size": new_units,
            "num_lots": new_lots,
            "current_ltp": float(mark),
            "pnl": pnl,
            "averaged": True,
            "message": (
                f"{req.option_type} {req.strike} averaged @ {new_entry:.2f} "
                f"(+{add_lots} lots) x{new_lots}"
            ),
        }

    cursor.execute("""
        INSERT INTO option_positions (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status, trade_mode, context_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
    """, (req.symbol.upper(), req.option_type.upper(), req.strike, req.security_id, req.entry_ltp, now_ist, req.entry_ltp, add_units, add_lots, trade_mode, ctx_json))
    pos_id = cursor.lastrowid
    conn.commit()
    conn.close()

    logger.info(f"✓ Position ENTERED ({trade_mode}): {req.option_type} {req.strike} @ {req.entry_ltp} x{add_lots} lots (size:{add_units}) | ID:{pos_id}")

    _register_entry_contract(req.security_id, req.symbol, req.strike, req.option_type, req.entry_ltp)

    if _event_loop:
        msg = f"📈 <b>POSITION ENTERED</b> ({trade_mode.upper()})\n{req.option_type} {req.strike} x{add_lots}\nEntry: ₹{req.entry_ltp} | Size: {add_units}"
        asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

    return {
        "id": pos_id,
        "status": "OPEN",
        "trade_mode": trade_mode,
        "entry_ltp": float(req.entry_ltp),
        "lot_size": add_units,
        "num_lots": add_lots,
        "averaged": False,
        "message": f"{req.option_type} {req.strike} entered @ {req.entry_ltp} x{add_lots}",
    }

@app.post("/api/add-to-position")
def add_to_position(req: AddToPositionReq):
    """Add lots to an existing position with weighted average entry price."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM option_positions WHERE id = ? AND status = 'OPEN'", (req.position_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Position not found or already closed")

    pos = dict(row)
    old_lot_size = pos.get("lot_size") or 1
    old_num_lots = pos.get("num_lots") or 1
    old_entry = pos["entry_ltp"]
    # Derive per-lot size from existing position
    per_lot = old_lot_size / old_num_lots if old_num_lots > 0 else old_lot_size
    # Use live LTP from cache → DB current_ltp → fallback to old entry
    current_ltp = (
        OPTION_LTP_CACHE.get(str(pos.get("security_id", 0)))
        or pos.get("current_ltp")
        or old_entry
    )
    add_qty = max(1, req.add_qty)  # number of lots to add
    add_units = int(per_lot * add_qty)
    new_lot_size = old_lot_size + add_units
    new_num_lots = old_num_lots + add_qty
    # Weighted average entry price (by total units)
    new_entry = (old_entry * old_lot_size + current_ltp * add_units) / new_lot_size
    new_pnl = (current_ltp - new_entry) * new_lot_size

    cursor.execute(
        "UPDATE option_positions SET entry_ltp = ?, lot_size = ?, num_lots = ?, current_ltp = ?, pnl = ? WHERE id = ?",
        (round(new_entry, 2), new_lot_size, new_num_lots, current_ltp, round(new_pnl, 2), req.position_id)
    )
    conn.commit()
    conn.close()

    logger.info(f"✓ Position ADDED: ID:{req.position_id} | +{add_qty} lots @ {current_ltp} | Avg: {new_entry:.2f} | Total: x{new_num_lots}")
    return {
        "id": req.position_id,
        "status": "OPEN",
        "entry_ltp": round(new_entry, 2),
        "lot_size": new_lot_size,
        "num_lots": new_num_lots,
        "current_ltp": current_ltp,
        "pnl": round(new_pnl, 2),
        "message": f"Added {add_qty} lots @ {current_ltp} | Avg entry: {new_entry:.2f} x{new_num_lots}"
    }


def _snapshot_entry_context(symbol: str, *, tag: str = "") -> Dict[str, Any]:
    """Best-effort cockpit/engine snapshot for analytics context_json."""
    try:
        from gann import signal_orchestrator
        from gann.trade_analytics import snapshot_trade_context

        pkt = signal_orchestrator.get_last_packet(str(symbol or "").upper()) or {}
        ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
        return snapshot_trade_context(
            active_engine=str(pkt.get("active_engine") or ck.get("active_engine") or ""),
            cockpit=ck,
            packet=pkt,
            tag=tag,
        )
    except Exception as e:
        logger.debug(f"entry context snapshot skipped: {e}")
        return {"tag": tag, "error": str(e)}


def _attach_exit_analytics(
    pos: Dict[str, Any],
    *,
    outcome: str,
    exit_order_id: str = "",
    exit_ltp: Optional[float] = None,
    exit_time: str = "",
    pnl: Optional[float] = None,
) -> None:
    """Stamp exit order id on position and enrich matching trade_round.

    Paper positions also get a source=paper trade_rounds row.
    """
    try:
        from gann.trade_analytics import attach_context_to_round, record_paper_round

        pid = int(pos.get("id") or 0)
        if pid and exit_order_id:
            with get_db(commit=True) as conn:
                conn.execute(
                    "UPDATE option_positions SET exit_order_id = ? WHERE id = ?",
                    (str(exit_order_id), pid),
                )
        ctx = None
        raw = pos.get("context_json")
        if isinstance(raw, str) and raw.strip():
            try:
                ctx = json.loads(raw)
            except Exception:
                ctx = {"raw": raw}
        elif isinstance(raw, dict):
            ctx = raw

        mode = _normalize_trade_mode(pos.get("trade_mode"))
        if mode == "paper":
            qty = int(pos.get("lot_size") or 0) or max(1, int(pos.get("num_lots") or 1))
            entry = float(pos.get("entry_ltp") or 0)
            xltp = float(exit_ltp if exit_ltp is not None else (pos.get("exit_ltp") or entry))
            xpnl = float(pnl if pnl is not None else (xltp - entry) * qty)
            record_paper_round(
                position_id=pid or None,
                symbol=str(pos.get("symbol") or ""),
                option_type=str(pos.get("option_type") or ""),
                strike=float(pos.get("strike") or 0),
                qty=qty,
                entry_avg=entry,
                exit_avg=xltp,
                entry_time=str(pos.get("entry_time") or ""),
                exit_time=str(exit_time or pos.get("exit_time") or ""),
                realized_pnl=xpnl,
                outcome=str(outcome or ""),
                security_id=str(pos.get("security_id") or ""),
                trading_symbol=str(pos.get("trading_symbol") or ""),
                context=ctx,
                db_path=DB_PATH,
            )
        else:
            attach_context_to_round(
                position_id=pid or None,
                entry_order_id=str(pos.get("entry_order_id") or ""),
                exit_order_id=str(exit_order_id or pos.get("exit_order_id") or ""),
                security_id=str(pos.get("security_id") or ""),
                outcome=str(outcome or ""),
                context=ctx,
                db_path=DB_PATH,
            )
    except Exception as e:
        logger.debug(f"exit analytics attach skipped: {e}")


@app.post("/api/exit-position")
def exit_position(req: ExitPositionReq):
    """Exit a position fully or partially. exit_qty=0 means exit all."""
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Get the position
    cursor.execute("SELECT * FROM option_positions WHERE id = ? AND status = 'OPEN'", (req.position_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Position not found or already closed")

    pos = dict(row)
    # Priority: client live LTP → server WS cache → DB current_ltp → entry_ltp
    exit_ltp = (
        req.exit_ltp
        or OPTION_LTP_CACHE.get(str(pos.get("security_id", 0)))
        or pos.get("current_ltp")
        or pos["entry_ltp"]
    )
    total_num_lots = pos.get("num_lots") or 1
    total_lot_size = pos.get("lot_size") or 1
    per_lot = total_lot_size / total_num_lots if total_num_lots > 0 else total_lot_size
    entry_ltp = pos["entry_ltp"]

    # Determine exit quantity
    exit_qty = req.exit_qty if req.exit_qty > 0 else total_num_lots
    is_full_exit = exit_qty >= total_num_lots

    if is_full_exit:
        # Full exit — close entire position
        pnl = (exit_ltp - entry_ltp) * total_lot_size
        cursor.execute("""
            UPDATE option_positions SET status = 'CLOSED', outcome = 'MANUAL_EXIT',
            exit_ltp = ?, exit_time = ?, pnl = ? WHERE id = ?
        """, (exit_ltp, now_ist, round(pnl, 2), req.position_id))
        conn.commit()
        conn.close()
        _POSITION_RISK.pop(req.position_id, None)  # Clean up risk tracking
        _save_position_risk_state()
        _link_intelligence_trade_outcome(pos, exit_ltp, "MANUAL_EXIT", pnl)
        _attach_exit_analytics(
            pos, outcome="MANUAL_EXIT", exit_ltp=exit_ltp, exit_time=now_ist, pnl=pnl
        )
        logger.info(f"✓ Position FULL EXIT: ID:{req.position_id} | {pos['option_type']} {pos['strike']} x{total_num_lots} | Exit: {exit_ltp} | P&L: ₹{pnl:.2f}")
        if _event_loop:
            emoji = '✅' if pnl >= 0 else '❌'
            msg = f"{emoji} <b>EXIT</b>\n{pos['option_type']} {pos['strike']} x{total_num_lots}\nEntry: ₹{entry_ltp} → Exit: ₹{exit_ltp}\nP&L: ₹{pnl:.2f}"
            asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)
        return {
            "id": req.position_id, "status": "CLOSED", "outcome": "MANUAL_EXIT",
            "exit_price": exit_ltp, "pnl": round(pnl, 2), "lot_size": total_lot_size,
            "num_lots": 0, "exited_lots": total_num_lots, "partial": False
        }
    else:
        # Partial exit — reduce lots, keep position open
        exit_units = int(per_lot * exit_qty)
        remain_lots = total_num_lots - exit_qty
        remain_lot_size = total_lot_size - exit_units
        exited_pnl = (exit_ltp - entry_ltp) * exit_units
        remain_pnl = (exit_ltp - entry_ltp) * remain_lot_size

        cursor.execute("""
            UPDATE option_positions SET lot_size = ?, num_lots = ?, current_ltp = ?, pnl = ? WHERE id = ?
        """, (remain_lot_size, remain_lots, exit_ltp, round(remain_pnl, 2), req.position_id))
        conn.commit()
        conn.close()
        logger.info(f"✓ Position PARTIAL EXIT: ID:{req.position_id} | {pos['option_type']} {pos['strike']} -{exit_qty} lots @ {exit_ltp} | Booked: ₹{exited_pnl:.2f} | Remaining: x{remain_lots}")
        return {
            "id": req.position_id, "status": "OPEN", "outcome": "PARTIAL_EXIT",
            "exit_price": exit_ltp, "pnl": round(exited_pnl, 2), "lot_size": remain_lot_size,
            "num_lots": remain_lots, "exited_lots": exit_qty, "partial": True
        }


@app.get("/api/intelligence/context")
def intelligence_context(
    symbol: str = Query("NIFTY"),
    mode: Optional[str] = Query("live"),
):
    """Sanitized snapshot for external LLMs (paste into ChatGPT / Cursor).

    No secrets. Read-only decision support — never places orders.
    """
    from gann import signal_orchestrator
    from gann.intelligence_context import build_intelligence_context

    sym = str(symbol or "NIFTY").upper()
    trade_mode = _requested_trade_mode(mode)
    pkt = signal_orchestrator.get_last_packet(sym) or {}
    pos = None
    try:
        pos = _get_open_intelligence_position(sym, trade_mode)
    except Exception as exc:
        logger.warning(f"intelligence_context position read failed: {exc}")
    cpr = None
    if isinstance(pkt.get("cpr_rules"), dict):
        cpr = pkt["cpr_rules"]
    elif isinstance(pkt.get("playbook_detail"), dict):
        cpr = {"stage": pkt.get("cpr_stage"), "structure": {}}
    ctx = build_intelligence_context(
        symbol=sym,
        live_signal=pkt if isinstance(pkt, dict) else {},
        decision=None,
        open_position=pos if isinstance(pos, dict) else None,
        cpr_rules=cpr,
    )
    ctx["mode"] = trade_mode
    ctx["available"] = bool(pkt) or bool(pos)
    return ctx


@app.get("/api/active-positions")
def active_positions(symbol: str = Query("NIFTY"), mode: Optional[str] = Query(None)):
    """Return all open positions for a symbol.

    LIVE mode → Dhan positions API only (buyAvg / unrealizedProfit / netQty).
    PAPER mode → local journal.
    """
    trade_mode = _requested_trade_mode(mode)

    if trade_mode == "live" and dhan_order_client is not None:
        try:
            rows = _dhan_open_rows_for_symbol(symbol, force=True)
            return {
                "symbol": symbol.upper(),
                "mode": "live",
                "source": "dhan",
                "positions": rows,
            }
        except Exception as e:
            logger.warning(f"active_positions Dhan fetch failed: {e}")
            raise HTTPException(status_code=502, detail=f"Dhan positions unavailable: {e}")

    with get_db() as conn:
        cursor = conn.cursor()
        _ensure_option_positions_schema(cursor)
        # Collapse duplicate same-strike OPEN rows in this mode only
        try:
            if _consolidate_mode_open_nets(cursor, symbol=symbol, trade_mode=trade_mode):
                conn.commit()
                _save_position_risk_state()
        except Exception as e:
            logger.debug(f"net consolidate skipped: {e}")
        cursor.execute("""
            SELECT id, symbol, option_type, strike, security_id, entry_ltp, entry_time,
                   current_ltp, pnl, status, lot_size, num_lots, trade_mode
            FROM option_positions
            WHERE UPPER(symbol) = ? AND status = 'OPEN' AND trade_mode = ?
            ORDER BY id ASC
        """, (symbol.upper(), trade_mode))
        rows = [dict(r) for r in cursor.fetchall()]

    for row in rows:
        lot = int(row.get("lot_size") or 1)
        if not row.get("num_lots"):
            row["num_lots"] = 1
        entry = float(row.get("entry_ltp") or 0)
        mark = float(row["current_ltp"]) if row.get("current_ltp") is not None else entry
        row["current_ltp"] = mark
        row["entry_ltp"] = entry
        row["avg"] = round(entry, 2)
        row["qty"] = lot
        row["pnl"] = round((mark - entry) * lot, 2) if entry > 0 else 0
        row["source"] = "local"
        row["trade_mode"] = trade_mode

    return {"symbol": symbol.upper(), "mode": trade_mode, "source": "local", "positions": rows}


# ═══════════════════════════════════════════════════════════════════
#  LIVE TRADING API ENDPOINTS
# ═══════════════════════════════════════════════════════════════════

class TradingModeReq(BaseModel):
    mode: str  # "paper" or "live"

class LiveOrderReq(BaseModel):
    security_id: str
    exchange_segment: str = "NSE_FNO"   # NSE_FNO or BSE_FNO
    transaction_type: str = "BUY"        # BUY or SELL
    quantity: int = 75
    order_type: str = "MARKET"           # MARKET or LIMIT
    product_type: str = "INTRA"          # INTRA or CNC
    price: float = 0
    trigger_price: float = 0
    symbol: str = "NIFTY"
    option_type: str = "CE"
    strike: float = 0
    lot_size_per_lot: int = 0
    tag: str = None

class ConfirmFillReq(BaseModel):
    order_id: str
    security_id: str
    symbol: str = "NIFTY"
    option_type: str = "CE"
    strike: float = 0
    fill_price: float = 0
    traded_qty: int = 0
    lot_size_per_lot: int = 0
    exchange_segment: str = "NSE_FNO"

class CancelOrderReq(BaseModel):
    order_id: str


@app.get("/api/trading-mode")
def get_trading_mode():
    """Return current trading mode (paper/live) and whether live client is available."""
    return {
        "mode": _TRADING_MODE,
        "live_available": dhan_order_client is not None,
    }


@app.post("/api/trading-mode")
def set_trading_mode(req: TradingModeReq):
    """Toggle between paper and live trading."""
    global _TRADING_MODE
    mode = req.mode.lower().strip()
    if mode not in ("paper", "live"):
        raise HTTPException(status_code=400, detail="Mode must be 'paper' or 'live'")
    if mode == "live" and dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading unavailable — DhanOrderClient failed to initialize")
    _TRADING_MODE = mode
    _save_trading_mode_state()
    logger.info(f"🔄 Trading mode → {mode.upper()}")
    return {"mode": _TRADING_MODE, "message": f"Switched to {mode.upper()} mode"}


@app.get("/api/live/funds")
def get_live_funds():
    """Fetch available margin/balance from Dhan account."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    return dhan_order_client.get_funds()


class MarginCalcReq(BaseModel):
    security_id: str
    exchange_segment: str = "NSE_FNO"
    transaction_type: str = "BUY"
    quantity: int = 1
    product_type: str = "INTRADAY"
    price: float = 0
    trigger_price: float = 0


@app.post("/api/live/margin")
def post_live_margin(req: MarginCalcReq):
    """Dhan margin calculator for a proposed BUY/SELL (qty = total contracts)."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    if not req.security_id:
        raise HTTPException(status_code=400, detail="security_id required")
    if int(req.quantity or 0) <= 0:
        raise HTTPException(status_code=400, detail="quantity must be > 0")
    if float(req.price or 0) <= 0:
        raise HTTPException(status_code=400, detail="price must be > 0")
    result = dhan_order_client.calculate_margin(
        security_id=str(req.security_id),
        exchange_segment=str(req.exchange_segment or "NSE_FNO"),
        transaction_type=str(req.transaction_type or "BUY"),
        quantity=int(req.quantity),
        product_type=str(req.product_type or "INTRADAY"),
        price=float(req.price),
        trigger_price=float(req.trigger_price or 0),
    )
    return result


def _existing_open_live_position(cursor, *, symbol: str, option_type: str, strike: float, security_id: int):
    """Return id of an already-open live row for this contract, if any.

    SQLite datetime('now') is UTC while entry_time is IST, so a 10-second
    window on datetime('now') never matched and duplicate CE/PE rows slipped in.
    """
    cursor.execute(
        """
        SELECT id FROM option_positions
        WHERE status = 'OPEN' AND trade_mode = 'live'
          AND (
            (security_id IS NOT NULL AND security_id = ?)
            OR (UPPER(symbol) = ? AND UPPER(option_type) = ? AND ABS(strike - ?) < 0.1)
          )
        ORDER BY id DESC
        LIMIT 1
        """,
        (int(security_id or 0), str(symbol or "").upper(), str(option_type or "").upper(), float(strike or 0)),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return int(row[0] if not isinstance(row, sqlite3.Row) else row["id"])


@app.post("/api/live/confirm-fill")
def confirm_fill(req: ConfirmFillReq):
    """
    Called by frontend when _pollOrderStatus detects TRADED after backend returned PENDING.
    Creates the position in DB with actual fill price so P&L tracking starts.
    """
    if _TRADING_MODE != "live":
        raise HTTPException(status_code=400, detail="Not in live mode")

    fill_price = req.fill_price
    if fill_price <= 0:
        raise HTTPException(status_code=400, detail="Invalid fill price")

    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
    lot_size_per_lot = _resolve_order_lot_size(req.symbol, req.security_id, req.lot_size_per_lot)
    num_lots = max(1, req.traded_qty // lot_size_per_lot) if lot_size_per_lot > 0 else 1
    total_qty = req.traded_qty if req.traded_qty > 0 else lot_size_per_lot
    ctx_json = None
    try:
        ctx_json = json.dumps(_snapshot_entry_context(req.symbol, tag="confirm_fill"), default=str)
    except Exception:
        ctx_json = None

    with get_db(commit=True) as conn:
        cursor = conn.cursor()
        _ensure_option_positions_schema(cursor)
        existing_id = _existing_open_live_position(
            cursor,
            symbol=req.symbol,
            option_type=req.option_type,
            strike=req.strike,
            security_id=int(req.security_id),
        )
        if existing_id:
            return {
                "success": True,
                "duplicate": True,
                "position_id": existing_id,
                "message": "Position already exists",
            }

        cursor.execute(
            """INSERT INTO option_positions
               (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp,
                lot_size, num_lots, status, trade_mode, entry_order_id, context_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live', ?, ?)""",
            (req.symbol.upper(), req.option_type.upper(), req.strike,
             int(req.security_id), round(fill_price, 2), now_ist, round(fill_price, 2),
             total_qty, num_lots, str(req.order_id or ""), ctx_json),
        )
        position_id = cursor.lastrowid

    _record_live_trade_journal(
        order_id=req.order_id,
        symbol=req.symbol,
        option_type=req.option_type,
        strike=req.strike,
        security_id=req.security_id,
        exchange_segment=req.exchange_segment,
        transaction_type="BUY",
        quantity=total_qty,
        lot_size_per_lot=lot_size_per_lot,
        order_type="MARKET",
        product_type="INTRA",
        order_status="TRADED",
        avg_traded_price=fill_price,
        traded_qty=total_qty,
        message="Fill confirmed into local position store",
        raw={"position_id": position_id},
    )

    logger.info(f"✅ confirm-fill: {req.option_type} {req.strike} @ ₹{fill_price} | PosID: {position_id} | Order: {req.order_id}")

    _register_entry_contract(req.security_id, req.symbol, req.strike, req.option_type, fill_price)

    return {"success": True, "position_id": position_id, "fill_price": fill_price}


def _set_auto_cockpit_risk(
    position_id: int,
    *,
    sl: float,
    target: float,
    auto_target_exit: bool = True,
) -> Dict[str, Any]:
    """Persist ticket SL/target for an auto-entered live position."""
    pid = int(position_id)
    existing = dict(_POSITION_RISK.get(pid, {}) or {})
    existing.pop("trailing_sl", None)
    existing["sl"] = round(float(sl), 2)
    existing["target"] = round(float(target), 2)
    existing["auto_target_exit"] = bool(auto_target_exit)
    existing["source"] = "auto_cockpit"
    existing["sl_source"] = "auto_cockpit"
    existing["sl_manual"] = False
    existing["sl_updated_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    existing.setdefault("trail_high", existing.get("sl") or 0.0)
    existing.setdefault("pending_high", 0.0)
    existing.setdefault("high_streak", 0)
    existing.setdefault("first_step_done", False)
    existing["trail_armed"] = False
    _POSITION_RISK[pid] = existing
    _save_position_risk_state()
    logger.info(
        f"Auto cockpit risk: Pos {pid} | SL ₹{existing['sl']} | Target ₹{existing['target']} "
        f"| auto_target_exit={auto_target_exit}"
    )
    return existing


def _place_paper_cockpit_order(
    *,
    security_id: str,
    quantity: int,
    symbol: str,
    option_type: str,
    strike: float,
    lot_size_per_lot: int,
    tag: str = "auto_cockpit_paper",
    num_lots: int = 1,
    trade_mode: str = "paper",
    fill_price: float = 0.0,
) -> Dict[str, Any]:
    """Simulate fill into local paper position store (same play-out as live)."""
    ist = IST
    now_ist = datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S")
    lot_unit = max(1, int(lot_size_per_lot or _resolve_order_lot_size(symbol, security_id, 0) or 1))
    lots = max(1, int(num_lots or 1))
    qty = max(int(quantity or 0), lot_unit * lots)
    if qty < lot_unit:
        qty = lot_unit * lots
    fill = float(fill_price or 0)
    if fill <= 0:
        fill = 0.05
    ctx_json = None
    try:
        ctx_json = json.dumps(
            _snapshot_entry_context(symbol, tag=tag or "auto_cockpit_paper"),
            default=str,
        )
    except Exception:
        ctx_json = None
    with get_db(commit=True) as conn:
        cursor = conn.cursor()
        _ensure_option_positions_schema(cursor)
        cursor.execute(
            """INSERT INTO option_positions
               (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp,
                lot_size, num_lots, status, trade_mode, context_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'paper', ?)""",
            (
                str(symbol).upper(),
                str(option_type).upper(),
                float(strike),
                int(security_id) if str(security_id).isdigit() else 0,
                round(fill, 2),
                now_ist,
                round(fill, 2),
                qty,
                lots,
                ctx_json,
            ),
        )
        position_id = cursor.lastrowid
    logger.info(
        f"📄 Paper auto cockpit: {option_type} {strike} @ ₹{fill} x{lots} | PosID:{position_id} | tag={tag}"
    )
    try:
        _register_entry_contract(security_id, symbol, strike, option_type, fill)
    except Exception:
        pass
    return {
        "success": True,
        "order_status": "TRADED",
        "position_id": position_id,
        "fill_price": round(fill, 2),
        "avg_traded_price": round(fill, 2),
        "traded_qty": qty,
        "trade_mode": "paper",
        "order_id": f"paper-{position_id}",
    }


def _await_pending_live_fill(
    result: Dict[str, Any],
    *,
    security_id: str,
    symbol: str,
    option_type: str,
    strike: float,
    quantity: int,
    lot_size_per_lot: int,
    exchange_segment: str,
    max_polls: int = 20,
    interval_sec: float = 0.4,
) -> Dict[str, Any]:
    """Continue polling a PENDING/TRANSIT Dhan order and record option_positions on fill."""
    status = str(result.get("order_status") or "").upper()
    order_id = result.get("order_id")
    if status in ("PENDING", "TRANSIT") and order_id and dhan_order_client is not None:
        for _ in range(max_polls):
            time.sleep(interval_sec)
            st = dhan_order_client.get_order_by_id(str(order_id))
            if not st.get("success"):
                continue
            status = str(st.get("order_status") or status).upper()
            avg = float(st.get("avg_traded_price") or 0)
            traded = int(st.get("traded_qty") or 0)
            result["order_status"] = status
            result["avg_traded_price"] = avg
            result["traded_qty"] = traded
            if status == "TRADED" and not result.get("position_id") and avg > 0:
                confirm = confirm_fill(
                    ConfirmFillReq(
                        order_id=str(order_id),
                        security_id=str(security_id),
                        symbol=str(symbol).upper(),
                        option_type=str(option_type).upper(),
                        strike=float(strike),
                        fill_price=avg,
                        traded_qty=traded or int(quantity),
                        lot_size_per_lot=int(lot_size_per_lot or 0),
                        exchange_segment=exchange_segment,
                    )
                )
                result["position_id"] = confirm.get("position_id")
                result["fill_price"] = avg
                result["success"] = True
                break
            if status == "TRADED" and avg <= 0:
                continue  # wait for avg price
            if status in ("REJECTED", "CANCELLED", "FAILED"):
                break
    return result


def _place_auto_cockpit_order(
    *,
    security_id: str,
    quantity: int,
    symbol: str,
    option_type: str,
    strike: float,
    lot_size_per_lot: int,
    tag: str = "auto_cockpit",
    num_lots: int = 1,
    trade_mode: str = "live",
    fill_price: float = 0.0,
    order_type: str = "LIMIT",
    price: float = 0.0,
) -> Dict[str, Any]:
    """Place LIMIT buy at Gann root (fill_price/price) and poll until filled/rejected.

    MARKET is only used if no positive limit price is provided (should not happen
    on the auto cockpit path).
    """
    if str(trade_mode or "").lower() != "live":
        return _place_paper_cockpit_order(
            security_id=security_id,
            quantity=quantity,
            symbol=symbol,
            option_type=option_type,
            strike=strike,
            lot_size_per_lot=lot_size_per_lot,
            tag=tag or "auto_cockpit_paper",
            num_lots=num_lots,
            trade_mode="paper",
            fill_price=fill_price,
        )
    limit_px = float(price or fill_price or 0)
    otype = str(order_type or "LIMIT").upper()
    if limit_px <= 0:
        # Safety: refuse blind MARKET on auto path — root missing
        logger.warning("Auto cockpit refused MARKET — no Gann root limit price")
        return {
            "success": False,
            "order_status": "FAILED",
            "error": "no_gann_root_limit",
        }
    otype = "LIMIT"
    exch = "BSE_FNO" if str(symbol).upper() == "SENSEX" else "NSE_FNO"
    req = LiveOrderReq(
        security_id=str(security_id),
        exchange_segment=exch,
        transaction_type="BUY",
        quantity=int(quantity),
        order_type=otype,
        product_type="INTRA",
        price=round(limit_px, 2),
        symbol=str(symbol).upper(),
        option_type=str(option_type).upper(),
        strike=float(strike),
        lot_size_per_lot=int(lot_size_per_lot or 0),
        tag=tag,
    )
    result = place_live_order(req)
    status = str(result.get("order_status") or "").upper()
    order_id = result.get("order_id")
    result["requested_price"] = round(limit_px, 2)
    result["order_type"] = otype

    # Extra polls when first response is still working (~20s for LIMIT pullback fill)
    result = _await_pending_live_fill(
        result,
        security_id=str(security_id),
        symbol=str(symbol),
        option_type=str(option_type),
        strike=float(strike),
        quantity=int(quantity),
        lot_size_per_lot=int(lot_size_per_lot or 0),
        exchange_segment=exch,
        max_polls=40,
        interval_sec=0.5,
    )

    if result.get("avg_traded_price") and not result.get("fill_price"):
        result["fill_price"] = result.get("avg_traded_price")
    return result


def _auto_cockpit_buy(
    *,
    symbol: str,
    live_signal: Dict[str, Any],
    oc_data: Optional[Dict[str, Any]] = None,
    has_open_position: bool = False,
) -> Dict[str, Any]:
    """Hook from gann order-blocks: cockpit BUY → paper or live + ticket risk."""
    from gann import a_zone, auto_live_entry

    _refresh_kill_switch_state_for_today()
    if _KILL_SWITCH_ENABLED and _KILL_SWITCH_ACTIVE:
        return {"attempted": False, "reason": "kill_switch"}

    is_live = _TRADING_MODE == "live"
    if is_live and dhan_order_client is None:
        return {"attempted": False, "reason": "no_dhan_client"}

    bal = 0.0
    funds_raw = None
    if dhan_order_client is not None:
        try:
            funds_raw = dhan_order_client.get_funds() or {}
            bal = float(funds_raw.get("available_balance") or 0)
        except Exception:
            bal = 0.0

    # Pre-attach funds snapshot for cockpit strip (even if auto disabled / no BUY)
    try:
        ck = live_signal.get("cockpit") if isinstance(live_signal, dict) else {}
        ticket = (ck or {}).get("ticket") if isinstance(ck, dict) else {}
        cand = (ck or {}).get("candidate") if isinstance(ck, dict) else {}
        premium = float(
            (ticket or {}).get("entry")
            or (ticket or {}).get("mark")
            or ((ck or {}).get("candidate") or {}).get("premium")
            or 0
        )
        lot_size = int((ticket or {}).get("lot_size") or auto_live_entry.default_lot_units(symbol))
        lots = max(1, int((ticket or {}).get("recommended_lots") or 1))
        # #region agent log
        try:
            import json as _json, time as _time
            raw = (funds_raw or {}).get("raw") if isinstance(funds_raw, dict) else None
            with open("/Users/akash/Documents/Nifty-OB/.cursor/debug-d4f40f.log", "a") as _f:
                _f.write(_json.dumps({
                    "sessionId": "d4f40f",
                    "hypothesisId": "B_C_D",
                    "location": "app.py:_auto_cockpit_buy",
                    "message": "pre funds_check inputs",
                    "data": {
                        "symbol": symbol,
                        "trading_mode": _TRADING_MODE,
                        "bal": bal,
                        "premium_used": premium,
                        "ticket_entry": (ticket or {}).get("entry"),
                        "ticket_mark": (ticket or {}).get("mark"),
                        "cand_premium": (cand or {}).get("premium"),
                        "lot_size": lot_size,
                        "lots": lots,
                        "funds_success": (funds_raw or {}).get("success"),
                        "raw_availabelBalance": (raw or {}).get("availabelBalance") if isinstance(raw, dict) else None,
                        "raw_availableBalance": (raw or {}).get("availableBalance") if isinstance(raw, dict) else None,
                        "raw_sodLimit": (raw or {}).get("sodLimit") if isinstance(raw, dict) else None,
                        "raw_keys": list(raw.keys())[:20] if isinstance(raw, dict) else None,
                    },
                    "timestamp": int(_time.time() * 1000),
                }) + "\n")
        except Exception:
            pass
        # #endregion
        funds = a_zone.funds_check(
            available_balance=bal,
            premium_ltp=premium,
            lot_size=lot_size,
            num_lots=lots,
        )
        if isinstance(live_signal, dict):
            live_signal["funds"] = funds
            if isinstance(live_signal.get("cockpit"), dict):
                from gann.cockpit_view import apply_funds_to_cockpit
                apply_funds_to_cockpit(live_signal["cockpit"], funds)
                # #region agent log
                try:
                    import json as _json, time as _time
                    _ck = live_signal["cockpit"]
                    _fr = next((r for r in (_ck.get("rules") or []) if r.get("id") == "funds"), None)
                    with open("/Users/akash/Documents/Nifty-OB/.cursor/debug-d4f40f.log", "a") as _f:
                        _f.write(_json.dumps({
                            "sessionId": "d4f40f",
                            "runId": "post-fix",
                            "hypothesisId": "F_rules",
                            "location": "app.py:_auto_cockpit_buy",
                            "message": "rules after apply_funds",
                            "data": {
                                "funds_ok": funds.get("ok"),
                                "shortfall": funds.get("shortfall"),
                                "rule_ok": (_fr or {}).get("ok"),
                                "rule_detail": (_fr or {}).get("detail"),
                                "decision": _ck.get("decision"),
                                "rules_passed": _ck.get("rules_passed"),
                                "rules_total": _ck.get("rules_total"),
                            },
                            "timestamp": int(_time.time() * 1000),
                        }) + "\n")
                except Exception:
                    pass
                # #endregion
    except Exception:
        funds = None

    out = auto_live_entry.maybe_enter(
        live_signal,
        symbol=symbol,
        oc_data=oc_data,
        has_open_position=has_open_position,
        trading_live=is_live,
        available_balance=bal,
        require_funds=is_live,  # paper always allowed; live blocked if shortfall
        place_order=_place_auto_cockpit_order,
        set_risk=lambda pid, sl, target, auto_target_exit=True: _set_auto_cockpit_risk(
            pid, sl=sl, target=target, auto_target_exit=auto_target_exit
        ),
    )
    # Open-position adaptive actions: trail SL / structure abort flatten
    if has_open_position and isinstance(live_signal, dict):
        open_pos = live_signal.get("open_position") if isinstance(live_signal.get("open_position"), dict) else {}
        chain = live_signal.get("bubble_chain") if isinstance(live_signal.get("bubble_chain"), dict) else {}
        action = str(chain.get("action") or "")
        abort = auto_live_entry.maybe_exit_open(
            live_signal, has_open_position=True
        )
        # Prefer CPR trail advice, else bubble chain trail — ratchet only, never loosen
        trail = float(abort.get("trail_sl") or 0) if isinstance(abort, dict) else 0.0
        if trail <= 0 and chain:
            trail = float(chain.get("trail_sl") or 0)
        if trail > 0 and open_pos.get("id") is not None:
            try:
                pid = int(open_pos.get("id"))
                risk = _POSITION_RISK.get(pid) or {}
                cur_sl = float(risk.get("sl") or open_pos.get("sl") or 0)
                # Only ratchet SL up for long premium; never overwrite a tighter manual SL down
                if trail > cur_sl:
                    _set_auto_cockpit_risk(
                        pid,
                        sl=trail,
                        target=float(risk.get("target") or open_pos.get("target") or 0) or None,
                        auto_target_exit=True,
                    )
                    out = dict(out or {})
                    out["trail_updated"] = trail
            except Exception:
                pass
        if abort.get("abort"):
            out = dict(out or {})
            out["exit_advice"] = abort.get("reason") or action or "reclaim_abort"
            out["exit_advice_detail"] = abort.get("detail") or (
                chain.get("reason") if chain else "spot_reclaim_locked_magnet"
            )
            # Only bubble reclaim / STALL / STRUCTURE may flatten — never CPR magnet_fail
            reason_u = str(abort.get("reason") or "").upper()
            cpr_blocked = reason_u.startswith("MAGNET_FAIL") or "FVG" in reason_u or reason_u.startswith("CPR")
            if (
                abort.get("should_flatten")
                and open_pos.get("id") is not None
                and not cpr_blocked
            ):
                try:
                    pid = int(open_pos["id"])
                    with get_db() as conn:
                        row = conn.execute(
                            "SELECT * FROM option_positions WHERE id = ? AND status = 'OPEN'",
                            (pid,),
                        ).fetchone()
                    if row:
                        pos_row = dict(row)
                        exit_ltp = float(
                            abort.get("current_ltp")
                            or open_pos.get("current_ltp")
                            or pos_row.get("current_ltp")
                            or pos_row.get("entry_ltp")
                            or 0
                        )
                        entry = float(pos_row.get("entry_ltp") or 0)
                        qty = int(pos_row.get("lot_size") or 0)
                        if qty <= 0:
                            qty = max(1, int(pos_row.get("num_lots") or 1)) * int(
                                auto_live_entry.default_lot_units(str(pos_row.get("symbol") or symbol))
                            )
                        pnl = (exit_ltp - entry) * qty
                        outcome = str(abort.get("reason") or "STRUCTURE_ABORT").upper()
                        msg = (
                            f"Structure abort {outcome} {pos_row.get('symbol')} "
                            f"{pos_row.get('option_type')} {pos_row.get('strike')} "
                            f"@ ₹{exit_ltp:.2f} PnL ₹{pnl:.0f}"
                        )
                        fired = _dispatch_managed_exit(pos_row, exit_ltp, pnl, outcome, msg)
                        out["structure_flatten"] = bool(fired)
                        out["structure_flatten_outcome"] = outcome
                        if fired:
                            try:
                                from gann.signal_orchestrator import clear_bubble_session

                                clear_bubble_session(symbol)
                            except Exception:
                                pass
                except Exception as e:
                    logger.warning(f"Structure abort flatten failed for {symbol}: {e}")
                    out["structure_flatten"] = False
                    out["structure_flatten_error"] = str(e)
    if out.get("ok") and out.get("reason") in ("filled", "filled_risk_failed"):
        try:
            from gann.signal_orchestrator import mark_bubble_filled
            mark_bubble_filled(symbol)
            if isinstance(live_signal, dict):
                sq = live_signal.get("square_scalp") if isinstance(live_signal.get("square_scalp"), dict) else {}
                if sq:
                    sq = dict(sq)
                    sq["bubble_filled"] = True
                    live_signal["square_scalp"] = sq
                mb = live_signal.get("move_bubble") if isinstance(live_signal.get("move_bubble"), dict) else {}
                if mb:
                    mb = dict(mb)
                    mb["status"] = "FILLED"
                    mb["active"] = False
                    live_signal["move_bubble"] = mb
                ck = live_signal.get("cockpit") if isinstance(live_signal.get("cockpit"), dict) else {}
                if ck and isinstance(ck.get("bubble"), dict):
                    ck["bubble"] = dict(ck["bubble"])
                    ck["bubble"]["status"] = "FILLED"
                    ck["bubble"]["active"] = False
        except Exception:
            pass
    if funds and "funds" not in out:
        out["funds"] = funds
    if out.get("attempted") or out.get("reason") == "insufficient_funds":
        logger.info(
            f"AUTO_ENTRY {symbol} mode={'live' if is_live else 'paper'}: "
            f"{out.get('reason')} ok={out.get('ok')} {out.get('intent')}"
        )
    return out

@app.post("/api/live/place-order")
def place_live_order(req: LiveOrderReq):
    """
    Place a live order on Dhan → poll status up to 5 times (1s apart) →
    if TRADED, insert into paper DB with actual avg_traded_price as entry_ltp.
    Returns order status, fill price, and position_id (if TRADED).
    """

    if _TRADING_MODE != "live":
        raise HTTPException(status_code=400, detail="Switch to LIVE mode before placing orders")
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    _refresh_kill_switch_state_for_today()
    if _KILL_SWITCH_ENABLED and _KILL_SWITCH_ACTIVE:
        raise HTTPException(status_code=403, detail=_kill_switch_http_detail())

    # Safety: max quantity cap (10 lots of NIFTY = 750)
    if req.quantity > 750:
        raise HTTPException(status_code=400, detail=f"Quantity {req.quantity} exceeds safety cap (750)")

    exch_seg = req.exchange_segment if req.exchange_segment else ("BSE_FNO" if req.symbol.upper() == "SENSEX" else "NSE_FNO")
    requested_order_type = str(req.order_type or "MARKET").upper()
    requested_price = float(req.price or 0)
    if requested_order_type == "LIMIT" and requested_price <= 0:
        raise HTTPException(status_code=400, detail="LIMIT orders require a positive price")
    if requested_order_type != "LIMIT":
        requested_order_type = "MARKET"
        requested_price = 0.0

    # ── Step 1: Place order on Dhan ──
    result = dhan_order_client.place_order(
        security_id=req.security_id,
        exchange_segment=exch_seg,
        transaction_type=req.transaction_type,
        quantity=req.quantity,
        order_type=requested_order_type,
        product_type=req.product_type,
        price=requested_price,
        trigger_price=req.trigger_price,
        tag=req.tag,
    )
    logger.info(f"📤 Live order: {req.transaction_type} {req.option_type} {req.strike} x{req.quantity} | result={result}")

    if not result.get("success"):
        # Order placement itself failed (network, auth, market hours, etc.)
        error_msg = result.get("error", "Order placement failed")
        logger.warning(f"❌ Live order FAILED: {error_msg}")
        _record_live_trade_journal(
            request_tag=req.tag,
            symbol=req.symbol,
            option_type=req.option_type,
            strike=req.strike,
            security_id=req.security_id,
            exchange_segment=exch_seg,
            transaction_type=req.transaction_type,
            quantity=req.quantity,
            lot_size_per_lot=req.lot_size_per_lot,
            order_type=requested_order_type,
            product_type=req.product_type,
            requested_price=requested_price,
            order_status="FAILED",
            message=error_msg,
            raw=result.get("raw"),
        )
        return {
            "success": False,
            "order_status": "FAILED",
            "error": error_msg,
            "raw": result.get("raw"),
        }

    order_id = result.get("order_id")
    if not order_id:
        return {"success": False, "order_status": "FAILED", "error": "No order ID returned by Dhan"}

    # ── Step 2: Quick poll order status before handing off to frontend polling ──
    final_status = "PENDING"
    avg_price = 0.0
    traded_qty = 0
    poll_message = ""

    for attempt in range(3):
        time.sleep(0.4)
        status_resp = dhan_order_client.get_order_by_id(order_id)
        logger.info(f"  📡 Poll #{attempt+1}: order={order_id} → {status_resp.get('order_status')} | avg_price={status_resp.get('avg_traded_price')}")

        if not status_resp.get("success"):
            continue  # Retry on poll failure

        final_status = status_resp.get("order_status", "PENDING")
        avg_price = status_resp.get("avg_traded_price", 0.0)
        traded_qty = status_resp.get("traded_qty", 0)
        poll_message = status_resp.get("message", "")

        if final_status in ("TRADED", "REJECTED", "CANCELLED"):
            break  # Definitive status — stop polling

    # Do NOT auto-cancel LIMIT here. Cancelling after ~1s lied to the UI
    # (toast CANCELLED) while Dhan could still fill / leave a live working order.
    # PENDING/TRANSIT → frontend keeps polling real broker status.

    # ── Step 3: Handle final status ──
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
    position_id = None
    merged_into_existing = False

    if final_status == "TRADED" and req.transaction_type.upper() == "BUY":
        # Order filled — insert position with ACTUAL fill price.
        # Never stamp entry_ltp=0 for MARKET (breaks P&L / SL); hand off to FE poll.
        fill_price = avg_price if avg_price > 0 else requested_price
        if fill_price <= 0:
            logger.warning(
                f"LIVE TRADED but avg_traded_price=0 for order {order_id} — keeping PENDING for confirm-fill"
            )
            final_status = "PENDING"
        else:
            lot_size_per_lot = _resolve_order_lot_size(req.symbol, req.security_id, req.lot_size_per_lot)
            fill_qty = int(traded_qty or req.quantity or 0)
            num_lots = max(1, fill_qty // lot_size_per_lot) if lot_size_per_lot > 0 else 1

            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            existing_id = _existing_open_live_position(
                cursor,
                symbol=req.symbol,
                option_type=req.option_type,
                strike=req.strike,
                security_id=int(req.security_id),
            )
            if existing_id:
                cursor.execute(
                    "SELECT entry_ltp, lot_size, num_lots FROM option_positions WHERE id = ?",
                    (existing_id,),
                )
                prev = cursor.fetchone()
                prev_entry = float(prev[0] or 0) if prev else 0.0
                prev_qty = int(prev[1] or 0) if prev else 0
                prev_lots = int(prev[2] or 1) if prev else 1
                # Idempotent: same size already booked near this fill → do not double
                if (
                    prev_qty > 0
                    and fill_qty > 0
                    and prev_qty == fill_qty
                    and abs(prev_entry - fill_price) <= max(0.5, fill_price * 0.02)
                ):
                    conn.commit()
                    conn.close()
                    position_id = existing_id
                    merged_into_existing = False
                    logger.info(
                        f"✅ LIVE TRADED duplicate skipped: {req.option_type} {req.strike} "
                        f"already qty={prev_qty} @ ₹{prev_entry} PosID {existing_id}"
                    )
                else:
                    new_qty = prev_qty + fill_qty
                    if new_qty > 0 and prev_qty > 0 and fill_price > 0:
                        new_avg = round(((prev_entry * prev_qty) + (fill_price * fill_qty)) / new_qty, 2)
                    else:
                        new_avg = round(fill_price, 2) if fill_price > 0 else prev_entry
                    new_lots = prev_lots + num_lots
                    cursor.execute(
                        """
                        UPDATE option_positions
                        SET entry_ltp = ?, lot_size = ?, num_lots = ?, current_ltp = ?, pnl = 0
                        WHERE id = ? AND status = 'OPEN'
                        """,
                        (new_avg, new_qty, new_lots, round(fill_price, 2), existing_id),
                    )
                    conn.commit()
                    conn.close()
                    position_id = existing_id
                    merged_into_existing = True
                    logger.info(
                        f"✅ LIVE TRADED add-to-open: {req.option_type} {req.strike} "
                        f"+{fill_qty} @ ₹{fill_price} → PosID {existing_id} qty={new_qty} avg=₹{new_avg}"
                    )
            else:
                cursor.execute("""
                    INSERT INTO option_positions (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status, trade_mode)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live')
                """, (req.symbol.upper(), req.option_type.upper(), req.strike, int(req.security_id),
                      round(fill_price, 2), now_ist, round(fill_price, 2), fill_qty or req.quantity, num_lots))
                position_id = cursor.lastrowid
                conn.commit()
                conn.close()
                logger.info(f"✅ LIVE TRADED: {req.option_type} {req.strike} @ ₹{fill_price} x{fill_qty} | PosID: {position_id}")

                # Subscribe security_id for live WS ticks
                _register_entry_contract(req.security_id, req.symbol, req.strike, req.option_type, fill_price)

                # Telegram notification
                if _event_loop:
                    msg = f"🟢 <b>LIVE TRADED</b>\n{req.option_type} {req.strike} x{num_lots}\nFill: ₹{fill_price} | Qty: {fill_qty}\nOrder: {order_id}"
                    asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

    elif final_status == "TRADED" and req.transaction_type.upper() == "SELL":
        # SELL order filled — handled by /api/live/exit-order, but log anyway
        fill_price = avg_price if avg_price > 0 else req.price
        logger.info(f"✅ LIVE SELL TRADED: {req.option_type} {req.strike} @ ₹{fill_price} x{traded_qty}")
        if _event_loop:
            msg = f"🔴 <b>LIVE SELL TRADED</b>\n{req.option_type} {req.strike} | Exit: ₹{fill_price} x{traded_qty}\nOrder: {order_id}"
            asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

    elif final_status == "REJECTED":
        logger.warning(f"❌ LIVE REJECTED: {req.option_type} {req.strike} | Reason: {poll_message}")
        if _event_loop:
            msg = f"❌ <b>LIVE REJECTED</b>\n{req.option_type} {req.strike}\nReason: {poll_message}"
            asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

    elif final_status in ("PENDING", "TRANSIT"):
        logger.info(
            f"⏳ LIVE {final_status}: {req.option_type} {req.strike} | "
            f"Order {order_id} still working — frontend will poll (no auto-cancel)"
        )

    _record_live_trade_journal(
        order_id=order_id,
        request_tag=req.tag,
        symbol=req.symbol,
        option_type=req.option_type,
        strike=req.strike,
        security_id=req.security_id,
        exchange_segment=exch_seg,
        transaction_type=req.transaction_type,
        quantity=req.quantity,
        lot_size_per_lot=req.lot_size_per_lot,
        order_type=requested_order_type,
        product_type=req.product_type,
        requested_price=requested_price,
        order_status=final_status,
        avg_traded_price=avg_price,
        traded_qty=traded_qty,
        message=poll_message or f"Order {final_status}",
        raw=result.get("raw"),
    )

    return {
        "success": final_status == "TRADED",
        "order_id": order_id,
        "order_status": final_status,
        "avg_traded_price": avg_price,
        "traded_qty": traded_qty,
        "position_id": position_id,
        "merged_into_existing": merged_into_existing,
        "message": poll_message or f"Order {final_status}",
        "transaction_type": req.transaction_type,
        "order_type": requested_order_type,
        "requested_price": requested_price,
        "symbol": req.symbol,
        "option_type": req.option_type,
        "strike": req.strike,
        "quantity": req.quantity,
    }


# ── Order Status Polling (for frontend to check PENDING orders) ──
@app.get("/api/live/order-status/{order_id}")
def get_live_order_status(order_id: str):
    """Poll a specific order's status from Dhan. Used for PENDING order tracking."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    resp = dhan_order_client.get_order_by_id(order_id)
    if resp.get("success"):
        raw = resp.get("raw") or {}
        _record_live_trade_journal(
            order_id=order_id,
            security_id=resp.get("security_id"),
            exchange_segment=resp.get("exchange_segment"),
            transaction_type=resp.get("transaction_type"),
            quantity=resp.get("quantity"),
            order_type=resp.get("order_type"),
            product_type=resp.get("product_type"),
            requested_price=resp.get("price"),
            order_status=resp.get("order_status"),
            avg_traded_price=resp.get("avg_traded_price"),
            traded_qty=resp.get("traded_qty"),
            message=resp.get("message"),
            broker_time=raw.get("updateTime") or raw.get("exchangeTime") or raw.get("createTime"),
            raw=raw,
        )
    return resp


# ── Live Exit Order ──
class LiveExitReq(BaseModel):
    position_id: int
    security_id: str
    exchange_segment: str = "NSE_FNO"
    quantity: int = 75
    symbol: str = "NIFTY"
    option_type: str = "CE"
    strike: float = 0
    exit_qty: int = 0  # 0 = exit all lots
    order_type: str = "MARKET"
    price: float = 0


@app.post("/api/live/exit-order")
def live_exit_order(req: LiveExitReq):
    return _execute_live_exit_order(req, True)


def _execute_live_exit_order(
    req: LiveExitReq,
    enforce_mode: bool = True,
    request_tag: Optional[str] = None,
    journal_message: Optional[str] = None,
    claim: bool = True,
):
    """
    Place a SELL order on Dhan → poll until TRADED → close paper position with actual fill price.
    This ensures P&L uses real exit price, not stale LTP.

    Exits are claimed per position so the SL worker, a manual exit click and the
    kill switch can never submit two SELL orders for the same holding. Pass
    claim=False when the caller already holds the claim.
    """

    if enforce_mode and _TRADING_MODE != "live":
        raise HTTPException(status_code=400, detail="Switch to LIVE mode")
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")

    if claim and not _claim_exit(int(req.position_id)):
        logger.warning(f"Exit already in flight for position {req.position_id} — ignoring duplicate")
        return {
            "success": False,
            "order_status": "IN_FLIGHT",
            "error": "An exit is already being submitted for this position",
        }
    try:
        return _execute_live_exit_order_locked(req, request_tag, journal_message)
    finally:
        if claim:
            _release_exit(int(req.position_id))


def _execute_live_exit_order_locked(
    req: LiveExitReq,
    request_tag: Optional[str] = None,
    journal_message: Optional[str] = None,
):
    """Exit body — only ever entered while the position's exit claim is held."""
    resolved_request_tag = request_tag or f"exit_{req.position_id}"

    # Get position from DB
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM option_positions WHERE id = ? AND status = 'OPEN' AND trade_mode = 'live'", (req.position_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Position not found or already closed")
    pos = dict(row)
    conn.close()

    total_num_lots = pos.get("num_lots") or 1
    total_lot_size = pos.get("lot_size") or 1
    per_lot = total_lot_size / total_num_lots if total_num_lots > 0 else total_lot_size
    entry_ltp = pos["entry_ltp"]

    # Determine sell quantity — open qty only (never 2×); cap to broker when known
    exit_lots = req.exit_qty if req.exit_qty > 0 else total_num_lots
    is_full_exit = exit_lots >= total_num_lots
    sell_qty = _resolve_exit_sell_qty(
        lot_size=int(total_lot_size or 0),
        num_lots=int(total_num_lots or 1),
        symbol=str(req.symbol or pos.get("symbol") or "NIFTY"),
        security_id=str(req.security_id or pos.get("security_id") or ""),
        exit_lots=int(exit_lots or 0),
    )
    if sell_qty <= 0:
        raise HTTPException(status_code=400, detail="No open quantity to exit")
    # Keep per_lot consistent for partial bookkeeping below
    per_lot = sell_qty / exit_lots if exit_lots > 0 else sell_qty

    exch_seg = req.exchange_segment if req.exchange_segment else ("BSE_FNO" if req.symbol.upper() == "SENSEX" else "NSE_FNO")
    requested_order_type = str(req.order_type or "MARKET").upper()
    requested_price = float(req.price or 0)
    if requested_order_type == "LIMIT" and requested_price <= 0:
        raise HTTPException(status_code=400, detail="LIMIT exits require a positive price")
    if requested_order_type != "LIMIT":
        requested_order_type = "MARKET"
        requested_price = 0.0

    # ── Step 1: Place SELL order on Dhan ──
    result = dhan_order_client.place_order(
        security_id=req.security_id,
        exchange_segment=exch_seg,
        transaction_type="SELL",
        quantity=sell_qty,
        order_type=requested_order_type,
        product_type="INTRA",
        price=requested_price,
        tag=f"exit_{req.position_id}",
    )
    logger.info(f"📤 Live SELL: {req.option_type} {req.strike} x{sell_qty} | result={result}")

    if not result.get("success"):
        _record_live_trade_journal(
            request_tag=resolved_request_tag,
            symbol=req.symbol,
            option_type=req.option_type,
            strike=req.strike,
            security_id=req.security_id,
            exchange_segment=exch_seg,
            transaction_type="SELL",
            quantity=sell_qty,
            lot_size_per_lot=int(per_lot or 0),
            order_type=requested_order_type,
            product_type="INTRA",
            requested_price=requested_price,
            order_status="FAILED",
            message=journal_message or result.get("error", "SELL order failed"),
            raw=result.get("raw"),
        )
        return {"success": False, "order_status": "FAILED", "error": result.get("error", "SELL order failed")}

    order_id = result.get("order_id")
    if not order_id:
        return {"success": False, "order_status": "FAILED", "error": "No order ID for SELL"}

    # ── Step 2: Poll for SELL fill ──
    final_status = "PENDING"
    avg_price = 0.0
    status_resp: Dict[str, Any] = {}
    for attempt in range(5):
        time.sleep(1)
        status_resp = dhan_order_client.get_order_by_id(order_id)
        logger.info(f"  📡 SELL Poll #{attempt+1}: {order_id} → {status_resp.get('order_status')} | avg={status_resp.get('avg_traded_price')}")
        if not status_resp.get("success"):
            continue
        final_status = status_resp.get("order_status", "PENDING")
        avg_price = status_resp.get("avg_traded_price", 0.0)
        if final_status in ("TRADED", "REJECTED", "CANCELLED"):
            break

    # Do NOT auto-cancel LIMIT exits after a short poll — same CANCELLED-vs-fill race as entries.
    # PENDING/TRANSIT is returned so the frontend can keep polling Dhan.

    if final_status != "TRADED":
        _record_live_trade_journal(
            order_id=order_id,
            request_tag=resolved_request_tag,
            symbol=req.symbol,
            option_type=req.option_type,
            strike=req.strike,
            security_id=req.security_id,
            exchange_segment=exch_seg,
            transaction_type="SELL",
            quantity=sell_qty,
            lot_size_per_lot=int(per_lot or 0),
            order_type=requested_order_type,
            product_type="INTRA",
            requested_price=requested_price,
            order_status=final_status,
            avg_traded_price=avg_price,
            traded_qty=status_resp.get("traded_qty", 0) if isinstance(status_resp, dict) else 0,
            message=journal_message or (status_resp.get("message", "") if isinstance(status_resp, dict) else "") or f"SELL {final_status}",
            raw=status_resp.get("raw") if isinstance(status_resp, dict) else None,
        )
        return {
            "success": False,
            "order_id": order_id,
            "order_status": final_status,
            "message": journal_message
            or (status_resp.get("message", "") if isinstance(status_resp, dict) else "")
            or f"SELL still {final_status} — polling",
            "error": f"SELL order {final_status}" + (f": {status_resp.get('message', '')}" if final_status == "REJECTED" else ""),
            "order_type": requested_order_type,
        }

    # ── Step 3: SELL traded — close paper position with actual fill price ──
    exit_price = avg_price if avg_price > 0 else (OPTION_LTP_CACHE.get(str(req.security_id)) or pos.get("current_ltp") or entry_ltp)
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    if is_full_exit:
        pnl = (exit_price - entry_ltp) * total_lot_size
        cursor.execute("""
            UPDATE option_positions SET status = 'CLOSED', outcome = 'LIVE_EXIT',
            exit_ltp = ?, exit_time = ?, pnl = ? WHERE id = ? AND status = 'OPEN'
        """, (exit_price, now_ist, round(pnl, 2), req.position_id))
        conn.commit()
        conn.close()
        _POSITION_RISK.pop(req.position_id, None)
        _save_position_risk_state()
        if not str(resolved_request_tag or "").startswith("auto_"):
            _link_intelligence_trade_outcome(
                {**pos, "id": req.position_id},
                exit_price,
                "LIVE_EXIT",
                pnl,
            )
        logger.info(f"✅ LIVE EXIT TRADED: {req.option_type} {req.strike} | Entry: {entry_ltp} → Exit: {exit_price} | P&L: ₹{pnl:.2f}")

        if _event_loop:
            emoji = '✅' if pnl >= 0 else '❌'
            msg = f"{emoji} <b>LIVE EXIT</b>\n{req.option_type} {req.strike}\nEntry: ₹{entry_ltp} → Exit: ₹{exit_price}\nP&L: ₹{pnl:.2f}"
            asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

        _record_live_trade_journal(
            order_id=order_id,
            request_tag=resolved_request_tag,
            symbol=req.symbol,
            option_type=req.option_type,
            strike=req.strike,
            security_id=req.security_id,
            exchange_segment=exch_seg,
            transaction_type="SELL",
            quantity=sell_qty,
            lot_size_per_lot=int(per_lot or 0),
            order_type=requested_order_type,
            product_type="INTRA",
            requested_price=requested_price,
            order_status="TRADED",
            avg_traded_price=exit_price,
            traded_qty=sell_qty,
            message=journal_message or "Live exit filled",
            raw={"position_id": req.position_id, "partial": False},
        )

        return {
            "success": True, "order_id": order_id, "order_status": "TRADED",
            "exit_price": round(exit_price, 2), "pnl": round(pnl, 2),
            "lot_size": total_lot_size, "num_lots": 0,
            "exited_lots": total_num_lots, "partial": False,
        }
    else:
        exit_units = int(per_lot * exit_lots)
        remain_lots = total_num_lots - exit_lots
        remain_lot_size = total_lot_size - exit_units
        exited_pnl = (exit_price - entry_ltp) * exit_units

        cursor.execute("""
            UPDATE option_positions SET lot_size = ?, num_lots = ?, current_ltp = ?, pnl = ? WHERE id = ?
        """, (remain_lot_size, remain_lots, exit_price, round((exit_price - entry_ltp) * remain_lot_size, 2), req.position_id))
        conn.commit()
        conn.close()
        logger.info(f"✅ LIVE PARTIAL EXIT: {req.option_type} {req.strike} -{exit_lots} lots @ {exit_price} | Booked: ₹{exited_pnl:.2f}")

        _record_live_trade_journal(
            order_id=order_id,
            request_tag=resolved_request_tag,
            symbol=req.symbol,
            option_type=req.option_type,
            strike=req.strike,
            security_id=req.security_id,
            exchange_segment=exch_seg,
            transaction_type="SELL",
            quantity=sell_qty,
            lot_size_per_lot=int(per_lot or 0),
            order_type=requested_order_type,
            product_type="INTRA",
            requested_price=requested_price,
            order_status="TRADED",
            avg_traded_price=exit_price,
            traded_qty=sell_qty,
            message=journal_message or "Live partial exit filled",
            raw={"position_id": req.position_id, "partial": True, "remaining_lots": remain_lots},
        )

        return {
            "success": True, "order_id": order_id, "order_status": "TRADED",
            "exit_price": round(exit_price, 2), "pnl": round(exited_pnl, 2),
            "lot_size": remain_lot_size, "num_lots": remain_lots,
            "exited_lots": exit_lots, "partial": True,
        }


@app.get("/api/live/trade-journal")
def get_live_trade_journal(limit: int = Query(30, ge=1, le=200)):
    return {"journal": _get_live_trade_journal_rows(limit)}


@app.get("/api/live/orders")
def get_live_orders():
    """Fetch today's orders from Dhan."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    return dhan_order_client.get_orders()


@app.post("/api/live/cancel-order")
def cancel_live_order(req: CancelOrderReq):
    """Cancel a pending live order."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    return dhan_order_client.cancel_order(req.order_id)


@app.get("/api/live/positions")
def get_live_positions():
    """Fetch live positions from Dhan account and sync local OPEN/SL state."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    sync = _sync_live_positions_with_broker(force=True)
    snapshot = _get_live_positions_snapshot(force=False)
    return {
        **snapshot,
        "sync": sync,
    }


@app.post("/api/live/sync")
def sync_live_with_dhan():
    """Force full reconcile: import Dhan opens, close local ghosts, clear orphan SL."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    # Bust cache so we read fresh broker book
    _LIVE_POSITIONS_CACHE["ts"] = 0.0
    result = _sync_live_positions_with_broker(force=True)
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error") or "Dhan sync failed")
    return result


@app.post("/api/live/sync-trades")
def sync_live_trades():
    """Force ingest Dhan trade book → trade_fills / trade_rounds."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    out = _reconcile_trade_ledger(force=True)
    if not out.get("success"):
        raise HTTPException(status_code=502, detail=out.get("error") or "Trade sync failed")
    return out


class ResetAnalyticsReq(BaseModel):
    confirm: str
    keep_live_journal: bool = True
    force: bool = False
    scope: str = "paper"


@app.post("/api/admin/reset-analytics")
def admin_reset_analytics(req: ResetAnalyticsReq):
    """Backup DB then purge paper positions + journals (paper scope by default)."""
    from gann.trade_analytics import reset_analytics

    try:
        out = reset_analytics(
            confirm=req.confirm,
            keep_live_journal=bool(req.keep_live_journal),
            force=bool(req.force),
            scope=str(req.scope or "paper"),
            db_path=DB_PATH,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    # Reload in-memory risk after trim
    try:
        _load_position_risk_state()
    except Exception:
        pass
    return out


@app.get("/api/trader-journal")
def get_trader_journal(mode: Optional[str] = Query(None)):
    """Unified Trader Journal: paper (local @ 10k) or live (Dhan)."""
    trade_mode = _requested_trade_mode(mode)
    if trade_mode == "live":
        if dhan_order_client is None:
            raise HTTPException(status_code=503, detail="Live trading not available")
        _LIVE_POSITIONS_CACHE["ts"] = 0.0
        payload = _build_live_trader_journal(force=True)
        if not payload.get("success"):
            raise HTTPException(status_code=502, detail=payload.get("error") or "Journal unavailable")
        payload["mode"] = "live"
        return payload
    payload = _build_paper_trader_journal()
    return payload


@app.get("/api/analytics/trades")
def analytics_trades(
    symbol: Optional[str] = Query(None),
    option_type: Optional[str] = Query(None),
    outcome: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    engine: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    from gann.trade_analytics import list_rounds

    rows = list_rounds(
        symbol=symbol,
        option_type=option_type,
        outcome=outcome,
        date_from=date_from,
        date_to=date_to,
        engine=engine,
        source=source,
        limit=limit,
        offset=offset,
        db_path=DB_PATH,
    )
    return {"trades": rows, "count": len(rows), "source": source or "trade_rounds"}


@app.get("/api/analytics/summary")
def analytics_summary(
    symbol: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
):
    from gann.trade_analytics import summary_from_rounds

    return summary_from_rounds(
        symbol=symbol,
        date_from=date_from,
        date_to=date_to,
        source=source,
        db_path=DB_PATH,
    )


@app.get("/api/analytics/fills")
def analytics_fills(
    symbol: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    from gann.trade_analytics import list_fills

    rows = list_fills(
        symbol=symbol, source=source, limit=limit, offset=offset, db_path=DB_PATH
    )
    return {"fills": rows, "count": len(rows), "source": source or "trade_fills"}


@app.get("/api/analytics/export.csv")
def analytics_export_csv(
    symbol: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
):
    from fastapi.responses import PlainTextResponse
    from gann.trade_analytics import export_rounds_csv

    csv_text = export_rounds_csv(
        symbol=symbol,
        date_from=date_from,
        date_to=date_to,
        source=source,
        db_path=DB_PATH,
    )
    return PlainTextResponse(
        csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=trade_rounds.csv"},
    )


@app.get("/api/live/journal")
def get_live_trader_journal():
    """Dhan-sourced Trader's Diary (legacy alias → trader-journal?mode=live)."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    _LIVE_POSITIONS_CACHE["ts"] = 0.0
    payload = _build_live_trader_journal(force=True)
    if not payload.get("success"):
        raise HTTPException(status_code=502, detail=payload.get("error") or "Journal unavailable")
    return payload


@app.get("/api/live/trades")
def get_live_trades():
    """Fetch today's trade book from Dhan."""
    if dhan_order_client is None:
        raise HTTPException(status_code=503, detail="Live trading not available")
    return dhan_order_client.get_trades()


class IndexBracketArmReq(BaseModel):
    symbol: str = "NIFTY"
    direction: str = "AUTO"
    entry_price: float
    target_price: float
    sl_price: float
    num_lots: int = 1
    trade_mode: Optional[str] = None
    spot_hint: Optional[float] = 0.0


class IndexBracketUpdateReq(BaseModel):
    symbol: str = "NIFTY"
    target_price: Optional[float] = None
    sl_price: Optional[float] = None


class IndexBracketCancelReq(BaseModel):
    symbol: str = "NIFTY"


def _ensure_index_brackets_table(conn: sqlite3.Connection) -> None:
    """Create the index_brackets table idempotently on any SQLite handle."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS index_brackets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            entry_price REAL NOT NULL,
            target_price REAL NOT NULL,
            sl_price REAL NOT NULL,
            trigger_condition TEXT NOT NULL,
            spot_at_arm REAL DEFAULT 0,
            num_lots INTEGER DEFAULT 1,
            trade_mode TEXT DEFAULT 'paper',
            status TEXT DEFAULT 'ARMED',
            position_id INTEGER,
            option_strike REAL,
            security_id INTEGER DEFAULT 0,
            lot_size INTEGER DEFAULT 0,
            entry_premium REAL DEFAULT 0,
            error_message TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            triggered_at TEXT,
            closed_at TEXT,
            outcome TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_index_brackets_status ON index_brackets(symbol, status)")


def _validate_index_bracket_levels(
    direction: str, entry_price: float, target_price: float, sl_price: float
) -> str:
    """Validate and resolve CE (Long) vs PE (Short) bracket geometry."""
    if entry_price <= 0 or target_price <= 0 or sl_price <= 0:
        raise HTTPException(status_code=400, detail="Entry, Target, and SL must all be positive index levels")
    dir_u = str(direction or "AUTO").strip().upper()
    if dir_u in ("", "AUTO"):
        if sl_price < entry_price < target_price:
            return "CE"
        if target_price < entry_price < sl_price:
            return "PE"
        raise HTTPException(
            status_code=400,
            detail="Invalid bracket: CE needs SL < Entry < Target; PE needs Target < Entry < SL",
        )
    if dir_u == "CE":
        if not (sl_price < entry_price < target_price):
            raise HTTPException(status_code=400, detail="CE setup requires SL < Entry < Target")
        return "CE"
    if dir_u == "PE":
        if not (target_price < entry_price < sl_price):
            raise HTTPException(status_code=400, detail="PE setup requires Target < Entry < SL")
        return "PE"
    raise HTTPException(status_code=400, detail=f"Unsupported bracket direction: {direction}")


def _determine_index_trigger_condition(entry_price: float, reference_spot: float) -> str:
    """Classify entry trigger as IMMEDIATE, ABOVE (breakout), or BELOW (pullback/breakdown)."""
    if abs(float(entry_price) - float(reference_spot)) <= 1.0:
        return "IMMEDIATE"
    return "ABOVE" if float(entry_price) > float(reference_spot) else "BELOW"


def _resolve_atm_option_contract(symbol: str, option_type: str, live_spot: float) -> Dict[str, Any]:
    """Resolve current ATM option strike, security_id, lot unit, and quote from Dhan chain."""
    symbol_u = str(symbol or "NIFTY").upper()
    opt_u = str(option_type or "CE").upper()
    oc_cfg = _OC_UNDERLYING.get(symbol_u)
    if not oc_cfg:
        raise RuntimeError(f"Unsupported symbol: {symbol_u}")

    expiry = _get_nearest_expiry(symbol_u)
    if not expiry:
        raise RuntimeError(f"No active expiry available for {symbol_u}")

    raw = dhan_client.get_option_chain(
        underlying_scrip=oc_cfg["scrip"],
        underlying_seg=oc_cfg["seg"],
        expiry=expiry,
    )
    oc_data = (raw or {}).get("data", {}).get("oc", {}) or {}
    strike_round = float(oc_cfg.get("strike_round") or 50)
    chain_spot = float((raw or {}).get("data", {}).get("last_price") or 0.0)
    ref_spot = float(live_spot or 0.0) or chain_spot
    if ref_spot <= 0:
        raise RuntimeError(f"No live spot available to compute ATM strike for {symbol_u}")

    all_strikes = sorted(float(k) for k in oc_data.keys())
    if not all_strikes:
        raise RuntimeError(f"Option chain returned 0 strikes for {symbol_u} {expiry}")

    atm_strike = round(ref_spot / strike_round) * strike_round
    if atm_strike not in all_strikes:
        atm_strike = min(all_strikes, key=lambda s: abs(s - atm_strike))

    sd = _get_strike_data(oc_data, atm_strike)
    leg = sd.get("ce" if opt_u == "CE" else "pe", {}) or {}
    sec_id = int(leg.get("security_id") or 0)
    if sec_id <= 0:
        raise RuntimeError(f"Missing security_id for {symbol_u} {opt_u} {atm_strike}")

    live_opt_ltp = OPTION_LTP_CACHE.get(str(sec_id))
    ltp = float(live_opt_ltp) if live_opt_ltp not in (None, "", 0) else float(leg.get("last_price") or leg.get("ltp") or 0.0)
    lot_unit = _resolve_order_lot_size(symbol_u, sec_id, 0)

    return {
        "symbol": symbol_u,
        "option_type": opt_u,
        "strike": float(atm_strike),
        "security_id": sec_id,
        "lot_unit": int(lot_unit),
        "ltp": round(float(ltp), 2),
        "expiry": expiry,
    }


def _execute_index_bracket_entry_sync(bracket_id: int, live_spot: float) -> Dict[str, Any]:
    """Claim an ARMED index bracket and immediately execute ATM option BUY without prompts."""
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_index_brackets_table(conn)
        row = conn.execute("SELECT * FROM index_brackets WHERE id = ?", (bracket_id,)).fetchone()
        if not row or str(row["status"]).upper() != "ARMED":
            return {"executed": False, "reason": "not_armed"}
        bracket = dict(row)
        conn.execute(
            "UPDATE index_brackets SET status = 'TRIGGERING', triggered_at = ? WHERE id = ? AND status = 'ARMED'",
            (now_ist, bracket_id),
        )
        conn.commit()
    finally:
        conn.close()

    symbol_u = str(bracket["symbol"]).upper()
    direction_u = str(bracket["direction"]).upper()
    trade_mode = _normalize_trade_mode(bracket.get("trade_mode") or _TRADING_MODE)
    num_lots = max(1, int(bracket.get("num_lots") or 1))

    try:
        _refresh_kill_switch_state_for_today()
        if trade_mode == "live" and _KILL_SWITCH_ENABLED and _KILL_SWITCH_ACTIVE:
            raise RuntimeError("Kill switch active — live entry blocked")

        contract = _resolve_atm_option_contract(symbol_u, direction_u, live_spot)
        total_qty = int(contract["lot_unit"]) * num_lots

        if trade_mode == "live":
            if _TRADING_MODE != "live":
                raise RuntimeError("Dashboard switched out of LIVE mode before trigger")
            if dhan_order_client is None:
                raise RuntimeError("DhanOrderClient unavailable for live execution")
            if total_qty > 750:
                raise RuntimeError(f"Quantity {total_qty} exceeds safety cap (750)")
            exch_seg = "BSE_FNO" if symbol_u == "SENSEX" else "NSE_FNO"
            live_req = LiveOrderReq(
                security_id=str(contract["security_id"]),
                exchange_segment=exch_seg,
                transaction_type="BUY",
                quantity=total_qty,
                order_type="MARKET",
                product_type="INTRA",
                price=0.0,
                symbol=symbol_u,
                option_type=direction_u,
                strike=float(contract["strike"]),
                lot_size_per_lot=int(contract["lot_unit"]),
                tag=f"idx_bracket_{bracket_id}",
            )
            order_res = place_live_order(live_req)
            order_res = _await_pending_live_fill(
                order_res,
                security_id=str(contract["security_id"]),
                symbol=symbol_u,
                option_type=direction_u,
                strike=float(contract["strike"]),
                quantity=total_qty,
                lot_size_per_lot=int(contract["lot_unit"]),
                exchange_segment=exch_seg,
                max_polls=20,
                interval_sec=0.4,
            )
            status_u = str(order_res.get("order_status") or "").upper()
            if status_u != "TRADED" or not order_res.get("position_id"):
                raise RuntimeError(
                    order_res.get("error")
                    or order_res.get("message")
                    or f"Live ATM order ended with status {status_u or 'UNKNOWN'}"
                )
            pos_id = int(order_res["position_id"])
            fill_price = float(order_res.get("avg_traded_price") or contract["ltp"] or 0.0)
        else:
            fill_ltp = float(contract["ltp"] or 0.0) or 100.0
            paper_res = _place_paper_cockpit_order(
                security_id=str(contract["security_id"]),
                quantity=total_qty,
                symbol=symbol_u,
                option_type=direction_u,
                strike=float(contract["strike"]),
                lot_size_per_lot=int(contract["lot_unit"]),
                tag=f"idx_bracket_{bracket_id}",
                num_lots=num_lots,
                trade_mode="paper",
                fill_price=fill_ltp,
            )
            pos_id = int(paper_res["position_id"])
            fill_price = float(paper_res.get("fill_price") or fill_ltp)

        _POSITION_RISK[pos_id] = {
            "sl_source": "index_bracket",
            "index_bracket_id": int(bracket_id),
            "auto_target_exit": False,
            "trail_armed": False,
        }
        _save_position_risk_state()

        with _TICK_EXTREMES_LOCK:
            _INDEX_TICK_EXTREMES.pop(symbol_u, None)
        with sqlite3.connect(DB_PATH) as upd_conn:
            _ensure_index_brackets_table(upd_conn)
            upd_conn.execute(
                """
                UPDATE index_brackets
                SET status = 'OPEN', position_id = ?, option_strike = ?,
                    security_id = ?, lot_size = ?, entry_premium = ?, error_message = ''
                WHERE id = ?
                """,
                (
                    pos_id,
                    float(contract["strike"]),
                    int(contract["security_id"]),
                    int(total_qty),
                    round(float(fill_price), 2),
                    bracket_id,
                ),
            )
            upd_conn.commit()

        logger.info(
            f"🎯 INDEX BRACKET TRIGGERED [{trade_mode.upper()}]: {symbol_u} Spot {live_spot:.2f} "
            f"→ BUY {direction_u} {contract['strike']} ATM @ ₹{fill_price:.2f} x{num_lots} (PosID {pos_id})"
        )
        if _event_loop:
            tg_msg = (
                f"🎯 <b>INDEX BRACKET EXECUTED</b> ({trade_mode.upper()})\n"
                f"{symbol_u} Spot: {live_spot:.2f} → BUY <b>{direction_u} {int(contract['strike'])} ATM</b> x{num_lots}\n"
                f"Option Fill: ₹{fill_price:.2f}\n"
                f"Index Entry: {bracket['entry_price']:.1f} | Target: {bracket['target_price']:.1f} | SL: {bracket['sl_price']:.1f}"
            )
            asyncio.run_coroutine_threadsafe(_send_telegram(tg_msg), _event_loop)
            asyncio.run_coroutine_threadsafe(
                _broadcast_alert(
                    "INDEX_ENTRY_TRIGGERED",
                    pos_id,
                    {"option_type": direction_u, "strike": float(contract["strike"])},
                    float(fill_price),
                    0.0,
                ),
                _event_loop,
            )
        return {"executed": True, "position_id": pos_id, "strike": contract["strike"], "fill_price": fill_price}
    except Exception as exc:
        err_txt = str(getattr(exc, "detail", None) or exc)
        logger.error(f"Index bracket #{bracket_id} execution failed: {err_txt}")
        with sqlite3.connect(DB_PATH) as err_conn:
            _ensure_index_brackets_table(err_conn)
            err_conn.execute(
                "UPDATE index_brackets SET status = 'FAILED', error_message = ?, closed_at = ? WHERE id = ?",
                (err_txt[:400], datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"), bracket_id),
            )
            err_conn.commit()
        return {"executed": False, "error": err_txt}


async def _run_index_bracket_entry(bracket_id: int, live_spot: float) -> None:
    try:
        await asyncio.to_thread(_execute_index_bracket_entry_sync, bracket_id, live_spot)
    finally:
        _release_index_bracket(bracket_id)


async def _evaluate_index_brackets() -> None:
    """Evaluate ARMED entries and OPEN index-driven Target/SL exits on fresh index ticks."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_index_brackets_table(conn)
        rows = conn.execute(
            "SELECT * FROM index_brackets WHERE status IN ('ARMED', 'OPEN')"
        ).fetchall()
        if not rows:
            return

        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
        symbol_ranges: Dict[str, tuple[float, float, Optional[float], bool]] = {}
        for r in rows:
            br = dict(r)
            bracket_id = int(br["id"])
            symbol_u = str(br["symbol"]).upper()
            status_u = str(br["status"]).upper()
            direction_u = str(br["direction"]).upper()
            entry_px = float(br["entry_price"])
            target_px = float(br["target_price"])
            sl_px = float(br["sl_price"])

            if symbol_u not in symbol_ranges:
                spot, tick_age = _index_quote(symbol_u)
                fresh = spot is not None and _is_fresh_quote(tick_age, max(_TICK_STALE_SECONDS, 10.0))
                if fresh and spot is not None:
                    low_tick, high_tick = _pop_tick_extreme(_INDEX_TICK_EXTREMES, symbol_u, float(spot))
                else:
                    low_tick, high_tick = (0.0, 0.0)
                symbol_ranges[symbol_u] = (low_tick, high_tick, spot, fresh)
            low_tick, high_tick, spot, fresh = symbol_ranges[symbol_u]

            if status_u == "ARMED":
                if not fresh or spot is None:
                    continue
                cond = str(br.get("trigger_condition") or "ABOVE").upper()
                triggered = (
                    cond == "IMMEDIATE"
                    or (cond == "ABOVE" and high_tick >= entry_px)
                    or (cond == "BELOW" and low_tick <= entry_px)
                )
                trigger_spot = (
                    high_tick if cond == "ABOVE" else (low_tick if cond == "BELOW" else float(spot))
                )
                if triggered and _claim_index_bracket(bracket_id):
                    asyncio.create_task(_run_index_bracket_entry(bracket_id, trigger_spot))
                continue

            if status_u == "OPEN":
                pos_id = br.get("position_id")
                if not pos_id:
                    continue
                pos_row_raw = conn.execute(
                    "SELECT * FROM option_positions WHERE id = ?",
                    (int(pos_id),),
                ).fetchone()
                if not pos_row_raw or str(pos_row_raw["status"]).upper() != "OPEN":
                    outcome_txt = str(pos_row_raw["outcome"]) if pos_row_raw and pos_row_raw["outcome"] else "POSITION_CLOSED"
                    conn.execute(
                        "UPDATE index_brackets SET status = 'CLOSED', outcome = ?, closed_at = ? WHERE id = ?",
                        (outcome_txt, now_ist, bracket_id),
                    )
                    conn.commit()
                    continue

                if not fresh or spot is None:
                    continue

                pos_row = dict(pos_row_raw)
                if _exit_in_flight(int(pos_id)):
                    continue

                hit_outcome = None
                hit_spot = float(spot)
                if direction_u == "CE":
                    if high_tick >= target_px:
                        hit_outcome = "INDEX_TARGET_HIT"
                        hit_spot = high_tick
                    elif low_tick <= sl_px:
                        hit_outcome = "INDEX_SL_HIT"
                        hit_spot = low_tick
                else:
                    if low_tick <= target_px:
                        hit_outcome = "INDEX_TARGET_HIT"
                        hit_spot = low_tick
                    elif high_tick >= sl_px:
                        hit_outcome = "INDEX_SL_HIT"
                        hit_spot = high_tick

                if not hit_outcome:
                    continue

                sec_id = str(pos_row.get("security_id") or "")
                opt_ltp, _ = _option_quote(sec_id) if sec_id else (None, None)
                exit_ltp = float(opt_ltp or pos_row.get("current_ltp") or pos_row.get("entry_ltp") or 0.0)
                entry_opt = float(pos_row.get("entry_ltp") or 0.0)
                lot_size = int(pos_row.get("lot_size") or 1)
                pnl = round((exit_ltp - entry_opt) * lot_size, 2)
                emoji = "🎯" if hit_outcome == "INDEX_TARGET_HIT" else "⛔"
                msg = (
                    f"{emoji} <b>{hit_outcome.replace('_', ' ')}</b>\n"
                    f"{symbol_u} Spot: {hit_spot:.2f} | {pos_row['option_type']} {pos_row['strike']} x{pos_row.get('num_lots') or 1}\n"
                    f"Option Exit: ₹{exit_ltp:.2f} | P&L: ₹{pnl:.2f}"
                )
                if _dispatch_managed_exit(pos_row, exit_ltp, pnl, hit_outcome, msg):
                    conn.execute(
                        "UPDATE index_brackets SET status = 'CLOSED', outcome = ?, closed_at = ? WHERE id = ?",
                        (hit_outcome, now_ist, bracket_id),
                    )
                    conn.commit()
    finally:
        conn.close()


@app.get("/api/index-bracket/status")
def get_index_bracket_status(symbol: str = Query("NIFTY")):
    """Return active (ARMED/TRIGGERING/OPEN) index bracket for symbol, if any."""
    symbol_u = str(symbol or "NIFTY").upper()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_index_brackets_table(conn)
        with _TICK_EXTREMES_LOCK:
            _INDEX_TICK_EXTREMES.pop(symbol_u, None)
        row = conn.execute(
            """
            SELECT * FROM index_brackets
            WHERE symbol = ? AND status IN ('ARMED', 'TRIGGERING', 'OPEN')
            ORDER BY id DESC LIMIT 1
            """,
            (symbol_u,),
        ).fetchone()
        return {"symbol": symbol_u, "bracket": dict(row) if row else None}


@app.post("/api/index-bracket/arm")
async def arm_index_bracket(req: IndexBracketArmReq):
    """Validate and arm an Index Entry/Target/SL bracket for automatic ATM option execution."""
    symbol_u = str(req.symbol or "NIFTY").upper()
    if symbol_u not in _OC_UNDERLYING:
        raise HTTPException(status_code=400, detail=f"Unsupported symbol: {symbol_u}")

    direction_u = _validate_index_bracket_levels(req.direction, req.entry_price, req.target_price, req.sl_price)
    num_lots = max(1, min(100, int(req.num_lots or 1)))
    trade_mode = _normalize_trade_mode(req.trade_mode or _TRADING_MODE)

    _refresh_kill_switch_state_for_today()
    if trade_mode == "live" and _KILL_SWITCH_ENABLED and _KILL_SWITCH_ACTIVE:
        raise HTTPException(status_code=403, detail=_kill_switch_http_detail())

    live_spot, _ = _index_quote(symbol_u)
    ref_spot = float(live_spot or req.spot_hint or 0.0)
    if ref_spot <= 0:
        raise HTTPException(status_code=400, detail=f"Live spot price unavailable for {symbol_u}")

    trigger_cond = _determine_index_trigger_condition(req.entry_price, ref_spot)
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_index_brackets_table(conn)
        with _TICK_EXTREMES_LOCK:
            _INDEX_TICK_EXTREMES.pop(symbol_u, None)
        open_row = conn.execute(
            "SELECT id FROM index_brackets WHERE symbol = ? AND status IN ('TRIGGERING', 'OPEN') LIMIT 1",
            (symbol_u,),
        ).fetchone()
        if open_row:
            raise HTTPException(
                status_code=409,
                detail=f"{symbol_u} already has an OPEN index bracket (#{open_row['id']}) — exit it first",
            )
        conn.execute(
            "UPDATE index_brackets SET status = 'CANCELLED', closed_at = ? WHERE symbol = ? AND status = 'ARMED'",
            (now_ist, symbol_u),
        )
        cur = conn.execute(
            """
            INSERT INTO index_brackets
              (symbol, direction, entry_price, target_price, sl_price, trigger_condition,
               spot_at_arm, num_lots, trade_mode, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ARMED', ?)
            """,
            (
                symbol_u,
                direction_u,
                round(float(req.entry_price), 2),
                round(float(req.target_price), 2),
                round(float(req.sl_price), 2),
                trigger_cond,
                round(ref_spot, 2),
                num_lots,
                trade_mode,
                now_ist,
            ),
        )
        bracket_id = int(cur.lastrowid)
        conn.commit()

    if trigger_cond == "IMMEDIATE":
        await asyncio.to_thread(_execute_index_bracket_entry_sync, bracket_id, ref_spot)

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM index_brackets WHERE id = ?", (bracket_id,)).fetchone()
        bracket_dict = dict(row) if row else None
        if bracket_dict and str(bracket_dict.get("status")).upper() == "FAILED":
            raise HTTPException(status_code=400, detail=bracket_dict.get("error_message") or "Immediate ATM execution failed")
        return {"success": True, "bracket": bracket_dict}


@app.post("/api/index-bracket/update-levels")
def update_index_bracket_levels(req: IndexBracketUpdateReq):
    """Update Target and/or SL levels on an active ARMED or OPEN index bracket."""
    symbol_u = str(req.symbol or "NIFTY").upper()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        _ensure_index_brackets_table(conn)
        with _TICK_EXTREMES_LOCK:
            _INDEX_TICK_EXTREMES.pop(symbol_u, None)
        row = conn.execute(
            """
            SELECT * FROM index_brackets
            WHERE symbol = ? AND status IN ('ARMED', 'OPEN')
            ORDER BY id DESC LIMIT 1
            """,
            (symbol_u,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"No active index bracket found for {symbol_u}")

        br = dict(row)
        new_target = round(float(req.target_price), 2) if req.target_price is not None else float(br["target_price"])
        new_sl = round(float(req.sl_price), 2) if req.sl_price is not None else float(br["sl_price"])
        _validate_index_bracket_levels(br["direction"], float(br["entry_price"]), new_target, new_sl)

        conn.execute(
            "UPDATE index_brackets SET target_price = ?, sl_price = ? WHERE id = ?",
            (new_target, new_sl, int(br["id"])),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM index_brackets WHERE id = ?", (int(br["id"]),)).fetchone()
        return {"success": True, "bracket": dict(updated)}


@app.post("/api/index-bracket/cancel")
def cancel_index_bracket(req: IndexBracketCancelReq):
    """Cancel any ARMED (not yet filled) index bracket for symbol."""
    symbol_u = str(req.symbol or "NIFTY").upper()
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(DB_PATH) as conn:
        _ensure_index_brackets_table(conn)
        cur = conn.execute(
            "UPDATE index_brackets SET status = 'CANCELLED', closed_at = ? WHERE symbol = ? AND status = 'ARMED'",
            (now_ist, symbol_u),
        )
        conn.commit()
        return {"success": True, "cancelled": int(cur.rowcount or 0)}


@app.websocket("/ws/stream")
async def ws_stream(websocket: WebSocket):
    symbol = websocket.query_params.get("symbol", "NIFTY").upper()
    await stream_hub.register(symbol, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning(f"WS error for {symbol}: {e}")
    finally:
        stream_hub.unregister(symbol, websocket)
