"""Pure OpenAI-API-compatible LLM router backed by config/providers.yaml.

Guarantees Kaupklo never depends on vendor-specific SDKs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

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
        self._raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))

    def list_providers(self) -> list[str]:
        return sorted(self._raw.get("providers", {}).keys())

    def default_selection(self, agent_role: str) -> ModelSelection:
        agent_cfg = self._raw["agent_models"][agent_role]
        provider_name = agent_cfg["provider"]
        provider_cfg = self._raw["providers"][provider_name]
        return ModelSelection(
            provider_name=provider_name,
            model_name=agent_cfg["model"],
            base_url=provider_cfg["base_url"],
            temperature=float(agent_cfg.get("temperature", 0.1)),
        )

    def build_model(
        self,
        agent_role: str,
        provider_override: str | None = None,
        model_override: str | None = None,
    ) -> OpenAIChatModel:
        selection = self.default_selection(agent_role)
        provider_name = provider_override or selection.provider_name
        model_name = model_override or selection.model_name
        provider_cfg = self._raw["providers"][provider_name]

        api_key_env = provider_cfg["api_key_env"]
        api_key = os.environ.get(api_key_env, "")
        if not api_key:
            raise RuntimeError(
                f"Missing API key environment variable '{api_key_env}' for provider '{provider_name}'."
            )

        provider = OpenAICompatibleProvider(
            provider_name,
            base_url=provider_cfg["base_url"],
            api_key=api_key,
        )
        return OpenAIChatModel(model_name, provider=provider)
