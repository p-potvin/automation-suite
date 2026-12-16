"""FastAPI application factory, service wiring lifespan, WebSocket endpoint, and static/UI serving."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import FastAPI, Query, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api import (
    config_routes,
    metrics_routes,
    profile_routes,
    qa_run_routes,
    script_routes,
    session_routes,
    vpn_routes,
)
from app.config import AppSettings
from app.db import DatabaseManager
from app.services.codegen_service import CodegenService
from app.services.cookie_service import CookieService
from app.services.metrics_service import MetricsService
from app.services.profile_service import ProfileService
from app.services.qa_run_service import QaRunService
from app.services.qa_targets import QaTargetsService
from app.services.rotation_engine import RotationEngine
from app.services.script_service import ScriptService
from app.services.session_manager import SessionManager
from app.services.vpn_catalog import VpnCatalogService
from app.services.vpn_fleet import VpnFleet
from app.services.ws_hub import WsHub
from app.storage import StoragePaths, init_storage

log = logging.getLogger(__name__)

UI_DIR: Path = Path(__file__).resolve().parent / "ui"
UI_STATIC_DIR: Path = UI_DIR / "static"
UI_INDEX_HTML: Path = UI_DIR / "index.html"

_PLACEHOLDER_HTML = """<!DOCTYPE html>
<html class="vwnr" data-theme="light" data-accent="red" lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>automation-suite — Operational Console</title>
  <link rel="stylesheet" href="/static/theme/vaultnoir.css" />
</head>
<body>
  <main style="max-width: 720px; margin: 4rem auto; padding: 2rem;">
    <section class="vwnr-card">
      <div class="vwnr-card-header">
        <h1>automation-suite Backend Ready</h1>
      </div>
      <div class="vwnr-card-body">
        <p>FastAPI operational backend is running. UI entrypoint <code>app/ui/index.html</code> has not been installed yet.</p>
        <p>Check <a href="/api/health">/api/health</a> or <a href="/api/config">/api/config</a>.</p>
      </div>
    </section>
  </main>
