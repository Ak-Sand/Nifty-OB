"""Pydantic contracts between agents, risk, and execution."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class StrategyName(str, Enum):
    BULL_PUT_SPREAD = "BULL_PUT_SPREAD"
    BEAR_CALL_SPREAD = "BEAR_CALL_SPREAD"
    IRON_CONDOR = "IRON_CONDOR"


class TradePermission(str, Enum):
    SELL_PUT_SPREAD = "sell_put_spread"
    SELL_CALL_SPREAD = "sell_call_spread"
    IRON_CONDOR = "iron_condor"
    STAND_ASIDE = "stand_aside"


class DeskDecision(str, Enum):
    ENTER = "ENTER"
    STAND_ASIDE = "STAND_ASIDE"
    HOLD = "HOLD"
    TIGHTEN = "TIGHTEN"
    EXIT = "EXIT"
    PAUSE = "PAUSE"


class OptionLeg(BaseModel):
    product_id: int
    symbol: str
    side: Literal["buy", "sell"]
    size: int
    strike: float
    option_type: Literal["call", "put"]
    limit_price: Optional[float] = None
    mark_price: Optional[float] = None
    delta: Optional[float] = None


class StructureBrief(BaseModel):
    as_of: datetime
    spot: float
    symbol: str = "BTC"
    htf_bias: Literal["bull", "bear", "conflict", "shock"]
    location: Literal["premium", "discount", "value"]
    dealing_high: float
    dealing_low: float
    equilibrium: float
    atr_14: float
    ema_20: float
    ema_50: float
    rsi_14: float
    adx_14: float
    realized_vol_14: Optional[float] = None
    atm_iv: Optional[float] = None
    expected_move: Optional[float] = None
    expected_move_1sd_usd: Optional[float] = None
    iv_percentile: Optional[float] = None
    iv_minus_rv: Optional[float] = None
    skew_25d_rr: Optional[float] = None
    max_pain: Optional[float] = None
    call_wall: Optional[float] = None
    put_wall: Optional[float] = None
    call_oi_wall: Optional[float] = None
    put_oi_wall: Optional[float] = None
    funding: Optional[float] = None
    trade_permission: TradePermission
    gate_failures: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)


class StrategistSignal(BaseModel):
    market_condition: str = ""
    bias_accepted: Literal["bull", "bear", "conflict", "shock"]
    backdrop: Literal["risk_on", "risk_off", "neutral"]
    event_risk: Literal["clear", "elevated", "blackout"]
    candidate_strategies: List[StrategyName] = Field(default_factory=list)
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    risk_scale: float = Field(default=1.0, ge=0.25, le=1.0)
    target_delta: Optional[float] = Field(default=None, ge=0.10, le=0.35)
    wing_width_usd: Optional[float] = Field(default=None, ge=500.0, le=5000.0)
    drivers: List[str] = Field(default_factory=list)
    invalidation: str = ""
    narrative: str = ""


class StrategyEvaluation(BaseModel):
    strategy: StrategyName
    win_probability: float = Field(ge=0.0, le=1.0)
    delta_pop: float = Field(ge=0.0, le=1.0)
    lognormal_pop: float = Field(ge=0.0, le=1.0)
    expected_value: float
    credit_to_max_loss: float
    breakeven_cushion_pct: float
    spread_slippage_pct: float = 0.0
    score: float
    guardrail_passed: bool
    reject_reasons: List[str] = Field(default_factory=list)
    plan: TradePlan


class TradePlan(BaseModel):
    strategy: StrategyName
    expiry: str
    dte: int
    legs: List[OptionLeg]
    size: int
    estimated_credit: float
    max_loss: float
    short_strike: float
    wing_strike: float
    thesis: str = ""
    spot_at_entry: float
    symbol: str = "BTC"


class GuardrailVerdict(BaseModel):
    accepted: bool
    reasons: List[str] = Field(default_factory=list)


class ExecutionAuditResult(BaseModel):
    verified: bool
    expected_legs: int
    actual_live_legs: int
    risk_status: Literal["HEDGED", "NAKED_ALERT", "EMPTY"]
    audit_summary: str


class ActiveSpread(BaseModel):
    id: str
    strategy: StrategyName
    expiry: str
    dte_at_entry: int
    legs: List[OptionLeg]
    size: int
    entry_credit: float
    max_loss: float
    short_strike: float
    wing_strike: float
    spot_at_entry: float
    opened_at: datetime
    thesis: str = ""
    symbol: str = "BTC"
    stop_fraction: float = 0.60
    tp_capture: float = 0.55
    mark: float = 0.0
    pnl: float = 0.0
    credit_captured_pct: float = 0.0
    mfe: float = 0.0
    mae: float = 0.0
    status: Literal["open", "closing", "closed"] = "open"
    rationale: Optional[Dict[str, Any]] = None
    audit_status: Optional[Dict[str, Any]] = None


class ExitDecision(BaseModel):
    should_exit: bool
    reason: str = ""
    credit_captured_pct: float = 0.0
    pnl: float = 0.0


class TradeRecord(BaseModel):
    id: str
    strategy: StrategyName
    expiry: str
    entry_credit: float
    exit_debit: float
    pnl: float
    fees: float = 0.0
    hold_hours: float
    mfe: float
    mae: float
    exit_reason: str
    thesis: str = ""
    lesson_repeat: str = ""
    lesson_avoid: str = ""
    closed_at: datetime
    opened_at: datetime
    meta: Dict[str, Any] = Field(default_factory=dict)


class PrincipalCommand(BaseModel):
    id: Optional[int] = None
    command: str
    payload: str = ""
    status: Literal["pending", "done", "rejected"] = "pending"
    result: str = ""
    created_at: Optional[datetime] = None
