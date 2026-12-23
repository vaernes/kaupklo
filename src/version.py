"""Single-source release versioning and Git-hash build ID helpers for NordClaw.

Versioning rule:
- Source of truth is ``pyproject.toml`` (PEP 440, e.g. ``1.0.0b1`` -> SemVer ``1.0.0-beta.1``).
- Every build carries the 7-character Git commit SHA as its build ID:
  - SemVer build metadata (app, ``/api/health``, ``BUILD_INFO.json``): ``1.0.0-beta.1+<sha7>``
  - URL-safe release archive prefix: ``nordclaw-1.0.0-beta.1-<sha7>``
- Release tags must match ``pyproject.toml`` using either:
  - ``vMAJOR.MINOR.PATCH`` (stable)
  - ``vMAJOR.MINOR.PATCH-(alpha|beta|rc).N`` (pre-release)
  - ``vMAJOR.MINOR.PATCH(?:-(?:alpha|beta|rc).N)?-<sha7>`` (commit-pinned snapshot pre-release)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

_PEP440_RE = re.compile(
    r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:(?P<pre_kind>a|b|rc)(?P<pre_num>\d+))?$"
)
_PRE_MAP = {"a": "alpha", "b": "beta", "rc": "rc"}
_RELEASE_TAG_RE = re.compile(
    r"^v(?P<base>\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?)(?:-(?P<hash>[0-9a-f]{7}))?$"
)
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_FALLBACK_PEP440 = "1.0.0b1"


@dataclass(frozen=True)
class BuildInfo:
    version: str
    pep440_version: str
    git_sha: str
    git_short_sha: str
    build_id: str
    tag: str = ""
    built_at_utc: str = ""


def pep440_to_semver(pep440_version: str) -> str:
    """Convert a NordClaw PEP 440 version string (e.g. ``1.0.0b1``) to SemVer (``1.0.0-beta.1``)."""
    cleaned = pep440_version.strip()
    match = _PEP440_RE.match(cleaned)
    if not match:
        raise ValueError(
            f"Invalid PEP 440 version {pep440_version!r}; expected MAJOR.MINOR.PATCH[(a|b|rc)N]"
        )
    base = f"{match.group('major')}.{match.group('minor')}.{match.group('patch')}"
    pre_kind = match.group("pre_kind")
    if pre_kind:
        return f"{base}-{_PRE_MAP[pre_kind]}.{match.group('pre_num')}"
    return base


def read_pyproject_version(repo_root: Path | None = None) -> tuple[str, str]:
    """Return ``(pep440_version, semver_version)`` from ``pyproject.toml`` or installed metadata."""
    root = repo_root or Path(__file__).resolve().parent.parent
    pyproject = root / "pyproject.toml"
    if pyproject.exists():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        pep440 = str(data.get("project", {}).get("version", "")).strip()
        if pep440:
            return pep440, pep440_to_semver(pep440)
    try:
        pep440 = metadata.version("nordclaw")
        return pep440, pep440_to_semver(pep440)
    except metadata.PackageNotFoundError:
        return _FALLBACK_PEP440, pep440_to_semver(_FALLBACK_PEP440)


def resolve_git_sha(repo_root: Path | None = None, *, short: bool = False) -> str:
    """Resolve the current Git commit SHA from environment or ``git rev-parse``."""
    for env_key in ("NORDCLAW_GIT_SHA", "GITHUB_SHA"):
        candidate = os.environ.get(env_key, "").strip()
        if _HEX_SHA_RE.match(candidate):
            lowered = candidate.lower()
            return lowered[:7] if short else lowered

    root = repo_root or Path(__file__).resolve().parent.parent
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        if _HEX_SHA_RE.match(out):
            lowered = out.lower()
            return lowered[:7] if short else lowered
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def format_build_id(semver: str, git_short_sha: str) -> str:
    """Format SemVer build metadata with the 7-char Git hash (``<semver>+<sha7>``)."""
    sha = git_short_sha.strip().lower()
    if _HEX_SHA_RE.match(sha):
        return f"{semver}+{sha[:7]}"
    return semver


def format_asset_prefix(semver: str, git_short_sha: str) -> str:
    """Format a URL- and filesystem-safe release archive prefix (``nordclaw-<semver>-<sha7>``)."""
    sha = git_short_sha.strip().lower()
    if not _HEX_SHA_RE.match(sha):
        raise ValueError(f"Release builds require a valid hex git SHA, got {git_short_sha!r}")
    return f"nordclaw-{semver}-{sha[:7]}"


def validate_release_tag(
    tag: str,
    expected_semver: str,
    git_short_sha: str | None = None,
) -> dict[str, Any]:
    """Validate that a release tag follows NordClaw's versioning & Git-hash rule."""
    cleaned = tag.strip()
    match = _RELEASE_TAG_RE.match(cleaned)
    if not match:
        raise ValueError(
            f"Invalid release tag {tag!r}. Expected vMAJOR.MINOR.PATCH, "
            "vMAJOR.MINOR.PATCH-(alpha|beta|rc).N, or either with -<7-char-git-sha>."
        )
    base = match.group("base")
    hash_suffix = match.group("hash") or ""
    if base != expected_semver:
        raise ValueError(
            f"Release tag {tag!r} has base version {base!r}, which does not match "
            f"pyproject.toml version {expected_semver!r}. Bump pyproject.toml first."
        )
    if hash_suffix and git_short_sha:
        expected_sha = git_short_sha.strip().lower()[:7]
        if hash_suffix != expected_sha:
            raise ValueError(
                f"Release tag {tag!r} hash suffix {hash_suffix!r} does not match "
                f"HEAD commit short SHA {expected_sha!r}."
            )
    is_prerelease = ("-" in base) or bool(hash_suffix)
    return {
        "tag": cleaned,
        "semver": base,
        "hash_suffix": hash_suffix,
        "is_prerelease": is_prerelease,
    }


