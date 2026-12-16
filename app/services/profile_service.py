"""Browser profile lifecycle, Firefox profile import, active conflict guard, and pool attachment."""

from __future__ import annotations

import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from app.db import DatabaseManager
from app.models import (
    ActiveProfileChecker,
    ProfileCreate,
    ProfileRecord,
    ProfileUpdate,
)
from app.services.cookie_service import CookieService
from app.storage import StoragePaths, safe_join, sanitize_identifier
from firefox_profile import (
    copy_firefox_profile,
    parse_profiles_ini,
    resolve_firefox_profile_dir,
)

log = logging.getLogger(__name__)

_CLONE_SKIP_DIRS = {"cache2", "startupCache", "minidumps", "ShaderCache", "GrShaderCache"}
_CLONE_SKIP_FILES = {
    "parent.lock",
    "lock",
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "sessionstore.jsonlz4",
    "sessionCheckpoints.json",
    "compatibility.ini",
}


class ProfileInUseError(RuntimeError):
    """Raised when attempting to clone or delete a profile currently active in a session."""


class ProfileNotFoundError(LookupError):
    """Raised when a requested profile or shared pool does not exist."""


class ProfileConflictError(ValueError):
    """Raised when profile name conflicts or input validation fails."""


def _copy_profile_dir_filtered(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return
    for entry in os.scandir(src):
        dst_path = dst / entry.name
        if entry.is_dir(follow_symlinks=False):
            if entry.name not in _CLONE_SKIP_DIRS:
                _copy_profile_dir_filtered(Path(entry.path), dst_path)
            continue
        if not entry.is_file(follow_symlinks=False) or entry.name in _CLONE_SKIP_FILES:
            continue
        try:
            shutil.copy2(entry.path, dst_path)
        except Exception as exc:
            log.debug("Skipped locked/unreadable profile file %s: %s", entry.path, exc)


class ProfileService:
    """Manages persistent browser profiles, Firefox imports, and cookie pool attachments."""

    def __init__(
        self,
        db: DatabaseManager,
        storage: StoragePaths,
        is_profile_active: Optional[ActiveProfileChecker] = None,
        cookie_service: Optional[CookieService] = None,
    ) -> None:
        self.db = db
        self.storage = storage
        self._is_profile_active = is_profile_active
        self.cookie_service = cookie_service or CookieService(db)

    def set_active_checker(self, checker: Optional[ActiveProfileChecker]) -> None:
        self._is_profile_active = checker

    def is_profile_active(self, profile_id: str) -> bool:
        if self._is_profile_active is None:
            return False
        try:
            return bool(self._is_profile_active(profile_id))
        except Exception:
            return False

    def _assert_not_active(self, profile_id: str, action: str) -> None:
        if self.is_profile_active(profile_id):
            raise ProfileInUseError(
                f"Cannot {action} profile '{profile_id}' while an active browser session is using it."
            )

    async def _build_record(self, row: Any) -> ProfileRecord:
        pid = str(row["id"])
        cnt_row = await self.db.fetchone(
            "SELECT COUNT(*) AS cnt FROM cookies WHERE profile_id = ?", (pid,)
        )
        pool_rows = await self.db.fetchall(
            "SELECT pool_id FROM profile_shared_pools WHERE profile_id = ? ORDER BY attached_at ASC",
            (pid,),
        )
        return ProfileRecord(
            id=pid,
            name=str(row["name"]),
            engine=str(row["engine"]),  # type: ignore[arg-type]
            dir_path=str(row["dir_path"]),
            user_agent=str(row["user_agent"]) if row["user_agent"] is not None else None,
            locale=str(row["locale"] or "en-US"),
            timezone=str(row["timezone"]) if row["timezone"] is not None else None,
            notes=str(row["notes"]) if row["notes"] is not None else None,
            cookie_count=int(cnt_row["cnt"]) if cnt_row else 0,
            shared_pool_ids=[str(r["pool_id"]) for r in pool_rows],
            is_active=self.is_profile_active(pid),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    async def list_profiles(self) -> list[ProfileRecord]:
        rows = await self.db.fetchall("SELECT * FROM profiles ORDER BY created_at DESC, name ASC")
        return [await self._build_record(r) for r in rows]

    async def get_profile(self, profile_id: str) -> Optional[ProfileRecord]:
        row = await self.db.fetchone("SELECT * FROM profiles WHERE id = ?", (profile_id,))
        if not row:
            return None
        return await self._build_record(row)

    async def get_profile_dir(self, profile_id: str) -> Optional[Path]:
        row = await self.db.fetchone("SELECT dir_path FROM profiles WHERE id = ?", (profile_id,))
        if not row:
            return None
        path = Path(str(row["dir_path"])).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    async def _ensure_unique_name(self, name: str, exclude_id: Optional[str] = None) -> str:
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Profile name cannot be empty.")
        row = await self.db.fetchone(
            "SELECT id FROM profiles WHERE LOWER(name) = LOWER(?)", (cleaned,)
        )
        if row is not None and str(row["id"]) != exclude_id:
            raise ProfileConflictError(f"Profile name already exists: {cleaned}")
        return cleaned

    def _allocate_profile_dir(self, profile_id: str) -> Path:
        self.storage.profiles_dir.mkdir(parents=True, exist_ok=True)
        profile_dir = safe_join(self.storage.profiles_dir, profile_id)
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir

    async def create_profile(self, data: ProfileCreate) -> ProfileRecord:
        name = await self._ensure_unique_name(data.name)
        slug = sanitize_identifier(name.lower().replace(" ", "_"), default="profile", max_length=32)
        profile_id = f"prof_{slug}_{uuid.uuid4().hex[:8]}"
        profile_dir = self._allocate_profile_dir(profile_id)
        now = int(time.time())

        await self.db.execute(
            """
            INSERT INTO profiles (
                id, name, engine, dir_path, user_agent, locale, timezone, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                name,
                data.engine,
                str(profile_dir),
                data.user_agent,
                data.locale or "en-US",
                data.timezone,
                data.notes,
                now,
                now,
            ),
        )
        created = await self.get_profile(profile_id)
        if created is None:
            raise RuntimeError("Failed to load newly created profile.")
        return created

    async def update_profile(self, profile_id: str, data: ProfileUpdate) -> ProfileRecord:
        existing = await self.get_profile(profile_id)
        if existing is None:
            raise ProfileNotFoundError(f"Profile not found: {profile_id}")

        updates = data.model_dump(exclude_unset=True)
        name = existing.name
        if "name" in updates and updates["name"] is not None:
            name = await self._ensure_unique_name(str(updates["name"]), exclude_id=profile_id)

        user_agent = updates["user_agent"] if "user_agent" in updates else existing.user_agent
        locale = (updates["locale"] or "en-US") if "locale" in updates else existing.locale
        timezone = updates["timezone"] if "timezone" in updates else existing.timezone
        notes = updates["notes"] if "notes" in updates else existing.notes
        now = int(time.time())

        await self.db.execute(
            """
            UPDATE profiles
            SET name = ?, user_agent = ?, locale = ?, timezone = ?, notes = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, user_agent, locale, timezone, notes, now, profile_id),
        )
        updated = await self.get_profile(profile_id)
        if updated is None:
            raise ProfileNotFoundError(f"Profile not found: {profile_id}")
        return updated

    async def clone_profile(self, profile_id: str, new_name: str) -> ProfileRecord:
        self._assert_not_active(profile_id, "clone")

        source = await self.get_profile(profile_id)
        if source is None:
            raise ProfileNotFoundError(f"Profile not found: {profile_id}")

        target_name = await self._ensure_unique_name(new_name)
        slug = sanitize_identifier(target_name.lower().replace(" ", "_"), default="profile", max_length=32)
        new_id = f"prof_{slug}_{uuid.uuid4().hex[:8]}"
        target_dir = self._allocate_profile_dir(new_id)

        _copy_profile_dir_filtered(Path(source.dir_path), target_dir)

        now = int(time.time())
        async with self.db.write_connection() as conn:
            await conn.execute(
                """
                INSERT INTO profiles (
                    id, name, engine, dir_path, user_agent, locale, timezone, notes, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    target_name,
                    source.engine,
                    str(target_dir),
                    source.user_agent,
                    source.locale,
                    source.timezone,
                    source.notes,
                    now,
                    now,
                ),
            )
            # Clone shared pool attachments
            pool_rows = await (
                await conn.execute(
                    "SELECT pool_id FROM profile_shared_pools WHERE profile_id = ?",
                    (profile_id,),
                )
            ).fetchall()
            for pr in pool_rows:
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO profile_shared_pools (profile_id, pool_id, attached_at)
                    VALUES (?, ?, ?)
                    """,
                    (new_id, str(pr["pool_id"]), now),
                )

            # Clone profile-bound cookies
            cookie_rows = await (
                await conn.execute(
                    """
                    SELECT name, value, domain, path, expires, http_only, secure, same_site
                    FROM cookies WHERE profile_id = ?
                    """,
                    (profile_id,),
                )
            ).fetchall()
            for ck in cookie_rows:
                await conn.execute(
                    """
                    INSERT INTO cookies (
                        id, profile_id, pool_id, name, value, domain, path,
                        expires, http_only, secure, same_site, updated_at
                    )
                    VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"ck_{uuid.uuid4().hex[:12]}",
                        new_id,
                        ck["name"],
                        ck["value"],
                        ck["domain"],
                        ck["path"],
                        ck["expires"],
                        ck["http_only"],
                        ck["secure"],
                        ck["same_site"],
                        now,
                    ),
                )

        cloned = await self.get_profile(new_id)
        if cloned is None:
            raise RuntimeError("Failed to read cloned profile.")
        return cloned

    async def delete_profile(self, profile_id: str) -> bool:
        self._assert_not_active(profile_id, "delete")

        existing = await self.get_profile(profile_id)
        if existing is None:
            return False

        deleted = await self.db.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        if deleted <= 0:
            return False

        try:
            profiles_base = self.storage.profiles_dir.resolve()
            dir_path = Path(existing.dir_path).resolve()
            if dir_path.exists() and dir_path.is_relative_to(profiles_base) and dir_path != profiles_base:
                shutil.rmtree(dir_path, ignore_errors=True)
        except Exception as exc:
            log.warning("Failed to remove directory for deleted profile %s: %s", profile_id, exc)
        return True

    def _resolve_firefox_source(self, source_path_or_name: Optional[str]) -> Path:
        candidate_raw = (source_path_or_name or "").strip()
        if not candidate_raw or candidate_raw.lower() == "default":
            return Path(resolve_firefox_profile_dir()).resolve()

        direct_path = Path(candidate_raw).expanduser()
        if direct_path.exists() and direct_path.is_dir():
            return direct_path.resolve()

        # Check Mozilla Firefox profiles.ini by profile Name or Path fragment
        app_data = os.getenv("APPDATA")
        if app_data:
            profiles_ini = Path(app_data) / "Mozilla" / "Firefox" / "profiles.ini"
            if profiles_ini.exists():
                entries = parse_profiles_ini(profiles_ini.read_text(encoding="utf-8", errors="ignore"))
                matched = next(
                    (
                        p
                        for p in entries
                        if (p.get("Name") or "").lower() == candidate_raw.lower()
                        or candidate_raw.lower() in (p.get("Path") or "").lower()
                    ),
                    None,
                )
                if matched and matched.get("Path"):
                    raw_path = matched["Path"]
                    resolved = (
                        (Path(app_data) / "Mozilla" / "Firefox" / raw_path)
                        if matched.get("IsRelative") != "0"
                        else Path(raw_path)
                    )
                    if resolved.exists():
                        return resolved.resolve()

        raise FileNotFoundError(f"Firefox profile source not found: {source_path_or_name}")

    async def import_firefox_profile(
        self,
        source_path_or_name: Optional[str] = None,
        new_name: Optional[str] = None,
    ) -> ProfileRecord:
        if new_name is not None and not new_name.strip():
            raise ValueError("Profile name cannot be empty.")
        source_dir = self._resolve_firefox_source(source_path_or_name)
        base_name = (new_name or f"firefox-{source_dir.name}").strip()

        # Ensure unique name if importing repeatedly with default name
        candidate_name = base_name
        suffix = 1
        while True:
            existing = await self.db.fetchone(
                "SELECT id FROM profiles WHERE LOWER(name) = LOWER(?)", (candidate_name,)
            )
            if existing is None:
                break
            if new_name:
                raise ProfileConflictError(f"Profile name already exists: {new_name}")
            suffix += 1
            candidate_name = f"{base_name}-{suffix}"

        slug = sanitize_identifier(candidate_name.lower().replace(" ", "_"), default="firefox", max_length=32)
        profile_id = f"prof_{slug}_{uuid.uuid4().hex[:8]}"
        target_dir = self._allocate_profile_dir(profile_id)

        copy_firefox_profile(str(source_dir), str(target_dir))

        now = int(time.time())
        await self.db.execute(
            """
            INSERT INTO profiles (
                id, name, engine, dir_path, user_agent, locale, timezone, notes, created_at, updated_at
            )
            VALUES (?, ?, 'camoufox', ?, NULL, 'en-US', NULL, ?, ?, ?)
            """,
            (
                profile_id,
                candidate_name,
                str(target_dir),
                f"Imported from Firefox profile: {source_dir.name}",
                now,
                now,
            ),
        )
        created = await self.get_profile(profile_id)
        if created is None:
            raise RuntimeError("Failed to load imported Firefox profile.")
        return created

    async def attach_shared_pool(self, profile_id: str, pool_id: str) -> ProfileRecord:
        profile = await self.get_profile(profile_id)
        if profile is None:
            raise ProfileNotFoundError(f"Profile not found: {profile_id}")
        pool = await self.cookie_service.get_pool(pool_id)
        if pool is None:
            raise ProfileNotFoundError(f"Cookie pool not found: {pool_id}")

        await self.db.execute(
            """
            INSERT OR IGNORE INTO profile_shared_pools (profile_id, pool_id, attached_at)
            VALUES (?, ?, ?)
            """,
            (profile_id, pool_id, int(time.time())),
        )
        updated = await self.get_profile(profile_id)
        assert updated is not None
        return updated

    async def detach_shared_pool(self, profile_id: str, pool_id: str) -> ProfileRecord:
        profile = await self.get_profile(profile_id)
        if profile is None:
            raise ProfileNotFoundError(f"Profile not found: {profile_id}")
        await self.db.execute(
            "DELETE FROM profile_shared_pools WHERE profile_id = ? AND pool_id = ?",
            (profile_id, pool_id),
        )
        updated = await self.get_profile(profile_id)
        assert updated is not None
        return updated

    async def resolve_launch_cookies(self, profile_id: str) -> list[dict[str, Any]]:
        profile = await self.get_profile(profile_id)
        if profile is None:
            raise ProfileNotFoundError(f"Profile not found: {profile_id}")
        return await self.cookie_service.resolve_launch_cookies(profile_id)


__all__ = [
    "ProfileConflictError",
    "ProfileInUseError",
    "ProfileNotFoundError",
    "ProfileService",
]
