"""Cookie scoping, shared pools, Playwright JSON import/export, and launch merge service."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Literal, Optional

from app.config import MASKED_SECRET
from app.db import DatabaseManager
from app.models import CookieItem, CookiePoolCreate, CookiePoolRecord

log = logging.getLogger(__name__)

_VALID_SAME_SITE: dict[str, Literal["Strict", "Lax", "None"]] = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": "Lax",
}


class CookieNotFoundError(LookupError):
    """Raised when a requested cookie or cookie pool does not exist."""


class CookieValidationError(ValueError):
    """Raised when cookie scoping or payload validation fails."""


def normalize_same_site(value: Optional[str]) -> Optional[Literal["Strict", "Lax", "None"]]:
    if value is None:
        return "Lax"
    cleaned = str(value).strip().lower()
    if not cleaned:
        return "Lax"
    return _VALID_SAME_SITE.get(cleaned, "Lax")


def _cookie_conflict_key(cookie: dict[str, Any]) -> tuple[str, str, str]:
    name = str(cookie.get("name", ""))
    domain = str(cookie.get("domain", "")).lower()
    path = str(cookie.get("path") or "/")
    return (name, domain, path)


def to_playwright_cookie(raw: dict[str, Any]) -> dict[str, Any]:
    """Convert an internal row or CookieItem dict to Playwright cookie JSON format."""
    cookie: dict[str, Any] = {
        "name": str(raw["name"]),
        "value": str(raw["value"]),
        "domain": str(raw["domain"]),
        "path": str(raw.get("path") or "/"),
        "httpOnly": bool(raw.get("http_only", raw.get("httpOnly", False))),
        "secure": bool(raw.get("secure", False)),
        "sameSite": normalize_same_site(raw.get("same_site", raw.get("sameSite"))) or "Lax",
    }
    expires = raw.get("expires")
    if expires is not None:
        try:
            exp_val = float(expires)
            if exp_val > 0:
                cookie["expires"] = exp_val
        except (TypeError, ValueError):
            pass
    return cookie


def merge_cookies(
    shared_cookies: list[dict[str, Any]],
    bound_cookies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Merge shared-pool cookies with profile-bound cookies.
    Conflict key is (name, domain, path); profile-bound cookies always override shared ones.
    """
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in shared_cookies:
        pw_cookie = to_playwright_cookie(entry)
        merged[_cookie_conflict_key(pw_cookie)] = pw_cookie
    for entry in bound_cookies:
        pw_cookie = to_playwright_cookie(entry)
        merged[_cookie_conflict_key(pw_cookie)] = pw_cookie
    return list(merged.values())


def _row_to_cookie_item(row: Any, unmask: bool = False) -> CookieItem:
    raw_value = str(row["value"]) if row["value"] is not None else ""
    has_value = len(raw_value) > 0
    if unmask:
        display_value = raw_value
        masked = False
    else:
        display_value = MASKED_SECRET if has_value else ""
        masked = has_value

    return CookieItem(
        id=str(row["id"]),
        profile_id=str(row["profile_id"]) if row["profile_id"] is not None else None,
        pool_id=str(row["pool_id"]) if row["pool_id"] is not None else None,
        name=str(row["name"]),
        value=display_value,
        has_value=has_value,
        masked=masked,
        domain=str(row["domain"]),
        path=str(row["path"] or "/"),
        expires=float(row["expires"]) if row["expires"] is not None else None,
        http_only=bool(row["http_only"]),
        secure=bool(row["secure"]),
        same_site=normalize_same_site(row["same_site"]),
        updated_at=int(row["updated_at"]) if row["updated_at"] is not None else None,
    )


