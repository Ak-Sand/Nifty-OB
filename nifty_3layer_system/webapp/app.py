import sys
from pathlib import Path
from typing import Dict, Optional, Set, Any
from datetime import datetime, timedelta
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
from integrations.option_chain_features import OptionChainFeatures
from integrations.orderbook_features import OrderBookFeatures
from config.instrument_config import InstrumentManager
from ml_models.trading_levels_generator import TradingLevelsGenerator
from ml_models.level_tracker import LevelTracker
from backtesting.engine import BacktestEngine
from ml_models.model_retraining_pipeline import ModelRetrainingPipeline
from services.pattern_analyzer import PatternService
from intelligence.news_agent import get_news_agent, NewsAgent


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


# Initialize clients with error handling
try:
    dhan_client = DhanAPIClient()
    print("DhanAPIClient initialized successfully")
except Exception as e:
    print(f"ERROR: Failed to initialize DhanAPIClient: {e}")
    print(f"DhanAPIClient type: {type(dhan_client)}")
    raise

levels_generator = TradingLevelsGenerator(dhan_client=dhan_client)
level_tracker = LevelTracker(db_path="data/trading_metrics.db")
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
_oc_sec_id_meta: Dict[str, dict] = {}              # security_id → {strike, type, symbol}
_oc_ws_clients: Set[WebSocket] = set()             # option-stream WS clients
_oc_subscribed_ids: set = set()                    # currently subscribed option security IDs
_oc_pending_subscribe: Optional[dict] = None       # pending subscription request

# ── Risk Management State ──
_DAILY_LOSS_LIMIT: float = 5000.0   # Max daily loss allowed (₹) — kill switch triggers after this
_KILL_SWITCH_ACTIVE: bool = False   # When True, blocks new entries
_TRAILING_SL_PCT: float = 0.50     # Trail SL by 50% of move in favor

# ── Position SL/Target tracking ──
# posId → {"sl": float, "target": float, "trail_high": float, "trailing_sl": float}
_POSITION_RISK: Dict[int, dict] = {}

# ── Model Retraining State ──
_RETRAIN_STATUS: Dict = {"last_run": None, "running": False, "result": None, "schedule": "09:00"}
_BACKTEST_CACHE: Dict = {}  # symbol → last backtest result
_OI_SNAPSHOTS: list = []    # recent OI snapshots for heatmap (max 30)

# ── News Agent State ──
_NEWS_ALERTED_URLS: set = set()  # URLs already sent to Telegram (avoid duplicate alerts)

# ── Lot size lookup from Dhan security master ──
_LOT_SIZE_MAP: Dict[str, int] = {}  # security_id (str) → lot_size

def _load_lot_sizes():
    """Download Dhan compact security master and build security_id → lot_size map."""
    global _LOT_SIZE_MAP
    import requests
    try:
        url = "https://images.dhan.co/api-data/api-scrip-master.csv"
        logger.info("Downloading Dhan security master for lot sizes...")
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        from io import StringIO
        df = pd.read_csv(StringIO(resp.text), usecols=["SEM_SMST_SECURITY_ID", "SEM_LOT_UNITS"],
                         dtype={"SEM_SMST_SECURITY_ID": str, "SEM_LOT_UNITS": float},
                         low_memory=False)
        df = df.dropna(subset=["SEM_LOT_UNITS"])
        _LOT_SIZE_MAP = dict(zip(df["SEM_SMST_SECURITY_ID"], df["SEM_LOT_UNITS"].astype(int)))
        logger.info(f"✓ Loaded lot sizes for {len(_LOT_SIZE_MAP)} instruments")
    except Exception as e:
        logger.error(f"Failed to load lot sizes: {e}")

_load_lot_sizes()


def load_pending_signals_from_db():
    """Load pending signals (no outcome yet) from DB into ACTIVE_SIGNALS on startup"""
    import sqlite3
    try:
        conn = sqlite3.connect("data/trading_metrics.db")
        cursor = conn.cursor()
        # Get today's signals with no outcome
        cursor.execute("""
            SELECT id, symbol, direction, entry_price, target_price, sl_price, timestamp
            FROM level_signals 
            WHERE outcome IS NULL 
            AND date(timestamp) >= date('now', '-1 day')
            ORDER BY id DESC
        """)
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
            OPTION_LTP_CACHE[sec_id] = tick.ltp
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

            # BANKNIFTY uses NSE_FO segment
            bnf = InstrumentManager.get_instrument("BANKNIFTY")
            if bnf:
                await ws.subscribe_ticker(
                    security_id=bnf.security_id,
                    exchange_segment=ExchangeSegment.NSE_FNO,
                    instrument_type=InstrumentType.INDEX,
                )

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