def resolve_release_metadata(
    repo_root: Path | None = None,
    *,
    ref_type: str = "",
    ref_name: str = "",
    publish_mode: str = "dry_run",
    custom_tag: str = "",
    prerelease_override: str = "auto",
    git_sha: str = "",
) -> dict[str, Any]:
    """Resolve and validate full build/release metadata for CI and local packaging."""
    root = repo_root or Path(__file__).resolve().parent.parent
    pep440, semver = read_pyproject_version(root)
    full_sha = git_sha.strip().lower() if _HEX_SHA_RE.match(git_sha.strip()) else resolve_git_sha(root)
    short_sha = full_sha[:7] if _HEX_SHA_RE.match(full_sha) else "unknown"
    build_id = format_build_id(semver, short_sha)
    asset_prefix = format_asset_prefix(semver, short_sha) if short_sha != "unknown" else f"nordclaw-{semver}"

    should_publish = False
    release_tag = ""
    is_prerelease = "-" in semver

    if ref_type == "tag" and ref_name:
        validated = validate_release_tag(ref_name, semver, git_short_sha=short_sha)
        should_publish = True
        release_tag = validated["tag"]
        is_prerelease = validated["is_prerelease"]
    elif publish_mode == "version_with_hash":
        if short_sha == "unknown":
            raise ValueError("Cannot publish version_with_hash without a valid Git commit SHA.")
        candidate = f"v{semver}-{short_sha}"
        validated = validate_release_tag(candidate, semver, git_short_sha=short_sha)
        should_publish = True
        release_tag = validated["tag"]
        is_prerelease = True
    elif publish_mode == "version_tag":
        candidate = custom_tag.strip() or f"v{semver}"
        validated = validate_release_tag(candidate, semver, git_short_sha=short_sha)
        should_publish = True
        release_tag = validated["tag"]
        is_prerelease = validated["is_prerelease"]
    elif publish_mode != "dry_run":
        raise ValueError(
            f"Unknown publish_mode {publish_mode!r}; expected 'dry_run', 'version_tag', or 'version_with_hash'."
        )

    if prerelease_override == "true":
        is_prerelease = True
    elif prerelease_override == "false":
        is_prerelease = False

    return {
        "pep440_version": pep440,
        "version": semver,
        "git_sha": full_sha,
        "git_short_sha": short_sha,
        "build_id": build_id,
        "asset_prefix": asset_prefix,
        "should_publish": should_publish,
        "release_tag": release_tag,
        "is_prerelease": is_prerelease,
    }


def _find_bundled_build_info() -> Path | None:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "BUILD_INFO.json")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "BUILD_INFO.json")
    for path in candidates:
        if path.exists():
            return path
    return None


def get_build_info(repo_root: Path | None = None) -> BuildInfo:
    """Return runtime build info (bundled ``BUILD_INFO.json`` first, then ``pyproject.toml`` + git)."""
    bundled = _find_bundled_build_info()
    if bundled is not None:
        try:
            raw = json.loads(bundled.read_text(encoding="utf-8"))
            return BuildInfo(
                version=str(raw["version"]),
                pep440_version=str(raw.get("pep440_version", "")),
                git_sha=str(raw.get("git_sha", "unknown")),
                git_short_sha=str(raw.get("git_short_sha", "unknown")),
                build_id=str(raw.get("build_id", raw["version"])),
                tag=str(raw.get("tag", "")),
                built_at_utc=str(raw.get("built_at_utc", "")),
            )
        except (OSError, KeyError, ValueError):
            pass

    pep440, semver = read_pyproject_version(repo_root)
    full_sha = resolve_git_sha(repo_root)
    short_sha = full_sha[:7] if _HEX_SHA_RE.match(full_sha) else "unknown"
    return BuildInfo(
        version=semver,
        pep440_version=pep440,
        git_sha=full_sha,
        git_short_sha=short_sha,
        build_id=format_build_id(semver, short_sha),
    )


def write_build_info(target_path: Path, build_info: BuildInfo) -> Path:
    """Atomically write ``BUILD_INFO.json`` into a desktop bundle."""
    payload = asdict(build_info)
    if not payload.get("built_at_utc"):
        payload["built_at_utc"] = datetime.now(UTC).isoformat()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, target_path)
    return target_path


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and emit NordClaw release metadata.")
    parser.add_argument("--ref-type", default="")
    parser.add_argument("--ref-name", default="")
    parser.add_argument("--publish-mode", default="dry_run")
    parser.add_argument("--custom-tag", default="")
    parser.add_argument("--prerelease", default="auto")
    parser.add_argument("--git-sha", default="")
    parser.add_argument("--github-output", default="", help="Optional path to $GITHUB_OUTPUT file.")
    args = parser.parse_args(argv)

    meta = resolve_release_metadata(
        ref_type=args.ref_type,
        ref_name=args.ref_name,
        publish_mode=args.publish_mode,
        custom_tag=args.custom_tag,
        prerelease_override=args.prerelease,
        git_sha=args.git_sha,
    )
    if args.github_output:
        lines = [
            f"{k}={str(v).lower() if isinstance(v, bool) else v}\n"
            for k, v in meta.items()
        ]
        with Path(args.github_output).open("a", encoding="utf-8") as fh:
            fh.writelines(lines)
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
