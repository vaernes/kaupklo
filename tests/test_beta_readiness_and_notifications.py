"""Offline tests for Phase 5 (readiness, Nordnet schema aliases, pipeline) and Phase 6 (notifiers, CI, badges)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.providers.proxy import ProxyClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from src.gateway.app import _build_default_state, create_app
from src.gateway.notifications import (
    AlertEvent,
    NoOpNotifier,
    NtfyNotifier,
    Signl4Notifier,
    TelegramNotifier,
    build_notifier,
    parse_signl4_ack_webhook,
)
from src.gateway.pipeline import run_eod_scan_job, run_open_pricing_job
from src.proxy.mock_broker_mcp import build_mock_broker_mcp
from src.proxy.nordnet_guard import create_guarded_proxy
from src.quant.ledger import HonestOutcomeLedger
from src.quant.readiness import evaluate_shadow_readiness

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_WORKSPACE = REPO_ROOT / "workspace"


def _make_ohlcv(bars: int = 260, start_price: float = 150.0, daily_step: float = 0.4) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-22", periods=bars)
    closes = np.array([max(1.0, start_price + i * daily_step) for i in range(bars)], dtype=float)
    return pd.DataFrame(
        {
            "Open": closes - 0.1,
            "High": closes + 1.0,
            "Low": np.maximum(0.5, closes - 1.0),
            "Close": closes,
            "Volume": np.full(bars, 100_000.0, dtype=float),
        },
        index=pd.DatetimeIndex(dates, name="Date"),
    )


def test_shadow_readiness_20_day_gate_and_api(tmp_path: Path) -> None:
    ledger = HonestOutcomeLedger(tmp_path / "ledger.sqlite")
    for day in range(1, 20):
        ledger.record_event(
            entry_id=f"s-{day}",
            run_id=f"2026-11-{day:02d}",
            execution_mode="shadow",
            strategy_id="trend_momentum_v1",
            ticker="EQNR",
            side="BUY",
            status="SHADOW",
        )
    early = evaluate_shadow_readiness(ledger, min_trading_days=20)
    assert early.distinct_trading_days == 19
    assert early.ready_for_live is False
    assert early.blocking_reasons == ["insufficient_shadow_days:19/20"]

    ledger.record_event(
        entry_id="s-20",
        run_id="2026-11-20",
        execution_mode="shadow",
        strategy_id="trend_momentum_v1",
        ticker="KOG",
        side="BUY",
        status="SHADOW",
    )
    ready = evaluate_shadow_readiness(ledger, min_trading_days=20)
    assert ready.distinct_trading_days == 20
    assert ready.ready_for_live is True
    assert ready.blocking_reasons == []

    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=REPO_ROOT / "config" / "policy.yaml",
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )
    with TestClient(app) as client:
        api_ready = client.get("/api/readiness?min_days=20").json()
        assert api_ready["ready_for_live"] is True
        assert api_ready["distinct_trading_days"] == 20


async def test_nordnet_beta_broker_schema_aliases_through_proxy(tmp_path: Path) -> None:
    alt_broker = FastMCP("nordnet-beta-mock")
    orders: list[dict] = []

    @alt_broker.tool
    def nordnet_get_quote(symbol: str) -> dict:
        return {"symbol": symbol.upper(), "last_price": 250.0}

    @alt_broker.tool
    def nordnet_place_order(
        symbol: str,
        type: str,
        volume: int,
        limit_price: float,
        client_order_id: str,
    ) -> dict:
        rec = {
            "symbol": symbol,
            "type": type,
            "volume": volume,
            "limit_price": limit_price,
            "client_order_id": client_order_id,
        }
        orders.append(rec)
        return {"status": "ACCEPTED", **rec}

    policy = {
        "execution_mode": "guarded_approval",
        "kill_switch_file": str(tmp_path / "KILL_SWITCH"),
        "max_order_nok": 5000,
        "max_orders_per_day": 5,
        "max_price_deviation_pct": 2.0,
        "allowed_order_types": ["LIMIT"],
        "allowed_tickers": ["EQNR"],
        "read_only_tools": ["nordnet_get_quote"],
        "order_tools": ["nordnet_place_order"],
        "broker_schema": {
            "quote_tool": "nordnet_get_quote",
            "quote_ticker_arg": "symbol",
            "order_field_aliases": {
                "ticker": ["symbol"],
                "order_type": ["type"],
                "quantity": ["volume"],
                "price": ["limit_price"],
                "idempotency_key": ["client_order_id"],
            },
        },
    }
    proxy = create_guarded_proxy(
        policy,
        ProxyClient(alt_broker, forward_incoming_headers=False),
        audit_path=tmp_path / "audit.jsonl",
    )
    async with Client(proxy) as client:
        # Outside ±2% price band blocked via aliased quote tool & args
        with pytest.raises(ToolError, match="price_band_exceeded"):
            await client.call_tool(
                "nordnet_place_order",
                {
                    "symbol": "EQNR",
                    "type": "LIMIT",
                    "volume": 2,
                    "limit_price": 265.0,
                    "client_order_id": "nn-1",
                },
            )
        # Valid aliased order succeeds
        res = await client.call_tool(
            "nordnet_place_order",
            {
                "symbol": "EQNR",
                "type": "LIMIT",
                "volume": 2,
                "limit_price": 252.0,
                "client_order_id": "nn-1",
            },
        )
        assert res.data["status"] == "ACCEPTED"
        assert len(orders) == 1
        # Replay with same client_order_id is blocked
        with pytest.raises(ToolError, match="duplicate_idempotency_key:nn-1"):
            await client.call_tool(
                "nordnet_place_order",
                {
                    "symbol": "EQNR",
                    "type": "LIMIT",
                    "volume": 2,
                    "limit_price": 252.0,
                    "client_order_id": "nn-1",
                },
            )
    assert len(orders) == 1


async def test_end_to_end_daily_pipeline_eod_to_open_pricing(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "execution_mode": "guarded_approval",
                "kill_switch_file": str(tmp_path / "KILL_SWITCH"),
                "max_order_nok": 5000,
                "max_orders_per_day": 3,
                "max_price_deviation_pct": 2.0,
                "allowed_order_types": ["LIMIT"],
                "allowed_tickers": ["EQNR", "DNB"],
                "direct_llm": {"confirm_opt_in": False},
                "read_only_tools": ["get_positions", "get_account_balance", "get_quote"],
                "order_tools": ["place_order"],
                "cost_model": {"fee_class": "mini", "slippage_bps_per_side": 5.0},
            }
        ),
        encoding="utf-8",
    )
    state = _build_default_state(
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=policy_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )

    eqnr_df = _make_ohlcv(bars=260, start_price=150.0, daily_step=0.4)
    dnb_df = _make_ohlcv(bars=260, start_price=300.0, daily_step=-0.5)
    eqnr_close = float(eqnr_df["Close"].iloc[-1])

    def _confirm_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args={
                        "run_id": "2026-12-22",
                        "ticker": "EQNR",
                        "decision": "CONFIRM",
                        "red_flags": [],
                        "catalyst_summary": "No red flags",
                        "confidence": 0.90,
                        "cited_timestamps": [],
                    },
                )
            ]
        )

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": {"messages": []}}))
    ) as http_client:
        eod_res = await run_eod_scan_job(
            state,
            run_id="2026-12-22",
            ohlcv_fetcher=lambda t, _d: eqnr_df if t == "EQNR" else dnb_df,
            http_client=http_client,
            scout_model=FunctionModel(_confirm_model),
            rate_limit_sec=0.0,
        )

    assert eod_res["ranked_buys"] == 1
    assert eod_res["confirmed_leads"] == 1
    assert eod_res["excluded"] == 1

    mock_mcp, broker_state = build_mock_broker_mcp(quotes={"EQNR": eqnr_close})
    proxy = create_guarded_proxy(
        state.load_policy(),
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=state.audit_path,
    )
    async with Client(proxy) as mcp_client:
        open_res = await run_open_pricing_job(
            state,
            run_id="2026-12-22",
            mcp_client=mcp_client,
            render_charts=True,
        )

    assert open_res["intents"] == 1
    assert len(broker_state.orders) == 1
    assert broker_state.orders[0]["ticker"] == "EQNR"
    summary = state.ledger.summarize("guarded_approval")
    assert summary.open_positions == 1
    assert summary.excluded_count == 1


async def test_phase6_notification_adapters_and_read_only_ack(tmp_path: Path) -> None:
    assert await NoOpNotifier().send(AlertEvent("t", "m")) is False
    assert isinstance(build_notifier("noop"), NoOpNotifier)

    with pytest.raises(ValueError, match="Unknown notification backend"):
        build_notifier("carrier_pigeon")

    seen: list[tuple[str, dict, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.headers), request.content))
        return httpx.Response(200, json={"ok": True})

    event = AlertEvent(
        title="NordClaw Alert",
        message="EQNR order staged",
        severity="action_required",
        external_id="ord-1",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        s4_wh = Signl4Notifier(webhook_url="https://connect.signl4.com/webhook/demo", http_client=hc)
        assert await s4_wh.send(event) is True

        s4_api = Signl4Notifier(
            api_url="https://connect.signl4.com/api/v2/events/ord-1",
            api_key="s4-secret",
            alerting_scenario="multi_ack",
            http_client=hc,
        )
        assert await s4_api.send(event) is True

        ntfy = NtfyNotifier(base_url="https://ntfy.example", topic="nordclaw", token="ntfy-tok", http_client=hc)
        assert await ntfy.send(event) is True

        tg = TelegramNotifier(bot_token="123:ABC", chat_id="456", http_client=hc)
        assert await tg.send(event) is True

    assert len(seen) == 4
    assert seen[0][0] == "https://connect.signl4.com/webhook/demo"
    assert seen[1][1]["x-s4-api-key"] == "s4-secret"
    assert seen[1][1]["x-s4-alertingscenario"] == "multi_ack"
    assert seen[2][0] == "https://ntfy.example/nordclaw"
    assert seen[2][1]["priority"] == "4"
    assert seen[2][1]["authorization"] == "Bearer ntfy-tok"
    assert seen[3][0] == "https://api.telegram.org/bot123:ABC/sendMessage"
    assert json.loads(seen[3][2].decode())["chat_id"] == "456"

    # Ack parser & gateway read-only ack endpoint
    ack_payload = {
        "eventType": "EventAcknowledged",
        "event": {"id": "evt-42", "status": "acknowledged"},
        "user": {"username": "rune"},
        "timestamp": "2026-12-22T17:00:00Z",
    }
    parsed = parse_signl4_ack_webhook(ack_payload)
    assert parsed.event_id == "evt-42"
    assert parsed.acknowledged_by == "rune"

    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=REPO_ROOT / "config" / "policy.yaml",
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )
    with TestClient(app) as client:
        assert client.post("/api/notifications/test").json() == {"backend": "noop", "sent": False}
        ack_resp = client.post("/api/notifications/ack/signl4", json=ack_payload)
        assert ack_resp.status_code == 200
        assert ack_resp.json()["event_id"] == "evt-42"
        ack_file = ws / "runs" / "notification_acks.jsonl"
        assert ack_file.exists()
        assert "evt-42" in ack_file.read_text(encoding="utf-8")


def test_ci_workflow_and_readme_badges() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_path.exists()
    ci = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert "test-and-lint" in ci["jobs"]

    from src.version import read_pyproject_version

    _, cur_ver = read_pyproject_version(REPO_ROOT)
    badge_ver = cur_ver.replace("-", "--")

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for expected in (
        "vaernes/nordclaw/actions/workflows/ci.yml/badge.svg",
        "vaernes/nordclaw/actions/workflows/build-desktop.yml/badge.svg",
        badge_ver,
        "python-3.12%2B",
        "Linux%20%7C%20Windows%20%7C%20macOS",
        "OpenAI--Compatible",
        "GPL--3.0--only",
        "ruff",
    ):
        assert expected in readme, f"Missing README badge fragment: {expected}"

    # GitHub community health & license standards
    license_file = REPO_ROOT / "LICENSE"
    assert license_file.exists()
    assert "GNU GENERAL PUBLIC LICENSE" in license_file.read_text(encoding="utf-8")
    assert "Version 3, 29 June 2007" in license_file.read_text(encoding="utf-8")
    for community_doc in (
        "SECURITY.md",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "docs/NORDNET_MCP_BETA.md",
    ):
        assert (REPO_ROOT / community_doc).exists(), f"Missing {community_doc}"


def test_desktop_release_workflow_packager_and_readme_links(tmp_path: Path) -> None:
    import importlib.util
    import stat
    import tarfile
    import zipfile

    from src.version import (
        format_asset_prefix,
        format_build_id,
        pep440_to_semver,
        read_pyproject_version,
        resolve_release_metadata,
        validate_release_tag,
    )

    _, cur_ver = read_pyproject_version(REPO_ROOT)
    assert cur_ver == "1.0.0-beta.4"

    script_path = REPO_ROOT / "packaging" / "build_desktop.py"
    spec = importlib.util.spec_from_file_location("nordclaw_build_desktop", script_path)
    assert spec is not None and spec.loader is not None
    build_desktop_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_desktop_mod)
    package_bundle = build_desktop_mod.package_bundle
    write_sha256_sums = build_desktop_mod.write_sha256_sums

    # Version & git-hash ID rules
    assert pep440_to_semver("1.0.0b4") == "1.0.0-beta.4"
    assert pep440_to_semver("1.0.0rc1") == "1.0.0-rc.1"
    assert pep440_to_semver("1.2.3") == "1.2.3"
    assert format_build_id(cur_ver, "b1f5144") == f"{cur_ver}+b1f5144"
    assert format_asset_prefix(cur_ver, "b1f5144") == f"nordclaw-{cur_ver}-b1f5144"

    sample_sha = "b1f5144abcdef0123456789abcdef01234567890"
    ok_tag = validate_release_tag(f"v{cur_ver}", cur_ver, git_short_sha=sample_sha)
    assert ok_tag["is_prerelease"] is True
    ok_hash_tag = validate_release_tag(f"v{cur_ver}-b1f5144", cur_ver, git_short_sha=sample_sha)
    assert ok_hash_tag["hash_suffix"] == "b1f5144"
    assert ok_hash_tag["is_prerelease"] is True

    with pytest.raises(ValueError, match="does not match pyproject.toml"):
        validate_release_tag("v1.0.0-beta.9", cur_ver, git_short_sha=sample_sha)
    with pytest.raises(ValueError, match="does not match HEAD commit"):
        validate_release_tag(f"v{cur_ver}-deadbee", cur_ver, git_short_sha=sample_sha)
    with pytest.raises(ValueError, match="Invalid release tag"):
        validate_release_tag(cur_ver, cur_ver, git_short_sha=sample_sha)

    meta_hash = resolve_release_metadata(
        REPO_ROOT,
        publish_mode="version_with_hash",
        git_sha=sample_sha,
    )
    assert meta_hash["should_publish"] is True
    assert meta_hash["release_tag"] == f"v{cur_ver}-b1f5144"
    assert meta_hash["build_id"] == f"{cur_ver}+b1f5144"
    assert meta_hash["asset_prefix"] == f"nordclaw-{cur_ver}-b1f5144"
    assert meta_hash["is_prerelease"] is True

    meta_dry = resolve_release_metadata(REPO_ROOT, publish_mode="dry_run", git_sha=sample_sha)
    assert meta_dry["should_publish"] is False
    assert meta_dry["build_id"] == f"{cur_ver}+b1f5144"

    # Workflow structure: prepare -> build -> release
    wf_path = REPO_ROOT / ".github" / "workflows" / "build-desktop.yml"
    assert wf_path.exists()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    triggers = wf.get("on", wf.get(True, {}))
    assert "publish_mode" in triggers["workflow_dispatch"]["inputs"]
    assert "version_with_hash" in triggers["workflow_dispatch"]["inputs"]["publish_mode"]["options"]
    assert "prepare" in wf["jobs"]
    assert "build" in wf["jobs"]
    assert "release" in wf["jobs"]
    assert wf["jobs"]["build"]["needs"] == "prepare"
    assert wf["jobs"]["release"]["needs"] == ["prepare", "build"]
    assert wf["jobs"]["release"]["permissions"]["contents"] == "write"

    matrix_items = wf["jobs"]["build"]["strategy"]["matrix"]["include"]
    formats_by_platform = {item["platform"]: item["archive_format"] for item in matrix_items}
    assert formats_by_platform == {
        "linux-x64": "tar.gz",
        "windows-x64": "zip",
        "macos-arm64": "tar.gz",
    }

    wf_text = wf_path.read_text(encoding="utf-8")
    assert "python -m src.version" in wf_text
    assert "gh release create" in wf_text
    assert "gh release upload" in wf_text
    assert "SHA256SUMS.txt" in wf_text

    # README Option 1 download link must point to Releases, not Actions workflow runs
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    option1_section = readme.split("### Option 1", 1)[1].split("### Option 2", 1)[0]
    assert "https://github.com/vaernes/nordclaw/releases" in option1_section
    assert "actions/workflows/build-desktop.yml" not in option1_section
    for asset in (
        "nordclaw-<ver>-<sha>-linux-x64.tar.gz",
        "nordclaw-<ver>-<sha>-windows-x64.zip",
        "nordclaw-<ver>-<sha>-macos-arm64.tar.gz",
        "SHA256SUMS.txt",
    ):
        assert asset in option1_section

    # Exercise packager: stamps BUILD_INFO.json with git hash + builds tar.gz / zip + SHA256SUMS
    bundle_dir = tmp_path / "dist" / "nordclaw"
    (bundle_dir / "config").mkdir(parents=True)
    exe_file = bundle_dir / "nordclaw"
    exe_file.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    exe_file.chmod(0o755)
    (bundle_dir / "config" / "policy.yaml").write_text("execution_mode: shadow\n", encoding="utf-8")

    out_dir = tmp_path / "release"
    tgz = package_bundle(
        bundle_dir,
        out_dir,
        f"{meta_hash['asset_prefix']}-linux-x64",
        "tar.gz",
        git_sha=sample_sha,
        tag=meta_hash["release_tag"],
        repo_root=REPO_ROOT,
    )
    zp = package_bundle(
        bundle_dir,
        out_dir,
        f"{meta_hash['asset_prefix']}-windows-x64",
        "zip",
        git_sha=sample_sha,
        tag=meta_hash["release_tag"],
        repo_root=REPO_ROOT,
    )
    assert tgz.name == f"nordclaw-{cur_ver}-b1f5144-linux-x64.tar.gz"
    assert zp.name == f"nordclaw-{cur_ver}-b1f5144-windows-x64.zip"

    with tarfile.open(tgz, "r:gz") as tar:
        names = tar.getnames()
        assert "nordclaw/nordclaw" in names
        assert "nordclaw/BUILD_INFO.json" in names
        assert "nordclaw/config/policy.yaml" in names
        exe_info = tar.getmember("nordclaw/nordclaw")
        assert bool(exe_info.mode & stat.S_IXUSR)
        extracted_bi = tar.extractfile("nordclaw/BUILD_INFO.json")
        assert extracted_bi is not None
        bi_payload = json.loads(extracted_bi.read().decode("utf-8"))
        assert bi_payload["build_id"] == f"{cur_ver}+b1f5144"
        assert bi_payload["git_short_sha"] == "b1f5144"
        assert bi_payload["tag"] == f"v{cur_ver}-b1f5144"

    with zipfile.ZipFile(zp, "r") as zf:
        znames = zf.namelist()
        assert "nordclaw/nordclaw" in znames
        assert "nordclaw/BUILD_INFO.json" in znames
        assert "nordclaw/config/policy.yaml" in znames

    sums = write_sha256_sums([tgz, zp], out_dir / "SHA256SUMS.txt")
    sums_text = sums.read_text(encoding="utf-8")
    assert f"nordclaw-{cur_ver}-b1f5144-linux-x64.tar.gz" in sums_text
    assert f"nordclaw-{cur_ver}-b1f5144-windows-x64.zip" in sums_text

    # Runtime /api/health reports version + git_sha + build_id
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=REPO_ROOT / "config" / "policy.yaml",
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["version"] == cur_ver
        assert len(h["git_sha"]) == 7
        assert h["build_id"] == f"{cur_ver}+{h['git_sha']}"