async def _subscribe_option_strikes(symbol: str, ws_strikes: list, all_strikes: list = None):
    """Subscribe to option contract ticks via Dhan WebSocket.
    Subscribes near-ATM strikes + keeps open position strikes always subscribed."""
    global _oc_subscribed_ids, _oc_sec_id_meta
    import sqlite3 as _sqlite3

    if not _dhan_ws or not _dhan_ws.is_connected:
        logger.warning("Dhan WS not connected, cannot subscribe to options")
        return

    exc_seg_str = "NSE_FNO" if symbol in ("NIFTY", "BANKNIFTY") else "BSE_FNO"

    # Get open position security IDs — must stay subscribed
    position_sec_ids = set()
    try:
        conn = _sqlite3.connect("data/trading_metrics.db")
        cursor = conn.cursor()
        cursor.execute(
            "SELECT security_id FROM option_positions WHERE UPPER(symbol) = ? AND status = 'OPEN' AND security_id > 0",
            (symbol.upper(),)
        )
        for row in cursor.fetchall():
            position_sec_ids.add(str(row[0]))
        conn.close()
    except Exception:
        pass

    # Unsubscribe old contracts EXCEPT position ones
    old_to_unsub = _oc_subscribed_ids - position_sec_ids
    if old_to_unsub:
        old_instruments = [{"exchange_segment": exc_seg_str, "security_id": sid} for sid in old_to_unsub]
        try:
            await _dhan_ws.unsubscribe_batch_ticker(old_instruments)
        except Exception as e:
            logger.error(f"Failed to unsubscribe old options: {e}")

    # Preserve metadata and LTP cache for position contracts
    kept_meta = {k: v for k, v in _oc_sec_id_meta.items() if k in position_sec_ids}
    kept_ltp = {k: v for k, v in OPTION_LTP_CACHE.items() if k in position_sec_ids}
    _oc_subscribed_ids.clear()
    _oc_sec_id_meta.clear()
    _oc_sec_id_meta.update(kept_meta)
    _oc_subscribed_ids.update(position_sec_ids)
    OPTION_LTP_CACHE.clear()
    OPTION_LTP_CACHE.update(kept_ltp)  # Restore position LTPs — never lose live prices

    # Build new instrument list from WS-range strikes
    new_instruments = []
    for s in ws_strikes:
        for otype, key in [("CE", "ce_security_id"), ("PE", "pe_security_id")]:
            sec_id = str(s.get(key, 0))
            if sec_id and sec_id != "0" and sec_id not in _oc_subscribed_ids:
                _oc_sec_id_meta[sec_id] = {"strike": s["strike"], "type": otype, "symbol": symbol}
                _oc_subscribed_ids.add(sec_id)
                new_instruments.append({"exchange_segment": exc_seg_str, "security_id": sec_id})

    # Ensure position strikes have metadata from full chain
    if all_strikes and position_sec_ids:
        for s in all_strikes:
            for otype, key in [("CE", "ce_security_id"), ("PE", "pe_security_id")]:
                sec_id = str(s.get(key, 0))
                if sec_id in position_sec_ids and sec_id not in kept_meta:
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


async def _option_subscription_worker():
    """Background worker: picks up pending option subscription requests."""
    global _oc_pending_subscribe
    while True:
        if _oc_pending_subscribe and _dhan_ws and _dhan_ws.is_connected:
            data = _oc_pending_subscribe
            _oc_pending_subscribe = None
            await _subscribe_option_strikes(
                data["symbol"],
                data.get("ws_strikes", data.get("strikes", [])),
                data.get("all_strikes")
            )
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
    import sqlite3 as _sq
    while True:
        await asyncio.sleep(2)
        if not OPTION_LTP_CACHE:
            continue
        try:
            conn = _sq.connect("data/trading_metrics.db")
            conn.row_factory = _sq.Row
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
    import os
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


# ══════════════════════════════════════════════════════════════════
# AUTO SL/TARGET EXIT + TRAILING SL WORKER
# ══════════════════════════════════════════════════════════════════

