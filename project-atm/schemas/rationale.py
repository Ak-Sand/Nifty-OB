"""Transparent trade provenance — what decided the trade, and whether an LLM spoke."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class GateResult(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class StrikePick(BaseModel):
    role: str  # short | wing
    symbol: str
    strike: float
    delta: Optional[float] = None
    mark: Optional[float] = None
    reason: str


class TradeRationale(BaseModel):
    cycle_id: str
    session_slot: str = ""
    llm_used: bool = False
    llm_model: Optional[str] = None
    llm_role: str = "none"  # none | narrative_only | decision
    decision_engine: str = "python_rules"
    strategy: str
    permission_from_brief: str
    permission_used: str
    forced: bool = False
    force_reasons: List[str] = Field(default_factory=list)
    structure: Dict[str, Any] = Field(default_factory=dict)
    gates: List[GateResult] = Field(default_factory=list)
    strategist: Dict[str, Any] = Field(default_factory=dict)
    candidate_evaluations: List[Dict[str, Any]] = Field(default_factory=list)
    principal: Dict[str, Any] = Field(default_factory=dict)
    cro: Dict[str, Any] = Field(default_factory=dict)
    strike_rules: Dict[str, Any] = Field(default_factory=dict)
    strikes: List[StrikePick] = Field(default_factory=list)
    narrative: str = ""
    summary_steps: List[str] = Field(default_factory=list)
