"""Stage 2 Part 4: Real Patchright & Camoufox browser launch, capture, and SessionManager tests."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError

from app.api.profile_routes import router as profile_router
from app.api.session_routes import router as session_router
from app.config import AppSettings
from app.db import DatabaseManager
from app.models import (
    AppConfigModel,
    BrowserConfig,
    ProxyVpnConfig,
    RotationPolicyConfig,
    SessionLaunchRequest,
    UiConfig,
    VpnWorkerStatus,
)
from app.services.browser_camoufox import BrowserCamoufoxAdapter
from app.services.capture_collector import CaptureCollector
from app.services.cookie_service import CookieService
from app.services.profile_service import ProfileService
from app.services.rotation_engine import RotationEngine
from app.services.session_manager import SessionManager
from app.services.vpn_catalog import VpnCatalogService
from app.services.vpn_fleet import VpnFleet
from app.storage import StoragePaths


@pytest_asyncio.fixture
async def m3_env(
    tmp_path: Path,
    isolated_db: DatabaseManager,
    isolated_storage: StoragePaths,
    isolated_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[dict[str, Any]]:
    fleet_dir = tmp_path / "privado-vpn-fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    events: list[Any] = []

    async def on_event(env: Any) -> None:
        events.append(env)

    catalog_svc = VpnCatalogService(storage=isolated_storage)
    fleet = VpnFleet(
        fleet_dir=fleet_dir,
        db=isolated_db,
        storage=isolated_storage,
        catalog_service=catalog_svc,
        on_event=on_event,
        default_bind_host="127.0.0.1",
    )

    async def _docker_down(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        return 1, "", "docker engine stopped in test"

    monkeypatch.setattr(fleet, "_run_exec", _docker_down)

    rotation_engine = RotationEngine(
        vpn_fleet=fleet,
        default_policy=RotationPolicyConfig(enabled=True),
        on_event=on_event,
    )
    cookie_svc = CookieService(isolated_db)
    profile_svc = ProfileService(
        db=isolated_db,
        storage=isolated_storage,
        cookie_service=cookie_svc,
    )
    session_mgr = SessionManager(
        settings=isolated_settings,
        db=isolated_db,
        storage=isolated_storage,
        vpn_fleet=fleet,
        rotation_engine=rotation_engine,
        profile_service=profile_svc,
        cookie_service=cookie_svc,
        on_event=on_event,
    )

    api = FastAPI()
    api.include_router(session_router)
    api.include_router(profile_router)
    api.state.db = isolated_db
    api.state.storage = isolated_storage
    api.state.settings = isolated_settings
    api.state.vpn_fleet = fleet
    api.state.rotation_engine = rotation_engine
    api.state.cookie_service = cookie_svc
    api.state.profile_service = profile_svc
    api.state.session_manager = session_mgr

    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "app": api,
            "client": client,
            "db": isolated_db,
            "storage": isolated_storage,
            "settings": isolated_settings,
            "fleet": fleet,
            "rotation_engine": rotation_engine,
            "cookie_service": cookie_svc,
            "profile_service": profile_svc,
            "session_manager": session_mgr,
            "events": events,
        }

    await session_mgr.shutdown()


async def _wait_for_download(
    client: httpx.AsyncClient,
    session_id: str,
    timeout_sec: float = 10.0,
) -> list[dict[str, Any]]:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/api/sessions/{session_id}/downloads")
        if resp.status_code == 200:
            items = resp.json()
            if items and items[0].get("status") == "completed":
                return items
        await asyncio.sleep(0.15)
    return (await client.get(f"/api/sessions/{session_id}/downloads")).json()


async def _wait_for_console_levels(
    client: httpx.AsyncClient,
    session_id: str,
    expected_texts: set[str],
    timeout_sec: float = 5.0,
) -> list[dict[str, Any]]:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    items: list[dict[str, Any]] = []
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/api/sessions/{session_id}/console")
        if resp.status_code == 200:
            items = resp.json()
            joined = "\n".join(str(e.get("text", "")) for e in items)
            if all(txt in joined for txt in expected_texts):
                return items
        await asyncio.sleep(0.15)
    return items


# ---------------------------------------------------------------------------
# 1. Patchright: headless (direct & CDP) + headful (direct) + full capture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patchright_headless_direct_capture_and_cookie_sync(
    m3_env: dict[str, Any],
    local_test_server,
) -> None:
    client: httpx.AsyncClient = m3_env["client"]
    mgr: SessionManager = m3_env["session_manager"]
    storage: StoragePaths = m3_env["storage"]

    prof = (await client.post("/api/profiles", json={"name": "PatchrightProf", "engine": "patchright"})).json()
    pid = prof["id"]

    launch_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/?error=1"),
            profile_id=pid,
            browser=BrowserConfig(
                engine="patchright",
                headless=True,
                launch_mode="direct",
                channel="chromium",
            ),
            proxy=ProxyVpnConfig(mode="direct"),
        ).model_dump(),
    )
    assert launch_resp.status_code == 201, launch_resp.text
    summary = launch_resp.json()
    sid = summary["id"]
    assert summary["status"] == "running"
    assert summary["engine"] == "patchright"
    assert summary["headless"] is True
    assert summary["launch_mode"] == "direct"
    assert summary["cdp_endpoint"] is None

    # Headless console + pageerror capture
    console_entries = await _wait_for_console_levels(
        client,
        sid,
        {"test-page:ready", "test-page:warn", "test-page:error", "test-page:uncaught"},
    )
    levels = {e["level"] for e in console_entries}
    joined_console = "\n".join(e["text"] for e in console_entries)
    assert "test-page:ready" in joined_console
    assert "test-page:warn" in joined_console
    assert "test-page:error" in joined_console
    assert "pageerror" in levels

    # Trigger download & verify sanitized filename + SHA-256 + artifact serving
    managed = mgr._sessions[sid]
    await managed.handle.page.click("#download-link")
    downloads = await _wait_for_download(client, sid)
    assert len(downloads) >= 1
    dl = downloads[0]
    assert dl["saved_filename"] == "sample-report.txt"
    assert dl["status"] == "completed"
    assert dl["sha256"] and len(dl["sha256"]) == 64
    dl_file = storage.sessions_artifacts_dir / sid / "downloads" / dl["saved_filename"]
    assert dl_file.is_file()
    assert hashlib.sha256(dl_file.read_bytes()).hexdigest() == dl["sha256"]

    # Screenshot capture + PNG artifact fetch
    shot_resp = await client.post(f"/api/sessions/{sid}/screenshot", json={"full_page": False})
    assert shot_resp.status_code == 200
    shot = shot_resp.json()
    assert shot["size_bytes"] > 0
    art_resp = await client.get(shot["url_path"])
    assert art_resp.status_code == 200
    assert art_resp.content.startswith(b"\x89PNG")

    # 429 block signal + browser/network events + cookie sync on stop
    await managed.handle.page.evaluate(
        "document.cookie = 'pr_session_ck=patchright_val; path=/';"
    )
    await managed.handle.page.goto(local_test_server.url("/status/429"), wait_until="domcontentloaded")
    await asyncio.sleep(0.15)

    ev_resp = (await client.get(f"/api/sessions/{sid}/events")).json()
    assert len(ev_resp["browser_events"]) >= 2
    assert any(n.get("status") == 429 for n in ev_resp["network_events"])

    sess_now = (await client.get(f"/api/sessions/{sid}")).json()
    assert sess_now["blocks_count"] >= 1

    stop_resp = await client.post(f"/api/sessions/{sid}/stop")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["status"] == "stopped"

    # Cookie synced back to profile
    prof_cookies = (await client.get(f"/api/cookies?profile_id={pid}&unmask=true")).json()
    assert any(c["name"] == "pr_session_ck" and c["value"] == "patchright_val" for c in prof_cookies)


@pytest.mark.asyncio
async def test_patchright_headless_cdp_and_headful_direct(
    m3_env: dict[str, Any],
    local_test_server,
) -> None:
    client: httpx.AsyncClient = m3_env["client"]

    # Invalid CDP/UI bind host rejected at Pydantic model layer AND raw JSON API layer (422/400)
    with pytest.raises(ValidationError):
        BrowserConfig(cdp_bind_host="0.0.0.0")
    with pytest.raises(ValidationError):
        UiConfig(bind_host="::")

    bad_cdp = await client.post(
        "/api/sessions/launch",
        json={
            "target_url": local_test_server.url("/"),
            "browser": {
                "engine": "patchright",
                "headless": True,
                "launch_mode": "cdp",
                "cdp_bind_host": "0.0.0.0",
                "cdp_port": 9225,
                "channel": "chromium",
            },
            "proxy": {"mode": "direct"},
        },
    )
    assert bad_cdp.status_code in {400, 422}

    # Headless CDP on 127.0.0.1
    cdp_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(
                engine="patchright",
                headless=True,
                launch_mode="cdp",
                cdp_bind_host="127.0.0.1",
                cdp_port=9226,
                channel="chromium",
            ),
            proxy=ProxyVpnConfig(mode="direct"),
        ).model_dump(),
    )
    assert cdp_resp.status_code == 201, cdp_resp.text
    cdp_summary = cdp_resp.json()
    cdp_sid = cdp_summary["id"]
    try:
        assert cdp_summary["launch_mode"] == "cdp"
        assert cdp_summary["endpoint_label"] == "CDP"
        assert cdp_summary["cdp_endpoint"] is not None
        assert cdp_summary["cdp_endpoint"].startswith("http://127.0.0.1:")
        assert cdp_summary["ws_endpoint"] and cdp_summary["ws_endpoint"].startswith("ws://127.0.0.1:")

        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as http_cli:
            ver = await http_cli.get(f"{cdp_summary['cdp_endpoint']}/json/version")
            assert ver.status_code == 200
            assert "webSocketDebuggerUrl" in ver.json()
    finally:
        await client.post(f"/api/sessions/{cdp_sid}/stop")

    # Headful direct launch
    headful_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(
                engine="patchright",
                headless=False,
                launch_mode="direct",
                channel="chromium",
            ),
            proxy=ProxyVpnConfig(mode="direct"),
        ).model_dump(),
    )
    assert headful_resp.status_code == 201, headful_resp.text
    hf_summary = headful_resp.json()
    hf_sid = hf_summary["id"]
    try:
        assert hf_summary["headless"] is False
        shot = await client.post(f"/api/sessions/{hf_sid}/screenshot")
        assert shot.status_code == 200
        assert shot.json()["size_bytes"] > 0
        ev = (await client.get(f"/api/sessions/{hf_sid}/events")).json()
        assert len(ev["network_events"]) >= 1
    finally:
        await client.post(f"/api/sessions/{hf_sid}/stop")


# ---------------------------------------------------------------------------
# 2. Camoufox: GeoIP rule, headless (direct & WS), headful (direct) + capture
# ---------------------------------------------------------------------------


def test_camoufox_geoip_loopback_vs_exit_ip_rule(isolated_storage: StoragePaths) -> None:
    adapter = BrowserCamoufoxAdapter(storage=isolated_storage)
    cfg = AppConfigModel()
    cfg.stealth.camoufox_geoip = True

    assert adapter._resolve_geoip_arg(cfg, "http://127.0.0.1:54321", None) is False
    assert adapter._resolve_geoip_arg(cfg, "http://127.0.0.1:54321", "127.0.0.1") is False
    assert adapter._resolve_geoip_arg(cfg, "http://127.0.0.1:54321", "198.51.100.42") == "198.51.100.42"


@pytest.mark.asyncio
async def test_camoufox_headless_direct_ws_and_headful_capture(
    m3_env: dict[str, Any],
    local_test_server,
) -> None:
    client: httpx.AsyncClient = m3_env["client"]
    mgr: SessionManager = m3_env["session_manager"]
    storage: StoragePaths = m3_env["storage"]

    # 1. Headless direct launch + console/pageerror + download + screenshot + network/browser events
    r_dir = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/?error=1"),
            browser=BrowserConfig(
                engine="camoufox",
                headless=True,
                launch_mode="direct",
            ),
            proxy=ProxyVpnConfig(mode="direct"),
        ).model_dump(),
    )
    assert r_dir.status_code == 201, r_dir.text
    s_dir = r_dir.json()
    sid_dir = s_dir["id"]
    try:
        assert s_dir["engine"] == "camoufox"
        assert s_dir["headless"] is True
        assert s_dir["launch_mode"] == "direct"

        console_entries = await _wait_for_console_levels(
            client,
            sid_dir,
            {"test-page:ready", "test-page:warn", "test-page:error"},
        )
        assert any("test-page:ready" in e["text"] for e in console_entries)

        managed = mgr._sessions[sid_dir]
        await managed.handle.page.click("#download-link")
        downloads = await _wait_for_download(client, sid_dir)
        assert len(downloads) >= 1
        assert downloads[0]["saved_filename"] == "sample-report.txt"
        assert (storage.sessions_artifacts_dir / sid_dir / "downloads" / downloads[0]["saved_filename"]).is_file()

        shot = await client.post(f"/api/sessions/{sid_dir}/screenshot")
        assert shot.status_code == 200
        assert shot.json()["size_bytes"] > 0

        events = (await client.get(f"/api/sessions/{sid_dir}/events")).json()
        assert len(events["browser_events"]) >= 2
        assert len(events["network_events"]) >= 1
    finally:
        await client.post(f"/api/sessions/{sid_dir}/stop")

    # 2. Headless WS mode (launch_mode="cdp" maps to "ws" on 127.0.0.1 for Camoufox)
    r_ws = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(
                engine="camoufox",
                headless=True,
                launch_mode="cdp",
                cdp_bind_host="127.0.0.1",
                cdp_port=9236,
            ),
            proxy=ProxyVpnConfig(mode="direct"),
        ).model_dump(),
    )
    assert r_ws.status_code == 201, r_ws.text
    s_ws = r_ws.json()
    sid_ws = s_ws["id"]
    server_proc = mgr._sessions[sid_ws].handle.server_process
    try:
        assert s_ws["launch_mode"] == "ws"
        assert s_ws["endpoint_label"] == "Playwright WS"
        assert s_ws["ws_endpoint"] and s_ws["ws_endpoint"].startswith("ws://127.0.0.1:")
        shot_ws = await client.post(f"/api/sessions/{sid_ws}/screenshot")
        assert shot_ws.status_code == 200
        assert shot_ws.json()["size_bytes"] > 0
    finally:
        await client.post(f"/api/sessions/{sid_ws}/stop")
    if server_proc is not None:
        assert server_proc.returncode is not None

    # 3. Headful direct launch
    r_hf = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(
                engine="camoufox",
                headless=False,
                launch_mode="direct",
            ),
            proxy=ProxyVpnConfig(mode="direct"),
        ).model_dump(),
    )
    assert r_hf.status_code == 201, r_hf.text
    s_hf = r_hf.json()
    sid_hf = s_hf["id"]
    try:
        assert s_hf["headless"] is False
        shot_hf = await client.post(f"/api/sessions/{sid_hf}/screenshot")
        assert shot_hf.status_code == 200
        assert shot_hf.json()["size_bytes"] > 0
    finally:
        await client.post(f"/api/sessions/{sid_hf}/stop")


# ---------------------------------------------------------------------------
# 3. CaptureCollector & SessionManager: pages[0], TargetClosedError, reconcile, 503, artifacts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capture_collector_pages0_target_closed_and_download_sanitize(
    isolated_storage: StoragePaths,
) -> None:
    class TargetClosedError(Exception):
        pass

    class _FakePage:
        def __init__(self, url: str) -> None:
            self.url = url
            self._handlers: dict[str, list[Any]] = {}
            self._closed = False

        def on(self, event: str, fn: Any) -> None:
            self._handlers.setdefault(event, []).append(fn)

        def is_closed(self) -> bool:
            return self._closed

        async def screenshot(self, path: str, full_page: bool = False) -> None:
            raise TargetClosedError("Target page, context or browser has been closed")

    class _FakeContext:
        def __init__(self, pages: list[Any]) -> None:
            self.pages = pages
            self._handlers: dict[str, list[Any]] = {}

        def on(self, event: str, fn: Any) -> None:
            self._handlers.setdefault(event, []).append(fn)

    class _FakeDownload:
        suggested_filename = "../../CON.exe"
        url = "http://127.0.0.1/download"

        async def save_as(self, path: str) -> None:
            Path(path).write_bytes(b"safe-content")

    p0 = _FakePage("http://127.0.0.1/initial")
    ctx = _FakeContext(pages=[p0])

    collector = CaptureCollector(session_id="sess_unit_1", storage=isolated_storage)
    collector.attach_context(ctx, expected_origin="http://127.0.0.1")

    # pages[0] attached immediately with pre_existing=True
    events = collector.get_browser_events()
    assert len(events) == 1
    assert events[0].event_type == "page-created"
    assert events[0].details.get("pre_existing") is True
    assert "console" in p0._handlers
    assert "download" in p0._handlers

    # TargetClosedError during screenshot is ignored cleanly (returns None)
    shot = await collector.take_screenshot(page=p0, reason="interval")
    assert shot is None

    # Download filename traversal + Windows reserved stem sanitized
    await collector._handle_download(_FakeDownload())
    dls = collector.get_downloads()
    assert len(dls) == 1
    assert dls[0].saved_filename == "_CON.exe"
    assert (collector.downloads_dir / "_CON.exe").is_file()
    await collector.stop()


@pytest.mark.asyncio
async def test_session_manager_reconcile_fail_closed_503_and_artifact_guards(
    m3_env: dict[str, Any],
    local_test_server,
) -> None:
    client: httpx.AsyncClient = m3_env["client"]
    db: DatabaseManager = m3_env["db"]
    mgr: SessionManager = m3_env["session_manager"]

    # 1. Reconcile stale runs -> running/starting/stopping become 'interrupted'
    for idx, st in enumerate(("starting", "running", "stopping", "stopped")):
        await db.execute(
            """
            INSERT INTO session_runs (id, status, engine, headless, launch_mode, started_at, ended_at)
            VALUES (?, ?, 'patchright', 1, 'direct', ?, ?)
            """,
            (f"stale_{idx}", st, 1000 + idx, 1050 if st == "stopped" else None),
        )

    reconciled = await mgr.reconcile_stale_runs()
    assert reconciled == 3
    rows = await db.fetchall("SELECT id, status, ended_at FROM session_runs ORDER BY id")
    status_map = {r["id"]: (r["status"], r["ended_at"]) for r in rows}
    assert status_map["stale_0"][0] == "interrupted" and status_map["stale_0"][1] is not None
    assert status_map["stale_1"][0] == "interrupted" and status_map["stale_1"][1] is not None
    assert status_map["stale_2"][0] == "interrupted" and status_map["stale_2"][1] is not None
    assert status_map["stale_3"] == ("stopped", 1050)

    # 2. Fail-closed 503 when privado_fleet is unavailable and allow_direct_fallback=False
    fail_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(engine="patchright", headless=True, launch_mode="direct"),
            proxy=ProxyVpnConfig(mode="privado_fleet", allow_direct_fallback=False),
        ).model_dump(),
    )
    assert fail_resp.status_code == 503

    # 3. Artifact route traversal 400 and missing file 404
    bad_kind = await client.get(
        "/api/artifacts/file?session_id=sess_1&kind=secrets&filename=shot.png"
    )
    assert bad_kind.status_code == 400

    bad_sid = await client.get(
        "/api/artifacts/file?session_id=../bad&kind=screenshots&filename=shot.png"
    )
    assert bad_sid.status_code == 400

    bad_file = await client.get(
        "/api/artifacts/file?session_id=sess_1&kind=screenshots&filename=../../etc/passwd"
    )
    assert bad_file.status_code == 400

    missing_file = await client.get(
        "/api/artifacts/file?session_id=sess_1&kind=screenshots&filename=missing.png"
    )
    assert missing_file.status_code == 404


@pytest.mark.asyncio
async def test_camoufox_privado_fleet_probes_missing_egress_ip_and_fails_closed(
    m3_env: dict[str, Any],
    local_test_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: httpx.AsyncClient = m3_env["client"]
    fleet: VpnFleet = m3_env["fleet"]
    mgr: SessionManager = m3_env["session_manager"]

    # Cached healthy worker from get_status(probe=False) has egress_ip=None
    fleet._worker_cache = {
        0: VpnWorkerStatus(
            worker_index=0,
            vpn_container="privado-vpn0",
            proxy_container="privado-proxy0",
            bind_host="127.0.0.1",
            proxy_port=18888,
            container_state="running",
            healthy=True,
            configured_country="France",
            egress_ip=None,
        )
    }

    # 1. Probe failure must fail closed with 503 before spawning Camoufox
    async def probe_fail(idx: int) -> VpnWorkerStatus:
        return VpnWorkerStatus(
            worker_index=idx,
            vpn_container=f"privado-vpn{idx}",
            proxy_container=f"privado-proxy{idx}",
            bind_host="127.0.0.1",
            proxy_port=18888 + idx,
            container_state="running",
            healthy=False,
            egress_ip=None,
            last_error="proxy unreachable",
        )

    monkeypatch.setattr(fleet, "probe_worker", probe_fail)
    fail_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(engine="camoufox", headless=True, launch_mode="direct"),
            proxy=ProxyVpnConfig(mode="privado_fleet", worker_index=0, allow_direct_fallback=False),
        ).model_dump(),
    )
    assert fail_resp.status_code == 503

    # 2. Successful probe resolves exit IP and passes geoip=<resolved_exit_ip> to Camoufox
    captured_geoip: list[Any] = []

    async def probe_ok(idx: int) -> VpnWorkerStatus:
        return VpnWorkerStatus(
            worker_index=idx,
            vpn_container=f"privado-vpn{idx}",
            proxy_container=f"privado-proxy{idx}",
            bind_host="127.0.0.1",
            proxy_port=18888 + idx,
            container_state="running",
            healthy=True,
            configured_country="France",
            egress_ip="8.8.8.8",
            egress_country="US",
            egress_city="Mountain View",
        )

    monkeypatch.setattr(fleet, "probe_worker", probe_ok)

    orig_launch = BrowserCamoufoxAdapter.launch

    async def spy_launch(self, session_id, cfg, profile_dir=None, proxy_url=None, cookies=None, resolved_exit_ip=None):
        captured_geoip.append(self._resolve_geoip_arg(cfg, proxy_url, resolved_exit_ip))
        # Use direct local_test_server without going through non-existent port 18888
        return await orig_launch(
            self,
            session_id=session_id,
            cfg=cfg,
            profile_dir=profile_dir,
            proxy_url=None,
            cookies=cookies,
            resolved_exit_ip=resolved_exit_ip,
        )

    monkeypatch.setattr(BrowserCamoufoxAdapter, "launch", spy_launch)

    ok_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=local_test_server.url("/"),
            browser=BrowserConfig(engine="camoufox", headless=True, launch_mode="direct"),
            proxy=ProxyVpnConfig(mode="privado_fleet", worker_index=0, allow_direct_fallback=False),
        ).model_dump(),
    )
    assert ok_resp.status_code == 201, ok_resp.text
    sid = ok_resp.json()["id"]
    try:
        assert ok_resp.json()["egress_ip"] == "8.8.8.8"
        assert captured_geoip == ["8.8.8.8"]
    finally:
        await mgr.stop_session(sid)


@pytest.mark.asyncio
async def test_rotation_watcher_proxy_error_idempotency_and_recycle_context(
    m3_env: dict[str, Any],
    local_test_server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: httpx.AsyncClient = m3_env["client"]
    db: DatabaseManager = m3_env["db"]
    fleet: VpnFleet = m3_env["fleet"]
    rotation_engine: RotationEngine = m3_env["rotation_engine"]
    mgr: SessionManager = m3_env["session_manager"]

    fleet._worker_cache = {
        0: VpnWorkerStatus(
            worker_index=0,
            vpn_container="privado-vpn0",
            proxy_container="privado-proxy0",
            bind_host="127.0.0.1",
            proxy_port=18888,
            container_state="running",
            healthy=True,
            configured_country="France",
            egress_ip="198.51.100.10",
            egress_country="FR",
        ),
        1: VpnWorkerStatus(
            worker_index=1,
            vpn_container="privado-vpn1",
            proxy_container="privado-proxy1",
            bind_host="127.0.0.1",
            proxy_port=18889,
            container_state="running",
            healthy=True,
            configured_country="Germany",
            egress_ip="198.51.100.20",
            egress_country="DE",
        ),
    }

    # Launch ephemeral Patchright session under privado_fleet with recycle_context=True
    launch_resp = await client.post(
        "/api/sessions/launch",
        json=SessionLaunchRequest(
            target_url=None,
            browser=BrowserConfig(engine="patchright", headless=True, launch_mode="direct", channel="chromium"),
            proxy=ProxyVpnConfig(mode="privado_fleet", worker_index=0, allow_direct_fallback=False),
            rotation=RotationPolicyConfig(
                enabled=True,
                on_error_failover=True,
                error_streak_threshold=2,
                recycle_context=True,
                close_active_tunnels=False,
            ),
        ).model_dump(),
    )
    assert launch_resp.status_code == 201, launch_resp.text
    sid = launch_resp.json()["id"]
    managed = mgr._sessions[sid]

    set_upstream_calls: list[Any] = []
    orig_set_upstream = managed.router.set_upstream

    async def spy_set_upstream(target):
        set_upstream_calls.append(target)
        await orig_set_upstream(target)

    monkeypatch.setattr(managed.router, "set_upstream", spy_set_upstream)

    try:
        old_ctx = managed.handle.context

        # Trigger failover via notify_proxy_error() (streak=2)
        rotation_engine.cooldown_sec = 0.0
        assert await rotation_engine.notify_proxy_error(sid) is None
        rec = await rotation_engine.notify_proxy_error(sid)
        assert rec is not None and rec.success is True
        assert rec.to_worker == 1

        # close_active_tunnels=True enforced automatically when recycle_context=True
        assert len(set_upstream_calls) == 1
        assert set_upstream_calls[0].close_active_tunnels is True

        # Context was replaced and browser.context-recycled event emitted
        assert managed.handle.context is not old_ctx
        ev_resp = (await client.get(f"/api/sessions/{sid}/events")).json()
        recycled_events = [e for e in ev_resp["browser_events"] if e["event_type"] == "context-recycled"]
        assert len(recycled_events) == 1
        assert recycled_events[0]["details"]["mode"] == "context_replaced"

        # SessionSummary & session_runs DB updated via on_rotation_applied
        summary = await mgr.get_session(sid)
        assert summary is not None
        assert summary.rotations_count == 1
        assert summary.vpn_worker_index == 1
        assert summary.egress_ip == "198.51.100.20"

        row = await db.fetchone(
            "SELECT rotations_count, vpn_worker_index, egress_ip FROM session_runs WHERE id = ?",
            (sid,),
        )
        assert row is not None
        assert row["rotations_count"] == 1
        assert row["vpn_worker_index"] == 1
        assert row["egress_ip"] == "198.51.100.20"

        # Re-applying same RotationEventRecord must be idempotent
        await mgr._apply_rotation_record_to_session(managed, rec)
        assert managed.summary.rotations_count == 1
    finally:
        await mgr.stop_session(sid)
