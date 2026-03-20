"""
REAL OPTION CHAIN FEATURE EXTRACTOR
Fetches actual PCR, Max Pain, OI Buildup, IV from Dhan API option chain.
Feeds real institutional positioning data into ML pipeline.
"""

import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent))

from datetime import datetime, timedelta
from typing import Dict, Optional
from loguru import logger
from integrations.dhan_client import DhanAPIClient


# Underlying config for Dhan option chain API
_OC_UNDERLYING = {
    "NIFTY": {"scrip": 13, "seg": "IDX_I", "strike_round": 50},
    "SENSEX": {"scrip": 51, "seg": "IDX_I", "strike_round": 100},
}


class OptionChainFeatures:
    """
    Extract real-time option chain features from Dhan API.
    
    Returns a dict ready to be passed to FeatureEngineer.generate_all_features(live_oc_data=...)
    """
    
    def __init__(self, dhan_client: Optional[DhanAPIClient] = None):
        self.client = dhan_client or DhanAPIClient()
        self._last_expiry: Optional[str] = None
        self._expiry_cache_time: Optional[datetime] = None
    
    def _get_nearest_expiry(self, symbol: str = "NIFTY") -> str:
        """Get the nearest weekly expiry date."""
        # Cache expiry for 1 hour
        if self._last_expiry and self._expiry_cache_time:
            if (datetime.now() - self._expiry_cache_time).total_seconds() < 3600:
                return self._last_expiry
        
        try:
            cfg = _OC_UNDERLYING.get(symbol.upper(), _OC_UNDERLYING["NIFTY"])
            expiries = self.client.get_expiry_list(
                underlying_scrip=cfg["scrip"],
                underlying_seg=cfg["seg"]
            )
            
            if expiries:
                # Find nearest future expiry
                today = datetime.now().strftime("%Y-%m-%d")
                future_expiries = [e for e in expiries if e >= today]
                if future_expiries:
                    self._last_expiry = future_expiries[0]
                else:
                    self._last_expiry = expiries[-1]
                self._expiry_cache_time = datetime.now()
                return self._last_expiry
        except Exception as e:
            logger.warning(f"Failed to get expiry list: {e}")
        
        # Fallback: next Thursday
        today = datetime.now()
        days_until_thursday = (3 - today.weekday()) % 7
        if days_until_thursday == 0 and today.hour >= 15:
            days_until_thursday = 7
        expiry = today + timedelta(days=days_until_thursday)
        return expiry.strftime("%Y-%m-%d")
    
    def _calculate_max_pain(self, oc_data: dict, strikes: list) -> float:
        """Calculate max-pain strike from option chain data."""
        if not strikes:
            return 0
        
        min_pain = float("inf")
        max_pain_strike = 0
        
        for test_strike in strikes:
            total_pain = 0
            for s in strikes:
                s_str = str(s)
                if s_str not in oc_data:
                    s_str = str(float(s))
                sd = oc_data.get(s_str, oc_data.get(str(int(float(s))), {}))
                ce_oi = sd.get("ce", {}).get("oi", 0)
                pe_oi = sd.get("pe", {}).get("oi", 0)
                
                # CE buyers lose if expiry below strike
                if test_strike >= s:
                    total_pain += (test_strike - s) * ce_oi
                # PE buyers lose if expiry above strike
                if test_strike <= s:
                    total_pain += (s - test_strike) * pe_oi
            
            if total_pain < min_pain:
                min_pain = total_pain
                max_pain_strike = test_strike
        
        return max_pain_strike
    
    def fetch_features(self, symbol: str = "NIFTY", spot_price: float = 0) -> Dict:
        """
        Fetch real option chain and extract ML-ready features.
        
        Args:
            symbol: "NIFTY" or "SENSEX"
            spot_price: Current spot price (for ATM calculation)
        
        Returns:
            Dict with keys: pcr, max_pain, total_ce_oi, total_pe_oi,
                           atm_ce_oi, atm_pe_oi, atm_iv, oi_buildup_ce, oi_buildup_pe
        """
        cfg = _OC_UNDERLYING.get(symbol.upper())
        if not cfg:
            logger.warning(f"Unknown symbol for OC: {symbol}")
            return {}
        
        try:
            expiry = self._get_nearest_expiry(symbol)
            raw = self.client.get_option_chain(
                underlying_scrip=cfg["scrip"],
                underlying_seg=cfg["seg"],
                expiry=expiry
            )
        except Exception as e:
            logger.error(f"Failed to fetch option chain: {e}")
            return {}
        
        oc_data = raw.get("data", {}).get("oc", {})
        spot = raw.get("data", {}).get("last_price", spot_price)
        
        if not oc_data:
            logger.warning("Empty option chain data")
            return {}
        
        strike_round = cfg["strike_round"]
        atm = round(spot / strike_round) * strike_round
        
        # Parse all strikes
        all_strikes = sorted([float(k) for k in oc_data.keys()])
        
        # Filter ±20 strikes from ATM
        filtered = [s for s in all_strikes if abs(s - atm) <= 20 * strike_round]
        
        # Aggregate OI
        total_ce_oi = 0
        total_pe_oi = 0
        total_ce_change = 0
        total_pe_change = 0
        atm_ce_oi = 0
        atm_pe_oi = 0
        atm_ce_iv = 0
        atm_pe_iv = 0
        
        for s in filtered:
            s_str = str(s)
            if s_str not in oc_data:
                s_str = str(int(s))
            sd = oc_data.get(s_str, {})
            
            ce = sd.get("ce", {})
            pe = sd.get("pe", {})
            
            ce_oi = ce.get("oi", 0)
            pe_oi = pe.get("oi", 0)
            total_ce_oi += ce_oi
            total_pe_oi += pe_oi
            
            # OI change (buildup)
            total_ce_change += ce_oi - ce.get("previous_oi", ce_oi)
            total_pe_change += pe_oi - pe.get("previous_oi", pe_oi)
            
            # ATM strike data
            if abs(s - atm) < strike_round / 2:
                atm_ce_oi = ce_oi
                atm_pe_oi = pe_oi
                atm_ce_iv = ce.get("implied_volatility", 0)
                atm_pe_iv = pe.get("implied_volatility", 0)
        
        # Calculate PCR
        pcr = round(total_pe_oi / total_ce_oi, 3) if total_ce_oi > 0 else 1.0
        
        # Max Pain
        max_pain = self._calculate_max_pain(oc_data, all_strikes)
        
        # ATM IV (average of CE and PE)
        atm_iv = (atm_ce_iv + atm_pe_iv) / 2 if (atm_ce_iv + atm_pe_iv) > 0 else 15
        
        result = {
            'pcr': pcr,
            'max_pain': max_pain,
            'total_ce_oi': total_ce_oi,
            'total_pe_oi': total_pe_oi,
            'atm_ce_oi': atm_ce_oi,
            'atm_pe_oi': atm_pe_oi,
            'atm_iv': round(atm_iv, 2),
            'oi_buildup_ce': total_ce_change,
            'oi_buildup_pe': total_pe_change,
            'spot': spot,
            'atm_strike': atm,
            'expiry': expiry,
        }
        
        logger.info(
            f"OC Features | PCR: {pcr} | Max Pain: {max_pain} | "
            f"ATM IV: {atm_iv:.1f}% | CE OI Change: {total_ce_change:+d} | "
            f"PE OI Change: {total_pe_change:+d}"
        )
        
        return result
