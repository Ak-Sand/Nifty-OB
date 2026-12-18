"""Desk dashboard — live monitoring pulse, position, capital, controls."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import aiosqlite
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.dashboard_agent import (
    apply_config_updates,
    apply_verified_file_edit,
    run_dashboard_agent,
)
from agents.execution_auditor import audit_spread_execution
from agents.ollama_client import TRACE_PATH
from agents.performance_agent import compute_cfo_summary
from agents.principal import Principal
from broker.delta_client import DeltaClient
from config.settings import get_settings
from execution.action_runner import execute_pending_action, reject_pending_action
from execution.reconciler import (
    auto_purge_ghost_spread,
    check_untracked_exchange_positions,
    reconcile_spread_with_exchange,
    sync_wallet_equity,
)
from memory.daily_journal import IST, OLLAMA_APP_DB, record_daily_entry, sync_from_ollama_desktop
from notifications.telegram_bot import TelegramNotifier
from quant.session_schedule import effective_next_trigger_ist, next_session_trigger_ist
from storage.database import Database

app = FastAPI(title="ATM Desk")
static = Path(__file__).parent / "static"
static.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=static), name="static")


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


@app.get("/", response_class=HTMLResponse)
async def index():
    html = (static / "index.html").read_text() if (static / "index.html").exists() else "<h1>ATM Desk</h1>"
    return HTMLResponse(html)


@app.get("/api/status")
async def status():
    settings = get_settings()
    now = datetime.now(timezone.utc)
    async with aiosqlite.connect(settings.db_path) as db:
        cur = await db.execute(
            "SELECT payload, status, updated_at FROM active_spreads WHERE status='open' ORDER BY updated_at DESC LIMIT 1"
        )
        open_row = await cur.fetchone()
        cur = await db.execute(
            "SELECT equity, drawdown, note, created_at FROM equity_curve ORDER BY id DESC LIMIT 1"
        )
        eq = await cur.fetchone()
        cur = await db.execute(
            "SELECT kind, payload, created_at FROM events WHERE kind='mtm' ORDER BY id DESC LIMIT 1"
        )
        mtm_row = await cur.fetchone()
        cur = await db.execute(
            "SELECT kind, payload, created_at FROM events WHERE kind='rationale' ORDER BY id DESC LIMIT 1"
        )
        rationale_row = await cur.fetchone()
        cur = await db.execute(
            "SELECT cycle_id, agent, payload, created_at FROM agent_decisions ORDER BY id DESC LIMIT 30"
        )
        decisions = await cur.fetchall()
        cur = await db.execute(
            "SELECT kind, payload, created_at FROM events ORDER BY id DESC LIMIT 40"
        )
        events = await cur.fetchall()
        cur = await db.execute(
            "SELECT payload, closed_at FROM closed_trades ORDER BY closed_at DESC LIMIT 50"
        )
        closed = await cur.fetchall()
        cur = await db.execute("SELECT payload FROM closed_trades ORDER BY closed_at DESC")
        all_closed_rows = await cur.fetchall()
        cur = await db.execute("SELECT value FROM kv_state WHERE key='last_trigger_slot'")
        last_slot_row = await cur.fetchone()
        cur = await db.execute("SELECT value FROM kv_state WHERE key='factory_heartbeat'")
        hb_row = await cur.fetchone()
        cur = await db.execute("SELECT value FROM kv_state WHERE key='exchange_sync_status'")
        recon_row = await cur.fetchone()
        pending_acts = []
        incidents = []
        try:
            now_iso = now.isoformat()
            await db.execute(
                "UPDATE pending_actions SET status='EXPIRED', resolved_at=? WHERE status='PENDING' AND expires_at <= ?",
                (now_iso, now_iso),
            )
            await db.commit()
            cur = await db.execute(
                "SELECT action_id, action_type, payload_json, status, created_at, expires_at FROM pending_actions WHERE status='PENDING' ORDER BY created_at DESC LIMIT 10"
            )
            pending_acts = [
                {
                    "action_id": r[0],
                    "action_type": r[1],
                    "payload": json.loads(r[2] or "{}"),
                    "status": r[3],
                    "created_at": r[4],
                    "expires_at": r[5],
                }
                for r in await cur.fetchall()
            ]
        except Exception:
            pending_acts = []
        try:
            cur = await db.execute(
                "SELECT id, spread_id, strategy, incident_type, detail_json, resolved, created_at FROM execution_incidents ORDER BY id DESC LIMIT 10"
            )
            incidents = [
                {
                    "id": r[0],
                    "spread_id": r[1],
                    "strategy": r[2],
                    "incident_type": r[3],
                    "detail": json.loads(r[4] or "{}"),
                    "resolved": bool(r[5]),
                    "created_at": r[6],
                }
                for r in await cur.fetchall()
            ]
        except Exception:
            incidents = []

    open_spread = json.loads(open_row[0]) if open_row else None
    updated_at = open_row[2] if open_row else None
    exchange_sync = None
    if recon_row:
        try:
            exchange_sync = json.loads(recon_row[0])
        except Exception:
            exchange_sync = None

    hb_ts = _parse_ts(hb_row[0]) if hb_row else None
    factory_age_s = max(0.0, (now - hb_ts).total_seconds()) if hb_ts else None
    factory_alive = (factory_age_s is not None) and (factory_age_s <= max(30.0, settings.mtm_interval_seconds * 6))

    mtm = None
    mtm_age_s = None
    monitoring_alive = False
    if open_spread and mtm_row:
        mtm = json.loads(mtm_row[1])
        mtm["at"] = mtm_row[2]
        ts = _parse_ts(mtm_row[2])
        if ts:
            mtm_age_s = max(0.0, (now - ts).total_seconds())
            monitoring_alive = mtm_age_s <= max(15.0, settings.mtm_interval_seconds * 3)
    elif not open_spread:
        monitoring_alive = factory_alive
        mtm_age_s = factory_age_s

    rationale = None
    if open_spread:
        if open_spread.get("rationale"):
            rationale = open_spread["rationale"]
        elif rationale_row:
            rationale = json.loads(rationale_row[1])
            rationale["at"] = rationale_row[2]

    # Progress bars only active when spread is open
    progress: Dict[str, Any] = {}
    if open_spread:
        src = mtm or open_spread
        entry = float(src.get("entry_credit") or open_spread.get("entry_credit") or 0)
        pnl = float(src.get("pnl") or open_spread.get("pnl") or 0)
        max_loss = float(src.get("max_loss") or open_spread.get("max_loss") or 1)
        captured = float(src.get("credit_captured_pct") or open_spread.get("credit_captured_pct") or 0)
        tp = float(settings.tp_capture)
        stop_usd = settings.stop_fraction_of_max_loss * max_loss
        progress = {
            "tp_target_pct": tp,
            "captured_pct": captured,
            "tp_progress": max(0.0, min(1.0, captured / tp)) if tp else 0.0,
            "stop_usd": stop_usd,
            "pnl_usd": pnl,
            "stop_progress": max(0.0, min(1.0, (-pnl) / stop_usd)) if stop_usd > 0 and pnl < 0 else 0.0,
            "entry_credit": entry,
            "max_loss": max_loss,
        }
    else:
        progress = {
            "tp_target_pct": float(settings.tp_capture),
            "captured_pct": 0.0,
            "tp_progress": 0.0,
            "stop_usd": 0.0,
            "pnl_usd": 0.0,
            "stop_progress": 0.0,
            "entry_credit": 0.0,
            "max_loss": 0.0,
        }

    all_closed = [json.loads(r[0]) for r in all_closed_rows]
    equity_val = eq[0] if eq else settings.starting_capital
    cfo = compute_cfo_summary(
        all_closed,
        starting_capital=settings.starting_capital,
        current_equity=equity_val,
        monthly_benchmark_pct=settings.monthly_growth_benchmark_pct,
    )

    # Assemble latest cycle executive market summary
    parsed_decisions = [
        {"cycle_id": d[0], "agent": d[1], "payload": json.loads(d[2]), "at": d[3]}
        for d in decisions
    ]
    latest_cycle_id = parsed_decisions[0]["cycle_id"] if parsed_decisions else None
    cycle_rows = [d for d in parsed_decisions if d["cycle_id"] == latest_cycle_id] if latest_cycle_id else []
    by_agent = {d["agent"]: d["payload"] for d in cycle_rows}
    market_summary = {
        "cycle_id": latest_cycle_id,
        "at": cycle_rows[0]["at"] if cycle_rows else None,
        "structure": by_agent.get("structure"),
        "strategist": by_agent.get("strategist"),
        "evaluations": (by_agent.get("probability_scorer") or {}).get("evaluations") or [],
        "principal": by_agent.get("principal"),
        "cro": by_agent.get("cro"),
        "outcome": by_agent.get("desk_outcome"),
    }

    return {
        "server_time": now.isoformat(),
        "next_trigger_ist": effective_next_trigger_ist(now, settings),
        "last_trigger_slot": last_slot_row[0] if last_slot_row else None,
        "trigger_times_ist": settings.trigger_times_ist,
        "dry_run": settings.dry_run,
        "delta_env": settings.delta_env,
        "mtm_interval_seconds": settings.mtm_interval_seconds,
        "tp_capture": settings.tp_capture,
        "stop_fraction": settings.stop_fraction_of_max_loss,
        "equity": equity_val,
        "drawdown": eq[1] if eq else 0,
        "equity_note": eq[2] if eq else "",
        "cfo": cfo,
        "market_summary": market_summary,
        "open_spread": open_spread,
        "open_updated_at": updated_at,
        "mtm": mtm,
        "mtm_age_seconds": mtm_age_s,
        "monitoring_alive": monitoring_alive,
        "factory_alive": factory_alive,
        "progress": progress,
        "rationale": rationale,
        "decisions": parsed_decisions,
        "events": [
            {"kind": e[0], "payload": json.loads(e[1]), "at": e[2]}
            for e in events
        ],
        "closed_trades": [json.loads(c[0]) for c in closed],
        "exchange_sync": exchange_sync,
        "audit_status": (open_spread or {}).get("audit_status"),
        "pending_actions": pending_acts,
        "execution_incidents": incidents,
        "warning": (
            f"⚠️ BROKER MISMATCH / INCOMPLETE FILL: {exchange_sync.get('mismatch_summary')}"
            if (open_spread and exchange_sync and exchange_sync.get("checked") and not exchange_sync.get("in_sync"))
            else (
                None
                if (monitoring_alive or not open_spread) and (factory_alive or hb_ts is None)
                else "Factory heartbeat stale — loop may be stopped (laptop sleep/closed?)."
            )
        ),
    }


@app.get("/api/cfo")
async def cfo_report():
    settings = get_settings()
    async with aiosqlite.connect(settings.db_path) as db:
        cur = await db.execute("SELECT payload FROM closed_trades ORDER BY closed_at DESC")
        rows = await cur.fetchall()
        cur = await db.execute("SELECT equity FROM equity_curve ORDER BY id DESC LIMIT 1")
        eq = await cur.fetchone()
    equity_val = eq[0] if eq else settings.starting_capital
    return compute_cfo_summary(
        [json.loads(r[0]) for r in rows],
        starting_capital=settings.starting_capital,
        current_equity=equity_val,
        monthly_benchmark_pct=settings.monthly_growth_benchmark_pct,
    )


@app.post("/api/command")
async def command(body: dict, x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    cmd = body.get("command") or ""
    payload = body.get("payload") or ""
    async with aiosqlite.connect(settings.db_path) as db:
        cur = await db.execute(
            "INSERT INTO principal_commands (command, payload, status, created_at) VALUES (?, ?, 'pending', ?)",
            (cmd, payload, datetime.now(timezone.utc).isoformat()),
        )
        await db.commit()
        return {"id": cur.lastrowid, "queued": cmd}


@app.get("/api/journal")
async def journal(day: Optional[str] = None, session_id: Optional[str] = None):
    settings = get_settings()
    today_ist = datetime.now(timezone.utc).astimezone(IST).date().isoformat()
    db = Database(settings.db_path)
    await db.connect()
    try:
        await sync_from_ollama_desktop(db, db_path=OLLAMA_APP_DB)
        sessions = await db.journal_sessions(limit=40)
        days = await db.journal_days(limit=30)
        selected_sid = session_id or day or today_ist
        entries = await db.journal_by_session(selected_sid, limit=250)
        return {
            "days": days,
            "sessions": sessions,
            "selected_day": selected_sid,
            "selected_session": selected_sid,
            "entries": entries,
        }
    finally:
        await db.close()


@app.post("/api/journal/new")
async def journal_new(x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    now_ist = datetime.now(timezone.utc).astimezone(IST)
    sid = f"chat-{now_ist.strftime('%Y%m%d-%H%M%S')}"
    label = f"Chat {now_ist.strftime('%d %b %H:%M IST')}"
    db = Database(settings.db_path)
    await db.connect()
    try:
        await record_daily_entry(
            db,
            "assistant",
            "New AI Trade Agent session started. Ask about market conditions, blackouts, strategies, config changes, or code edits.",
            title=label,
            session_id=sid,
            model_name=settings.ollama_model,
            sync_ollama_app=False,
        )
        return {"session_id": sid, "label": label}
    finally:
        await db.close()


@app.get("/api/llm-trace")
async def llm_trace(limit: int = 20):
    if not TRACE_PATH.exists():
        return {"traces": []}
    lines = TRACE_PATH.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 100)) :]
    traces = []
    for ln in reversed(lines):
        try:
            traces.append(json.loads(ln))
        except Exception:
            pass
    return {"traces": traces}


@app.post("/api/agent/chat")
async def agent_chat(body: dict, x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    prompt = str(body.get("prompt") or "").strip()
    session_id = str(body.get("session_id") or "").strip()
    if not prompt:
        raise HTTPException(400, "empty prompt")

    db = Database(settings.db_path)
    await db.connect()
    try:
        principal = Principal(settings.starting_capital, settings.rearm_cooldown_minutes)
        snap = await db.load_principal_snapshot(settings.starting_capital)
        if snap["has_history"]:
            principal.hydrate(snap, settings.kill_switch_drawdown_pct)

        from main import _build_desk_context, try_deploy

        ctx = await _build_desk_context(db, principal, settings)
        hist = await db.journal_by_session(session_id or datetime.now(timezone.utc).astimezone(IST).date().isoformat(), limit=4)
        plan, llm_used, route_meta = await run_dashboard_agent(prompt, ctx, settings, history=hist)
        rmeta = route_meta if isinstance(route_meta, dict) else {}

        action_result: Dict[str, Any] = {"mode": plan.mode}
        if plan.mode == "desk_command" and plan.desk_command:
            cmd = plan.desk_command.strip().lower()
            if cmd == "scan_now":
                notifier = TelegramNotifier(settings)
                async with DeltaClient(settings) as client:
                    deployed = await try_deploy(
                        db,
                        client,
                        principal,
                        settings,
                        force=False,
                        notifier=notifier,
                        bypass_schedule=True,
                    )
                action_result["scan_deployed"] = deployed
            else:
                cid = await db.enqueue_command(cmd)
                action_result["queued_command_id"] = cid
                action_result["command"] = cmd
        elif plan.mode == "config_update":
            action_result.update(apply_config_updates(plan.config_updates))
        elif plan.mode in ("prompt_update", "code_edit"):
            action_result.update(
                apply_verified_file_edit(
                    plan.target_file,
                    plan.edits,
                    plan.new_content,
                    run_tests_gate=True,
                )
            )

        await record_daily_entry(
            db,
            "user",
            prompt,
            title="Dashboard Chat",
            session_id=session_id,
            model_name=settings.ollama_model,
        )
        summary_lines = [plan.reply]
        if action_result.get("diff"):
            summary_lines.append(f"\nDiff applied:\n{action_result['diff'][:1000]}")
        if action_result.get("error"):
            summary_lines.append(f"\nAction error: {action_result['error']}")
        await record_daily_entry(
            db,
            "assistant",
            "\n".join(summary_lines),
            title=f"Dashboard Agent ({rmeta.get('entity', 'OS')} · {plan.mode})",
            meta={**action_result, "entity": rmeta.get("entity"), "route_reason": rmeta.get("route_reason")},
            session_id=session_id,
            model_name=settings.ollama_chat_model,
        )
        return {
            "reply": plan.reply,
            "mode": plan.mode,
            "llm_used": llm_used,
            "entity": rmeta.get("entity"),
            "entities": rmeta.get("entities"),
            "route_reason": rmeta.get("route_reason"),
            "tools_used": rmeta.get("tools_used", []),
            "proposed_actions": rmeta.get("proposed_actions", []),
            "action_result": action_result,
        }
    finally:
        await db.close()


@app.post("/api/agent/restart-factory")
async def restart_factory(x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    try:
        out = subprocess.check_output(["pgrep", "-f", "crypto_automation/.venv/bin/python main.py|main\\.py"], text=True).splitlines()
        killed = []
        for s_pid in out:
            pid = int(s_pid.strip())
            if pid != os.getpid():
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
        return {"restarted_pids": killed}
    except subprocess.CalledProcessError:
        return {"restarted_pids": [], "note": "no running factory process matched"}


@app.post("/api/reconcile/sync")
async def reconcile_sync(x_dashboard_token: str = Header(default="")):
    """Force immediate reconciliation of atm.db against live Delta Exchange reality."""
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    db = Database(settings.db_path)
    await db.connect()
    try:
        principal = Principal(settings.starting_capital, settings.rearm_cooldown_minutes)
        snap = await db.load_principal_snapshot(settings.starting_capital)
        if snap["has_history"]:
            principal.hydrate(snap, settings.kill_switch_drawdown_pct)
        notifier = TelegramNotifier(settings) if settings.telegram_bot_token and settings.telegram_chat_id else None
        open_raw = await db.get_open_spread()
        async with DeltaClient(settings) as client:
            if open_raw:
                recon = await reconcile_spread_with_exchange(open_raw, client, settings)
                await db.set_kv("exchange_sync_status", json.dumps(recon, default=str))
                purged = await auto_purge_ghost_spread(
                    open_raw,
                    recon,
                    db,
                    notifier=notifier,
                    force=True,
                    client=client,
                    settings=settings,
                    principal=principal,
                )
                if purged:
                    return {"ok": True, "action": "purged_ghost_spread", "exchange_sync": purged}
                audit = await audit_spread_execution(open_raw, client, settings)
                open_raw["audit_status"] = audit
                await db.upsert_active_spread(open_raw["id"], open_raw, "open")
                return {"ok": True, "action": "reconciled_open", "exchange_sync": recon, "audit_status": audit}
            sync = await check_untracked_exchange_positions(db, client, settings, principal=principal, notifier=notifier)
            wsync = await sync_wallet_equity(db, client, settings, principal=principal) if sync.get("in_sync") else None
            return {"ok": True, "action": "checked_flat", "exchange_sync": sync, "wallet_sync": wsync}
    finally:
        await db.close()


@app.get("/api/actions")
async def list_actions(status: Optional[str] = "PENDING"):
    settings = get_settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        return {"actions": await db.list_pending_actions(status=status)}
    finally:
        await db.close()


@app.post("/api/actions/{action_id}/approve")
async def approve_action(action_id: str, x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    db = Database(settings.db_path)
    await db.connect()
    try:
        principal = Principal(settings.starting_capital, settings.rearm_cooldown_minutes)
        snap = await db.load_principal_snapshot(settings.starting_capital)
        if snap["has_history"]:
            principal.hydrate(snap, settings.kill_switch_drawdown_pct)
        notifier = TelegramNotifier(settings) if settings.telegram_bot_token and settings.telegram_chat_id else None
        async with DeltaClient(settings) as client:
            res = await execute_pending_action(db, client, principal, settings, action_id, notifier=notifier)
        if not res.get("ok"):
            raise HTTPException(400, res.get("error") or "Failed to execute action")
        return res
    finally:
        await db.close()


@app.post("/api/actions/{action_id}/reject")
async def reject_action(action_id: str, x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    db = Database(settings.db_path)
    await db.connect()
    try:
        res = await reject_pending_action(db, action_id)
        if not res.get("ok"):
            raise HTTPException(400, res.get("error") or "Failed to reject action")
        return res
    finally:
        await db.close()


@app.get("/board", response_class=HTMLResponse)
async def sprint_board_page():
    """Serve the Dashboard SPA directly focused on the Scrum Sprint Board tab."""
    html_file = static / "index.html"
    if not html_file.exists():
        return HTMLResponse("<h1>index.html missing</h1>", status_code=404)
    return HTMLResponse(html_file.read_text(encoding="utf-8"))


@app.get("/api/tickets")
async def desk_list_tickets(status: Optional[str] = None, domain: Optional[str] = None):
    from akash_llm.config import LLMConfig
    from akash_llm.tools.ticket_tools import list_tickets

    lcfg = LLMConfig()
    return list_tickets(status=status, domain=domain, tickets_path=lcfg.tickets_path, backlog_path=lcfg.backlog_path)


@app.post("/api/tickets")
async def desk_create_ticket(body: dict, x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    from akash_llm.config import LLMConfig
    from akash_llm.tools.ticket_tools import create_ticket

    lcfg = LLMConfig()
    res = create_ticket(
        title=str(body.get("title") or ""),
        description=str(body.get("description") or ""),
        domain=str(body.get("domain") or "DEV"),
        priority=str(body.get("priority") or "P1"),
        status=str(body.get("status") or "TODO"),
        tickets_path=lcfg.tickets_path,
        backlog_path=lcfg.backlog_path,
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Invalid ticket")
    return res


@app.patch("/api/tickets/{ticket_id}")
async def desk_update_ticket(ticket_id: str, body: dict, x_dashboard_token: str = Header(default="")):
    settings = get_settings()
    if x_dashboard_token != settings.dashboard_token:
        raise HTTPException(401, "bad token")
    from akash_llm.config import LLMConfig, PACKAGE_ROOT as LLM_PKG
    from akash_llm.tools.ticket_tools import update_ticket_status

    lcfg = LLMConfig()
    res = update_ticket_status(
        ticket_id=ticket_id,
        status=str(body.get("status") or ""),
        pytest_verified=body.get("pytest_verified"),
        test_summary=str(body.get("test_summary") or ""),
        run_pytest_gate=bool(body.get("run_pytest_gate", True)),
        project_root=ROOT if str(body.get("domain") or "").upper() == "TRADING" else LLM_PKG,
        tickets_path=lcfg.tickets_path,
        backlog_path=lcfg.backlog_path,
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Failed updating ticket")
    return res
