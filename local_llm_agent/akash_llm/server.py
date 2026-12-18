"""Standalone FastAPI service & UI for Akash OS (default port 8790)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

from akash_llm.assistant import run_personal_assistant
from akash_llm.client import OllamaClient, read_traces
from akash_llm.coding_agent import apply_verified_file_edit
from akash_llm.config import LLMConfig, PACKAGE_ROOT
from akash_llm.entities.base import EntityContext
from akash_llm.journal import (
    IST,
    OLLAMA_APP_DB,
    StandaloneJournalDB,
    record_daily_entry,
    sync_from_ollama_desktop,
)
from akash_llm.memory import UnifiedMemoryFabric, append_personal_note, load_personal_memory
from akash_llm.router import ChiefOfStaffRouter
from akash_llm.tools.ticket_tools import create_ticket, list_tickets, update_ticket_status

app = FastAPI(title="Akash OS Studio")


def get_config() -> LLMConfig:
    return LLMConfig()


@app.get("/", response_class=HTMLResponse)
async def home():
    return HTMLResponse(
        """<!doctype html><html><head><meta charset="utf-8"><title>Akash OS (Multi-Entity AI)</title>
<style>
body{margin:0;background:#090d12;color:#e6edf6;font-family:system-ui,sans-serif;display:flex;flex-direction:column;height:100vh}
header{padding:12px 18px;border-bottom:1px solid #222e40;display:flex;justify-content:space-between;align-items:center;background:#111722}
main{flex:1;display:grid;grid-template-columns:280px 1fr;min-height:0}
aside{border-right:1px solid #222e40;padding:12px;overflow:auto;background:#0d1219}
section{display:flex;flex-direction:column;min-height:0;padding:14px}
#chat{flex:1;overflow:auto;display:flex;flex-direction:column;gap:8px;margin-bottom:10px}
.msg{padding:10px 12px;border-radius:8px;max-width:85%;font-size:13px;line-height:1.5;white-space:pre-wrap}
.user{align-self:flex-end;background:#1c2f4a}.assistant{align-self:flex-start;background:#141c27;border:1px solid #222e40}
.badge{display:inline-block;padding:2px 6px;border-radius:4px;font-size:10px;background:#1e3a5f;color:#93c5fd;margin-bottom:4px}
.row{display:flex;gap:8px}input,select,button{background:#111722;color:#e6edf6;border:1px solid #222e40;border-radius:8px;padding:8px 10px}
input{flex:1}button{background:#3b82f6;border:0;font-weight:600;cursor:pointer}
</style></head><body>
<header><strong>AKASH OS — MULTI-ENTITY AGENT (:8790)</strong><span id="meta" style="font-size:12px;color:#8898ad">Use /trade /dev /astro /life</span></header>
<main><aside><div class="row" style="margin-bottom:10px"><select id="sess" onchange="loadSess(this.value)" style="width:100%"></select><button onclick="newSess()">+New</button></div>
<h4 style="margin:8px 0;font-size:11px;color:#8898ad;text-transform:uppercase">Personal Memory</h4>
<pre id="mem" style="font-size:11px;white-space:pre-wrap;color:#cbd5e1"></pre></aside>
<section><div id="chat"></div><div class="row"><input id="q" placeholder="Ask anything, or prefix with /trade /dev /astro /life ..." onkeydown="if(event.key==='Enter')send()"><button onclick="send()">Send</button></div></section></main>
<script>
let sid='';
async function loadSess(s){
  if(s) sid=s;
  const d=await (await fetch('/api/journal'+(sid?'?session_id='+encodeURIComponent(sid):''))).json();
  sid=d.selected_session;
  document.getElementById('sess').innerHTML=(d.sessions||[]).map(x=>`<option value="${x.session_id}" ${x.session_id===sid?'selected':''}>${x.label} (${x.count})</option>`).join('');
  document.getElementById('chat').innerHTML=(d.entries||[]).map(e=>{
    const ent=e.meta&&e.meta.entity?`<div class="badge">${e.meta.entity}</div>`:'';
    return `<div class="msg ${e.role}">${ent}${e.content}</div>`;
  }).join('');
  const m=await (await fetch('/api/memory')).json();
  document.getElementById('mem').textContent=m.memory||'No memory yet';
}
async function newSess(){
  const tok=localStorage.getItem('LLM_TOKEN')||'change-me';
  const r=await (await fetch('/api/journal/new',{method:'POST',headers:{'X-LLM-Token':tok}})).json();
  sid=r.session_id; loadSess(sid);
}
async function send(){
  const inp=document.getElementById('q'); const p=inp.value.trim(); if(!p)return; inp.value='';
  const tok=localStorage.getItem('LLM_TOKEN')||'change-me';
  await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json','X-LLM-Token':tok},body:JSON.stringify({prompt:p,session_id:sid})});
  loadSess(sid);
}
loadSess();
</script></body></html>"""
    )


@app.get("/health")
async def health():
    cfg = get_config()
    return {
        "ok": True,
        "os": "Akash OS",
        "ollama_host": cfg.ollama_host,
        "ollama_model": cfg.ollama_model,
        "ollama_chat_model": cfg.ollama_chat_model,
        "entities": ["TRADING", "DEV", "ASTRO", "GENERAL"],
    }


@app.get("/memory")
@app.get("/api/memory")
async def get_memory(scope: Optional[str] = None):
    cfg = get_config()
    fabric = UnifiedMemoryFabric(memory_path=cfg.memory_path, db_path=cfg.journal_db_path)
    resp: Dict[str, Any] = {
        "memory": load_personal_memory(cfg.memory_path),
        "path": str(cfg.memory_path),
    }
    if scope:
        resp["scoped_facts"] = fabric.get_scoped_facts(scope)
    return resp


@app.post("/memory")
@app.post("/api/memory")
async def add_memory(body: dict, x_llm_token: str = Header(default="")):
    cfg = get_config()
    if x_llm_token != cfg.llm_server_token:
        raise HTTPException(401, "bad token")
    note = str(body.get("note") or "").strip()
    scope = str(body.get("scope") or "").strip() or None
    if not note:
        raise HTTPException(400, "empty note")
    saved = append_personal_note(note, cfg.memory_path)
    fabric = UnifiedMemoryFabric(memory_path=cfg.memory_path, db_path=cfg.journal_db_path)
    scoped = fabric.add_scoped_fact(note, scope=scope)
    return {"saved": saved, "scoped": scoped}


@app.get("/api/traces")
async def traces(limit: int = 20):
    cfg = get_config()
    return {"traces": read_traces(cfg.trace_path, limit=limit)}


@app.post("/route")
@app.post("/api/route")
async def route_prompt(body: dict, x_llm_token: str = Header(default="")):
    cfg = get_config()
    if x_llm_token != cfg.llm_server_token:
        raise HTTPException(401, "bad token")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "empty prompt")
    router = ChiefOfStaffRouter()
    ectx = EntityContext(user_prompt=prompt, config=cfg, client=OllamaClient(cfg), raw_context=body.get("context") or {})
    decision = await router.classify(prompt, ectx, allow_llm_fallback=bool(body.get("use_llm_router", False)))
    return decision.model_dump()


@app.get("/api/journal")
async def journal(session_id: Optional[str] = None):
    cfg = get_config()
    today = datetime.now(timezone.utc).astimezone(IST).date().isoformat()
    db = StandaloneJournalDB(cfg.journal_db_path)
    await db.connect()
    try:
        await sync_from_ollama_desktop(db, db_path=OLLAMA_APP_DB, project_prefix="Akash Agent — ")
        sessions = await db.journal_sessions(limit=40)
        sel = session_id or today
        entries = await db.journal_by_session(sel, limit=250)
        return {"sessions": sessions, "selected_session": sel, "entries": entries}
    finally:
        await db.close()


@app.post("/api/journal/new")
async def journal_new(x_llm_token: str = Header(default="")):
    cfg = get_config()
    if x_llm_token != cfg.llm_server_token:
        raise HTTPException(401, "bad token")
    now_ist = datetime.now(timezone.utc).astimezone(IST)
    sid = f"chat-{now_ist.strftime('%Y%m%d-%H%M%S')}"
    label = f"Chat {now_ist.strftime('%d %b %H:%M IST')}"
    db = StandaloneJournalDB(cfg.journal_db_path)
    await db.connect()
    try:
        await record_daily_entry(
            db,
            "assistant",
            "New Akash OS multi-entity session started.",
            title=label,
            session_id=sid,
            project_prefix="Akash Agent — ",
            model_name=cfg.ollama_chat_model,
            daily_dir=cfg.logs_dir / "daily",
            sync_ollama_app=False,
        )
        return {"session_id": sid, "label": label}
    finally:
        await db.close()


@app.post("/chat")
@app.post("/api/chat")
async def chat(body: dict, x_llm_token: str = Header(default="")):
    cfg = get_config()
    if x_llm_token != cfg.llm_server_token:
        raise HTTPException(401, "bad token")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "empty prompt")
    session_id = str(body.get("session_id") or "").strip()
    target_root = Path(str(body.get("project_root") or PACKAGE_ROOT)).resolve()
    context: Dict[str, Any] = body.get("context") or {}

    db = StandaloneJournalDB(cfg.journal_db_path)
    await db.connect()
    try:
        today = datetime.now(timezone.utc).astimezone(IST).date().isoformat()
        hist = await db.journal_by_session(session_id or today, limit=cfg.history_window)
        client = OllamaClient(cfg)
        plan, llm_used, route_meta = await run_personal_assistant(
            prompt,
            client=client,
            config=cfg,
            project_root=target_root,
            context=context,
            history=hist,
        )
        action_result: Dict[str, Any] = {"mode": plan.mode}
        if plan.mode in ("prompt_update", "code_edit") and plan.target_file:
            action_result.update(
                apply_verified_file_edit(
                    target_root,
                    plan.target_file,
                    plan.edits,
                    plan.new_content,
                    backup_dir=cfg.logs_dir / "backups",
                    run_tests_gate=True,
                )
            )

        entity_tag = str(route_meta.get("entity") or "GENERAL")
        await record_daily_entry(
            db,
            "user",
            prompt,
            title="Chat",
            meta={"entity": entity_tag},
            session_id=session_id,
            project_prefix="Akash Agent — ",
            model_name=cfg.ollama_chat_model,
            daily_dir=cfg.logs_dir / "daily",
        )
        await record_daily_entry(
            db,
            "assistant",
            plan.reply,
            title=f"Akash OS · {entity_tag} ({plan.mode})",
            meta={**action_result, "entity": entity_tag, "entities": route_meta.get("entities", [])},
            session_id=session_id,
            project_prefix="Akash Agent — ",
            model_name=cfg.ollama_chat_model,
            daily_dir=cfg.logs_dir / "daily",
        )
        return {
            "reply": plan.reply,
            "mode": plan.mode,
            "llm_used": llm_used,
            "entity": entity_tag,
            "entities": route_meta.get("entities", [entity_tag]),
            "route_reason": route_meta.get("route_reason", ""),
            "live_state_used": bool(route_meta.get("live_state")),
            "tools_used": route_meta.get("tools_used", []),
            "proposed_actions": route_meta.get("proposed_actions", []),
            "action_result": action_result,
        }
    finally:
        await db.close()


@app.get("/api/tickets")
async def api_list_tickets(status: Optional[str] = None, domain: Optional[str] = None):
    cfg = get_config()
    return list_tickets(
        status=status,
        domain=domain,
        tickets_path=cfg.tickets_path,
        backlog_path=cfg.backlog_path,
    )


@app.post("/api/tickets")
async def api_create_ticket(body: dict, x_llm_token: str = Header(default="")):
    cfg = get_config()
    if x_llm_token != cfg.llm_server_token:
        raise HTTPException(401, "bad token")
    res = create_ticket(
        title=str(body.get("title") or ""),
        description=str(body.get("description") or ""),
        domain=str(body.get("domain") or "DEV"),
        priority=str(body.get("priority") or "P1"),
        status=str(body.get("status") or "TODO"),
        tickets_path=cfg.tickets_path,
        backlog_path=cfg.backlog_path,
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Invalid ticket")
    return res


@app.patch("/api/tickets/{ticket_id}")
async def api_update_ticket(ticket_id: str, body: dict, x_llm_token: str = Header(default="")):
    cfg = get_config()
    if x_llm_token != cfg.llm_server_token:
        raise HTTPException(401, "bad token")
    res = update_ticket_status(
        ticket_id=ticket_id,
        status=str(body.get("status") or ""),
        pytest_verified=body.get("pytest_verified"),
        test_summary=str(body.get("test_summary") or ""),
        run_pytest_gate=bool(body.get("run_pytest_gate", True)),
        project_root=PACKAGE_ROOT,
        tickets_path=cfg.tickets_path,
        backlog_path=cfg.backlog_path,
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Failed updating ticket")
    return res