async def _auto_sl_target_worker():
    """Every 1s: check all open positions against their SL/Target.
    - If LTP <= SL → auto-exit (SL hit)
    - If LTP >= Target → auto-exit (Target hit)
    - Trailing SL: as price moves in favor, SL ratchets up by trail %
    Also checks daily loss limit (kill switch)."""
    import sqlite3 as _sq
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))

    while True:
        await asyncio.sleep(1)
        if not OPTION_LTP_CACHE:
            continue

        try:
            conn = _sq.connect("data/trading_metrics.db")
            conn.row_factory = _sq.Row
            cur = conn.cursor()
            cur.execute("""
                SELECT id, symbol, option_type, strike, security_id, entry_ltp, lot_size, num_lots
                FROM option_positions WHERE status = 'OPEN' AND security_id > 0
            """)
            rows = cur.fetchall()
            conn.close()

            if not rows:
                continue

            for r in rows:
                sec_id = str(r["security_id"])
                ltp = OPTION_LTP_CACHE.get(sec_id)
                if ltp is None:
                    continue

                pos_id = r["id"]
                entry = r["entry_ltp"]
                lot_size = r["lot_size"] or 1
                risk = _POSITION_RISK.get(pos_id)

                if not risk:
                    continue  # No SL/Target set for this position

                sl = risk.get("trailing_sl") or risk.get("sl")
                target = risk.get("target")
                trail_high = risk.get("trail_high", entry)

                # ── Trailing SL update ──
                if ltp > trail_high:
                    risk["trail_high"] = ltp
                    move = ltp - entry
                    if move > 0:
                        new_trailing_sl = entry + (move * _TRAILING_SL_PCT)
                        if new_trailing_sl > (risk.get("trailing_sl") or 0):
                            risk["trailing_sl"] = round(new_trailing_sl, 2)
                            sl = risk["trailing_sl"]

                # ── Check SL hit ──
                if sl and ltp <= sl:
                    pnl = (ltp - entry) * lot_size
                    await _auto_exit_position(pos_id, ltp, round(pnl, 2), "SL_HIT")
                    msg = f"⛔ <b>SL HIT</b>\n{r['option_type']} {r['strike']} x{r['num_lots'] or 1}\nEntry: ₹{entry} → Exit: ₹{ltp}\nP&L: ₹{pnl:.2f}"
                    asyncio.create_task(_send_telegram(msg))
                    asyncio.create_task(_broadcast_alert("SL_HIT", pos_id, r, ltp, pnl))
                    continue

                # ── Check Target hit ──
                if target and ltp >= target:
                    pnl = (ltp - entry) * lot_size
                    await _auto_exit_position(pos_id, ltp, round(pnl, 2), "TARGET_HIT")
                    msg = f"🎯 <b>TARGET HIT</b>\n{r['option_type']} {r['strike']} x{r['num_lots'] or 1}\nEntry: ₹{entry} → Exit: ₹{ltp}\nP&L: ₹{pnl:.2f}"
                    asyncio.create_task(_send_telegram(msg))
                    asyncio.create_task(_broadcast_alert("TARGET_HIT", pos_id, r, ltp, pnl))

            # ── Daily Loss Limit Check (Kill Switch) ──
            await _check_daily_loss_limit()

        except Exception as e:
            logger.debug(f"Auto SL/Target worker error: {e}")


async def _auto_exit_position(pos_id: int, exit_ltp: float, pnl: float, outcome: str):
    """Close a position automatically (SL/Target hit)."""
    import sqlite3 as _sq
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    try:
        conn = _sq.connect("data/trading_metrics.db")
        cur = conn.cursor()
        cur.execute("""
            UPDATE option_positions SET status = 'CLOSED', outcome = ?,
            exit_ltp = ?, exit_time = ?, pnl = ? WHERE id = ? AND status = 'OPEN'
        """, (outcome, exit_ltp, now_ist, pnl, pos_id))
        conn.commit()
        conn.close()
        # Clean up risk tracking
        _POSITION_RISK.pop(pos_id, None)
        logger.info(f"✓ AUTO EXIT [{outcome}]: ID:{pos_id} | Exit: {exit_ltp} | P&L: ₹{pnl}")
    except Exception as e:
        logger.error(f"Auto exit error for pos {pos_id}: {e}")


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


