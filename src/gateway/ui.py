"""Localhost NiceGUI Web Control UI for Kaupklo (6 workspaces, mounted at /ui)."""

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
from src.gateway.notifications import AlertEvent
from src.quant.ledger import (
    NORDNET_FEE_METADATA,
    compare_fee_models,
    normalize_fee_class,
)
from src.quant.readiness import evaluate_shadow_readiness

if TYPE_CHECKING:
    from src.gateway.app import GatewayState

_ACTIVE_STATE: GatewayState | None = None
_PAGES_REGISTERED = False

UI_ROLE_MAP: dict[str, AgentRole] = {
    "market_scout": "scout",
    "trade_manager": "trader",
    "direct_trader": "direct",
}

JOB_TITLES: dict[str, str] = {
    "daily_eod_scan": "Evening Market Scan — Weekdays 17:00 Oslo",
    "morning_open_pricing": "Morning Open Pricing — Weekdays 09:05 Oslo",
}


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
    "manual_promote": "Manual Promote Required (09:05 trades ONLY leads you click Promote on)",
    "auto_unless_dismissed": "Auto Unless Dismissed (09:05 trades Scout-confirmed leads unless Dismissed)",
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


def _build_control_ui_page() -> None:
    state = _ACTIVE_STATE
    if state is None:
        ui.label("Kaupklo Gateway state not initialized.")
        return

    mode, direct_confirmed = state.execution_mode_info()
    badge = mode_badge_spec(mode, direct_confirmed)

    # Confirmation dialog specifically for deactivating the emergency Kill Switch.
    ks_dialog = ui.dialog()
    with ks_dialog, ui.card().classes("max-w-md"):
        ui.label("Turn Off Kill Switch?").classes("text-lg font-bold text-amber-300")
        ui.label(
            "Turning off the Kill Switch allows nordnet-guard to evaluate and forward orders "
            "again according to your active execution mode. Are you sure?"
        ).classes("text-sm text-slate-300")
        with ui.row().classes("w-full justify-end gap-2 mt-3"):
            ui.button("Keep Active", color="grey", on_click=ks_dialog.close)

            def _confirm_ks_off() -> None:
                if state.kill_switch_path.exists():
                    state.kill_switch_path.unlink()
                ks_btn.set_text("KILL SWITCH: OFF")
                ks_btn.props("color=grey")
                ui.notify("KILL_SWITCH cleared", color="warning")
                ks_dialog.close()

            ui.button("Yes, Turn Off", color="negative", on_click=_confirm_ks_off)

    with ui.header().classes("items-center justify-between bg-slate-900 px-4 py-2 z-50"):
        with ui.row().classes("items-center gap-3"):
            ui.label("Kaupklo Control UI").classes("text-lg font-bold text-white")
            ui.badge(badge["label"], color=badge["color"]).classes("text-xs font-bold px-2 py-1")
        ks_label = "KILL SWITCH: ACTIVE" if state.kill_switch_path.exists() else "KILL SWITCH: OFF"
        ks_color = "red" if state.kill_switch_path.exists() else "grey"

        def _toggle_ks() -> None:
            if state.kill_switch_path.exists():
                ks_dialog.open()
                return
            state.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(state.kill_switch_path, "ACTIVE\n")
            ks_btn.set_text("KILL SWITCH: ACTIVE")
            ks_btn.props("color=red")
            ui.notify("KILL_SWITCH enabled — all orders blocked immediately", color="negative")

        with ui.row().classes("items-center gap-2"):
            ui.button("Setup Wizard", on_click=lambda: ui.navigate.to("/setup")).props(
                "flat color=white"
            )
            ks_btn = ui.button(ks_label, color=ks_color, on_click=_toggle_ks)

    if badge["warning"]:
        with ui.row().classes("w-full bg-red-900 text-red-100 px-4 py-2 items-center"):
            ui.icon("warning").classes("text-red-200")
            ui.label(badge["warning"]).classes("font-semibold")

    if not state.effective_setup_marker().exists():
        setup_banner = ui.row().classes(
            "w-full bg-blue-950 text-blue-100 px-4 py-2 items-center justify-between"
        )
        with setup_banner:
            ui.label(
                "First time here? Complete the 3-step Setup Wizard to pick your AI provider, "
                "lead approval policy, and Nordnet fee tier."
            ).classes("text-sm")
            with ui.row().classes("gap-2"):
                ui.button(
                    "Open Setup Wizard",
                    color="primary",
                    on_click=lambda: ui.navigate.to("/setup"),
                ).props("dense")
                ui.button("Dismiss", on_click=lambda: setup_banner.set_visibility(False)).props(
                    "flat dense color=white"
                )

    with ui.tabs().classes("w-full") as tabs:
        t_console = ui.tab("Agent Console")
        t_leads = ui.tab("Lead Inbox")
        t_dossier = ui.tab("Chart & Dossier")
        t_gate = ui.tab("Order Gate")
        t_ledger = ui.tab("Honest Outcome Ledger")
        t_sys = ui.tab("Heartbeats & Providers")

    with ui.tab_panels(tabs, value=t_console).classes("w-full p-4"):
        # Tab 1: Agent Console (real streaming via OpenAIRouter + provider-matched model picker)
        with ui.tab_panel(t_console):
            providers = state.router.list_providers()
            default_scout = state.router.default_selection("market_scout")
            init_prov = (
                default_scout.provider_name
                if default_scout.provider_name in providers
                else (providers[0] if providers else None)
            )
            init_model = default_scout.model_name

            with ui.row().classes("w-full gap-4 items-end flex-wrap"):
                agent_sel = ui.select(
                    ["market_scout", "trade_manager", "direct_trader"],
                    value="market_scout",
                    label="Agent",
                ).classes("w-48")
                prov_sel = ui.select(
                    providers,
                    value=init_prov,
                    label="OpenAI-Compatible Provider",
                ).classes("w-56")
                model_in = ui.input(
                    label="Model Name",
                    value=init_model,
                ).classes("w-56")
                ticker_in = ui.input(
                    label="Ticker (optional)",
                    placeholder="EQNR",
                ).classes("w-36")

            def _sync_agent_defaults() -> None:
                try:
                    sel = state.router.default_selection(str(agent_sel.value))
                except KeyError:
                    return
                if sel.provider_name in providers:
                    prov_sel.set_value(sel.provider_name)
                model_in.set_value(sel.model_name)

            def _sync_provider_default_model() -> None:
                if prov_sel.value:
                    model_in.set_value(state.router.default_model_for_provider(str(prov_sel.value)))

            agent_sel.on_value_change(lambda _: _sync_agent_defaults())
            prov_sel.on_value_change(lambda _: _sync_provider_default_model())

            prompt_in = ui.textarea(
                label="Prompt",
                placeholder="Ask Market Scout about a ticker's catalysts or Trade Manager about risk...",
            ).classes("w-full")

            send_row = ui.row().classes("items-center gap-3 mt-1")
            with send_row:
                send_btn = ui.button("Send", color="primary")
                spinner = ui.spinner(size="sm")
                spinner.set_visibility(False)
                ui.button("Clear Chat", on_click=lambda: chat_area.clear()).props("flat")

            chat_area = ui.column().classes(
                "w-full gap-2 mt-2 p-3 bg-slate-950 rounded min-h-64 max-h-[28rem] overflow-y-auto"
            )
            with chat_area:
                ui.label(
                    "Ready. Pick an agent, provider, and model above — messages stream live "
                    "using only the allowed ICM context files."
                ).classes("text-xs text-slate-400")

            async def _send_prompt() -> None:
                text = (prompt_in.value or "").strip()
                if not text:
                    return
                cur_mode, cur_confirmed = state.execution_mode_info()
                chosen_agent = str(agent_sel.value)
                chosen_prov = str(prov_sel.value) if prov_sel.value else None
                chosen_model = (model_in.value or "").strip() or None
                chosen_ticker = (ticker_in.value or "").strip().upper() or None

                if chosen_agent == "direct_trader" and not (
                    cur_mode == "direct_llm" and cur_confirmed
                ):
                    with chat_area, ui.card().classes("w-full bg-red-950 border border-red-700"):
                        ui.label(
                            "Blocked: direct_trader requires execution_mode='direct_llm' and "
                            "direct_llm.confirm_opt_in=true in config/policy.yaml."
                        ).classes("text-sm text-red-200")
                    return

                selection = state.router.resolve_selection(
                    chosen_agent,
                    provider_override=chosen_prov,
                    model_override=chosen_model,
                )
                with chat_area, ui.card().classes("w-full bg-slate-800"):
                    ui.label(
                        f"You → {chosen_agent} ({selection.provider_name} / {selection.model_name})"
                    ).classes("text-xs text-slate-400")
                    ui.label(text).classes("text-sm text-white")

                with chat_area, ui.card().classes("w-full bg-slate-900 border border-slate-700"):
                    ui.label(
                        f"{chosen_agent} ({selection.provider_name} / {selection.model_name})"
                    ).classes("text-xs text-green-300")
                    reply_md = ui.markdown("_Thinking..._").classes("text-sm text-slate-100 w-full")

                spinner.set_visibility(True)
                send_btn.disable()
                prompt_in.set_value("")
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
                            reply_md.set_content("".join(chunks))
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
                        ctx_blob = "\n\n".join(
                            f"### {k}\n{v}" for k, v in icm_context.items()
                        )
                        agent = Agent(model, tools=())
                        async with agent.run_stream(f"{ctx_blob}\n\n{text}") as result:
                            async for delta in result.stream_text(delta=True):
                                chunks.append(delta)
                                reply_md.set_content("".join(chunks))
                    if not chunks:
                        reply_md.set_content("_(No response returned)_")
                except Exception as exc:  # noqa: BLE001 - show friendly runtime error in chat card
                    msg = str(exc)
                    if "Missing API key" in msg:
                        reply_md.set_content(
                            f"**API Key Missing:** `{msg}`\n\n"
                            "Open **Setup Wizard** or check **Heartbeats & Providers** to configure your key."
                        )
                    else:
                        reply_md.set_content(f"**Error:** `{msg}`")
                finally:
                    spinner.set_visibility(False)
                    send_btn.enable()

            send_btn.on_click(_send_prompt)

        # Tab 2: Lead Inbox
        with ui.tab_panel(t_leads):
            with ui.row().classes("w-full items-center justify-between gap-4 flex-wrap mb-2"):
                lead_mode_sel = ui.select(
                    LEAD_APPROVAL_OPTIONS,
                    value=state.lead_approval_mode(),
                    label="09:05 Lead Execution Policy",
                ).classes("min-w-96")
                lead_fee_hint = ui.badge("", color="info").classes("px-2 py-1 text-xs")

            def _save_lead_approval_mode() -> None:
                chosen = str(lead_mode_sel.value or "auto_unless_dismissed")
                pol = state.load_policy()
                pol["lead_approval_mode"] = chosen
                atomic_write_text(state.policy_path, yaml.safe_dump(pol, sort_keys=False))
                ui.notify(f"Saved lead approval mode: {chosen}", color="positive")
                _refresh_leads()

            lead_mode_sel.on_value_change(lambda _: _save_lead_approval_mode())
            leads_container = ui.column().classes("w-full gap-2")

            def _render_lead_card(
                lead: Any,
                *,
                is_approved: bool,
                cur_mode: str,
                cur_fee: str,
                cur_slip: float,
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

                border = "border border-green-700" if is_approved else ""
                with ui.card().classes(f"w-full gap-1 {border}"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                        prefix = "QUEUED: " if is_approved else ""
                        title_cls = "font-semibold text-green-300" if is_approved else "font-semibold"
                        ui.label(
                            f"{prefix}{lead.ticker} ({lead.direction}) | score={lead.quant_score:.2f} | "
                            f"{lead.verdict.decision} ({lead.verdict.confidence:.2f})"
                        ).classes(title_cls)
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

                                ui.button("Promote", color="positive", on_click=_promote)
                            ui.button("Dismiss", color="negative", on_click=_dismiss)

                    if qty is not None or notional is not None:
                        parts = [
                            f"Qty: {qty}" if qty is not None else "",
                            f"Order: {_fmt_num(notional, suffix=' NOK')}" if notional is not None else "",
                            f"Stop: {_fmt_num(planned_stop, suffix=' NOK')}"
                            if planned_stop is not None
                            else "",
                            (
                                f"Est. RT Cost ({cur_fee}): {_fmt_num(rt_cost, suffix=' NOK')}"
                                + (f" ({cost_pct:.2f}%)" if cost_pct is not None else "")
                            )
                            if rt_cost is not None
                            else "",
                        ]
                        ui.label(" · ".join(p for p in parts if p)).classes(
                            "text-xs font-mono text-amber-200"
                        )
                    ui.label(lead.verdict.catalyst_summary).classes("text-sm text-slate-300")
                    if lead.source_urls:
                        with ui.row().classes("gap-3 flex-wrap mt-1"):
                            for idx, url in enumerate(lead.source_urls[:4], start=1):
                                ui.link(f"NewsWeb Source {idx}", url, new_tab=True).classes(
                                    "text-xs text-blue-300 underline"
                                )

            def _refresh_leads() -> None:
                leads_container.clear()
                pol = state.load_policy()
                cur_fee, cur_slip = state.sync_cost_model()
                max_nok_val = float(pol.get("max_order_nok", 5000.0))
                fee_rep = compare_fee_models(
                    max_nok_val,
                    active_fee_class=cur_fee,
                    slippage_bps_per_side=cur_slip,
                )
                act_imp = fee_rep["active"]
                lead_fee_hint.set_text(
                    f"Active Fee Model: {cur_fee.upper()} | "
                    f"~{act_imp['round_trip_total_cost_nok']:.2f} NOK round-trip "
                    f"({act_imp['breakeven_move_pct']:.2f}% / "
                    f"{act_imp['cost_r']:.2f}R at {max_nok_val:,.0f} NOK)"
                )
                lead_fee_hint.props(
                    f"color={'warning' if act_imp['high_drag_warning'] else 'positive'}"
                )

                inbox_leads = list_inbox_leads(state.workspace_dir)
                approved_leads = list_approved_leads(state.workspace_dir)
                cur_mode, _ = state.execution_mode_info()

                with leads_container:
                    ui.label("Pending Inbox Leads").classes("text-sm font-bold text-slate-200")
                    if not inbox_leads:
                        ui.label("Inbox is empty.").classes("text-slate-400")
                    for lead in inbox_leads:
                        _render_lead_card(
                            lead,
                            is_approved=False,
                            cur_mode=cur_mode,
                            cur_fee=cur_fee,
                            cur_slip=cur_slip,
                        )

                    ui.separator().classes("my-2")
                    ui.label("Approved — Queued for 09:05 Execution").classes(
                        "text-sm font-bold text-green-300"
                    )
                    if not approved_leads:
                        hint_txt = (
                            "No leads promoted yet. Because Manual Promote is active, 09:05 will skip unpromoted inbox items."
                            if state.lead_approval_mode() == "manual_promote"
                            else "No manually promoted leads (Auto Unless Dismissed will also execute pending Inbox leads at 09:05)."
                        )
                        ui.label(hint_txt).classes("text-xs text-slate-400")
                    for app_lead in approved_leads:
                        _render_lead_card(
                            app_lead,
                            is_approved=True,
                            cur_mode=cur_mode,
                            cur_fee=cur_fee,
                            cur_slip=cur_slip,
                        )

            ui.button("Refresh Inbox", on_click=_refresh_leads)
            _refresh_leads()

        # Tab 3: Chart & Stock Dossier
        with ui.tab_panel(t_dossier):
            tickers = _ticker_options(state)
            with ui.row().classes("items-end gap-3"):
                dossier_ticker = ui.select(
                    tickers,
                    value=tickers[0] if tickers else None,
                    label="Ticker",
                ).classes("w-48")
                ui.button("Save Dossier", color="primary", on_click=lambda: _save_dossier())

            chart_box = ui.column().classes("w-full my-2")
            editor = ui.textarea(label="Dossier Markdown").classes("w-full h-64 font-mono")
            with ui.expansion("Preview Rendered Dossier", icon="visibility").classes("w-full mt-2"):
                preview_md = ui.markdown("").classes("text-sm text-slate-200 w-full")

            def _load_dossier() -> None:
                chart_box.clear()
                if not dossier_ticker.value:
                    return
                safe = sanitize_ticker(dossier_ticker.value)
                path = resolve_workspace_path(
                    state.workspace_dir, "reference", "stocks", f"{safe}.md"
                )
                md_text = path.read_text(encoding="utf-8") if path.exists() else ""
                editor.set_value(md_text)
                preview_md.set_content(md_text or "_No dossier saved yet for this ticker._")
                chart_path = _latest_chart_path(state, safe)
                with chart_box:
                    if chart_path:
                        ui.image(chart_path).classes("max-w-3xl rounded")
                    else:
                        ui.label(
                            f"No approval chart rendered yet for {safe}. Run the Evening Market Scan "
                            "to generate charts."
                        ).classes("text-slate-400 text-sm")

            def _save_dossier() -> None:
                if not dossier_ticker.value:
                    return
                safe = sanitize_ticker(dossier_ticker.value)
                path = resolve_workspace_path(
                    state.workspace_dir, "reference", "stocks", f"{safe}.md"
                )
                text = editor.value or ""
                atomic_write_text(path, text)
                preview_md.set_content(text or "_Empty dossier_")
                ui.notify(f"Saved dossier {safe}.md atomically", color="positive")

            dossier_ticker.on_value_change(lambda _: _load_dossier())
            _load_dossier()

        # Tab 4: Order Gate & Safety Bar
        with ui.tab_panel(t_gate):
            gate_summary = ui.label("").classes("text-sm font-semibold text-slate-200")
            ui.label(f"Proxy MCP URL: {state.proxy_mcp_url}").classes("text-xs text-slate-400")
            ui.label("Latest Staged / Submitted Orders").classes("text-sm font-bold mt-2")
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
            ).classes("w-full my-2")

            ui.label("Broker Proxy Audit Log").classes("text-sm font-bold mt-2")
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
            ).classes("w-full my-2")

            with ui.expansion("Raw audit.jsonl (power users)", icon="code").classes("w-full"):
                audit_raw = ui.code("").classes("w-full")

            def _refresh_audit() -> None:
                cur_m, _ = state.execution_mode_info()
                cur_fc, cur_sl = state.sync_cost_model()
                cur_pol = state.load_policy()
                gate_summary.set_text(
                    f"Active Policy: mode={cur_m} | lead_policy={state.lead_approval_mode()} | "
                    f"max_order={cur_pol.get('max_order_nok', 5000)} NOK | "
                    f"fee_model={cur_fc} ({cur_sl} bps/side) — hot-reloaded by nordnet-guard"
                )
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

            ui.button("Refresh Order Gate & Audit", on_click=_refresh_audit)
            _refresh_audit()

        # Tab 5: Honest Outcome Ledger
        with ui.tab_panel(t_ledger):
            readiness = evaluate_shadow_readiness(state.ledger, min_trading_days=20)
            r_color = "positive" if readiness.ready_for_live else "warning"
            r_label = (
                f"LIVE CUTOVER READY ({readiness.distinct_trading_days}/{readiness.required_days} shadow days)"
                if readiness.ready_for_live
                else f"SHADOW GATE: {readiness.distinct_trading_days}/{readiness.required_days} days before live"
            )
            with ui.row().classes("items-center gap-2 flex-wrap mb-2"):
                ui.badge(r_label, color=r_color).classes("px-2 py-1")
                for warn_code in readiness.warnings:
                    ui.badge(f"⚠ {warn_code}", color="warning").classes("px-2 py-1 text-xs")

            init_pol = state.load_policy()
            init_fee, init_slip = state.sync_cost_model()
            init_order_nok = float(init_pol.get("max_order_nok", 5000.0))

            with ui.card().classes("w-full mb-4 gap-2"):
                ui.label("Nordnet Fee Models & Cost-Drag Impact").classes("text-base font-bold")
                with ui.row().classes("w-full gap-4 items-end flex-wrap"):
                    ledger_fee_sel = ui.select(
                        FEE_CLASS_OPTIONS,
                        value=init_fee,
                        label="Active Fee Model (Kurtasjeklasse)",
                    ).classes("min-w-72")
                    sim_order_in = ui.number(
                        label="Simulated Order (NOK)",
                        value=init_order_nok,
                        min=500,
                        step=1000,
                    ).classes("w-44")
                    sim_risk_in = ui.number(
                        label="Target 1R Risk (NOK)",
                        value=300,
                        min=50,
                        step=50,
                    ).classes("w-44")
                    sim_slip_in = ui.number(
                        label="Slippage (bps / side)",
                        value=init_slip,
                        min=0.0,
                        step=1.0,
                    ).classes("w-44")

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
                        ui.notify(
                            f"Active fee model updated to {chosen_fc} ({chosen_slip:.1f} bps/side)",
                            color="positive",
                        )

                    ui.button("Save Active Fee Model", color="primary", on_click=_apply_fee_model)

                fee_summary_banner = ui.label("").classes("text-sm font-semibold")
                fee_table = ui.table(
                    columns=_fee_comparison_columns(),
                    rows=[],
                    row_key="fee_class",
                ).classes("w-full")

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
                    warn_prefix = (
                        "HIGH FEE DRAG WARNING: "
                        if act["high_drag_warning"]
                        else "Cost Impact OK: "
                    )
                    fee_summary_banner.set_text(
                        f"{warn_prefix}{act['label']} costs {act['round_trip_total_cost_nok']:.2f} NOK "
                        f"round-trip ({act['breakeven_move_pct']:.2f}% break-even | {cost_r_txt} of 1R) "
                        f"on a {rep['order_nok']:,.0f} NOK order. "
                        f"Cheapest standard Nordnet tier at this size: {rep['cheapest_standard_tier'].upper()}."
                    )
                    fee_summary_banner.classes(
                        replace="text-sm font-semibold "
                        + ("text-amber-300" if act["high_drag_warning"] else "text-green-300")
                    )
                    fee_table.rows = _fee_comparison_rows(rep)
                    fee_table.update()

                for ctrl in (ledger_fee_sel, sim_order_in, sim_risk_in, sim_slip_in):
                    ctrl.on_value_change(lambda _: _refresh_fee_impact())
                _refresh_fee_impact()

            with ui.row().classes("items-end gap-3 flex-wrap"):
                mode_filter = ui.select(
                    ["ALL", "shadow", "guarded_approval", "direct_llm"],
                    value="ALL",
                    label="Execution Mode Filter",
                ).classes("w-56")
                ui.button("Refresh Ledger", on_click=lambda: _refresh_ledger())

                def _download_csv() -> None:
                    selected = None if mode_filter.value == "ALL" else str(mode_filter.value)
                    qs = f"?execution_mode={selected}" if selected else ""
                    ui.download(f"/api/ledger/export/csv{qs}")

                ui.button("Download CSV", color="secondary", icon="download", on_click=_download_csv)

            kpi_row = ui.row().classes("w-full gap-3 flex-wrap my-2")

            ui.label("Execution Mode Comparison").classes("text-sm font-bold mt-2")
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
            ).classes("w-full mb-3")

            ui.label("Ledger Entries").classes("text-sm font-bold mt-2")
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

            with ui.expansion("Raw JSON (power users)", icon="code").classes("w-full mt-2"):
                ledger_raw = ui.code("").classes("w-full")

            def _refresh_ledger() -> None:
                selected = None if mode_filter.value == "ALL" else str(mode_filter.value)
                summary = asdict(state.ledger.summarize(execution_mode=selected))
                kpi_row.clear()
                with kpi_row:
                    kpis = [
                        ("Closed", str(summary["closed_trades"])),
                        ("Net PnL (NOK)", _fmt_num(summary["total_net_pnl_nok"])),
                        ("Costs (NOK)", _fmt_num(summary["total_modeled_costs_nok"])),
                        ("Win Rate", _fmt_num(summary["win_rate_pct"], suffix="%", decimals=1)),
                        ("Avg Net R", _fmt_num(summary["avg_net_r"], suffix="R", decimals=3)),
                        ("Max DD (NOK)", _fmt_num(summary["max_drawdown_nok"])),
                        ("Excluded", str(summary["excluded_count"])),
                        ("Vetoed", str(summary["vetoed_count"])),
                        ("Shadow", str(summary["shadow_count"])),
                    ]
                    for label, formatted in kpis:
                        with ui.card().classes("p-2 min-w-28"):
                            ui.label(label).classes("text-xs text-slate-400")
                            ui.label(formatted).classes("text-lg font-bold")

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
            _refresh_ledger()

        # Tab 6: Heartbeats & Providers
        with ui.tab_panel(t_sys):
            ui.label("Scheduled Daily Scans").classes("text-base font-bold mb-2")
            jobs_col = ui.column().classes("w-full gap-2")

            def _refresh_jobs() -> None:
                jobs_col.clear()
                with jobs_col:
                    for job in state.heartbeats.list_jobs():
                        jid = job["job_id"]
                        title = JOB_TITLES.get(jid, jid)
                        paused = bool(job["paused"])
                        with ui.card().classes("w-full gap-1"):
                            with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                                with ui.row().classes("items-center gap-2"):
                                    ui.label(title).classes("font-semibold")
                                    ui.badge(
                                        "Paused" if paused else "Active",
                                        color="warning" if paused else "positive",
                                    )
                                with ui.row().classes("items-center gap-2"):
                                    run_spin = ui.spinner(size="xs")
                                    run_spin.set_visibility(False)

                                    def _toggle_pause(job_id: str = jid, is_paused: bool = paused) -> None:
                                        if is_paused:
                                            state.heartbeats.resume_job(job_id)
                                            ui.notify(f"Resumed {JOB_TITLES.get(job_id, job_id)}")
                                        else:
                                            state.heartbeats.pause_job(job_id)
                                            ui.notify(f"Paused {JOB_TITLES.get(job_id, job_id)}")
                                        _refresh_jobs()

                                    async def _trigger(
                                        job_id: str = jid,
                                        sp: Any = run_spin,
                                    ) -> None:
                                        sp.set_visibility(True)
                                        try:
                                            res = await state.heartbeats.trigger_job(job_id)
                                            status = res.get("last_status")
                                            if status == "ok":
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
                                        on_click=_toggle_pause,
                                    )
                                    ui.button("Trigger Now", color="primary", on_click=_trigger)

                            ui.label(job["description"]).classes("text-sm text-slate-400")
                            last_txt = (
                                f"Last run: {_fmt_ts(job['last_run_at'])} · "
                                f"Status: {job['last_status'] or 'Not run yet'}"
                            )
                            if job.get("last_summary"):
                                last_txt += f" · Summary: {json.dumps(job['last_summary'])}"
                            if job.get("last_error"):
                                last_txt += f" · Error: {job['last_error']}"
                            ui.label(last_txt).classes("text-xs text-slate-300")

            _refresh_jobs()
            ui.separator().classes("my-4")

            notifier_state = (
                "active"
                if state.notifier_backend.strip().lower() not in {"", "noop", "disabled"}
                else "disabled (NoOp)"
            )
            with ui.row().classes("items-center justify-between w-full flex-wrap gap-2 mb-2"):
                ui.label(f"AI Providers & Alerts — Notifier: {state.notifier_backend} ({notifier_state})").classes(
                    "text-base font-bold"
                )
                with ui.row().classes("gap-2"):

                    async def _test_notify() -> None:
                        sent = await state.notifier.send(
                            AlertEvent(
                                title="Kaupklo Test Alert",
                                message="Notification health check from Control UI.",
                                severity="info",
                                external_id="kaupklo-ui-test",
                            )
                        )
                        ui.notify(
                            "Test notification sent" if sent else f"Notifier '{state.notifier_backend}' is NoOp (no message sent)",
                            color="positive" if sent else "info",
                        )

                    ui.button("Test Notification", on_click=_test_notify)
                    ui.button("Reload providers.yaml", on_click=lambda: _refresh_providers())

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

            ui.separator().classes("my-4")
            ui.label("Connected Stock Exchanges (Nordic, US & Europe)").classes(
                "text-base font-bold mb-2"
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
            ).classes("w-full mb-4")

            ui.label("News & Official Filing Sources").classes("text-base font-bold mb-2")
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
            ).classes("w-full mb-2")

            if ns_reg is not None and ns_rows_data:
                ns_options = {item["id"]: item["label"] for item in ns_rows_data}
                with ui.card().classes("w-full gap-2"):
                    ui.label("Connect / Test News Source (Keys stored in OS Keyring only)").classes(
                        "text-sm font-semibold"
                    )
                    with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                        ns_sel = ui.select(
                            ns_options,
                            value=next(iter(ns_options.keys())),
                            label="Source",
                        ).classes("min-w-64")
                        ns_key_in = ui.input(
                            label="API Key (optional, stored in OS Keyring)",
                            password=True,
                            password_toggle_button=True,
                        ).classes("min-w-64")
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
                            ui.notify(f"Saved {ns_options.get(sid, sid)}", color="positive")

                        async def _test_news_source() -> None:
                            sid = str(ns_sel.value or "")
                            res = await ns_reg.test_source(
                                sid,
                                api_key_override=ns_key_in.value or None,
                            )
                            ui.notify(
                                f"{ns_options.get(sid, sid)}: {res['detail']}",
                                color="positive" if res["ok"] else "negative",
                            )

                        ui.button("Save Source", color="primary", on_click=_save_news_source)
                        ui.button("Test Source", color="secondary", on_click=_test_news_source)