</body>
</html>
"""


def create_app(
    *,
    storage: Optional[StoragePaths] = None,
    db: Optional[DatabaseManager] = None,
    app_settings: Optional[AppSettings] = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        resolved_storage = storage or init_storage()
        resolved_db = db or DatabaseManager(resolved_storage.db_path)
        await resolved_db.init_db()

        resolved_settings = app_settings or AppSettings(storage=resolved_storage)
        await resolved_settings.load_from_db(resolved_db)
        cfg = resolved_settings.get_unmasked_config()

        ws_hub = WsHub()
        vpn_catalog = VpnCatalogService(storage=resolved_storage)
        vpn_fleet = VpnFleet(
            fleet_dir=resolved_settings.privado_fleet_dir,
            db=resolved_db,
            storage=resolved_storage,
            catalog_service=vpn_catalog,
            on_event=ws_hub.event_callback,
        )
        rotation_engine = RotationEngine(
            vpn_fleet=vpn_fleet,
            default_policy=cfg.rotation,
            on_event=ws_hub.event_callback,
        )
        cookie_service = CookieService(db=resolved_db)
        profile_service = ProfileService(
            db=resolved_db,
            storage=resolved_storage,
            cookie_service=cookie_service,
        )
        metrics_service = MetricsService(
            db=resolved_db,
            on_event=ws_hub.event_callback,
        )
        session_manager = SessionManager(
            settings=resolved_settings,
            db=resolved_db,
            storage=resolved_storage,
            vpn_fleet=vpn_fleet,
            rotation_engine=rotation_engine,
            profile_service=profile_service,
            cookie_service=cookie_service,
            on_event=ws_hub.event_callback,
            on_metrics=metrics_service.record_snapshot,
        )
        profile_service.set_active_checker(session_manager.is_profile_active)
        metrics_service.set_providers(
            snapshot_provider=session_manager.collect_telemetry_snapshots,
            healthy_exits_provider=lambda: sum(
                1 for w in vpn_fleet.get_cached_workers() if w.healthy
            ),
        )
        script_service = ScriptService(
            storage=resolved_storage,
            settings=resolved_settings,
            profile_service=profile_service,
            on_event=ws_hub.event_callback,
        )
        codegen_service = CodegenService(
            storage=resolved_storage,
            cookie_service=cookie_service,
            profile_service=profile_service,
            on_event=ws_hub.event_callback,
        )
        qa_targets_service = QaTargetsService(storage=resolved_storage)
        qa_run_service = QaRunService(
            storage=resolved_storage,
            db=resolved_db,
            settings=resolved_settings,
            session_manager=session_manager,
            vpn_fleet=vpn_fleet,
            profile_service=profile_service,
            targets_service=qa_targets_service,
            on_event=ws_hub.event_callback,
        )

        reconciled = await session_manager.reconcile_stale_runs()
        reconciled_qa = await qa_run_service.reconcile_stale_runs()
        if reconciled or reconciled_qa:
            log.info(
                "Reconciled %d stale session run(s) and %d stale QA run(s).",
                reconciled,
                reconciled_qa,
            )

        try:
            await resolved_db.prune_retention(cfg.ui.retention_days)
        except Exception as exc:
            log.debug("Retention prune skipped: %s", exc)

        fastapi_app.state.storage = resolved_storage
        fastapi_app.state.db = resolved_db
        fastapi_app.state.app_settings = resolved_settings
        fastapi_app.state.settings = resolved_settings
        fastapi_app.state.ws_hub = ws_hub
        fastapi_app.state.vpn_catalog = vpn_catalog
        fastapi_app.state.vpn_fleet = vpn_fleet
        fastapi_app.state.rotation_engine = rotation_engine
        fastapi_app.state.cookie_service = cookie_service
        fastapi_app.state.profile_service = profile_service
        fastapi_app.state.session_manager = session_manager
        fastapi_app.state.script_service = script_service
        fastapi_app.state.codegen_service = codegen_service
        fastapi_app.state.qa_targets_service = qa_targets_service
        fastapi_app.state.qa_run_service = qa_run_service
        fastapi_app.state.metrics_service = metrics_service
        fastapi_app.state.reconciled_stale_runs = reconciled

        await rotation_engine.start()
        await session_manager.start()
        await metrics_service.start()

        try:
            yield
        finally:
            await qa_run_service.shutdown()
            await metrics_service.stop()
            await session_manager.shutdown()
            await rotation_engine.stop()
            await codegen_service.stop_codegen()
            await ws_hub.close_all()
            await resolved_db.close()

    fastapi_app = FastAPI(
        title="automation-suite Operational API",
        version=__version__,
        lifespan=lifespan,
    )

    fastapi_app.include_router(vpn_routes.router)
    fastapi_app.include_router(session_routes.router)
    fastapi_app.include_router(profile_routes.router)
    fastapi_app.include_router(script_routes.router)
    fastapi_app.include_router(qa_run_routes.router)
    fastapi_app.include_router(config_routes.router)
    fastapi_app.include_router(metrics_routes.router)

    @fastapi_app.get("/api/health")
    async def health_check(request: Request) -> dict[str, Any]:
        mgr: Optional[SessionManager] = getattr(request.app.state, "session_manager", None)
        hub: Optional[WsHub] = getattr(request.app.state, "ws_hub", None)
        st: Optional[StoragePaths] = getattr(request.app.state, "storage", None)
        cfg_svc: Optional[AppSettings] = getattr(request.app.state, "app_settings", None)
        bind_host = cfg_svc.get_unmasked_config().ui.bind_host if cfg_svc is not None else "127.0.0.1"
        return {
            "status": "ok",
            "version": __version__,
            "data_dir": str(st.data_dir) if st is not None else None,
            "bind_host": bind_host,
            "active_sessions": len(mgr._sessions) if mgr is not None else 0,
            "ws_connections": hub.connection_count if hub is not None else 0,
            "reconciled_stale_runs": getattr(request.app.state, "reconciled_stale_runs", 0),
        }

    @fastapi_app.websocket("/ws")
    async def websocket_endpoint(
        websocket: WebSocket,
        topics: Optional[str] = Query(default=None),
    ) -> None:
        hub: Optional[WsHub] = getattr(websocket.app.state, "ws_hub", None)
        if hub is None:
            await websocket.close(code=1013)
            return
        await hub.handle_client(websocket, initial_topics=topics)

    UI_STATIC_DIR.mkdir(parents=True, exist_ok=True)
    fastapi_app.mount("/static", StaticFiles(directory=str(UI_STATIC_DIR)), name="static")

    @fastapi_app.get("/", response_model=None)
    async def serve_index() -> Any:
        if UI_INDEX_HTML.exists() and UI_INDEX_HTML.is_file():
            return FileResponse(str(UI_INDEX_HTML), media_type="text/html")
        return HTMLResponse(content=_PLACEHOLDER_HTML, status_code=200)

    return fastapi_app


app = create_app()

__all__ = ["app", "create_app"]
