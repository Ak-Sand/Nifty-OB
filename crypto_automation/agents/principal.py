"""Principal — sole commander. Departments report up; Akash commands land here."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from loguru import logger

from schemas.contracts import DeskDecision


@dataclass
class DeskState:
    paused: bool = False
    kill_switch: bool = False
    untracked_exchange_position: bool = False
    last_close_at: Optional[datetime] = None
    day_pnl: float = 0.0
    peak_equity: float = 0.0
    equity: float = 0.0
    live_days: int = 0
    last_decision: DeskDecision = DeskDecision.STAND_ASIDE
    last_brief: str = ""
    armed_live: bool = False


class Principal:
    def __init__(self, starting_capital: float, rearm_cooldown_minutes: int = 30):
        self.state = DeskState(
            equity=starting_capital,
            peak_equity=starting_capital,
        )
        self.rearm_cooldown = timedelta(minutes=rearm_cooldown_minutes)

    def can_enter(self) -> tuple[bool, str]:
        if self.state.paused:
            return False, "paused"
        if self.state.kill_switch:
            return False, "kill_switch"
        if self.state.untracked_exchange_position:
            return False, "untracked_exchange_position"
        if self.state.last_close_at:
            elapsed = datetime.now(timezone.utc) - self.state.last_close_at
            if elapsed < self.rearm_cooldown:
                remaining = int((self.rearm_cooldown - elapsed).total_seconds() / 60)
                return False, f"cooldown_{remaining}m"
        return True, "armed"

    def decide_entry(self, entry_ok: bool, thesis: str) -> DeskDecision:
        ok, reason = self.can_enter()
        if not ok:
            self.state.last_decision = DeskDecision.PAUSE if reason == "paused" else DeskDecision.STAND_ASIDE
            self.state.last_brief = reason
            return self.state.last_decision
        if not entry_ok:
            self.state.last_decision = DeskDecision.STAND_ASIDE
            self.state.last_brief = thesis
            return DeskDecision.STAND_ASIDE
        self.state.last_decision = DeskDecision.ENTER
        self.state.last_brief = thesis
        return DeskDecision.ENTER

    def apply_command(self, command: str, payload: str = "") -> str:
        cmd = command.strip().lower()
        if cmd == "pause":
            self.state.paused = True
            return "entries paused"
        if cmd == "resume":
            self.state.paused = False
            return "entries resumed"
        if cmd == "flatten":
            return "flatten_requested"
        if cmd.startswith("note"):
            return f"note_stored:{payload or cmd}"
        if cmd == "arm paper":
            self.state.armed_live = False
            return "paper mode"
        if cmd == "arm live":
            self.state.armed_live = True
            return "live armed (still requires DRY_RUN=false)"
        if cmd == "status":
            return (
                f"equity={self.state.equity:.2f} dd_peak={self.state.peak_equity:.2f} "
                f"paused={self.state.paused} kill={self.state.kill_switch} "
                f"decision={self.state.last_decision} brief={self.state.last_brief}"
            )
        if cmd == "lessons":
            return "see lessons table"
        logger.info("Unknown principal command: {}", command)
        return f"unknown:{command}"

    def on_pnl(self, pnl: float) -> None:
        self.state.equity += pnl
        self.state.day_pnl += pnl
        self.state.peak_equity = max(self.state.peak_equity, self.state.equity)
        self.state.last_close_at = datetime.now(timezone.utc)
        return

    def hydrate(self, snapshot: dict, kill_switch_drawdown_pct: float) -> None:
        """Restore persisted equity, peak, day PnL, cooldown, and kill-switch on restart."""
        equity = float(snapshot.get("equity", self.state.equity))
        peak = max(float(snapshot.get("peak_equity", equity)), equity)
        self.state.equity = equity
        self.state.peak_equity = peak
        self.state.day_pnl = float(snapshot.get("day_pnl", 0.0))
        last_close_raw = snapshot.get("last_close_at")
        if last_close_raw:
            try:
                dt = datetime.fromisoformat(str(last_close_raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                self.state.last_close_at = dt
            except ValueError:
                pass
        dd = 0.0 if peak <= 0 else (peak - equity) / peak
        if dd >= kill_switch_drawdown_pct:
            self.state.kill_switch = True
