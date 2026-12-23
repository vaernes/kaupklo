"""NordClaw Gateway Daemon — FastAPI WebSocket control plane, scheduler, ledger API & UI.

Binds strictly to 127.0.0.1 by default. Holds NO Nordnet brokerage credentials.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from pydantic_ai import Agent

from src.desktop.secrets import SecretStore
from src.gateway.icm import (
    VALID_LEAD_APPROVAL_MODES,
    AgentRole,
    LeadApprovalMode,
    atomic_write_text,
    list_approved_leads,
    list_inbox_leads,
    load_agent_context,
    move_lead_to_reviewed,
    promote_inbox_lead,
    resolve_workspace_path,
    sanitize_identifier,
    sanitize_ticker,
)
from src.gateway.llm_router import OpenAIRouter
from src.gateway.mcp_inspector import (
    compute_session_status,
    inspect_mcp_connection,
    read_session_metadata,
)
from src.gateway.notifications import (
    AlertEvent,
    Notifier,
    build_notifier,
    parse_signl4_ack_webhook,
)
from src.gateway.scheduler import HeartbeatManager
from src.gateway.ui import mount_control_ui
from src.quant.exchanges import ExchangeRegistry
from src.quant.knowledge import MarketKnowledgeStore, load_retention_policy
from src.quant.ledger import (
    FeeClass,
    HonestOutcomeLedger,
    compare_fee_models,
    normalize_fee_class,
)
from src.quant.news_sources import NewsSourceRegistry
from src.quant.readiness import evaluate_shadow_readiness
from src.version import get_build_info

ChatStreamHandler = Callable[
    [str, str, str, str, str | None],
    AsyncIterator[str],
]

ROLE_MAP: dict[str, AgentRole] = {
    "market_scout": "scout",
    "trade_manager": "trader",
    "direct_trader": "direct",
}


class McpSessionRefreshRequest(BaseModel):
    nordnet_mcp_token: str | None = Field(default=None, max_length=512)
    designated_account_id: str | None = Field(default=None, max_length=64)


class KillSwitchRequest(BaseModel):
    active: bool


class LeadActionRequest(BaseModel):
    action: Literal["promote", "dismiss"]


class DossierUpdateRequest(BaseModel):
    markdown: str


class ChatMessage(BaseModel):
    agent: Literal["market_scout", "trade_manager", "direct_trader"]
    prompt: str
    provider_override: str | None = None
    model_override: str | None = None
    ticker: str | None = None


class SetupWizardRequest(BaseModel):
    provider: str
    model: str
    api_key: str | None = None
    execution_mode: Literal["shadow", "guarded_approval"] = "shadow"
    lead_approval_mode: LeadApprovalMode = "auto_unless_dismissed"
    fee_class: FeeClass = "mini"
    slippage_bps_per_side: float = Field(default=5.0, ge=0.0, le=200.0)
    max_order_nok: int = Field(default=5000, gt=0)
    max_orders_per_day: int = Field(default=3, gt=0)
    allowed_tickers: list[str] = Field(
        default_factory=lambda: ["EQNR", "DNB", "KOG", "MOWI", "ORK", "TEL"]
    )
    broker_mode: Literal["paper", "nordnet_mcp"] = "paper"
    nordnet_mcp_url: str | None = None
    nordnet_mcp_token: str | None = None


class PolicyPreferencesRequest(BaseModel):
    lead_approval_mode: LeadApprovalMode | None = None
    fee_class: FeeClass | None = None
    slippage_bps_per_side: float | None = Field(default=None, ge=0.0, le=200.0)


class ProviderTestRequest(BaseModel):
    provider: str
    api_key: str | None = None


class NewsSourceConfigureRequest(BaseModel):
    source_id: str
    enabled: bool | None = None
    api_key: str | None = None
    default_feed_url: str | None = None


class NewsSourceTestRequest(BaseModel):
    source_id: str
    api_key: str | None = None


@dataclass
class GatewayState:
    providers_path: Path
    policy_path: Path
    workspace_dir: Path
    ledger_db_path: Path
    kill_switch_path: Path
    audit_path: Path
    proxy_mcp_url: str
    notifier_backend: str
    router: OpenAIRouter
    ledger: HonestOutcomeLedger
    notifier: Notifier
    heartbeats: HeartbeatManager
    setup_marker_path: Path | None = None
    secret_store: SecretStore | None = None
    exchanges: ExchangeRegistry | None = None
    news_sources: NewsSourceRegistry | None = None
    knowledge: MarketKnowledgeStore | None = None
    ui_mounted: bool = False
    chat_handler: ChatStreamHandler | None = None

    def effective_setup_marker(self) -> Path:
        if self.setup_marker_path is not None:
            return self.setup_marker_path
        return self.policy_path.parent / "setup_complete.json"

    def load_policy(self) -> dict[str, Any]:
        if not self.policy_path.exists():
            return {"execution_mode": "guarded_approval", "direct_llm": {"confirm_opt_in": False}}
        return yaml.safe_load(self.policy_path.read_text(encoding="utf-8")) or {}

    def execution_mode_info(self) -> tuple[str, bool]:
        raw = self.load_policy()
        mode = str(raw.get("execution_mode", "guarded_approval")).strip().lower()
        confirm = bool((raw.get("direct_llm") or {}).get("confirm_opt_in", False))
        return mode, confirm

    def lead_approval_mode(self) -> LeadApprovalMode:
        raw = self.load_policy()
        val = str(raw.get("lead_approval_mode", "auto_unless_dismissed")).strip().lower()
        if val in VALID_LEAD_APPROVAL_MODES:
            return val  # type: ignore[return-value]
        return "auto_unless_dismissed"

    def sync_cost_model(self) -> tuple[FeeClass, float]:
        fee_class, slippage = _load_cost_model(self.policy_path)
        self.ledger.fee_class = fee_class
        self.ledger.slippage_bps_per_side = slippage
        return fee_class, slippage


def _load_cost_model(policy_path: Path) -> tuple[FeeClass, float]:
    if not policy_path.exists():
        return "mini", 5.0
    raw = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
    cost_cfg = raw.get("cost_model") or {}
    try:
        fee_class = normalize_fee_class(cost_cfg.get("fee_class"), default="mini")
    except ValueError:
        fee_class = "mini"
    slippage = float(cost_cfg.get("slippage_bps_per_side", 5.0))
    return fee_class, slippage


def _build_default_state(
    *,
    providers_path: Path | None = None,
    policy_path: Path | None = None,
    workspace_dir: Path | None = None,
    ledger_db_path: Path | None = None,
    kill_switch_path: Path | None = None,
    audit_path: Path | None = None,
    proxy_mcp_url: str | None = None,
    notifier_backend: str | None = None,
    setup_marker_path: Path | None = None,
    secret_store: SecretStore | None = None,
    exchanges_path: Path | None = None,
    news_sources_path: Path | None = None,
    knowledge_db_path: Path | None = None,
    heartbeats: HeartbeatManager | None = None,
    chat_handler: ChatStreamHandler | None = None,
) -> GatewayState:
    prov = providers_path or Path(os.environ.get("PROVIDERS_PATH", "config/providers.yaml"))
    pol = policy_path or Path(os.environ.get("POLICY_SUMMARY_PATH", "config/policy.yaml"))
    ex_path = exchanges_path or Path(
        os.environ.get("EXCHANGES_PATH", str(pol.parent / "exchanges.yaml"))
    )
    ns_path = news_sources_path or Path(
        os.environ.get("NEWS_SOURCES_PATH", str(pol.parent / "news_sources.yaml"))
    )
    ws = workspace_dir or Path(os.environ.get("WORKSPACE_DIR", "workspace"))
    db = ledger_db_path or Path(
        os.environ.get("LEDGER_DB_PATH", "data/gateway/outcome_ledger.sqlite")
    )
    kdb = knowledge_db_path or Path(
        os.environ.get("KNOWLEDGE_DB_PATH", str(db.parent / "market_knowledge.sqlite"))
    )
    ks = kill_switch_path or Path(os.environ.get("KILL_SWITCH_PATH", "data/proxy/KILL_SWITCH"))
    aud = audit_path or Path(os.environ.get("AUDIT_READONLY_PATH", "data/proxy/audit.jsonl"))
    proxy_url = proxy_mcp_url or os.environ.get("PROXY_MCP_URL", "http://127.0.0.1:8001/mcp")
    notifier_name = notifier_backend or os.environ.get("NOTIFIER_BACKEND", "noop")
    setup_marker = setup_marker_path or Path(
        os.environ.get("NORDCLAW_SETUP_MARKER", str(pol.parent / "setup_complete.json"))
    )

    fee_class, slippage = _load_cost_model(pol)
    state_obj = GatewayState(
        providers_path=prov,
        policy_path=pol,
        workspace_dir=ws,
        ledger_db_path=db,
        kill_switch_path=ks,
        audit_path=aud,
        proxy_mcp_url=proxy_url,
        notifier_backend=notifier_name,
        router=OpenAIRouter(prov),
        ledger=HonestOutcomeLedger(db, fee_class=fee_class, slippage_bps_per_side=slippage),
        notifier=build_notifier(notifier_name),
        heartbeats=heartbeats
        or HeartbeatManager(),
        setup_marker_path=setup_marker,
        secret_store=secret_store,
        exchanges=ExchangeRegistry(ex_path),
        news_sources=NewsSourceRegistry(ns_path),
        knowledge=MarketKnowledgeStore(kdb),
        chat_handler=chat_handler,
    )
    if heartbeats is None:
        async def _lazy_eod_scan() -> dict[str, Any]:
            from src.gateway.pipeline import run_eod_scan_job

            return await run_eod_scan_job(state_obj)

        async def _lazy_open_pricing() -> dict[str, Any]:
            from src.gateway.pipeline import run_open_pricing_job

            return await run_open_pricing_job(state_obj)

        state_obj.heartbeats = HeartbeatManager(
            eod_scan_handler=_lazy_eod_scan,
            open_pricing_handler=_lazy_open_pricing,
        )
    return state_obj


def create_app(
    *,
    state: GatewayState | None = None,
    enable_scheduler: bool = True,
    mount_ui: bool = False,
    **state_kwargs: Any,
) -> FastAPI:
    gw = state or _build_default_state(**state_kwargs)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_scheduler:
            gw.heartbeats.start()
        try:
            yield
        finally:
            if enable_scheduler:
                gw.heartbeats.shutdown()

    build_info = get_build_info()
    application = FastAPI(title="NordClaw Gateway", version=build_info.build_id, lifespan=lifespan)
    application.state.gateway = gw

    @application.get("/")
    def root() -> Any:
        if gw.ui_mounted:
            return RedirectResponse(url="/ui/")
        return health()

    @application.get("/api/health")
    def health() -> dict[str, Any]:
        mode, confirm = gw.execution_mode_info()
        fee_class, slippage = gw.sync_cost_model()
        return {
            "status": "ok",
            "version": build_info.version,
            "git_sha": build_info.git_short_sha,
            "build_id": build_info.build_id,
            "execution_mode": mode,
            "direct_llm_confirmed": confirm,
            "lead_approval_mode": gw.lead_approval_mode(),
            "fee_class": fee_class,
            "slippage_bps_per_side": slippage,
            "kill_switch_active": gw.kill_switch_path.exists(),
            "providers": gw.router.list_providers(),
            "notifier_backend": gw.notifier_backend,
            "workspace_ready": (gw.workspace_dir / "CONTEXT.md").exists(),
            "scheduler_running": gw.heartbeats.is_running,
            "jobs_count": len(gw.heartbeats.list_jobs()),
        }

    @application.post("/api/kill-switch")
    def toggle_kill_switch(req: KillSwitchRequest) -> dict[str, bool]:
        gw.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
        if req.active:
            atomic_write_text(gw.kill_switch_path, "ACTIVE\n")
        elif gw.kill_switch_path.exists():
            gw.kill_switch_path.unlink()
        return {"kill_switch_active": gw.kill_switch_path.exists()}

    @application.get("/api/ledger/summary")
    def ledger_summary(execution_mode: str | None = None) -> dict[str, Any]:
        return asdict(gw.ledger.summarize(execution_mode=execution_mode))

    @application.get("/api/ledger/comparison")
    def ledger_comparison() -> dict[str, dict[str, Any]]:
        return {
            "ALL": asdict(gw.ledger.summarize(execution_mode=None)),
            "shadow": asdict(gw.ledger.summarize(execution_mode="shadow")),
            "guarded_approval": asdict(gw.ledger.summarize(execution_mode="guarded_approval")),
            "direct_llm": asdict(gw.ledger.summarize(execution_mode="direct_llm")),
        }

    @application.get("/api/ledger/rows")
    def ledger_rows(limit: int = 100, execution_mode: str | None = None) -> list[dict[str, Any]]:
        return gw.ledger.list_rows(limit=limit, execution_mode=execution_mode)

    @application.get("/api/ledger/export/csv")
    def export_ledger_csv(execution_mode: str | None = None) -> FileResponse:
        safe_mode = execution_mode.strip().lower() if execution_mode else None
        if safe_mode and safe_mode not in {"shadow", "guarded_approval", "direct_llm"}:
            raise HTTPException(status_code=400, detail=f"Invalid execution_mode: {execution_mode}")
        tag = safe_mode or "all"
        filename = f"nordclaw_ledger_{tag}.csv"
        out_path = gw.workspace_dir / "runs" / "exports" / filename
        gw.ledger.export_csv(out_path, execution_mode=safe_mode)
        return FileResponse(out_path, media_type="text/csv", filename=filename)

    @application.get("/api/readiness")
    def shadow_readiness(
        min_days: int = 20,
        min_closed_trades: int = 0,
        require_positive_expectancy: bool = False,
    ) -> dict[str, Any]:
        return asdict(
            evaluate_shadow_readiness(
                gw.ledger,
                min_trading_days=min_days,
                min_closed_trades=min_closed_trades,
                require_positive_expectancy=require_positive_expectancy,
            )
        )

    @application.get("/api/cost-impact")
    def cost_impact(
        order_nok: float | None = None,
        risk_nok: float = 300.0,
        fee_class: str | None = None,
        slippage_bps: float | None = None,
    ) -> dict[str, Any]:
        pol = gw.load_policy()
        cur_fee, cur_slip = gw.sync_cost_model()
        try:
            chosen_fee = normalize_fee_class(fee_class, default=cur_fee) if fee_class else cur_fee
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        effective_order = (
            float(order_nok)
            if order_nok is not None
            else float(pol.get("max_order_nok", 5000.0))
        )
        effective_slip = float(slippage_bps) if slippage_bps is not None else cur_slip
        return compare_fee_models(
            effective_order,
            active_fee_class=chosen_fee,
            slippage_bps_per_side=effective_slip,
            planned_risk_nok=risk_nok,
        )

    @application.post("/api/policy/preferences")
    def update_policy_preferences(req: PolicyPreferencesRequest) -> dict[str, Any]:
        raw_pol = gw.load_policy()
        if req.lead_approval_mode is not None:
            raw_pol["lead_approval_mode"] = req.lead_approval_mode
        cost_cfg = dict(raw_pol.get("cost_model") or {})
        if req.fee_class is not None:
            cost_cfg["fee_class"] = req.fee_class
        if req.slippage_bps_per_side is not None:
            cost_cfg["slippage_bps_per_side"] = float(req.slippage_bps_per_side)
        if cost_cfg:
            raw_pol["cost_model"] = cost_cfg
        atomic_write_text(gw.policy_path, yaml.safe_dump(raw_pol, sort_keys=False))
        fee_class, slippage = gw.sync_cost_model()
        return {
            "lead_approval_mode": gw.lead_approval_mode(),
            "fee_class": fee_class,
            "slippage_bps_per_side": slippage,
        }

    @application.post("/api/notifications/test")
    async def test_notification() -> dict[str, Any]:
        sent = await gw.notifier.send(
            AlertEvent(
                title="NordClaw Test Alert",
                message="Notification adapter health check.",
                severity="info",
                external_id="nordclaw-test-alert",
            )
        )
        return {"backend": gw.notifier_backend, "sent": sent}

    @application.post("/api/notifications/ack/signl4")
    def signl4_ack_webhook(payload: dict[str, Any]) -> dict[str, Any]:
        """Read-only outbound SIGNL4 ack logger (NEVER triggers broker actions)."""
        ack = parse_signl4_ack_webhook(payload)
        ack_path = gw.workspace_dir / "runs" / "notification_acks.jsonl"
        ack_path.parent.mkdir(parents=True, exist_ok=True)
        with ack_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(ack), ensure_ascii=False) + "\n")
        return asdict(ack)

    @application.get("/api/leads/inbox")
    def get_inbox_leads() -> list[dict[str, Any]]:
        return [lead.model_dump(mode="json") for lead in list_inbox_leads(gw.workspace_dir)]

    @application.get("/api/leads/approved")
    def get_approved_leads() -> list[dict[str, Any]]:
        return [lead.model_dump(mode="json") for lead in list_approved_leads(gw.workspace_dir)]

    @application.post("/api/leads/{lead_id}/action")
    def act_on_lead(lead_id: str, req: LeadActionRequest) -> dict[str, Any]:
        try:
            safe_id = sanitize_identifier(lead_id, label="lead_id")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        inbox_match = next(
            (item for item in list_inbox_leads(gw.workspace_dir) if item.lead_id == safe_id),
            None,
        )
        approved_match = next(
            (item for item in list_approved_leads(gw.workspace_dir) if item.lead_id == safe_id),
            None,
        )
        target = inbox_match or approved_match
        if target is None:
            raise HTTPException(status_code=404, detail=f"Lead not found in inbox: {safe_id}")

        if req.action == "promote":
            dest = promote_inbox_lead(gw.workspace_dir, target)
            return {"lead_id": safe_id, "status": "APPROVED", "path": str(dest)}

        dest = move_lead_to_reviewed(gw.workspace_dir, target, "REJECTED")
        mode, _ = gw.execution_mode_info()
        gw.ledger.record_event(
            entry_id=f"{safe_id}:UI_DISMISS",
            run_id=target.verdict.run_id,
            execution_mode=mode,  # type: ignore[arg-type]
            strategy_id="trend_momentum_v1",
            ticker=target.ticker,
            side="BUY",
            status="VETOED",
            reason="user_dismissed_in_ui",
            provenance_payload={"lead_id": safe_id, "action": "dismiss"},
        )
        return {"lead_id": safe_id, "status": "REJECTED", "path": str(dest)}

    @application.get("/api/orders/staged")
    def get_staged_orders(run_id: str | None = None) -> dict[str, Any]:
        runs_dir = gw.workspace_dir / "runs"
        if not runs_dir.exists():
            return {"run_id": None, "intents": []}
        if run_id is not None:
            try:
                safe_run = sanitize_identifier(run_id, label="run_id")
                target = resolve_workspace_path(gw.workspace_dir, "runs", safe_run, "04_staged_orders.json")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if not target.exists():
                return {"run_id": safe_run, "intents": []}
            return json.loads(target.read_text(encoding="utf-8"))

        candidates = sorted(runs_dir.glob("*/04_staged_orders.json"), reverse=True)
        if not candidates:
            return {"run_id": None, "intents": []}
        return json.loads(candidates[0].read_text(encoding="utf-8"))

    @application.get("/api/charts/{run_id}/{ticker}")
    def get_chart(run_id: str, ticker: str) -> FileResponse:
        try:
            safe_run = sanitize_identifier(run_id, label="run_id")
            safe_ticker = sanitize_ticker(ticker)
            path = resolve_workspace_path(
                gw.workspace_dir, "runs", safe_run, "charts", f"{safe_ticker}.png"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"Chart not found: {safe_run}/{safe_ticker}")
        return FileResponse(path, media_type="image/png")

    @application.get("/api/audit/tail")
    def audit_tail(limit: int = 50) -> list[dict[str, Any]]:
        if not gw.audit_path.exists():
            return []
        lines = gw.audit_path.read_text(encoding="utf-8").splitlines()[-limit:]
        return [json.loads(line) for line in lines if line.strip()]

    @application.get("/api/stocks")
    def list_stocks() -> list[str]:
        stocks_dir = gw.workspace_dir / "reference" / "stocks"
        if not stocks_dir.exists():
            return []
        return sorted(p.stem for p in stocks_dir.glob("*.md") if p.stem != "_template")

    @application.get("/api/stocks/{ticker}/dossier")
    def get_stock_dossier(ticker: str) -> dict[str, str]:
        try:
            safe_ticker = sanitize_ticker(ticker)
            path = resolve_workspace_path(
                gw.workspace_dir, "reference", "stocks", f"{safe_ticker}.md"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"Dossier not found for {safe_ticker}")
        return {"ticker": safe_ticker, "markdown": path.read_text(encoding="utf-8")}

    @application.put("/api/stocks/{ticker}/dossier")
    def update_stock_dossier(ticker: str, req: DossierUpdateRequest) -> dict[str, str]:
        try:
            safe_ticker = sanitize_ticker(ticker)
            path = resolve_workspace_path(
                gw.workspace_dir, "reference", "stocks", f"{safe_ticker}.md"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        atomic_write_text(path, req.markdown)
        return {"ticker": safe_ticker, "status": "saved"}

    @application.get("/api/heartbeats")
    def list_heartbeats() -> list[dict[str, Any]]:
        return gw.heartbeats.list_jobs()

    @application.post("/api/heartbeats/{job_id}/pause")
    def pause_heartbeat(job_id: str) -> dict[str, Any]:
        try:
            return gw.heartbeats.pause_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.post("/api/heartbeats/{job_id}/resume")
    def resume_heartbeat(job_id: str) -> dict[str, Any]:
        try:
            return gw.heartbeats.resume_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.post("/api/heartbeats/{job_id}/trigger")
    async def trigger_heartbeat(job_id: str) -> dict[str, Any]:
        try:
            return await gw.heartbeats.trigger_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/setup/status")
    def setup_status() -> dict[str, Any]:
        marker = gw.effective_setup_marker()
        completed = marker.exists()
        broker_mode = "paper"
        if completed:
            try:
                meta = json.loads(marker.read_text(encoding="utf-8"))
                broker_mode = str(meta.get("broker_mode", "paper"))
            except (ValueError, OSError):
                broker_mode = "paper"
        raw_prov = yaml.safe_load(gw.providers_path.read_text(encoding="utf-8")) or {}
        has_key = any(
            bool(os.environ.get(str(cfg.get("api_key_env", "")), ""))
            for cfg in (raw_prov.get("providers") or {}).values()
            if cfg.get("api_key_env")
        )
        mode, _ = gw.execution_mode_info()
        return {
            "setup_completed": completed,
            "execution_mode": mode,
            "providers": gw.router.list_providers(),
            "has_any_api_key": has_key,
            "broker_mode": broker_mode,
        }

    @application.post("/api/setup/complete")
    def complete_setup(req: SetupWizardRequest) -> dict[str, Any]:
        raw_prov = yaml.safe_load(gw.providers_path.read_text(encoding="utf-8")) or {}
        providers_map = raw_prov.get("providers") or {}
        if req.provider not in providers_map:
            raise HTTPException(status_code=400, detail=f"Unknown provider: {req.provider}")

        try:
            clean_tickers = [sanitize_ticker(t) for t in req.allowed_tickers if t.strip()]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not clean_tickers:
            raise HTTPException(status_code=400, detail="At least one allowed ticker is required")

        # Save LLM API key only to SecretStore / gateway process env (never to config files).
        if req.api_key and req.api_key.strip():
            api_key_env = str(providers_map[req.provider].get("api_key_env", ""))
            if api_key_env:
                if gw.secret_store is not None:
                    gw.secret_store.set_secret(api_key_env, req.api_key.strip())
                os.environ[api_key_env] = req.api_key.strip()

        # Save Nordnet token ONLY in SecretStore (never in gateway env or any file!).
        if req.nordnet_mcp_token and req.nordnet_mcp_token.strip() and gw.secret_store is not None:
            gw.secret_store.set_secret("NORDNET_MCP_TOKEN", req.nordnet_mcp_token.strip())

        agent_models = dict(raw_prov.get("agent_models") or {})
        for role in ("market_scout", "trade_manager"):
            role_cfg = dict(agent_models.get(role) or {})
            role_cfg["provider"] = req.provider
            role_cfg["model"] = req.model.strip()
            agent_models[role] = role_cfg
        raw_prov["agent_models"] = agent_models
        atomic_write_text(gw.providers_path, yaml.safe_dump(raw_prov, sort_keys=False))
        gw.router.reload()

        raw_pol = gw.load_policy()
        raw_pol["execution_mode"] = req.execution_mode
        raw_pol["lead_approval_mode"] = req.lead_approval_mode
        raw_pol["max_order_nok"] = req.max_order_nok
        raw_pol["max_orders_per_day"] = req.max_orders_per_day
        raw_pol["allowed_tickers"] = clean_tickers
        cost_cfg = dict(raw_pol.get("cost_model") or {})
        cost_cfg["fee_class"] = req.fee_class
        cost_cfg["slippage_bps_per_side"] = float(req.slippage_bps_per_side)
        raw_pol["cost_model"] = cost_cfg
        direct_cfg = dict(raw_pol.get("direct_llm") or {})
        direct_cfg["confirm_opt_in"] = False
        raw_pol["direct_llm"] = direct_cfg
        atomic_write_text(gw.policy_path, yaml.safe_dump(raw_pol, sort_keys=False))
        gw.sync_cost_model()

        now_iso = datetime.now(UTC).isoformat()
        marker = gw.effective_setup_marker()
        marker_payload = {
            "completed_at": now_iso,
            "broker_mode": req.broker_mode,
            "nordnet_mcp_url": req.nordnet_mcp_url.strip()
            if req.broker_mode == "nordnet_mcp" and req.nordnet_mcp_url
            else None,
            "session_started_at": now_iso if req.broker_mode == "nordnet_mcp" else None,
        }
        atomic_write_text(marker, json.dumps(marker_payload, indent=2) + "\n")

        return {
            "setup_completed": True,
            "execution_mode": req.execution_mode,
            "broker_mode": req.broker_mode,
            "provider": req.provider,
            "model": req.model.strip(),
        }

    @application.get("/api/providers")
    def list_providers() -> dict[str, Any]:
        gw.router.reload()
        raw = yaml.safe_load(gw.providers_path.read_text(encoding="utf-8")) or {}
        providers_meta = []
        for name, cfg in sorted((raw.get("providers") or {}).items()):
            env_name = str(cfg.get("api_key_env", ""))
            providers_meta.append(
                {
                    "name": name,
                    "base_url": cfg.get("base_url"),
                    "default_model": gw.router.default_model_for_provider(name),
                    "api_key_env": env_name,
                    "api_key_configured": bool(os.environ.get(env_name, "")) if env_name else False,
                }
            )
        return {
            "providers": providers_meta,
            "agent_models": raw.get("agent_models") or {},
            "notifier_backend": gw.notifier_backend,
            "notifier_status": (
                "active" if gw.notifier_backend.strip().lower() not in {"", "noop", "disabled"} else "disabled_noop"
            ),
        }

    @application.post("/api/providers/test")
    async def test_provider_endpoint(req: ProviderTestRequest) -> dict[str, Any]:
        return await gw.router.test_provider_connection(
            req.provider.strip(),
            api_key_override=req.api_key,
        )

    @application.get("/api/exchanges")
    def list_exchanges_endpoint() -> dict[str, Any]:
        reg = gw.exchanges or ExchangeRegistry()
        return reg.to_api_payload()

    @application.get("/api/news-sources")
    def list_news_sources_endpoint() -> list[dict[str, Any]]:
        reg = gw.news_sources or NewsSourceRegistry()
        return reg.list_sources()

    @application.post("/api/news-sources/test")
    async def test_news_source_endpoint(req: NewsSourceTestRequest) -> dict[str, Any]:
        reg = gw.news_sources or NewsSourceRegistry()
        return await reg.test_source(req.source_id.strip(), api_key_override=req.api_key)

    @application.post("/api/news-sources/configure")
    def configure_news_source_endpoint(req: NewsSourceConfigureRequest) -> dict[str, Any]:
        reg = gw.news_sources or NewsSourceRegistry()
        if not reg.config_path.exists():
            raise HTTPException(status_code=404, detail="news_sources.yaml not found")
        raw = yaml.safe_load(reg.config_path.read_text(encoding="utf-8")) or {}
        sources_map = raw.get("sources") or {}
        if req.source_id not in sources_map:
            raise HTTPException(status_code=404, detail=f"Unknown news source: {req.source_id}")

        cfg = dict(sources_map[req.source_id])
        if req.enabled is not None:
            cfg["enabled"] = bool(req.enabled)
        if req.default_feed_url is not None:
            cfg["default_feed_url"] = req.default_feed_url.strip()

        # Store API key ONLY in SecretStore + gateway env (never in YAML or response).
        if req.api_key and req.api_key.strip():
            env_name = str(cfg.get("api_key_env") or "")
            if env_name:
                if gw.secret_store is not None:
                    gw.secret_store.set_secret(env_name, req.api_key.strip())
                os.environ[env_name] = req.api_key.strip()

        sources_map[req.source_id] = cfg
        raw["sources"] = sources_map
        atomic_write_text(reg.config_path, yaml.safe_dump(raw, sort_keys=False))
        reg.reload()
        return next(item for item in reg.list_sources() if item["id"] == req.source_id)

    @application.get("/api/knowledge/stats")
    def knowledge_stats_endpoint() -> dict[str, Any]:
        store = gw.knowledge
        if store is None:
            return {"total_docs": 0, "total_market_snapshots": 0}
        ret_path = gw.news_sources.config_path if gw.news_sources is not None else None
        return store.stats(load_retention_policy(ret_path))

    @application.get("/api/knowledge/search")
    def knowledge_search_endpoint(
        q: str = "",
        ticker: str | None = None,
        doc_type: str | None = None,
        since_date: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        store = gw.knowledge
        if store is None:
            return {"docs": [], "snapshot": None}
        docs = store.search(
            query=q,
            ticker=ticker,
            doc_type=doc_type,
            since_date=since_date,
            limit=max(1, min(100, limit)),
        )
        snap = store.latest_market_snapshot(ticker) if ticker and ticker.strip() else None
        return {"docs": docs, "snapshot": snap}

    @application.post("/api/knowledge/prune")
    def knowledge_prune_endpoint() -> dict[str, Any]:
        store = gw.knowledge
        if store is None:
            return {"indexed_manual": 0, "pruned": {}}
        indexed = store.index_manual_research(gw.workspace_dir, exchanges=gw.exchanges)
        ret_path = gw.news_sources.config_path if gw.news_sources is not None else None
        policy = load_retention_policy(ret_path)
        pruned = store.prune(policy, workspace_dir=gw.workspace_dir)
        return {"indexed_manual": indexed, "pruned": pruned, "stats": store.stats(policy)}

    @application.get("/api/mcp/inspect")
    async def mcp_inspect() -> dict[str, Any]:
        return await inspect_mcp_connection(gw)

    @application.post("/api/mcp/session/refresh")
    def refresh_mcp_session(req: McpSessionRefreshRequest) -> dict[str, Any]:
        # Token stays strictly in OS Keyring / SecretStore (never in gateway env or disk files).
        if req.nordnet_mcp_token and req.nordnet_mcp_token.strip() and gw.secret_store is not None:
            gw.secret_store.set_secret("NORDNET_MCP_TOKEN", req.nordnet_mcp_token.strip())

        raw_pol = gw.load_policy()
        if req.designated_account_id is not None:
            nn_cfg = dict(raw_pol.get("nordnet_mcp") or {})
            cleaned_acc = req.designated_account_id.strip()
            nn_cfg["designated_account_id"] = cleaned_acc or None
            raw_pol["nordnet_mcp"] = nn_cfg
            atomic_write_text(gw.policy_path, yaml.safe_dump(raw_pol, sort_keys=False))

        marker = gw.effective_setup_marker()
        existing = read_session_metadata(marker)
        now_iso = datetime.now(UTC).isoformat()
        payload: dict[str, Any] = {}
        if marker.exists():
            try:
                loaded = json.loads(marker.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    payload.update(loaded)
            except (OSError, ValueError):
                pass
        payload.setdefault("broker_mode", existing["broker_mode"])
        payload["session_started_at"] = now_iso
        atomic_write_text(marker, json.dumps(payload, indent=2) + "\n")

        nn_pol = raw_pol.get("nordnet_mcp") or {}
        max_h = float(nn_pol.get("session_max_hours", 12.0))
        return compute_session_status(
            broker_mode=str(payload.get("broker_mode", "paper")),
            session_started_at=now_iso,
            session_max_hours=max_h,
        )

    @application.websocket("/ws/console")
    async def agent_console_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            while True:
                payload = await websocket.receive_json()
                msg = ChatMessage(**payload)
                mode, direct_confirmed = gw.execution_mode_info()

                if msg.agent == "direct_trader" and not (
                    mode == "direct_llm" and direct_confirmed
                ):
                    await websocket.send_json(
                        {
                            "type": "error",
                            "execution_mode": mode,
                            "detail": (
                                "direct_trader requires execution_mode='direct_llm' "
                                "and direct_llm.confirm_opt_in=true"
                            ),
                        }
                    )
                    continue

                selection = gw.router.resolve_selection(
                    msg.agent, msg.provider_override, msg.model_override
                )
                icm_context = load_agent_context(gw.workspace_dir, ROLE_MAP[msg.agent], msg.ticker)

                await websocket.send_json(
                    {
                        "type": "status",
                        "stage": "started",
                        "execution_mode": mode,
                        "direct_llm_confirmed": direct_confirmed,
                        "agent": msg.agent,
                        "provider": selection.provider_name,
                        "model": selection.model_name,
                    }
                )
                await websocket.send_json(
                    {
                        "type": "trace",
                        "step": "context_loaded",
                        "files": sorted(icm_context.keys()),
                    }
                )

                try:
                    chunks: list[str] = []
                    if gw.chat_handler is not None:
                        async for delta in gw.chat_handler(
                            msg.agent,
                            msg.prompt,
                            selection.provider_name,
                            selection.model_name,
                            msg.ticker,
                        ):
                            chunks.append(delta)
                            await websocket.send_json({"type": "delta", "content": delta})
                    else:
                        model = gw.router.build_model(
                            msg.agent,
                            provider_override=msg.provider_override,
                            model_override=msg.model_override,
                        )
                        ctx_blob = "\n\n".join(
                            f"### {k}\n{v}" for k, v in icm_context.items()
                        )
                        knowledge_blob = (
                            gw.knowledge.build_llm_context_block(
                                query=msg.prompt,
                                ticker=msg.ticker,
                            )
                            if gw.knowledge is not None
                            else ""
                        )
                        full_input = (
                            f"{ctx_blob}\n\n{knowledge_blob}\n\n{msg.prompt}"
                            if knowledge_blob
                            else f"{ctx_blob}\n\n{msg.prompt}"
                        )
                        agent = Agent(model, tools=())
                        async with agent.run_stream(full_input) as result:
                            async for delta in result.stream_text(delta=True):
                                chunks.append(delta)
                                await websocket.send_json({"type": "delta", "content": delta})

                    await websocket.send_json(
                        {
                            "type": "final",
                            "content": "".join(chunks),
                            "execution_mode": mode,
                            "direct_llm_confirmed": direct_confirmed,
                            "provider": selection.provider_name,
                            "model": selection.model_name,
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - keep WebSocket alive on agent errors
                    await websocket.send_json({"type": "error", "detail": str(exc)})
        except WebSocketDisconnect:
            return

    if mount_ui:
        mount_control_ui(application, gw, mount_path="/ui")
        gw.ui_mounted = True

    return application


app = create_app(mount_ui=True)


def main() -> None:
    import uvicorn

    host = os.environ.get("GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWAY_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
