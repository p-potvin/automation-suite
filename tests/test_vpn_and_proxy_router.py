"""Stage 2 Part 3: M2 PrivadoVPN catalog/fleet, ProxyRouter transports, and RotationEngine tests."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import time
from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI

from app.api.vpn_routes import router as vpn_router
from app.db import DatabaseManager
from app.models import (
    RotationPolicyConfig,
    UpstreamTarget,
    VpnUnavailableError,
    VpnWorkerStatus,
)
from app.services import vpn_catalog
from app.services.proxy_router import ProxyRouter
from app.services.rotation_engine import RotationEngine
from app.services.vpn_catalog import (
    ALL_PRIVADO_COUNTRIES,
    VpnCatalogService,
    build_static_catalog,
    clear_catalog_cache,
    discover_first_running_privado_container,
    load_catalog,
)
from app.services.vpn_fleet import ROTATOR_WORKER_INDEX, VpnFleet
from app.storage import StoragePaths


@pytest_asyncio.fixture
async def m2_env(
    tmp_path: Path,
    isolated_db: DatabaseManager,
    isolated_storage: StoragePaths,
) -> AsyncIterator[dict[str, Any]]:
    clear_catalog_cache()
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
        first_port=18888,
    )
    engine = RotationEngine(
        vpn_fleet=fleet,
        default_policy=RotationPolicyConfig(enabled=True, per_session=True),
        on_event=on_event,
        cooldown_sec=5.0,
        watcher_poll_sec=0.2,
    )

    api = FastAPI()
    api.include_router(vpn_router)
    api.state.db = isolated_db
    api.state.vpn_catalog = catalog_svc
    api.state.vpn_fleet = fleet
    api.state.rotation_engine = engine

    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "app": api,
            "client": client,
            "db": isolated_db,
            "storage": isolated_storage,
            "fleet_dir": fleet_dir,
            "catalog_svc": catalog_svc,
            "fleet": fleet,
            "engine": engine,
            "events": events,
        }
    await engine.stop()
    clear_catalog_cache()


# ---------------------------------------------------------------------------
# 1. vpn_catalog: 49-country static catalog, docker exec discovery, fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vpn_catalog_discovery_cache_and_fallback(
    isolated_storage: StoragePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_catalog_cache()
    assert len(ALL_PRIVADO_COUNTRIES) == 49
    static_entries = build_static_catalog()
    assert len(static_entries) == 49
    assert any(e.country == "USA" and "New York" in e.cities for e in static_entries)

    calls: list[list[str]] = []
    sample_servers = {
        "privado": {
            "servers": [
                {"country": "France", "city": "Paris"},
                {"country": "France", "city": "Paris"},
                {"country": "Germany", "city": "Frankfurt"},
                {"country": "Germany", "city": "Berlin"},
            ]
        }
    }

    async def fake_run_ok(args: list[str], timeout_sec: float = 10.0) -> tuple[int, str, str]:
        calls.append(args)
        if args[:2] == ["docker", "ps"]:
            return 0, "privado-vpn5\nprivado-vpn2\n", ""
        if args[:3] == ["docker", "exec", "privado-vpn2"]:
            return 0, json.dumps(sample_servers), ""
        return 1, "", "unexpected"

    monkeypatch.setattr(vpn_catalog, "_run_command", fake_run_ok)

    first_container = await discover_first_running_privado_container()
    assert first_container == "privado-vpn2"

    live = await load_catalog(refresh=True, storage=isolated_storage)
    assert [(e.country, e.cities, e.server_count) for e in live] == [
        ("France", ["Paris"], 2),
        ("Germany", ["Berlin", "Frankfurt"], 2),
    ]
    assert (isolated_storage.tmp_dir / vpn_catalog.CATALOG_CACHE_FILENAME).is_file()

    # Cached read does not re-run docker
    calls.clear()
    cached = await load_catalog(refresh=False, storage=isolated_storage)
    assert len(cached) == 2
    assert calls == []

    # When Docker is stopped, refresh falls back to 49-country static catalog
    clear_catalog_cache()

    async def fake_run_down(args: list[str], timeout_sec: float = 10.0) -> tuple[int, str, str]:
        return 1, "", "Cannot connect to the Docker daemon"

    monkeypatch.setattr(vpn_catalog, "_run_command", fake_run_down)
    fallback = await load_catalog(refresh=True, storage=isolated_storage)
    assert len(fallback) == 49


# ---------------------------------------------------------------------------
# 2. vpn_fleet: stopped states, bind validation, 202 jobs, override, lock, probe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vpn_fleet_stopped_states_and_bind_validation(
    m2_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: httpx.AsyncClient = m2_env["client"]
    fleet: VpnFleet = m2_env["fleet"]

    # Bad bind hosts rejected by VpnFleet & API
    with pytest.raises(ValueError, match="Forbidden bind host"):
        VpnFleet(fleet_dir=m2_env["fleet_dir"], default_bind_host="0.0.0.0")
    assert (await client.post("/api/vpn/start", json={"count": 3, "bind_ip": "0.0.0.0"})).status_code == 400
    assert (await client.put("/api/vpn/rotator-config", json={"bind_ip": "192.168.1.1"})).status_code == 400

    # Docker engine stopped -> graceful engine_stopped
    async def exec_engine_down(args: list[str], cwd=None, timeout_sec: float = 30.0):
        return 1, "", "docker daemon not running"

    monkeypatch.setattr(fleet, "_run_exec", exec_engine_down)
    st_down = (await client.get("/api/vpn/status")).json()
    assert st_down["state"] == "engine_stopped"
    assert st_down["docker_available"] is False
    assert st_down["healthy_count"] == 0

    # Docker running, no privado-* containers -> fleet_stopped
    async def exec_fleet_stopped(args: list[str], cwd=None, timeout_sec: float = 30.0):
        if args[:2] == ["docker", "info"]:
            return 0, "29.9.2", ""
        if args[:2] == ["docker", "ps"]:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(fleet, "_run_exec", exec_fleet_stopped)
    st_idle = (await client.get("/api/vpn/status")).json()
    assert st_idle["state"] == "fleet_stopped"
    assert st_idle["docker_available"] is True


@pytest.mark.asyncio
async def test_vpn_fleet_async_jobs_override_and_rotator_lock(
    m2_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: httpx.AsyncClient = m2_env["client"]
    fleet: VpnFleet = m2_env["fleet"]
    fleet_dir: Path = m2_env["fleet_dir"]

    exec_log: list[list[str]] = []

    async def fake_run_exec(args: list[str], cwd=None, timeout_sec: float = 30.0):
        exec_log.append(args)
        if args[:3] == ["docker", "compose", "up"]:
            await asyncio.sleep(0.05)
        return 0, "ok", ""

    monkeypatch.setattr(fleet, "_run_exec", fake_run_exec)

    overlap_counter = 0
    max_overlap = 0

    async def fake_probe_worker(idx: int) -> VpnWorkerStatus:
        nonlocal overlap_counter, max_overlap
        overlap_counter += 1
        max_overlap = max(max_overlap, overlap_counter)
        await asyncio.sleep(0.02)
        overlap_counter -= 1
        return VpnWorkerStatus(
            worker_index=idx,
            vpn_container=f"privado-vpn{idx}",
            proxy_container=f"privado-proxy{idx}",
            bind_host="127.0.0.1",
            proxy_port=18888 + idx,
            container_state="running",
            healthy=True,
            egress_ip=f"198.51.100.{10 + idx}",
            egress_country="Germany",
            egress_city="Frankfurt",
            latency_ms=12.5,
            is_rotator=(idx == ROTATOR_WORKER_INDEX),
        )

    monkeypatch.setattr(fleet, "probe_worker", fake_probe_worker)

    # Start / Stop / Repair return 202 Accepted and complete cleanly
    for path, body in (
        ("/api/vpn/start", {"count": 2, "bind_ip": "127.0.0.1"}),
        ("/api/vpn/stop", None),
        ("/api/vpn/repair", None),
    ):
        resp = await client.post(path, json=body) if body else await client.post(path)
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]
        task = fleet._job_tasks[job_id]
        await asyncio.wait_for(task, timeout=3.0)
        job_status = (await client.get(f"/api/vpn/jobs/{job_id}")).json()
        assert job_status["status"] == "completed"

    overlap_counter = 0
    max_overlap = 0

    rec1 = await fleet.rotate_rotator(country="Germany", city="Frankfurt", trigger="manual")
    assert rec1.success is True
    assert rec1.to_ip == "198.51.100.20"
    override_path = fleet_dir / "docker-compose.override.yml"
    assert override_path.is_file()
    override_doc = yaml.safe_load(override_path.read_text(encoding="utf-8"))
    assert override_doc["services"]["vpn10"]["environment"]["SERVER_CITIES"] == "Frankfurt"
    assert override_doc["services"]["vpn10"]["environment"]["SERVER_COUNTRIES"] == "Germany"

    # Concurrent rotate_rotator calls must be serialized by _rotator_lock
    r_a, r_b = await asyncio.gather(
        fleet.rotate_rotator(country="France", city=None, trigger="manual"),
        fleet.rotate_rotator(country="Spain", city=None, trigger="manual"),
    )
    assert r_a.success and r_b.success
    assert max_overlap == 1
    assert not override_path.exists()


@pytest.mark.asyncio
async def test_vpn_fleet_probe_worker_rtt_and_egress_ip(
    m2_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet: VpnFleet = m2_env["fleet"]

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.proxy = kwargs.get("proxy")

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get(self, url: str) -> _FakeResp:
            if "api.ipify.org" in url:
                return _FakeResp(200, {"ip": "203.0.113.77"})
            if "ipinfo.io" in url:
                return _FakeResp(200, {"country": "FR", "city": "Paris"})
            return _FakeResp(404, {})

    monkeypatch.setattr("app.services.vpn_fleet.httpx.AsyncClient", _FakeAsyncClient)

    worker = await fleet.probe_worker(0)
    assert worker.healthy is True
    assert worker.egress_ip == "203.0.113.77"
    assert worker.egress_country == "FR"
    assert worker.egress_city == "Paris"
    assert worker.latency_ms is not None and worker.latency_ms >= 0.0


# ---------------------------------------------------------------------------
# 3. ProxyRouter: Direct, HTTP forward + Basic auth, HTTP CONNECT, SOCKS5, rotation
# ---------------------------------------------------------------------------


async def _start_echo_server() -> tuple[asyncio.AbstractServer, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(b"ECHO:" + data)
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = int(srv.sockets[0].getsockname()[1])
    return srv, port


async def _start_fake_http_proxy(
    expected_user: str,
    expected_pass: str,
    tag: str = "P1",
) -> tuple[asyncio.AbstractServer, int, list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    expected_auth = "Basic " + base64.b64encode(f"{expected_user}:{expected_pass}".encode()).decode("ascii")

    async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(4096)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            idx = buf.find(b"\r\n\r\n")
            head = bytes(buf[:idx]).decode("latin-1")
            rest = bytes(buf[idx + 4 :])
            lines = head.splitlines()
            first = lines[0]
            hdrs = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()

            records.append({"tag": tag, "first": first, "auth": hdrs.get("proxy-authorization")})
            if hdrs.get("proxy-authorization") != expected_auth:
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return

            method, target, _ = first.split(" ", 2)
            if method == "CONNECT":
                h, p_str = target.rsplit(":", 1)
                up_r, up_w = await asyncio.open_connection(h, int(p_str))
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                if rest:
                    up_w.write(rest)
                    await up_w.drain()
                await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
            else:
                import urllib.parse

                parsed = urllib.parse.urlsplit(target)
                up_r, up_w = await asyncio.open_connection(parsed.hostname, parsed.port or 80)
                path = parsed.path or "/"
                if parsed.query:
                    path += f"?{parsed.query}"
                req = f"{method} {path} HTTP/1.1\r\nHost: {parsed.netloc}\r\nConnection: close\r\n\r\n".encode()
                up_w.write(req + rest)
                await up_w.drain()
                resp = await up_r.read()
                writer.write(resp)
                await writer.drain()
                up_w.close()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = int(srv.sockets[0].getsockname()[1])
    return srv, port, records


async def _start_fake_socks5_proxy(
    expected_user: str,
    expected_pass: str,
) -> tuple[asyncio.AbstractServer, int, list[tuple[str, int]]]:
    connects: list[tuple[str, int]] = []

    async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(4096)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            ver_n = await reader.readexactly(2)
            assert ver_n[0] == 5
            methods = await reader.readexactly(ver_n[1])
            assert 0x02 in methods
            writer.write(b"\x05\x02")
            await writer.drain()

            # RFC 1929 user/pass auth
            auth_ver = await reader.readexactly(1)
            assert auth_ver[0] == 1
            ulen = (await reader.readexactly(1))[0]
            user = (await reader.readexactly(ulen)).decode()
            plen = (await reader.readexactly(1))[0]
            pw = (await reader.readexactly(plen)).decode()
            if user != expected_user or pw != expected_pass:
                writer.write(b"\x01\x01")
                await writer.drain()
                return
            writer.write(b"\x01\x00")
            await writer.drain()

            # CONNECT request
            hdr = await reader.readexactly(4)
            assert hdr[0] == 5 and hdr[1] == 1
            atyp = hdr[3]
            if atyp == 1:
                host = ".".join(str(b) for b in await reader.readexactly(4))
            elif atyp == 3:
                ln = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(ln)).decode()
            else:
                raise ValueError("Unsupported atyp in test")
            port = struct.unpack("!H", await reader.readexactly(2))[0]
            connects.append((host, port))

            up_r, up_w = await asyncio.open_connection(host, port)
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = int(srv.sockets[0].getsockname()[1])
    return srv, port, connects


@pytest.mark.asyncio
async def test_proxy_router_transports_counters_and_mid_session_rotation(local_test_server) -> None:
    with pytest.raises(ValueError):
        ProxyRouter(bind_host="0.0.0.0")
    with pytest.raises(ValueError):
        ProxyRouter(bind_host="100.71.101.21")

    echo_srv, echo_port = await _start_echo_server()
    http_p1, http_p1_port, p1_recs = await _start_fake_http_proxy("u1", "pw1", tag="P1")
    http_p2, http_p2_port, p2_recs = await _start_fake_http_proxy("u2", "pw2", tag="P2")
    socks_srv, socks_port, socks_connects = await _start_fake_socks5_proxy("suser", "spass")

    router = ProxyRouter(upstream=UpstreamTarget(kind="direct", label="direct"))
    router_port = await router.start()
    assert router.bind_host == "127.0.0.1"
    assert router.local_url == f"http://127.0.0.1:{router_port}"

    try:
        # 1. Direct HTTP GET to local_test_server
        async with httpx.AsyncClient(proxy=router.local_url, timeout=5.0) as client:
            r = await client.get(local_test_server.url("/headers"))
            assert r.status_code == 200
            assert r.json()["path"] == "/headers"
        c1 = router.get_counters()
        assert c1.connect_count >= 1
        assert c1.bytes_tx > 0 and c1.bytes_rx > 0

        # 2. HTTP forward with Basic auth + HTTP CONNECT via upstream P1
        await router.set_upstream(
            UpstreamTarget(
                kind="http",
                host="127.0.0.1",
                port=http_p1_port,
                username="u1",
                password="pw1",
                label="p1",
            )
        )
        async with httpx.AsyncClient(proxy=router.local_url, timeout=5.0) as client:
            r2 = await client.get(local_test_server.url("/headers"))
            assert r2.status_code == 200
        assert any(rec["first"].startswith("GET ") for rec in p1_recs)

        # Open a long-lived CONNECT tunnel through P1, send echo, then force close_active_tunnels=True on rotation to P2
        t_reader, t_writer = await asyncio.open_connection("127.0.0.1", router_port)
        t_writer.write(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
        await t_writer.drain()
        conn_resp = await t_reader.readuntil(b"\r\n\r\n")
        assert b"200 Connection Established" in conn_resp

        t_writer.write(b"ping-p1")
        await t_writer.drain()
        assert await t_reader.readexactly(12) == b"ECHO:ping-p1"
        assert any(rec["first"].startswith("CONNECT ") for rec in p1_recs)

        # Rotate mid-session with close_active_tunnels=True
        await router.set_upstream(
            UpstreamTarget(
                kind="http",
                host="127.0.0.1",
                port=http_p2_port,
                username="u2",
                password="pw2",
                label="p2",
                close_active_tunnels=True,
            )
        )
        # Old tunnel should be closed
        eof = await asyncio.wait_for(t_reader.read(64), timeout=2.0)
        assert eof == b""
        t_writer.close()

        # New HTTP request goes to P2
        async with httpx.AsyncClient(proxy=router.local_url, timeout=5.0) as client:
            r3 = await client.get(local_test_server.url("/headers"))
            assert r3.status_code == 200
        assert len(p2_recs) >= 1

        # 3. SOCKS5 RFC 1928/1929 CONNECT + HTTP
        await router.set_upstream(
            UpstreamTarget(
                kind="socks5",
                host="127.0.0.1",
                port=socks_port,
                username="suser",
                password="spass",
                label="tor-socks5",
            )
        )
        s_reader, s_writer = await asyncio.open_connection("127.0.0.1", router_port)
        s_writer.write(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
        await s_writer.drain()
        s_conn_resp = await s_reader.readuntil(b"\r\n\r\n")
        assert b"200 Connection Established" in s_conn_resp
        s_writer.write(b"socks5-ok")
        await s_writer.drain()
        assert await s_reader.readexactly(14) == b"ECHO:socks5-ok"
        s_writer.close()
        assert ("127.0.0.1", echo_port) in socks_connects

        final_counters = router.get_counters()
        assert final_counters.bytes_tx > c1.bytes_tx
        assert final_counters.bytes_rx > c1.bytes_rx
        assert final_counters.connect_errors == 0
    finally:
        await router.stop()
        echo_srv.close()
        http_p1.close()
        http_p2.close()
        socks_srv.close()
        await asyncio.gather(
            echo_srv.wait_closed(),
            http_p1.wait_closed(),
            http_p2.wait_closed(),
            socks_srv.wait_closed(),
            return_exceptions=True,
        )


# ---------------------------------------------------------------------------
# 4. RotationEngine: 6 criteria, cooldown, fail-closed, rotation_events DB log
# ---------------------------------------------------------------------------


def _make_healthy_workers() -> dict[int, VpnWorkerStatus]:
    return {
        idx: VpnWorkerStatus(
            worker_index=idx,
            vpn_container=f"privado-vpn{idx}",
            proxy_container=f"privado-proxy{idx}",
            bind_host="127.0.0.1",
            proxy_port=18888 + idx,
            container_state="running",
            healthy=True,
            configured_country="France" if idx == 0 else ("Germany" if idx == 1 else "Netherlands"),
            egress_ip=f"198.51.100.{idx + 1}",
            egress_country="France" if idx == 0 else ("Germany" if idx == 1 else "Netherlands"),
            latency_ms=10.0 + idx,
        )
        for idx in (0, 1, 2)
    }


@pytest.mark.asyncio
async def test_rotation_engine_fail_closed_and_all_six_triggers(
    m2_env: dict[str, Any],
    local_test_server,
) -> None:
    fleet: VpnFleet = m2_env["fleet"]
    engine: RotationEngine = m2_env["engine"]
    client: httpx.AsyncClient = m2_env["client"]

    # Fail-closed when no healthy workers exist
    fleet._worker_cache = {
        0: VpnWorkerStatus(
            worker_index=0,
            vpn_container="privado-vpn0",
            proxy_container="privado-proxy0",
            bind_host="127.0.0.1",
            proxy_port=18888,
            container_state="engine_stopped",
            healthy=False,
        )
    }
    with pytest.raises(VpnUnavailableError):
        engine.select_worker_for_new_session(RotationPolicyConfig(), allow_direct_fallback=False)

    # Populate 3 healthy workers
    fleet._worker_cache = _make_healthy_workers()

    # 1. per_session trigger (round_robin selects distinct workers across sessions)
    w_s1 = engine.select_worker_for_new_session(RotationPolicyConfig(per_session=True, strategy="round_robin"))
    w_s2 = engine.select_worker_for_new_session(RotationPolicyConfig(per_session=True, strategy="round_robin"))
    assert w_s1.worker_index != w_s2.worker_index

    router = ProxyRouter(upstream=engine.build_upstream_target(w_s1))
    await router.start()
    try:
        # 2. request_count trigger (every 3 requests)
        engine.cooldown_sec = 0.0
        pol_req = RotationPolicyConfig(
            enabled=True,
            request_count_threshold=3,
            on_error_failover=False,
            strategy="round_robin",
        )
        engine.register_session("sess-req", pol_req, router, w_s1.worker_index)
        assert await engine.notify_http_event("sess-req", 200, False, False) is None
        assert await engine.notify_http_event("sess-req", 200, False, False) is None
        ev_req = await engine.notify_http_event("sess-req", 200, False, False)
        assert ev_req is not None
        assert ev_req.trigger == "request_count"
        assert ev_req.to_worker != w_s1.worker_index

        # 3. on_error_failover (403/429 streak >= 2) + cooldown suppression
        engine.cooldown_sec = 60.0
        pol_err = RotationPolicyConfig(
            enabled=True,
            on_error_failover=True,
            error_status_codes=[403, 429],
            error_streak_threshold=2,
            request_count_threshold=0,
        )
        engine.register_session("sess-err", pol_err, router, 0)
        assert await engine.notify_http_event("sess-err", 403, False, False) is None
        ev_err = await engine.notify_http_event("sess-err", 429, False, False)
        assert ev_err is not None
        assert ev_err.trigger == "on_error_failover"
        assert ev_err.from_worker == 0 and ev_err.to_worker in {1, 2}

        # Within cooldown_sec, automatic error failover is suppressed
        assert await engine.notify_http_event("sess-err", 403, False, False) is None
        assert await engine.notify_http_event("sess-err", 403, False, False) is None

        # 4. manual trigger bypasses cooldown (force=True)
        ev_manual = await engine.trigger_manual_rotation("sess-err")
        assert ev_manual.trigger == "manual"
        assert ev_manual.success is True

        # 5. timed_interval trigger
        engine.cooldown_sec = 0.0
        pol_time = RotationPolicyConfig(enabled=True, timed_interval_sec=1, on_error_failover=False)
        engine.register_session("sess-time", pol_time, router, 0)
        engine._sessions["sess-time"].last_interval_at = time.monotonic() - 5.0
        ev_time = await engine.check_session_timers_and_bandwidth("sess-time")
        assert ev_time is not None
        assert ev_time.trigger == "timed_interval"

        # 6. bandwidth_threshold trigger (actual socket byte traffic through ProxyRouter)
        await router.set_upstream(UpstreamTarget(kind="direct", label="direct"))
        pol_bw = RotationPolicyConfig(
            enabled=True,
            bandwidth_threshold_mb=0.0002,  # ~209 bytes
            on_error_failover=False,
        )
        engine.register_session("sess-bw", pol_bw, router, 0)
        async with httpx.AsyncClient(proxy=router.local_url, timeout=5.0) as http_cli:
            await http_cli.get(local_test_server.url("/headers"))
        ev_bw = await engine.check_session_timers_and_bandwidth("sess-bw")
        assert ev_bw is not None
        assert ev_bw.trigger == "bandwidth_threshold"

        # Verify all rotation_events persisted to DB and retrievable via /api/vpn/rotations
        history = (await client.get("/api/vpn/rotations?limit=50")).json()
        recorded_triggers = {item["trigger"] for item in history}
        assert {"request_count", "on_error_failover", "manual", "timed_interval", "bandwidth_threshold"} <= recorded_triggers
    finally:
        await router.stop()
