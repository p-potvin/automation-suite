"""Session orchestrator tying together ProxyRouter, RotationEngine, Profiles, Browsers, and CaptureCollector."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Type, TypeVar

from app.config import AppSettings, redact_proxy_url, validate_bind_host
from app.db import DatabaseManager
from app.models import (
    AppConfigModel,
    BrowserEvent,
    ConsoleEntry,
    DownloadRecord,
    EventCallback,
    MetricsHook,
    NetworkEvent,
    RotationEventRecord,
    RunningBrowserHandle,
    ScreenshotRecord,
    SessionLaunchRequest,
    SessionSummary,
    SessionTelemetrySnapshot,
    UpstreamTarget,
    VpnUnavailableError,
    WsEnvelope,
)
from app.services.browser_camoufox import BrowserCamoufoxAdapter
from app.services.browser_patchright import BrowserPatchrightAdapter
from app.services.capture_collector import CaptureCollector
from app.services.cookie_service import CookieService
from app.services.profile_service import (
    ProfileInUseError,
    ProfileNotFoundError,
    ProfileService,
)
from app.services.proxy_router import ProxyRouter
from app.services.rotation_engine import RotationEngine
from app.services.vpn_fleet import VpnFleet
from app.storage import StoragePaths, get_session_artifact_dir, safe_join, sanitize_identifier
from proxy_rotation import fetch_ipoasis_proxy

log = logging.getLogger(__name__)

_TModel = TypeVar("_TModel")
ALLOWED_ARTIFACT_KINDS: frozenset[str] = frozenset({"screenshots", "downloads"})


@dataclass
class _ManagedSession:
    session_id: str
    cfg: AppConfigModel
    summary: SessionSummary
    router: ProxyRouter
    adapter: BrowserPatchrightAdapter | BrowserCamoufoxAdapter
    collector: CaptureCollector
    handle: RunningBrowserHandle
    registered_rotation: bool = False
    applied_rotation_ids: deque[str] = field(default_factory=lambda: deque(maxlen=256))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _read_jsonl_models(path: Path, model_cls: Type[_TModel], limit: Optional[int] = None) -> list[_TModel]:
    if not path.exists() or not path.is_file():
        return []
    items: list[_TModel] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    if limit is not None and limit > 0:
        lines = lines[-limit:]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            items.append(model_cls.model_validate_json(stripped))  # type: ignore[attr-defined]
        except Exception:
            continue
    return items


class SessionManager:
    """Lifecycle manager for active and historical stealth browser sessions."""

    def __init__(
        self,
        settings: AppSettings,
        db: DatabaseManager,
        storage: StoragePaths,
        vpn_fleet: VpnFleet,
        rotation_engine: RotationEngine,
        profile_service: ProfileService,
        cookie_service: CookieService,
        on_event: Optional[EventCallback] = None,
        on_metrics: Optional[MetricsHook] = None,
        telemetry_interval_sec: float = 1.0,
    ) -> None:
        self.settings = settings
        self.db = db
        self.storage = storage
        self.vpn_fleet = vpn_fleet
        self.rotation_engine = rotation_engine
        self.profile_service = profile_service
        self.cookie_service = cookie_service
        self.on_event = on_event
        self.on_metrics = on_metrics
        self.telemetry_interval_sec = max(0.25, float(telemetry_interval_sec))

        self._sessions: dict[str, _ManagedSession] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._telemetry_task: Optional[asyncio.Task[Any]] = None
        self._running = False

        # Wire active profile guard and rotation callbacks automatically
        self.profile_service.set_active_checker(self.is_profile_active)
        self.rotation_engine.set_rotation_applied_callback(self._on_rotation_applied)
        self.rotation_engine.on_recycle_context = self._on_recycle_context

    def set_event_callback(self, on_event: Optional[EventCallback]) -> None:
        self.on_event = on_event

    def set_metrics_hook(self, on_metrics: Optional[MetricsHook]) -> None:
        self.on_metrics = on_metrics

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self._telemetry_task is None:
            self._telemetry_task = asyncio.create_task(self._telemetry_loop())

    async def shutdown(self) -> None:
        self._running = False
        if self._telemetry_task is not None:
            self._telemetry_task.cancel()
            try:
                await self._telemetry_task
            except asyncio.CancelledError:
                pass
            self._telemetry_task = None

        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

        for sid in list(self._sessions.keys()):
            try:
                await self.stop_session(sid)
            except Exception as exc:
                log.debug("Error stopping session %s during shutdown: %s", sid, exc)

    async def reconcile_stale_runs(self) -> int:
        """Transition any leftover DB session_runs stuck in active states to 'interrupted'."""
        now = int(time.time())
        updated = await self.db.execute(
            """
            UPDATE session_runs
            SET status = 'interrupted',
                ended_at = COALESCE(ended_at, ?)
            WHERE status IN ('starting', 'running', 'stopping')
            """,
            (now,),
        )
        return max(0, int(updated))

    def is_profile_active(self, profile_id: str) -> bool:
        for session in self._sessions.values():
            if session.summary.profile_id == profile_id and session.summary.status in {
                "starting",
                "running",
                "stopping",
            }:
                return True
        return False

    def get_live_handle(self, session_id: str) -> Optional[RunningBrowserHandle]:
        session = self._sessions.get(session_id)
        return session.handle if session is not None else None

    def get_live_collector(self, session_id: str) -> Optional[CaptureCollector]:
        session = self._sessions.get(session_id)
        return session.collector if session is not None else None

    def get_live_router(self, session_id: str) -> Optional[ProxyRouter]:
        session = self._sessions.get(session_id)
        return session.router if session is not None else None

    async def _emit(self, topic: str, event_type: str, session_id: Optional[str], data: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic=topic,  # type: ignore[arg-type]
                    type=event_type,
                    ts=int(time.time()),
                    session_id=session_id,
                    data=data,
                )
            )
        except Exception:
            log.debug("SessionManager on_event callback failed", exc_info=True)

    def _merge_launch_config(self, req: SessionLaunchRequest) -> AppConfigModel:
        if req.config_override is not None:
            cfg = req.config_override.model_copy(deep=True)
        else:
            cfg = self.settings.get_unmasked_config()

        if req.browser is not None:
            cfg.browser = req.browser.model_copy(deep=True)
        if req.stealth is not None:
            cfg.stealth = req.stealth.model_copy(deep=True)
        if req.proxy is not None:
            cfg.proxy = req.proxy.model_copy(deep=True)
        if req.rotation is not None:
            cfg.rotation = req.rotation.model_copy(deep=True)

        cfg.browser.cdp_bind_host = validate_bind_host(cfg.browser.cdp_bind_host)
        cfg.ui.bind_host = validate_bind_host(cfg.ui.bind_host)
        return cfg

    def _parse_static_proxy_upstream(self, proxy_url: Optional[str]) -> tuple[UpstreamTarget, str]:
        raw = (proxy_url or "").strip()
        if not raw:
            raise ValueError("static_proxy mode requires proxy.static_proxy_url to be configured.")
        parsed = urllib.parse.urlparse(raw)
        if not parsed.scheme or not parsed.hostname or not parsed.port:
            raise ValueError(f"Invalid static_proxy_url: {redact_proxy_url(raw)}")
        scheme = parsed.scheme.lower()
        kind = "socks5" if scheme.startswith("socks") else "http"
        return (
            UpstreamTarget(
                kind=kind,  # type: ignore[arg-type]
                host=parsed.hostname,
                port=int(parsed.port),
                username=urllib.parse.unquote(parsed.username) if parsed.username else None,
                password=urllib.parse.unquote(parsed.password) if parsed.password else None,
                label="static_proxy",
            ),
            redact_proxy_url(raw) or "static_proxy",
        )

    async def _resolve_upstream(
        self,
        cfg: AppConfigModel,
    ) -> tuple[UpstreamTarget, Optional[int], Optional[str], Optional[str], Optional[str], str]:
        proxy_cfg = cfg.proxy
        mode = proxy_cfg.mode

        if mode == "privado_fleet":
            try:
                worker = await self.rotation_engine.ensure_worker_for_new_session(
                    cfg.rotation,
                    preferred_worker_index=proxy_cfg.worker_index,
                    country=proxy_cfg.country,
                    city=proxy_cfg.city,
                    allow_direct_fallback=proxy_cfg.allow_direct_fallback,
                )
                if not worker.egress_ip:
                    probed = await self.vpn_fleet.probe_worker(worker.worker_index)
                    if not probed.healthy or not probed.egress_ip:
                        raise VpnUnavailableError(
                            f"PrivadoVPN worker {worker.worker_index} failed egress IP probe: "
                            f"{probed.last_error or 'unreachable'}"
                        )
                    worker = probed
            except VpnUnavailableError:
                if not proxy_cfg.allow_direct_fallback:
                    raise
                log.warning("PrivadoVPN unavailable; allow_direct_fallback=True so using direct mode.")
                return (
                    UpstreamTarget(kind="direct", label="direct-fallback"),
                    None,
                    None,
                    None,
                    None,
                    "direct-fallback",
                )

            upstream = self.rotation_engine.build_upstream_target(
                worker,
                close_active_tunnels=cfg.rotation.close_active_tunnels,
            )
            label = f"privado-vpn{worker.worker_index} ({worker.bind_host}:{worker.proxy_port})"
            return (
                upstream,
                worker.worker_index,
                worker.egress_ip,
                worker.egress_country or worker.configured_country,
                worker.egress_city or worker.configured_city,
                label,
            )

        if mode == "tor":
            idx = len(self._sessions)
            tor_port = int(proxy_cfg.tor_socks_start_port) + (
                idx % max(1, int(proxy_cfg.tor_socks_port_count))
            )
            return (
                UpstreamTarget(kind="socks5", host="127.0.0.1", port=tor_port, label="tor"),
                None,
                None,
                None,
                None,
                f"socks5://127.0.0.1:{tor_port}",
            )

        if mode == "static_proxy":
            upstream, redacted = self._parse_static_proxy_upstream(proxy_cfg.static_proxy_url)
            return upstream, None, None, None, None, redacted

        if mode == "ipoasis":
            api_key = (proxy_cfg.ipoasis_api_key or "").strip()
            if not api_key:
                raise ValueError("ipoasis mode requires proxy.ipoasis_api_key to be configured.")
            import aiohttp

            async with aiohttp.ClientSession() as http_sess:
                proxy_dict = await fetch_ipoasis_proxy(
                    http_sess,
                    api_key,
                    country=proxy_cfg.ipoasis_country or "US",
                )
            upstream, redacted = self._parse_static_proxy_upstream(
                self._dict_to_proxy_url(proxy_dict)
            )
            upstream.label = "ipoasis"
            return upstream, None, None, proxy_cfg.ipoasis_country, None, redacted

        # mode == "direct"
        return UpstreamTarget(kind="direct", label="direct"), None, None, None, None, "direct"

    @staticmethod
    def _dict_to_proxy_url(proxy_dict: dict[str, Any]) -> str:
        server = str(proxy_dict.get("server") or "")
        user = str(proxy_dict.get("username") or "")
        pw = str(proxy_dict.get("password") or "")
        if not user and not pw:
            return server
        parsed = urllib.parse.urlparse(server)
        auth = f"{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pw, safe='')}@"
        return f"{parsed.scheme}://{auth}{parsed.hostname}:{parsed.port}"

    async def _on_http_event(
        self,
        session_id: str,
        status_code: Optional[int],
        is_error: bool,
        is_blocked: bool,
    ) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        if session.registered_rotation:
            try:
                rec = await self.rotation_engine.notify_http_event(
                    session_id=session_id,
                    status_code=status_code,
                    is_error=is_error,
                    is_blocked=is_blocked,
                )
                if rec is not None and rec.success:
                    await self._apply_rotation_record_to_session(session, rec)
            except Exception as exc:
                log.debug("RotationEngine notify_http_event failed for %s: %s", session_id, exc)

    async def _on_rotation_applied(self, record: RotationEventRecord) -> None:
        if not record.session_id or not record.success:
            return
        session = self._sessions.get(record.session_id)
        if session is None:
            return
        await self._apply_rotation_record_to_session(session, record)

    async def _on_recycle_context(self, session_id: str, record: RotationEventRecord) -> None:
        if not record.success:
            return
        session = self._sessions.get(session_id)
        if session is None:
            return

        async with session.lock:
            handle = session.handle
            old_ctx = handle.context
            if old_ctx is None:
                return

            recycled_mode = "cookies_cleared"
            browser = handle.browser
            # Ephemeral contexts with a live Browser object can be replaced cleanly;
            # persistent contexts own the browser process so we clear state in-place.
            can_replace_context = (
                browser is not None
                and session.summary.profile_id is None
                and hasattr(browser, "new_context")
            )
            if can_replace_context:
                try:
                    b_cfg = session.cfg.browser
                    s_cfg = session.cfg.stealth
                    ctx_opts: dict[str, Any] = {
                        "viewport": {
                            "width": int(b_cfg.viewport_width),
                            "height": int(b_cfg.viewport_height),
                        },
                        "locale": b_cfg.locale or "en-US",
                        "accept_downloads": True,
                        "ignore_https_errors": bool(s_cfg.ignore_https_errors),
                    }
                    if b_cfg.timezone:
                        ctx_opts["timezone_id"] = b_cfg.timezone
                    if b_cfg.user_agent:
                        ctx_opts["user_agent"] = b_cfg.user_agent

                    new_ctx = await browser.new_context(**ctx_opts)
                    if s_cfg.enabled:
                        if session.summary.engine == "patchright":
                            from stealth_browser import STEALTH_INIT_SCRIPT

                            parts = [STEALTH_INIT_SCRIPT.strip()]
                            if s_cfg.init_script and s_cfg.init_script.strip():
                                parts.append(s_cfg.init_script.strip())
                            await new_ctx.add_init_script("\n\n".join(parts))
                        elif s_cfg.init_script and s_cfg.init_script.strip():
                            await new_ctx.add_init_script(s_cfg.init_script.strip())

                    new_page = await new_ctx.new_page()
                    handle.context = new_ctx
                    handle.page = new_page
                    session.collector.attach_context(
                        new_ctx, expected_origin=session.summary.target_url
                    )
                    await session.collector.prepare_context()
                    try:
                        await old_ctx.close()
                    except Exception:
                        pass
                    recycled_mode = "context_replaced"
                except Exception as exc:
                    log.debug(
                        "Context replacement failed for %s (%s); falling back to cookie clear",
                        session_id,
                        exc,
                    )
                    can_replace_context = False

            if not can_replace_context:
                try:
                    await old_ctx.clear_cookies()
                except Exception as exc:
                    log.debug("clear_cookies failed during recycle for %s: %s", session_id, exc)

            session.collector._record_browser_event(
                "context-recycled",
                page_url=str(getattr(handle.page, "url", "") or "") or None,
                details={
                    "mode": recycled_mode,
                    "rotation_id": record.id,
                    "to_worker": record.to_worker,
                    "to_ip": record.to_ip,
                },
            )

    async def _apply_rotation_record_to_session(
        self,
        session: _ManagedSession,
        rec: RotationEventRecord,
    ) -> None:
        if rec.id in session.applied_rotation_ids:
            return
        session.applied_rotation_ids.append(rec.id)

        session.summary.rotations_count += 1
        if rec.to_worker is not None:
            session.summary.vpn_worker_index = rec.to_worker
        if rec.to_ip:
            session.summary.egress_ip = rec.to_ip
        if rec.country:
            session.summary.egress_country = rec.country
        if rec.city:
            session.summary.egress_city = rec.city

        await self.db.execute(
            """
            UPDATE session_runs
            SET vpn_worker_index = ?, egress_ip = ?, egress_country = ?, egress_city = ?,
                rotations_count = ?
            WHERE id = ?
            """,
            (
                session.summary.vpn_worker_index,
                session.summary.egress_ip,
                session.summary.egress_country,
                session.summary.egress_city,
                session.summary.rotations_count,
                session.session_id,
            ),
        )
        await self._emit(
            "session",
            "session.updated",
            session.session_id,
            session.summary.model_dump(),
        )

    def _sync_summary_counters(self, session: _ManagedSession) -> SessionSummary:
        counters = session.router.get_counters()
        session.summary.bytes_tx = counters.bytes_tx
        session.summary.bytes_rx = counters.bytes_rx
        session.summary.requests_count = session.collector.requests_count
        session.summary.errors_count = session.collector.errors_count
        session.summary.blocks_count = session.collector.blocks_count
        session.summary.screenshots_count = session.collector.screenshots_count
        session.summary.downloads_count = session.collector.downloads_count
        return session.summary.model_copy(deep=True)

    async def _persist_session_row(self, summary: SessionSummary) -> None:
        await self.db.execute(
            """
            INSERT INTO session_runs (
                id, status, engine, headless, launch_mode, cdp_endpoint, ws_endpoint,
                endpoint_label, profile_id, script_name, target_url, vpn_worker_index,
                egress_ip, egress_country, egress_city, proxy_redacted, started_at, ended_at,
                bytes_tx, bytes_rx, requests_count, errors_count, blocks_count,
                rotations_count, screenshots_count, downloads_count, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                cdp_endpoint = excluded.cdp_endpoint,
                ws_endpoint = excluded.ws_endpoint,
                endpoint_label = excluded.endpoint_label,
                vpn_worker_index = excluded.vpn_worker_index,
                egress_ip = excluded.egress_ip,
                egress_country = excluded.egress_country,
                egress_city = excluded.egress_city,
                proxy_redacted = excluded.proxy_redacted,
                ended_at = excluded.ended_at,
                bytes_tx = excluded.bytes_tx,
                bytes_rx = excluded.bytes_rx,
                requests_count = excluded.requests_count,
                errors_count = excluded.errors_count,
                blocks_count = excluded.blocks_count,
                rotations_count = excluded.rotations_count,
                screenshots_count = excluded.screenshots_count,
                downloads_count = excluded.downloads_count,
                error_message = excluded.error_message
            """,
            (
                summary.id,
                summary.status,
                summary.engine,
                1 if summary.headless else 0,
                summary.launch_mode,
                summary.cdp_endpoint,
                summary.ws_endpoint,
                summary.endpoint_label,
                summary.profile_id,
                summary.script_name,
                summary.target_url,
                summary.vpn_worker_index,
                summary.egress_ip,
                summary.egress_country,
                summary.egress_city,
                summary.proxy_redacted,
                summary.started_at,
                summary.ended_at,
                summary.bytes_tx,
                summary.bytes_rx,
                summary.requests_count,
                summary.errors_count,
                summary.blocks_count,
                summary.rotations_count,
                summary.screenshots_count,
                summary.downloads_count,
                summary.error_message,
            ),
        )

    async def launch_session(self, req: SessionLaunchRequest) -> SessionSummary:
        cfg = self._merge_launch_config(req)
        engine = cfg.browser.engine
        if engine not in {"patchright", "camoufox"}:
            raise ValueError(
                f"Engine '{engine}' is not supported by SessionManager; choose 'patchright' or 'camoufox'."
            )

        profile_dir: Optional[Path] = None
        cookies: list[dict[str, Any]] = []
        if req.profile_id:
            if self.is_profile_active(req.profile_id):
                raise ProfileInUseError(
                    f"Profile '{req.profile_id}' is already in use by an active browser session."
                )
            profile = await self.profile_service.get_profile(req.profile_id)
            if profile is None:
                raise ProfileNotFoundError(f"Profile not found: {req.profile_id}")
            profile_dir = await self.profile_service.get_profile_dir(req.profile_id)
            cookies = await self.profile_service.resolve_launch_cookies(req.profile_id)
            if not cfg.browser.user_agent and profile.user_agent:
                cfg.browser.user_agent = profile.user_agent
            if not cfg.browser.timezone and profile.timezone:
                cfg.browser.timezone = profile.timezone
            if profile.locale and cfg.browser.locale == "en-US":
                cfg.browser.locale = profile.locale

        session_id = f"sess_{uuid.uuid4().hex[:12]}"
        started_at = int(time.time())

        # Resolve upstream exit (fail-closed VpnUnavailableError before spawning any browser)
        upstream, worker_idx, egress_ip, egress_country, egress_city, proxy_redacted = (
            await self._resolve_upstream(cfg)
        )

        def _on_proxy_error(_target: UpstreamTarget, _exc: Exception) -> None:
            if worker_idx is not None:
                try:
                    loop = asyncio.get_running_loop()
                    if not loop.is_closed():
                        task = loop.create_task(self.rotation_engine.notify_proxy_error(session_id))
                        self._bg_tasks.add(task)
                        task.add_done_callback(self._bg_tasks.discard)
                except RuntimeError:
                    pass

        router = ProxyRouter(
            upstream=upstream,
            bind_host="127.0.0.1",
            on_error_callback=_on_proxy_error,
        )
        await router.start()
        proxy_url = router.local_url

        collector = CaptureCollector(
            session_id=session_id,
            storage=self.storage,
            on_event=self.on_event,
            http_event_hook=self._on_http_event,
            expected_origin=req.target_url,
            platform=engine,
            profile_id=req.profile_id or "",
            mode=cfg.browser.launch_mode,
        )

        adapter: BrowserPatchrightAdapter | BrowserCamoufoxAdapter
        if engine == "patchright":
            adapter = BrowserPatchrightAdapter(storage=self.storage, capture_collector=collector)
        else:
            adapter = BrowserCamoufoxAdapter(storage=self.storage, capture_collector=collector)

        registered_rotation = False
        try:
            if cfg.proxy.mode == "privado_fleet" and worker_idx is not None:
                self.rotation_engine.register_session(
                    session_id=session_id,
                    policy=cfg.rotation,
                    router=router,
                    initial_worker=worker_idx,
                )
                registered_rotation = True

            if isinstance(adapter, BrowserCamoufoxAdapter):
                handle = await adapter.launch(
                    session_id=session_id,
                    cfg=cfg,
                    profile_dir=profile_dir,
                    proxy_url=proxy_url,
                    cookies=cookies,
                    resolved_exit_ip=egress_ip,
                )
            else:
                handle = await adapter.launch(
                    session_id=session_id,
                    cfg=cfg,
                    profile_dir=profile_dir,
                    proxy_url=proxy_url,
                    cookies=cookies,
                )

            collector.attach_context(handle.context, expected_origin=req.target_url)
            await collector.prepare_context()
            if cfg.browser.screenshot_interval_sec > 0:
                collector.start_screenshot_loop(cfg.browser.screenshot_interval_sec)

            summary = SessionSummary(
                id=session_id,
                status="running",
                engine=engine,
                headless=bool(cfg.browser.headless),
                launch_mode=handle.launch_mode,
                cdp_endpoint=handle.cdp_endpoint,
                ws_endpoint=handle.ws_endpoint,
                endpoint_label=handle.endpoint_label,
                profile_id=req.profile_id,
                script_name=req.script_name,
                target_url=req.target_url,
                vpn_worker_index=worker_idx,
                egress_ip=egress_ip,
                egress_country=egress_country,
                egress_city=egress_city,
                proxy_redacted=proxy_redacted,
                started_at=started_at,
            )

            managed = _ManagedSession(
                session_id=session_id,
                cfg=cfg,
                summary=summary,
                router=router,
                adapter=adapter,
                collector=collector,
                handle=handle,
                registered_rotation=registered_rotation,
            )
            self._sessions[session_id] = managed

            if req.target_url and req.target_url.strip():
                try:
                    await handle.page.goto(
                        req.target_url.strip(),
                        wait_until="domcontentloaded",
                        timeout=30000,
                    )
                except Exception as nav_exc:
                    summary.error_message = f"Initial navigation failed: {nav_exc}"
                    collector._record_browser_event(
                        "navigation-error",
                        page_url=req.target_url.strip(),
                        details={"error": str(nav_exc)},
                    )

            final_summary = self._sync_summary_counters(managed)
            await self._persist_session_row(final_summary)
            await self._emit("session", "session.started", session_id, final_summary.model_dump())

            if self.on_metrics is not None and not self._running:
                await self.start()

            return final_summary
        except Exception:
            self._sessions.pop(session_id, None)
            if registered_rotation:
                self.rotation_engine.unregister_session(session_id)
            try:
                await collector.stop()
            except Exception:
                pass
            try:
                await adapter.close()
            except Exception:
                pass
            try:
                await router.stop()
            except Exception:
                pass
            raise

    async def stop_session(self, session_id: str) -> SessionSummary:
        session = self._sessions.get(session_id)
        if session is None:
            existing = await self.get_session(session_id)
            if existing is None:
                raise KeyError(f"Session not found: {session_id}")
            return existing

        async with session.lock:
            session.summary.status = "stopping"
            if session.registered_rotation:
                self.rotation_engine.unregister_session(session_id)
                session.registered_rotation = False

            if session.summary.profile_id:
                try:
                    extracted = await session.adapter.extract_cookies()
                    if extracted:
                        await self.cookie_service.sync_session_cookies(
                            session.summary.profile_id,
                            extracted,
                        )
                except Exception as exc:
                    log.warning(
                        "Failed syncing cookies on stop for session %s: %s", session_id, exc
                    )

            try:
                await session.collector.stop()
            except Exception as exc:
                log.debug("Error stopping CaptureCollector (%s): %s", session_id, exc)

            try:
                await session.adapter.close()
            except Exception as exc:
                log.debug("Error closing browser adapter (%s): %s", session_id, exc)

            try:
                await session.router.stop()
            except Exception as exc:
                log.debug("Error stopping ProxyRouter (%s): %s", session_id, exc)

            session.summary.status = "stopped"
            session.summary.ended_at = int(time.time())
            final_summary = self._sync_summary_counters(session)
            self._sessions.pop(session_id, None)

            await self._persist_session_row(final_summary)
            await self._emit("session", "session.stopped", session_id, final_summary.model_dump())
            return final_summary

    async def rotate_session_exit(
        self,
        session_id: str,
        country: Optional[str] = None,
        city: Optional[str] = None,
    ) -> RotationEventRecord:
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"Active session not found: {session_id}")
        if not session.registered_rotation:
            raise VpnUnavailableError(
                f"Session '{session_id}' is not using PrivadoVPN fleet rotation."
            )

        rec = await self.rotation_engine.trigger_manual_rotation(
            session_id=session_id,
            country=country,
            city=city,
        )
        if rec.success:
            await self._apply_rotation_record_to_session(session, rec)
        return rec

    async def take_screenshot(self, session_id: str, full_page: bool = False) -> ScreenshotRecord:
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"Active session not found: {session_id}")
        rec = await session.adapter.take_screenshot(full_page=full_page)
        summary = self._sync_summary_counters(session)
        await self._persist_session_row(summary)
        return rec

    def _row_to_summary(self, row: Any) -> SessionSummary:
        return SessionSummary(
            id=str(row["id"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            engine=str(row["engine"]),  # type: ignore[arg-type]
            headless=bool(row["headless"]),
            launch_mode=str(row["launch_mode"]),  # type: ignore[arg-type]
            cdp_endpoint=row["cdp_endpoint"],
            ws_endpoint=row["ws_endpoint"],
            endpoint_label=row["endpoint_label"],
            profile_id=row["profile_id"],
            script_name=row["script_name"],
            target_url=row["target_url"],
            vpn_worker_index=row["vpn_worker_index"],
            egress_ip=row["egress_ip"],
            egress_country=row["egress_country"],
            egress_city=row["egress_city"],
            proxy_redacted=row["proxy_redacted"],
            started_at=int(row["started_at"]),
            ended_at=int(row["ended_at"]) if row["ended_at"] is not None else None,
            bytes_tx=int(row["bytes_tx"] or 0),
            bytes_rx=int(row["bytes_rx"] or 0),
            requests_count=int(row["requests_count"] or 0),
            errors_count=int(row["errors_count"] or 0),
            blocks_count=int(row["blocks_count"] or 0),
            rotations_count=int(row["rotations_count"] or 0),
            screenshots_count=int(row["screenshots_count"] or 0),
            downloads_count=int(row["downloads_count"] or 0),
            error_message=row["error_message"],
        )

    async def list_sessions(self, limit: int = 100) -> list[SessionSummary]:
        safe_limit = max(1, min(500, int(limit)))
        rows = await self.db.fetchall(
            "SELECT * FROM session_runs ORDER BY started_at DESC LIMIT ?",
            (safe_limit,),
        )
        summaries: list[SessionSummary] = []
        seen: set[str] = set()
        for row in rows:
            sid = str(row["id"])
            seen.add(sid)
            live = self._sessions.get(sid)
            if live is not None:
                summaries.append(self._sync_summary_counters(live))
            else:
                summaries.append(self._row_to_summary(row))

        for sid, live in self._sessions.items():
            if sid not in seen:
                summaries.insert(0, self._sync_summary_counters(live))
        return summaries

    async def get_session(self, session_id: str) -> Optional[SessionSummary]:
        live = self._sessions.get(session_id)
        if live is not None:
            return self._sync_summary_counters(live)
        row = await self.db.fetchone("SELECT * FROM session_runs WHERE id = ?", (session_id,))
        if row is None:
            return None
        return self._row_to_summary(row)

    async def _require_session_exists(self, session_id: str) -> Path:
        if session_id in self._sessions:
            return get_session_artifact_dir(self.storage, session_id)
        existing = await self.get_session(session_id)
        if existing is None:
            raise KeyError(f"Session not found: {session_id}")
        return get_session_artifact_dir(self.storage, session_id)

    async def get_console(self, session_id: str, limit: int = 200) -> list[ConsoleEntry]:
        live = self._sessions.get(session_id)
        if live is not None:
            return live.collector.get_console_entries(limit=limit)
        session_dir = await self._require_session_exists(session_id)
        return _read_jsonl_models(session_dir / "console.jsonl", ConsoleEntry, limit=limit)

    async def get_network_events(self, session_id: str, limit: int = 200) -> list[NetworkEvent]:
        live = self._sessions.get(session_id)
        if live is not None:
            return live.collector.get_network_events(limit=limit)
        session_dir = await self._require_session_exists(session_id)
        return _read_jsonl_models(session_dir / "network.jsonl", NetworkEvent, limit=limit)

    async def get_events(self, session_id: str, limit: int = 200) -> list[BrowserEvent]:
        live = self._sessions.get(session_id)
        if live is not None:
            return live.collector.get_browser_events(limit=limit)
        session_dir = await self._require_session_exists(session_id)
        return _read_jsonl_models(session_dir / "events.jsonl", BrowserEvent, limit=limit)

    async def get_screenshots(self, session_id: str) -> list[ScreenshotRecord]:
        live = self._sessions.get(session_id)
        if live is not None:
            return live.collector.get_screenshots()
        session_dir = await self._require_session_exists(session_id)
        return _read_jsonl_models(session_dir / "screenshots.jsonl", ScreenshotRecord)

    async def get_downloads(self, session_id: str) -> list[DownloadRecord]:
        live = self._sessions.get(session_id)
        if live is not None:
            return live.collector.get_downloads()
        session_dir = await self._require_session_exists(session_id)
        return _read_jsonl_models(session_dir / "downloads.jsonl", DownloadRecord)

    def resolve_artifact_file(self, session_id: str, kind: str, filename: str) -> Path:
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in ALLOWED_ARTIFACT_KINDS:
            raise ValueError(
                f"Invalid artifact kind {kind!r}; expected one of {sorted(ALLOWED_ARTIFACT_KINDS)}."
            )

        raw_sid = str(session_id or "").strip()
        if not raw_sid or "/" in raw_sid or "\\" in raw_sid or ".." in raw_sid or "\x00" in raw_sid:
            raise ValueError(f"Unsafe session_id: {session_id!r}")
        safe_sid = sanitize_identifier(raw_sid, default="")
        if not safe_sid or safe_sid != raw_sid:
            raise ValueError(f"Invalid session_id: {session_id!r}")

        raw_file = str(filename or "").strip()
        if not raw_file or "/" in raw_file or "\\" in raw_file or ".." in raw_file or "\x00" in raw_file:
            raise ValueError(f"Unsafe artifact filename: {filename!r}")

        base = self.storage.sessions_artifacts_dir.resolve()
        target = safe_join(base, safe_sid, clean_kind, raw_file)
        if not target.is_relative_to(base):
            raise ValueError("Artifact path escapes sessions artifacts directory.")
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {raw_sid}/{clean_kind}/{raw_file}")
        return target

    def collect_telemetry_snapshots(self) -> list[SessionTelemetrySnapshot]:
        snapshots: list[SessionTelemetrySnapshot] = []
        now = int(time.time())
        for sid, session in list(self._sessions.items()):
            counters = session.router.get_counters()
            snap = SessionTelemetrySnapshot(
                session_id=sid,
                ts=now,
                bytes_tx=counters.bytes_tx,
                bytes_rx=counters.bytes_rx,
                requests_count=session.collector.requests_count,
                errors_count=session.collector.errors_count,
                blocks_count=session.collector.blocks_count,
                latencies_ms=session.collector.get_recent_latencies(),
            )
            snapshots.append(snap)
            if self.on_metrics is not None:
                try:
                    self.on_metrics(snap)
                except Exception:
                    log.debug("on_metrics hook failed for %s", sid, exc_info=True)
        return snapshots

    async def _telemetry_loop(self) -> None:
        while self._running:
            try:
                if self._sessions:
                    self.collect_telemetry_snapshots()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("SessionManager telemetry loop iteration failed", exc_info=True)
            await asyncio.sleep(self.telemetry_interval_sec)


__all__ = ["ALLOWED_ARTIFACT_KINDS", "SessionManager"]
