"""Localhost NiceGUI Web Control UI for Kaupklo (6 workspaces, mounted at /ui)."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from nicegui import ui

from src.gateway.icm import (
    atomic_write_text,
    list_inbox_leads,
    move_lead_to_reviewed,
    resolve_workspace_path,
    sanitize_ticker,
)

if TYPE_CHECKING:
    from src.gateway.app import GatewayState

_ACTIVE_STATE: GatewayState | None = None
_PAGE_REGISTERED = False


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


def _build_control_ui_page() -> None:
    state = _ACTIVE_STATE
    if state is None:
        ui.label("Kaupklo Gateway state not initialized.")
        return

    mode, direct_confirmed = state.execution_mode_info()
    badge = mode_badge_spec(mode, direct_confirmed)

    with ui.header().classes("items-center justify-between bg-slate-900 px-4 py-2"):
        with ui.row().classes("items-center gap-3"):
            ui.label("Kaupklo Control UI").classes("text-lg font-bold text-white")
            ui.badge(badge["label"], color=badge["color"]).classes("text-xs font-bold px-2 py-1")
        ks_label = "KILL SWITCH: ACTIVE" if state.kill_switch_path.exists() else "KILL SWITCH: OFF"
        ks_color = "red" if state.kill_switch_path.exists() else "grey"

        def _toggle_ks() -> None:
            active = not state.kill_switch_path.exists()
            state.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
            if active:
                atomic_write_text(state.kill_switch_path, "ACTIVE\n")
            elif state.kill_switch_path.exists():
                state.kill_switch_path.unlink()
            ks_btn.set_text("KILL SWITCH: ACTIVE" if active else "KILL SWITCH: OFF")
            ks_btn.props(f"color={'red' if active else 'grey'}")
            ui.notify("KILL_SWITCH enabled" if active else "KILL_SWITCH cleared")

        ks_btn = ui.button(ks_label, color=ks_color, on_click=_toggle_ks)

    if badge["warning"]:
        with ui.row().classes("w-full bg-red-900 text-red-100 px-4 py-2 items-center"):
            ui.icon("warning").classes("text-red-200")
            ui.label(badge["warning"]).classes("font-semibold")

    with ui.tabs().classes("w-full") as tabs:
        t_console = ui.tab("Agent Console")
        t_leads = ui.tab("Lead Inbox")
        t_dossier = ui.tab("Chart & Dossier")
        t_gate = ui.tab("Order Gate")
        t_ledger = ui.tab("Honest Outcome Ledger")
        t_sys = ui.tab("Heartbeats & Providers")

    with ui.tab_panels(tabs, value=t_console).classes("w-full p-4"):
        # Tab 1: Agent Console
        with ui.tab_panel(t_console):
            providers = state.router.list_providers()
            with ui.row().classes("w-full gap-4"):
                agent_sel = ui.select(
                    ["market_scout", "trade_manager", "direct_trader"],
                    value="market_scout",
                    label="Agent",
                ).classes("w-48")
                prov_sel = ui.select(
                    providers,
                    value=providers[0] if providers else None,
                    label="OpenAI-Compatible Provider",
                ).classes("w-56")
                ticker_in = ui.input(label="Ticker (optional)", placeholder="EQNR").classes("w-36")
            prompt_in = ui.textarea(
                label="Prompt", placeholder="Ask Market Scout or Trade Manager..."
            ).classes("w-full")
            console_log = ui.log(max_lines=100).classes("w-full h-64 bg-slate-950 text-green-300")

            async def _send_prompt() -> None:
                if not prompt_in.value.strip():
                    return
                if agent_sel.value == "direct_trader" and not (
                    mode == "direct_llm" and direct_confirmed
                ):
                    console_log.push(
                        "ERROR: direct_trader requires execution_mode=direct_llm and confirm_opt_in=true"
                    )
                    return
                selection = state.router.resolve_selection(agent_sel.value, prov_sel.value)
                console_log.push(
                    f"[{selection.provider_name}:{selection.model_name}] >> {prompt_in.value}"
                )
                try:
                    if state.chat_handler is not None:
                        chunks: list[str] = []
                        async for chunk in state.chat_handler(
                            agent_sel.value,
                            prompt_in.value,
                            selection.provider_name,
                            selection.model_name,
                            ticker_in.value or None,
                        ):
                            chunks.append(chunk)
                        console_log.push("".join(chunks))
                    else:
                        console_log.push(
                            "WebSocket streaming ready at /ws/console (configure API key to run live LLM)."
                        )
                except Exception as exc:  # noqa: BLE001 - display runtime error cleanly in UI log
                    console_log.push(f"ERROR: {exc}")

            ui.button("Send", on_click=_send_prompt).classes("mt-2")

        # Tab 2: Lead Inbox
        with ui.tab_panel(t_leads):
            leads_container = ui.column().classes("w-full gap-2")

            def _refresh_leads() -> None:
                leads_container.clear()
                leads = list_inbox_leads(state.workspace_dir)
                with leads_container:
                    if not leads:
                        ui.label("Inbox is empty.").classes("text-slate-400")
                        return
                    for lead in leads:
                        with ui.card().classes("w-full"):
                            with ui.row().classes("w-full items-center justify-between"):
                                ui.label(
                                    f"{lead.ticker} ({lead.direction}) | score={lead.quant_score:.2f} | "
                                    f"{lead.verdict.decision} ({lead.verdict.confidence:.2f})"
                                ).classes("font-semibold")
                                with ui.row().classes("gap-2"):

                                    def _act(item: Any = lead, action: str = "promote") -> None:
                                        if action == "promote":
                                            move_lead_to_reviewed(
                                                state.workspace_dir, item, "APPROVED"
                                            )
                                        else:
                                            move_lead_to_reviewed(
                                                state.workspace_dir, item, "REJECTED"
                                            )
                                            state.ledger.record_event(
                                                entry_id=f"{item.lead_id}:UI_DISMISS",
                                                run_id=item.verdict.run_id,
                                                execution_mode=mode,  # type: ignore[arg-type]
                                                strategy_id="trend_momentum_v1",
                                                ticker=item.ticker,
                                                side="BUY",
                                                status="VETOED",
                                                reason="user_dismissed_in_ui",
                                            )
                                        _refresh_leads()

                                    ui.button("Promote", color="positive", on_click=lambda it=lead: _act(it, "promote"))
                                    ui.button("Dismiss", color="negative", on_click=lambda it=lead: _act(it, "dismiss"))
                            ui.label(lead.verdict.catalyst_summary).classes("text-sm text-slate-300")

            ui.button("Refresh Inbox", on_click=_refresh_leads)
            _refresh_leads()

        # Tab 3: Chart & Stock Dossier
        with ui.tab_panel(t_dossier):
            stocks_dir = state.workspace_dir / "reference" / "stocks"
            tickers = (
                sorted(p.stem for p in stocks_dir.glob("*.md") if p.stem != "_template")
                if stocks_dir.exists()
                else []
            )
            dossier_ticker = ui.select(tickers, value=tickers[0] if tickers else None, label="Ticker")
            chart_box = ui.column().classes("w-full")
            editor = ui.textarea(label="Dossier Markdown").classes("w-full h-72 font-mono")

            def _load_dossier() -> None:
                chart_box.clear()
                if not dossier_ticker.value:
                    return
                safe = sanitize_ticker(dossier_ticker.value)
                path = resolve_workspace_path(state.workspace_dir, "reference", "stocks", f"{safe}.md")
                editor.set_value(path.read_text(encoding="utf-8") if path.exists() else "")
                chart_path = _latest_chart_path(state, safe)
                with chart_box:
                    if chart_path:
                        ui.image(chart_path).classes("max-w-3xl")
                    else:
                        ui.label(f"No approval chart rendered yet for {safe}.").classes("text-slate-400")

            def _save_dossier() -> None:
                if not dossier_ticker.value:
                    return
                safe = sanitize_ticker(dossier_ticker.value)
                path = resolve_workspace_path(state.workspace_dir, "reference", "stocks", f"{safe}.md")
                atomic_write_text(path, editor.value or "")
                ui.notify(f"Saved dossier {safe}.md atomically")

            with ui.row().classes("gap-2"):
                ui.button("Load Dossier", on_click=_load_dossier)
                ui.button("Save Dossier", color="primary", on_click=_save_dossier)
            _load_dossier()

        # Tab 4: Order Gate & Safety Bar
        with ui.tab_panel(t_gate):
            ui.label(f"Proxy MCP URL: {state.proxy_mcp_url}").classes("text-sm text-slate-300")
            audit_log = ui.log(max_lines=80).classes("w-full h-64 bg-slate-950 text-amber-200")

            def _refresh_audit() -> None:
                audit_log.clear()
                if not state.audit_path.exists():
                    audit_log.push("audit.jsonl not created yet.")
                    return
                for line in state.audit_path.read_text(encoding="utf-8").splitlines()[-50:]:
                    if line.strip():
                        audit_log.push(line)

            ui.button("Refresh Audit Tail", on_click=_refresh_audit)
            _refresh_audit()

        # Tab 5: Honest Outcome Ledger
        with ui.tab_panel(t_ledger):
            mode_filter = ui.select(
                ["ALL", "shadow", "guarded_approval", "direct_llm"],
                value="ALL",
                label="Execution Mode Filter",
            ).classes("w-56")
            kpi_row = ui.row().classes("w-full gap-4 flex-wrap my-2")
            ledger_view = ui.code("").classes("w-full")

            def _refresh_ledger() -> None:
                selected = None if mode_filter.value == "ALL" else mode_filter.value
                summary = asdict(state.ledger.summarize(execution_mode=selected))
                kpi_row.clear()
                with kpi_row:
                    for key, label in [
                        ("closed_trades", "Closed"),
                        ("total_net_pnl_nok", "Net PnL (NOK)"),
                        ("total_modeled_costs_nok", "Costs (NOK)"),
                        ("win_rate_pct", "Win Rate (%)"),
                        ("avg_net_r", "Avg Net R"),
                        ("max_drawdown_nok", "Max DD (NOK)"),
                        ("excluded_count", "Excluded"),
                        ("vetoed_count", "Vetoed"),
                        ("shadow_count", "Shadow"),
                    ]:
                        with ui.card().classes("p-2 min-w-28"):
                            ui.label(label).classes("text-xs text-slate-400")
                            ui.label(str(summary[key])).classes("text-lg font-bold")
                rows = state.ledger.list_rows(limit=50, execution_mode=selected)
                ledger_view.set_content(json.dumps(rows, indent=2, default=str))

            mode_filter.on_value_change(lambda _: _refresh_ledger())
            ui.button("Refresh Ledger", on_click=_refresh_ledger)
            _refresh_ledger()

        # Tab 6: Heartbeats & Providers
        with ui.tab_panel(t_sys):
            jobs_col = ui.column().classes("w-full gap-2")

            def _refresh_jobs() -> None:
                jobs_col.clear()
                with jobs_col:
                    for job in state.heartbeats.list_jobs():
                        with ui.card().classes("w-full"):
                            with ui.row().classes("w-full items-center justify-between"):
                                ui.label(
                                    f"{job['job_id']} | {job['schedule_label']} | "
                                    f"paused={job['paused']} | last={job['last_status']}"
                                ).classes("font-semibold")
                                with ui.row().classes("gap-2"):

                                    def _pause(jid: str = job["job_id"]) -> None:
                                        state.heartbeats.pause_job(jid)
                                        _refresh_jobs()

                                    def _resume(jid: str = job["job_id"]) -> None:
                                        state.heartbeats.resume_job(jid)
                                        _refresh_jobs()

                                    async def _trigger(jid: str = job["job_id"]) -> None:
                                        await state.heartbeats.trigger_job(jid)
                                        _refresh_jobs()

                                    ui.button("Pause", on_click=_pause)
                                    ui.button("Resume", on_click=_resume)
                                    ui.button("Trigger Now", color="primary", on_click=_trigger)
                            ui.label(job["description"]).classes("text-sm text-slate-400")

            _refresh_jobs()
            ui.separator().classes("my-4")
            ui.label(f"Notifier Adapter: {state.notifier_backend} (disabled until Phase 6)").classes(
                "text-sm text-slate-300"
            )
            providers_code = ui.code(json.dumps(state.router.list_providers(), indent=2)).classes("w-full")

            def _reload_providers() -> None:
                state.router.reload()
                providers_code.set_content(json.dumps(state.router.list_providers(), indent=2))
                ui.notify("Reloaded providers.yaml")

            ui.button("Reload providers.yaml", on_click=_reload_providers)


def mount_control_ui(app: FastAPI, state: GatewayState, *, mount_path: str = "/ui") -> None:
    """Mount the NiceGUI Control UI onto the FastAPI gateway app."""
    global _ACTIVE_STATE, _PAGE_REGISTERED
    _ACTIVE_STATE = state
    if not _PAGE_REGISTERED:
        ui.page("/")(_build_control_ui_page)
        _PAGE_REGISTERED = True
    ui.run_with(
        app,
        title="Kaupklo Control UI",
        mount_path=mount_path,
        dark=True,
        show_welcome_message=False,
    )
