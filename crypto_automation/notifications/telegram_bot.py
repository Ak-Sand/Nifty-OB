"""Telegram notifier, inline button menus & conversational polling for Project ATM."""

from __future__ import annotations

import asyncio
import html
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional

import httpx
from loguru import logger

from config.settings import Settings
from schemas.contracts import (
    ActiveSpread,
    StrategyEvaluation,
    StrategistSignal,
    StructureBrief,
    TradeRecord,
)


@dataclass
class TelegramEvent:
    kind: Literal["command", "text", "callback"]
    value: str
    callback_id: str = ""


def flat_menu_buttons() -> List[List[Dict[str, str]]]:
    return [
        [
            {"text": "🔍 Scan Market Now", "callback_data": "scan_now"},
            {"text": "📈 CFO Report", "callback_data": "cfo"},
        ],
        [
            {"text": "📊 Status", "callback_data": "status"},
            {"text": "⏸ Pause", "callback_data": "pause"},
        ],
    ]


def open_position_buttons() -> List[List[Dict[str, str]]]:
    return [
        [
            {"text": "📊 Live MTM", "callback_data": "refresh_mtm"},
            {"text": "🧠 Ask AI Review", "callback_data": "ai_review"},
        ],
        [
            {"text": "🛑 Flatten Spread", "callback_data": "flatten_ask"},
            {"text": "📈 CFO Report", "callback_data": "cfo"},
        ],
    ]


def flatten_confirm_buttons() -> List[List[Dict[str, str]]]:
    return [
        [
            {"text": "✅ Yes, Close Spread Now", "callback_data": "flatten_do"},
            {"text": "Cancel", "callback_data": "cancel"},
        ]
    ]


def entry_confirm_buttons(cycle_id: str) -> List[List[Dict[str, str]]]:
    return [
        [
            {"text": "✅ Place Live Trade", "callback_data": f"approve:{cycle_id}"},
            {"text": "❌ Skip", "callback_data": f"skip:{cycle_id}"},
        ]
    ]


def pending_action_buttons(action_id: str, label: str = "Execute Action") -> List[List[Dict[str, str]]]:
    return [
        [
            {"text": f"✅ Approve: {label[:20]}", "callback_data": f"act_approve:{action_id}"},
            {"text": "❌ Reject", "callback_data": f"act_reject:{action_id}"},
        ]
    ]


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def format_market_and_strategies_msg(
    *,
    slot_label: str,
    brief: StructureBrief,
    signal: StrategistSignal,
    strat_prov: Dict[str, Any],
    evaluations: List[StrategyEvaluation],
    best_eval: Optional[StrategyEvaluation],
    decision_label: str,
    thesis: str,
) -> str:
    source = (
        f"Ollama ({strat_prov.get('llm_model')})"
        if strat_prov.get("llm_used")
        else "Rules Fallback (Ollama offline)"
    )
    iv_txt = f"{brief.atm_iv:.1f}%" if brief.atm_iv is not None else "—"
    rvol_txt = f"{brief.realized_vol_14:.1f}%" if brief.realized_vol_14 is not None else "—"
    drivers = ", ".join(signal.drivers[:3]) if signal.drivers else "—"

    lines = [
        f"<b>🤖 Project ATM — Trigger [{_esc(slot_label)}]</b>",
        f"<i>Source: {_esc(source)}</i>",
        "",
        "<b>1️⃣ Market Condition</b>",
        f"• Condition: <b>{_esc(signal.market_condition or 'UNKNOWN')}</b>",
        f"• BTC Spot: <code>${brief.spot:,.1f}</code> | HTF Bias: <b>{_esc(brief.htf_bias)}</b> | Loc: <b>{_esc(brief.location)}</b>",
        f"• ATM IV: <code>{iv_txt}</code> | RVol(14): <code>{rvol_txt}</code> | ADX: <code>{brief.adx_14:.1f}</code> | Event: <b>{_esc(signal.event_risk)}</b>",
        f"• Drivers: {_esc(drivers)}",
        f"• LLM View: {_esc(signal.narrative)}",
        "",
        "<b>2️⃣ Suggested Strategies &amp; Win Probability</b>",
    ]

    if not signal.candidate_strategies:
        lines.append("• No trade strategies suggested (standing aside).")
    else:
        lines.append(
            "• LLM Suggested: "
            + ", ".join(f"<code>{_esc(s.value)}</code>" for s in signal.candidate_strategies)
        )

    if evaluations:
        for idx, ev in enumerate(evaluations, start=1):
            badge = "✅" if (best_eval and ev.strategy == best_eval.strategy and ev.guardrail_passed) else ("☑️" if ev.guardrail_passed else "❌")
            reason = "PASS" if ev.guardrail_passed else ", ".join(ev.reject_reasons)
            lines.append(
                f"{idx}. {badge} <b>{_esc(ev.strategy.value)}</b> — "
                f"Win Prob: <b>{ev.win_probability:.1%}</b> | "
                f"Credit: <code>${ev.plan.estimated_credit:.2f}</code> | "
                f"MaxLoss: <code>${ev.plan.max_loss:.2f}</code> | "
                f"EV: <code>${ev.expected_value:.3f}</code> ({_esc(reason)})"
            )

    if best_eval is not None:
        lines.extend([
            "",
            f"🏆 <b>Best Strategy Selected:</b> <code>{_esc(best_eval.strategy.value)}</code> "
            f"(PoP <b>{best_eval.win_probability:.1%}</b>, Score <code>{best_eval.score:.1f}</code>)",
            f"• Decision: <b>{_esc(decision_label)}</b> — {_esc(thesis[:240])}",
        ])
    else:
        lines.extend([
            "",
            f"⏸ <b>Final Decision:</b> <b>{_esc(decision_label)}</b> (no valid setup met ≥65% PoP &amp; risk rules).",
        ])

    return "\n".join(lines)


