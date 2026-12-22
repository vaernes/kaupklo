"""Scoped ICM plain-text memory, atomic lead handoffs, and append-only stock dossiers.

Enforces workspace boundary confinement (rejects path traversal), preserves human-owned
dossier sections byte-for-byte, and caps Chronological Event & Decision Log entries at 15.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Literal

from src.gateway.schemas import LeadItem

AgentRole = Literal["scout", "trader", "direct"]
ReviewedStatus = Literal["APPROVED", "VETOED", "REJECTED", "ARCHIVED"]
LeadApprovalMode = Literal["manual_promote", "auto_unless_dismissed"]
VALID_LEAD_APPROVAL_MODES: set[str] = {"manual_promote", "auto_unless_dismissed"}

EVENT_LOG_HEADING = "## Chronological Event & Decision Log"
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SAFE_TICKER_RE = re.compile(r"^[A-Z0-9._-]+$")

DEFAULT_DOSSIER_TEMPLATE = """# {TICKER} — Stock Dossier

## Core Thesis & Watchlist Role (Human-Owned — Do Not Overwrite)
- **Sector:**
- **Why on allowlist:**
- **Invalidation trigger:**

## Known Structural Risks (Human + Agent)
- Cyclicality / commodity / FX exposure:
- Recurring governance or balance-sheet risks:

