"""
ORDER BOOK IMBALANCE FEATURE EXTRACTOR
Uses WebSocket market depth data to calculate real-time order flow features.
Tracks bid/ask pressure, institutional footprint, and absorption patterns.
"""

import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent))

from datetime import datetime
from typing import Dict, Optional, List
from collections import deque
from loguru import logger
import numpy as np


class OrderBookFeatures:
    """
    Extract real-time order book features from WebSocket market depth.
    
    These features capture what NO lagging indicator can:
    - Bid-ask imbalance (who's more aggressive — buyers or sellers?)
    - Large order detection (institutional footprint)
    - Absorption (is the book absorbing selling pressure without falling?)
    - Spread dynamics (widening = uncertainty, narrowing = conviction)
    """
    
    def __init__(self, history_size: int = 60):
        """
        Args:
            history_size: Number of depth snapshots to keep (60 = 1 min at 1/sec rate)
        """
        self.history_size = history_size
        self._depth_history: deque = deque(maxlen=history_size)
        self._books: Dict[str, deque] = {}
        self._last_features: Dict = {}
        self._large_order_threshold = 0  # Auto-calibrated
    
    def update_depth(self, bids: List[Dict], asks: List[Dict], security_id: str = ""):
        """
        Called every time new market depth arrives from WebSocket.
        
        Args:
            bids: [{price, qty, orders}, ...] — up to 20 levels
            asks: [{price, qty, orders}, ...] — up to 20 levels
            security_id: option/future contract id when known (per-book store)
        """
        snapshot = {
            'timestamp': datetime.now(),
            'bids': bids[:20] if bids else [],
            'asks': asks[:20] if asks else [],
        }
        self._depth_history.append(snapshot)
        sid = str(security_id or "").strip()
        if sid and sid != "0":
            book = self._books.get(sid)
            if book is None:
                book = deque(maxlen=self.history_size)
                self._books[sid] = book
            book.append(snapshot)
        
        # Auto-calibrate large order threshold
        if len(self._depth_history) >= 10:
            all_qtys = []
            for snap in list(self._depth_history)[-10:]:
                all_qtys.extend([b['qty'] for b in snap['bids'] if 'qty' in b])
                all_qtys.extend([a['qty'] for a in snap['asks'] if 'qty' in a])
            if all_qtys:
                self._large_order_threshold = np.percentile(all_qtys, 90)
    
    def get_features(self) -> Dict:
        """
        Compute order book features from accumulated depth snapshots.
        
        Returns dict with:
            ob_bid_ask_imbalance: -1 (sellers) to +1 (buyers dominating)
            ob_bid_depth_total: Total bid-side quantity (top 5 levels)
            ob_ask_depth_total: Total ask-side quantity (top 5 levels)
            ob_spread_bps: Best bid-ask spread in basis points
            ob_large_bid_count: Number of large orders on bid side
            ob_large_ask_count: Number of large orders on ask side
            ob_absorption_score: Persistence of bids despite selling pressure
            ob_aggression_ratio: Ratio of market orders hitting ask vs bid
        """
        if not self._depth_history:
            return self._default_features()
        
        latest = self._depth_history[-1]
        bids = latest['bids']
        asks = latest['asks']
        
        if not bids or not asks:
            return self._default_features()
        
        # ===== 1. BID-ASK IMBALANCE (top 5 levels) =====
        bid_qty_5 = sum(b.get('qty', 0) for b in bids[:5])
        ask_qty_5 = sum(a.get('qty', 0) for a in asks[:5])
        total = bid_qty_5 + ask_qty_5 + 1
        imbalance = (bid_qty_5 - ask_qty_5) / total  # -1 to +1
        
        # ===== 2. TOTAL DEPTH (top 10 levels) =====
        bid_depth_10 = sum(b.get('qty', 0) for b in bids[:10])
        ask_depth_10 = sum(a.get('qty', 0) for a in asks[:10])
        
        # ===== 3. SPREAD =====
        best_bid = bids[0].get('price', 0)
        best_ask = asks[0].get('price', 0)
        mid_price = (best_bid + best_ask) / 2 if (best_bid + best_ask) > 0 else 1
        spread_bps = ((best_ask - best_bid) / mid_price) * 10000
        
        # ===== 4. LARGE ORDER DETECTION =====
        threshold = max(self._large_order_threshold, 1)
        large_bids = sum(1 for b in bids[:10] if b.get('qty', 0) >= threshold)
        large_asks = sum(1 for a in asks[:10] if a.get('qty', 0) >= threshold)
        
        # ===== 5. ORDER COUNT IMBALANCE =====
        # More orders = more retail; fewer orders with same qty = institutional
        bid_orders = sum(b.get('orders', 0) for b in bids[:5])
        ask_orders = sum(a.get('orders', 0) for a in asks[:5])
        
        # Avg size per order (higher = institutional)
        avg_bid_size = bid_qty_5 / (bid_orders + 1)
        avg_ask_size = ask_qty_5 / (ask_orders + 1)
        inst_signal = (avg_bid_size - avg_ask_size) / (avg_bid_size + avg_ask_size + 1)
        
        # ===== 6. ABSORPTION SCORE =====
        # If bids persist despite price pressure (snapshots), it's absorption
        absorption = 0
        if len(self._depth_history) >= 5:
            recent = list(self._depth_history)[-5:]
            bid_persistence = np.mean([
                sum(b.get('qty', 0) for b in snap['bids'][:3]) for snap in recent
            ])
            ask_persistence = np.mean([
                sum(a.get('qty', 0) for a in snap['asks'][:3]) for snap in recent
            ])
            if ask_persistence > 0:
                absorption = (bid_persistence - ask_persistence) / (bid_persistence + ask_persistence + 1)
        
        # ===== 7. DEPTH CHANGE MOMENTUM =====
        depth_momentum = 0
        if len(self._depth_history) >= 10:
            old_snap = self._depth_history[-10]
            old_bid = sum(b.get('qty', 0) for b in old_snap['bids'][:5])
            old_ask = sum(a.get('qty', 0) for a in old_snap['asks'][:5])
            bid_change = bid_qty_5 - old_bid
            ask_change = ask_qty_5 - old_ask
            depth_momentum = (bid_change - ask_change) / (abs(bid_change) + abs(ask_change) + 1)
        
        features = {
            'ob_bid_ask_imbalance': round(imbalance, 4),
            'ob_bid_depth_total': bid_depth_10,
            'ob_ask_depth_total': ask_depth_10,
            'ob_spread_bps': round(spread_bps, 2),
            'ob_large_bid_count': large_bids,
            'ob_large_ask_count': large_asks,
            'ob_absorption_score': round(absorption, 4),
            'ob_inst_signal': round(inst_signal, 4),
            'ob_depth_momentum': round(depth_momentum, 4),
        }
        
        self._last_features = features
        return features
    
    def _default_features(self) -> Dict:
        """Return neutral default values when no depth data available."""
        return {
            'ob_bid_ask_imbalance': 0,
            'ob_bid_depth_total': 0,
            'ob_ask_depth_total': 0,
            'ob_spread_bps': 0,
            'ob_large_bid_count': 0,
            'ob_large_ask_count': 0,
            'ob_absorption_score': 0,
            'ob_inst_signal': 0,
            'ob_depth_momentum': 0,
        }
    
    def book_history(self, security_id: str) -> List[Dict]:
        """Recent depth snapshots for one contract, oldest first."""
        sid = str(security_id or "").strip()
        if not sid:
            return []
        return list(self._books.get(sid) or [])

    def latest_book(self, security_id: str) -> Optional[Dict]:
        hist = self.book_history(security_id)
        return hist[-1] if hist else None

    @property
    def has_data(self) -> bool:
        """Whether we have enough depth data to compute meaningful features."""
        return len(self._depth_history) >= 5
