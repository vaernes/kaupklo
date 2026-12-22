"""Kaupklo Gateway Daemon — FastAPI WebSocket control plane, ledger API & safety endpoints.

Starter skeleton for Phase 4. Binds strictly to localhost in docker-compose.yml.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Literal

import yaml
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from src.gateway.llm_router import OpenAIRouter
from src.gateway.notifications import build_notifier
from src.quant.ledger import FeeClass, HonestOutcomeLedger

PROVIDERS_PATH = Path(os.environ.get("PROVIDERS_PATH", "config/providers.yaml"))
POLICY_SUMMARY_PATH = Path(os.environ.get("POLICY_SUMMARY_PATH", "config/policy.yaml"))
WORKSPACE_DIR = Path(os.environ.get("WORKSPACE_DIR", "workspace"))
LEDGER_DB_PATH = Path(os.environ.get("LEDGER_DB_PATH", "data/gateway/outcome_ledger.sqlite"))
KILL_SWITCH_PATH = Path(os.environ.get("KILL_SWITCH_PATH", "data/proxy/KILL_SWITCH"))
AUDIT_PATH = Path(os.environ.get("AUDIT_READONLY_PATH", "data/proxy/audit.jsonl"))
NOTIFIER_BACKEND = os.environ.get("NOTIFIER_BACKEND", "noop")


def _load_policy_meta() -> tuple[str, FeeClass, float]:
    if not POLICY_SUMMARY_PATH.exists():
        return "guarded_approval", "mini", 5.0
    raw = yaml.safe_load(POLICY_SUMMARY_PATH.read_text(encoding="utf-8")) or {}
    mode = str(raw.get("execution_mode", "guarded_approval"))
    cost_cfg = raw.get("cost_model") or {}
    fee_class: FeeClass = "normal" if cost_cfg.get("fee_class") == "normal" else "mini"
    slippage = float(cost_cfg.get("slippage_bps_per_side", 5.0))
    return mode, fee_class, slippage


EXECUTION_MODE, FEE_CLASS, SLIPPAGE_BPS = _load_policy_meta()

app = FastAPI(title="Kaupklo Gateway", version="0.2.0")
router = OpenAIRouter(PROVIDERS_PATH)
ledger = HonestOutcomeLedger(
    LEDGER_DB_PATH,
    fee_class=FEE_CLASS,
    slippage_bps_per_side=SLIPPAGE_BPS,
)
notifier = build_notifier(NOTIFIER_BACKEND)


class KillSwitchRequest(BaseModel):
    active: bool


class ChatMessage(BaseModel):
    agent: Literal["market_scout", "trade_manager", "direct_trader"]
    prompt: str
    provider_override: str | None = None
    model_override: str | None = None


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "execution_mode": EXECUTION_MODE,
        "kill_switch_active": KILL_SWITCH_PATH.exists(),
        "providers": router.list_providers(),
        "notifier_backend": NOTIFIER_BACKEND,
        "workspace_ready": (WORKSPACE_DIR / "CONTEXT.md").exists(),
    }


@app.post("/api/kill-switch")
def toggle_kill_switch(req: KillSwitchRequest) -> dict:
    KILL_SWITCH_PATH.parent.mkdir(parents=True, exist_ok=True)
    if req.active:
        KILL_SWITCH_PATH.write_text("ACTIVE\n", encoding="utf-8")
    elif KILL_SWITCH_PATH.exists():
        KILL_SWITCH_PATH.unlink()
    return {"kill_switch_active": KILL_SWITCH_PATH.exists()}


@app.get("/api/ledger/summary")
def ledger_summary(execution_mode: str | None = None) -> dict:
    return asdict(ledger.summarize(execution_mode=execution_mode))


@app.get("/api/ledger/rows")
def ledger_rows(limit: int = 100, execution_mode: str | None = None) -> list[dict]:
    return ledger.list_rows(limit=limit, execution_mode=execution_mode)


@app.get("/api/leads/inbox")
def list_inbox_leads() -> list[dict]:
    inbox_dir = WORKSPACE_DIR / "leads" / "inbox"
    if not inbox_dir.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(inbox_dir.glob("*.json"))]


@app.get("/api/audit/tail")
def audit_tail(limit: int = 50) -> list[dict]:
    if not AUDIT_PATH.exists():
        return []
    lines = AUDIT_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
    return [json.loads(line) for line in lines if line.strip()]


@app.get("/api/stocks/{ticker}/dossier")
def get_stock_dossier(ticker: str) -> dict:
    safe_ticker = ticker.replace("/", "_").upper()
    path = WORKSPACE_DIR / "reference" / "stocks" / f"{safe_ticker}.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Dossier not found for {safe_ticker}")
    return {"ticker": safe_ticker, "markdown": path.read_text(encoding="utf-8")}


@app.websocket("/ws/console")
async def agent_console_ws(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            payload = await websocket.receive_json()
            msg = ChatMessage(**payload)
            selection = router.default_selection(msg.agent)
            # Phase 3/4: Dispatch to Pydantic AI agent runner matching msg.agent & EXECUTION_MODE
            await websocket.send_json(
                {
                    "type": "status",
                    "execution_mode": EXECUTION_MODE,
                    "agent": msg.agent,
                    "provider": msg.provider_override or selection.provider_name,
                    "model": msg.model_override or selection.model_name,
                    "detail": "Gateway ready — wire Pydantic AI agent runners in Phase 3.",
                }
            )
    except WebSocketDisconnect:
        return
