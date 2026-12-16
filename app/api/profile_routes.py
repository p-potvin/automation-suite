"""FastAPI routes for browser profiles, bound/shared cookies, and cookie pools."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.config import MASKED_SECRET
from app.models import (
    CookieItem,
    CookiePoolCreate,
    CookiePoolRecord,
    ProfileCreate,
    ProfileRecord,
    ProfileUpdate,
)
from app.services.cookie_service import (
    CookieNotFoundError,
    CookieService,
    CookieValidationError,
)
from app.services.profile_service import (
    ProfileConflictError,
    ProfileInUseError,
    ProfileNotFoundError,
    ProfileService,
)

router = APIRouter(tags=["profiles", "cookies"])


class ProfileCloneBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class FirefoxImportBody(BaseModel):
    source: Optional[str] = None
    name: Optional[str] = None


class CookiePromoteBody(BaseModel):
    pool_id: str
    remove_source: bool = False


class CookieCopyBody(BaseModel):
    profile_id: str


class CookieImportBody(BaseModel):
    cookies: list[dict[str, Any]]
    profile_id: Optional[str] = None
    pool_id: Optional[str] = None


def _get_profile_service(request: Request) -> ProfileService:
    svc = getattr(request.app.state, "profile_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ProfileService is not initialized.",
        )
    return svc


def _get_cookie_service(request: Request) -> CookieService:
    svc = getattr(request.app.state, "cookie_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CookieService is not initialized.",
        )
    return svc


@router.get("/api/profiles", response_model=list[ProfileRecord])
async def list_profiles(request: Request) -> list[ProfileRecord]:
    svc = _get_profile_service(request)
    return await svc.list_profiles()


@router.post("/api/profiles", response_model=ProfileRecord, status_code=status.HTTP_201_CREATED)
async def create_profile(request: Request, payload: ProfileCreate) -> ProfileRecord:
    svc = _get_profile_service(request)
    try:
        return await svc.create_profile(payload)
    except ProfileConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/profiles/import-firefox", response_model=ProfileRecord, status_code=status.HTTP_201_CREATED)
async def import_firefox_profile(request: Request, payload: FirefoxImportBody) -> ProfileRecord:
    svc = _get_profile_service(request)
    try:
        return await svc.import_firefox_profile(
            source_path_or_name=payload.source,
            new_name=payload.name,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ProfileConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/profiles/{profile_id}", response_model=ProfileRecord)
async def get_profile(request: Request, profile_id: str) -> ProfileRecord:
    svc = _get_profile_service(request)
    record = await svc.get_profile(profile_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Profile not found: {profile_id}")
    return record


@router.put("/api/profiles/{profile_id}", response_model=ProfileRecord)
@router.patch("/api/profiles/{profile_id}", response_model=ProfileRecord)
async def update_profile(request: Request, profile_id: str, payload: ProfileUpdate) -> ProfileRecord:
    svc = _get_profile_service(request)
    try:
        return await svc.update_profile(profile_id, payload)
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ProfileConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/profiles/{profile_id}/clone", response_model=ProfileRecord, status_code=status.HTTP_201_CREATED)
async def clone_profile(request: Request, profile_id: str, payload: ProfileCloneBody) -> ProfileRecord:
    svc = _get_profile_service(request)
    try:
        return await svc.clone_profile(profile_id, payload.name)
    except ProfileInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ProfileConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/api/profiles/{profile_id}")
async def delete_profile(request: Request, profile_id: str) -> dict[str, Any]:
    svc = _get_profile_service(request)
    try:
        deleted = await svc.delete_profile(profile_id)
    except ProfileInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Profile not found: {profile_id}")
    return {"deleted": True, "profile_id": profile_id}


@router.post("/api/profiles/{profile_id}/pools/{pool_id}", response_model=ProfileRecord)
async def attach_shared_pool(request: Request, profile_id: str, pool_id: str) -> ProfileRecord:
    svc = _get_profile_service(request)
    try:
        return await svc.attach_shared_pool(profile_id, pool_id)
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/api/profiles/{profile_id}/pools/{pool_id}", response_model=ProfileRecord)
async def detach_shared_pool(request: Request, profile_id: str, pool_id: str) -> ProfileRecord:
    svc = _get_profile_service(request)
    try:
        return await svc.detach_shared_pool(profile_id, pool_id)
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/profiles/{profile_id}/launch-cookies")
async def resolve_launch_cookies(
    request: Request,
    profile_id: str,
    unmask: bool = Query(default=False),
) -> list[dict[str, Any]]:
    svc = _get_profile_service(request)
    try:
        cookies = await svc.resolve_launch_cookies(profile_id)
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if unmask:
        return cookies
    masked: list[dict[str, Any]] = []
    for c in cookies:
        entry = dict(c)
        raw_val = str(entry.get("value", ""))
        has_val = len(raw_val) > 0
        entry["value"] = MASKED_SECRET if has_val else ""
        entry["has_value"] = has_val
        entry["masked"] = has_val
        masked.append(entry)
    return masked


@router.get("/api/cookies", response_model=list[CookieItem])
async def list_cookies(
    request: Request,
    profile_id: Optional[str] = Query(default=None),
    pool_id: Optional[str] = Query(default=None),
    domain: Optional[str] = Query(default=None),
    unmask: bool = Query(default=False),
) -> list[CookieItem]:
    svc = _get_cookie_service(request)
    return await svc.list_cookies(
        profile_id=profile_id,
        pool_id=pool_id,
        domain=domain,
        unmask=unmask,
    )


@router.post("/api/cookies", response_model=CookieItem)
@router.put("/api/cookies", response_model=CookieItem)
async def upsert_cookie(
    request: Request,
    payload: CookieItem,
    unmask: bool = Query(default=False),
) -> CookieItem:
    svc = _get_cookie_service(request)
    try:
        return await svc.upsert_cookie(payload, unmask=unmask)
    except CookieNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CookieValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/api/cookies/{cookie_id}")
async def delete_cookie(request: Request, cookie_id: str) -> dict[str, Any]:
    svc = _get_cookie_service(request)
    deleted = await svc.delete_cookie(cookie_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Cookie not found: {cookie_id}")
    return {"deleted": True, "cookie_id": cookie_id}


@router.post("/api/cookies/{cookie_id}/promote", response_model=CookieItem)
async def promote_cookie(
    request: Request,
    cookie_id: str,
    payload: CookiePromoteBody,
    unmask: bool = Query(default=False),
) -> CookieItem:
    svc = _get_cookie_service(request)
    try:
        return await svc.promote_to_shared(
            cookie_id=cookie_id,
            pool_id=payload.pool_id,
            remove_source=payload.remove_source,
            unmask=unmask,
        )
    except CookieNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/cookies/{cookie_id}/copy", response_model=CookieItem)
async def copy_cookie(
    request: Request,
    cookie_id: str,
    payload: CookieCopyBody,
    unmask: bool = Query(default=False),
) -> CookieItem:
    svc = _get_cookie_service(request)
    try:
        return await svc.copy_to_profile(
            cookie_id=cookie_id,
            profile_id=payload.profile_id,
            unmask=unmask,
        )
    except CookieNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/cookies/import")
async def import_cookies(request: Request, payload: CookieImportBody) -> dict[str, int]:
    svc = _get_cookie_service(request)
    try:
        count = await svc.import_cookies_json(
            payload.cookies,
            profile_id=payload.profile_id,
            pool_id=payload.pool_id,
        )
        return {"imported": count}
    except CookieNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CookieValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/cookies/export")
async def export_cookies(
    request: Request,
    profile_id: Optional[str] = Query(default=None),
    pool_id: Optional[str] = Query(default=None),
) -> list[dict[str, Any]]:
    svc = _get_cookie_service(request)
    try:
        return await svc.export_cookies_json(profile_id=profile_id, pool_id=pool_id)
    except CookieValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/cookie-pools", response_model=list[CookiePoolRecord])
async def list_cookie_pools(request: Request) -> list[CookiePoolRecord]:
    svc = _get_cookie_service(request)
    return await svc.list_pools()


@router.post("/api/cookie-pools", response_model=CookiePoolRecord, status_code=status.HTTP_201_CREATED)
async def create_cookie_pool(request: Request, payload: CookiePoolCreate) -> CookiePoolRecord:
    svc = _get_cookie_service(request)
    try:
        return await svc.create_pool(payload)
    except CookieValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/api/cookie-pools/{pool_id}")
async def delete_cookie_pool(request: Request, pool_id: str) -> dict[str, Any]:
    svc = _get_cookie_service(request)
    deleted = await svc.delete_pool(pool_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Cookie pool not found: {pool_id}")
    return {"deleted": True, "pool_id": pool_id}


__all__ = ["router"]
