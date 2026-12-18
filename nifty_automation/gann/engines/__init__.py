"""Pluggable setup engines — CPR pilot forces pricing path (no Gann).

Engines kept on disk for legacy imports, but get_active_engine() never returns
gann_square while CPR_ONLY (default 1). Cockpit stamps active_engine=cpr_pilot.
"""

from __future__ import annotations

import os
import threading
from typing import Dict, List, Optional

from gann.engines.gann_square import ENGINE as _GANN
from gann.engines.gann_square import GannSquareEngine
from gann.engines.pricing_native import ENGINE as _PRICING
from gann.engines.pricing_native import PricingNativeEngine
from gann.engines.protocol import EngineContext, SetupEngine

_ENGINES: Dict[str, SetupEngine] = {
    "gann_square": _GANN,
    "gann": _GANN,
    "square": _GANN,
    "pricing_native": _PRICING,
    "pricing": _PRICING,
}

_LOCK = threading.RLock()
_RUNTIME_OVERRIDE: Optional[str] = None  # set by UI; wins over env


def _normalize(name: str) -> str:
    v = str(name or "").strip().lower()
    if v in ("gann", "gann_square", "square"):
        return "gann_square"
    if v in ("pricing", "pricing_native", "px"):
        return "pricing_native"
    return v or "gann_square"


def list_engines() -> List[Dict[str, str]]:
    return [
        {"id": "gann_square", "label": "Gann square", "short": "Gann"},
        {"id": "pricing_native", "label": "Pricing Δ/γ", "short": "Pricing"},
    ]


def set_active_engine(name: str) -> str:
    """Runtime override from UI. Returns normalized engine id."""
    global _RUNTIME_OVERRIDE
    key = _normalize(name)
    if key not in ("gann_square", "pricing_native"):
        raise ValueError(f"unknown engine: {name}")
    with _LOCK:
        _RUNTIME_OVERRIDE = key
    return key


def clear_active_engine_override() -> None:
    """Drop UI override; fall back to env / default."""
    global _RUNTIME_OVERRIDE
    with _LOCK:
        _RUNTIME_OVERRIDE = None


def runtime_override() -> Optional[str]:
    with _LOCK:
        return _RUNTIME_OVERRIDE


def cpr_only() -> bool:
    return str(os.getenv("CPR_ONLY", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


def resolve_engine_name() -> str:
    """CPR_ONLY (default on) → always pricing_native. Else legacy env/override."""
    if cpr_only():
        return "pricing_native"
    with _LOCK:
        if _RUNTIME_OVERRIDE:
            return _RUNTIME_OVERRIDE
    active = str(os.getenv("ACTIVE_SETUP_ENGINE", "") or "").strip()
    if active:
        return _normalize(active)
    ticket = str(os.getenv("TICKET_ENGINE", "") or "").strip()
    if ticket:
        return _normalize(ticket)
    return "gann_square"


def get_engine(name: str = "") -> SetupEngine:
    key = _normalize(name) if name else resolve_engine_name()
    if cpr_only():
        key = "pricing_native"
    return _ENGINES.get(key) or _PRICING


def get_active_engine() -> SetupEngine:
    return get_engine(resolve_engine_name())


def active_engine_name() -> str:
    return "cpr_pilot" if cpr_only() else resolve_engine_name()


def engine_status() -> Dict[str, object]:
    name = active_engine_name()
    return {
        "active": name,
        "cpr_only": cpr_only(),
        "override": None if cpr_only() else runtime_override(),
        "env": str(os.getenv("ACTIVE_SETUP_ENGINE", "") or "").strip() or None,
        "engines": [{"id": "cpr_pilot", "label": "CPR", "short": "CPR"}] if cpr_only() else list_engines(),
    }


__all__ = [
    "EngineContext",
    "SetupEngine",
    "GannSquareEngine",
    "PricingNativeEngine",
    "get_engine",
    "get_active_engine",
    "active_engine_name",
    "resolve_engine_name",
    "set_active_engine",
    "clear_active_engine_override",
    "runtime_override",
    "list_engines",
    "engine_status",
    "cpr_only",
]