async def _check_daily_loss_limit():
    """Check if today's realized loss exceeds the daily limit → activate kill switch."""
    global _KILL_SWITCH_ACTIVE
    import sqlite3 as _sq
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))
    today_ist = datetime.now(ist).strftime('%Y-%m-%d')

    try:
        conn = _sq.connect("data/trading_metrics.db")
        cur = conn.cursor()
        cur.execute("""
            SELECT COALESCE(SUM(pnl), 0) as total_pnl
            FROM option_positions
            WHERE status = 'CLOSED' AND date(exit_time) = ?
        """, (today_ist,))
        row = cur.fetchone()
        conn.close()

        daily_pnl = row[0] if row else 0
        if daily_pnl < 0 and abs(daily_pnl) >= _DAILY_LOSS_LIMIT:
            if not _KILL_SWITCH_ACTIVE:
                _KILL_SWITCH_ACTIVE = True
                logger.warning(f"🚨 KILL SWITCH ACTIVATED: Daily loss ₹{abs(daily_pnl):.2f} exceeds limit ₹{_DAILY_LOSS_LIMIT}")
                msg = f"🚨 <b>KILL SWITCH ACTIVATED</b>\nDaily loss: ₹{abs(daily_pnl):.2f}\nLimit: ₹{_DAILY_LOSS_LIMIT}\nNew entries blocked until tomorrow."
                asyncio.create_task(_send_telegram(msg))
                # Broadcast to frontend
                alert = {"type": "alert", "alert_type": "KILL_SWITCH", "daily_pnl": round(daily_pnl, 2), "limit": _DAILY_LOSS_LIMIT}
                await _broadcast_option_tick(alert)
        else:
            _KILL_SWITCH_ACTIVE = False
    except Exception as e:
        logger.debug(f"Daily loss check error: {e}")


async def _auto_subscribe_open_positions():
    """On startup, auto-subscribe to WS for all open position security IDs.
    Waits for Dhan WS to connect first, then subscribes without needing option chain tab."""
    import sqlite3 as _sq
    # Wait for Dhan WS to be ready (max 30s)
    for _ in range(60):
        if _dhan_ws and _dhan_ws.is_connected:
            break
        await asyncio.sleep(0.5)
    else:
        logger.warning("Auto-subscribe: Dhan WS not ready after 30s, skipping")
        return

    try:
        conn = _sq.connect("data/trading_metrics.db")
        conn.row_factory = _sq.Row
        cur = conn.cursor()
        cur.execute("""
            SELECT DISTINCT security_id, strike, option_type, symbol
            FROM option_positions
            WHERE status = 'OPEN' AND security_id > 0
        """)
        rows = cur.fetchall()
        conn.close()

        if not rows:
            logger.info("Auto-subscribe: No open positions to subscribe")
            return

        instruments = []
        for r in rows:
            sec_id = str(r["security_id"])
            symbol = r["symbol"].upper()
            exc_seg = "NSE_FNO" if symbol in ("NIFTY", "BANKNIFTY") else "BSE_FNO"
            _oc_sec_id_meta[sec_id] = {"strike": r["strike"], "type": r["option_type"], "symbol": symbol}
            _oc_subscribed_ids.add(sec_id)
            instruments.append({"exchange_segment": exc_seg, "security_id": sec_id})

        if instruments:
            await _dhan_ws.subscribe_batch_ticker(instruments)
            logger.info(f"✓ Auto-subscribed to {len(instruments)} open position contracts on startup")

    except Exception as e:
        logger.error(f"Auto-subscribe failed: {e}")


# ══════════════════════════════════════════════════════════════════
# AUTO MODEL RETRAINING SCHEDULER
# ══════════════════════════════════════════════════════════════════

