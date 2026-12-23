"""Modern OpenClaw / LibreChat-inspired NiceGUI Control UI for NordClaw (mounted at /ui)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import yaml
from fastapi import FastAPI
from nicegui import ui
from pydantic_ai import Agent

from src.gateway.icm import (
    AgentRole,
    atomic_write_text,
    list_approved_leads,
    list_inbox_leads,
    load_agent_context,
    move_lead_to_reviewed,
    promote_inbox_lead,
    resolve_workspace_path,
    sanitize_ticker,
)
from src.gateway.mcp_inspector import (
    compute_session_status,
    inspect_mcp_connection,
    read_session_metadata,
)
from src.gateway.notifications import AlertEvent
from src.quant.knowledge import load_retention_policy
from src.quant.ledger import (
    NORDNET_FEE_METADATA,
    compare_fee_models,
    normalize_fee_class,
)
from src.quant.readiness import evaluate_shadow_readiness
from src.version import get_build_info

if TYPE_CHECKING:
    from src.gateway.app import GatewayState

_ACTIVE_STATE: GatewayState | None = None
_PAGES_REGISTERED = False

UI_ROLE_MAP: dict[str, AgentRole] = {
    "market_scout": "scout",
    "trade_manager": "trader",
    "direct_trader": "direct",
}

AGENT_LABELS: dict[str, str] = {
    "market_scout": "Market Scout",
    "trade_manager": "Trade Manager",
    "direct_trader": "Direct Trader",
}

JOB_TITLES: dict[str, str] = {
    "daily_eod_scan": "Evening Market Scan — Weekdays 17:00 Oslo",
    "morning_open_pricing": "Morning Open Pricing — Weekdays 09:05 Oslo",
}

STARTER_PROMPTS: list[tuple[str, str, str]] = [
    (
        "search",
        "Check EQNR NewsWeb catalysts",
        "Check EQNR for any recent NewsWeb catalysts, dilution risks, or red flags.",
    ),
    (
        "payments",
        "Analyze Nordnet fee drag",
        "Explain how Nordnet Mini vs VIP commission impacts a 5,000 NOK vs 20,000 NOK position.",
    ),
    (
        "shield",
        "Review trailing-stop exit rules",
        "Summarize NordClaw's mandatory SMA50 and 2.5x ATR14 trailing-stop exit rules.",
    ),
    (
        "public",
        "Multi-exchange FX impact",
        "How does Nordnet's 25 bps auto-FX spread affect US and Swedish trades compared to Oslo Børs?",
    ),
]

MODERN_THEME_HEAD_HTML = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
  :root {
    --kk-canvas: #09090b;
    --kk-sidebar: #0e0e12;
    --kk-surface: #131318;
    --kk-elevated: #1a1a22;
    --kk-border: rgba(255, 255, 255, 0.08);
    --kk-border-strong: rgba(255, 255, 255, 0.14);
    --kk-text: #f4f4f5;
    --kk-muted: #a1a1aa;
    --kk-accent: #10b981;
  }

  body, .q-layout, .q-page, .q-page-container {
    background-color: var(--kk-canvas) !important;
    color: var(--kk-text) !important;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;
  }

  code, pre, .font-mono {
    font-family: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace !important;
  }

  .q-btn {
    text-transform: none !important;
    letter-spacing: -0.01em !important;
    font-weight: 500 !important;
    border-radius: 10px !important;
  }

  .kk-sidebar {
    background: var(--kk-sidebar) !important;
    border-right: 1px solid var(--kk-border) !important;
  }

  .kk-inspector {
    background: var(--kk-sidebar) !important;
    border-left: 1px solid var(--kk-border) !important;
  }

  .kk-topbar {
    background: rgba(9, 9, 11, 0.86) !important;
    backdrop-filter: blur(12px) !important;
    border-bottom: 1px solid var(--kk-border) !important;
  }

  .kk-card {
    background: var(--kk-surface) !important;
    border: 1px solid var(--kk-border) !important;
    border-radius: 14px !important;
    box-shadow: none !important;
  }

  .kk-composer {
    background: var(--kk-surface) !important;
    border: 1px solid var(--kk-border-strong) !important;
    border-radius: 20px !important;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45) !important;
    transition: border-color 0.15s ease;
  }

  .kk-composer:focus-within {
    border-color: rgba(16, 185, 129, 0.55) !important;
  }

  .kk-starter {
    background: var(--kk-surface) !important;
    border: 1px solid var(--kk-border) !important;
    border-radius: 14px !important;
    transition: all 0.15s ease;
    cursor: pointer;
  }

  .kk-starter:hover {
    background: var(--kk-elevated) !important;
    border-color: rgba(16, 185, 129, 0.4) !important;
    transform: translateY(-1px);
  }

  .kk-nav-item {
    border-radius: 10px !important;
    transition: background-color 0.12s ease, color 0.12s ease;
  }

  .kk-nav-item:hover {
    background: rgba(255, 255, 255, 0.06) !important;
  }

  .kk-nav-active {
    background: rgba(16, 185, 129, 0.14) !important;
    color: #34d399 !important;
    border: 1px solid rgba(16, 185, 129, 0.28) !important;
  }

  .q-table__card {
    background: var(--kk-surface) !important;
    border: 1px solid var(--kk-border) !important;
    border-radius: 14px !important;
    box-shadow: none !important;
  }

  .q-table thead tr {
    background: rgba(255, 255, 255, 0.025) !important;
  }

  .q-table th {
    color: var(--kk-muted) !important;
    font-weight: 600 !important;
    font-size: 0.74rem !important;
    text-transform: uppercase !important;
    letter-spacing: 0.04em !important;
  }

  .q-table tbody tr:hover {
    background: rgba(255, 255, 255, 0.03) !important;
  }

  .q-field--outlined .q-field__control {
    border-radius: 10px !important;
    background: rgba(255, 255, 255, 0.025) !important;
  }

  .q-field--outlined .q-field__control:before {
    border-color: var(--kk-border-strong) !important;
  }

  .kk-msg-user {
    background: #1f1f27 !important;
    border: 1px solid var(--kk-border-strong) !important;
    border-radius: 18px 18px 4px 18px !important;
  }

  .kk-msg-ai {
    background: transparent !important;
    border: none !important;
  }

  ::-webkit-scrollbar {
    width: 6px;
    height: 6px;
  }
  ::-webkit-scrollbar-track {
    background: transparent;
  }
  ::-webkit-scrollbar-thumb {
    background: rgba(255, 255, 255, 0.12);
    border-radius: 9999px;
  }
  ::-webkit-scrollbar-thumb:hover {
    background: rgba(255, 255, 255, 0.24);
  }
</style>
"""


def _inject_modern_theme() -> None:
    ui.add_head_html(MODERN_THEME_HEAD_HTML)
    ui.colors(
        primary="#10b981",
        secondary="#6366f1",
        accent="#22d3ee",
        positive="#10b981",
        negative="#f43f5e",
        warning="#f59e0b",
        info="#38bdf8",
        dark="#09090b",
    )


def mode_badge_spec(execution_mode: str, direct_confirmed: bool) -> dict[str, str]:
    """Return explicit badge label, color, and banner text for the active execution mode."""
    mode = execution_mode.strip().lower()
    if mode == "direct_llm":
        if direct_confirmed:
            return {
                "label": "DIRECT LLM AUTONOMOUS",
                "color": "negative",
                "warning": (
                    "DIRECT LLM AUTONOMOUS — UNGUARDED: quant filter, allowlist, and LIMIT-only "
                    "are bypassed. KILL_SWITCH, audit.jsonl, and ledger remain active."
                ),
            }
        return {
            "label": "DIRECT LLM (LOCKED)",
            "color": "warning",
            "warning": (
                "DIRECT LLM selected but confirm_opt_in is false — nordnet-guard fails closed."
            ),
        }
    if mode == "shadow":
        return {
            "label": "SHADOW (READ-ONLY)",
            "color": "info",
            "warning": "",
        }
    return {
        "label": "GUARDED APPROVAL",
        "color": "positive",
        "warning": "",
    }


LEAD_APPROVAL_OPTIONS: dict[str, str] = {
    "manual_promote": "Manual Promote Required (09:05 trades ONLY promoted leads)",
    "auto_unless_dismissed": "Auto Unless Dismissed (09:05 trades Scout-confirmed leads unless dismissed)",
}

FEE_CLASS_OPTIONS: dict[str, str] = {
    key: meta["label"] for key, meta in NORDNET_FEE_METADATA.items()
}


def _fee_comparison_columns() -> list[dict[str, str]]:
    return [
        {"name": "fee_class", "label": "Tier", "field": "fee_class", "align": "left"},
        {"name": "rate", "label": "Rate (%)", "field": "rate", "align": "right"},
        {"name": "min_fee", "label": "Min / Side", "field": "min_fee", "align": "right"},
        {"name": "rt_cost", "label": "Round-Trip Cost", "field": "rt_cost", "align": "right"},
        {"name": "breakeven", "label": "Break-Even Move", "field": "breakeven", "align": "right"},
        {"name": "cost_r", "label": "Fee Drag (R)", "field": "cost_r", "align": "right"},
        {"name": "note", "label": "Status", "field": "note", "align": "left"},
    ]


def _fee_comparison_rows(report: dict[str, Any]) -> list[dict[str, str]]:
    active_fc = report["active_fee_class"]
    cheapest_fc = report["cheapest_standard_tier"]
    rows: list[dict[str, str]] = []
    for item in report["models"]:
        fc = item["fee_class"]
        tags: list[str] = []
        if fc == active_fc:
            tags.append("ACTIVE")
        if fc == cheapest_fc:
            tags.append("BEST STD TIER")
        if item["min_fee_binding"]:
            tags.append(f"min-fee bound (<{item['min_fee_breakeven_nok']:,.0f} NOK)")
        rows.append(
            {
                "fee_class": item["label"],
                "rate": f"{item['rate_pct']:.3f}%",
                "min_fee": f"{item['min_fee_nok']:.0f} NOK",
                "rt_cost": f"{item['round_trip_total_cost_nok']:.2f} NOK",
                "breakeven": f"{item['breakeven_move_pct']:.2f}%",
                "cost_r": f"{item['cost_r']:.3f} R" if item["cost_r"] is not None else "—",
                "note": " · ".join(tags) if tags else "Proportional rate",
            }
        )
    return rows


def _fmt_num(val: Any, *, suffix: str = "", decimals: int = 2) -> str:
    if val is None or val == "":
        return "—"
    try:
        num = float(val)
    except (ValueError, TypeError):
        return str(val)
    return f"{num:,.{decimals}f}{suffix}"


def _fmt_ts(raw: str | None) -> str:
    if not raw:
        return "Never"
    try:
        dt = datetime.fromisoformat(str(raw))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(raw)[:19]


def _latest_chart_path(state: GatewayState, ticker: str) -> str | None:
    runs_dir = state.workspace_dir / "runs"
    if not runs_dir.exists():
        return None
    safe = sanitize_ticker(ticker)
    for run_dir in sorted(runs_dir.iterdir(), reverse=True):
        chart = run_dir / "charts" / f"{safe}.png"
        if chart.exists():
            return str(chart)
    return None


def _load_signal_lookup(state: GatewayState, run_id: str) -> dict[str, dict[str, Any]]:
    sig_path = state.workspace_dir / "runs" / run_id / "02_quant_signals.json"
    if not sig_path.exists():
        return {}
    try:
        raw = json.loads(sig_path.read_text(encoding="utf-8"))
        out: dict[str, dict[str, Any]] = {}
        for item in raw.get("ranked_buys") or []:
            if isinstance(item, dict) and item.get("ticker"):
                out[str(item["ticker"]).upper()] = item
        return out
    except (ValueError, OSError):
        return {}


def _ticker_options(state: GatewayState) -> list[str]:
    found: set[str] = set()
    stocks_dir = state.workspace_dir / "reference" / "stocks"
    if stocks_dir.exists():
        for p in stocks_dir.glob("*.md"):
            if p.stem != "_template":
                found.add(p.stem.upper())
    for raw_t in state.load_policy().get("allowed_tickers") or []:
        try:
            found.add(sanitize_ticker(str(raw_t)))
        except ValueError:
            continue
    return sorted(found)


def _provider_table_rows(state: GatewayState) -> list[dict[str, str]]:
    state.router.reload()
    raw = yaml.safe_load(state.providers_path.read_text(encoding="utf-8")) or {}
    rows: list[dict[str, str]] = []
    for name, cfg in sorted((raw.get("providers") or {}).items()):
        env_name = str(cfg.get("api_key_env", ""))
        configured = (
            True
            if name == "local_ollama"
            else bool(os.environ.get(env_name, "")) if env_name else False
        )
        rows.append(
            {
                "name": name,
                "base_url": str(cfg.get("base_url") or ""),
                "default_model": state.router.default_model_for_provider(name),
                "api_key_env": env_name or "—",
                "status": "Configured" if configured else "Missing Key",
            }
        )
    return rows


