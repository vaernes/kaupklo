"""Offline Phase 4 tests: Gateway REST API, APScheduler heartbeats, WebSocket, and NiceGUI UI."""

from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from src.gateway.app import _build_default_state, create_app
from src.gateway.icm import write_inbox_lead
from src.gateway.scheduler import HeartbeatManager
from src.gateway.schemas import CatalystVerdict, LeadItem
from src.gateway.ui import mode_badge_spec

REPO_WORKSPACE = Path(__file__).resolve().parent.parent / "workspace"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _setup_state_kwargs(tmp_path: Path, *, mode: str = "guarded_approval", confirm_direct: bool = False) -> dict:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)

    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "execution_mode": mode,
                "kill_switch_file": str(tmp_path / "KILL_SWITCH"),
                "max_order_nok": 5000,
                "max_orders_per_day": 3,
                "allowed_order_types": ["LIMIT"],
                "allowed_tickers": ["EQNR", "KOG"],
                "direct_llm": {"confirm_opt_in": confirm_direct},
                "cost_model": {"fee_class": "mini", "slippage_bps_per_side": 5.0},
            }
        ),
        encoding="utf-8",
    )

    providers_path = tmp_path / "providers.yaml"
    providers_path.write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "alpha": {
                        "base_url": "https://alpha.local/v1",
                        "api_key_env": "PHASE4_TEST_API_KEY",
                    }
                },
                "agent_models": {
                    "market_scout": {"provider": "alpha", "model": "alpha-nano", "temperature": 0.1},
                    "trade_manager": {"provider": "alpha", "model": "alpha-flash", "temperature": 0.0},
                    "direct_trader": {"provider": "alpha", "model": "alpha-direct", "temperature": 0.2},
                },
            }
        ),
        encoding="utf-8",
    )

    return {
        "providers_path": providers_path,
        "policy_path": policy_path,
        "workspace_dir": ws,
        "ledger_db_path": tmp_path / "outcome_ledger.sqlite",
        "kill_switch_path": tmp_path / "KILL_SWITCH",
        "audit_path": tmp_path / "audit.jsonl",
        "proxy_mcp_url": "http://127.0.0.1:8001/mcp",
        "notifier_backend": "noop",
    }


def _seed_lead(ws: Path, lead_id: str, ticker: str) -> None:
    lead = LeadItem(
        lead_id=lead_id,
        ticker=ticker,
        direction="BUY",
        quant_score=1.35,
        verdict=CatalystVerdict(
            run_id="2026-12-22",
            ticker=ticker,
            decision="CONFIRM",
            catalyst_summary="No red flags",
            confidence=0.89,
            cited_timestamps=["2026-12-22T07:00:00Z"],
        ),
    )
    write_inbox_lead(ws, lead)


def test_health_kill_switch_providers_no_secret_leak_and_localhost_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PHASE4_TEST_API_KEY", "SUPER_SECRET_KEY_VALUE_123")
    kwargs = _setup_state_kwargs(tmp_path)
    app = create_app(enable_scheduler=True, mount_ui=False, **kwargs)

    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert health["execution_mode"] == "guarded_approval"
        assert health["direct_llm_confirmed"] is False
        assert health["kill_switch_active"] is False
        assert health["notifier_backend"] == "noop"
        assert health["workspace_ready"] is True
        assert health["scheduler_running"] is True
        assert health["jobs_count"] == 2

        assert client.post("/api/kill-switch", json={"active": True}).json() == {"kill_switch_active": True}
        assert client.get("/api/health").json()["kill_switch_active"] is True
        assert client.post("/api/kill-switch", json={"active": False}).json() == {"kill_switch_active": False}

        resp = client.get("/api/providers")
        assert resp.status_code == 200
        assert "SUPER_SECRET_KEY_VALUE_123" not in resp.text
        data = resp.json()
        assert data["providers"][0]["api_key_configured"] is True
        assert data["notifier_backend"] == "noop"

    # Verify default binding in app.py is 127.0.0.1
    app_src = (Path(__file__).resolve().parent.parent / "src" / "gateway" / "app.py").read_text(
        encoding="utf-8"
    )
    assert 'os.environ.get("GATEWAY_HOST", "127.0.0.1")' in app_src


