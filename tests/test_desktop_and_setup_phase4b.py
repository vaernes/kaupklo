"""Phase 4B tests: Desktop paths, Keyring isolation, Setup Wizard, real sidecars, and packaging."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from src.desktop.launcher import DesktopSupervisor, find_free_port
from src.desktop.paths import bootstrap_desktop_home, resolve_desktop_paths
from src.desktop.secrets import InMemorySecretStore, build_gateway_env, build_guard_env
from src.gateway.app import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_desktop_bootstrap_defaults_shadow_and_preserves_user_data(tmp_path: Path) -> None:
    paths = resolve_desktop_paths(tmp_path / "nordclaw-home")
    bootstrap_desktop_home(paths, template_root=REPO_ROOT)

    assert paths.providers_path.exists()
    assert paths.policy_path.exists()
    assert (paths.workspace_dir / "CONTEXT.md").exists()

    policy = yaml.safe_load(paths.policy_path.read_text(encoding="utf-8"))
    assert policy["execution_mode"] == "shadow"
    assert policy["direct_llm"]["confirm_opt_in"] is False
    assert policy["kill_switch_file"] == str(paths.kill_switch_path)

    # Simulate user customization and re-bootstrap -> existing config & dossier preserved
    policy["execution_mode"] = "guarded_approval"
    paths.policy_path.write_text(yaml.safe_dump(policy, sort_keys=False), encoding="utf-8")
    custom_dossier = paths.workspace_dir / "reference" / "stocks" / "EQNR.md"
    custom_dossier.write_text("# EQNR custom note\n", encoding="utf-8")

    bootstrap_desktop_home(paths, template_root=REPO_ROOT)
    reloaded = yaml.safe_load(paths.policy_path.read_text(encoding="utf-8"))
    assert reloaded["execution_mode"] == "guarded_approval"
    assert custom_dossier.read_text(encoding="utf-8") == "# EQNR custom note\n"


def test_sidecar_env_credential_isolation(tmp_path: Path) -> None:
    paths = resolve_desktop_paths(tmp_path / "home")
    secrets = InMemorySecretStore(
        {
            "MISTRAL_API_KEY": "llm-secret-mistral",
            "OPENAI_API_KEY": "llm-secret-openai",
            "NORDNET_MCP_TOKEN": "broker-secret-token",
        }
    )
    polluted_parent = {
        "PATH": os.environ.get("PATH", ""),
        "MISTRAL_API_KEY": "parent-mistral",
        "NORDNET_MCP_TOKEN": "parent-broker-token",
        "NORDNET_MCP_URL": "https://parent-broker.example/mcp",
    }

    guard_env = build_guard_env(
        paths,
        secrets,
        upstream_url="http://127.0.0.1:8002/mcp",
        proxy_port=8001,
        base_env=polluted_parent,
    )
    assert guard_env["NORDNET_MCP_TOKEN"] == "broker-secret-token"
    assert guard_env["NORDNET_MCP_URL"] == "http://127.0.0.1:8002/mcp"
    assert guard_env["PROXY_HOST"] == "127.0.0.1"
    assert "MISTRAL_API_KEY" not in guard_env
    assert "OPENAI_API_KEY" not in guard_env

    gw_env = build_gateway_env(
        paths,
        secrets,
        proxy_port=8001,
        gateway_port=8000,
        base_env=polluted_parent,
    )
    assert gw_env["MISTRAL_API_KEY"] == "llm-secret-mistral"
    assert gw_env["OPENAI_API_KEY"] == "llm-secret-openai"
    assert gw_env["GATEWAY_HOST"] == "127.0.0.1"
    assert "NORDNET_MCP_TOKEN" not in gw_env
    assert "NORDNET_MCP_URL" not in gw_env


def test_setup_wizard_api_stores_secrets_only_in_secret_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("NORDNET_MCP_TOKEN", raising=False)

    paths = bootstrap_desktop_home(resolve_desktop_paths(tmp_path / "home"), template_root=REPO_ROOT)
    store = InMemorySecretStore()
    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=paths.providers_path,
        policy_path=paths.policy_path,
        workspace_dir=paths.workspace_dir,
        ledger_db_path=paths.ledger_db_path,
        kill_switch_path=paths.kill_switch_path,
        audit_path=paths.audit_path,
        setup_marker_path=paths.setup_marker_path,
        secret_store=store,
    )

    with TestClient(app) as client:
        assert client.get("/api/setup/status").json()["setup_completed"] is False

        # Beginner Setup Wizard rejects direct_llm
        bad = client.post(
            "/api/setup/complete",
            json={
                "provider": "mistral_cloud",
                "model": "mistral-5-flash-preview",
                "execution_mode": "direct_llm",
            },
        )
        assert bad.status_code == 422

        resp = client.post(
            "/api/setup/complete",
            json={
                "provider": "mistral_cloud",
                "model": "mistral-5-flash-preview",
                "api_key": "LLM_WIZARD_SECRET_XYZ",
                "execution_mode": "guarded_approval",
                "max_order_nok": 4000,
                "max_orders_per_day": 2,
                "allowed_tickers": ["EQNR.OL", "KOG"],
                "broker_mode": "nordnet_mcp",
                "nordnet_mcp_url": "https://nordnet.example/mcp",
                "nordnet_mcp_token": "BROKER_WIZARD_SECRET_999",
            },
        )
        assert resp.status_code == 200
        assert "LLM_WIZARD_SECRET_XYZ" not in resp.text
        assert "BROKER_WIZARD_SECRET_999" not in resp.text
        assert client.get("/api/setup/status").json()["setup_completed"] is True

    # Secrets exist ONLY in SecretStore; never written to any file, never NORDNET_MCP_TOKEN in gateway env
    assert store.get_secret("MISTRAL_API_KEY") == "LLM_WIZARD_SECRET_XYZ"
    assert store.get_secret("NORDNET_MCP_TOKEN") == "BROKER_WIZARD_SECRET_999"
    assert "NORDNET_MCP_TOKEN" not in os.environ

    for disk_file in (paths.providers_path, paths.policy_path, paths.setup_marker_path):
        text = disk_file.read_text(encoding="utf-8")
        assert "LLM_WIZARD_SECRET_XYZ" not in text
        assert "BROKER_WIZARD_SECRET_999" not in text

    saved_pol = yaml.safe_load(paths.policy_path.read_text(encoding="utf-8"))
    assert saved_pol["execution_mode"] == "guarded_approval"
    assert saved_pol["max_order_nok"] == 4000
    assert saved_pol["allowed_tickers"] == ["EQNR", "KOG"]
    assert saved_pol["direct_llm"]["confirm_opt_in"] is False

    # Verify /ui/setup serves HTTP 200 on the mounted NiceGUI app
    from src.gateway.app import app as mounted_app

    with TestClient(mounted_app) as client:
        wizard_resp = client.get("/ui/setup")
        assert wizard_resp.status_code == 200
        assert "Setup Wizard" in wizard_resp.text


def test_desktop_supervisor_launches_and_stops_isolated_sidecars(tmp_path: Path) -> None:
    paths = bootstrap_desktop_home(resolve_desktop_paths(tmp_path / "home"), template_root=REPO_ROOT)
    store = InMemorySecretStore()

    paper_port = find_free_port(0)
    guard_port = find_free_port(0)
    gateway_port = find_free_port(0)

    supervisor = DesktopSupervisor(
        paths=paths,
        secrets=store,
        use_paper_broker=True,
        paper_port=paper_port,
        guard_port=guard_port,
        gateway_port=gateway_port,
        open_browser=False,
    )
    spawned = []
    try:
        supervisor.start()
        spawned = [proc for _name, proc in supervisor.processes]
        assert len(spawned) == 3
        health = supervisor.wait_until_ready(timeout_sec=45.0)
        assert health["status"] == "ok"
        assert health["execution_mode"] == "shadow"
        assert supervisor.url == f"http://127.0.0.1:{gateway_port}/ui/setup"
    finally:
        supervisor.stop()

    assert all(proc.poll() is not None for proc in spawned)


def test_packaging_artifacts_and_ci_workflow_valid() -> None:
    spec_path = REPO_ROOT / "packaging" / "nordclaw.spec"
    build_script = REPO_ROOT / "packaging" / "build_desktop.py"
    workflow_path = REPO_ROOT / ".github" / "workflows" / "build-desktop.yml"

    assert spec_path.exists()
    assert build_script.exists()
    assert workflow_path.exists()

    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    matrix = workflow["jobs"]["build"]["strategy"]["matrix"]["include"]
    oses = {entry["os"] for entry in matrix}
    assert oses == {"ubuntu-latest", "windows-latest", "macos-latest"}
