"""Configuration and per-entity runtime profiles for Akash OS (akash-llm-agent)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class EntityRuntimeProfile:
    """Per-entity Ollama sampling and context budget parameters."""

    domain: str
    model: Optional[str] = None
    temperature: float = 0.25
    num_ctx: int = 8192
    num_predict: int = 900
    repeat_penalty: float = 1.15
    history_window: int = 4


DEFAULT_ENTITY_PROFILES: Dict[str, EntityRuntimeProfile] = {
    "TRADING": EntityRuntimeProfile(
        domain="TRADING",
        temperature=0.15,
        num_ctx=8192,
        num_predict=900,
        repeat_penalty=1.15,
        history_window=4,
    ),
    "DEV": EntityRuntimeProfile(
        domain="DEV",
        temperature=0.20,
        num_ctx=8192,
        num_predict=900,
        repeat_penalty=1.15,
        history_window=4,
    ),
    "ASTRO": EntityRuntimeProfile(
        domain="ASTRO",
        temperature=0.35,
        num_ctx=8192,
        num_predict=900,
        repeat_penalty=1.15,
        history_window=4,
    ),
    "GENERAL": EntityRuntimeProfile(
        domain="GENERAL",
        temperature=0.40,
        num_ctx=8192,
        num_predict=900,
        repeat_penalty=1.15,
        history_window=4,
    ),
    "SCRUM": EntityRuntimeProfile(
        domain="SCRUM",
        temperature=0.20,
        num_ctx=8192,
        num_predict=900,
        repeat_penalty=1.15,
        history_window=4,
    ),
    "ROUTER": EntityRuntimeProfile(
        domain="ROUTER",
        temperature=0.05,
        num_ctx=4096,
        num_predict=256,
        repeat_penalty=1.10,
        history_window=2,
    ),
}


class LLMConfig(BaseSettings):
    """Global Ollama, server, and storage configuration loaded from .env / env."""

    model_config = SettingsConfigDict(
        env_file=str(PACKAGE_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5-coder:14b"
    ollama_chat_model: str = "qwen2.5:14b"
    ollama_router_model: str = ""
    ollama_trading_model: str = ""
    ollama_dev_model: str = "qwen2.5-coder:14b"
    ollama_astro_model: str = ""
    ollama_general_model: str = ""
    ollama_num_ctx: int = 8192
    ollama_num_predict: int = 900
    ollama_repeat_penalty: float = 1.15
    ollama_timeout_seconds: float = 120.0
    history_window: int = 4
    enable_tool_calling: bool = True
    max_tool_steps: int = 6
    enable_llm_router: bool = False
    llm_server_token: str = "change-me"
    atm_desk_url: str = "http://127.0.0.1:8787"

    data_dir: Path = Field(default_factory=lambda: PACKAGE_ROOT / "data")
    logs_dir: Path = Field(default_factory=lambda: PACKAGE_ROOT / "logs")

    @property
    def memory_path(self) -> Path:
        return self.data_dir / "personal_memory.md"

    @property
    def trace_path(self) -> Path:
        return self.logs_dir / "llm_trace.jsonl"

    @property
    def sft_path(self) -> Path:
        return self.logs_dir / "sft_dataset.jsonl"

    @property
    def journal_db_path(self) -> Path:
        return self.data_dir / "llm_journal.db"

    @property
    def tickets_path(self) -> Path:
        return self.data_dir / "tickets.json"

    @property
    def backlog_path(self) -> Path:
        return PACKAGE_ROOT / "BACKLOG.md"

    def profile_for(self, domain: str) -> EntityRuntimeProfile:
        """Return effective runtime profile for an entity domain."""
        key = domain.strip().upper()
        base = DEFAULT_ENTITY_PROFILES.get(key, DEFAULT_ENTITY_PROFILES["GENERAL"])
        domain_override = {
            "TRADING": self.ollama_trading_model,
            "DEV": self.ollama_dev_model,
            "ASTRO": self.ollama_astro_model,
            "GENERAL": self.ollama_general_model,
            "ROUTER": self.ollama_router_model,
        }.get(key, "")
        chosen_model = (domain_override or self.ollama_chat_model or self.ollama_model).strip()
        return EntityRuntimeProfile(
            domain=base.domain,
            model=chosen_model,
            temperature=base.temperature,
            num_ctx=min(base.num_ctx, self.ollama_num_ctx) if self.ollama_num_ctx > 0 else base.num_ctx,
            num_predict=min(base.num_predict, self.ollama_num_predict) if self.ollama_num_predict > 0 else base.num_predict,
            repeat_penalty=self.ollama_repeat_penalty or base.repeat_penalty,
            history_window=min(base.history_window, max(1, self.history_window)),
        )


def default_config(
    *,
    ollama_host: Optional[str] = None,
    ollama_model: Optional[str] = None,
    ollama_chat_model: Optional[str] = None,
    ollama_num_ctx: Optional[int] = None,
    ollama_num_predict: Optional[int] = None,
    ollama_repeat_penalty: Optional[float] = None,
    history_window: Optional[int] = None,
    data_dir: Optional[Path] = None,
    logs_dir: Optional[Path] = None,
) -> LLMConfig:
    """Create an LLMConfig instance with selective keyword overrides."""
    overrides: Dict[str, object] = {}
    if ollama_host is not None:
        overrides["ollama_host"] = ollama_host
    if ollama_model is not None:
        overrides["ollama_model"] = ollama_model
    if ollama_chat_model is not None:
        overrides["ollama_chat_model"] = ollama_chat_model
    if ollama_num_ctx is not None:
        overrides["ollama_num_ctx"] = ollama_num_ctx
    if ollama_num_predict is not None:
        overrides["ollama_num_predict"] = ollama_num_predict
    if ollama_repeat_penalty is not None:
        overrides["ollama_repeat_penalty"] = ollama_repeat_penalty
    if history_window is not None:
        overrides["history_window"] = history_window
    if data_dir is not None:
        overrides["data_dir"] = data_dir
    if logs_dir is not None:
        overrides["logs_dir"] = logs_dir
    return LLMConfig(**overrides)