def format_entry_msg(
    spread: ActiveSpread,
    best_eval: StrategyEvaluation,
    *,
    dry_run: bool,
) -> str:
    mode = "PAPER (DRY_RUN)" if dry_run else "LIVE DELTA EXCHANGE"
    stop_usd = spread.max_loss * spread.stop_fraction
    tp_usd = spread.entry_credit * spread.tp_capture
    leg_lines = [
        f"  • <b>{_esc(l.side.upper())}</b> {l.size}x <code>{_esc(l.symbol)}</code> @ <code>{l.limit_price or l.mark_price or 0:.2f}</code> (δ={l.delta if l.delta is not None else '—'})"
        for l in spread.legs
    ]
    return "\n".join([
        f"<b>🟢 3️⃣ Trade Entry [{mode}]</b>",
        f"• ID: <code>{_esc(spread.id)}</code> | Strategy: <b>{_esc(spread.strategy.value)}</b>",
        f"• Expiry: <code>{_esc(spread.expiry)}</code> ({spread.dte_at_entry} DTE) | Spot: <code>${spread.spot_at_entry:,.1f}</code>",
        f"• Win Prob (PoP): <b>{best_eval.win_probability:.1%}</b>",
        "• Legs (wing-first):",
        *leg_lines,
        f"• Entry Credit: <code>${spread.entry_credit:.4f}</code> | Max Loss: <code>${spread.max_loss:.4f}</code>",
        f"• Rules: TP @ <b>+{spread.tp_capture:.0%}</b> (<code>+${tp_usd:.4f}</code>) | SL @ <code>-${stop_usd:.4f}</code>",
    ])


def format_monitoring_msg(
    spread: ActiveSpread,
    brief: StructureBrief,
    action: str,
    why: str,
    dte: int,
    settings: Settings,
) -> str:
    stop_usd = spread.max_loss * settings.stop_fraction_of_max_loss
    icon = "⚠️" if action in ("tighten", "exit_early") else "📊"
    return "\n".join([
        f"<b>{icon} 3️⃣ Position Monitoring</b>",
        f"• ID: <code>{_esc(spread.id)}</code> ({_esc(spread.strategy.value)}, {dte} DTE)",
        f"• BTC Spot: <code>${brief.spot:,.1f}</code> | HTF: <b>{_esc(brief.htf_bias)}</b> | Loc: <b>{_esc(brief.location)}</b>",
        f"• Live PnL: <code>${spread.pnl:+.4f}</code> | Captured: <b>{spread.credit_captured_pct:.1%}</b> / {settings.tp_capture:.0%} TP",
        f"• Stop Limit: <code>-${stop_usd:.4f}</code> | MFE/MAE: <code>{spread.mfe:.1%} / {spread.mae:.1%}</code>",
        f"• Status: <b>{_esc(action)}</b> ({_esc(why)})",
    ])