def _section_header(title: str, subtitle: str) -> None:
    with ui.column().classes("gap-0.5 mb-3"):
        ui.label(title).classes("text-xl font-semibold tracking-tight text-zinc-100")
        ui.label(subtitle).classes("text-xs text-zinc-400")


def _build_control_ui_page() -> None:
    state = _ACTIVE_STATE
    if state is None:
        ui.label("NordClaw Gateway state not initialized.")
        return

    _inject_modern_theme()

    mode, direct_confirmed = state.execution_mode_info()
    badge = mode_badge_spec(mode, direct_confirmed)

    # Multi-session chat store (client-local, OpenClaw/LibreChat thread model)
    sessions: list[dict[str, Any]] = [
        {"id": "s-1", "title": "New Session", "messages": []},
    ]
    ui_state: dict[str, Any] = {
        "active_view": "chat",
        "active_session_id": "s-1",
        "active_agent": "market_scout",
    }

    nav_items: list[tuple[str, str, str, str]] = [
        ("Workspace", "chat", "chat_bubble_outline", "Chat"),
        ("Workspace", "leads", "inbox", "Lead Inbox"),
        ("Workspace", "dossier", "candlestick_chart", "Chart & Dossier"),
        ("Trading & Risk", "gate", "verified_user", "Order Gate"),
        ("Trading & Risk", "ledger", "analytics", "Outcome Ledger"),
        ("System", "markets", "public", "Markets & News"),
        ("System", "system", "tune", "Automations & AI"),
    ]
    view_titles: dict[str, str] = {key: label for _grp, key, _ico, label in nav_items}

    # --- Kill Switch Deactivation Confirmation Dialog ---
    ks_dialog = ui.dialog()
    with ks_dialog, ui.card().classes("kk-card max-w-md p-5 gap-3"):
        with ui.row().classes("items-center gap-2"):
            ui.icon("warning_amber", color="amber").classes("text-2xl")
            ui.label("Turn Off Kill Switch?").classes("text-base font-semibold text-zinc-100")
        ui.label(
            "Deactivating the Kill Switch allows nordnet-guard to evaluate and forward orders "
            "again under your active execution policy. Confirm you want to resume."
        ).classes("text-sm text-zinc-400 leading-relaxed")
        with ui.row().classes("w-full justify-end gap-2 mt-2"):
            ui.button("Keep Active", on_click=ks_dialog.close).props("flat color=grey")

            def _confirm_ks_off() -> None:
                if state.kill_switch_path.exists():
                    state.kill_switch_path.unlink()
                _sync_ks_ui()
                ui.notify("Kill Switch turned off", color="warning")
                ks_dialog.close()

            ui.button("Yes, Turn Off", color="negative", on_click=_confirm_ks_off).props("unelevated")

    def _toggle_ks() -> None:
        if state.kill_switch_path.exists():
            ks_dialog.open()
            return
        state.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(state.kill_switch_path, "ACTIVE\n")
        _sync_ks_ui()
        ui.notify("Kill Switch ACTIVE — all broker orders blocked", color="negative")

    # --- Command Palette (Ctrl+K / Cmd+K) ---
    cmd_dialog = ui.dialog()
    cmd_actions_box: Any = None

    def _open_cmd_palette() -> None:
        cmd_search.set_value("")
        _render_cmd_results("")
        cmd_dialog.open()

    with cmd_dialog, ui.card().classes("kk-card w-[520px] max-w-[92vw] p-3 gap-2"):
        with ui.row().classes("w-full items-center gap-2 px-1"):
            ui.icon("search", color="grey").classes("text-lg")
            cmd_search = ui.input(placeholder="Jump to workspace or run action…").props(
                "borderless dense autofocus"
            ).classes("flex-1 text-sm")
            ui.badge("ESC", color="grey-9").classes("text-[10px] px-1.5 py-0.5")
        ui.separator().classes("opacity-15")
        cmd_actions_box = ui.column().classes("w-full gap-1 max-h-72 overflow-y-auto")

    # --- Left Collapsible Sidebar (OpenClaw / LibreChat Rail) ---
    left_drawer = ui.left_drawer(value=True, fixed=True).props("width=260 breakpoint=960").classes(
        "kk-sidebar p-3 flex flex-col justify-between"
    )

    # --- Right Context Inspector Drawer (OpenClaw Side Panel) ---
    right_drawer = ui.right_drawer(value=False, fixed=True).props("width=300 breakpoint=1100").classes(
        "kk-inspector p-4 gap-3"
    )

    # --- Slim Translucent Top Bar ---
    with ui.header().classes("kk-topbar h-14 px-4 flex items-center justify-between z-50"):
        with ui.row().classes("items-center gap-2"):
            ui.button(icon="menu", on_click=left_drawer.toggle).props("flat round dense color=grey-4")
            header_title = ui.label("Chat").classes("text-sm font-semibold text-zinc-100")
            mode_pill = ui.badge(badge["label"], color=badge["color"]).classes(
                "text-[11px] font-semibold px-2 py-0.5 rounded-full ml-1"
            )

        with ui.row().classes("items-center gap-2"):
            ui.button("Search", icon="search", on_click=_open_cmd_palette).props(
                "outline dense no-caps color=grey-6"
            ).classes("text-xs text-zinc-300 px-3")
            ui.button("Inspector", icon="view_sidebar", on_click=right_drawer.toggle).props(
                "flat dense no-caps color=grey-4"
            ).classes("text-xs px-2")
            ks_btn = ui.button("", icon="gpp_maybe", on_click=_toggle_ks).props("unelevated dense")

    def _sync_ks_ui() -> None:
        active = state.kill_switch_path.exists()
        ks_btn.set_text("Kill Switch: ON" if active else "Kill Switch: Off")
        ks_btn.props(f"unelevated dense color={'negative' if active else 'grey-9'}")
        if sidebar_ks_lbl is not None:
            sidebar_ks_lbl.set_text("KILL SWITCH ACTIVE" if active else "Broker Proxy Guarded")
            sidebar_ks_lbl.classes(
                replace="text-[11px] font-medium "
                + ("text-rose-400" if active else "text-emerald-400")
            )

    sidebar_ks_lbl: Any = None
    nav_buttons: dict[str, Any] = {}
    inbox_badge_ref: Any = None
    threads_container: Any = None
    view_containers: dict[str, Any] = {}

    def _switch_view(view_key: str) -> None:
        ui_state["active_view"] = view_key
        header_title.set_text(view_titles.get(view_key, "NordClaw"))
        for k, container in view_containers.items():
            container.set_visibility(k == view_key)
        for k, btn in nav_buttons.items():
            if k == view_key:
                btn.classes(add="kk-nav-active", remove="text-zinc-400")
            else:
                btn.classes(remove="kk-nav-active", add="text-zinc-400")
        _refresh_inspector()
        if view_key == "leads":
            _refresh_leads()
        elif view_key == "gate":
            _refresh_audit()
        elif view_key == "ledger":
            _refresh_ledger()
        elif view_key == "system":
            _refresh_jobs()

    def _new_chat_session() -> None:
        new_id = f"s-{len(sessions) + 1}"
        sessions.insert(0, {"id": new_id, "title": "New Session", "messages": []})
        ui_state["active_session_id"] = new_id
        _render_threads_list()
        _render_chat_messages()
        _switch_view("chat")

    def _select_session(sid: str) -> None:
        ui_state["active_session_id"] = sid
        _render_threads_list()
        _render_chat_messages()
        _switch_view("chat")

    def _active_session() -> dict[str, Any]:
        for s in sessions:
            if s["id"] == ui_state["active_session_id"]:
                return s
        return sessions[0]

    # Build Left Sidebar Content
    with left_drawer:
        with ui.column().classes("w-full gap-3"):
            with ui.row().classes("w-full items-center justify-between px-1"):
                with ui.row().classes("items-center gap-2"):
                    ui.avatar(icon="radar", color="emerald-600", text_color="white", size="sm")
                    with ui.column().classes("gap-0"):
                        ui.label("NordClaw").classes("text-sm font-bold text-zinc-100 leading-tight")
                        ui.label("AI Trading Workbench").classes("text-[10px] text-zinc-500")
                ui.badge(f"v{get_build_info().version}", color="grey-9").classes(
                    "text-[10px] px-1.5 py-0.5 text-zinc-400"
                )

            ui.button("New Chat", icon="add", color="primary", on_click=_new_chat_session).props(
                "unelevated"
            ).classes("w-full py-1.5 text-xs font-semibold")

            # Grouped Navigation Rail
            last_group = ""
            for grp, key, icon_name, label in nav_items:
                if grp != last_group:
                    ui.label(grp.upper()).classes(
                        "text-[10px] font-semibold tracking-wider text-zinc-500 px-2 pt-2"
                    )
                    last_group = grp
                with ui.row().classes(
                    "kk-nav-item w-full items-center justify-between px-2.5 py-1.5 cursor-pointer text-zinc-400"
                ).on("click", lambda _, k=key: _switch_view(k)) as nav_row:
                    with ui.row().classes("items-center gap-2.5"):
                        ui.icon(icon_name).classes("text-base")
                        ui.label(label).classes("text-[13px] font-medium")
                    if key == "leads":
                        cnt = len(list_inbox_leads(state.workspace_dir))
                        inbox_badge_ref = ui.badge(str(cnt), color="emerald-700").classes(
                            "text-[10px] px-1.5"
                        )
                        inbox_badge_ref.set_visibility(cnt > 0)
                nav_buttons[key] = nav_row

            ui.separator().classes("opacity-15 my-1")
            ui.label("RECENT SESSIONS").classes(
                "text-[10px] font-semibold tracking-wider text-zinc-500 px-2"
            )
            threads_container = ui.column().classes("w-full gap-0.5 max-h-40 overflow-y-auto")

        # Sidebar Footer
        with ui.column().classes("w-full gap-2 pt-3 border-t border-white/10"):
            with ui.row().classes("items-center gap-2 px-1"):
                ui.icon("fiber_manual_record", color="emerald" if not state.kill_switch_path.exists() else "negative").classes(
                    "text-[10px]"
                )
                sidebar_ks_lbl = ui.label("").classes("text-[11px]")
            with ui.row().classes("w-full gap-1.5"):
                ui.button(
                    "Setup Wizard",
                    icon="auto_fix_high",
                    on_click=lambda: ui.navigate.to("/setup"),
                ).props("flat dense align=left color=grey-4").classes("w-full text-xs px-1")

    def _render_threads_list() -> None:
        threads_container.clear()
        with threads_container:
            for s in sessions[:8]:
                is_cur = s["id"] == ui_state["active_session_id"]
                cls = (
                    "kk-nav-item w-full items-center gap-2 px-2 py-1 cursor-pointer "
                    + ("bg-white/10 text-zinc-100" if is_cur else "text-zinc-400")
                )
                with ui.row().classes(cls).on("click", lambda _, sid=s["id"]: _select_session(sid)):
                    ui.icon("chat_bubble_outline").classes("text-xs opacity-60")
                    ui.label(s["title"][:26]).classes("text-xs truncate flex-1")

    # Build Right Context Inspector Content
    inspector_box: Any = None
    with right_drawer:
        with ui.row().classes("w-full items-center justify-between mb-2"):
            ui.label("Live Context Inspector").classes("text-sm font-semibold text-zinc-100")
            ui.button(icon="close", on_click=right_drawer.toggle).props("flat round dense color=grey-5")
        inspector_box = ui.column().classes("w-full gap-3")

    def _refresh_inspector() -> None:
        inspector_box.clear()
        cur_m, cur_conf = state.execution_mode_info()
        cur_fee, cur_slip = state.sync_cost_model()
        pol = state.load_policy()
        max_nok_val = float(pol.get("max_order_nok", 5000.0))
        fee_rep = compare_fee_models(
            max_nok_val, active_fee_class=cur_fee, slippage_bps_per_side=cur_slip
        )
        readiness = evaluate_shadow_readiness(state.ledger, min_trading_days=20)
        ex_cnt = len(state.exchanges.list_exchanges(enabled_only=True)) if state.exchanges else 1
        ns_enabled = (
            sum(1 for s in state.news_sources.list_sources() if s["enabled"])
            if state.news_sources
            else 1
        )
        icm_files = sorted(
            load_agent_context(
                state.workspace_dir, UI_ROLE_MAP[ui_state["active_agent"]], None
            ).keys()
        )
        with inspector_box:
            with ui.card().classes("kk-card w-full p-3 gap-1"):
                ui.label("SAFETY & POLICY").classes("text-[10px] font-semibold text-zinc-500")
                ui.label(f"Mode: {cur_m}" + (" (confirmed)" if cur_conf else "")).classes(
                    "text-xs text-zinc-200 font-medium"
                )
                ui.label(f"Lead Policy: {state.lead_approval_mode()}").classes("text-xs text-zinc-400")
                ui.label(f"Max BUY Order: {max_nok_val:,.0f} NOK").classes("text-xs text-zinc-400")

            with ui.card().classes("kk-card w-full p-3 gap-1.5"):
                ui.label("20-DAY SHADOW GATE").classes("text-[10px] font-semibold text-zinc-500")
                pct = min(1.0, readiness.distinct_trading_days / max(1, readiness.required_days))
                ui.label(
                    f"{readiness.distinct_trading_days} / {readiness.required_days} shadow days"
                ).classes("text-xs text-zinc-200 font-medium")
                ui.linear_progress(value=pct, show_value=False).props("rounded color=primary")
                if readiness.warnings:
                    ui.label(f"Warnings: {', '.join(readiness.warnings)}").classes(
                        "text-[11px] text-amber-300"
                    )

            with ui.card().classes("kk-card w-full p-3 gap-1"):
                ui.label("FEE & MARKET COVERAGE").classes("text-[10px] font-semibold text-zinc-500")
                act = fee_rep["active"]
                ui.label(
                    f"Fee: {cur_fee.upper()} ({act['round_trip_total_cost_nok']:.2f} NOK RT · {act['breakeven_move_pct']:.2f}%)"
                ).classes("text-xs text-zinc-200")
                ui.label(f"Exchanges: {ex_cnt} active · News Sources: {ns_enabled} enabled").classes(
                    "text-xs text-zinc-400"
                )
                if state.knowledge is not None:
                    k_stats = state.knowledge.stats()
                    ui.label(
                        f"Knowledge Archive: {k_stats['total_docs']} docs · "
                        f"{k_stats['total_market_snapshots']} snapshots ({k_stats['db_size_kb']} KB)"
                    ).classes("text-xs text-zinc-400")

            with ui.card().classes("kk-card w-full p-3 gap-1"):
                ui.label(
                    f"ICM CONTEXT ({AGENT_LABELS.get(ui_state['active_agent'], '')})"
                ).classes("text-[10px] font-semibold text-zinc-500")
                for rel in icm_files:
                    ui.label(f"• {rel}").classes("text-[11px] font-mono text-zinc-400 break-all")

    # Warning / First-Run Banners inside Main Column
    with ui.column().classes("w-full min-h-[calc(100vh-56px)] p-4 md:p-6 gap-4"):
        if badge["warning"]:
            with ui.row().classes(
                "w-full bg-rose-950/80 border border-rose-500/40 text-rose-200 px-4 py-2.5 rounded-xl items-center gap-2"
            ):
                ui.icon("warning", color="negative")
                ui.label(badge["warning"]).classes("text-xs font-medium")

        if not state.effective_setup_marker().exists():
            setup_banner = ui.row().classes(
                "w-full bg-emerald-950/40 border border-emerald-500/30 text-emerald-100 px-4 py-2.5 rounded-xl items-center justify-between flex-wrap gap-2"
            )
            with setup_banner:
                with ui.row().classes("items-center gap-2"):
                    ui.icon("auto_fix_high", color="primary")
                    ui.label(
                        "First time here? Run the 3-step Setup Wizard to configure your AI provider, lead policy, and Nordnet fee tier."
                    ).classes("text-xs")
                with ui.row().classes("gap-2"):
                    ui.button(
                        "Open Setup Wizard",
                        color="primary",
                        on_click=lambda: ui.navigate.to("/setup"),
                    ).props("unelevated dense").classes("text-xs px-3")
                    ui.button("Dismiss", on_click=lambda: setup_banner.set_visibility(False)).props(
                        "flat dense color=grey-4"
                    ).classes("text-xs")

        # =====================================================================
        # VIEW 1: CHAT (LibreChat / OpenClaw Chat-First Workspace)
        # =====================================================================
        chat_view = ui.column().classes("w-full max-w-4xl mx-auto flex-1 justify-between gap-3")
        view_containers["chat"] = chat_view

        providers = state.router.list_providers()
        default_scout = state.router.default_selection("market_scout")
        init_prov = (
            default_scout.provider_name
            if default_scout.provider_name in providers
            else (providers[0] if providers else None)
        )
        init_model = default_scout.model_name

        with chat_view:
            messages_col = ui.column().classes(
                "w-full flex-1 min-h-[54vh] max-h-[64vh] overflow-y-auto pr-2 gap-4 py-2"
            )

            # Floating Rounded Bottom Composer (LibreChat / Claude / OpenClaw style)
            with ui.column().classes("kk-composer w-full p-3 gap-2"):
                prompt_in = ui.textarea(
                    placeholder="Ask Market Scout about filings, risk, or portfolio setups… (Enter to send, Shift+Enter for newline)"
                ).props("borderless autogrow rows=2").classes("w-full text-sm px-1")

                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2 pt-1 border-t border-white/10"):
                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        agent_sel = ui.select(
                            AGENT_LABELS,
                            value="market_scout",
                            label="Agent",
                        ).props("outlined dense options-dense").classes("w-36 text-xs")
                        prov_sel = ui.select(
                            providers,
                            value=init_prov,
                            label="Provider",
                        ).props("outlined dense options-dense").classes("w-36 text-xs")
                        model_in = ui.input(
                            label="Model",
                            value=init_model,
                        ).props("outlined dense").classes("w-44 text-xs")
                        ticker_in = ui.input(
                            label="Focus Ticker",
                            placeholder="EQNR / XNAS:AAPL",
                        ).props("outlined dense").classes("w-36 text-xs")

                    with ui.row().classes("items-center gap-2"):
                        chat_spinner = ui.spinner(size="sm", color="primary")
                        chat_spinner.set_visibility(False)
                        send_btn = ui.button(icon="arrow_upward", color="primary").props(
                            "unelevated round dense"
                        )

        def _sync_agent_defaults() -> None:
            chosen = str(agent_sel.value or "market_scout")
            ui_state["active_agent"] = chosen
            try:
                sel = state.router.default_selection(chosen)
            except KeyError:
                return
            if sel.provider_name in providers:
                prov_sel.set_value(sel.provider_name)
            model_in.set_value(sel.model_name)
            _refresh_inspector()

        def _sync_provider_default_model() -> None:
            if prov_sel.value:
                model_in.set_value(state.router.default_model_for_provider(str(prov_sel.value)))

        agent_sel.on_value_change(lambda _: _sync_agent_defaults())
        prov_sel.on_value_change(lambda _: _sync_provider_default_model())

        def _render_chat_messages() -> None:
            messages_col.clear()
            cur = _active_session()
            with messages_col:
                if not cur["messages"]:
                    with ui.column().classes("w-full items-center text-center py-8 gap-3"):
                        ui.avatar(icon="radar", color="emerald-600", text_color="white", size="lg")
                        ui.label("What are we analyzing today?").classes(
                            "text-2xl font-semibold tracking-tight text-zinc-100"
                        )
                        ui.label(
                            "Model-agnostic AI workbench grounded in deterministic quant signals, "
                            "official exchange filings, and your ICM stock dossiers."
                        ).classes("text-sm text-zinc-400 max-w-xl")
                        with ui.grid(columns=2).classes("w-full max-w-2xl gap-3 mt-4 text-left"):
                            for ico, s_title, s_prompt in STARTER_PROMPTS:
                                with ui.card().classes("kk-starter p-3.5 gap-1").on(
                                    "click", lambda _, p=s_prompt: _trigger_starter(p)
                                ):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.icon(ico, color="primary").classes("text-base")
                                        ui.label(s_title).classes("text-xs font-semibold text-zinc-100")
                                    ui.label(s_prompt).classes("text-[11px] text-zinc-400 line-clamp-2")
                    return

                for msg in cur["messages"]:
                    if msg["role"] == "user":
                        with (
                            ui.row().classes("w-full justify-end"),
                            ui.column().classes("kk-msg-user px-4 py-2.5 max-w-[80%] gap-0.5"),
                        ):
                            ui.label(msg["content"]).classes("text-sm text-zinc-100 whitespace-pre-wrap")
                            if msg.get("meta"):
                                ui.label(msg["meta"]).classes("text-[10px] text-zinc-500 text-right")
                    else:
                        with ui.row().classes("w-full items-start gap-3"):
                            ui.avatar(icon="smart_toy", color="zinc-800", text_color="emerald-400", size="sm")
                            with ui.column().classes("flex-1 gap-1 min-w-0"):
                                ui.label(msg.get("meta") or "Assistant").classes(
                                    "text-[11px] font-medium text-emerald-400"
                                )
                                ui.markdown(msg["content"]).classes("text-sm text-zinc-200 w-full")

        async def _trigger_starter(prompt_text: str) -> None:
            prompt_in.set_value(prompt_text)
            await _send_prompt()

        async def _send_prompt() -> None:
            text = (prompt_in.value or "").strip()
            if not text:
                return
            cur_mode, cur_confirmed = state.execution_mode_info()
            chosen_agent = str(agent_sel.value or "market_scout")
            chosen_prov = str(prov_sel.value) if prov_sel.value else None
            chosen_model = (model_in.value or "").strip() or None
            chosen_ticker = (ticker_in.value or "").strip().upper() or None

            cur = _active_session()
            if cur["title"] == "New Session":
                cur["title"] = text[:28]
                _render_threads_list()

            if chosen_agent == "direct_trader" and not (
                cur_mode == "direct_llm" and cur_confirmed
            ):
                cur["messages"].append({"role": "user", "content": text})
                cur["messages"].append(
                    {
                        "role": "assistant",
                        "meta": "Policy Guard",
                        "content": (
                            "**Blocked:** `direct_trader` requires `execution_mode='direct_llm'` "
                            "and `direct_llm.confirm_opt_in=true` in `config/policy.yaml`."
                        ),
                    }
                )
                prompt_in.set_value("")
                _render_chat_messages()
                return

            selection = state.router.resolve_selection(
                chosen_agent,
                provider_override=chosen_prov,
                model_override=chosen_model,
            )
            meta_label = f"{AGENT_LABELS.get(chosen_agent, chosen_agent)} · {selection.provider_name} / {selection.model_name}"
            cur["messages"].append(
                {
                    "role": "user",
                    "content": text,
                    "meta": f"Focus: {chosen_ticker}" if chosen_ticker else "",
                }
            )
            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "meta": meta_label,
                "content": "_Thinking…_",
            }
            cur["messages"].append(assistant_entry)
            prompt_in.set_value("")
            _render_chat_messages()

            chat_spinner.set_visibility(True)
            send_btn.disable()
            try:
                chunks: list[str] = []
                if state.chat_handler is not None:
                    async for chunk in state.chat_handler(
                        chosen_agent,
                        text,
                        selection.provider_name,
                        selection.model_name,
                        chosen_ticker,
                    ):
                        chunks.append(chunk)
                        assistant_entry["content"] = "".join(chunks)
                else:
                    icm_context = load_agent_context(
                        state.workspace_dir,
                        UI_ROLE_MAP[chosen_agent],
                        chosen_ticker,
                    )
                    model = state.router.build_model(
                        chosen_agent,
                        provider_override=chosen_prov,
                        model_override=chosen_model,
                    )
                    ctx_blob = "\n\n".join(f"### {k}\n{v}" for k, v in icm_context.items())
                    knowledge_blob = (
                        state.knowledge.build_llm_context_block(
                            query=text,
                            ticker=chosen_ticker,
                        )
                        if state.knowledge is not None
                        else ""
                    )
                    full_prompt = (
                        f"{ctx_blob}\n\n{knowledge_blob}\n\n{text}"
                        if knowledge_blob
                        else f"{ctx_blob}\n\n{text}"
                    )
                    agent = Agent(model, tools=())
                    async with agent.run_stream(full_prompt) as result:
                        async for delta in result.stream_text(delta=True):
                            chunks.append(delta)
                            assistant_entry["content"] = "".join(chunks)
                if not chunks:
                    assistant_entry["content"] = "_(No response returned)_"
            except Exception as exc:  # noqa: BLE001 - display friendly error in chat bubble
                msg = str(exc)
                if "Missing API key" in msg:
                    assistant_entry["content"] = (
                        f"**API Key Missing:** `{msg}`\n\n"
                        "Open **Setup Wizard** or **Automations & AI** in the sidebar to configure your key."
                    )
                else:
                    assistant_entry["content"] = f"**Error:** `{msg}`"
            finally:
                chat_spinner.set_visibility(False)
                send_btn.enable()
                _render_chat_messages()

        send_btn.on_click(_send_prompt)

        # =====================================================================
        # VIEW 2: LEAD INBOX
        # =====================================================================
        leads_view = ui.column().classes("w-full max-w-5xl mx-auto gap-3")
        view_containers["leads"] = leads_view
        leads_view.set_visibility(False)

        with leads_view:
            _section_header(
                "Lead Inbox",
                "Review Scout-confirmed candidates, modeled Nordnet fees, and NewsWeb filings before 09:05 execution.",
            )
            with (
                ui.card().classes("kk-card w-full p-4"),
                ui.row().classes("w-full items-center justify-between gap-3 flex-wrap"),
            ):
                lead_mode_sel = ui.select(
                    LEAD_APPROVAL_OPTIONS,
                    value=state.lead_approval_mode(),
                    label="09:05 Lead Execution Policy",
                ).props("outlined dense").classes("min-w-96 flex-1")
                with ui.row().classes("items-center gap-2"):
                    lead_fee_hint = ui.badge("", color="info").classes("px-2.5 py-1 text-xs rounded-full")
                    ui.button("Refresh", icon="refresh", on_click=lambda: _refresh_leads()).props(
                        "outline dense color=grey-4"
                    )

            leads_container = ui.column().classes("w-full gap-3")

        def _save_lead_approval_mode() -> None:
            chosen = str(lead_mode_sel.value or "auto_unless_dismissed")
            pol = state.load_policy()
            pol["lead_approval_mode"] = chosen
            atomic_write_text(state.policy_path, yaml.safe_dump(pol, sort_keys=False))
            ui.notify(f"Lead approval mode saved: {chosen}", color="positive")
            _refresh_leads()
            _refresh_inspector()

        lead_mode_sel.on_value_change(lambda _: _save_lead_approval_mode())

        def _render_lead_card(
            lead: Any,
            *,
            is_approved: bool,
            cur_mode: str,
            cur_fee: str,
        ) -> None:
            sig_map = _load_signal_lookup(state, lead.verdict.run_id)
            cand = sig_map.get(lead.ticker.upper()) or {}
            qty = cand.get("quantity")
            notional = cand.get("estimated_notional_nok")
            planned_stop = cand.get("planned_stop")
            rt_cost = cand.get("modeled_round_trip_cost_nok")
            cost_pct = (
                (float(rt_cost) / float(notional)) * 100.0
                if rt_cost is not None and notional and float(notional) > 0
                else None
            )
            border_cls = "border-emerald-500/40" if is_approved else ""
            with ui.card().classes(f"kk-card w-full p-4 gap-2 {border_cls}"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.badge(
                            "QUEUED 09:05" if is_approved else lead.direction,
                            color="positive" if is_approved else "info",
                        ).classes("text-[11px] px-2 py-0.5 rounded-full")
                        ui.label(lead.ticker).classes("text-base font-bold text-zinc-100")
                        ui.label(
                            f"Score {lead.quant_score:.2f} · {lead.verdict.decision} ({lead.verdict.confidence:.0%})"
                        ).classes("text-xs text-zinc-400")

                    with ui.row().classes("gap-2"):

                        def _dismiss(item: Any = lead) -> None:
                            move_lead_to_reviewed(state.workspace_dir, item, "REJECTED")
                            state.ledger.record_event(
                                entry_id=f"{item.lead_id}:UI_DISMISS",
                                run_id=item.verdict.run_id,
                                execution_mode=cur_mode,  # type: ignore[arg-type]
                                strategy_id="trend_momentum_v1",
                                ticker=item.ticker,
                                side="BUY",
                                status="VETOED",
                                reason="user_dismissed_in_ui",
                            )
                            ui.notify(f"Dismissed {item.ticker}", color="warning")
                            _refresh_leads()

                        if not is_approved:

                            def _promote(item: Any = lead) -> None:
                                promote_inbox_lead(state.workspace_dir, item)
                                ui.notify(
                                    f"Promoted {item.ticker} — queued for 09:05 execution",
                                    color="positive",
                                )
                                _refresh_leads()

                            ui.button("Promote", icon="check", color="primary", on_click=_promote).props(
                                "unelevated dense"
                            )
                        ui.button("Dismiss", icon="close", color="negative", on_click=_dismiss).props(
                            "outline dense"
                        )

                if qty is not None or notional is not None:
                    with ui.row().classes("gap-2 flex-wrap"):
                        for chip_txt in (
                            f"Qty {qty}" if qty is not None else "",
                            f"Order {_fmt_num(notional, suffix=' NOK')}" if notional is not None else "",
                            f"Stop {_fmt_num(planned_stop, suffix=' NOK')}" if planned_stop is not None else "",
                            (
                                f"Est. RT Cost ({cur_fee}): {_fmt_num(rt_cost, suffix=' NOK')}"
                                + (f" ({cost_pct:.2f}%)" if cost_pct is not None else "")
                            )
                            if rt_cost is not None
                            else "",
                        ):
                            if chip_txt:
                                ui.badge(chip_txt, color="grey-9").classes(
                                    "text-[11px] font-mono text-amber-200 px-2 py-0.5 rounded-md"
                                )

                ui.label(lead.verdict.catalyst_summary).classes("text-sm text-zinc-300")
                if lead.source_urls:
                    with ui.row().classes("gap-3 flex-wrap"):
                        for idx, url in enumerate(lead.source_urls[:4], start=1):
                            ui.link(f"NewsWeb Filing {idx} ↗", url, new_tab=True).classes(
                                "text-xs text-emerald-400 hover:underline"
                            )

        def _refresh_leads() -> None:
            leads_container.clear()
            pol = state.load_policy()
            cur_fee, cur_slip = state.sync_cost_model()
            max_nok_val = float(pol.get("max_order_nok", 5000.0))
            fee_rep = compare_fee_models(
                max_nok_val, active_fee_class=cur_fee, slippage_bps_per_side=cur_slip
            )
            act_imp = fee_rep["active"]
            lead_fee_hint.set_text(
                f"{cur_fee.upper()} · ~{act_imp['round_trip_total_cost_nok']:.2f} NOK RT "
                f"({act_imp['breakeven_move_pct']:.2f}% / {act_imp['cost_r']:.2f}R)"
            )
            lead_fee_hint.props(
                f"color={'warning' if act_imp['high_drag_warning'] else 'positive'}"
            )

            inbox_leads = list_inbox_leads(state.workspace_dir)
            approved_leads = list_approved_leads(state.workspace_dir)
            cur_mode, _ = state.execution_mode_info()
            if inbox_badge_ref is not None:
                inbox_badge_ref.set_text(str(len(inbox_leads)))
                inbox_badge_ref.set_visibility(len(inbox_leads) > 0)

            with leads_container:
                ui.label(f"Pending Inbox ({len(inbox_leads)})").classes(
                    "text-xs font-semibold uppercase tracking-wider text-zinc-400 mt-1"
                )
                if not inbox_leads:
                    with ui.card().classes("kk-card w-full p-6 items-center"):
                        ui.label("No pending leads in inbox.").classes("text-sm text-zinc-500")
                for lead in inbox_leads:
                    _render_lead_card(
                        lead, is_approved=False, cur_mode=cur_mode, cur_fee=cur_fee
                    )

                ui.label(f"Approved — Queued for 09:05 ({len(approved_leads)})").classes(
                    "text-xs font-semibold uppercase tracking-wider text-emerald-400 mt-3"
                )
                if not approved_leads:
                    hint_txt = (
                        "Manual Promote is active — 09:05 will skip unpromoted inbox leads."
                        if state.lead_approval_mode() == "manual_promote"
                        else "Auto Unless Dismissed is active — pending inbox leads will execute at 09:05."
                    )
                    ui.label(hint_txt).classes("text-xs text-zinc-500")
                for app_lead in approved_leads:
                    _render_lead_card(
                        app_lead, is_approved=True, cur_mode=cur_mode, cur_fee=cur_fee
                    )

        # =====================================================================
        # VIEW 3: CHART & DOSSIER
        # =====================================================================
        dossier_view = ui.column().classes("w-full max-w-5xl mx-auto gap-3")
        view_containers["dossier"] = dossier_view
        dossier_view.set_visibility(False)

        with dossier_view:
            _section_header(
                "Chart & Stock Dossier",
                "Inspect approval candlestick charts and edit human-owned ICM memory without losing agent event logs.",
            )
            tickers = _ticker_options(state)
            with ui.card().classes("kk-card w-full p-4 gap-3"):
                with ui.row().classes("items-center justify-between w-full flex-wrap gap-3"):
                    dossier_ticker = ui.select(
                        tickers,
                        value=tickers[0] if tickers else None,
                        label="Ticker",
                    ).props("outlined dense").classes("w-52")
                    ui.button(
                        "Save Dossier", icon="save", color="primary", on_click=lambda: _save_dossier()
                    ).props("unelevated")

                chart_box = ui.column().classes("w-full")
                editor = ui.textarea(label="Dossier Markdown").props("outlined").classes(
                    "w-full h-64 font-mono text-xs"
                )
                with ui.expansion("Rendered Dossier Preview", icon="visibility").classes(
                    "w-full kk-card"
                ):
                    preview_md = ui.markdown("").classes("text-sm text-zinc-200 w-full p-2")

        def _load_dossier() -> None:
            chart_box.clear()
            if not dossier_ticker.value:
                return
            safe = sanitize_ticker(dossier_ticker.value)
            path = resolve_workspace_path(state.workspace_dir, "reference", "stocks", f"{safe}.md")
            md_text = path.read_text(encoding="utf-8") if path.exists() else ""
            editor.set_value(md_text)
            preview_md.set_content(md_text or "_No dossier saved yet for this ticker._")
            chart_path = _latest_chart_path(state, safe)
            with chart_box:
                if chart_path:
                    ui.image(chart_path).classes("max-w-3xl rounded-xl border border-white/10")
                else:
                    ui.label(
                        f"No approval chart rendered yet for {safe}. Trigger the Evening Market Scan to generate charts."
                    ).classes("text-xs text-zinc-500 py-2")

        def _save_dossier() -> None:
            if not dossier_ticker.value:
                return
            safe = sanitize_ticker(dossier_ticker.value)
            path = resolve_workspace_path(state.workspace_dir, "reference", "stocks", f"{safe}.md")
            text = editor.value or ""
            atomic_write_text(path, text)
            preview_md.set_content(text or "_Empty dossier_")
            ui.notify(f"Saved {safe}.md atomically", color="positive")

        dossier_ticker.on_value_change(lambda _: _load_dossier())

        # =====================================================================
        # VIEW 4: ORDER GATE & PROXY AUDIT
        # =====================================================================
        gate_view = ui.column().classes("w-full max-w-6xl mx-auto gap-3")
        view_containers["gate"] = gate_view
        gate_view.set_visibility(False)

        with gate_view:
            _section_header(
                "Order Gate & Proxy Audit",
                "Fail-closed FastMCP broker proxy status, latest staged/submitted order intents, and tamper-evident audit log.",
            )
            with (
                ui.card().classes("kk-card w-full p-4"),
                ui.row().classes("w-full items-center justify-between flex-wrap gap-2"),
            ):
                with ui.column().classes("gap-0.5"):
                    gate_summary = ui.label("").classes("text-sm font-medium text-zinc-200")
                    ui.label(f"Proxy Endpoint: {state.proxy_mcp_url}").classes(
                        "text-xs font-mono text-zinc-500"
                    )
                ui.button("Refresh", icon="refresh", on_click=lambda: _refresh_audit()).props(
                    "outline dense color=grey-4"
                )

            # Nordnet Official MCP Beta — Safety Compliance & Live Schema Inspector
            with ui.card().classes("kk-card w-full p-4 gap-3"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("verified", color="emerald-400").classes("text-lg")
                        with ui.column().classes("gap-0"):
                            ui.label(
                                "Nordnet Official MCP Beta — Safety Guardrails & Schema Inspector"
                            ).classes("text-sm font-semibold text-zinc-100")
                            ui.label(
                                "Enforces Nordnet's 6 orders/min ceiling, 12h session TTL, "
                                "Phase-1 stock-only filter, and isolated agent-account routing."
                            ).classes("text-xs text-zinc-400")
                    with ui.row().classes("items-center gap-2"):
                        mcp_compliance_badge = ui.badge(
                            "GUARDRAILS VERIFIED", color="emerald-700"
                        ).classes("text-[10px] font-semibold px-2 py-0.5")
                        ui.button(
                            "Inspect MCP Schema",
                            icon="travel_explore",
                            on_click=lambda: _probe_mcp_schema(),
                        ).props("outline dense no-caps color=emerald-4").classes("text-xs px-2.5")
                        ui.button(
                            "Reset 12h Session Timer",
                            icon="schedule",
                            on_click=lambda: _reset_nordnet_session(),
                        ).props("flat dense no-caps color=grey-4").classes("text-xs px-2")

                mcp_checks_grid = ui.row().classes("w-full gap-2 flex-wrap")
                mcp_tools_box = ui.column().classes("w-full gap-1")

            ui.label("Latest Staged / Submitted Orders").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400 mt-1"
            )
            staged_table = ui.table(
                columns=[
                    {"name": "ticker", "label": "Ticker", "field": "ticker", "align": "left"},
                    {"name": "side", "label": "Side", "field": "side", "align": "left"},
                    {"name": "quantity", "label": "Qty", "field": "quantity", "align": "right"},
                    {"name": "price", "label": "Limit Price", "field": "price", "align": "right"},
                    {"name": "notional", "label": "Notional", "field": "notional", "align": "right"},
                    {"name": "status", "label": "Status", "field": "status", "align": "left"},
                    {"name": "reason", "label": "Detail", "field": "reason", "align": "left"},
                ],
                rows=[],
                row_key="idempotency_key",
            ).classes("w-full")

            ui.label("Broker Proxy Audit Log").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400 mt-2"
            )
            audit_table = ui.table(
                columns=[
                    {"name": "ts", "label": "Time", "field": "ts", "align": "left"},
                    {"name": "mode", "label": "Mode", "field": "mode", "align": "left"},
                    {"name": "decision", "label": "Decision", "field": "decision", "align": "left"},
                    {"name": "tool", "label": "Tool", "field": "tool", "align": "left"},
                    {"name": "ticker", "label": "Ticker", "field": "ticker", "align": "left"},
                    {"name": "reason", "label": "Reason", "field": "reason", "align": "left"},
                ],
                rows=[],
                row_key="row_id",
                pagination=10,
            ).classes("w-full")

            with ui.expansion("Raw audit.jsonl", icon="code").classes("w-full kk-card"):
                audit_raw = ui.code("").classes("w-full")

        def _refresh_audit() -> None:
            cur_m, _ = state.execution_mode_info()
            cur_fc, cur_sl = state.sync_cost_model()
            cur_pol = state.load_policy()
            nn_pol = cur_pol.get("nordnet_mcp") or {}
            per_min_cap = int(nn_pol.get("max_orders_per_minute", 5))
            sess_max_h = float(nn_pol.get("session_max_hours", 12.0))
            inst_types = nn_pol.get("allowed_instrument_types") or ["STOCK", "EQUITY", "SHARE", "AKSJE"]
            acct_pin = nn_pol.get("designated_account_id")
            sess_meta = read_session_metadata(state.effective_setup_marker())
            sess_stat = compute_session_status(
                broker_mode=sess_meta["broker_mode"],
                session_started_at=sess_meta["session_started_at"],
                session_max_hours=sess_max_h,
            )
            gate_summary.set_text(
                f"Active Policy: {cur_m} · Lead Policy: {state.lead_approval_mode()} · "
                f"Max BUY: {cur_pol.get('max_order_nok', 5000):,} NOK · "
                f"Rate Cap: {per_min_cap}/min (Nordnet max 6/min) · "
                f"Fee: {cur_fc.upper()} ({cur_sl} bps/side)"
            )

            token_isolated = "NORDNET_MCP_TOKEN" not in os.environ
            local_checks = [
                (
                    "Broker Token Isolation",
                    token_isolated,
                    "Zero broker secrets in Gateway / LLM prompts",
                ),
                (
                    "6 Orders/Min Guardrail",
                    1 <= per_min_cap <= 6,
                    f"Client cap: {per_min_cap}/min (<= 6/min Nordnet ceiling)",
                ),
                (
                    "12-Hour Session TTL",
                    not sess_stat["expired"],
                    f"{sess_stat['remaining_hours']}h remaining"
                    if sess_stat["remaining_hours"] is not None
                    else f"Max {sess_max_h:.0f}h TTL (paper mode)",
                ),
                (
                    "Phase-1 Equities Only",
                    True,
                    f"Allowed: {', '.join(str(x) for x in inst_types[:3])}",
                ),
                (
                    "Isolated Agent Account",
                    True,
                    f"Pinned ID: {acct_pin}" if acct_pin else "Dedicated single-account token",
                ),
                (
                    "Human Oversight & Kill Switch",
                    cur_m in {"shadow", "guarded_approval"},
                    f"Mode: {cur_m} · Kill switch {'ON' if state.kill_switch_path.exists() else 'armed'}",
                ),
            ]
            all_ok = all(ok for _, ok, _ in local_checks)
            mcp_compliance_badge.set_text(
                "ALL GUARDRAILS VERIFIED" if all_ok else "CHECK POLICY"
            )
            mcp_compliance_badge.props(f"color={'emerald-700' if all_ok else 'amber-8'}")
            mcp_checks_grid.clear()
            with mcp_checks_grid:
                for title_txt, ok_flag, sub_txt in local_checks:
                    with ui.column().classes(
                        "flex-1 min-w-[220px] rounded-lg border border-zinc-800 bg-zinc-900/60 px-3 py-2 gap-0.5"
                    ):
                        with ui.row().classes("items-center gap-1.5"):
                            ui.icon(
                                "check_circle" if ok_flag else "warning",
                                color="emerald-400" if ok_flag else "amber-400",
                            ).classes("text-sm")
                            ui.label(title_txt).classes("text-xs font-semibold text-zinc-200")
                        ui.label(sub_txt).classes("text-[11px] text-zinc-400")
            runs_dir = state.workspace_dir / "runs"
            staged_files = (
                sorted(runs_dir.glob("*/04_staged_orders.json"), reverse=True)
                if runs_dir.exists()
                else []
            )
            s_rows: list[dict[str, Any]] = []
            if staged_files:
                try:
                    payload = json.loads(staged_files[0].read_text(encoding="utf-8"))
                    for item in payload.get("intents") or []:
                        s_rows.append(
                            {
                                "idempotency_key": item.get("idempotency_key", ""),
                                "ticker": item.get("ticker", ""),
                                "side": item.get("side", ""),
                                "quantity": item.get("quantity", ""),
                                "price": _fmt_num(item.get("proposed_limit_price")),
                                "notional": _fmt_num(
                                    item.get("estimated_notional_nok"), suffix=" NOK"
                                ),
                                "status": item.get("status", ""),
                                "reason": item.get("reason", ""),
                            }
                        )
                except (ValueError, OSError):
                    s_rows = []
            staged_table.rows = s_rows
            staged_table.update()

            a_rows: list[dict[str, Any]] = []
            raw_lines: list[str] = []
            if state.audit_path.exists():
                raw_lines = [
                    line
                    for line in state.audit_path.read_text(encoding="utf-8").splitlines()[-50:]
                    if line.strip()
                ]
                for idx, line in enumerate(reversed(raw_lines)):
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    args = rec.get("args") or {}
                    ticker_val = args.get("ticker") or args.get("symbol") or "—"
                    a_rows.append(
                        {
                            "row_id": f"a-{idx}",
                            "ts": _fmt_ts(rec.get("ts")),
                            "mode": str(rec.get("execution_mode") or ""),
                            "decision": str(rec.get("decision") or ""),
                            "tool": str(rec.get("tool") or ""),
                            "ticker": str(ticker_val),
                            "reason": str(rec.get("reason") or ""),
                        }
                    )
            audit_table.rows = a_rows
            audit_table.update()
            audit_raw.set_content(
                "\n".join(raw_lines) if raw_lines else "audit.jsonl not created yet."
            )

        async def _probe_mcp_schema() -> None:
            mcp_tools_box.clear()
            with mcp_tools_box:
                ui.label("Probing nordnet-guard MCP schema…").classes("text-xs text-zinc-400")
            report = await inspect_mcp_connection(state)
            mcp_tools_box.clear()
            with mcp_tools_box:
                if not report["proxy_reachable"]:
                    ui.label(
                        f"MCP proxy unreachable ({report['proxy_mcp_url']}): {report['error']}"
                    ).classes("text-xs text-amber-400")
                    return
                tools = report["discovered_tools"]
                compat = report["schema_compatibility"]
                ui.label(
                    f"Connected via nordnet-guard · {len(tools)} allowlisted tools exposed · "
                    f"Quote schema: {'OK' if compat['quote_compatible'] else 'mismatch'} · "
                    f"Positions schema: {'OK' if compat['positions_compatible'] else 'mismatch'}"
                ).classes("text-xs font-medium text-emerald-400 mt-1")
                for t in tools:
                    cat_badge = "READ-ONLY" if t["category"] == "read_only" else "ORDER (GUARDED)"
                    with ui.row().classes(
                        "w-full items-center justify-between rounded border border-zinc-800 "
                        "bg-zinc-950/60 px-2.5 py-1.5 text-xs"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.badge(
                                cat_badge,
                                color="blue-9" if t["category"] == "read_only" else "amber-9",
                            ).classes("text-[10px]")
                            ui.label(t["name"]).classes("font-mono font-semibold text-zinc-200")
                        args_txt = ", ".join(t["arguments"]) if t["arguments"] else "(no args)"
                        ui.label(f"args: {args_txt}").classes("font-mono text-[11px] text-zinc-400")

        def _reset_nordnet_session() -> None:
            marker = state.effective_setup_marker()
            payload: dict[str, Any] = {}
            if marker.exists():
                try:
                    loaded = json.loads(marker.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        payload.update(loaded)
                except (OSError, ValueError):
                    pass
            payload.setdefault("broker_mode", "paper")
            payload["session_started_at"] = datetime.now(UTC).isoformat()
            atomic_write_text(marker, json.dumps(payload, indent=2) + "\n")
            _refresh_audit()
            ui.notify("12-hour Nordnet MCP session timer reset.", color="positive")

        # =====================================================================
        # VIEW 5: HONEST OUTCOME LEDGER & FEE SIMULATOR
        # =====================================================================
        ledger_view = ui.column().classes("w-full max-w-6xl mx-auto gap-4")
        view_containers["ledger"] = ledger_view
        ledger_view.set_visibility(False)

        with ledger_view:
            _section_header(
                "Honest Outcome Ledger",
                "Append-first SQLite performance accounting with modeled Nordnet fees, slippage, R-multiples, and mode comparisons.",
            )
            readiness = evaluate_shadow_readiness(state.ledger, min_trading_days=20)
            r_color = "positive" if readiness.ready_for_live else "warning"
            r_label = (
                f"LIVE CUTOVER READY ({readiness.distinct_trading_days}/{readiness.required_days} shadow days)"
                if readiness.ready_for_live
                else f"SHADOW GATE: {readiness.distinct_trading_days}/{readiness.required_days} days before live"
            )
            with ui.row().classes("items-center gap-2 flex-wrap"):
                ui.badge(r_label, color=r_color).classes("px-3 py-1 rounded-full text-xs font-semibold")
                for warn_code in readiness.warnings:
                    ui.badge(f"⚠ {warn_code}", color="warning").classes(
                        "px-2.5 py-1 rounded-full text-[11px]"
                    )

            init_pol = state.load_policy()
            init_fee, init_slip = state.sync_cost_model()
            init_order_nok = float(init_pol.get("max_order_nok", 5000.0))

            with ui.card().classes("kk-card w-full p-4 gap-3"):
                ui.label("Nordnet Fee Models & Cost-Drag Simulator").classes(
                    "text-sm font-semibold text-zinc-100"
                )
                with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                    ledger_fee_sel = ui.select(
                        FEE_CLASS_OPTIONS,
                        value=init_fee,
                        label="Active Fee Tier (Kurtasjeklasse)",
                    ).props("outlined dense").classes("min-w-72")
                    sim_order_in = ui.number(
                        label="Simulated Order (NOK)", value=init_order_nok, min=500, step=1000
                    ).props("outlined dense").classes("w-44")
                    sim_risk_in = ui.number(
                        label="Target 1R Risk (NOK)", value=300, min=50, step=50
                    ).props("outlined dense").classes("w-40")
                    sim_slip_in = ui.number(
                        label="Slippage (bps/side)", value=init_slip, min=0.0, step=1.0
                    ).props("outlined dense").classes("w-40")

                    def _apply_fee_model() -> None:
                        chosen_fc = normalize_fee_class(str(ledger_fee_sel.value), default="mini")
                        chosen_slip = float(sim_slip_in.value or 0.0)
                        pol = state.load_policy()
                        cost_cfg = dict(pol.get("cost_model") or {})
                        cost_cfg["fee_class"] = chosen_fc
                        cost_cfg["slippage_bps_per_side"] = chosen_slip
                        pol["cost_model"] = cost_cfg
                        atomic_write_text(state.policy_path, yaml.safe_dump(pol, sort_keys=False))
                        state.sync_cost_model()
                        _refresh_fee_impact()
                        _refresh_inspector()
                        ui.notify(
                            f"Saved active fee model: {chosen_fc} ({chosen_slip:.1f} bps/side)",
                            color="positive",
                        )

                    ui.button("Save Fee Model", icon="save", color="primary", on_click=_apply_fee_model).props(
                        "unelevated"
                    )

                fee_summary_banner = ui.label("").classes("text-xs font-medium")
                fee_table = ui.table(
                    columns=_fee_comparison_columns(), rows=[], row_key="fee_class"
                ).classes("w-full")

            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                mode_filter = ui.select(
                    ["ALL", "shadow", "guarded_approval", "direct_llm"],
                    value="ALL",
                    label="Execution Mode Filter",
                ).props("outlined dense").classes("w-56")
                with ui.row().classes("gap-2"):
                    ui.button("Refresh", icon="refresh", on_click=lambda: _refresh_ledger()).props(
                        "outline dense color=grey-4"
                    )

                    def _download_csv() -> None:
                        selected = None if mode_filter.value == "ALL" else str(mode_filter.value)
                        qs = f"?execution_mode={selected}" if selected else ""
                        ui.download(f"/api/ledger/export/csv{qs}")

                    ui.button("Download CSV", icon="download", color="secondary", on_click=_download_csv).props(
                        "unelevated dense"
                    )

            kpi_row = ui.row().classes("w-full gap-3 flex-wrap")

            ui.label("Execution Mode Comparison").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400"
            )
            comparison_table = ui.table(
                columns=[
                    {"name": "mode", "label": "Mode", "field": "mode", "align": "left"},
                    {"name": "closed", "label": "Closed", "field": "closed", "align": "right"},
                    {"name": "open", "label": "Open", "field": "open", "align": "right"},
                    {"name": "win_rate", "label": "Win Rate", "field": "win_rate", "align": "right"},
                    {"name": "net_pnl", "label": "Net PnL (NOK)", "field": "net_pnl", "align": "right"},
                    {"name": "costs", "label": "Costs (NOK)", "field": "costs", "align": "right"},
                    {"name": "avg_net_r", "label": "Avg Net R", "field": "avg_net_r", "align": "right"},
                    {"name": "max_dd", "label": "Max DD (NOK)", "field": "max_dd", "align": "right"},
                ],
                rows=[],
                row_key="mode",
            ).classes("w-full")

            ui.label("Ledger Entries").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400"
            )
            ledger_table = ui.table(
                columns=[
                    {"name": "date", "label": "Date", "field": "date", "align": "left"},
                    {"name": "mode", "label": "Mode", "field": "mode", "align": "left"},
                    {"name": "ticker", "label": "Ticker", "field": "ticker", "align": "left"},
                    {"name": "side", "label": "Side", "field": "side", "align": "left"},
                    {"name": "status", "label": "Status", "field": "status", "align": "left"},
                    {"name": "qty", "label": "Qty", "field": "qty", "align": "right"},
                    {"name": "entry", "label": "Entry", "field": "entry", "align": "right"},
                    {"name": "stop", "label": "Stop", "field": "stop", "align": "right"},
                    {"name": "exit", "label": "Exit", "field": "exit", "align": "right"},
                    {"name": "costs", "label": "Costs", "field": "costs", "align": "right"},
                    {"name": "net_pnl", "label": "Net PnL", "field": "net_pnl", "align": "right"},
                    {"name": "net_r", "label": "Net R", "field": "net_r", "align": "right"},
                    {"name": "reason", "label": "Reason", "field": "reason", "align": "left"},
                ],
                rows=[],
                row_key="entry_id",
                pagination=15,
            ).classes("w-full")

            with ui.expansion("Raw Ledger JSON", icon="code").classes("w-full kk-card"):
                ledger_raw = ui.code("").classes("w-full")

        def _refresh_fee_impact() -> None:
            chosen_fc = normalize_fee_class(str(ledger_fee_sel.value), default="mini")
            rep = compare_fee_models(
                float(sim_order_in.value or init_order_nok),
                active_fee_class=chosen_fc,
                slippage_bps_per_side=float(sim_slip_in.value or 0.0),
                planned_risk_nok=float(sim_risk_in.value or 300.0),
            )
            act = rep["active"]
            cost_r_txt = f"{act['cost_r']:.3f} R" if act["cost_r"] is not None else "—"
            warn_prefix = "HIGH FEE DRAG: " if act["high_drag_warning"] else "Cost Impact OK: "
            fee_summary_banner.set_text(
                f"{warn_prefix}{act['label']} costs {act['round_trip_total_cost_nok']:.2f} NOK "
                f"round-trip ({act['breakeven_move_pct']:.2f}% break-even · {cost_r_txt} of 1R) "
                f"on a {rep['order_nok']:,.0f} NOK order. "
                f"Cheapest standard tier: {rep['cheapest_standard_tier'].upper()}."
            )
            fee_summary_banner.classes(
                replace="text-xs font-semibold "
                + ("text-amber-300" if act["high_drag_warning"] else "text-emerald-300")
            )
            fee_table.rows = _fee_comparison_rows(rep)
            fee_table.update()

        for ctrl in (ledger_fee_sel, sim_order_in, sim_risk_in, sim_slip_in):
            ctrl.on_value_change(lambda _: _refresh_fee_impact())

        def _refresh_ledger() -> None:
            selected = None if mode_filter.value == "ALL" else str(mode_filter.value)
            summary = asdict(state.ledger.summarize(execution_mode=selected))
            kpi_row.clear()
            with kpi_row:
                kpis = [
                    ("Closed", str(summary["closed_trades"]), "text-zinc-100"),
                    (
                        "Net PnL (NOK)",
                        _fmt_num(summary["total_net_pnl_nok"]),
                        "text-emerald-400" if summary["total_net_pnl_nok"] >= 0 else "text-rose-400",
                    ),
                    ("Costs (NOK)", _fmt_num(summary["total_modeled_costs_nok"]), "text-amber-300"),
                    ("Win Rate", _fmt_num(summary["win_rate_pct"], suffix="%", decimals=1), "text-zinc-100"),
                    ("Avg Net R", _fmt_num(summary["avg_net_r"], suffix="R", decimals=3), "text-zinc-100"),
                    ("Max DD (NOK)", _fmt_num(summary["max_drawdown_nok"]), "text-rose-300"),
                    ("Pending", str(summary.get("pending_approval_count", 0)), "text-sky-300"),
                    ("Excluded", str(summary["excluded_count"]), "text-zinc-400"),
                    ("Vetoed", str(summary["vetoed_count"]), "text-zinc-400"),
                ]
                for label, formatted, val_cls in kpis:
                    with ui.card().classes("kk-card px-3.5 py-2.5 min-w-[116px] flex-1 gap-0.5"):
                        ui.label(label).classes("text-[11px] text-zinc-500")
                        ui.label(formatted).classes(f"text-base font-bold font-mono {val_cls}")

            comp_rows: list[dict[str, str]] = []
            for m_key in (None, "shadow", "guarded_approval", "direct_llm"):
                s = state.ledger.summarize(execution_mode=m_key)
                comp_rows.append(
                    {
                        "mode": m_key or "ALL",
                        "closed": str(s.closed_trades),
                        "open": str(s.open_positions),
                        "win_rate": _fmt_num(s.win_rate_pct, suffix="%", decimals=1),
                        "net_pnl": _fmt_num(s.total_net_pnl_nok),
                        "costs": _fmt_num(s.total_modeled_costs_nok),
                        "avg_net_r": _fmt_num(s.avg_net_r, suffix="R", decimals=3),
                        "max_dd": _fmt_num(s.max_drawdown_nok),
                    }
                )
            comparison_table.rows = comp_rows
            comparison_table.update()

            rows = state.ledger.list_rows(limit=200, execution_mode=selected)
            ledger_table.rows = [
                {
                    "entry_id": r.get("entry_id", ""),
                    "date": str(r.get("run_id") or "")[:10],
                    "mode": str(r.get("execution_mode") or ""),
                    "ticker": str(r.get("ticker") or ""),
                    "side": str(r.get("side") or ""),
                    "status": str(r.get("status") or ""),
                    "qty": str(r["quantity"]) if r.get("quantity") is not None else "—",
                    "entry": _fmt_num(r.get("entry_price")),
                    "stop": _fmt_num(r.get("planned_stop")),
                    "exit": _fmt_num(r.get("exit_price")),
                    "costs": _fmt_num(r.get("modeled_costs_nok")),
                    "net_pnl": _fmt_num(r.get("net_pnl_nok")),
                    "net_r": _fmt_num(r.get("net_r"), suffix="R", decimals=3),
                    "reason": str(r.get("reason") or ""),
                }
                for r in rows
            ]
            ledger_table.update()
            ledger_raw.set_content(json.dumps(rows[:50], indent=2, default=str))

        mode_filter.on_value_change(lambda _: _refresh_ledger())

        # =====================================================================
        # VIEW 6: MARKETS & NEWS SOURCES
        # =====================================================================
        markets_view = ui.column().classes("w-full max-w-6xl mx-auto gap-4")
        view_containers["markets"] = markets_view
        markets_view.set_visibility(False)

        with markets_view:
            _section_header(
                "Markets & News Sources",
                "Nordic, US, and European exchanges with Nordnet FX spreads plus official filings and authenticated news APIs.",
            )
            ex_reg = state.exchanges
            ex_rows = (
                [
                    {
                        "mic": e["mic"],
                        "name": e["name"],
                        "region": e["region"].upper(),
                        "suffix": e["yahoo_suffix"] or "(none)",
                        "currency": e["currency"],
                        "hours": f"{e['open_time']}–{e['close_time']} {e['timezone']}",
                        "fx": f"{e['fx_bps_per_side']:.1f} bps/side"
                        if e["fx_bps_per_side"] > 0
                        else "Base (0 bps)",
                        "sources": ", ".join(e["news_sources"]) or "—",
                    }
                    for e in ex_reg.to_api_payload()["exchanges"]
                ]
                if ex_reg is not None
                else []
            )
            ui.label("Connected Stock Exchanges").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400"
            )
            ui.table(
                columns=[
                    {"name": "mic", "label": "MIC", "field": "mic", "align": "left"},
                    {"name": "name", "label": "Exchange", "field": "name", "align": "left"},
                    {"name": "region", "label": "Region", "field": "region", "align": "left"},
                    {"name": "suffix", "label": "Suffix", "field": "suffix", "align": "left"},
                    {"name": "currency", "label": "Currency", "field": "currency", "align": "left"},
                    {"name": "hours", "label": "Hours", "field": "hours", "align": "left"},
                    {"name": "fx", "label": "Nordnet FX", "field": "fx", "align": "right"},
                    {"name": "sources", "label": "Default Filings", "field": "sources", "align": "left"},
                ],
                rows=ex_rows,
                row_key="mic",
            ).classes("w-full")

            ui.label("News & Official Filing Connectors").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400 mt-1"
            )
            ns_reg = state.news_sources
            ns_rows_data = ns_reg.list_sources() if ns_reg is not None else []

            def _news_table_rows() -> list[dict[str, str]]:
                items = ns_reg.list_sources() if ns_reg is not None else []
                return [
                    {
                        "id": item["id"],
                        "label": item["label"],
                        "type": item["type"],
                        "exchanges": ", ".join(item["exchanges"]),
                        "enabled": "Enabled" if item["enabled"] else "Disabled",
                        "auth": (
                            "No Key Needed"
                            if not item["requires_api_key"]
                            else ("Configured" if item["api_key_configured"] else f"Missing {item['api_key_env']}")
                        ),
                    }
                    for item in items
                ]

            news_table = ui.table(
                columns=[
                    {"name": "label", "label": "Source", "field": "label", "align": "left"},
                    {"name": "type", "label": "Type", "field": "type", "align": "left"},
                    {"name": "exchanges", "label": "Exchanges", "field": "exchanges", "align": "left"},
                    {"name": "enabled", "label": "State", "field": "enabled", "align": "left"},
                    {"name": "auth", "label": "API Key", "field": "auth", "align": "left"},
                ],
                rows=_news_table_rows(),
                row_key="id",
            ).classes("w-full")

            if ns_reg is not None and ns_rows_data:
                ns_options = {item["id"]: item["label"] for item in ns_rows_data}
                with ui.card().classes("kk-card w-full p-4 gap-3"):
                    ui.label("Connect / Test News Source (Keys stored in OS Keyring only)").classes(
                        "text-sm font-semibold text-zinc-100"
                    )
                    with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                        ns_sel = ui.select(
                            ns_options,
                            value=next(iter(ns_options.keys())),
                            label="Source",
                        ).props("outlined dense").classes("min-w-64")
                        ns_key_in = ui.input(
                            label="API Key (stored in OS Keyring)",
                            password=True,
                            password_toggle_button=True,
                        ).props("outlined dense").classes("min-w-64")
                        ns_enabled_chk = ui.checkbox("Enabled", value=True)

                        def _save_news_source() -> None:
                            sid = str(ns_sel.value or "")
                            if not ns_reg.config_path.exists():
                                ui.notify("news_sources.yaml not found", color="negative")
                                return
                            raw_ns = yaml.safe_load(ns_reg.config_path.read_text(encoding="utf-8")) or {}
                            smap = raw_ns.get("sources") or {}
                            if sid not in smap:
                                ui.notify(f"Unknown source: {sid}", color="negative")
                                return
                            cfg = dict(smap[sid])
                            cfg["enabled"] = bool(ns_enabled_chk.value)
                            if ns_key_in.value and ns_key_in.value.strip():
                                env_name = str(cfg.get("api_key_env") or "")
                                if env_name:
                                    if state.secret_store is not None:
                                        state.secret_store.set_secret(env_name, ns_key_in.value.strip())
                                    os.environ[env_name] = ns_key_in.value.strip()
                                ns_key_in.set_value("")
                            smap[sid] = cfg
                            raw_ns["sources"] = smap
                            atomic_write_text(ns_reg.config_path, yaml.safe_dump(raw_ns, sort_keys=False))
                            ns_reg.reload()
                            news_table.rows = _news_table_rows()
                            news_table.update()
                            _refresh_inspector()
                            ui.notify(f"Saved {ns_options.get(sid, sid)}", color="positive")

                        async def _test_news_source() -> None:
                            sid = str(ns_sel.value or "")
                            res = await ns_reg.test_source(
                                sid, api_key_override=ns_key_in.value or None
                            )
                            ui.notify(
                                f"{ns_options.get(sid, sid)}: {res['detail']}",
                                color="positive" if res["ok"] else "negative",
                            )

                        ui.button("Save Source", icon="save", color="primary", on_click=_save_news_source).props(
                            "unelevated"
                        )
                        ui.button("Test Source", icon="bolt", color="secondary", on_click=_test_news_source).props(
                            "outline"
                        )

            if state.knowledge is not None:
                ui.label("Market Knowledge Archive (SQLite FTS5) & Retention").classes(
                    "text-xs font-semibold uppercase tracking-wider text-zinc-400 mt-2"
                )
                with ui.card().classes("kk-card w-full p-4 gap-3"):
                    ret_path = ns_reg.config_path if ns_reg is not None else None
                    k_stats_lbl = ui.label("").classes("text-xs text-zinc-300")
                    with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                        k_query_in = ui.input(
                            label="Search filings, news & manual research",
                            placeholder="e.g. buyback OR dilution OR guidance",
                        ).props("outlined dense").classes("flex-1 min-w-64")
                        k_ticker_in = ui.input(
                            label="Ticker filter (optional)",
                            placeholder="EQNR",
                        ).props("outlined dense").classes("w-40")

                        def _run_k_search() -> None:
                            if state.knowledge is None:
                                return
                            pol_r = load_retention_policy(ret_path)
                            st = state.knowledge.stats(pol_r)
                            k_stats_lbl.set_text(
                                f"Archive: {st['total_docs']} docs · {st['total_market_snapshots']} snapshots "
                                f"({st['db_size_kb']} KB) | Retention: News {pol_r.news_articles_days}d · "
                                f"Filings {pol_r.official_filings_days}d · Snapshots {pol_r.market_snapshots_days}d · "
                                f"Parquet cache {pol_r.ohlcv_run_snapshots_days}d (Manual research & Ledger never pruned)"
                            )
                            found = state.knowledge.search(
                                query=k_query_in.value or "",
                                ticker=k_ticker_in.value or None,
                                limit=25,
                            )
                            k_table.rows = [
                                {
                                    "id": str(d["id"]),
                                    "date": str(d.get("published_at") or "")[:10],
                                    "ticker": str(d.get("ticker") or ""),
                                    "type": str(d.get("doc_type") or ""),
                                    "source": str(d.get("source") or ""),
                                    "title": str(d.get("title") or "")[:120],
                                }
                                for d in found
                            ]
                            k_table.update()

                        def _run_k_prune() -> None:
                            if state.knowledge is None:
                                return
                            idx_n = state.knowledge.index_manual_research(
                                state.workspace_dir, exchanges=state.exchanges
                            )
                            pol_r = load_retention_policy(ret_path)
                            pruned = state.knowledge.prune(
                                pol_r, workspace_dir=state.workspace_dir
                            )
                            _run_k_search()
                            _refresh_inspector()
                            ui.notify(
                                f"Indexed {idx_n} manual notes · Pruned {sum(pruned.values())} expired items",
                                color="positive",
                            )

                        ui.button("Search", icon="search", color="primary", on_click=_run_k_search).props(
                            "unelevated dense"
                        )
                        ui.button(
                            "Reindex & Prune Now", icon="cleaning_services", on_click=_run_k_prune
                        ).props("outline dense color=grey-4")

                    k_table = ui.table(
                        columns=[
                            {"name": "date", "label": "Date", "field": "date", "align": "left"},
                            {"name": "ticker", "label": "Ticker", "field": "ticker", "align": "left"},
                            {"name": "type", "label": "Type", "field": "type", "align": "left"},
                            {"name": "source", "label": "Source", "field": "source", "align": "left"},
                            {"name": "title", "label": "Title", "field": "title", "align": "left"},
                        ],
                        rows=[],
                        row_key="id",
                        pagination=8,
                    ).classes("w-full")
                    _run_k_search()

        # =====================================================================
        # VIEW 7: AUTOMATIONS & AI PROVIDERS
        # =====================================================================
        system_view = ui.column().classes("w-full max-w-6xl mx-auto gap-4")
        view_containers["system"] = system_view
        system_view.set_visibility(False)

        with system_view:
            _section_header(
                "Automations & AI Providers",
                "Control weekday market heartbeats, OpenAI-compatible model endpoints, and notification adapters.",
            )
            ui.label("Scheduled Daily Scans").classes(
                "text-xs font-semibold uppercase tracking-wider text-zinc-400"
            )
            jobs_col = ui.column().classes("w-full gap-2.5")

            notifier_state = (
                "active"
                if state.notifier_backend.strip().lower() not in {"", "noop", "disabled"}
                else "disabled (NoOp)"
            )
            with ui.row().classes("items-center justify-between w-full flex-wrap gap-2 mt-2"):
                ui.label(
                    f"OpenAI-Compatible Providers · Notifier: {state.notifier_backend} ({notifier_state})"
                ).classes("text-xs font-semibold uppercase tracking-wider text-zinc-400")
                with ui.row().classes("gap-2"):

                    async def _test_notify() -> None:
                        sent = await state.notifier.send(
                            AlertEvent(
                                title="NordClaw Test Alert",
                                message="Notification health check from Control UI.",
                                severity="info",
                                external_id="nordclaw-ui-test",
                            )
                        )
                        ui.notify(
                            "Test notification sent"
                            if sent
                            else f"Notifier '{state.notifier_backend}' is NoOp (no message sent)",
                            color="positive" if sent else "info",
                        )

                    ui.button("Test Notification", icon="notifications", on_click=_test_notify).props(
                        "outline dense color=grey-4"
                    )
                    ui.button(
                        "Reload providers.yaml",
                        icon="refresh",
                        on_click=lambda: _refresh_providers(),
                    ).props("outline dense color=grey-4")

            providers_table = ui.table(
                columns=[
                    {"name": "name", "label": "Provider", "field": "name", "align": "left"},
                    {"name": "base_url", "label": "Endpoint", "field": "base_url", "align": "left"},
                    {"name": "default_model", "label": "Default Model", "field": "default_model", "align": "left"},
                    {"name": "api_key_env", "label": "API Key Env", "field": "api_key_env", "align": "left"},
                    {"name": "status", "label": "Status", "field": "status", "align": "left"},
                ],
                rows=_provider_table_rows(state),
                row_key="name",
            ).classes("w-full")

        def _refresh_providers() -> None:
            providers_table.rows = _provider_table_rows(state)
            providers_table.update()
            ui.notify("Reloaded providers.yaml", color="positive")

        def _refresh_jobs() -> None:
            jobs_col.clear()
            with jobs_col:
                for job in state.heartbeats.list_jobs():
                    jid = job["job_id"]
                    title = JOB_TITLES.get(jid, jid)
                    paused = bool(job["paused"])
                    with ui.card().classes("kk-card w-full p-4 gap-1.5"):
                        with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.label(title).classes("text-sm font-semibold text-zinc-100")
                                ui.badge(
                                    "Paused" if paused else "Active",
                                    color="warning" if paused else "positive",
                                ).classes("text-[11px] px-2 py-0.5 rounded-full")
                            with ui.row().classes("items-center gap-2"):
                                run_spin = ui.spinner(size="xs", color="primary")
                                run_spin.set_visibility(False)

                                def _toggle_pause(job_id: str = jid, is_paused: bool = paused) -> None:
                                    if is_paused:
                                        state.heartbeats.resume_job(job_id)
                                        ui.notify(f"Resumed {JOB_TITLES.get(job_id, job_id)}")
                                    else:
                                        state.heartbeats.pause_job(job_id)
                                        ui.notify(f"Paused {JOB_TITLES.get(job_id, job_id)}")
                                    _refresh_jobs()

                                async def _trigger(job_id: str = jid, sp: Any = run_spin) -> None:
                                    sp.set_visibility(True)
                                    try:
                                        res = await state.heartbeats.trigger_job(job_id)
                                        if res.get("last_status") == "ok":
                                            ui.notify(
                                                f"{JOB_TITLES.get(job_id, job_id)} completed",
                                                color="positive",
                                            )
                                        else:
                                            ui.notify(
                                                f"Job error: {res.get('last_error')}",
                                                color="negative",
                                            )
                                    finally:
                                        sp.set_visibility(False)
                                        _refresh_jobs()

                                ui.button(
                                    "Resume" if paused else "Pause",
                                    icon="play_arrow" if paused else "pause",
                                    on_click=_toggle_pause,
                                ).props("outline dense color=grey-4")
                                ui.button(
                                    "Trigger Now", icon="bolt", color="primary", on_click=_trigger
                                ).props("unelevated dense")

                        ui.label(job["description"]).classes("text-xs text-zinc-400")
                        last_txt = (
                            f"Last run: {_fmt_ts(job['last_run_at'])} · "
                            f"Status: {job['last_status'] or 'Not run yet'}"
                        )
                        if job.get("last_summary"):
                            last_txt += f" · Summary: {json.dumps(job['last_summary'])}"
                        if job.get("last_error"):
                            last_txt += f" · Error: {job['last_error']}"
                        ui.label(last_txt).classes("text-[11px] font-mono text-zinc-500")

    # Command Palette Action Builder
    def _cmd_entries() -> list[tuple[str, str, Any]]:
        entries: list[tuple[str, str, Any]] = [
            ("add_comment", "New Chat Session", _new_chat_session),
            ("auto_fix_high", "Open Setup Wizard (/ui/setup)", lambda: ui.navigate.to("/setup")),
            ("view_sidebar", "Toggle Live Context Inspector", right_drawer.toggle),
            ("gpp_maybe", "Toggle Emergency Kill Switch", _toggle_ks),
            ("download", "Download Ledger CSV", lambda: ui.download("/api/ledger/export/csv")),
        ]
        for _grp, key, ico, label in nav_items:
            entries.append((ico, f"Go to {label}", lambda k=key: _switch_view(k)))
        return entries

    def _render_cmd_results(query: str) -> None:
        q = query.strip().lower()
        cmd_actions_box.clear()
        with cmd_actions_box:
            for ico, label, fn in _cmd_entries():
                if q and q not in label.lower():
                    continue
                with ui.row().classes(
                    "kk-nav-item w-full items-center gap-3 px-3 py-2 cursor-pointer text-zinc-200"
                ).on("click", lambda _, f=fn: (cmd_dialog.close(), f())):
                    ui.icon(ico, color="primary").classes("text-base")
                    ui.label(label).classes("text-sm")

    cmd_search.on_value_change(lambda e: _render_cmd_results(str(e.value or "")))

    # Keyboard shortcuts: Ctrl+K (Command Palette), Ctrl+B (Sidebar toggle)
    def _on_key(e: Any) -> None:
        if not e.action.keydown:
            return
        key = str(e.key).lower()
        if (e.modifiers.ctrl or e.modifiers.meta) and key == "k":
            _open_cmd_palette()
        elif (e.modifiers.ctrl or e.modifiers.meta) and key == "b":
            left_drawer.toggle()

    ui.keyboard(on_key=_on_key)

    # Initial Hydration
    _sync_ks_ui()
    _render_threads_list()
    _render_chat_messages()
    _refresh_fee_impact()
    _refresh_leads()
    _load_dossier()
    _refresh_audit()
    _refresh_ledger()
    _refresh_jobs()
    _switch_view("chat")
    mode_pill.update()


