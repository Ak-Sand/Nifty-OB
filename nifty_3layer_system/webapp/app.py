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
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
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
_oc_sec_id_meta: Dict[str, dict] = {}              # security_id → {strike, type, symbol}
_oc_ws_clients: Set[WebSocket] = set()             # option-stream WS clients
_oc_subscribed_ids: set = set()                    # currently subscribed option security IDs
_oc_pending_subscribe: Optional[dict] = None       # pending subscription request
_oc_focus_sec_ids_by_symbol: Dict[str, Set[str]] = {}  # symbol -> explicitly pinned MMM strike security IDs

# ── Risk Management State ──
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
_TRAILING_SL_PCT: float = 0.25     # Once armed, lock 25% of the favorable move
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
_EXIT_CLAIMS_LOCK = threading.Lock()
# posId → monotonic time before which a failed exit must not be retried
_EXIT_RETRY_AFTER: Dict[int, float] = {}


def _claim_exit(pos_id: int) -> bool:
    """Reserve a position for exit. Returns False when an exit is already running."""
    with _EXIT_CLAIMS_LOCK:
        if pos_id in _EXIT_CLAIMS:
            return False
        _EXIT_CLAIMS.add(pos_id)
        return True


def _release_exit(pos_id: int) -> None:
    with _EXIT_CLAIMS_LOCK:
        _EXIT_CLAIMS.discard(pos_id)


def _exit_in_flight(pos_id: int) -> bool:
    with _EXIT_CLAIMS_LOCK:
        return pos_id in _EXIT_CLAIMS


def _record_option_tick(sec_id: str, ltp: float) -> None:
    """Store the latest option premium together with its receipt time."""
    try:
        price = float(ltp)
    except (TypeError, ValueError):
        return
    if price <= 0:
        return
    OPTION_LTP_CACHE[sec_id] = price
    OPTION_TICK_TS[sec_id] = time.monotonic()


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

# ── Lot size lookup from Dhan security master ──
_LOT_SIZE_MAP: Dict[str, int] = {}  # security_id (str) → lot_size


def _normalize_trade_mode(mode: Optional[str]) -> str:
    return "live" if str(mode or "").strip().lower() == "live" else "paper"


def _requested_trade_mode(mode: Optional[str] = None) -> str:
    return _normalize_trade_mode(mode if mode is not None else _TRADING_MODE)


