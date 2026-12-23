# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building NordClaw standalone desktop bundles (Win/macOS/Linux)."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

ROOT = Path(SPECPATH).parent

datas = [
    (str(ROOT / "config"), "config"),
    (str(ROOT / "workspace"), "workspace"),
]
binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "keyring.backends",
    "src.proxy.mock_broker_mcp",
    "src.proxy.nordnet_guard",
    "src.gateway.app",
    "src.gateway.mcp_inspector",
    "src.gateway.ui",
    "src.quant.exchanges",
    "src.quant.news_sources",
    "src.quant.knowledge",
    "src.version",
]

for pkg in ("nicegui", "fastmcp"):
    pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_bins
    hiddenimports += pkg_hidden

datas += collect_data_files("mplfinance")
datas += copy_metadata("genai_prices")
datas += copy_metadata("pydantic-ai")
datas += copy_metadata("pydantic_ai_slim")

a = Analysis(
    [str(ROOT / "src" / "desktop" / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="nordclaw",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="nordclaw",
)
