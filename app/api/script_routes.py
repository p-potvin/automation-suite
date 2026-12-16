"""FastAPI routes for Playwright scripts library, execution, and codegen recording."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, status

from app.models import (
    CodegenStartRequest,
    CodegenStatus,
    ScriptRecord,
    ScriptRunRequest,
    ScriptSaveRequest,
    VpnUnavailableError,
)
from app.services.codegen_service import (
    CodegenAlreadyRunningError,
    CodegenService,
    CodegenValidationError,
)
from app.services.script_service import (
    ScriptExecutionError,
    ScriptNotFoundError,
    ScriptPathError,
    ScriptProtectedError,
    ScriptService,
)

router = APIRouter(tags=["scripts", "codegen"])


def _get_script_service(request: Request) -> ScriptService:
    svc = getattr(request.app.state, "script_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ScriptService is not initialized.",
        )
    return svc


def _get_codegen_service(request: Request) -> CodegenService:
    svc = getattr(request.app.state, "codegen_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CodegenService is not initialized.",
        )
    return svc


@router.get("/api/scripts", response_model=list[ScriptRecord])
async def list_scripts(request: Request) -> list[ScriptRecord]:
    svc = _get_script_service(request)
    return await svc.list_scripts()


@router.get("/api/scripts/{script_name:path}", response_model=ScriptRecord)
async def get_script(request: Request, script_name: str) -> ScriptRecord:
    svc = _get_script_service(request)
    try:
        return await svc.get_script(script_name)
    except ScriptPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except ScriptNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/scripts", response_model=ScriptRecord)
@router.put("/api/scripts", response_model=ScriptRecord)
async def save_script(request: Request, payload: ScriptSaveRequest) -> ScriptRecord:
    svc = _get_script_service(request)
    try:
        return await svc.save_script(payload)
    except ScriptProtectedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ScriptPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/api/scripts/{script_name:path}")
async def delete_script(request: Request, script_name: str) -> dict[str, Any]:
    svc = _get_script_service(request)
    try:
        await svc.delete_script(script_name)
        return {"deleted": True, "name": script_name}
    except ScriptProtectedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ScriptPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except ScriptNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/scripts/run")
async def run_script(request: Request, payload: ScriptRunRequest) -> dict[str, Any]:
    svc = _get_script_service(request)
    session_runner = getattr(request.app.state, "session_manager", None)
    try:
        return await svc.run_script(payload, session_runner=session_runner)
    except ScriptPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except ScriptNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except VpnUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ScriptExecutionError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.get("/api/codegen/status", response_model=CodegenStatus)
async def get_codegen_status(request: Request) -> CodegenStatus:
    svc = _get_codegen_service(request)
    return svc.get_status()


async def _resolve_codegen_proxy(request: Request, payload: CodegenStartRequest) -> Optional[str]:
    if not payload.use_vpn:
        return None
    settings = getattr(request.app.state, "settings", None)
    vpn_fleet = getattr(request.app.state, "vpn_fleet", None)

    if settings is not None:
        cfg = settings.get_unmasked_config()
        if cfg.proxy.mode == "static_proxy" and cfg.proxy.static_proxy_url:
            return cfg.proxy.static_proxy_url
        if cfg.proxy.mode == "direct":
            return None

    if vpn_fleet is not None:
        fleet_status = await vpn_fleet.get_status(probe=False)
        workers = list(getattr(fleet_status, "workers", []) or [])
        healthy_workers = [w for w in workers if getattr(w, "healthy", False)]
        if payload.worker_index is not None:
            match = next(
                (w for w in healthy_workers if w.worker_index == payload.worker_index),
                None,
            )
            if match is not None:
                return f"http://{match.bind_host}:{match.proxy_port}"
        if payload.country:
            match = next(
                (
                    w
                    for w in healthy_workers
                    if (w.configured_country or "").lower() == payload.country.lower()
                    or (w.egress_country or "").lower() == payload.country.lower()
                ),
                None,
            )
            if match is not None:
                return f"http://{match.bind_host}:{match.proxy_port}"
        if healthy_workers:
            w = healthy_workers[0]
            return f"http://{w.bind_host}:{w.proxy_port}"

        if settings is not None:
            cfg = settings.get_unmasked_config()
            if cfg.proxy.mode == "privado_fleet" and not cfg.proxy.allow_direct_fallback:
                raise VpnUnavailableError(
                    "No healthy PrivadoVPN worker is available for codegen (fail-closed)."
                )
    return None


@router.post("/api/codegen/start", response_model=CodegenStatus)
async def start_codegen(request: Request, payload: CodegenStartRequest) -> CodegenStatus:
    svc = _get_codegen_service(request)
    try:
        proxy_url = await _resolve_codegen_proxy(request, payload)
        return await svc.start_codegen(payload, proxy_url=proxy_url)
    except CodegenAlreadyRunningError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CodegenValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except VpnUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/api/codegen/stop", response_model=CodegenStatus)
async def stop_codegen(request: Request) -> CodegenStatus:
    svc = _get_codegen_service(request)
    return await svc.stop_codegen()


__all__ = ["router"]
