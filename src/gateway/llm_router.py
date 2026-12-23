"""Pure OpenAI-API-compatible LLM router backed by config/providers.yaml.

Guarantees NordClaw never depends on vendor-specific SDKs.
Supports live hot-swapping whenever config/providers.yaml changes on disk.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "mistral_cloud": "mistral-small-latest",
    "local_ollama": "llama3.2",
    "gemini_compat": "gemini-2.5-flash",
    "openai_direct": "gpt-4.1-mini",
    "litellm_gateway": "gpt-4.1-mini",
}


@dataclass(frozen=True)
class ModelSelection:
    provider_name: str
    model_name: str
    base_url: str
    temperature: float = 0.1


class OpenAIRouter:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self._mtime_ns: int = -1
        self._raw: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        stat = self.config_path.stat()
        self._raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        self._mtime_ns = stat.st_mtime_ns

    def _ensure_fresh(self) -> None:
        if not self.config_path.exists():
            return
        mtime_ns = self.config_path.stat().st_mtime_ns
        if mtime_ns != self._mtime_ns:
            self.reload()

    def list_providers(self) -> list[str]:
        self._ensure_fresh()
        return sorted(self._raw.get("providers", {}).keys())

    def default_model_for_provider(self, provider_name: str) -> str:
        self._ensure_fresh()
        provider_cfg = (self._raw.get("providers") or {}).get(provider_name) or {}
        configured = provider_cfg.get("default_model")
        if isinstance(configured, str) and configured.strip():
            return configured.strip()
        for agent_cfg in (self._raw.get("agent_models") or {}).values():
            if isinstance(agent_cfg, dict) and agent_cfg.get("provider") == provider_name:
                model_val = agent_cfg.get("model")
                if isinstance(model_val, str) and model_val.strip():
                    return model_val.strip()
        return DEFAULT_PROVIDER_MODELS.get(provider_name, "gpt-4.1-mini")

    async def test_provider_connection(
        self,
        provider_name: str,
        *,
        api_key_override: str | None = None,
        timeout_sec: float = 8.0,
        http_client: Any = None,
    ) -> dict[str, Any]:
        """Probe an OpenAI-compatible provider's /models endpoint without vendor SDKs."""
        self._ensure_fresh()
        providers_map = self._raw.get("providers") or {}
        if provider_name not in providers_map:
            return {
                "ok": False,
                "provider": provider_name,
                "status_code": None,
                "detail": f"Unknown provider: {provider_name}",
                "models_sample": [],
            }

        provider_cfg = providers_map[provider_name]
        base_url = str(provider_cfg["base_url"]).rstrip("/")
        api_key_env = str(provider_cfg.get("api_key_env", ""))
        api_key = (
            api_key_override.strip()
            if api_key_override and api_key_override.strip()
            else os.environ.get(api_key_env, "")
        )
        if not api_key and provider_name != "local_ollama":
            return {
                "ok": False,
                "provider": provider_name,
                "status_code": None,
                "detail": f"Missing API key ({api_key_env})",
                "models_sample": [],
            }

        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=timeout_sec)
        try:
            resp = await client.get(f"{base_url}/models", headers=headers)
            if 200 <= resp.status_code < 300:
                sample: list[str] = []
                try:
                    data = resp.json().get("data") or []
                    if isinstance(data, list):
                        sample = [
                            str(item.get("id"))
                            for item in data[:8]
                            if isinstance(item, dict) and item.get("id")
                        ]
                except Exception as exc:  # noqa: BLE001 - still report HTTP 2xx success
                    sample = [f"(unparsed:{type(exc).__name__})"]
                return {
                    "ok": True,
                    "provider": provider_name,
                    "status_code": resp.status_code,
                    "detail": f"Connected ({len(sample)} sample models returned)",
                    "models_sample": sample,
                }
            return {
                "ok": False,
                "provider": provider_name,
                "status_code": resp.status_code,
                "detail": f"HTTP {resp.status_code} from {base_url}/models",
                "models_sample": [],
            }
        except Exception as exc:  # noqa: BLE001 - return user-facing diagnostic string
            return {
                "ok": False,
                "provider": provider_name,
                "status_code": None,
                "detail": f"{type(exc).__name__}: {exc}",
                "models_sample": [],
            }
        finally:
            if owns_client:
                await client.aclose()

    def default_selection(self, agent_role: str) -> ModelSelection:
        self._ensure_fresh()
        agent_cfg = self._raw["agent_models"][agent_role]
        provider_name = agent_cfg["provider"]
        provider_cfg = self._raw["providers"][provider_name]
        return ModelSelection(
            provider_name=provider_name,
            model_name=agent_cfg["model"],
            base_url=provider_cfg["base_url"],
            temperature=float(agent_cfg.get("temperature", 0.1)),
        )

    def resolve_selection(
        self,
        agent_role: str,
        provider_override: str | None = None,
        model_override: str | None = None,
    ) -> ModelSelection:
        self._ensure_fresh()
        base = self.default_selection(agent_role)
        provider_name = provider_override or base.provider_name
        model_name = model_override or base.model_name
        provider_cfg = self._raw["providers"][provider_name]
        return ModelSelection(
            provider_name=provider_name,
            model_name=model_name,
            base_url=provider_cfg["base_url"],
            temperature=base.temperature,
        )

    def build_model(
        self,
        agent_role: str,
        provider_override: str | None = None,
        model_override: str | None = None,
        *,
        http_client: Any = None,
    ) -> OpenAIChatModel:
        selection = self.resolve_selection(agent_role, provider_override, model_override)
        provider_cfg = self._raw["providers"][selection.provider_name]

        api_key_env = provider_cfg["api_key_env"]
        api_key = os.environ.get(api_key_env, "")
        if not api_key:
            raise RuntimeError(
                f"Missing API key environment variable '{api_key_env}' "
                f"for provider '{selection.provider_name}'."
            )

        provider = OpenAICompatibleProvider(
            selection.provider_name,
            base_url=selection.base_url,
            api_key=api_key,
            http_client=http_client,
        )
        return OpenAIChatModel(selection.model_name, provider=provider)
