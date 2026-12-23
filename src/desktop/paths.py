"""Cross-platform user-data directory resolution and safe first-run bootstrapping."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

import platformdirs
import yaml

from src.gateway.icm import atomic_write_text


@dataclass(frozen=True)
class DesktopPaths:
    root: Path
    config_dir: Path
    providers_path: Path
    policy_path: Path
    setup_marker_path: Path
    workspace_dir: Path
    data_dir: Path
    proxy_data_dir: Path
    gateway_data_dir: Path
    audit_path: Path
    kill_switch_path: Path
    ledger_db_path: Path


def find_bundle_root() -> Path:
    """Return the PyInstaller bundle root when frozen, otherwise the repository root."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent.parent


def resolve_desktop_paths(base_dir: Path | None = None) -> DesktopPaths:
    """Resolve OS-appropriate per-user data directory for NordClaw desktop runs."""
    if base_dir is not None:
        root = base_dir.resolve()
    elif os.environ.get("NORDCLAW_HOME"):
        root = Path(os.environ["NORDCLAW_HOME"]).expanduser().resolve()
    else:
        root = Path(platformdirs.user_data_dir("NordClaw", "NordClaw")).resolve()

    config_dir = root / "config"
    data_dir = root / "data"
    proxy_data_dir = data_dir / "proxy"
    gateway_data_dir = data_dir / "gateway"
    return DesktopPaths(
        root=root,
        config_dir=config_dir,
        providers_path=config_dir / "providers.yaml",
        policy_path=config_dir / "policy.yaml",
        setup_marker_path=config_dir / "setup_complete.json",
        workspace_dir=root / "workspace",
        data_dir=data_dir,
        proxy_data_dir=proxy_data_dir,
        gateway_data_dir=gateway_data_dir,
        audit_path=proxy_data_dir / "audit.jsonl",
        kill_switch_path=proxy_data_dir / "KILL_SWITCH",
        ledger_db_path=gateway_data_dir / "outcome_ledger.sqlite",
    )


def _copy_missing_tree(src_root: Path, dst_root: Path) -> None:
    if not src_root.exists():
        return
    for item in src_root.rglob("*"):
        rel = item.relative_to(src_root)
        target = dst_root / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def bootstrap_desktop_home(
    paths: DesktopPaths,
    *,
    template_root: Path | None = None,
) -> DesktopPaths:
    """Initialize starter config and ICM workspace without overwriting user data.

    Forces execution_mode="shadow" and direct_llm.confirm_opt_in=false on the very
    first desktop copy so non-technical users always start safely in shadow mode.
    """
    bundle = template_root or find_bundle_root()
    for directory in (
        paths.config_dir,
        paths.workspace_dir,
        paths.proxy_data_dir,
        paths.gateway_data_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    src_providers = bundle / "config" / "providers.yaml"
    if not paths.providers_path.exists() and src_providers.exists():
        shutil.copy2(src_providers, paths.providers_path)

    src_policy = bundle / "config" / "policy.yaml"
    if not paths.policy_path.exists() and src_policy.exists():
        raw_policy = yaml.safe_load(src_policy.read_text(encoding="utf-8")) or {}
        raw_policy["execution_mode"] = "shadow"
        raw_policy["kill_switch_file"] = str(paths.kill_switch_path)
        direct_cfg = dict(raw_policy.get("direct_llm") or {})
        direct_cfg["confirm_opt_in"] = False
        raw_policy["direct_llm"] = direct_cfg
        atomic_write_text(paths.policy_path, yaml.safe_dump(raw_policy, sort_keys=False))

    _copy_missing_tree(bundle / "workspace", paths.workspace_dir)
    return paths
