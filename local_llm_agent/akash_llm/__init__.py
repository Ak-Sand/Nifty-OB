"""akash-llm-agent (Akash OS): Multi-Entity Personal AI OS powered by local Ollama."""

from akash_llm.assistant import run_personal_assistant
from akash_llm.client import OllamaClient, append_trace, format_history_messages, read_traces
from akash_llm.coding_agent import (
    AgentActionPlan,
    CodeEdit,
    apply_verified_file_edit,
    apply_yaml_config_updates,
)
from akash_llm.config import EntityRuntimeProfile, LLMConfig, PACKAGE_ROOT, default_config
from akash_llm.entities import AstroEntity, BaseEntity, DevEntity, GeneralEntity, TradingEntity
from akash_llm.journal import (
    OLLAMA_APP_DB,
    StandaloneJournalDB,
    append_daily_markdown,
    extract_session_facts,
    record_daily_entry,
    record_postmortem_and_extract_facts,
    sync_from_ollama_desktop,
    sync_to_ollama_desktop,
)
from akash_llm.memory import (
    UnifiedMemoryFabric,
    append_personal_note,
    load_personal_memory,
    record_sft_example,
)
from akash_llm.router import ChiefOfStaffRouter, RouteDecision

__all__ = [
    "AgentActionPlan",
    "AstroEntity",
    "BaseEntity",
    "ChiefOfStaffRouter",
    "CodeEdit",
    "DevEntity",
    "EntityRuntimeProfile",
    "GeneralEntity",
    "LLMConfig",
    "OLLAMA_APP_DB",
    "OllamaClient",
    "PACKAGE_ROOT",
    "RouteDecision",
    "StandaloneJournalDB",
    "TradingEntity",
    "UnifiedMemoryFabric",
    "append_daily_markdown",
    "append_personal_note",
    "append_trace",
    "apply_verified_file_edit",
    "apply_yaml_config_updates",
    "default_config",
    "extract_session_facts",
    "format_history_messages",
    "load_personal_memory",
    "read_traces",
    "record_daily_entry",
    "record_postmortem_and_extract_facts",
    "record_sft_example",
    "run_personal_assistant",
    "sync_from_ollama_desktop",
    "sync_to_ollama_desktop",
]