def _default_symbol_lot_size(symbol: str) -> int:
    return {
        "NIFTY": 75,
        "BANKNIFTY": 30,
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


async def _start_dhan_stream():
    """Connect to Dhan WebSocket with auto-reconnect on disconnect/error."""
    global _dhan_ws
    config = DhanConfig.from_env()

    def on_tick(tick: TickData):
        sec_id = str(tick.security_id)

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

        # ── Index ticks (existing) ──
        symbol = SECURITY_ID_TO_SYMBOL.get(sec_id)
        if not symbol:
            return
        payload = {
            "symbol": symbol,
            "ltp": tick.ltp,
            "timestamp": tick.timestamp.isoformat(),
        }
        asyncio.create_task(stream_hub.broadcast(symbol, payload))

    def on_depth(depth):
        """Feed market depth into order book feature extractor."""
        try:
            ob_feature_extractor.update_depth(
                bids=depth.bids if depth.bids else [],
                asks=depth.asks if depth.asks else []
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
                    await _dhan_ws.subscribe_depth(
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
    - If LTP >= Target → auto-exit (Target hit)
    - Trailing: the single canonical `sl` ratchets up as price moves in favor
    - Time-based exit: auto-close if position held > _TIME_EXIT_MINUTES with flat P&L

    Deliberately free of broker calls (the kill switch runs in
    `_broker_reconcile_worker`) so the stop check keeps a steady 1s cadence.

    Trailing and exits only act on ticks newer than _TICK_STALE_SECONDS; a stale
    or missing feed freezes the stop instead of firing on an old price.
    """
    ist = IST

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
                        msg = (f"⏱️ <b>TIME EXIT</b> ({int(elapsed_min)}m)\n"
                               f"{row['option_type']} {row['strike']} x{row['num_lots'] or 1}\n"
                               f"Entry: ₹{entry} → Exit: ₹{ltp}\nP&L: ₹{pnl:.2f}")
                        _dispatch_managed_exit(row, ltp, pnl, "TIME_EXIT", msg)
                        continue
                except Exception:
                    pass  # entry_time parsing issue — skip time check

            if not risk:
                continue  # No SL/Target set for this position

            # ── One canonical stop: protective below entry, profit lock above ──
            sl = risk.get("sl")
            target = risk.get("target")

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

            # ── Check SL hit ──
            # The active stop may sit above entry (locked profit) — still valid.
            if sl and float(ltp) <= float(sl):
                pnl = round((float(ltp) - float(entry)) * lot_size, 2)
                msg = (f"⛔ <b>SL HIT</b>\n{row['option_type']} {row['strike']} x{row['num_lots'] or 1}\n"
                       f"Entry: ₹{entry} → Exit: ₹{ltp}\nP&L: ₹{pnl:.2f}")
                _dispatch_managed_exit(row, float(ltp), pnl, "SL_HIT", msg)
                continue

            # ── Check Target hit ──
            if target and ltp >= target:
                pnl = round((ltp - entry) * lot_size, 2)
                msg = (f"🎯 <b>TARGET HIT</b>\n{row['option_type']} {row['strike']} x{row['num_lots'] or 1}\n"
                       f"Entry: ₹{entry} → Exit: ₹{ltp}\nP&L: ₹{pnl:.2f}")
                _dispatch_managed_exit(row, ltp, pnl, "TARGET_HIT", msg)
                continue


async def _auto_exit_position(pos_id: int, exit_ltp: float, pnl: float, outcome: str):
    """Close a position automatically (SL/Target hit)."""
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("""
            UPDATE option_positions SET status = 'CLOSED', outcome = ?,
            exit_ltp = ?, exit_time = ?, pnl = ? WHERE id = ? AND status = 'OPEN'
        """, (outcome, exit_ltp, now_ist, pnl, pos_id))
        conn.commit()
        conn.close()
        # Clean up risk tracking
        _POSITION_RISK.pop(pos_id, None)
        _save_position_risk_state()
        logger.info(f"✓ AUTO EXIT [{outcome}]: ID:{pos_id} | Exit: {exit_ltp} | P&L: ₹{pnl}")
    except Exception as e:
        logger.error(f"Auto exit error for pos {pos_id}: {e}")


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

    req = LiveExitReq(
        position_id=pos_id,
        security_id=str(pos_row.get("security_id") or ""),
        exchange_segment="BSE_FNO" if str(pos_row.get("symbol") or "").upper() == "SENSEX" else "NSE_FNO",
        quantity=int(pos_row.get("lot_size") or 0),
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
        logger.error(f"Live auto exit failed for pos {pos_id}: {result}")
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
        "kill_switch_active": _KILL_SWITCH_ACTIVE,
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

    return {
        "success": True,
        "closed": closed,
        "imported": imported,
        "broker_open": len(_broker_open_security_ids(broker_positions)),
        "broker_rows": len(broker_positions),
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

    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "success": True,
        "source": "dhan",
        "verified": True,
        "as_of": now_ist,
        "trade_date": _today_ist_date(),
        "sync": sync,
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
        },
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "past_trades": past_trades[:100],
        "orders": orders[:50],
        "errors": {
            "positions": None if pos_resp.get("success") else pos_resp.get("error"),
            "trades": None if trades_resp.get("success") else trades_resp.get("error"),
            "orders": None if orders_resp.get("success") else orders_resp.get("error"),
        },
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


_init_gann_premium_history_table()


@app.on_event("startup")
async def startup_event():
    global _event_loop
    _event_loop = asyncio.get_event_loop()
    _load_kill_switch_state()  # Restore kill switch state from previous session
    _load_trading_mode_state()  # Keep LIVE/PAPER across restarts
    _load_position_risk_state()  # Keep SL/target for open positions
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
    # Register Gann router state providers
    _gann_register_state(
        get_gann_seeds=lambda: _GANN_SEEDS,
        get_gann_breakeven=lambda: _GANN_BREAKEVEN,
        get_option_ltp_cache=lambda: OPTION_LTP_CACHE,
        get_oc_sec_id_meta=lambda: _oc_sec_id_meta,
        get_premium_snapshot_fn=_get_gann_premium_snapshot,
        get_premium_history_fn=_get_gann_premium_history,
        fetch_candles_fn=_fetch_candles,
        fetch_first_session_close_fn=_fetch_first_session_close,
        dhan_client_ref=dhan_client,
        oc_underlying=_OC_UNDERLYING,
        get_nearest_expiry_fn=_get_nearest_expiry,
        get_today_str_fn=lambda: datetime.now(IST).strftime("%Y-%m-%d"),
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
    """Background task: refresh news every 10 minutes, send Telegram for high-impact."""
    global _NEWS_ALERTED_URLS
    await asyncio.sleep(15)  # Let other services start first
    agent = get_news_agent()
    logger.info("[News Worker] Started — refreshing every 10 minutes")
    while True:
        try:
            new_high_impact = await asyncio.get_event_loop().run_in_executor(
                None, agent._refresh
            )
            # Consolidated Telegram digest for new high-impact news
            if new_high_impact:
                unsent = [item for item in new_high_impact if item.url not in _NEWS_ALERTED_URLS]
                if unsent:
                    for item in unsent:
                        _NEWS_ALERTED_URLS.add(item.url)

                    # Build single consolidated message
                    mood = agent._calculate_mood()
                    mood_emoji = "🟢" if mood["label"] == "BULLISH" else "🔴" if mood["label"] == "BEARISH" else "⚪"
                    lines = [
                        f"📰 <b>Market News Digest</b>",
                        f"",
                        f"{mood_emoji} <b>Sentiment: {mood['label']} ({mood['score']:+.2f})</b>",
                        f"🟢 {mood['bullish_pct']}% Bull  ⚪ {mood['neutral_pct']}% Neutral  🔴 {mood['bearish_pct']}% Bear",
                        f"⚡ {mood['high_impact_count']} high-impact headlines",
                        f"",
                        f"<b>Key Headlines:</b>",
                    ]
                    for i, item in enumerate(unsent[:6], 1):
                        s_emoji = "🟢" if item.sentiment == "BULLISH" else "🔴" if item.sentiment == "BEARISH" else "⚪"
                        lines.append(f"{i}. {s_emoji} {item.title}")
                        lines.append(f"   <i>{item.source} · {item.published}</i>")

                    asyncio.create_task(_send_telegram("\n".join(lines)))

                # Keep alerted URLs bounded (last 200)
                if len(_NEWS_ALERTED_URLS) > 200:
                    _NEWS_ALERTED_URLS = set(list(_NEWS_ALERTED_URLS)[-100:])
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

    if "trail_high" not in existing:
        existing["trail_high"] = entry
    _POSITION_RISK[req.position_id] = existing
    _save_position_risk_state()

    logger.info(
        f"Risk set: ID:{req.position_id} | SL:{existing.get('sl')} "
        f"({existing.get('sl_source')}) | Target:{existing.get('target')} | "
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
    logger.info(f"✓ Trailing SL: {_TRAILING_SL_PCT*100:.0f}%")
    return {"trailing_sl_pct": _TRAILING_SL_PCT}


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
                # Prefer broker closed book for "today recent"; keep local for continuity
                if broker_recent:
                    recent = broker_recent[:20]

        today_total_closed = today["total"] or 0

        return {
            "mode": trade_mode,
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
                "best_trade": round(overall["best_trade"] or 0, 2),
                "worst_trade": round(overall["worst_trade"] or 0, 2),
                "avg_duration_mins": round(perf_row.get('avg_duration_mins') or 0, 1),
            },
            "performance": {
                "avg_win": round(avg_win, 2),
                "avg_loss": round(avg_loss, 2),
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
    for period in [20, 50, 200]:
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
    ]:
        try:
            cursor.execute(f"ALTER TABLE option_positions ADD COLUMN {col} {ddl}")
        except Exception:
            pass
    cursor.execute("UPDATE option_positions SET trade_mode = 'live' WHERE (trade_mode IS NULL OR TRIM(trade_mode) = '' OR trade_mode = 'paper') AND outcome = 'LIVE_EXIT'")
    cursor.execute("UPDATE option_positions SET trade_mode = 'paper' WHERE trade_mode IS NULL OR TRIM(trade_mode) = ''")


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


@app.post("/api/enter-position")
def enter_position(req: EnterPositionReq):
    """Log a new option position entry (internal tracking only)."""
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
    trade_mode = _normalize_trade_mode(req.trade_mode)

    _refresh_kill_switch_state_for_today()
    if trade_mode == "live" and _KILL_SWITCH_ACTIVE:
        raise HTTPException(status_code=403, detail=_kill_switch_http_detail())

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    _ensure_option_positions_schema(cursor)

    cursor.execute("""
        INSERT INTO option_positions (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status, trade_mode)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
    """, (req.symbol.upper(), req.option_type.upper(), req.strike, req.security_id, req.entry_ltp, now_ist, req.entry_ltp, req.lot_size, req.num_lots, trade_mode))
    pos_id = cursor.lastrowid
    conn.commit()
    conn.close()

    logger.info(f"✓ Position ENTERED: {req.option_type} {req.strike} @ {req.entry_ltp} x{req.num_lots} lots (size:{req.lot_size}) | ID:{pos_id}")

    # Ensure this position's security_id is subscribed on Dhan WS for live ticks
    _register_entry_contract(req.security_id, req.symbol, req.strike, req.option_type, req.entry_ltp)

    # Send Telegram notification for new entry
    if _event_loop:
        msg = f"📈 <b>POSITION ENTERED</b>\n{req.option_type} {req.strike} x{req.num_lots}\nEntry: ₹{req.entry_ltp} | Size: {req.lot_size}"
        asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

    return {"id": pos_id, "status": "OPEN", "trade_mode": trade_mode, "lot_size": req.lot_size, "num_lots": req.num_lots, "message": f"{req.option_type} {req.strike} entered @ {req.entry_ltp} x{req.num_lots}"}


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


@app.get("/api/active-positions")
def active_positions(symbol: str = Query("NIFTY"), mode: Optional[str] = Query(None)):
    """Return all open positions for a symbol."""
    trade_mode = _requested_trade_mode(mode)
    def _fetch_open_rows() -> list:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, symbol, option_type, strike, security_id, entry_ltp, entry_time,
                       current_ltp, pnl, status, lot_size, num_lots, trade_mode
                FROM option_positions
                WHERE UPPER(symbol) = ? AND status = 'OPEN' AND trade_mode = ?
                ORDER BY id ASC
            """, (symbol.upper(), trade_mode))
            return [dict(r) for r in cursor.fetchall()]

    rows = _fetch_open_rows()

    if trade_mode == "live" and dhan_order_client is not None:
        try:
            _sync_live_positions_with_broker(force=True)
            rows = _fetch_open_rows()
            live_resp = _get_live_positions_snapshot(force=False)
            if live_resp.get("success"):
                broker_open_sec_ids = _broker_open_security_ids(live_resp.get("positions", []) or [])
                rows = [
                    row for row in rows
                    if not str(row.get("security_id", "") or "").strip()
                    or str(row.get("security_id", "") or "").strip() in broker_open_sec_ids
                ]
        except Exception as e:
            logger.debug(f"active_positions sync skipped: {e}")

    # Update current_ltp and pnl (lot-based) for each position
    for row in rows:
        lot = row.get("lot_size") or 1
        if not row.get("num_lots"):
            row["num_lots"] = 1
        if row["current_ltp"] is not None:
            row["pnl"] = round((row["current_ltp"] - row["entry_ltp"]) * lot, 2)
        else:
            row["pnl"] = 0

    return {"symbol": symbol.upper(), "mode": trade_mode, "positions": rows}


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

    with get_db(commit=True) as conn:
        cursor = conn.cursor()
        # Avoid duplicate — check if order_id already created a position (via tag or recent entry)
        cursor.execute(
            "SELECT id FROM option_positions WHERE security_id = ? AND entry_time = ? AND status = 'OPEN'",
            (int(req.security_id), now_ist),
        )
        # Use a broader recent-duplicate check (within last 10s, same strike+type)
        cursor.execute(
            """SELECT id FROM option_positions
               WHERE security_id = ? AND option_type = ? AND strike = ? AND status = 'OPEN' AND trade_mode = 'live'
               AND entry_time >= datetime('now', '-10 seconds')""",
            (int(req.security_id), req.option_type.upper(), req.strike),
        )
        if cursor.fetchone():
            return {"success": True, "duplicate": True, "message": "Position already exists"}

        cursor.execute(
            """INSERT INTO option_positions
               (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status, trade_mode)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live')""",
            (req.symbol.upper(), req.option_type.upper(), req.strike,
             int(req.security_id), round(fill_price, 2), now_ist, round(fill_price, 2), total_qty, num_lots),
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
    if _KILL_SWITCH_ACTIVE:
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

    if final_status in ("PENDING", "TRANSIT") and requested_order_type == "LIMIT":
        cancel_resp = dhan_order_client.cancel_order(order_id)
        if cancel_resp.get("success"):
            final_status = "CANCELLED"
            poll_message = "Limit order did not fill immediately and was cancelled to avoid slippage"
        else:
            poll_message = cancel_resp.get("error", "Limit order did not fill immediately")

    # ── Step 3: Handle final status ──
    ist = IST
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
    position_id = None

    if final_status == "TRADED" and req.transaction_type.upper() == "BUY":
        # Order filled — insert position with ACTUAL fill price
        fill_price = avg_price if avg_price > 0 else requested_price
        lot_size_per_lot = _resolve_order_lot_size(req.symbol, req.security_id, req.lot_size_per_lot)
        num_lots = max(1, req.quantity // lot_size_per_lot) if lot_size_per_lot > 0 else 1

        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO option_positions (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status, trade_mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live')
        """, (req.symbol.upper(), req.option_type.upper(), req.strike, int(req.security_id),
              round(fill_price, 2), now_ist, round(fill_price, 2), traded_qty or req.quantity, num_lots))
        position_id = cursor.lastrowid
        conn.commit()
        conn.close()

        logger.info(f"✅ LIVE TRADED: {req.option_type} {req.strike} @ ₹{fill_price} x{traded_qty} | PosID: {position_id}")

        # Subscribe security_id for live WS ticks
        _register_entry_contract(req.security_id, req.symbol, req.strike, req.option_type, fill_price)

        # Telegram notification
        if _event_loop:
            msg = f"🟢 <b>LIVE TRADED</b>\n{req.option_type} {req.strike} x{num_lots}\nFill: ₹{fill_price} | Qty: {traded_qty}\nOrder: {order_id}"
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

    elif final_status == "PENDING":
        logger.info(f"⏳ LIVE PENDING: {req.option_type} {req.strike} | Still pending after quick poll. Order: {order_id}")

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
        "message": poll_message or f"Order {final_status}",
        "transaction_type": req.transaction_type,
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

    # Determine sell quantity
    exit_lots = req.exit_qty if req.exit_qty > 0 else total_num_lots
    is_full_exit = exit_lots >= total_num_lots
    sell_qty = total_lot_size if is_full_exit else int(per_lot * exit_lots)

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

    if final_status in ("PENDING", "TRANSIT") and requested_order_type == "LIMIT":
        cancel_resp = dhan_order_client.cancel_order(order_id)
        if cancel_resp.get("success"):
            final_status = "CANCELLED"
            if not isinstance(status_resp, dict):
                status_resp = {}
            status_resp["message"] = "Limit exit did not fill immediately and was cancelled to avoid slippage"
        elif isinstance(status_resp, dict):
            status_resp["message"] = cancel_resp.get("error", status_resp.get("message", ""))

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
            message=journal_message or (status_resp.get("message", "") if isinstance(status_resp, dict) else ""),
            raw=status_resp.get("raw") if isinstance(status_resp, dict) else None,
        )
        return {
            "success": False,
            "order_id": order_id,
            "order_status": final_status,
            "message": journal_message or (status_resp.get("message", "") if isinstance(status_resp, dict) else ""),
            "error": f"SELL order {final_status}" + (f": {status_resp.get('message', '')}" if final_status == "REJECTED" else ""),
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


@app.get("/api/live/journal")
def get_live_trader_journal():
    """Dhan-sourced Trader's Diary: realized/unrealized P&L, closed/open, past trades, orders."""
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
