"""FastAPI routes for browser session lifecycle, capture inspection, and artifact serving."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.models import (
    ConsoleEntry,
    DownloadRecord,
    NetworkEvent,
    RotationEventRecord,
    ScreenshotRecord,
    SessionLaunchRequest,
    SessionSummary,
    VpnUnavailableError,
)
from app.services.profile_service import ProfileInUseError, ProfileNotFoundError
from app.services.session_manager import SessionManager

router = APIRouter(tags=["sessions", "capture"])


class SessionRotateBody(BaseModel):
    country: Optional[str] = None
    city: Optional[str] = None


class SessionScreenshotBody(BaseModel):
    full_page: bool = False


def _get_session_manager(request: Request) -> SessionManager:
    mgr = getattr(request.app.state, "session_manager", None)
    if mgr is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SessionManager is not initialized.",
        )
    return mgr


@router.get("/api/sessions", response_model=list[SessionSummary])
async def list_sessions(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[SessionSummary]:
    mgr = _get_session_manager(request)
    return await mgr.list_sessions(limit=limit)


@router.post("/api/sessions/launch", response_model=SessionSummary, status_code=status.HTTP_201_CREATED)
async def launch_session(
    request: Request,
    payload: Optional[SessionLaunchRequest] = Body(default=None),
) -> SessionSummary:
    mgr = _get_session_manager(request)
    req = payload or SessionLaunchRequest()
    try:
        return await mgr.launch_session(req)
    except VpnUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ProfileInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/sessions/{session_id}", response_model=SessionSummary)
async def get_session(request: Request, session_id: str) -> SessionSummary:
    mgr = _get_session_manager(request)
    summary = await mgr.get_session(session_id)
    if summary is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Session not found: {session_id}")
    return summary


@router.post("/api/sessions/{session_id}/stop", response_model=SessionSummary)
async def stop_session(request: Request, session_id: str) -> SessionSummary:
    mgr = _get_session_manager(request)
    try:
        return await mgr.stop_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/sessions/{session_id}/rotate", response_model=RotationEventRecord)
async def rotate_session(
    request: Request,
    session_id: str,
    payload: Optional[SessionRotateBody] = Body(default=None),
) -> RotationEventRecord:
    mgr = _get_session_manager(request)
    body = payload or SessionRotateBody()
    try:
        return await mgr.rotate_session_exit(
            session_id=session_id,
            country=body.country,
            city=body.city,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except VpnUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/api/sessions/{session_id}/screenshot", response_model=ScreenshotRecord)
async def take_session_screenshot(
    request: Request,
    session_id: str,
    full_page: Optional[bool] = Query(default=None),
    payload: Optional[SessionScreenshotBody] = Body(default=None),
) -> ScreenshotRecord:
    mgr = _get_session_manager(request)
    use_full = bool(full_page) if full_page is not None else bool(payload.full_page if payload else False)
    try:
        return await mgr.take_screenshot(session_id=session_id, full_page=use_full)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/api/sessions/{session_id}/console", response_model=list[ConsoleEntry])
async def get_session_console(
    request: Request,
    session_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
) -> list[ConsoleEntry]:
    mgr = _get_session_manager(request)
    try:
        return await mgr.get_console(session_id=session_id, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/sessions/{session_id}/network", response_model=list[NetworkEvent])
async def get_session_network(
    request: Request,
    session_id: str,
    limit: int = Query(default=200, ge=1, le=5000),
) -> list[NetworkEvent]:
    mgr = _get_session_manager(request)
    try:
        return await mgr.get_network_events(session_id=session_id, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/sessions/{session_id}/events")
async def get_session_events(
    request: Request,
    session_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    mgr = _get_session_manager(request)
    try:
        browser_events = await mgr.get_events(session_id=session_id, limit=limit)
        network_events = await mgr.get_network_events(session_id=session_id, limit=limit)
        return {
            "browser_events": [ev.model_dump() for ev in browser_events],
            "network_events": [ev.model_dump() for ev in network_events],
        }
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/sessions/{session_id}/screenshots", response_model=list[ScreenshotRecord])
async def get_session_screenshots(request: Request, session_id: str) -> list[ScreenshotRecord]:
    mgr = _get_session_manager(request)
    try:
        return await mgr.get_screenshots(session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/sessions/{session_id}/downloads", response_model=list[DownloadRecord])
async def get_session_downloads(request: Request, session_id: str) -> list[DownloadRecord]:
    mgr = _get_session_manager(request)
    try:
        return await mgr.get_downloads(session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/artifacts/file")
async def get_artifact_file(
    request: Request,
    session_id: str = Query(...),
    kind: str = Query(...),
    filename: str = Query(...),
) -> FileResponse:
    mgr = _get_session_manager(request)
    try:
        path = mgr.resolve_artifact_file(session_id=session_id, kind=kind, filename=filename)
        return FileResponse(path=str(path), filename=path.name)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


__all__ = ["router"]