async def _model_retrain_scheduler():
    """Runs daily at the configured time (default 09:00 IST, before market open).
    Only retrains if the model is >7 days old or accuracy drifted."""
    import os
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))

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
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))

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

            # Capture NIFTY OI snapshot
            oc_cfg = _OC_UNDERLYING.get("NIFTY")
            if not oc_cfg:
                continue

            # Use cached option chain if available (avoid extra API call)
            raw = dhan_client.get_option_chain(
                underlying_scrip=oc_cfg["scrip"],
                underlying_seg=oc_cfg["seg"],
                expiry=_get_nearest_expiry()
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

            # Capture ±15 strikes from ATM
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

            _OI_SNAPSHOTS.append(snapshot)
            # Keep max 60 snapshots (5h of 5-min data)
            while len(_OI_SNAPSHOTS) > 60:
                _OI_SNAPSHOTS.pop(0)

        except Exception as e:
            logger.debug(f"OI snapshot error: {e}")


def _get_nearest_expiry(symbol: str = "NIFTY") -> str:
    """Return nearest valid expiry by querying Dhan API expiry list.
    Falls back to simple Thursday calculation if API fails."""
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))
    today = datetime.now(ist).date()
    try:
        oc_cfg = _OC_UNDERLYING.get(symbol.upper(), _OC_UNDERLYING.get("NIFTY"))
        if oc_cfg:
            expiries = dhan_client.get_expiry_list(
                underlying_scrip=oc_cfg["scrip"],
                underlying_seg=oc_cfg["seg"]
            )
            if expiries:
                # expiries are strings like "2026-03-17"; pick the nearest >= today
                future = [e for e in expiries if e >= today.strftime("%Y-%m-%d")]
                if future:
                    return sorted(future)[0]
                # If none in future, return the latest available
                return sorted(expiries)[-1]
    except Exception as e:
        logger.debug(f"Expiry list fetch failed, using Thursday fallback: {e}")
    # Fallback: nearest Thursday
    days_ahead = 3 - today.weekday()
    if days_ahead < 0:
        days_ahead += 7
    return (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


@app.on_event("startup")
async def startup_event():
    global _event_loop
    _event_loop = asyncio.get_event_loop()
    asyncio.create_task(_start_dhan_stream())
    asyncio.create_task(_option_subscription_worker())
    asyncio.create_task(_position_ltp_sync_worker())
    asyncio.create_task(_auto_subscribe_open_positions())
    asyncio.create_task(_auto_sl_target_worker())
    asyncio.create_task(_model_retrain_scheduler())
    asyncio.create_task(_oi_snapshot_collector())
    asyncio.create_task(_news_refresh_worker())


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
            # Telegram alerts for new high-impact news
            if new_high_impact:
                for item in new_high_impact:
                    if item.url not in _NEWS_ALERTED_URLS:
                        _NEWS_ALERTED_URLS.add(item.url)
                        emoji = "🟢" if item.sentiment == "BULLISH" else "🔴" if item.sentiment == "BEARISH" else "⚪"
                        msg = (f"📰 <b>Market News ({item.impact})</b>\n"
                               f"{emoji} {item.sentiment} ({item.sentiment_score:+.2f})\n"
                               f"{item.title}\n"
                               f"<i>{item.source} · {item.published}</i>")
                        asyncio.create_task(_send_telegram(msg))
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
    import sqlite3
    conn = sqlite3.connect("data/trading_metrics.db")
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT id, entry_ltp, security_id FROM option_positions WHERE id = ? AND status = 'OPEN'", (req.position_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Position not found or closed")

    entry = row["entry_ltp"]
    existing = _POSITION_RISK.get(req.position_id, {})
    if req.sl is not None:
        existing["sl"] = req.sl
        existing["trailing_sl"] = req.sl  # Initialize trailing SL to manual SL
    if req.target is not None:
        existing["target"] = req.target
    existing["trail_high"] = existing.get("trail_high", entry)
    _POSITION_RISK[req.position_id] = existing

    logger.info(f"✓ Risk set: ID:{req.position_id} | SL:{existing.get('sl')} | Target:{existing.get('target')}")
    return {"position_id": req.position_id, "risk": existing}


@app.post("/api/remove-position-risk")
def remove_position_risk(req: SetRiskReq):
    """Remove SL/Target monitoring for a position."""
    removed = _POSITION_RISK.pop(req.position_id, None)
    return {"position_id": req.position_id, "removed": removed is not None}


@app.get("/api/risk-status")
def risk_status():
    """Return current risk management state."""
    return {
        "kill_switch_active": _KILL_SWITCH_ACTIVE,
        "daily_loss_limit": _DAILY_LOSS_LIMIT,
        "trailing_sl_pct": _TRAILING_SL_PCT,
        "position_risks": {str(k): v for k, v in _POSITION_RISK.items()},
    }


@app.post("/api/set-daily-limit")
def set_daily_limit(req: SetDailyLimitReq):
    """Update the daily loss limit for kill switch."""
    global _DAILY_LOSS_LIMIT
    _DAILY_LOSS_LIMIT = max(100, req.limit)
    logger.info(f"✓ Daily loss limit updated: ₹{_DAILY_LOSS_LIMIT}")
    return {"daily_loss_limit": _DAILY_LOSS_LIMIT}


