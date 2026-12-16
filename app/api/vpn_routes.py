"""FastAPI routes for PrivadoVPN fleet management, catalog, probes, and rotation."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.models import (
    RotationEventRecord,
    RotationPolicyConfig,
    VpnCountryCatalogEntry,
    VpnFleetStatus,
    VpnJobAccepted,
    VpnJobStatus,
    VpnRotateRequest,
    VpnWorkerStatus,
)
from app.services.rotation_engine import RotationEngine
from app.services.vpn_catalog import VpnCatalogService, load_catalog
from app.services.vpn_fleet import DEFAULT_BIND_HOST, DEFAULT_FLEET_COUNT, VpnFleet

router = APIRouter(prefix="/api/vpn", tags=["vpn"])


class VpnFleetStartRequest(BaseModel):
    count: int = Field(default=DEFAULT_FLEET_COUNT, ge=1, le=64)
    bind_ip: str = DEFAULT_BIND_HOST


class VpnProbeRequest(BaseModel):
    worker_index: Optional[int] = Field(default=None, ge=0, le=63)


class VpnProbeResponse(BaseModel):
    workers: list[VpnWorkerStatus]
    healthy_count: int
    total_count: int


class RotatorConfigUpdateRequest(BaseModel):
    bind_ip: Optional[str] = None
    mode: Optional[str] = None
    countries: Optional[list[str]] = None
    strategy: Optional[str] = None
    fleet_count: Optional[int] = Field(default=None, ge=1, le=64)


def _get_vpn_fleet(request: Request) -> VpnFleet:
    fleet = getattr(request.app.state, "vpn_fleet", None)
    if fleet is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="VpnFleet service is not initialized.",
        )
    return fleet


def _get_rotation_engine(request: Request) -> Optional[RotationEngine]:
    return getattr(request.app.state, "rotation_engine", None)


@router.get("/status", response_model=VpnFleetStatus)
async def get_vpn_status(
    request: Request,
    probe: bool = Query(default=False),
) -> VpnFleetStatus:
    fleet = _get_vpn_fleet(request)
    return await fleet.get_status(probe=probe)


@router.get("/catalog", response_model=list[VpnCountryCatalogEntry])
async def get_vpn_catalog(
    request: Request,
    refresh: bool = Query(default=False),
) -> list[VpnCountryCatalogEntry]:
    catalog_svc: Optional[VpnCatalogService] = getattr(request.app.state, "vpn_catalog", None)
    if catalog_svc is not None:
        return await catalog_svc.get_catalog(refresh=refresh)
    fleet: Optional[VpnFleet] = getattr(request.app.state, "vpn_fleet", None)
    if fleet is not None:
        return await fleet.get_catalog(refresh=refresh)
    return await load_catalog(refresh=refresh)


@router.post("/start", response_model=VpnJobAccepted, status_code=status.HTTP_202_ACCEPTED)
async def start_vpn_fleet(
    request: Request,
    body: Optional[VpnFleetStartRequest] = Body(default=None),
) -> VpnJobAccepted:
    fleet = _get_vpn_fleet(request)
    req = body or VpnFleetStartRequest()
    try:
        return await fleet.start_fleet_async(count=req.count, bind_ip=req.bind_ip)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/stop", response_model=VpnJobAccepted, status_code=status.HTTP_202_ACCEPTED)
async def stop_vpn_fleet(request: Request) -> VpnJobAccepted:
    fleet = _get_vpn_fleet(request)
    return await fleet.stop_fleet_async()


@router.post("/repair", response_model=VpnJobAccepted, status_code=status.HTTP_202_ACCEPTED)
async def repair_vpn_fleet(request: Request) -> VpnJobAccepted:
    fleet = _get_vpn_fleet(request)
    return await fleet.repair_fleet_async()


@router.post("/probe", response_model=VpnProbeResponse)
async def probe_vpn_workers(
    request: Request,
    worker_index: Optional[int] = Query(default=None, ge=0, le=63),
    body: Optional[VpnProbeRequest] = Body(default=None),
) -> VpnProbeResponse:
    fleet = _get_vpn_fleet(request)
    target_idx = worker_index if worker_index is not None else (body.worker_index if body else None)
    if target_idx is not None:
        try:
            probed = [await fleet.probe_worker(target_idx)]
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    else:
        probed = await fleet.probe_all_workers()

    return VpnProbeResponse(
        workers=probed,
        healthy_count=sum(1 for w in probed if w.healthy),
        total_count=len(probed),
    )


@router.post("/rotate", response_model=RotationEventRecord | VpnJobAccepted)
async def rotate_vpn_exit(
    request: Request,
    body: Optional[VpnRotateRequest] = Body(default=None),
    async_mode: bool = Query(default=False, alias="async"),
) -> Any:
    fleet = _get_vpn_fleet(request)
    engine = _get_rotation_engine(request)
    req = body or VpnRotateRequest()

    if async_mode and req.session_id is None:
        async def _bg_rotate(job: VpnJobStatus) -> str:
            job.progress = f"Rotating vpn10 ({req.country or 'auto'})"
            await fleet._emit_event("vpn.job.progress", job.model_dump())
            rec = await fleet.rotate_rotator(
                country=req.country,
                city=req.city,
                mode=req.mode,
                strategy=req.strategy,
                session_id=req.session_id,
                trigger="manual",
            )
            if not rec.success:
                raise RuntimeError(rec.error or "Rotation failed")
            return f"Rotated vpn10 to {rec.country} ({rec.to_ip})"

        accepted = fleet._spawn_job("rotate_vpn10", _bg_rotate)
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=accepted.model_dump())

    try:
        if req.session_id is not None and engine is not None:
            return await engine.trigger_manual_rotation(
                session_id=req.session_id,
                country=req.country,
                city=req.city,
            )
        return await fleet.rotate_rotator(
            country=req.country,
            city=req.city,
            mode=req.mode,
            strategy=req.strategy,
            session_id=req.session_id,
            trigger="manual",
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/rotator-config")
async def update_rotator_config(
    request: Request,
    body: RotatorConfigUpdateRequest,
) -> dict[str, Any]:
    fleet = _get_vpn_fleet(request)
    try:
        return fleet.update_rotator_config(
            bind_ip=body.bind_ip,
            mode=body.mode,
            countries=body.countries,
            strategy=body.strategy,
            fleet_count=body.fleet_count,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/policies", response_model=RotationPolicyConfig)
async def update_rotation_policy(
    request: Request,
    policy: RotationPolicyConfig,
) -> RotationPolicyConfig:
    engine = _get_rotation_engine(request)
    updated = engine.update_policy(policy, apply_to_active=True) if engine is not None else policy

    app_settings = getattr(request.app.state, "app_settings", None)
    db = getattr(request.app.state, "db", None)
    if app_settings is not None:
        await app_settings.update_config({"rotation": updated.model_dump()}, db=db, keep_existing=True)

    return updated


@router.get("/rotations", response_model=list[RotationEventRecord])
async def get_rotation_history(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[RotationEventRecord]:
    fleet = _get_vpn_fleet(request)
    return await fleet.get_rotations(limit=limit)


@router.get("/jobs/{job_id}", response_model=VpnJobStatus)
async def get_vpn_job_status(request: Request, job_id: str) -> VpnJobStatus:
    fleet = _get_vpn_fleet(request)
    job = fleet.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id!r} not found.")
    return job


__all__ = ["router"]
