"""Notification adapters (Phase 6: read/ack-oriented, NoOpNotifier by default).

Strictly read/ack-oriented: outbound mobile acks are logged for visibility and
NEVER execute or approve broker orders directly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import httpx

Severity = Literal["info", "action_required", "warning", "critical"]

SIGNL4_STATUS_MAP: dict[Severity, str] = {
    "info": "info",
    "action_required": "warning",
    "warning": "warning",
    "critical": "critical",
}

NTFY_PRIORITY_MAP: dict[Severity, str] = {
    "info": "3",
    "action_required": "4",
    "warning": "4",
    "critical": "5",
}


@dataclass(frozen=True)
class AlertEvent:
    title: str
    message: str
    severity: Severity = "info"
    external_id: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AckNotification:
    provider: str
    event_id: str
    status: str
    acknowledged_by: str | None
    timestamp: str
    raw_payload: dict[str, Any] = field(default_factory=dict)


class Notifier(Protocol):
    async def send(self, event: AlertEvent) -> bool:
        ...


class NoOpNotifier:
    """Default disabled notifier when mobile push / SIGNL4 integration is not enabled."""

    async def send(self, event: AlertEvent) -> bool:
        return False


def parse_signl4_ack_webhook(payload: dict[str, Any]) -> AckNotification:
    """Parse an outbound SIGNL4 ack/status webhook into a read-only AckNotification."""
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    event_id = str(event.get("id") or event.get("eventId") or event.get("externalId") or "unknown")
    status = str(event.get("status") or payload.get("eventType") or "acknowledged")
    ack_by = user.get("username") or user.get("email") or payload.get("acknowledgedBy")
    ts = str(payload.get("timestamp") or datetime.now(UTC).isoformat())
    return AckNotification(
        provider="signl4",
        event_id=event_id,
        status=status,
        acknowledged_by=str(ack_by) if ack_by else None,
        timestamp=ts,
        raw_payload=dict(payload),
    )


class Signl4Notifier:
    """SIGNL4 inbound webhook or REST API v2 adapter (X-S4-Api-Key)."""

    def __init__(
        self,
        *,
        webhook_url: str | None = None,
        api_url: str | None = None,
        api_key: str | None = None,
        alerting_scenario: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 10.0,
    ) -> None:
        if not webhook_url and not (api_url and api_key):
            raise ValueError(
                "Signl4Notifier requires either webhook_url or both api_url and api_key."
            )
        self.webhook_url = webhook_url
        self.api_url = api_url
        self.api_key = api_key
        self.alerting_scenario = alerting_scenario
        self._http_client = http_client
        self.timeout_sec = timeout_sec

    async def send(self, event: AlertEvent) -> bool:
        body: dict[str, Any] = {
            "Title": event.title,
            "Message": event.message,
            "Severity": SIGNL4_STATUS_MAP.get(event.severity, "info"),
            **event.metadata,
        }
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if event.external_id:
            body["X-S4-ExternalID"] = event.external_id
        if self.alerting_scenario:
            headers["X-S4-AlertingScenario"] = self.alerting_scenario

        if self.api_url and self.api_key:
            target = self.api_url
            headers["X-S4-Api-Key"] = self.api_key
        else:
            assert self.webhook_url is not None
            target = self.webhook_url

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self.timeout_sec)
        try:
            resp = await client.post(target, json=body, headers=headers)
            return 200 <= resp.status_code < 300
        finally:
            if owns_client:
                await client.aclose()


class NtfyNotifier:
    """Lightweight ntfy push notification adapter."""

    def __init__(
        self,
        *,
        base_url: str,
        topic: str,
        token: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 10.0,
    ) -> None:
        if not base_url or not topic:
            raise ValueError("NtfyNotifier requires base_url and topic.")
        self.base_url = base_url.rstrip("/")
        self.topic = topic.strip("/")
        self.token = token
        self._http_client = http_client
        self.timeout_sec = timeout_sec

    async def send(self, event: AlertEvent) -> bool:
        headers: dict[str, str] = {
            "Title": event.title,
            "Priority": NTFY_PRIORITY_MAP.get(event.severity, "3"),
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        url = f"{self.base_url}/{self.topic}"
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self.timeout_sec)
        try:
            resp = await client.post(url, content=event.message.encode(), headers=headers)
            return 200 <= resp.status_code < 300
        finally:
            if owns_client:
                await client.aclose()


class TelegramNotifier:
    """Telegram Bot API push notification adapter."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 10.0,
    ) -> None:
        if not bot_token or not chat_id:
            raise ValueError("TelegramNotifier requires bot_token and chat_id.")
        self.bot_token = bot_token
        self.chat_id = chat_id
        self._http_client = http_client
        self.timeout_sec = timeout_sec

    async def send(self, event: AlertEvent) -> bool:
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": f"[{event.severity.upper()}] {event.title}\n\n{event.message}",
        }
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self.timeout_sec)
        try:
            resp = await client.post(url, json=payload)
            return 200 <= resp.status_code < 300
        finally:
            if owns_client:
                await client.aclose()


def build_notifier(
    backend: str = "noop",
    *,
    http_client: httpx.AsyncClient | None = None,
) -> Notifier:
    normalized = backend.strip().lower()
    if normalized in {"", "noop", "disabled"}:
        return NoOpNotifier()
    if normalized == "signl4":
        return Signl4Notifier(
            webhook_url=os.environ.get("SIGNL4_WEBHOOK_URL") or None,
            api_url=os.environ.get("SIGNL4_API_URL") or None,
            api_key=os.environ.get("SIGNL4_API_KEY") or None,
            alerting_scenario=os.environ.get("SIGNL4_ALERTING_SCENARIO") or None,
            http_client=http_client,
        )
    if normalized == "ntfy":
        return NtfyNotifier(
            base_url=os.environ.get("NTFY_BASE_URL", "https://ntfy.sh"),
            topic=os.environ.get("NTFY_TOPIC", ""),
            token=os.environ.get("NTFY_TOKEN") or None,
            http_client=http_client,
        )
    if normalized == "telegram":
        return TelegramNotifier(
            bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            http_client=http_client,
        )
    raise ValueError(f"Unknown notification backend: {backend!r}")