class CookieService:
    """Manages profile-bound cookies, shared cookie pools, masking, and merging."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    @staticmethod
    def _validate_scope(profile_id: Optional[str], pool_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
        p_id = profile_id.strip() if isinstance(profile_id, str) and profile_id.strip() else None
        s_id = pool_id.strip() if isinstance(pool_id, str) and pool_id.strip() else None
        if bool(p_id) == bool(s_id):
            raise CookieValidationError(
                "Cookie must belong to either profile_id OR pool_id (mutually exclusive)."
            )
        return p_id, s_id

    async def _ensure_scope_exists(self, profile_id: Optional[str], pool_id: Optional[str]) -> None:
        if profile_id is not None:
            row = await self.db.fetchone("SELECT id FROM profiles WHERE id = ?", (profile_id,))
            if not row:
                raise CookieNotFoundError(f"Profile not found: {profile_id}")
        if pool_id is not None:
            row = await self.db.fetchone("SELECT id FROM cookie_pools WHERE id = ?", (pool_id,))
            if not row:
                raise CookieNotFoundError(f"Cookie pool not found: {pool_id}")

    async def list_cookies(
        self,
        profile_id: Optional[str] = None,
        pool_id: Optional[str] = None,
        domain: Optional[str] = None,
        unmask: bool = False,
    ) -> list[CookieItem]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id is not None:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        if pool_id is not None:
            clauses.append("pool_id = ?")
            params.append(pool_id)
        if domain is not None and domain.strip():
            clauses.append("LOWER(domain) LIKE ?")
            params.append(f"%{domain.strip().lower()}%")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self.db.fetchall(
            f"""
            SELECT id, profile_id, pool_id, name, value, domain, path,
                   expires, http_only, secure, same_site, updated_at
            FROM cookies
            {where_sql}
            ORDER BY domain ASC, path ASC, name ASC
            """,
            params,
        )
        return [_row_to_cookie_item(r, unmask=unmask) for r in rows]

    async def get_cookie(self, cookie_id: str, unmask: bool = False) -> Optional[CookieItem]:
        row = await self.db.fetchone(
            """
            SELECT id, profile_id, pool_id, name, value, domain, path,
                   expires, http_only, secure, same_site, updated_at
            FROM cookies
            WHERE id = ?
            """,
            (cookie_id,),
        )
        if not row:
            return None
        return _row_to_cookie_item(row, unmask=unmask)

    async def upsert_cookie(self, item: CookieItem, unmask: bool = False) -> CookieItem:
        profile_id, pool_id = self._validate_scope(item.profile_id, item.pool_id)
        if not item.name or not item.domain:
            raise CookieValidationError("Cookie name and domain are required.")
        await self._ensure_scope_exists(profile_id, pool_id)

        path = item.path or "/"
        same_site = normalize_same_site(item.same_site) or "Lax"
        now = int(time.time())

        # Resolve existing row by id or unique scope key so masked updates preserve value
        existing_row = None
        if item.id:
            existing_row = await self.db.fetchone("SELECT * FROM cookies WHERE id = ?", (item.id,))
        if existing_row is None:
            if profile_id is not None:
                existing_row = await self.db.fetchone(
                    "SELECT * FROM cookies WHERE profile_id = ? AND name = ? AND domain = ? AND path = ?",
                    (profile_id, item.name, item.domain, path),
                )
            else:
                existing_row = await self.db.fetchone(
                    "SELECT * FROM cookies WHERE pool_id = ? AND name = ? AND domain = ? AND path = ?",
                    (pool_id, item.name, item.domain, path),
                )

        if existing_row is not None and (
            item.value == MASKED_SECRET or (item.masked and item.value == "")
        ):
            resolved_value = str(existing_row["value"])
        else:
            resolved_value = str(item.value)

        cookie_id = str(existing_row["id"]) if existing_row is not None else (item.id or f"ck_{uuid.uuid4().hex[:12]}")

        async with self.db.write_connection() as conn:
            if existing_row is not None:
                await conn.execute(
                    """
                    UPDATE cookies
                    SET profile_id = ?, pool_id = ?, name = ?, value = ?, domain = ?, path = ?,
                        expires = ?, http_only = ?, secure = ?, same_site = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        profile_id,
                        pool_id,
                        item.name,
                        resolved_value,
                        item.domain,
                        path,
                        item.expires,
                        int(bool(item.http_only)),
                        int(bool(item.secure)),
                        same_site,
                        now,
                        cookie_id,
                    ),
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO cookies (
                        id, profile_id, pool_id, name, value, domain, path,
                        expires, http_only, secure, same_site, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cookie_id,
                        profile_id,
                        pool_id,
                        item.name,
                        resolved_value,
                        item.domain,
                        path,
                        item.expires,
                        int(bool(item.http_only)),
                        int(bool(item.secure)),
                        same_site,
                        now,
                    ),
                )

        saved = await self.get_cookie(cookie_id, unmask=unmask)
        if saved is None:
            raise RuntimeError("Failed to read back upserted cookie.")
        return saved

    async def delete_cookie(self, cookie_id: str) -> bool:
        deleted = await self.db.execute("DELETE FROM cookies WHERE id = ?", (cookie_id,))
        return deleted > 0

    async def promote_to_shared(
        self,
        cookie_id: str,
        pool_id: str,
        remove_source: bool = False,
        unmask: bool = False,
    ) -> CookieItem:
        """Promote a cookie into a shared cookie pool (preserving or optionally moving)."""
        source = await self.get_cookie(cookie_id, unmask=True)
        if source is None:
            raise CookieNotFoundError(f"Cookie not found: {cookie_id}")
        pool = await self.get_pool(pool_id)
        if pool is None:
            raise CookieNotFoundError(f"Cookie pool not found: {pool_id}")

        promoted = await self.upsert_cookie(
            CookieItem(
                pool_id=pool_id,
                profile_id=None,
                name=source.name,
                value=source.value,
                domain=source.domain,
                path=source.path,
                expires=source.expires,
                http_only=source.http_only,
                secure=source.secure,
                same_site=source.same_site,
            ),
            unmask=unmask,
        )
        if remove_source and source.profile_id is not None:
            await self.delete_cookie(cookie_id)
        return promoted

    async def copy_to_profile(
        self,
        cookie_id: str,
        profile_id: str,
        unmask: bool = False,
    ) -> CookieItem:
        """Copy an existing cookie (bound or shared) into a profile as a bound cookie."""
        source = await self.get_cookie(cookie_id, unmask=True)
        if source is None:
            raise CookieNotFoundError(f"Cookie not found: {cookie_id}")
        await self._ensure_scope_exists(profile_id=profile_id, pool_id=None)

        return await self.upsert_cookie(
            CookieItem(
                profile_id=profile_id,
                pool_id=None,
                name=source.name,
                value=source.value,
                domain=source.domain,
                path=source.path,
                expires=source.expires,
                http_only=source.http_only,
                secure=source.secure,
                same_site=source.same_site,
            ),
            unmask=unmask,
        )

    async def import_cookies_json(
        self,
        cookies_list: list[dict[str, Any]],
        profile_id: Optional[str] = None,
        pool_id: Optional[str] = None,
    ) -> int:
        """Import Playwright-format cookie JSON dicts into a profile or shared pool."""
        p_id, s_id = self._validate_scope(profile_id, pool_id)
        await self._ensure_scope_exists(p_id, s_id)

        imported = 0
        for raw in cookies_list:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name", "")).strip()
            domain = str(raw.get("domain", "")).strip()
            if not name or not domain:
                continue
            value = str(raw.get("value", ""))
            path = str(raw.get("path") or "/")
            expires = raw.get("expires")
            try:
                expires_val = float(expires) if expires is not None else None
            except (TypeError, ValueError):
                expires_val = None

            item = CookieItem(
                profile_id=p_id,
                pool_id=s_id,
                name=name,
                value=value,
                domain=domain,
                path=path,
                expires=expires_val,
                http_only=bool(raw.get("http_only", raw.get("httpOnly", False))),
                secure=bool(raw.get("secure", False)),
                same_site=normalize_same_site(raw.get("same_site", raw.get("sameSite"))),
            )
            await self.upsert_cookie(item, unmask=False)
            imported += 1
        return imported

    async def export_cookies_json(
        self,
        profile_id: Optional[str] = None,
        pool_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Export cookies in Playwright-compatible JSON array format."""
        p_id, s_id = self._validate_scope(profile_id, pool_id)
        items = await self.list_cookies(profile_id=p_id, pool_id=s_id, unmask=True)
        return [to_playwright_cookie(item.model_dump()) for item in items]

    async def resolve_launch_cookies(self, profile_id: str) -> list[dict[str, Any]]:
        """
        Resolve merged Playwright cookies for a profile launch:
        1. Attached shared pool cookies (ordered by attached_at ASC)
        2. Profile-bound cookies overlaid on top (bound > shared on (name, domain, path))
        """
        pool_rows = await self.db.fetchall(
            """
            SELECT c.name, c.value, c.domain, c.path, c.expires, c.http_only, c.secure, c.same_site
            FROM profile_shared_pools psp
            JOIN cookies c ON c.pool_id = psp.pool_id
            WHERE psp.profile_id = ?
            ORDER BY psp.attached_at ASC, c.id ASC
            """,
            (profile_id,),
        )
        bound_rows = await self.db.fetchall(
            """
            SELECT name, value, domain, path, expires, http_only, secure, same_site
            FROM cookies
            WHERE profile_id = ?
            ORDER BY id ASC
            """,
            (profile_id,),
        )
        shared = [dict(r) for r in pool_rows]
        bound = [dict(r) for r in bound_rows]
        return merge_cookies(shared, bound)

    async def sync_session_cookies(
        self,
        profile_id: str,
        extracted_cookies: list[dict[str, Any]],
        update_shared_pools: bool = True,
    ) -> dict[str, int]:
        """
        Persist cookies extracted from a finished/running browser session.
        Upserts cookies as profile-bound, and optionally refreshes matching keys in attached pools.
        """
        await self._ensure_scope_exists(profile_id=profile_id, pool_id=None)

        bound_upserted = await self.import_cookies_json(extracted_cookies, profile_id=profile_id)
        shared_updated = 0

        if update_shared_pools and extracted_cookies:
            attached_pools = await self.db.fetchall(
                "SELECT pool_id FROM profile_shared_pools WHERE profile_id = ?",
                (profile_id,),
            )
            pool_ids = [str(r["pool_id"]) for r in attached_pools]
            if pool_ids:
                now = int(time.time())
                for raw in extracted_cookies:
                    if not isinstance(raw, dict):
                        continue
                    name = str(raw.get("name", "")).strip()
                    domain = str(raw.get("domain", "")).strip()
                    path = str(raw.get("path") or "/")
                    if not name or not domain:
                        continue
                    value = str(raw.get("value", ""))
                    expires = raw.get("expires")
                    try:
                        expires_val = float(expires) if expires is not None else None
                    except (TypeError, ValueError):
                        expires_val = None
                    http_only = int(bool(raw.get("http_only", raw.get("httpOnly", False))))
                    secure = int(bool(raw.get("secure", False)))
                    same_site = normalize_same_site(raw.get("same_site", raw.get("sameSite"))) or "Lax"

                    for pid in pool_ids:
                        existing = await self.db.fetchone(
                            """
                            SELECT id FROM cookies
                            WHERE pool_id = ? AND name = ? AND LOWER(domain) = LOWER(?) AND path = ?
                            """,
                            (pid, name, domain, path),
                        )
                        if existing is not None:
                            await self.db.execute(
                                """
                                UPDATE cookies
                                SET value = ?, expires = ?, http_only = ?, secure = ?, same_site = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (value, expires_val, http_only, secure, same_site, now, existing["id"]),
                            )
                            shared_updated += 1

        return {"bound_upserted": bound_upserted, "shared_updated": shared_updated}

    async def list_pools(self) -> list[CookiePoolRecord]:
        pool_rows = await self.db.fetchall(
            "SELECT id, name, description, created_at FROM cookie_pools ORDER BY name ASC"
        )
        records: list[CookiePoolRecord] = []
        for row in pool_rows:
            pid = str(row["id"])
            count_row = await self.db.fetchone(
                "SELECT COUNT(*) AS cnt FROM cookies WHERE pool_id = ?", (pid,)
            )
            profile_rows = await self.db.fetchall(
                "SELECT profile_id FROM profile_shared_pools WHERE pool_id = ? ORDER BY attached_at ASC",
                (pid,),
            )
            records.append(
                CookiePoolRecord(
                    id=pid,
                    name=str(row["name"]),
                    description=str(row["description"]) if row["description"] is not None else None,
                    cookie_count=int(count_row["cnt"]) if count_row else 0,
                    profile_ids=[str(r["profile_id"]) for r in profile_rows],
                    created_at=int(row["created_at"]),
                )
            )
        return records

    async def get_pool(self, pool_id: str) -> Optional[CookiePoolRecord]:
        row = await self.db.fetchone(
            "SELECT id, name, description, created_at FROM cookie_pools WHERE id = ?",
            (pool_id,),
        )
        if not row:
            return None
        count_row = await self.db.fetchone(
            "SELECT COUNT(*) AS cnt FROM cookies WHERE pool_id = ?", (pool_id,)
        )
        profile_rows = await self.db.fetchall(
            "SELECT profile_id FROM profile_shared_pools WHERE pool_id = ? ORDER BY attached_at ASC",
            (pool_id,),
        )
        return CookiePoolRecord(
            id=str(row["id"]),
            name=str(row["name"]),
            description=str(row["description"]) if row["description"] is not None else None,
            cookie_count=int(count_row["cnt"]) if count_row else 0,
            profile_ids=[str(r["profile_id"]) for r in profile_rows],
            created_at=int(row["created_at"]),
        )

    async def create_pool(self, data: CookiePoolCreate) -> CookiePoolRecord:
        name = data.name.strip()
        if not name:
            raise CookieValidationError("Cookie pool name cannot be empty.")
        existing = await self.db.fetchone("SELECT id FROM cookie_pools WHERE LOWER(name) = LOWER(?)", (name,))
        if existing is not None:
            raise CookieValidationError(f"Cookie pool already exists: {name}")

        pool_id = f"pool_{uuid.uuid4().hex[:12]}"
        now = int(time.time())
        await self.db.execute(
            """
            INSERT INTO cookie_pools (id, name, description, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (pool_id, name, data.description, now, now),
        )
        pool = await self.get_pool(pool_id)
        if pool is None:
            raise RuntimeError("Failed to create cookie pool.")
        return pool

    async def delete_pool(self, pool_id: str) -> bool:
        deleted = await self.db.execute("DELETE FROM cookie_pools WHERE id = ?", (pool_id,))
        return deleted > 0


__all__ = [
    "CookieNotFoundError",
    "CookieService",
    "CookieValidationError",
    "merge_cookies",
    "normalize_same_site",
    "to_playwright_cookie",
]