def test_heartbeats_pause_resume_and_trigger(tmp_path: Path) -> None:
    calls: list[str] = []

    async def fake_eod() -> dict:
        calls.append("eod")
        return {"ingested": 6}

    async def fake_open() -> dict:
        calls.append("open")
        return {"submitted": 1}

    hb = HeartbeatManager(eod_scan_handler=fake_eod, open_pricing_handler=fake_open)
    app = create_app(enable_scheduler=True, mount_ui=False, heartbeats=hb, **_setup_state_kwargs(tmp_path))

    with TestClient(app) as client:
        jobs = client.get("/api/heartbeats").json()
        by_id = {j["job_id"]: j for j in jobs}
        assert "17:00 Europe/Oslo" in by_id["daily_eod_scan"]["schedule_label"]
        assert "09:05 Europe/Oslo" in by_id["morning_open_pricing"]["schedule_label"]

        paused = client.post("/api/heartbeats/daily_eod_scan/pause").json()
        assert paused["paused"] is True
        resumed = client.post("/api/heartbeats/daily_eod_scan/resume").json()
        assert resumed["paused"] is False

        triggered = client.post("/api/heartbeats/daily_eod_scan/trigger").json()
        assert triggered["last_status"] == "ok"
        assert triggered["last_summary"] == {"ingested": 6}
        assert calls == ["eod"]

        assert client.post("/api/heartbeats/unknown_job/trigger").status_code == 404


def test_leads_dossiers_charts_staged_orders_audit_and_ledger_endpoints(tmp_path: Path) -> None:
    kwargs = _setup_state_kwargs(tmp_path)
    ws: Path = kwargs["workspace_dir"]
    _seed_lead(ws, "2026-12-22_EQNR", "EQNR")
    _seed_lead(ws, "2026-12-22_KOG", "KOG")

    # Seed staged order, chart, and audit log
    run_dir = ws / "runs" / "2026-12-22"
    (run_dir / "charts").mkdir(parents=True, exist_ok=True)
    (run_dir / "charts" / "EQNR.png").write_bytes(PNG_MAGIC + b"fake-png-bytes")
    (run_dir / "04_staged_orders.json").write_text(
        json.dumps({"run_id": "2026-12-22", "intents": [{"ticker": "EQNR", "status": "SUBMITTED"}]}),
        encoding="utf-8",
    )
    kwargs["audit_path"].write_text(
        json.dumps({"decision": "FORWARD_ORDER", "tool": "place_order"}) + "\n",
        encoding="utf-8",
    )

    state = _build_default_state(**kwargs)
    state.ledger.record_event(
        entry_id="d-1",
        run_id="2026-12-22",
        execution_mode="direct_llm",
        strategy_id="direct_llm_prompt",
        ticker="TSLA",
        side="BUY",
        status="OPEN",
        quantity=1,
        entry_price=3800.0,
        planned_stop=3500.0,
    )
    app = create_app(state=state, enable_scheduler=False, mount_ui=False)

    with TestClient(app) as client:
        inbox = client.get("/api/leads/inbox").json()
        assert [x["lead_id"] for x in inbox] == ["2026-12-22_EQNR", "2026-12-22_KOG"]

        # Promote EQNR, dismiss KOG (logs VETOED in ledger)
        assert client.post("/api/leads/2026-12-22_EQNR/action", json={"action": "promote"}).json()["status"] == "APPROVED"
        assert client.post("/api/leads/2026-12-22_KOG/action", json={"action": "dismiss"}).json()["status"] == "REJECTED"
        assert client.get("/api/leads/inbox").json() == []
        assert client.post("/api/leads/missing/action", json={"action": "promote"}).status_code == 404

        # Dossier PUT/GET + traversal guard
        assert client.put("/api/stocks/EQNR/dossier", json={"markdown": "# EQNR\nUpdated"}).status_code == 200
        assert client.get("/api/stocks/EQNR/dossier").json()["markdown"] == "# EQNR\nUpdated"
        assert client.get("/api/stocks").json() == ["EQNR"]
        assert client.get("/api/stocks/..%2Fsecret/dossier").status_code in {400, 404}
        assert client.get("/api/stocks/..secret/dossier").status_code == 400
        assert client.get("/api/stocks/BAD$TICKER/dossier").status_code == 400

        # Staged orders, chart, audit tail
        assert client.get("/api/orders/staged").json()["intents"][0]["ticker"] == "EQNR"
        chart_resp = client.get("/api/charts/2026-12-22/EQNR")
        assert chart_resp.status_code == 200
        assert chart_resp.headers["content-type"] == "image/png"
        assert chart_resp.content.startswith(PNG_MAGIC)
        assert client.get("/api/audit/tail").json()[0]["decision"] == "FORWARD_ORDER"

        # Ledger comparison across execution modes
        comp = client.get("/api/ledger/comparison").json()
        assert comp["guarded_approval"]["vetoed_count"] == 1
        assert comp["direct_llm"]["open_positions"] == 1
        assert comp["ALL"]["total_rows"] == 2
        assert len(client.get("/api/ledger/rows?execution_mode=direct_llm").json()) == 1