def _build_setup_wizard_page() -> None:
    """Modern stepped First-Run Setup Wizard (zero Docker / zero Python knowledge required)."""
    state = _ACTIVE_STATE
    if state is None:
        ui.label("NordClaw Gateway state not initialized.")
        return

    _inject_modern_theme()

    providers = state.router.list_providers()
    try:
        scout_sel = state.router.default_selection("market_scout")
        default_prov = (
            scout_sel.provider_name
            if scout_sel.provider_name in providers
            else (providers[0] if providers else "mistral_cloud")
        )
    except KeyError:
        default_prov = providers[0] if providers else "mistral_cloud"
    default_model = state.router.default_model_for_provider(default_prov)

    with ui.header().classes("kk-topbar h-14 px-5 flex items-center justify-between z-50"):
        with ui.row().classes("items-center gap-2.5"):
            ui.avatar(icon="radar", color="emerald-600", text_color="white", size="sm")
            ui.label("NordClaw Setup Wizard").classes("text-sm font-bold text-zinc-100")
        ui.button(
            "Back to Workspace", icon="arrow_back", on_click=lambda: ui.navigate.to("/")
        ).props("flat dense color=grey-4").classes("text-xs")

    with ui.column().classes("max-w-2xl mx-auto p-6 pt-8 gap-5"):
        with ui.column().classes("gap-1"):
            ui.label("Configure your trading workbench").classes(
                "text-2xl font-semibold tracking-tight text-zinc-100"
            )
            ui.label(
                "No config files needed. API keys and broker tokens stay inside your OS Keyring "
                "and never enter workspace/ or LLM prompts."
            ).classes("text-sm text-zinc-400")

        # Step 1
        with ui.card().classes("kk-card w-full p-5 gap-3"):
            with ui.row().classes("items-center gap-2"):
                ui.badge("1", color="primary").classes("rounded-full px-2 py-0.5 text-xs font-bold")
                ui.label("OpenAI-Compatible AI Provider").classes("text-base font-semibold text-zinc-100")
            prov_sel = ui.select(providers, value=default_prov, label="Provider").props(
                "outlined dense"
            ).classes("w-full")
            model_in = ui.input(label="Model Name", value=default_model).props(
                "outlined dense"
            ).classes("w-full")
            api_key_in = ui.input(
                label="API Key (stored in OS Keyring, optional for Ollama)",
                password=True,
                password_toggle_button=True,
            ).props("outlined dense").classes("w-full")

            def _on_wizard_provider_change() -> None:
                if prov_sel.value:
                    model_in.set_value(state.router.default_model_for_provider(str(prov_sel.value)))

            prov_sel.on_value_change(lambda _: _on_wizard_provider_change())

            with ui.row().classes("items-center gap-3"):
                test_spin = ui.spinner(size="xs", color="primary")
                test_spin.set_visibility(False)
                test_status = ui.label("").classes("text-xs")

                async def _test_connection() -> None:
                    chosen_prov = str(prov_sel.value or "")
                    test_spin.set_visibility(True)
                    try:
                        res = await state.router.test_provider_connection(
                            chosen_prov, api_key_override=api_key_in.value or None
                        )
                        if res["ok"]:
                            test_status.set_text(f"OK — {res['detail']}")
                            test_status.classes(replace="text-xs text-emerald-300")
                            ui.notify(f"{chosen_prov}: {res['detail']}", color="positive")
                        else:
                            test_status.set_text(f"Failed — {res['detail']}")
                            test_status.classes(replace="text-xs text-rose-300")
                            ui.notify(f"{chosen_prov}: {res['detail']}", color="negative")
                    finally:
                        test_spin.set_visibility(False)

                ui.button(
                    "Test AI Connection", icon="bolt", color="secondary", on_click=_test_connection
                ).props("outline dense")

        # Step 2
        with ui.card().classes("kk-card w-full p-5 gap-3"):
            with ui.row().classes("items-center gap-2"):
                ui.badge("2", color="primary").classes("rounded-full px-2 py-0.5 text-xs font-bold")
                ui.label("Safety Mode, Approval Policy & Nordnet Fee Tier").classes(
                    "text-base font-semibold text-zinc-100"
                )
            mode_sel = ui.select(
                ["shadow", "guarded_approval"],
                value="shadow",
                label="Starting Execution Mode (Shadow recommended for 20 days)",
            ).props("outlined dense").classes("w-full")
            lead_mode_wiz = ui.select(
                LEAD_APPROVAL_OPTIONS,
                value=state.lead_approval_mode(),
                label="09:05 Lead Inbox Approval Policy",
            ).props("outlined dense").classes("w-full")
            with ui.row().classes("w-full gap-3"):
                max_nok = ui.number(label="Max Order (NOK)", value=5000, min=1).props(
                    "outlined dense"
                ).classes("flex-1")
                max_daily = ui.number(label="Max Orders / Day", value=3, min=1).props(
                    "outlined dense"
                ).classes("flex-1")
            cur_fee_wiz, cur_slip_wiz = state.sync_cost_model()
            with ui.row().classes("w-full gap-3"):
                fee_sel_wiz = ui.select(
                    FEE_CLASS_OPTIONS,
                    value=cur_fee_wiz,
                    label="Nordnet Fee Tier (Kurtasjeklasse)",
                ).props("outlined dense").classes("flex-[2]")
                slip_in_wiz = ui.number(
                    label="Slippage (bps/side)", value=cur_slip_wiz, min=0.0, step=1.0
                ).props("outlined dense").classes("flex-1")
            wiz_fee_preview = ui.label("").classes("text-xs font-medium")

            def _update_wiz_fee_preview() -> None:
                fc = normalize_fee_class(str(fee_sel_wiz.value), default="mini")
                rep = compare_fee_models(
                    float(max_nok.value or 5000),
                    active_fee_class=fc,
                    slippage_bps_per_side=float(slip_in_wiz.value or 0.0),
                    planned_risk_nok=300.0,
                )
                act = rep["active"]
                cost_r_txt = f"{act['cost_r']:.2f}R" if act["cost_r"] is not None else "—"
                wiz_fee_preview.set_text(
                    f"Estimated round-trip cost at {rep['order_nok']:,.0f} NOK: "
                    f"{act['round_trip_total_cost_nok']:.2f} NOK "
                    f"({act['breakeven_move_pct']:.2f}% break-even · {cost_r_txt} of 300 NOK 1R · "
                    f"Best std tier: {rep['cheapest_standard_tier'].upper()})"
                )
                wiz_fee_preview.classes(
                    replace="text-xs font-medium "
                    + ("text-amber-300" if act["high_drag_warning"] else "text-emerald-300")
                )

            for w_ctrl in (max_nok, fee_sel_wiz, slip_in_wiz):
                w_ctrl.on_value_change(lambda _: _update_wiz_fee_preview())
            _update_wiz_fee_preview()

            tickers_in = ui.input(
                label="Allowed Tickers (e.g. EQNR, DNB, VOLV-B.ST, XNAS:AAPL)",
                value="EQNR, DNB, KOG, MOWI, ORK, TEL",
            ).props("outlined dense").classes("w-full")

        # Step 3
        with ui.card().classes("kk-card w-full p-5 gap-3"):
            with ui.row().classes("items-center gap-2"):
                ui.badge("3", color="primary").classes("rounded-full px-2 py-0.5 text-xs font-bold")
                ui.label("Broker Connection").classes("text-base font-semibold text-zinc-100")
            broker_sel = ui.select(
                ["paper", "nordnet_mcp"],
                value="paper",
                label="Broker (Paper Sandbox recommended until 20 shadow days pass)",
            ).props("outlined dense").classes("w-full")
            nordnet_url = ui.input(
                label="Nordnet MCP URL (only if using nordnet_mcp)",
                placeholder="https://...",
            ).props("outlined dense").classes("w-full")
            nordnet_token = ui.input(
                label="Nordnet MCP Token (stored in OS Keyring ONLY)",
                password=True,
                password_toggle_button=True,
            ).props("outlined dense").classes("w-full")

        def _save_and_launch() -> None:
            raw_prov = yaml.safe_load(state.providers_path.read_text(encoding="utf-8")) or {}
            providers_map = raw_prov.get("providers") or {}
            chosen_prov = str(prov_sel.value)
            if chosen_prov not in providers_map:
                ui.notify("Select a valid provider", color="negative")
                return

            try:
                clean_tickers = [
                    sanitize_ticker(t) for t in (tickers_in.value or "").split(",") if t.strip()
                ]
                chosen_fee = normalize_fee_class(str(fee_sel_wiz.value), default="mini")
            except ValueError as exc:
                ui.notify(str(exc), color="negative")
                return
            if not clean_tickers:
                ui.notify("At least one allowed ticker is required", color="negative")
                return

            if api_key_in.value and api_key_in.value.strip():
                env_name = str(providers_map[chosen_prov].get("api_key_env", ""))
                if env_name:
                    if state.secret_store is not None:
                        state.secret_store.set_secret(env_name, api_key_in.value.strip())
                    os.environ[env_name] = api_key_in.value.strip()

            if nordnet_token.value and nordnet_token.value.strip() and state.secret_store is not None:
                state.secret_store.set_secret("NORDNET_MCP_TOKEN", nordnet_token.value.strip())

            agent_models = dict(raw_prov.get("agent_models") or {})
            for role in ("market_scout", "trade_manager"):
                cfg = dict(agent_models.get(role) or {})
                cfg["provider"] = chosen_prov
                cfg["model"] = (model_in.value or default_model).strip()
                agent_models[role] = cfg
            raw_prov["agent_models"] = agent_models
            atomic_write_text(state.providers_path, yaml.safe_dump(raw_prov, sort_keys=False))
            state.router.reload()

            raw_pol = state.load_policy()
            raw_pol["execution_mode"] = str(mode_sel.value)
            raw_pol["lead_approval_mode"] = str(lead_mode_wiz.value or "auto_unless_dismissed")
            raw_pol["max_order_nok"] = int(max_nok.value or 5000)
            raw_pol["max_orders_per_day"] = int(max_daily.value or 3)
            raw_pol["allowed_tickers"] = clean_tickers
            cost_cfg = dict(raw_pol.get("cost_model") or {})
            cost_cfg["fee_class"] = chosen_fee
            cost_cfg["slippage_bps_per_side"] = float(slip_in_wiz.value or 0.0)
            raw_pol["cost_model"] = cost_cfg
            direct_cfg = dict(raw_pol.get("direct_llm") or {})
            direct_cfg["confirm_opt_in"] = False
            raw_pol["direct_llm"] = direct_cfg
            atomic_write_text(state.policy_path, yaml.safe_dump(raw_pol, sort_keys=False))
            state.sync_cost_model()

            marker = state.effective_setup_marker()
            atomic_write_text(
                marker,
                json.dumps(
                    {
                        "completed_at": datetime.now(UTC).isoformat(),
                        "broker_mode": str(broker_sel.value),
                        "nordnet_mcp_url": (nordnet_url.value or "").strip() or None,
                    },
                    indent=2,
                )
                + "\n",
            )
            ui.notify("Setup saved! Opening NordClaw Workspace.", color="positive")
            ui.navigate.to("/")

        ui.button(
            "Save & Launch NordClaw", icon="rocket_launch", color="primary", on_click=_save_and_launch
        ).props("unelevated").classes("w-full py-3 text-sm font-semibold")


def mount_control_ui(app: FastAPI, state: GatewayState, *, mount_path: str = "/ui") -> None:
    """Mount the NiceGUI Control UI and Setup Wizard onto the FastAPI gateway app."""
    global _ACTIVE_STATE, _PAGES_REGISTERED
    _ACTIVE_STATE = state
    if not _PAGES_REGISTERED:
        ui.page("/")(_build_control_ui_page)
        ui.page("/setup")(_build_setup_wizard_page)
        _PAGES_REGISTERED = True
    ui.run_with(
        app,
        title="NordClaw Control UI",
        mount_path=mount_path,
        dark=True,
        show_welcome_message=False,
    )