## Chronological Event & Decision Log (Agent Append-Only, Max 15 Entries)
<!-- Format: YYYY-MM-DD | MODE | ACTION (CONFIRM/VETO/BUY/SELL/NOTE) | Concise factual summary [source timestamp] -->
"""


def sanitize_ticker(ticker: str) -> str:
    cleaned = ticker.strip().upper().removesuffix(".OL")
    if not cleaned or cleaned.startswith(".") or ".." in cleaned or not SAFE_TICKER_RE.match(cleaned):
        raise ValueError(f"Invalid ticker identifier: {ticker!r}")
    return cleaned


def sanitize_identifier(value: str, label: str = "identifier") -> str:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith(".") or ".." in cleaned or not SAFE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def resolve_workspace_path(workspace_dir: Path, *parts: str) -> Path:
    root = workspace_dir.resolve()
    candidate = root.joinpath(*parts).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"Path escapes workspace boundary: {parts!r}")
    return candidate


def atomic_write_text(dest: Path, text: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.{os.getpid()}.tmp"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(dest: Path, payload: Any) -> None:
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n"
    atomic_write_text(dest, serialized)


def load_agent_context(
    workspace_dir: Path,
    role: AgentRole,
    ticker: str | None = None,
) -> dict[str, str]:
    """Selectively load only the ICM files permitted for the given agent role."""
    role_files: dict[AgentRole, list[str]] = {
        "scout": [
            "agents/scout/CONTEXT.md",
            "reference/strategies/catalyst_veto.md",
            "reference/rules/analysis_rules.md",
        ],
        "trader": [
            "agents/trader/CONTEXT.md",
            "reference/strategies/trend_momentum.md",
            "reference/rules/policy_summary.md",
            "reference/rules/ledger_methodology.md",
        ],
        "direct": [
            "agents/direct/CONTEXT.md",
            "reference/rules/policy_summary.md",
        ],
    }

    rel_paths = list(role_files[role])
    if ticker is not None:
        safe_ticker = sanitize_ticker(ticker)
        rel_paths.append(f"reference/stocks/{safe_ticker}.md")

    loaded: dict[str, str] = {}
    for rel in rel_paths:
        path = resolve_workspace_path(workspace_dir, *Path(rel).parts)
        if path.exists():
            loaded[rel] = path.read_text(encoding="utf-8")
    return loaded


def _read_dossier_template(workspace_dir: Path, safe_ticker: str) -> str:
    template_path = resolve_workspace_path(workspace_dir, "reference", "stocks", "_template.md")
    raw = template_path.read_text(encoding="utf-8") if template_path.exists() else DEFAULT_DOSSIER_TEMPLATE
    return raw.replace("{TICKER}", safe_ticker)


def append_dossier_entry(
    workspace_dir: Path,
    ticker: str,
    *,
    run_date: str,
    execution_mode: str,
    action: str,
    summary: str,
    source_timestamp: str | None = None,
    max_entries: int = 15,
) -> Path:
    """Append a dated bullet to the ticker dossier while preserving human-owned sections."""
    safe_ticker = sanitize_ticker(ticker)
    dossier_path = resolve_workspace_path(workspace_dir, "reference", "stocks", f"{safe_ticker}.md")
    content = (
        dossier_path.read_text(encoding="utf-8")
        if dossier_path.exists()
        else _read_dossier_template(workspace_dir, safe_ticker)
    )

    clean_summary = " ".join(summary.splitlines()).strip()
    if len(clean_summary) > 300:
        clean_summary = clean_summary[:297] + "..."
    ts_suffix = f" [{source_timestamp}]" if source_timestamp else ""
    new_entry = f"- {run_date} | {execution_mode} | {action.upper()} | {clean_summary}{ts_suffix}"

    idx = content.find(EVENT_LOG_HEADING)
    if idx == -1:
        prefix = content.rstrip("\n") + "\n\n"
        heading_line = f"{EVENT_LOG_HEADING} (Agent Append-Only, Max {max_entries} Entries)"
        comments: list[str] = []
        entries: list[str] = []
    else:
        prefix = content[:idx]
        tail_lines = content[idx:].splitlines()
        heading_line = tail_lines[0]
        comments = []
        entries = []
        in_leading_comments = True
        for line in tail_lines[1:]:
            stripped = line.strip()
            if not stripped:
                continue
            if in_leading_comments and stripped.startswith("<!--") and stripped.endswith("-->"):
                comments.append(line)
                continue
            in_leading_comments = False
            if stripped.startswith("- "):
                entries.append(stripped)

    entries.append(new_entry)
    capped = entries[-max_entries:] if max_entries > 0 else []

    rebuilt_tail = "\n".join([heading_line, *comments, *capped]) + "\n"
    atomic_write_text(dossier_path, prefix + rebuilt_tail)
    return dossier_path


def write_inbox_lead(workspace_dir: Path, lead: LeadItem) -> Path:
    safe_id = sanitize_identifier(lead.lead_id, label="lead_id")
    dest = resolve_workspace_path(workspace_dir, "leads", "inbox", f"{safe_id}.json")
    atomic_write_json(dest, lead.model_dump(mode="json"))
    return dest


def list_inbox_leads(workspace_dir: Path) -> list[LeadItem]:
    inbox_dir = resolve_workspace_path(workspace_dir, "leads", "inbox")
    if not inbox_dir.exists():
        return []
    leads: list[LeadItem] = []
    for path in sorted(inbox_dir.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        leads.append(LeadItem.model_validate(payload))
    return leads


def list_approved_leads(workspace_dir: Path) -> list[LeadItem]:
    """Return leads explicitly promoted by the user and queued for 09:05 execution."""
    approved_dir = resolve_workspace_path(workspace_dir, "leads", "approved")
    if not approved_dir.exists():
        return []
    leads: list[LeadItem] = []
    for path in sorted(approved_dir.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        leads.append(LeadItem.model_validate(payload))
    return leads


def promote_inbox_lead(workspace_dir: Path, lead: LeadItem) -> Path:
    """Move an inbox lead to leads/approved/ so Trade Manager executes it at 09:05."""
    safe_id = sanitize_identifier(lead.lead_id, label="lead_id")
    dest = resolve_workspace_path(workspace_dir, "leads", "approved", f"{safe_id}.json")
    updated = lead.model_copy(update={"status": "APPROVED"})
    atomic_write_json(dest, updated.model_dump(mode="json"))

    inbox_path = resolve_workspace_path(workspace_dir, "leads", "inbox", f"{safe_id}.json")
    if inbox_path.exists():
        inbox_path.unlink()
    return dest


def move_lead_to_reviewed(
    workspace_dir: Path,
    lead: LeadItem,
    new_status: ReviewedStatus,
) -> Path:
    safe_id = sanitize_identifier(lead.lead_id, label="lead_id")
    target_bucket = "archived" if new_status == "ARCHIVED" else "reviewed"
    dest = resolve_workspace_path(workspace_dir, "leads", target_bucket, f"{safe_id}.json")
    updated = lead.model_copy(update={"status": new_status})
    atomic_write_json(dest, updated.model_dump(mode="json"))

    for queue_bucket in ("inbox", "approved"):
        queued_path = resolve_workspace_path(workspace_dir, "leads", queue_bucket, f"{safe_id}.json")
        if queued_path.exists():
            queued_path.unlink()
    return dest