def format_exit_msg(record: TradeRecord, equity: float, *, dry_run: bool) -> str:
    mode = "PAPER" if dry_run else "LIVE"
    icon = "💰" if record.pnl >= 0 else "🛑"
    return "\n".join([
        f"<b>{icon} 3️⃣ Trade Exit [{mode}]</b>",
        f"• ID: <code>{_esc(record.id)}</code> | Strategy: <b>{_esc(record.strategy.value)}</b>",
        f"• Exit Reason: <b>{_esc(record.exit_reason)}</b> | Hold: <code>{record.hold_hours:.2f}h</code>",
        f"• Realized PnL: <b><code>${record.pnl:+.4f}</code></b> (Entry <code>${record.entry_credit:.4f}</code> → Debit <code>${record.exit_debit:.4f}</code>)",
        f"• MFE/MAE: <code>{record.mfe:.1%} / {record.mae:.1%}</code> | Updated Equity: <code>${equity:.4f}</code>",
        f"• Lesson: {_esc(record.lesson_repeat)}",
    ])


class TelegramNotifier:
    """Async Telegram Bot API client for push alerts, inline buttons, and chat."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.token = settings.telegram_bot_token.strip()
        self.chat_id = str(settings.telegram_chat_id).strip()
        self.enabled = bool(self.token and self.chat_id)
        self._base = f"https://api.telegram.org/bot{self.token}" if self.token else ""
        self._offset: Optional[int] = None
        self._warned_disabled = False

    async def send(
        self,
        html_text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
    ) -> bool:
        if not self.enabled:
            if not self._warned_disabled:
                logger.warning("Telegram disabled (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing in .env)")
                self._warned_disabled = True
            return False

        chunks = [html_text[i : i + 3900] for i in range(0, len(html_text), 3900)] or [""]
        ok_all = True
        async with httpx.AsyncClient(timeout=15.0) as client:
            for idx, chunk in enumerate(chunks):
                payload: Dict[str, Any] = {
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                if buttons and idx == len(chunks) - 1:
                    payload["reply_markup"] = {"inline_keyboard": buttons}
                sent_chunk = False
                for attempt in range(2):
                    try:
                        resp = await client.post(f"{self._base}/sendMessage", json=payload)
                        if resp.status_code >= 400:
                            logger.warning("Telegram sendMessage HTTP {}: {}", resp.status_code, resp.text[:200])
                            ok_all = False
                        else:
                            msg_id = None
                            try:
                                msg_id = (resp.json().get("result") or {}).get("message_id")
                            except Exception:
                                pass
                            logger.info("Telegram sent msg_id={} len={}", msg_id, len(chunk))
                        sent_chunk = True
                        break
                    except httpx.HTTPError as exc:
                        if attempt == 0:
                            await asyncio.sleep(1.0)
                            continue
                        logger.warning("Telegram send failed: {!r}", exc)
                if not sent_chunk:
                    ok_all = False
        return ok_all

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        if not self.enabled or not callback_id:
            return
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{self._base}/answerCallbackQuery",
                    json={"callback_query_id": callback_id, "text": text[:180]},
                )
        except httpx.HTTPError:
            pass

    async def poll_events(self) -> List[TelegramEvent]:
        """Fetch incoming slash commands, free-text messages, and inline button callbacks."""
        if not self.enabled:
            return []
        params: Dict[str, Any] = {
            "timeout": 0,
            "allowed_updates": ["message", "callback_query"],
        }
        if self._offset is not None:
            params["offset"] = self._offset
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"{self._base}/getUpdates", params=params)
                if resp.status_code >= 400:
                    return []
                data = resp.json()
        except (httpx.HTTPError, ValueError):
            return []

        events: List[TelegramEvent] = []
        for upd in data.get("result") or []:
            uid = upd.get("update_id")
            if isinstance(uid, int):
                self._offset = uid + 1

            cb = upd.get("callback_query")
            if cb:
                cid = str(((cb.get("message") or {}).get("chat") or {}).get("id") or "")
                if cid == self.chat_id:
                    events.append(
                        TelegramEvent(
                            kind="callback",
                            value=str(cb.get("data") or "").strip(),
                            callback_id=str(cb.get("id") or ""),
                        )
                    )
                continue

            msg = upd.get("message") or {}
            cid = str((msg.get("chat") or {}).get("id") or "")
            if cid != self.chat_id:
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            if text.startswith("/"):
                cmd = text.lstrip("/").split()[0].split("@")[0].lower()
                events.append(TelegramEvent(kind="command", value=cmd))
            else:
                events.append(TelegramEvent(kind="text", value=text))
        return events

    async def poll_commands(self) -> List[str]:
        """Backward-compatible helper returning slash commands only."""
        return [ev.value for ev in await self.poll_events() if ev.kind == "command"]
