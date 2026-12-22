"""Future notification adapter boundary (deferred to Phase 6).

Currently defaults to NoOpNotifier so the app ships with zero outbound push
dependencies. Future backends can plug in here without touching agents:
- SIGNL4 inbound webhook: POST https://connect.signl4.com/webhook/{teamSecret}
  (or REST v2: POST https://connect.signl4.com/api/v2/events/{id} with X-S4-Api-Key)
- ntfy or Telegram push alerts
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol


Severity = Literal["info", "action_required", "warning", "critical"]


@dataclass(frozen=True)
class AlertEvent:
    title: str
    message: str
    severity: Severity = "info"
    external_id: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


class Notifier(Protocol):
    async def send(self, event: AlertEvent) -> bool:
        ...


class NoOpNotifier:
    """Default disabled notifier while mobile push / SIGNL4 integration is deferred."""

    async def send(self, event: AlertEvent) -> bool:
        return False


def build_notifier(backend: str = "noop") -> Notifier:
    normalized = backend.strip().lower()
    if normalized in {"", "noop", "disabled"}:
        return NoOpNotifier()
    raise NotImplementedError(
        f"Notification backend {backend!r} is deferred to Phase 6 (use 'noop' for now)."
    )
