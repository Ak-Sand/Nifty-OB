"""Application settings loaded from YAML and environment."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List, Tuple

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]
YAML_PATH = Path(__file__).with_name("settings.yaml")


def _load_yaml() -> dict:
    if not YAML_PATH.exists():
        return {}
    with YAML_PATH.open() as fh:
        return yaml.safe_load(fh) or {}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    delta_api_key: str = ""
    delta_api_secret: str = ""
    delta_env: str = "india"  # india | testnet
    dry_run: bool = True
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5-coder:14b"
    ollama_chat_model: str = "qwen2.5:14b"
    ollama_num_ctx: int = 8192
    ollama_num_predict: int = 900
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    dashboard_token: str = "change-me"
    starting_capital: float = 100_000.0

    universe: List[str] = Field(default_factory=lambda: ["BTC"])
    symbols: List[str] = Field(default_factory=lambda: ["BTC", "ETH"])
    symbol_configs: dict = Field(
        default_factory=lambda: {
            "BTC": {"live_enabled": True, "scan_only": False},
            "ETH": {"live_enabled": False, "scan_only": True},
        }
    )
    live_day_target: int = 100
    target_dte: int = 15
    dte_window: Tuple[int, int] = (14, 16)
    min_dte_new_credit: int = 7
    wing_width_usd: float = 2000.0
    short_delta_target: float = 0.25
    tp_capture: float = 0.55
    tp_early_capture: float = 0.35
    mfe_protect_giveback: float = 0.15
    stop_fraction_of_max_loss: float = 0.60
    credit_stop_multiple: float = 1.30
    risk_pct_equity: float = 0.15
    max_portfolio_risk_pct: float = 0.25
    max_lots: int = 1
    max_bid_ask: float = 0.15
    eth_max_bid_ask: float = 0.10
    min_credit: float = 0.05
    contract_value: float = 0.001
    daily_loss_budget_pct: float = 0.25
    kill_switch_drawdown_pct: float = 0.50
    rearm_cooldown_minutes: int = 30
    management_interval_seconds: int = 300
    mtm_interval_seconds: int = 5
    reconcile_interval_seconds: int = 10
    sentinel_interval_seconds: int = 3600
    telegram_monitor_interval_seconds: int = 900
    confirm_before_entry: bool = False
    structure_interval_seconds: int = 14400
    forced_close_dte: int = 3
    scan_interval_seconds: int = 60
    entry_on_1h_close: bool = True
    rules_only_fallback: bool = True
    monthly_growth_benchmark_pct: float = 0.045
    trigger_times_ist: List[str] = Field(default_factory=lambda: ["09:30", "13:50", "19:35"])
    trigger_window_minutes: int = 15
    hourly_strategist: bool = True
    hourly_strategist_minute_ist: int = 5
    quiet_unchanged_stand_aside: bool = True
    min_win_probability: float = 0.65
    us_cash_open_block_utc: Tuple[str, str] = ("13:30", "14:00")
    funding_block_minutes: int = 30

    @property
    def rest_base(self) -> str:
        if self.delta_env == "testnet":
            return "https://cdn-ind.testnet.deltaex.org"
        return "https://api.india.delta.exchange"

    @property
    def ws_base(self) -> str:
        if self.delta_env == "testnet":
            return "wss://socket-ind.testnet.deltaex.org"
        return "wss://socket.india.delta.exchange"

    @property
    def db_path(self) -> Path:
        return ROOT / "data" / "atm.db"


@lru_cache
def get_settings() -> Settings:
    raw = _load_yaml()
    # Flatten yaml into kwargs; env still wins via BaseSettings.
    kwargs = dict(raw)
    if "dte_window" in kwargs and isinstance(kwargs["dte_window"], list):
        kwargs["dte_window"] = tuple(kwargs["dte_window"])
    if "us_cash_open_block_utc" in kwargs and isinstance(kwargs["us_cash_open_block_utc"], list):
        kwargs["us_cash_open_block_utc"] = tuple(kwargs["us_cash_open_block_utc"])
    return Settings(**kwargs)