@app.post("/api/reset-kill-switch")
def reset_kill_switch():
    """Manually reset the kill switch."""
    global _KILL_SWITCH_ACTIVE
    _KILL_SWITCH_ACTIVE = False
    logger.info("✓ Kill switch manually reset")
    return {"kill_switch_active": False}


@app.get("/api/equity-curve")
def equity_curve():
    """Return daily P&L series for equity curve chart."""
    import sqlite3
    conn = sqlite3.connect("data/trading_metrics.db")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("""
        SELECT date(exit_time) as trade_date,
               SUM(pnl) as daily_pnl,
               COUNT(*) as trades
        FROM option_positions
        WHERE status = 'CLOSED' AND exit_time IS NOT NULL
        GROUP BY date(exit_time)
        ORDER BY date(exit_time) ASC
    """)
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
    return {"equity": equity}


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
    oc_cfg = _OC_UNDERLYING.get(symbol.upper())
    if not oc_cfg:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {symbol}")

    # Get current option chain
    try:
        expiry = _get_nearest_expiry()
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
        return {"symbol": symbol.upper(), "strikes": [], "max_pain": 0, "snapshots": _OI_SNAPSHOTS}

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
        "symbol": symbol.upper(),
        "spot": spot,
        "atm": atm,
        "expiry": expiry,
        "max_pain": max_pain,
        "total_pcr": total_pcr,
        "total_ce_oi": total_ce_oi,
        "total_pe_oi": total_pe_oi,
        "strikes": strikes_list,
        "snapshots": _OI_SNAPSHOTS[-30:],  # last 30 snapshots (2.5h)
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
    import re
    if not re.match(r"^\d{2}:\d{2}$", req.schedule):
        raise HTTPException(status_code=400, detail="Invalid schedule format, use HH:MM")
    _RETRAIN_STATUS["schedule"] = req.schedule
    logger.info(f"✓ Retrain schedule updated: {req.schedule} IST")
    return {"schedule": req.schedule}


