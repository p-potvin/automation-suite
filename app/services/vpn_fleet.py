"""PrivadoVPN Docker fleet discovery, lifecycle jobs, health probing, and vpn10 rotator."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

import httpx
import yaml

from app.config import DEFAULT_PRIVADO_FLEET_DIR, validate_bind_host
from app.db import DatabaseManager
from app.models import (
    EventCallback,
    RotationEventRecord,
    VpnCountryCatalogEntry,
    VpnFleetState,
    VpnFleetStatus,
    VpnJobAccepted,
    VpnJobStatus,
    VpnWorkerStatus,
    WsEnvelope,
)
from app.services.vpn_catalog import ALL_PRIVADO_COUNTRIES, VpnCatalogService
from app.storage import StoragePaths, init_storage

log = logging.getLogger(__name__)

DEFAULT_FIRST_PORT = 18888
DEFAULT_FLEET_COUNT = 11
DEFAULT_BIND_HOST = "100.71.101.21"
ROTATOR_WORKER_INDEX = 10
MAX_TRACKED_JOBS = 50
IPINFO_CACHE_TTL_SEC = 3600
IPINFO_CACHE_MAX = 256

NON_SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {
        "BIND_IP",
        "PRIVADO_ROTATOR_MODE",
        "PRIVADO_ROTATOR_COUNTRIES",
        "PRIVADO_ROTATOR_STRATEGY",
        "PRIVADO_FLEET_COUNT",
        "FIRST_PORT",
    }
)

STATIC_DEFAULT_COUNTRIES: tuple[str, ...] = (
    "France",
    "Netherlands",
    "Germany",
    "United Kingdom",
    "Belgium",
    "Switzerland",
    "Spain",
    "Italy",
    "Sweden",
    "Poland",
)


class VpnFleet:
    """Manages local PrivadoVPN Docker containers, probes, lifecycle jobs, and vpn10 rotation."""

    def __init__(
        self,
        fleet_dir: Optional[Path] = None,
        db: Optional[DatabaseManager] = None,
        storage: Optional[StoragePaths] = None,
        catalog_service: Optional[VpnCatalogService] = None,
        on_event: Optional[EventCallback] = None,
        default_bind_host: str = DEFAULT_BIND_HOST,
        first_port: int = DEFAULT_FIRST_PORT,
    ) -> None:
        self.fleet_dir = Path(fleet_dir) if fleet_dir is not None else Path(DEFAULT_PRIVADO_FLEET_DIR)
        self.db = db
        self.storage = storage or init_storage()
        self.catalog_service = catalog_service or VpnCatalogService(storage=self.storage)
        self.on_event = on_event
        self.default_bind_host = validate_bind_host(default_bind_host)
        self.first_port = int(first_port)

        self._rotator_lock = asyncio.Lock()
        self._jobs: OrderedDict[str, VpnJobStatus] = OrderedDict()
        self._job_tasks: dict[str, asyncio.Task[Any]] = {}
        self._worker_cache: dict[int, VpnWorkerStatus] = {}
        self._ipinfo_cache: OrderedDict[str, tuple[float, Optional[str], Optional[str]]] = OrderedDict()

    def set_event_callback(self, on_event: Optional[EventCallback]) -> None:
        self.on_event = on_event

    async def _emit_event(self, event_type: str, data: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic="vpn",
                    type=event_type,
                    ts=int(time.time()),
                    data=data,
                )
            )
        except Exception:
            log.debug("VpnFleet on_event callback failed", exc_info=True)

    async def _run_exec(
        self,
        args: list[str],
        cwd: Optional[Path] = None,
        timeout_sec: float = 30.0,
    ) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd) if cwd is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            return -1, "", str(exc)

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, "", f"Command timed out after {timeout_sec:.0f}s"

        return (
            int(proc.returncode or 0),
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    def _read_non_secret_env(self) -> dict[str, str]:
        env_path = self.fleet_dir / ".env"
        result: dict[str, str] = {}
        if not env_path.exists():
            return result
        try:
            for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key in NON_SECRET_ENV_KEYS:
                    cleaned = val.strip().strip('"').strip("'")
                    result[key] = cleaned
        except Exception as exc:
            log.debug("Failed reading non-secret keys from %s: %s", env_path, exc)
        return result

    def _write_non_secret_env(self, updates: dict[str, Optional[str]]) -> dict[str, str]:
        env_path = self.fleet_dir / ".env"
        self.fleet_dir.mkdir(parents=True, exist_ok=True)
        existing_lines: list[str] = []
        if env_path.exists():
            existing_lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()

        clean_updates: dict[str, Optional[str]] = {}
        for k, v in updates.items():
            if k not in NON_SECRET_ENV_KEYS:
                continue
            if k == "BIND_IP" and v is not None:
                v = validate_bind_host(v)
            clean_updates[k] = v

        seen: set[str] = set()
        new_lines: list[str] = []
        for raw_line in existing_lines:
            stripped = raw_line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key, _ = stripped.split("=", 1)
                key = key.strip()
                if key in clean_updates:
                    seen.add(key)
                    val = clean_updates[key]
                    if val is not None:
                        new_lines.append(f"{key}={val}")
                    continue
            new_lines.append(raw_line)

        for key, val in clean_updates.items():
            if key not in seen and val is not None:
                new_lines.append(f"{key}={val}")

        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        return self._read_non_secret_env()

    def _read_rotator_state(self) -> dict[str, Any]:
        state_path = self.fleet_dir / ".rotator-state.json"
        if not state_path.exists():
            return {}
        try:
            data = json.loads(state_path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            log.debug("Failed reading .rotator-state.json: %s", exc)
            return {}

    def _write_rotator_state(self, payload: dict[str, Any]) -> None:
        state_path = self.fleet_dir / ".rotator-state.json"
        self.fleet_dir.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _parse_compose_workers(self) -> dict[int, dict[str, Any]]:
        """Parse docker-compose.yml and docker-compose.override.yml for worker specs."""
        specs: dict[int, dict[str, Any]] = {}
        compose_path = self.fleet_dir / "docker-compose.yml"
        override_path = self.fleet_dir / "docker-compose.override.yml"

        def _merge_file(path: Path) -> None:
            if not path.exists():
                return
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception as exc:
                log.debug("Failed parsing %s: %s", path, exc)
                return
            if not isinstance(doc, dict):
                return
            services = doc.get("services")
            if not isinstance(services, dict):
                return
            for svc_name, svc in services.items():
                match = re.fullmatch(r"vpn(\d+)", str(svc_name))
                if not match or not isinstance(svc, dict):
                    continue
                idx = int(match.group(1))
                entry = specs.setdefault(
                    idx,
                    {
                        "worker_index": idx,
                        "vpn_container": f"privado-vpn{idx}",
                        "proxy_container": f"privado-proxy{idx}",
                        "bind_host": self.default_bind_host,
                        "proxy_port": self.first_port + idx,
                        "configured_country": None,
                        "configured_city": None,
                    },
                )
                if svc.get("container_name"):
                    entry["vpn_container"] = str(svc["container_name"])
                env_sec = svc.get("environment")
                if isinstance(env_sec, dict):
                    if env_sec.get("SERVER_COUNTRIES"):
                        entry["configured_country"] = str(env_sec["SERVER_COUNTRIES"])
                    if env_sec.get("SERVER_CITIES"):
                        entry["configured_city"] = str(env_sec["SERVER_CITIES"])
                ports = svc.get("ports")
                if isinstance(ports, list) and ports:
                    port_spec = str(ports[0]).strip().strip('"').strip("'")
                    parts = port_spec.split(":")
                    if len(parts) == 3:
                        try:
                            entry["bind_host"] = validate_bind_host(parts[0])
                        except ValueError:
                            entry["bind_host"] = self.default_bind_host
                        if parts[1].isdigit():
                            entry["proxy_port"] = int(parts[1])

        _merge_file(compose_path)
        _merge_file(override_path)
        return specs

    def _build_default_worker_specs(self) -> dict[int, dict[str, Any]]:
        env_map = self._read_non_secret_env()
        raw_count = env_map.get("PRIVADO_FLEET_COUNT", str(DEFAULT_FLEET_COUNT))
        count = int(raw_count) if raw_count.isdigit() else DEFAULT_FLEET_COUNT
        count = max(1, min(64, count))
        bind_ip = env_map.get("BIND_IP", self.default_bind_host)
        try:
            bind_ip = validate_bind_host(bind_ip)
        except ValueError:
            bind_ip = self.default_bind_host
        first_port_raw = env_map.get("FIRST_PORT", str(self.first_port))
        base_port = int(first_port_raw) if first_port_raw.isdigit() else self.first_port

        specs = self._parse_compose_workers()
        if specs:
            return specs

        generated: dict[int, dict[str, Any]] = {}
        for idx in range(count):
            country = None if idx == ROTATOR_WORKER_INDEX else STATIC_DEFAULT_COUNTRIES[idx % len(STATIC_DEFAULT_COUNTRIES)]
            generated[idx] = {
                "worker_index": idx,
                "vpn_container": f"privado-vpn{idx}",
                "proxy_container": f"privado-proxy{idx}",
                "bind_host": bind_ip,
                "proxy_port": base_port + idx,
                "configured_country": country,
                "configured_city": None,
            }
        return generated

    async def _check_docker_available(self) -> bool:
        rc, _, _ = await self._run_exec(["docker", "info", "--format", "{{.ServerVersion}}"], timeout_sec=6.0)
        return rc == 0

    async def _list_privado_containers(self) -> dict[str, dict[str, str]]:
        rc, out, _ = await self._run_exec(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                "name=privado-",
                "--format",
                "{{.Names}}|{{.State}}|{{.Status}}|{{.Ports}}",
            ],
            timeout_sec=8.0,
        )
        containers: dict[str, dict[str, str]] = {}
        if rc != 0 or not out:
            return containers
        for line in out.splitlines():
            parts = line.split("|", 3)
            if len(parts) < 3:
                continue
            name = parts[0].strip()
            containers[name] = {
                "name": name,
                "state": parts[1].strip().lower(),
                "status": parts[2].strip(),
                "ports": parts[3].strip() if len(parts) > 3 else "",
            }
        return containers

    def _derive_container_state_and_health(
        self,
        vpn_info: Optional[dict[str, str]],
        proxy_info: Optional[dict[str, str]],
    ) -> tuple[str, bool]:
        if vpn_info is None and proxy_info is None:
            return "missing", False
        vpn_state = (vpn_info or {}).get("state", "missing")
        proxy_state = (proxy_info or {}).get("state", "missing")
        vpn_status = (vpn_info or {}).get("status", "").lower()

        if vpn_state != "running":
            return vpn_state, False
        if "(unhealthy)" in vpn_status:
            return "unhealthy", False
        if "(health: starting)" in vpn_status:
            return "starting", False
        if proxy_info is not None and proxy_state != "running":
            return f"proxy_{proxy_state}", False
        return "running", True

    def get_active_job(self) -> Optional[VpnJobStatus]:
        for job in reversed(list(self._jobs.values())):
            if job.status in {"queued", "running"}:
                return job.model_copy(deep=True)
        return None

    def get_job(self, job_id: str) -> Optional[VpnJobStatus]:
        job = self._jobs.get(job_id)
        return job.model_copy(deep=True) if job is not None else None

    def _record_job(self, job: VpnJobStatus) -> None:
        self._jobs[job.job_id] = job
        self._jobs.move_to_end(job.job_id)
        while len(self._jobs) > MAX_TRACKED_JOBS:
            old_id, _ = self._jobs.popitem(last=False)
            self._job_tasks.pop(old_id, None)

    def get_cached_workers(self) -> list[VpnWorkerStatus]:
        if self._worker_cache:
            return [self._worker_cache[k].model_copy(deep=True) for k in sorted(self._worker_cache)]
        specs = self._build_default_worker_specs()
        return [
            VpnWorkerStatus(
                worker_index=idx,
                vpn_container=spec["vpn_container"],
                proxy_container=spec["proxy_container"],
                bind_host=spec["bind_host"],
                proxy_port=spec["proxy_port"],
                container_state="unknown",
                healthy=False,
                configured_country=spec.get("configured_country"),
                configured_city=spec.get("configured_city"),
                is_rotator=(idx == ROTATOR_WORKER_INDEX),
            )
            for idx, spec in sorted(specs.items())
        ]

    async def get_status(self, probe: bool = False) -> VpnFleetStatus:
        """Inspect Docker engine, PrivadoVPN containers, compose config, and optionally probe exits."""
        specs = self._build_default_worker_specs()
        rotator_state = self._read_rotator_state()
        rotator_env = self._read_non_secret_env()
        merged_rotator_state = {
            **rotator_state,
            "config": {
                "bind_ip": rotator_env.get("BIND_IP", self.default_bind_host),
                "mode": rotator_env.get("PRIVADO_ROTATOR_MODE", rotator_state.get("mode", "all")),
                "countries": rotator_env.get("PRIVADO_ROTATOR_COUNTRIES", ""),
                "strategy": rotator_env.get("PRIVADO_ROTATOR_STRATEGY", rotator_state.get("strategy", "sequential")),
                "fleet_count": int(rotator_env["PRIVADO_FLEET_COUNT"])
                if rotator_env.get("PRIVADO_FLEET_COUNT", "").isdigit()
                else len(specs),
            },
        }

        docker_ok = await self._check_docker_available()
        if not docker_ok:
            workers: list[VpnWorkerStatus] = []
            for idx, spec in sorted(specs.items()):
                worker = VpnWorkerStatus(
                    worker_index=idx,
                    vpn_container=spec["vpn_container"],
                    proxy_container=spec["proxy_container"],
                    bind_host=spec["bind_host"],
                    proxy_port=spec["proxy_port"],
                    container_state="engine_stopped",
                    healthy=False,
                    configured_country=spec.get("configured_country"),
                    configured_city=spec.get("configured_city"),
                    is_rotator=(idx == ROTATOR_WORKER_INDEX),
                )
                self._worker_cache[idx] = worker
                workers.append(worker)
            return VpnFleetStatus(
                state="engine_stopped",
                docker_available=False,
                fleet_dir=str(self.fleet_dir),
                healthy_count=0,
                total_count=len(workers),
                workers=workers,
                rotator_state=merged_rotator_state,
                active_job=self.get_active_job(),
                message="Docker engine is not reachable.",
            )

        containers = await self._list_privado_containers()
        workers = []
        running_containers = 0
        for idx, spec in sorted(specs.items()):
            vpn_info = containers.get(spec["vpn_container"])
            proxy_info = containers.get(spec["proxy_container"])
            c_state, c_healthy = self._derive_container_state_and_health(vpn_info, proxy_info)
            if c_state == "running":
                running_containers += 1

            cached = self._worker_cache.get(idx)
            worker = VpnWorkerStatus(
                worker_index=idx,
                vpn_container=spec["vpn_container"],
                proxy_container=spec["proxy_container"],
                bind_host=spec["bind_host"],
                proxy_port=spec["proxy_port"],
                container_state=c_state,
                healthy=c_healthy if not probe else False,
                configured_country=spec.get("configured_country")
                or (rotator_state.get("country") if idx == ROTATOR_WORKER_INDEX else None),
                configured_city=spec.get("configured_city"),
                egress_ip=cached.egress_ip if cached and c_state == "running" else None,
                egress_country=cached.egress_country if cached and c_state == "running" else None,
                egress_city=cached.egress_city if cached and c_state == "running" else None,
                latency_ms=cached.latency_ms if cached and c_state == "running" else None,
                last_checked_at=cached.last_checked_at if cached else None,
                last_error=cached.last_error if cached and not c_healthy else None,
                is_rotator=(idx == ROTATOR_WORKER_INDEX),
            )
            self._worker_cache[idx] = worker
            workers.append(worker)

        if probe and running_containers > 0:
            probed = await self.probe_all_workers()
            workers = probed

        healthy_count = sum(1 for w in workers if w.healthy)
        total_count = len(workers)
        state: VpnFleetState
        if not containers or running_containers == 0:
            state = "fleet_stopped"
        elif healthy_count == total_count and total_count > 0:
            state = "running"
        else:
            state = "partial"

        return VpnFleetStatus(
            state=state,
            docker_available=True,
            fleet_dir=str(self.fleet_dir),
            healthy_count=healthy_count,
            total_count=total_count,
            workers=workers,
            rotator_state=merged_rotator_state,
            active_job=self.get_active_job(),
            message=None if state == "running" else f"{healthy_count}/{total_count} workers healthy",
        )

    async def _lookup_ip_geo(self, ip: str) -> tuple[Optional[str], Optional[str]]:
        now = time.time()
        cached = self._ipinfo_cache.get(ip)
        if cached and (now - cached[0]) < IPINFO_CACHE_TTL_SEC:
            self._ipinfo_cache.move_to_end(ip)
            return cached[1], cached[2]

        country: Optional[str] = None
        city: Optional[str] = None
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(f"https://ipinfo.io/{ip}/json")
                if resp.status_code == 200:
                    payload = resp.json()
                    country = str(payload.get("country") or "").strip() or None
                    city = str(payload.get("city") or "").strip() or None
        except Exception:
            pass

        self._ipinfo_cache[ip] = (now, country, city)
        self._ipinfo_cache.move_to_end(ip)
        while len(self._ipinfo_cache) > IPINFO_CACHE_MAX:
            self._ipinfo_cache.popitem(last=False)
        return country, city

    async def probe_worker(self, worker_index: int) -> VpnWorkerStatus:
        """Probe a single worker proxy via https://api.ipify.org?format=json (10s timeout)."""
        specs = self._build_default_worker_specs()
        spec = specs.get(worker_index)
        if spec is None:
            raise KeyError(f"Unknown PrivadoVPN worker index: {worker_index}")

        bind_host = validate_bind_host(spec["bind_host"])
        port = int(spec["proxy_port"])
        proxy_url = f"http://{bind_host}:{port}"
        now = int(time.time())

        existing = self._worker_cache.get(worker_index)
        container_state = existing.container_state if existing else "unknown"
        configured_country = spec.get("configured_country")
        configured_city = spec.get("configured_city")

        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=10.0) as client:
                resp = await client.get("https://api.ipify.org?format=json")
                resp.raise_for_status()
                payload = resp.json()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            egress_ip = str(payload.get("ip") or "").strip() or None
            if not egress_ip:
                raise ValueError("ipify returned empty ip")

            geo_country, geo_city = await self._lookup_ip_geo(egress_ip)
            status = VpnWorkerStatus(
                worker_index=worker_index,
                vpn_container=spec["vpn_container"],
                proxy_container=spec["proxy_container"],
                bind_host=bind_host,
                proxy_port=port,
                container_state="running" if container_state in {"unknown", "missing"} else container_state,
                healthy=True,
                configured_country=configured_country,
                configured_city=configured_city,
                egress_ip=egress_ip,
                egress_country=geo_country or configured_country,
                egress_city=geo_city or configured_city,
                latency_ms=latency_ms,
                last_checked_at=now,
                last_error=None,
                is_rotator=(worker_index == ROTATOR_WORKER_INDEX),
            )
        except Exception as exc:
            status = VpnWorkerStatus(
                worker_index=worker_index,
                vpn_container=spec["vpn_container"],
                proxy_container=spec["proxy_container"],
                bind_host=bind_host,
                proxy_port=port,
                container_state=container_state,
                healthy=False,
                configured_country=configured_country,
                configured_city=configured_city,
                egress_ip=None,
                egress_country=None,
                egress_city=None,
                latency_ms=None,
                last_checked_at=now,
                last_error=str(exc),
                is_rotator=(worker_index == ROTATOR_WORKER_INDEX),
            )

        self._worker_cache[worker_index] = status
        return status

    async def probe_all_workers(self) -> list[VpnWorkerStatus]:
        specs = self._build_default_worker_specs()
        results = await asyncio.gather(
            *(self.probe_worker(idx) for idx in sorted(specs)),
            return_exceptions=False,
        )
        return list(results)

    async def get_catalog(self, refresh: bool = False) -> list[VpnCountryCatalogEntry]:
        return await self.catalog_service.get_catalog(refresh=refresh)

    def _spawn_job(
        self,
        action: str,
        coro_fn: Any,
    ) -> VpnJobAccepted:
        job_id = uuid.uuid4().hex[:12]
        now = int(time.time())
        job = VpnJobStatus(
            job_id=job_id,
            action=action,
            status="queued",
            started_at=now,
            progress=f"Queued {action}",
        )
        self._record_job(job)

        async def _runner() -> None:
            job.status = "running"
            job.progress = f"Running {action}"
            await self._emit_event("vpn.job.started", job.model_dump())
            try:
                msg = await coro_fn(job)
                job.status = "completed"
                job.finished_at = int(time.time())
                job.progress = msg or f"{action} completed"
                await self._emit_event("vpn.job.completed", job.model_dump())
            except Exception as exc:
                job.status = "failed"
                job.finished_at = int(time.time())
                job.error = str(exc)
                job.progress = f"{action} failed"
                await self._emit_event("vpn.job.failed", job.model_dump())

        task = asyncio.create_task(_runner())
        self._job_tasks[job_id] = task
        return VpnJobAccepted(
            job_id=job_id,
            status="accepted",
            started_at=now,
            action=action,
        )

    async def start_fleet_async(
        self,
        count: int = DEFAULT_FLEET_COUNT,
        bind_ip: str = DEFAULT_BIND_HOST,
    ) -> VpnJobAccepted:
        validated_ip = validate_bind_host(bind_ip)
        safe_count = max(1, min(64, int(count)))

        async def _run(job: VpnJobStatus) -> str:
            self._write_non_secret_env(
                {
                    "BIND_IP": validated_ip,
                    "PRIVADO_FLEET_COUNT": str(safe_count),
                }
            )
            script = self.fleet_dir / "Start-PrivadoVpnFleet.ps1"
            if script.exists():
                job.progress = f"Executing Start-PrivadoVpnFleet.ps1 ({safe_count} workers on {validated_ip})"
                await self._emit_event("vpn.job.progress", job.model_dump())
                rc, out, err = await self._run_exec(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(script),
                        "-Count",
                        str(safe_count),
                        "-BindIp",
                        validated_ip,
                        "-FirstPort",
                        str(self.first_port),
                    ],
                    cwd=self.fleet_dir,
                    timeout_sec=300.0,
                )
                if rc != 0:
                    raise RuntimeError(err or out or f"Start-PrivadoVpnFleet.ps1 exited with {rc}")
                return out.splitlines()[-1] if out else "PrivadoVPN fleet started"

            rc, out, err = await self._run_exec(
                ["docker", "compose", "up", "-d"],
                cwd=self.fleet_dir,
                timeout_sec=180.0,
            )
            if rc != 0:
                raise RuntimeError(err or out or f"docker compose up exited with {rc}")
            return "PrivadoVPN fleet started via docker compose"

        return self._spawn_job("start_fleet", _run)

    async def stop_fleet_async(self) -> VpnJobAccepted:
        async def _run(job: VpnJobStatus) -> str:
            script = self.fleet_dir / "Stop-PrivadoVpnFleet.ps1"
            if script.exists():
                job.progress = "Executing Stop-PrivadoVpnFleet.ps1"
                await self._emit_event("vpn.job.progress", job.model_dump())
                rc, out, err = await self._run_exec(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(script),
                    ],
                    cwd=self.fleet_dir,
                    timeout_sec=120.0,
                )
                if rc != 0:
                    raise RuntimeError(err or out or f"Stop-PrivadoVpnFleet.ps1 exited with {rc}")
                return out.splitlines()[-1] if out else "PrivadoVPN fleet stopped"

            rc, out, err = await self._run_exec(
                ["docker", "compose", "down", "--remove-orphans"],
                cwd=self.fleet_dir,
                timeout_sec=120.0,
            )
            if rc != 0:
                raise RuntimeError(err or out or f"docker compose down exited with {rc}")
            return "PrivadoVPN fleet stopped"

        return self._spawn_job("stop_fleet", _run)

    async def repair_fleet_async(
        self,
        count: Optional[int] = None,
        bind_ip: Optional[str] = None,
    ) -> VpnJobAccepted:
        env_map = self._read_non_secret_env()
        resolved_ip = validate_bind_host(bind_ip or env_map.get("BIND_IP", self.default_bind_host))
        raw_count = env_map.get("PRIVADO_FLEET_COUNT", str(DEFAULT_FLEET_COUNT))
        resolved_count = count or (int(raw_count) if raw_count.isdigit() else DEFAULT_FLEET_COUNT)
        resolved_count = max(1, min(64, int(resolved_count)))

        async def _run(job: VpnJobStatus) -> str:
            script = self.fleet_dir / "Repair-PrivadoVpnFleet.ps1"
            if script.exists():
                job.progress = "Executing Repair-PrivadoVpnFleet.ps1"
                await self._emit_event("vpn.job.progress", job.model_dump())
                rc, out, err = await self._run_exec(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(script),
                        "-Count",
                        str(resolved_count),
                        "-BindIp",
                        resolved_ip,
                        "-FirstPort",
                        str(self.first_port),
                    ],
                    cwd=self.fleet_dir,
                    timeout_sec=180.0,
                )
                if rc != 0:
                    raise RuntimeError(err or out or f"Repair-PrivadoVpnFleet.ps1 exited with {rc}")
                return out.splitlines()[-1] if out else "PrivadoVPN fleet repaired"

            repaired = 0
            for idx in range(resolved_count):
                w = await self.probe_worker(idx)
                if w.healthy:
                    continue
                rc_h, health, _ = await self._run_exec(
                    ["docker", "inspect", f"privado-vpn{idx}", "--format", "{{.State.Health.Status}}"],
                    timeout_sec=8.0,
                )
                if rc_h == 0 and health.strip() == "healthy":
                    await self._run_exec(["docker", "restart", f"privado-proxy{idx}"], timeout_sec=30.0)
                    repaired += 1
            return f"Repaired {repaired} proxy sidecars"

        return self._spawn_job("repair_fleet", _run)

    def _parse_country_list(self, raw_list: str) -> list[str]:
        if not raw_list:
            return []
        remaining = raw_list
        pool: list[str] = []
        for known in ALL_PRIVADO_COUNTRIES:
            if "," in known and known in remaining:
                pool.append(known)
                remaining = remaining.replace(known, "")
        for part in remaining.split(","):
            cleaned = part.strip()
            if cleaned:
                pool.append(cleaned)
        return pool

    def _write_override_file(self, country: Optional[str], city: Optional[str]) -> None:
        """Write or remove docker-compose.override.yml so SERVER_CITIES survives New-FleetCompose.ps1."""
        override_path = self.fleet_dir / "docker-compose.override.yml"
        clean_city = (city or "").strip()
        clean_country = (country or "").strip()

        existing: dict[str, Any] = {}
        if override_path.exists():
            try:
                loaded = yaml.safe_load(override_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}

        services = existing.get("services")
        if not isinstance(services, dict):
            services = {}
        vpn10 = services.get("vpn10")
        if not isinstance(vpn10, dict):
            vpn10 = {}
        env = vpn10.get("environment")
        if not isinstance(env, dict):
            env = {}

        if clean_city:
            env["SERVER_CITIES"] = clean_city
            if clean_country:
                env["SERVER_COUNTRIES"] = clean_country
            vpn10["environment"] = env
            services["vpn10"] = vpn10
            existing["services"] = services
            override_path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
        else:
            env.pop("SERVER_CITIES", None)
            env.pop("SERVER_COUNTRIES", None)
            if env:
                vpn10["environment"] = env
            else:
                vpn10.pop("environment", None)
            if vpn10:
                services["vpn10"] = vpn10
            else:
                services.pop("vpn10", None)
            if services:
                existing["services"] = services
                override_path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
            elif override_path.exists():
                override_path.unlink()

    def update_rotator_config(
        self,
        *,
        bind_ip: Optional[str] = None,
        mode: Optional[str] = None,
        countries: Optional[list[str]] = None,
        strategy: Optional[str] = None,
        fleet_count: Optional[int] = None,
    ) -> dict[str, Any]:
        """Update non-secret PrivadoVPN rotator keys in .env and return normalized config."""
        updates: dict[str, Optional[str]] = {}
        if bind_ip is not None:
            updates["BIND_IP"] = validate_bind_host(bind_ip)
        if mode is not None:
            norm_mode = mode.strip().lower()
            if norm_mode not in {"all", "list"}:
                raise ValueError(f"Unsupported rotator mode {mode!r}; expected 'all' or 'list'.")
            updates["PRIVADO_ROTATOR_MODE"] = norm_mode
        if countries is not None:
            updates["PRIVADO_ROTATOR_COUNTRIES"] = ",".join(c.strip() for c in countries if c.strip())
        if strategy is not None:
            norm_strat = strategy.strip().lower()
            if norm_strat not in {"sequential", "random", "gluetun"}:
                raise ValueError(
                    f"Unsupported rotator strategy {strategy!r}; expected 'sequential', 'random', or 'gluetun'."
                )
            updates["PRIVADO_ROTATOR_STRATEGY"] = norm_strat
        if fleet_count is not None:
            updates["PRIVADO_FLEET_COUNT"] = str(max(1, min(64, int(fleet_count))))

        env_map = self._write_non_secret_env(updates) if updates else self._read_non_secret_env()
        return {
            "bind_ip": env_map.get("BIND_IP", self.default_bind_host),
            "mode": env_map.get("PRIVADO_ROTATOR_MODE", "all"),
            "countries": self._parse_country_list(env_map.get("PRIVADO_ROTATOR_COUNTRIES", "")),
            "strategy": env_map.get("PRIVADO_ROTATOR_STRATEGY", "sequential"),
            "fleet_count": int(env_map["PRIVADO_FLEET_COUNT"])
            if env_map.get("PRIVADO_FLEET_COUNT", "").isdigit()
            else DEFAULT_FLEET_COUNT,
        }

    async def record_rotation_event(self, event: RotationEventRecord) -> None:
        if self.db is None:
            return
        await self.db.execute(
            """
            INSERT INTO rotation_events (
                id, ts, session_id, trigger, from_worker, to_worker,
                from_ip, to_ip, country, city, success, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.ts,
                event.session_id,
                event.trigger,
                event.from_worker,
                event.to_worker,
                event.from_ip,
                event.to_ip,
                event.country,
                event.city,
                1 if event.success else 0,
                event.error,
            ),
        )

    async def get_rotations(self, limit: int = 100) -> list[RotationEventRecord]:
        if self.db is None:
            return []
        safe_limit = max(1, min(1000, int(limit)))
        rows = await self.db.fetchall(
            """
            SELECT id, ts, session_id, trigger, from_worker, to_worker,
                   from_ip, to_ip, country, city, success, error
            FROM rotation_events
            ORDER BY ts DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        return [
            RotationEventRecord(
                id=str(r["id"]),
                ts=int(r["ts"]),
                session_id=r["session_id"],
                trigger=str(r["trigger"]),
                from_worker=r["from_worker"],
                to_worker=r["to_worker"],
                from_ip=r["from_ip"],
                to_ip=r["to_ip"],
                country=r["country"],
                city=r["city"],
                success=bool(r["success"]),
                error=r["error"],
            )
            for r in rows
        ]

    async def rotate_rotator(
        self,
        country: Optional[str] = None,
        city: Optional[str] = None,
        mode: Optional[str] = None,
        strategy: Optional[str] = None,
        session_id: Optional[str] = None,
        trigger: str = "manual",
    ) -> RotationEventRecord:
        """Rotate worker 10 (vpn10/proxy10) safely under asyncio.Lock and record the rotation."""
        async with self._rotator_lock:
            now = int(time.time())
            event_id = uuid.uuid4().hex[:12]

            cached_w10 = self._worker_cache.get(ROTATOR_WORKER_INDEX)
            from_ip = cached_w10.egress_ip if cached_w10 else None
            if not from_ip:
                state_before = self._read_rotator_state()
                from_ip = state_before.get("egressIp")

            env_updates: dict[str, Optional[str]] = {}
            if mode is not None:
                norm_mode = mode.strip().lower()
                if norm_mode not in {"all", "list"}:
                    raise ValueError(f"Invalid rotator mode {mode!r}")
                env_updates["PRIVADO_ROTATOR_MODE"] = norm_mode
            if strategy is not None:
                norm_strat = strategy.strip().lower()
                if norm_strat not in {"sequential", "random", "gluetun"}:
                    raise ValueError(f"Invalid rotator strategy {strategy!r}")
                env_updates["PRIVADO_ROTATOR_STRATEGY"] = norm_strat

            env_map = self._write_non_secret_env(env_updates) if env_updates else self._read_non_secret_env()
            effective_mode = env_map.get("PRIVADO_ROTATOR_MODE", "all").lower()
            effective_strategy = env_map.get("PRIVADO_ROTATOR_STRATEGY", "sequential").lower()
            bind_ip = validate_bind_host(env_map.get("BIND_IP", self.default_bind_host))
            raw_count = env_map.get("PRIVADO_FLEET_COUNT", str(DEFAULT_FLEET_COUNT))
            fleet_count = int(raw_count) if raw_count.isdigit() else DEFAULT_FLEET_COUNT

            if effective_mode == "list":
                pool = self._parse_country_list(env_map.get("PRIVADO_ROTATOR_COUNTRIES", "")) or list(
                    ALL_PRIVADO_COUNTRIES
                )
            else:
                pool = list(ALL_PRIVADO_COUNTRIES)

            state_before = self._read_rotator_state()
            next_index = 0
            selected_country = (country or "").strip()
            if not selected_country:
                if effective_strategy == "gluetun":
                    selected_country = ",".join(pool) if effective_mode == "list" else ""
                elif effective_strategy == "random":
                    selected_country = random.choice(pool)
                else:
                    last_index = int(state_before.get("lastIndex", -1)) if str(state_before.get("lastIndex", "")).lstrip("-").isdigit() else -1
                    next_index = (last_index + 1) % len(pool)
                    selected_country = pool[next_index]

            clean_city = (city or "").strip() or None
            error_msg: Optional[str] = None
            to_ip: Optional[str] = None
            success = False

            try:
                new_fleet_ps1 = self.fleet_dir / "New-FleetCompose.ps1"
                if new_fleet_ps1.exists():
                    ps_args = [
                        "powershell.exe",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(new_fleet_ps1),
                        "-Count",
                        str(fleet_count),
                        "-BindIp",
                        bind_ip,
                        "-FirstPort",
                        str(self.first_port),
                        "-RotatorCountry",
                        selected_country,
                    ]
                    rc_gen, out_gen, err_gen = await self._run_exec(
                        ps_args, cwd=self.fleet_dir, timeout_sec=30.0
                    )
                    if rc_gen != 0:
                        raise RuntimeError(err_gen or out_gen or f"New-FleetCompose.ps1 failed ({rc_gen})")

                self._write_override_file(selected_country or None, clean_city)

                rc_up, out_up, err_up = await self._run_exec(
                    ["docker", "compose", "up", "-d", "--force-recreate", "vpn10", "proxy10"],
                    cwd=self.fleet_dir,
                    timeout_sec=120.0,
                )
                if rc_up != 0:
                    raise RuntimeError(err_up or out_up or f"docker compose up vpn10 proxy10 failed ({rc_up})")

                deadline = time.monotonic() + 90.0
                while time.monotonic() < deadline:
                    probed = await self.probe_worker(ROTATOR_WORKER_INDEX)
                    if probed.healthy and probed.egress_ip:
                        to_ip = probed.egress_ip
                        success = True
                        break
                    await asyncio.sleep(3.0)

                if not success:
                    error_msg = "vpn10 did not return healthy egress IP within 90s"

                port10 = self.first_port + ROTATOR_WORKER_INDEX
                self._write_rotator_state(
                    {
                        "updatedAt": time.strftime("%a, %d %b %Y %H:%M", time.localtime()),
                        "mode": effective_mode,
                        "strategy": effective_strategy,
                        "lastIndex": next_index,
                        "country": selected_country or "ALL",
                        "city": clean_city,
                        "proxyUrl": f"http://{bind_ip}:{port10}",
                        "egressIp": to_ip,
                    }
                )
            except Exception as exc:
                success = False
                error_msg = str(exc)

            record = RotationEventRecord(
                id=event_id,
                ts=now,
                session_id=session_id,
                trigger=trigger,
                from_worker=ROTATOR_WORKER_INDEX,
                to_worker=ROTATOR_WORKER_INDEX,
                from_ip=from_ip,
                to_ip=to_ip,
                country=selected_country or "ALL",
                city=clean_city,
                success=success,
                error=error_msg,
            )
            await self.record_rotation_event(record)
            await self._emit_event("vpn.rotated", record.model_dump())
            return record


__all__ = [
    "DEFAULT_BIND_HOST",
    "DEFAULT_FIRST_PORT",
    "DEFAULT_FLEET_COUNT",
    "NON_SECRET_ENV_KEYS",
    "ROTATOR_WORKER_INDEX",
    "VpnFleet",
]
