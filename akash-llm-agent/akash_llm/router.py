"""Central Chief-of-Staff Intent Classifier and Multi-Entity Synthesizer."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from akash_llm.coding_agent import AgentActionPlan
from akash_llm.entities.astro_entity import AstroEntity
from akash_llm.entities.base import BaseEntity, EntityContext, EntityResult
from akash_llm.entities.dev_entity import DevEntity, is_dev_action_prompt
from akash_llm.entities.general_entity import GeneralEntity
from akash_llm.entities.trading_entity import TradingEntity, _detect_desk_command

EntityName = Literal["TRADING", "DEV", "ASTRO", "GENERAL"]
PrimaryRoute = Literal["TRADING", "DEV", "ASTRO", "GENERAL", "MULTI"]

PREFIX_OVERRIDES: Dict[str, EntityName] = {
    "/trade": "TRADING",
    "/trading": "TRADING",
    "/dev": "DEV",
    "/code": "DEV",
    "/astro": "ASTRO",
    "/life": "GENERAL",
    "/general": "GENERAL",
}

DOMAIN_KEYWORDS: Dict[EntityName, Tuple[str, ...]] = {
    "TRADING": (
        "trade", "spread", "spr-", "btc", "btcusd", "nifty", "option", "call", "put",
        "delta", "gamma", "theta", "vega", "iv", "rvol", "margin", "mtm", "pnl", "upnl",
        "blackout", "shock_blackout", "atm desk", "guardrail", "cro", "pop", "strike",
        "expiry", "dte", "flatten", "scan", "credit", "iron_condor", "bear_call", "bull_put",
        "cfo", "equity", "trigger", "placed", "position", "funding window",
    ),
    "DEV": (
        "python", "sql", "snowflake", "databricks", "aws", "fastapi", "git", "pytest",
        "debug", "refactor", "architecture", "docker", "uvicorn", "pydantic", "httpx",
        "sqlite", "schema", "bug", "error", "traceback", "function", "class", "module",
        "edit ", "code", ".py", ".yaml", ".json", "config_update", "prompt ", "api ",
    ),
    "ASTRO": (
        "astro", "horoscope", "natal", "chart", "dasha", "mahadasha", "antardasha",
        "bhukti", "transit", "planet", "nakshatra", "rasi", "lagna", "kundli", "panchang",
        "tithi", "rahu", "ketu", "saturn", "jupiter", "coimbatore", "auspicious",
        "1996", "jyotish", "muhurat",
    ),
    "GENERAL": (
        "workout", "cricket", "gym", "fitness", "travel", "trip", "flight", "hotel",
        "finance", "sip", "mutual fund", "budget", "schedule", "routine", "habit",
        "meal", "diet", "vacation", "weekend", "book", "movie",
    ),
}

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


class RouteClassificationOut(BaseModel):
    """Schema validated when Ollama classifies ambiguous prompts."""

    primary_entity: PrimaryRoute = "GENERAL"
    entities: List[EntityName] = Field(default_factory=lambda: ["GENERAL"])
    reason: str = ""
    needs_raw_logs: bool = False


class RouteDecision(BaseModel):
    """Final routing output exposed by API endpoints and diagnostics."""

    primary_entity: PrimaryRoute
    entities: List[EntityName]
    reason: str
    needs_raw_logs: bool = False
    explicit_prefix: str = ""
    clean_prompt: str


def wants_raw_payload(prompt: str) -> bool:
    """Only attach verbose raw logs/JSON when explicitly requested by the user."""
    q = prompt.lower()
    return any(k in q for k in ("raw log", "raw json", "raw payload", "full payload", "full trace", "dump json"))


def extract_prefix_override(prompt: str) -> Tuple[Optional[EntityName], str, str]:
    """Check for instant direct-routing commands (/trade, /dev, /astro, /life)."""
    stripped = prompt.strip()
    low = stripped.lower()
    for prefix, target in PREFIX_OVERRIDES.items():
        if low == prefix or low.startswith(prefix + " "):
            rest = stripped[len(prefix) :].strip()
            return target, prefix, rest or stripped
    return None, "", stripped


def heuristic_classify(prompt: str, *, has_desk_context: bool = False) -> RouteDecision:
    """Fast deterministic intent classifier used before falling back to LLM routing."""
    override, prefix, clean = extract_prefix_override(prompt)
    raw_flag = wants_raw_payload(clean)
    if override is not None:
        return RouteDecision(
            primary_entity=override,
            entities=[override],
            reason=f"Explicit prefix override '{prefix}'",
            needs_raw_logs=raw_flag,
            explicit_prefix=prefix,
            clean_prompt=clean,
        )

    # Code, config, or prompt edits bypass conversational ambiguity and go straight to DevEntity
    if is_dev_action_prompt(clean) and not _detect_desk_command(clean):
        return RouteDecision(
            primary_entity="DEV",
            entities=["DEV"],
            reason="Detected code/config/prompt edit request",
            needs_raw_logs=raw_flag,
            clean_prompt=clean,
        )

    low = clean.lower()
    scores: Dict[EntityName, int] = {}
    for domain, cues in DOMAIN_KEYWORDS.items():
        hits = sum(1 for cue in cues if cue in low)
        if hits > 0:
            scores[domain] = hits

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    if len(ranked) >= 2 and ranked[1][1] >= 2 and ranked[0][1] <= ranked[1][1] + 1:
        top_two: List[EntityName] = [ranked[0][0], ranked[1][0]]
        return RouteDecision(
            primary_entity="MULTI",
            entities=top_two,
            reason=f"Multi-domain query spanning {top_two[0]} and {top_two[1]}",
            needs_raw_logs=raw_flag,
            clean_prompt=clean,
        )

    if len(ranked) == 1 or (len(ranked) >= 2 and ranked[0][1] >= 1):
        winner = ranked[0][0]
        return RouteDecision(
            primary_entity=winner,
            entities=[winner],
            reason=f"Matched {winner} domain keywords ({ranked[0][1]} hit(s))",
            needs_raw_logs=raw_flag,
            clean_prompt=clean,
        )

    # Contextual hint: inside ATM Desk without other cues and asking about status -> TRADING
    if has_desk_context and any(k in low for k in ("status", "why", "placed", "what happened", "check")):
        return RouteDecision(
            primary_entity="TRADING",
            entities=["TRADING"],
            reason="Active ATM Desk context with status query",
            needs_raw_logs=raw_flag,
            clean_prompt=clean,
        )

    return RouteDecision(
        primary_entity="GENERAL",
        entities=["GENERAL"],
        reason="No specialist keywords matched; defaulted to GENERAL",
        needs_raw_logs=raw_flag,
        clean_prompt=clean,
    )


class ChiefOfStaffRouter:
    """Routes user prompts to isolated specialist entities and synthesizes MULTI responses."""

    def __init__(self) -> None:
        self._entities: Dict[EntityName, BaseEntity] = {
            "TRADING": TradingEntity(),
            "DEV": DevEntity(),
            "ASTRO": AstroEntity(),
            "GENERAL": GeneralEntity(),
        }

    def entity_for(self, name: EntityName) -> BaseEntity:
        return self._entities[name]

    async def classify(self, prompt: str, ectx: EntityContext, *, allow_llm_fallback: bool = True) -> RouteDecision:
        """Classify intent via prefix override -> deterministic scorer -> optional fast LLM router."""
        has_desk_ctx = bool(ectx.raw_context and ("open_spread" in ectx.raw_context or "cfo" in ectx.raw_context or "equity" in ectx.raw_context))
        decision = heuristic_classify(prompt, has_desk_context=has_desk_ctx)

        if decision.explicit_prefix or decision.primary_entity != "GENERAL":
            return decision

        # Ambiguous general prompts: optionally consult Ollama router when configured
        if allow_llm_fallback and ectx.config.ollama_host:
            rpath = PROMPTS_DIR / "router_system.txt"
            sys_p = rpath.read_text(encoding="utf-8").strip() if rpath.exists() else "Classify into TRADING, DEV, ASTRO, GENERAL, or MULTI."
            prof = ectx.config.profile_for("ROUTER")
            # Avoid router HTTP call if the caller mocked only ask_text or host is unreachable in unit tests
            llm_out = await ectx.client.ask_json(
                sys_p,
                f"User Message: {decision.clean_prompt}",
                RouteClassificationOut,
                role="router_classify",
                model_override=prof.model,
                temperature=prof.temperature,
                num_ctx=prof.num_ctx,
                num_predict=prof.num_predict,
                repeat_penalty=prof.repeat_penalty,
            )
            if llm_out is not None and llm_out.entities:
                return RouteDecision(
                    primary_entity=llm_out.primary_entity,
                    entities=llm_out.entities[:2],
                    reason=llm_out.reason or "LLM router classification",
                    needs_raw_logs=decision.needs_raw_logs or llm_out.needs_raw_logs,
                    clean_prompt=decision.clean_prompt,
                )
        return decision

    async def dispatch(self, ectx: EntityContext, *, use_llm_router: bool = False) -> Tuple[RouteDecision, EntityResult]:
        """Classify and execute single or MULTI specialist entities cleanly."""
        decision = await self.classify(ectx.user_prompt, ectx, allow_llm_fallback=use_llm_router)
        scoped_ctx = EntityContext(
            user_prompt=decision.clean_prompt,
            config=ectx.config,
            client=ectx.client,
            registry=ectx.registry,
            memory_fabric=ectx.memory_fabric,
            project_root=ectx.project_root,
            raw_context=ectx.raw_context,
            history=ectx.history,
            domain_reference=ectx.domain_reference,
            extra_action_cues=ectx.extra_action_cues,
            keyword_map=ectx.keyword_map,
            yaml_config_path=ectx.yaml_config_path,
            action_prompt_path=ectx.action_prompt_path,
            chat_prompt_path=ectx.chat_prompt_path,
            memory_path=ectx.memory_path,
            sft_path=ectx.sft_path,
            include_raw_logs=decision.needs_raw_logs or ectx.include_raw_logs,
            memory_loader=ectx.memory_loader,
            sft_recorder=ectx.sft_recorder,
        )

        if decision.primary_entity != "MULTI" or len(decision.entities) <= 1:
            target = decision.entities[0]
            res = await self.entity_for(target).run(scoped_ctx)
            res.metadata.update({"route": decision.model_dump()})
            return decision, res

        # Execute each intersecting specialist cleanly in parallel, then synthesize
        results: List[EntityResult] = await asyncio.gather(
            *(self.entity_for(name).run(scoped_ctx) for name in decision.entities[:2])
        )
        # Prefer actionable plan mode if any sub-entity returned a desk/code/config action
        action_res = next((r for r in results if r.plan.mode != "answer"), None)
        sections = [f"## {r.domain} Specialist\n{r.plan.reply}" for r in results]
        combined_reply = "\n\n---\n\n".join(sections)

        final_plan = (
            action_res.plan.model_copy(update={"reply": combined_reply})
            if action_res is not None
            else AgentActionPlan(reply=combined_reply, mode="answer")
        )
        merged_state = {r.domain: r.live_state for r in results}
        synth = EntityResult(
            domain="MULTI",
            plan=final_plan,
            llm_used=any(r.llm_used for r in results),
            live_state=merged_state,
            metadata={"route": decision.model_dump(), "sub_entities": [r.domain for r in results]},
        )
        return decision, synth
