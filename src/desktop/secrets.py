"""OS Keyring secret storage and strict per-process env isolation for desktop sidecars."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Protocol

from src.desktop.paths import DesktopPaths

logger = logging.getLogger(__name__)

GATEWAY_SECRET_KEYS = frozenset(
    {
        "MISTRAL_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "OLLAMA_DUMMY_KEY",
        "LITELLM_API_KEY",
        "FINNHUB_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "MARKETAUX_API_KEY",
        "SEC_EDGAR_USER_AGENT",
    }
)
GUARD_SECRET_KEYS = frozenset({"NORDNET_MCP_TOKEN"})
GUARD_ONLY_ENV_KEYS = frozenset({"NORDNET_MCP_TOKEN", "NORDNET_MCP_URL"})


class SecretStore(Protocol):
    def get_secret(self, key: str) -> str | None: ...

    def set_secret(self, key: str, value: str) -> None: ...

    def delete_secret(self, key: str) -> None: ...

    def has_secret(self, key: str) -> bool: ...


class OSKeyringSecretStore:
    """Stores secrets in macOS Keychain, Windows Credential Manager, or Linux Secret Service."""

    def __init__(self, service_name: str = "nordclaw") -> None:
        self.service_name = service_name

    def get_secret(self, key: str) -> str | None:
        import keyring
        from keyring.errors import KeyringError

        try:
            value = keyring.get_password(self.service_name, key)
            return value if value else None
        except KeyringError as exc:
            logger.warning("OS keyring unavailable while reading %s: %s", key, exc)
            return None

    def set_secret(self, key: str, value: str) -> None:
        import keyring

        keyring.set_password(self.service_name, key, value)

    def delete_secret(self, key: str) -> None:
        import keyring
        from keyring.errors import KeyringError, PasswordDeleteError

        try:
            keyring.delete_password(self.service_name, key)
        except (PasswordDeleteError, KeyringError):
            return

    def has_secret(self, key: str) -> bool:
        return bool(self.get_secret(key))


class InMemorySecretStore:
    """In-memory SecretStore implementation for deterministic offline tests."""

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        self._data: dict[str, str] = dict(initial or {})

    def get_secret(self, key: str) -> str | None:
        val = self._data.get(key)
        return val if val else None

    def set_secret(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete_secret(self, key: str) -> None:
        self._data.pop(key, None)

    def has_secret(self, key: str) -> bool:
        return bool(self.get_secret(key))


def build_guard_env(
    paths: DesktopPaths,
    secrets: SecretStore,
    *,
    upstream_url: str,
    proxy_port: int,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build isolated env for nordnet-guard: holds broker token, NO LLM API keys."""
    env = dict(base_env if base_env is not None else os.environ)
    for key in GATEWAY_SECRET_KEYS:
        env.pop(key, None)

    env.update(
        {
            "POLICY_PATH": str(paths.policy_path),
            "AUDIT_PATH": str(paths.audit_path),
            "NORDCLAW_SETUP_MARKER": str(paths.setup_marker_path),
            "NORDNET_MCP_URL": upstream_url,
            "NORDNET_MCP_TOKEN": secrets.get_secret("NORDNET_MCP_TOKEN") or "local-paper-token",
            "PROXY_TRANSPORT": "http",
            "PROXY_HOST": "127.0.0.1",
            "PROXY_PORT": str(proxy_port),
        }
    )
    return env


def build_gateway_env(
    paths: DesktopPaths,
    secrets: SecretStore,
    *,
    proxy_port: int,
    gateway_port: int,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build isolated env for nordclaw-gateway: holds LLM keys, NO broker credentials."""
    env = dict(base_env if base_env is not None else os.environ)
    for key in GUARD_ONLY_ENV_KEYS:
        env.pop(key, None)

    for key in GATEWAY_SECRET_KEYS:
        val = secrets.get_secret(key)
        if val:
            env[key] = val

    env.update(
        {
            "PROVIDERS_PATH": str(paths.providers_path),
            "POLICY_SUMMARY_PATH": str(paths.policy_path),
            "WORKSPACE_DIR": str(paths.workspace_dir),
            "LEDGER_DB_PATH": str(paths.ledger_db_path),
            "KILL_SWITCH_PATH": str(paths.kill_switch_path),
            "AUDIT_READONLY_PATH": str(paths.audit_path),
            "PROXY_MCP_URL": f"http://127.0.0.1:{proxy_port}/mcp",
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_PORT": str(gateway_port),
            "NORDCLAW_SETUP_MARKER": str(paths.setup_marker_path),
            "NOTIFIER_BACKEND": "noop",
        }
    )
    return env