def _build_setup_wizard_page() -> None:
    """First-run 3-step Setup Wizard (zero Docker / zero Python knowledge required)."""
    state = _ACTIVE_STATE
    if state is None:
        ui.label("Kaupklo Gateway state not initialized.")
        return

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

    with ui.header().classes("items-center justify-between bg-slate-900 px-4 py-2 z-50"):
        ui.label("Kaupklo — First-Run Setup Wizard").classes("text-lg font-bold text-white")
        ui.button("Back to Dashboard", on_click=lambda: ui.navigate.to("/")).props(
            "flat color=white"
        )

    with ui.column().classes("max-w-2xl mx-auto p-6 pt-8 gap-4"):
        ui.label(
            "Configure Kaupklo without editing config files. API keys and broker tokens are "
            "stored in your OS Keyring and kept out of workspace/ and LLM prompts."
        ).classes("text-slate-300")

        with ui.card().classes("w-full gap-2"):
            ui.label("Step 1 — OpenAI-Compatible AI Provider").classes("text-base font-bold")
            prov_sel = ui.select(providers, value=default_prov, label="Provider").classes("w-full")
            model_in = ui.input(label="Model Name", value=default_model).classes("w-full")
            api_key_in = ui.input(
                label="API Key (stored in OS Keyring, optional for Ollama)",
                password=True,
                password_toggle_button=True,
            ).classes("w-full")

            def _on_wizard_provider_change() -> None:
                if prov_sel.value:
                    model_in.set_value(state.router.default_model_for_provider(str(prov_sel.value)))

            prov_sel.on_value_change(lambda _: _on_wizard_provider_change())

            with ui.row().classes("items-center gap-3 mt-1"):
                test_spin = ui.spinner(size="xs")
                test_spin.set_visibility(False)
                test_status = ui.label("").classes("text-xs")

                async def _test_connection() -> None:
                    chosen_prov = str(prov_sel.value or "")
                    test_spin.set_visibility(True)
                    try:
                        res = await state.router.test_provider_connection(
                            chosen_prov,
                            api_key_override=api_key_in.value or None,
                        )
                        if res["ok"]:
                            test_status.set_text(f"OK — {res['detail']}")
                            test_status.classes(replace="text-xs text-green-300")
                            ui.notify(f"{chosen_prov}: {res['detail']}", color="positive")
                        else:
                            test_status.set_text(f"Failed — {res['detail']}")
                            test_status.classes(replace="text-xs text-red-300")
                            ui.notify(f"{chosen_prov}: {res['detail']}", color="negative")
                    finally:
                        test_spin.set_visibility(False)

                ui.button("Test AI Connection", color="secondary", on_click=_test_connection)

        with ui.card().classes("w-full gap-2"):
            ui.label("Step 2 — Safe Execution Mode, Approval Policy & Fee Model").classes(
                "text-base font-bold"
            )
            mode_sel = ui.select(
                ["shadow", "guarded_approval"],
                value="shadow",
                label="Starting Execution Mode (Shadow recommended first)",
            ).classes("w-full")
            lead_mode_wiz = ui.select(
                LEAD_APPROVAL_OPTIONS,
                value=state.lead_approval_mode(),
                label="09:05 Lead Inbox Approval Policy",
            ).classes("w-full")
            with ui.row().classes("w-full gap-4"):
                max_nok = ui.number(label="Max Order (NOK)", value=5000, min=1).classes("w-1/2")
                max_daily = ui.number(label="Max Orders / Day", value=3, min=1).classes("w-1/2")
            cur_fee_wiz, cur_slip_wiz = state.sync_cost_model()
            with ui.row().classes("w-full gap-4"):
                fee_sel_wiz = ui.select(
                    FEE_CLASS_OPTIONS,
                    value=cur_fee_wiz,
                    label="Nordnet Fee Model (Kurtasjeklasse)",
                ).classes("w-2/3")
                slip_in_wiz = ui.number(
                    label="Slippage (bps / side)",
                    value=cur_slip_wiz,
                    min=0.0,
                    step=1.0,
                ).classes("w-1/3")
            wiz_fee_preview = ui.label("").classes("text-xs font-semibold")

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
                    f"({act['breakeven_move_pct']:.2f}% break-even | {cost_r_txt} of 300 NOK 1R risk | "
                    f"Best standard tier: {rep['cheapest_standard_tier'].upper()})"
                )
                wiz_fee_preview.classes(
                    replace="text-xs font-semibold "
                    + ("text-amber-300" if act["high_drag_warning"] else "text-green-300")
                )

            for w_ctrl in (max_nok, fee_sel_wiz, slip_in_wiz):
                w_ctrl.on_value_change(lambda _: _update_wiz_fee_preview())
            _update_wiz_fee_preview()

            tickers_in = ui.input(
                label="Allowed Oslo Børs Tickers (comma-separated)",
                value="EQNR, DNB, KOG, MOWI, ORK, TEL",
            ).classes("w-full")

        with ui.card().classes("w-full gap-2"):
            ui.label("Step 3 — Broker Connection").classes("text-base font-bold")
            broker_sel = ui.select(
                ["paper", "nordnet_mcp"],
                value="paper",
                label="Broker (Paper Sandbox recommended until 20 shadow days pass)",
            ).classes("w-full")
            nordnet_url = ui.input(
                label="Nordnet MCP URL (only if using nordnet_mcp)",
                placeholder="https://...",
            ).classes("w-full")
            nordnet_token = ui.input(
                label="Nordnet MCP Token (stored in OS Keyring ONLY)",
                password=True,
                password_toggle_button=True,
            ).classes("w-full")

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
            ui.notify("Setup saved! Opening Kaupklo Control UI.", color="positive")
            ui.navigate.to("/")

        ui.button("Save & Launch Kaupklo", color="positive", on_click=_save_and_launch).classes(
            "w-full py-3"
        )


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
        title="Kaupklo Control UI",
        mount_path=mount_path,
        dark=True,
        show_welcome_message=False,
    )
