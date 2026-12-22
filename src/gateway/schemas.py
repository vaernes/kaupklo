"""Strict Pydantic v2 schemas for ICM inter-agent handoffs, direct LLM proposals, and ledger items."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

ExecutionMode = Literal["shadow", "guarded_approval", "direct_llm"]


class CatalystVerdict(BaseModel):
    """Structured output required from the Market Scout LLM catalyst veto step."""

    run_id: str = Field(description="ISO date string YYYY-MM-DD")
    ticker: str = Field(description="Exchange ticker symbol, e.g. KOG.OL")
    decision: Literal["CONFIRM", "VETO", "MANUAL_REVIEW"]
    red_flags: list[str] = Field(default_factory=list)
    catalyst_summary: str = Field(max_length=500)
    confidence: float = Field(ge=0.0, le=1.0)
    cited_timestamps: list[str] = Field(default_factory=list)

    def passes_gate(self, min_confidence: float = 0.70) -> bool:
        return self.decision == "CONFIRM" and self.confidence >= min_confidence and not self.red_flags


class LeadItem(BaseModel):
    """Atomic JSON record written by Market Scout to workspace/leads/inbox/."""

    lead_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    ticker: str
    direction: Literal["BUY", "WATCH"]
    quant_score: float
    verdict: CatalystVerdict
    source_urls: list[str] = Field(default_factory=list)
    status: Literal["INBOX", "APPROVED", "VETOED", "REJECTED", "ARCHIVED"] = "INBOX"


class StagedOrderIntent(BaseModel):
    """Order intent staged in workspace/runs/{date}/04_staged_orders.json."""

    idempotency_key: str
    run_id: str
    execution_mode: ExecutionMode = "guarded_approval"
    ticker: str
    side: Literal["BUY", "SELL"]
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    quantity: int = Field(gt=0)
    proposed_limit_price: float | None = Field(default=None, gt=0)
    planned_stop: float | None = Field(default=None, gt=0)
    estimated_notional_nok: float | None = Field(default=None, gt=0)
    reason: str
    chart_path: str | None = None
    status: Literal["STAGED", "SUBMITTED", "ABORTED", "DENIED", "SHADOW"] = "STAGED"


class DirectOrderProposal(BaseModel):
    """Payload emitted by the autonomous agent when execution_mode == 'direct_llm'."""

    ticker: str
    side: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT"]
    quantity: int = Field(gt=0)
    price: float | None = Field(default=None, gt=0)
    planned_stop: float | None = Field(default=None, gt=0)
    thesis: str = Field(max_length=1000)
