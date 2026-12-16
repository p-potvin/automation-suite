"""FastAPI routes for QA automation runs, presets, local target config, logs, and artifacts."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import FileResponse

from app.models import (
    QaRunLogEntry,
    QaRunPresetInfo,
    QaRunRequest,
    QaRunSummary,
    QaTargetsConfig,
)
from app.services.qa_run_service import QaRunService
from app.services.qa_targets import QaTargetsService

router = APIRouter(tags=["qa-runs"])


def _get_qa_run_service(request: Request) -> QaRunService:
    svc = getattr(request.app.state, "qa_run_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="QaRunService is not initialized.",
        )
    return svc


def _get_qa_targets_service(request: Request) -> QaTargetsService:
    svc = getattr(request.app.state, "qa_targets_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="QaTargetsService is not initialized.",
        )
    return svc


@router.get("/api/qa-runs/presets", response_model=list[QaRunPresetInfo])
async def list_qa_presets(request: Request) -> list[QaRunPresetInfo]:
    svc = _get_qa_run_service(request)
    return svc.list_presets()


@router.get("/api/qa-runs/targets", response_model=QaTargetsConfig)
async def get_qa_targets(request: Request) -> QaTargetsConfig:
    svc = _get_qa_targets_service(request)
    return svc.load()


@router.put("/api/qa-runs/targets", response_model=QaTargetsConfig)
async def update_qa_targets(request: Request, payload: QaTargetsConfig) -> QaTargetsConfig:
    svc = _get_qa_targets_service(request)
    return svc.save(payload)


@router.get("/api/qa-runs", response_model=list[QaRunSummary])
async def list_qa_runs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
) -> list[QaRunSummary]:
    svc = _get_qa_run_service(request)
    return await svc.list_runs(limit=limit)


@router.post("/api/qa-runs/start", response_model=QaRunSummary)
async def start_qa_run(request: Request, payload: QaRunRequest) -> QaRunSummary:
    svc = _get_qa_run_service(request)
    try:
        return await svc.start_run(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/qa-runs/{run_id}", response_model=QaRunSummary)
async def get_qa_run(request: Request, run_id: str) -> QaRunSummary:
    svc = _get_qa_run_service(request)
    run = await svc.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"QA run not found: {run_id}")
    return run


@router.post("/api/qa-runs/{run_id}/stop", response_model=QaRunSummary)
async def stop_qa_run(request: Request, run_id: str) -> QaRunSummary:
    svc = _get_qa_run_service(request)
    try:
        return await svc.stop_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/api/qa-runs/{run_id}")
async def delete_qa_run(request: Request, run_id: str) -> dict[str, Any]:
    svc = _get_qa_run_service(request)
    try:
        deleted = await svc.delete_run(run_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"QA run not found: {run_id}")
    return {"deleted": True, "id": run_id}


@router.get("/api/qa-runs/{run_id}/logs", response_model=list[QaRunLogEntry])
async def get_qa_run_logs(
    request: Request,
    run_id: str,
    limit: int = Query(default=500, ge=1, le=2000),
) -> list[QaRunLogEntry]:
    svc = _get_qa_run_service(request)
    try:
        return await svc.get_logs(run_id, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/qa-runs/{run_id}/artifacts")
async def list_qa_run_artifacts(request: Request, run_id: str) -> list[dict[str, Any]]:
    svc = _get_qa_run_service(request)
    try:
        return await svc.list_artifacts(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/api/qa-runs/{run_id}/artifacts/{rel_path:path}")
async def get_qa_run_artifact_file(request: Request, run_id: str, rel_path: str) -> FileResponse:
    svc = _get_qa_run_service(request)
    try:
        target = await svc.resolve_artifact_file(run_id, rel_path)
        return FileResponse(str(target))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


__all__ = ["router"]
