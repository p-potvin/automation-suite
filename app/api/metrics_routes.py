"""FastAPI routes for operational metrics, time-series, rotation history, and exports."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import Response

from app.models import MetricSample, MetricsSummary, RotationEventRecord
from app.services.metrics_service import MetricsService

router = APIRouter(prefix="/api/metrics", tags=["metrics"])


def _get_metrics_service(request: Request) -> MetricsService:
    svc = getattr(request.app.state, "metrics_service", None)
    if svc is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MetricsService is not initialized.",
        )
    return svc


@router.get("/summary", response_model=MetricsSummary)
async def get_metrics_summary(
    request: Request,
    window: str = Query(default="15m"),
) -> MetricsSummary:
    svc = _get_metrics_service(request)
    try:
        return await svc.get_summary(window=window)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/timeseries", response_model=list[MetricSample])
async def get_metrics_timeseries(
    request: Request,
    window: str = Query(default="15m"),
) -> list[MetricSample]:
    svc = _get_metrics_service(request)
    try:
        return await svc.get_timeseries(window=window)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/rotations", response_model=list[RotationEventRecord])
async def get_metrics_rotations(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[RotationEventRecord]:
    svc = _get_metrics_service(request)
    return await svc.get_rotations(limit=limit)


@router.get("/export")
async def export_metrics(
    request: Request,
    window: str = Query(default="15m"),
    fmt: str = Query(default="json", alias="format"),
) -> Response:
    svc = _get_metrics_service(request)
    try:
        content, media_type = await svc.export_metrics(window=window, fmt=fmt)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    ext = "csv" if media_type == "text/csv" else "json"
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="automation-suite-metrics-{window}.{ext}"'
        },
    )


__all__ = ["router"]
