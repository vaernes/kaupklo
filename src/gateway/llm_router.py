"""Pure OpenAI-API-compatible LLM router backed by config/providers.yaml.

Guarantees Kaupklo never depends on vendor-specific SDKs.
Supports live hot-swapping whenever config/providers.yaml changes on disk.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider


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
