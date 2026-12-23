"""Cross-platform helper script to build and package the NordClaw standalone desktop bundle."""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tarfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.version import (
    BuildInfo,
    format_build_id,
    read_pyproject_version,
    resolve_git_sha,
    write_build_info,
)


def _default_archive_format() -> str:
    return "zip" if sys.platform.startswith("win") else "tar.gz"


def stamp_build_info(
    bundle_dir: Path,
    *,
    repo_root: Path | None = None,
    git_sha: str = "",
    tag: str = "",
) -> Path:
    """Write ``BUILD_INFO.json`` (version + 7-char Git hash build ID) into the bundle directory."""
    root = repo_root or REPO_ROOT
    pep440, semver = read_pyproject_version(root)
    full_sha = git_sha.strip().lower() if git_sha.strip() else resolve_git_sha(root)
    short_sha = full_sha[:7] if full_sha != "unknown" else "unknown"
    info = BuildInfo(
        version=semver,
        pep440_version=pep440,
        git_sha=full_sha,
        git_short_sha=short_sha,
        build_id=format_build_id(semver, short_sha),
        tag=tag.strip(),
        built_at_utc=datetime.now(UTC).isoformat(),
    )
    return write_build_info(bundle_dir / "BUILD_INFO.json", info)


def package_bundle(
    bundle_dir: Path,
    output_dir: Path,
    archive_name: str,
    archive_format: str,
    *,
    git_sha: str = "",
    tag: str = "",
    repo_root: Path | None = None,
) -> Path:
    """Stamp ``BUILD_INFO.json`` and package a PyInstaller bundle into a distributable archive."""
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"Desktop bundle directory does not exist: {bundle_dir}")
    if archive_format not in {"tar.gz", "zip"}:
        raise ValueError(f"Unsupported archive format: {archive_format!r}")

    stamp_build_info(bundle_dir, repo_root=repo_root, git_sha=git_sha, tag=tag)

    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir / f"{archive_name}.{archive_format}"
    tmp_path = output_dir / f".{archive_name}.{archive_format}.tmp"

    if archive_format == "tar.gz":
        with tarfile.open(tmp_path, "w:gz") as tar:
            tar.add(bundle_dir, arcname=bundle_dir.name)
    else:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(bundle_dir.rglob("*")):
                arcname = f"{bundle_dir.name}/{item.relative_to(bundle_dir).as_posix()}"
                if item.is_dir():
                    continue
                zinfo = zipfile.ZipInfo.from_file(item, arcname=arcname)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                with item.open("rb") as src:
                    zf.writestr(zinfo, src.read())

    os.replace(tmp_path, archive_path)
    return archive_path


def write_sha256_sums(files: list[Path], output_path: Path) -> Path:
    """Write a standard SHA256SUMS manifest for release archives."""
    lines: list[str] = []
    for path in sorted(files, key=lambda p: p.name):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}\n")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.tmp")
    tmp_path.write_text("".join(lines), encoding="utf-8")
    os.replace(tmp_path, output_path)
    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and optionally archive the NordClaw desktop bundle.")
    parser.add_argument(
        "--archive-name",
        default="",
        help="Optional archive base name (e.g. nordclaw-0.4.0-beta.1-b1f5144-linux-x64).",
    )
    parser.add_argument(
        "--archive-format",
        choices=("tar.gz", "zip"),
        default=_default_archive_format(),
        help="Archive format for --archive-name (default: zip on Windows, tar.gz on Linux/macOS).",
    )
    parser.add_argument(
        "--output-dir",
        default="dist/release",
        help="Directory where packaged release archives are written (default: dist/release).",
    )
    parser.add_argument(
        "--git-sha",
        default="",
        help="Explicit Git commit SHA to record in BUILD_INFO.json (auto-detected if omitted).",
    )
    parser.add_argument(
        "--tag",
        default="",
        help="Optional release tag to record in BUILD_INFO.json.",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip running PyInstaller and only package an existing dist/nordclaw directory.",
    )
    args = parser.parse_args(argv)

    if not args.skip_build:
        spec_path = REPO_ROOT / "packaging" / "nordclaw.spec"
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            str(spec_path),
        ]
        print(f"Running: {' '.join(cmd)}")
        rc = subprocess.call(cmd, cwd=REPO_ROOT)
        if rc != 0:
            return rc

    if args.archive_name:
        bundle_dir = REPO_ROOT / "dist" / "nordclaw"
        out_dir = Path(args.output_dir)
        if not out_dir.is_absolute():
            out_dir = REPO_ROOT / out_dir
        archive = package_bundle(
            bundle_dir=bundle_dir,
            output_dir=out_dir,
            archive_name=args.archive_name,
            archive_format=args.archive_format,
            git_sha=args.git_sha,
            tag=args.tag,
        )
        print(f"Packaged release archive: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