def test_websocket_streaming_and_direct_trader_guard(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str]] = []

    async def fake_stream(
        agent: str, prompt: str, provider: str, model: str, ticker: str | None
    ) -> AsyncIterator[str]:
        calls.append((agent, provider, model))
        yield "Hello "
        yield "NordClaw"

    # 1. In guarded_approval, market_scout streams and direct_trader is blocked
    app_guarded = create_app(
        enable_scheduler=False,
        mount_ui=False,
        chat_handler=fake_stream,
        **_setup_state_kwargs(tmp_path / "g", mode="guarded_approval"),
    )
    with TestClient(app_guarded) as client, client.websocket_connect("/ws/console") as ws:
        ws.send_json({"agent": "market_scout", "prompt": "check EQNR", "ticker": "EQNR"})
        frames = [ws.receive_json() for _ in range(5)]
        assert [f["type"] for f in frames] == ["status", "trace", "delta", "delta", "final"]
        assert frames[0]["provider"] == "alpha"
        assert frames[0]["model"] == "alpha-nano"
        assert frames[4]["content"] == "Hello NordClaw"

        ws.send_json({"agent": "direct_trader", "prompt": "buy TSLA"})
        err = ws.receive_json()
        assert err["type"] == "error"
        assert "confirm_opt_in" in err["detail"]
    assert calls == [("market_scout", "alpha", "alpha-nano")]

    # 2. In confirmed direct_llm, direct_trader streams with mode badge metadata
    app_direct = create_app(
        enable_scheduler=False,
        mount_ui=False,
        chat_handler=fake_stream,
        **_setup_state_kwargs(tmp_path / "d", mode="direct_llm", confirm_direct=True),
    )
    with TestClient(app_direct) as client, client.websocket_connect("/ws/console") as ws:
        ws.send_json({"agent": "direct_trader", "prompt": "buy TSLA"})
        frames = [ws.receive_json() for _ in range(5)]
        assert frames[0]["execution_mode"] == "direct_llm"
        assert frames[0]["direct_llm_confirmed"] is True
        assert frames[4]["content"] == "Hello NordClaw"


def test_mode_badge_spec_and_nicegui_ui_mount() -> None:
    direct_on = mode_badge_spec("direct_llm", True)
    assert "DIRECT LLM" in direct_on["label"]
    assert direct_on["color"] == "negative"
    assert "UNGUARDED" in direct_on["warning"]

    direct_locked = mode_badge_spec("direct_llm", False)
    assert "LOCKED" in direct_locked["label"]
    assert direct_locked["warning"]

    assert mode_badge_spec("guarded_approval", False)["label"] == "GUARDED APPROVAL"
    assert mode_badge_spec("shadow", False)["label"] == "SHADOW (READ-ONLY)"

    # Verify the mounted NiceGUI Control UI on module-level app serves HTTP 200
    from src.gateway.app import app as mounted_app

    with TestClient(mounted_app) as client:
        resp = client.get("/ui/")
        assert resp.status_code == 200
        assert "NordClaw" in resp.text
        redir = client.get("/", follow_redirects=False)
        assert redir.status_code in (302, 307)
        assert redir.headers["location"] == "/ui/"