@app.get("/api/stats")
def stats():
    """Trading P&L stats from actual option positions (today + overall + performance)."""
    import sqlite3
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))
    today_ist = datetime.now(ist).strftime('%Y-%m-%d')

    try:
        conn = sqlite3.connect("data/trading_metrics.db")
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        # ── Today's closed trades ──
        cur.execute("""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses,
                   COALESCE(SUM(pnl), 0) as total_pnl,
                   MAX(pnl) as best_trade,
                   MIN(pnl) as worst_trade
            FROM option_positions
            WHERE status = 'CLOSED' AND date(exit_time) = ?
        """, (today_ist,))
        today = dict(cur.fetchone())

        # Today's open positions — use live OPTION_LTP_CACHE for freshest prices
        cur.execute("""
            SELECT id, security_id, entry_ltp, current_ltp, lot_size
            FROM option_positions
            WHERE status = 'OPEN' AND date(entry_time) = ?
        """, (today_ist,))
        today_open_rows = [dict(r) for r in cur.fetchall()]
        today_open_pnl = 0.0
        for row in today_open_rows:
            lot = row["lot_size"] or 1
            live = OPTION_LTP_CACHE.get(str(row["security_id"]))
            ltp = live if live is not None else (row.get("current_ltp") or row["entry_ltp"])
            today_open_pnl += (ltp - row["entry_ltp"]) * lot
        today_open = {"open_count": len(today_open_rows), "open_pnl": round(today_open_pnl, 2)}

        # ── Overall (all time) ──
        cur.execute("""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as losses,
                   COALESCE(SUM(pnl), 0) as total_pnl,
                   MAX(pnl) as best_trade,
                   MIN(pnl) as worst_trade
            FROM option_positions
            WHERE status = 'CLOSED'
        """)
        overall = dict(cur.fetchone())

        # Overall open positions — use live OPTION_LTP_CACHE for freshest prices
        cur.execute("""
            SELECT id, security_id, entry_ltp, current_ltp, lot_size
            FROM option_positions
            WHERE status = 'OPEN'
        """)
        overall_open_rows = [dict(r) for r in cur.fetchall()]
        overall_open_pnl = 0.0
        for row in overall_open_rows:
            lot = row["lot_size"] or 1
            live = OPTION_LTP_CACHE.get(str(row["security_id"]))
            ltp = live if live is not None else (row.get("current_ltp") or row["entry_ltp"])
            overall_open_pnl += (ltp - row["entry_ltp"]) * lot
        overall_open = {"open_count": len(overall_open_rows), "open_pnl": round(overall_open_pnl, 2)}

        # ── Performance Metrics ──
        cur.execute("""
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
            WHERE status = 'CLOSED'
        """)
        perf_row = dict(cur.fetchone())

        # Max drawdown and win streak from sequential PnL
        cur.execute("""
            SELECT pnl FROM option_positions
            WHERE status = 'CLOSED' ORDER BY id ASC
        """)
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
        cur.execute("""
            SELECT option_type, strike, entry_ltp, exit_ltp, pnl, lot_size,
                   entry_time, exit_time, symbol,
                   CASE WHEN exit_time IS NOT NULL AND entry_time IS NOT NULL
                   THEN ROUND((julianday(exit_time) - julianday(entry_time)) * 24 * 60, 1)
                   ELSE NULL END as duration_mins
            FROM option_positions
            WHERE status = 'CLOSED'
            ORDER BY id DESC LIMIT 20
        """)
        recent = [dict(r) for r in cur.fetchall()]

        conn.close()

        today_total_closed = today["total"] or 0

        return {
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

    candles = df[["time", "open", "high", "low", "close", "volume"]].to_dict(orient="records")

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
    data, last_price = _fetch_candles(symbol, interval, days)
    return {"symbol": symbol.upper(), "interval": interval, "last_price": last_price, "candles": data}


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
    import sqlite3
    try:
        # Compute today's date in IST for accurate filtering
        from datetime import timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        today_ist = datetime.now(ist).strftime('%Y-%m-%d')

        conn = sqlite3.connect("data/trading_metrics.db")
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
    "BANKNIFTY": {"scrip": 99926000, "seg": "NSE_FO", "strike_round": 100},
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
def option_chain(symbol: str = Query("NIFTY"), expiry: str = Query(...)):
    """
    Full option chain with all strikes, OI, Greeks, and strength scores.
    """
    import re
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
        ce_oi = ce.get("oi", 0)
        pe_oi = pe.get("oi", 0)

        strikes_out.append({
            "strike": s,
            "ce_ltp": ce.get("last_price") or ce.get("ltp"),
            "pe_ltp": pe.get("last_price") or pe.get("ltp"),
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
            "ce_lot_size": _LOT_SIZE_MAP.get(str(ce_sid), 1),
            "pe_lot_size": _LOT_SIZE_MAP.get(str(pe_sid), 1),
            "ce_strength": _compute_strike_strength(ce, max_ce_oi, max_ce_vol, s < spot_price),
            "pe_strength": _compute_strike_strength(pe, max_pe_oi, max_pe_vol, s > spot_price),
            "pcr": round(pe_oi / ce_oi, 2) if ce_oi > 0 else 0,
        })

    # Position LTPs are now handled by _position_ltp_sync_worker via OPTION_LTP_CACHE
    # No need for redundant DB round-trip here

    # WS subscription: near-ATM strikes + open positions (not all 265+ strikes)
    atm_idx = next((i for i, st in enumerate(strikes_out) if st["strike"] == atm_strike), len(strikes_out) // 2)
    ws_range = 15
    ws_start = max(0, atm_idx - ws_range)
    ws_end = min(len(strikes_out), atm_idx + ws_range + 1)
    ws_strikes = strikes_out[ws_start:ws_end]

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
    import sqlite3
    try:
        conn = sqlite3.connect("data/trading_metrics.db")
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


class ExitPositionReq(BaseModel):
    position_id: int
    exit_ltp: float = None  # client-side live LTP (most accurate)
    exit_qty: int = 0       # 0 = exit all, >0 = partial exit N lots


class AddToPositionReq(BaseModel):
    position_id: int
    add_qty: int = 1  # number of lots to add


def _init_positions_table():
    """Create option_positions table if not exists."""
    import sqlite3
    conn = sqlite3.connect("data/trading_metrics.db")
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
        outcome TEXT
    )
    """)
    # Migrate existing tables: add missing columns
    for col, default in [("lot_size", 1), ("num_lots", 1)]:
        try:
            cursor.execute(f"ALTER TABLE option_positions ADD COLUMN {col} INTEGER DEFAULT {default}")
        except Exception:
            pass  # column already exists
    conn.commit()
    conn.close()

_init_positions_table()


@app.post("/api/enter-position")
def enter_position(req: EnterPositionReq):
    """Log a new option position entry (internal tracking only)."""
    # ── Kill Switch Check ──
    if _KILL_SWITCH_ACTIVE:
        raise HTTPException(status_code=403, detail=f"🚨 KILL SWITCH ACTIVE: Daily loss limit (₹{_DAILY_LOSS_LIMIT}) exceeded. New entries blocked.")

    import sqlite3
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    conn = sqlite3.connect("data/trading_metrics.db")
    cursor = conn.cursor()
    # Auto-add columns if missing (DB migration)
    for col, default in [("lot_size", 1), ("num_lots", 1)]:
        try:
            cursor.execute(f"ALTER TABLE option_positions ADD COLUMN {col} INTEGER DEFAULT {default}")
            conn.commit()
        except Exception:
            pass  # column already exists

    cursor.execute("""
        INSERT INTO option_positions (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp, lot_size, num_lots, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
    """, (req.symbol.upper(), req.option_type.upper(), req.strike, req.security_id, req.entry_ltp, now_ist, req.entry_ltp, req.lot_size, req.num_lots))
    pos_id = cursor.lastrowid
    conn.commit()
    conn.close()

    logger.info(f"✓ Position ENTERED: {req.option_type} {req.strike} @ {req.entry_ltp} x{req.num_lots} lots (size:{req.lot_size}) | ID:{pos_id}")

    # Ensure this position's security_id is subscribed on Dhan WS for live ticks
    sec_id = str(req.security_id)
    if sec_id and sec_id != "0" and sec_id not in _oc_subscribed_ids:
        exc_seg = "NSE_FNO" if req.symbol.upper() in ("NIFTY", "BANKNIFTY") else "BSE_FNO"
        _oc_sec_id_meta[sec_id] = {"strike": req.strike, "type": req.option_type.upper(), "symbol": req.symbol.upper()}
        _oc_subscribed_ids.add(sec_id)
        OPTION_LTP_CACHE[sec_id] = req.entry_ltp  # Seed cache with entry price
        if _dhan_ws and _dhan_ws.is_connected and _event_loop:
            asyncio.run_coroutine_threadsafe(
                _dhan_ws.subscribe_batch_ticker([{"exchange_segment": exc_seg, "security_id": sec_id}]),
                _event_loop
            )
            logger.info(f"  → Auto-subscribed security {sec_id} to WS on entry")

    # Send Telegram notification for new entry
    if _event_loop:
        msg = f"📈 <b>POSITION ENTERED</b>\n{req.option_type} {req.strike} x{req.num_lots}\nEntry: ₹{req.entry_ltp} | Size: {req.lot_size}"
        asyncio.run_coroutine_threadsafe(_send_telegram(msg), _event_loop)

    return {"id": pos_id, "status": "OPEN", "lot_size": req.lot_size, "num_lots": req.num_lots, "message": f"{req.option_type} {req.strike} entered @ {req.entry_ltp} x{req.num_lots}"}


@app.post("/api/add-to-position")
def add_to_position(req: AddToPositionReq):
    """Add lots to an existing position with weighted average entry price."""
    import sqlite3
    conn = sqlite3.connect("data/trading_metrics.db")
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
    import sqlite3
    from datetime import timezone, timedelta as td
    ist = timezone(td(hours=5, minutes=30))
    now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')

    conn = sqlite3.connect("data/trading_metrics.db")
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
def active_positions(symbol: str = Query("NIFTY")):
    """Return all open positions for a symbol."""
    import sqlite3
    conn = sqlite3.connect("data/trading_metrics.db")
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, symbol, option_type, strike, security_id, entry_ltp, entry_time, 
               current_ltp, pnl, status, lot_size, num_lots
        FROM option_positions
        WHERE UPPER(symbol) = ? AND status = 'OPEN'
        ORDER BY id ASC
    """, (symbol.upper(),))
    rows = [dict(r) for r in cursor.fetchall()]

    # Update current_ltp and pnl (lot-based) for each position
    for row in rows:
        lot = row.get("lot_size") or 1
        # Ensure num_lots is always set (backfill for old rows)
        if not row.get("num_lots"):
            row["num_lots"] = 1
        if row["current_ltp"] is not None:
            row["pnl"] = round((row["current_ltp"] - row["entry_ltp"]) * lot, 2)
        else:
            row["pnl"] = 0

    conn.close()
    return {"symbol": symbol.upper(), "positions": rows}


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
