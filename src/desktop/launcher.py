"""Local OS sidecar supervisor for NordClaw desktop mode (paper-mcp, guard, gateway)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import webbrowser
from dataclasses import dataclass, field
from typing import Any, Self

import httpx

from src.desktop.paths import DesktopPaths
from src.desktop.secrets import SecretStore, build_gateway_env, build_guard_env


def find_free_port(preferred: int) -> int:
    """Return preferred localhost port if available, otherwise allocate an ephemeral port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred))
            return int(sock.getsockname()[1])
        except OSError:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])


def _base_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "src.desktop.main"]


@dataclass
class DesktopSupervisor:
    paths: DesktopPaths
    secrets: SecretStore
    use_paper_broker: bool = True
    nordnet_mcp_url: str | None = None
    paper_port: int = field(default_factory=lambda: find_free_port(8002))
    guard_port: int = field(default_factory=lambda: find_free_port(8001))
    gateway_port: int = field(default_factory=lambda: find_free_port(8000))
    open_browser: bool = True
    _procs: list[tuple[str, subprocess.Popen[bytes]]] = field(default_factory=list, init=False)

    @property
    def url(self) -> str:
        suffix = "/ui/" if self.paths.setup_marker_path.exists() else "/ui/setup"
        return f"http://127.0.0.1:{self.gateway_port}{suffix}"

    @property
    def processes(self) -> list[tuple[str, subprocess.Popen[bytes]]]:
        return list(self._procs)

    def _resolve_upstream(self) -> tuple[bool, str]:
        if self.nordnet_mcp_url:
            return False, self.nordnet_mcp_url
        if self.paths.setup_marker_path.exists():
            try:
                meta = json.loads(self.paths.setup_marker_path.read_text(encoding="utf-8"))
                if meta.get("broker_mode") == "nordnet_mcp" and meta.get("nordnet_mcp_url"):
                    return False, str(meta["nordnet_mcp_url"])
            except (ValueError, OSError):
                pass
        if self.use_paper_broker:
            return True, f"http://127.0.0.1:{self.paper_port}/mcp"
        return False, f"http://127.0.0.1:{self.paper_port}/mcp"

    def start(self) -> None:
        if self._procs:
            return
        cmd_prefix = _base_command()
        start_paper, upstream_url = self._resolve_upstream()

        if start_paper:
            paper_env = dict(os.environ)
            paper_env["PAPER_MCP_HOST"] = "127.0.0.1"
            paper_env["PAPER_MCP_PORT"] = str(self.paper_port)
            self._procs.append(
                (
                    "paper-mcp",
                    subprocess.Popen(
                        [*cmd_prefix, "--role", "paper-mcp", "--port", str(self.paper_port)],
                        env=paper_env,
                        stdin=subprocess.DEVNULL,
                    ),
                )
            )

        guard_env = build_guard_env(
            self.paths,
            self.secrets,
            upstream_url=upstream_url,
            proxy_port=self.guard_port,
        )
        self._procs.append(
            (
                "nordclaw-guard",
                subprocess.Popen(
                    [*cmd_prefix, "--role", "guard", "--port", str(self.guard_port)],
                    env=guard_env,
                    stdin=subprocess.DEVNULL,
                ),
            )
        )

        gateway_env = build_gateway_env(
            self.paths,
            self.secrets,
            proxy_port=self.guard_port,
            gateway_port=self.gateway_port,
        )
        self._procs.append(
            (
                "nordclaw-gateway",
                subprocess.Popen(
                    [*cmd_prefix, "--role", "gateway", "--port", str(self.gateway_port)],
                    env=gateway_env,
                    stdin=subprocess.DEVNULL,
                ),
            )
        )

    def wait_until_ready(self, timeout_sec: float = 25.0) -> dict[str, Any]:
        health_url = f"http://127.0.0.1:{self.gateway_port}/api/health"
        deadline = time.monotonic() + timeout_sec
        last_error: Exception | None = None
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                for name, proc in self._procs:
                    if proc.poll() is not None:
                        raise RuntimeError(
                            f"Sidecar process '{name}' exited prematurely with code {proc.returncode}"
                        )
                try:
                    resp = client.get(health_url)
                    if resp.status_code == 200:
                        data = resp.json()
                        if self.open_browser:
                            webbrowser.open(self.url)
                        return data
                except httpx.HTTPError as exc:
                    last_error = exc
                time.sleep(0.2)
        raise TimeoutError(f"NordClaw Gateway did not become ready within {timeout_sec}s: {last_error}")

    def stop(self, timeout_sec: float = 5.0) -> None:
        for _name, proc in reversed(self._procs):
            if proc.poll() is None:
                proc.terminate()
        for _name, proc in reversed(self._procs):
            if proc.poll() is None:
                try:
                    proc.wait(timeout=timeout_sec)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=timeout_sec)
        self._procs.clear()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
