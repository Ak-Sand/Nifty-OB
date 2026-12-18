"""Project ATM Dashboard Agent adapter wired into standalone akash_llm package."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from akash_llm.assistant import run_personal_assistant
from akash_llm.client import OllamaClient
from akash_llm.coding_agent import (
    AgentActionPlan,
    CodeEdit,
    apply_verified_file_edit as _apply_edit,
    apply_yaml_config_updates,
    run_project_tests,
)
from akash_llm.config import LLMConfig
from config.settings import ROOT, Settings, YAML_PATH, get_settings
from memory.personal_memory import append_personal_note, load_personal_memory, record_sft_example

PROMPT = ROOT / "prompts" / "dashboard_agent_system.txt"
BACKUP_DIR = ROOT / "logs" / "backups"

DashboardAgentPlan = AgentActionPlan

ALLOWED_CONFIG_KEYS = {
    "target_dte",
    "dte_window",
    "min_dte_new_credit",
    "wing_width_usd",
    "short_delta_target",
    "tp_capture",
    "tp_early_capture",
    "mfe_protect_giveback",
    "stop_fraction_of_max_loss",
    "risk_pct_equity",
    "max_lots",
    "max_bid_ask",
    "min_credit",
    "daily_loss_budget_pct",
    "kill_switch_drawdown_pct",
    "rearm_cooldown_minutes",
    "mtm_interval_seconds",
    "scan_interval_seconds",
    "telegram_monitor_interval_seconds",
    "confirm_before_entry",
    "forced_close_dte",
    "ollama_model",
    "ollama_chat_model",
    "ollama_num_ctx",
    "ollama_num_predict",
    "rules_only_fallback",
    "monthly_growth_benchmark_pct",
    "trigger_times_ist",
    "trigger_window_minutes",
    "min_win_probability",
    "us_cash_open_block_utc",
    "funding_block_minutes",
}

ATM_KEYWORD_MAP = {
    ("exit", "tp", "stop", "mtm", "mfe"): "execution/optimum_exit.py",
    ("probability", "pop", "score", "ranking"): "quant/probability_scorer.py",
    ("strike", "wing", "delta", "expiry", "dte"): "quant/strike_engineer.py",
    ("trigger", "schedule", "blackout", "funding", "ist"): "quant/session_schedule.py",
    ("guardrail", "risk", "cro", "lot", "naked"): "risk/guardrails.py",
    ("brief", "ema", "adx", "rsi", "iv", "structure"): "quant/structure_brief.py",
    ("telegram", "notification", "button", "alert"): "notifications/telegram_bot.py",
    ("prompt", "strategist"): "prompts/strategist_system.txt",
    ("entry",): "prompts/entry_system.txt",
    ("config", "setting", "yaml"): "config/settings.yaml",
}

ATM_ACTION_CUES = (
    "scan",
    "analyze market",
    "check market now",
    "run market check",
    "pause",
    "resume",
    "flatten",
    "close spread",
    "close position",
    "arm live",
    "arm paper",
)

ATM_DOMAIN_REF = (
    "- Blackout Windows: Entries pause 30m around Delta 8h BTC funding (00:00, 08:00, 16:00 UTC) and during US equity cash open (13:30-14:00 UTC). During these windows or extreme shock events, `SHOCK_BLACKOUT` is triggered.\n"
    "- Triggers: 09:30, 13:50, 19:35 IST (outside blackouts).\n"
    "- Strategy Selection: Ollama classifies condition & proposes defined-risk spreads -> Python calculates Delta + log-normal Win Probability (PoP >= 65%) + EV -> CRO guardrails validate."
)


def _run_tests() -> tuple[bool, str]:
    return run_project_tests(ROOT)


def apply_config_updates(updates: Dict[str, Any]) -> Dict[str, Any]:
    def _validate(merged: Dict[str, Any]) -> None:
        tk = dict(merged)
        if "dte_window" in tk and isinstance(tk["dte_window"], list):
            tk["dte_window"] = tuple(tk["dte_window"])
        if "us_cash_open_block_utc" in tk and isinstance(tk["us_cash_open_block_utc"], list):
            tk["us_cash_open_block_utc"] = tuple(tk["us_cash_open_block_utc"])
        Settings(**tk)

    res = apply_yaml_config_updates(
        YAML_PATH,
        BACKUP_DIR,
        updates,
        allowed_keys=ALLOWED_CONFIG_KEYS,
        validator=_validate,
    )
    if res.get("ok"):
        get_settings.cache_clear()
    return res


def apply_verified_file_edit(
    rel_path: str,
    edits: List[CodeEdit],
    new_content: str = "",
    *,
    run_tests_gate: bool = True,
) -> Dict[str, Any]:
    return _apply_edit(
        ROOT,
        rel_path,
        edits,
        new_content,
        backup_dir=BACKUP_DIR,
        run_tests_gate=run_tests_gate,
        test_runner=lambda _: _run_tests(),
    )


async def run_dashboard_agent(
    user_prompt: str,
    context: Dict[str, Any],
    settings: Settings,
    history: Optional[List[Dict[str, str]]] = None,
) -> tuple[DashboardAgentPlan, bool, Dict[str, str]]:
    from agents.ollama_client import TRACE_PATH

    cfg = LLMConfig(
        ollama_host=settings.ollama_host,
        ollama_model=settings.ollama_model,
        ollama_chat_model=settings.ollama_chat_model,
        ollama_num_ctx=settings.ollama_num_ctx,
        ollama_num_predict=settings.ollama_num_predict,
        ollama_repeat_penalty=1.15,
        history_window=4,
    )
    client = OllamaClient(cfg, trace_path=TRACE_PATH)

    # Preserve test monkeypatch hooks on agents.dashboard_agent.{ask_text,append_personal_note,load_personal_memory,record_sft_example}
    return await run_personal_assistant(
        user_prompt,
        client=client,
        config=cfg,
        project_root=ROOT,
        context=context,
        history=history,
        domain_reference=ATM_DOMAIN_REF,
        extra_action_cues=ATM_ACTION_CUES,
        keyword_map=ATM_KEYWORD_MAP,
        yaml_config_path=YAML_PATH,
        action_prompt_path=PROMPT,
    )
