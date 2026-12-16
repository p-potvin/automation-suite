"""Storage path resolution, directory initialization, and safe filename helpers."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

REPO_ROOT: Path = Path(__file__).resolve().parent.parent
PREFERRED_DRIVES: tuple[str, ...] = ("E:\\", "F:\\", "G:\\")
WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_IDENTIFIER_RE = re.compile(r"[^A-Za-z0-9._-]+")


def resolve_data_dir(explicit: Optional[Union[str, Path]] = None) -> Path:
    """Resolve AUTOMATION_DATA_DIR preferring E:, F:, G: before repo fallback."""
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip()).expanduser().resolve()

    env_dir = os.getenv("AUTOMATION_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()

    for drive in PREFERRED_DRIVES:
        drive_path = Path(drive)
        if drive_path.exists():
            return (drive_path / "automation-suite-data").resolve()

    return (REPO_ROOT / ".data").resolve()


@dataclass(frozen=True)
class StoragePaths:
    repo_root: Path
    data_dir: Path
    browsers_dir: Path
    camoufox_dir: Path
    profiles_dir: Path
    artifacts_dir: Path
    sessions_artifacts_dir: Path
    qa_runs_dir: Path
    qa_targets_path: Path
    tmp_dir: Path
    logs_dir: Path
    db_path: Path
    scripts_dir: Path

    def ensure_dirs(self) -> None:
        for directory in (
            self.data_dir,
            self.browsers_dir,
            self.camoufox_dir,
            self.profiles_dir,
            self.artifacts_dir,
            self.sessions_artifacts_dir,
            self.qa_runs_dir,
            self.tmp_dir,
            self.logs_dir,
            self.scripts_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def build_storage_paths(data_dir: Optional[Union[str, Path]] = None) -> StoragePaths:
    resolved_root = resolve_data_dir(data_dir)
    return StoragePaths(
        repo_root=REPO_ROOT,
        data_dir=resolved_root,
        browsers_dir=resolved_root / "browsers",
        camoufox_dir=resolved_root / "camoufox",
        profiles_dir=resolved_root / "profiles",
        artifacts_dir=resolved_root / "artifacts",
        sessions_artifacts_dir=resolved_root / "artifacts" / "sessions",
        qa_runs_dir=resolved_root / "artifacts" / "qa_runs",
        qa_targets_path=resolved_root / "qa_targets.json",
        tmp_dir=resolved_root / "tmp",
        logs_dir=resolved_root / "logs",
        db_path=resolved_root / "automation_suite.db",
        scripts_dir=REPO_ROOT / "scripts",
    )


def init_storage(
    data_dir: Optional[Union[str, Path]] = None,
    set_playwright_env: bool = True,
) -> StoragePaths:
    """Initialize required storage directories and configure PLAYWRIGHT_BROWSERS_PATH."""
    paths = build_storage_paths(data_dir)
    paths.ensure_dirs()
    if set_playwright_env:
        current = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
        if not current:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(paths.browsers_dir)
    return paths


def sanitize_filename(name: str, default: str = "file", max_length: int = 180) -> str:
    """Sanitize a downloaded or uploaded filename, preventing traversal and reserved names."""
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    raw = raw.replace("..", "_")
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = default

    stem, dot, ext = cleaned.partition(".")
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    cleaned = f"{stem}{dot}{ext}" if dot else stem

    if len(cleaned) > max_length:
        if dot and len(ext) < 32:
            keep = max_length - len(ext) - 1
            cleaned = f"{stem[:max(1, keep)]}.{ext}"
        else:
            cleaned = cleaned[:max_length]

    return cleaned or default


def sanitize_identifier(value: str, default: str = "item", max_length: int = 80) -> str:
    """Sanitize an identifier (session id, profile slug, script stem)."""
    cleaned = _IDENTIFIER_RE.sub("_", str(value or "").strip()).strip("._-")
    if not cleaned or cleaned.upper() in WINDOWS_RESERVED_NAMES:
        return default
    return cleaned[:max_length]


def safe_join(base_dir: Path, *parts: str) -> Path:
    """Join path segments safely and verify the target stays inside base_dir."""
    base_resolved = base_dir.resolve()
    candidate = base_resolved
    for part in parts:
        if not part or part in {".", ".."}:
            raise ValueError(f"Unsafe path segment: {part!r}")
        if "/" in part or "\\" in part or ".." in part:
            raise ValueError(f"Path traversal not allowed in segment: {part!r}")
        candidate = candidate / part
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise ValueError(f"Resolved path escapes base directory: {resolved}")
    return resolved


def get_session_artifact_dir(
    paths: StoragePaths,
    session_id: str,
    subdir: Optional[str] = None,
) -> Path:
    """Create and return the artifact directory for a session (and optional subdir)."""
    safe_id = sanitize_identifier(session_id, default="session")
    target = safe_join(paths.sessions_artifacts_dir, safe_id)
    if subdir:
        safe_sub = sanitize_identifier(subdir, default="artifacts")
        target = safe_join(target, safe_sub)
    target.mkdir(parents=True, exist_ok=True)
    return target


__all__ = [
    "PREFERRED_DRIVES",
    "REPO_ROOT",
    "StoragePaths",
    "build_storage_paths",
    "get_session_artifact_dir",
    "init_storage",
    "resolve_data_dir",
    "safe_join",
    "sanitize_filename",
    "sanitize_identifier",
]
