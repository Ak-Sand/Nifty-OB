"""Setup-engine protocol and shared context type."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol, TypedDict


class EngineContext(TypedDict, total=False):
    packet: Dict[str, Any]
    sess: Dict[str, Any]
    az: Dict[str, Any]
    best: Optional[Dict[str, Any]]
    seed_ce: float
    seed_pe: float
    spot: float
    symbol: str
    candles: Optional[List[Dict[str, Any]]]
    candles_1m: Optional[List[Dict[str, Any]]]
    order_blocks: Optional[List[Any]]
    cpr_rules: Optional[Dict[str, Any]]
    order_flow: Optional[Dict[str, Any]]


class SetupEngine(Protocol):
    name: str

    def stamp(self, ctx: EngineContext) -> None:
        """Mutate packet + sess in place; set packet['active_engine']."""
        ...
