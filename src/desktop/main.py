"""Unified desktop entrypoint dispatching launcher, paper-mcp, guard, and gateway roles."""

from __future__ import annotations

import argparse
import multiprocessing
import os
import signal
import sys
import time
from pathlib import Path

# Prevent Pydantic plugins (e.g. logfire) from calling inspect.getsource() inside PyInstaller bundles.
os.environ.setdefault("PYDANTIC_DISABLE_PLUGINS", "__all__")

from src.desktop.launcher import DesktopSupervisor, find_free_port
from src.desktop.paths import bootstrap_desktop_home, resolve_desktop_paths
from src.desktop.secrets import OSKeyringSecretStore


def _run_paper_mcp(port: int) -> None:
    from src.proxy.mock_broker_mcp import build_mock_broker_mcp

    server, _ = build_mock_broker_mcp()
    server.run(transport="http", host="127.0.0.1", port=port)


def _run_guard(port: int) -> None:
    os.environ["PROXY_TRANSPORT"] = "http"
    os.environ["PROXY_HOST"] = "127.0.0.1"
    os.environ["PROXY_PORT"] = str(port)
    from src.proxy.nordnet_guard import main as guard_main

    guard_main()


def _run_gateway(port: int) -> None:
    os.environ["GATEWAY_HOST"] = "127.0.0.1"
    os.environ["GATEWAY_PORT"] = str(port)
    from src.gateway.app import main as gateway_main

    gateway_main()


def _run_launcher(home_dir: Path | None, gateway_port: int | None, open_browser: bool) -> None:
    paths = bootstrap_desktop_home(resolve_desktop_paths(home_dir))
    secrets = OSKeyringSecretStore()
    supervisor = DesktopSupervisor(
        paths=paths,
        secrets=secrets,
        gateway_port=gateway_port if gateway_port is not None else find_free_port(8000),
        open_browser=open_browser,
    )

    stop_requested = False

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    supervisor.start()
    try:
        supervisor.wait_until_ready()
        print(f"NordClaw is running at {supervisor.url} (Ctrl+C to stop).", flush=True)
        while not stop_requested:
            for name, proc in supervisor.processes:
                if proc.poll() is not None:
                    print(f"Sidecar {name} exited with code {proc.returncode}.", file=sys.stderr)
                    stop_requested = True
                    break
            time.sleep(0.5)
    finally:
        supervisor.stop()


def main(argv: list[str] | None = None) -> None:
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser(description="NordClaw Desktop App & Sidecar Runner")
    parser.add_argument(
        "--role",
        choices=["launcher", "paper-mcp", "guard", "gateway"],
        default="launcher",
        help="Process role to execute.",
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=None,
        help="Override NordClaw user data directory (defaults to OS app-data folder).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override localhost port for the selected role.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the Web Control UI in the default browser.",
    )
    args = parser.parse_args(argv)

    if args.role == "paper-mcp":
        _run_paper_mcp(args.port or int(os.environ.get("PAPER_MCP_PORT", "8002")))
    elif args.role == "guard":
        _run_guard(args.port or int(os.environ.get("PROXY_PORT", "8001")))
    elif args.role == "gateway":
        _run_gateway(args.port or int(os.environ.get("GATEWAY_PORT", "8000")))
    else:
        _run_launcher(args.home, args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
