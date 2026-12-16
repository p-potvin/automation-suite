"""PrivadoVPN country and city catalog loader with Gluetun /servers.json discovery and 6h cache."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

from app.models import VpnCountryCatalogEntry
from app.storage import StoragePaths, init_storage

log = logging.getLogger(__name__)

CATALOG_CACHE_TTL_SEC = 6 * 3600
CATALOG_CACHE_FILENAME = "privado_vpn_catalog_cache.json"

# Static fallback catalog covering all 49 PrivadoVPN countries matching New-FleetCompose.ps1
STATIC_PRIVADO_CATALOG: dict[str, list[str]] = {
    "Albania": ["Tirana"],
    "Argentina": ["Buenos Aires"],
    "Australia": ["Melbourne", "Sydney"],
    "Austria": ["Vienna"],
    "Belgium": ["Brussels"],
    "Brazil": ["Sao Paulo"],
    "Bulgaria": ["Sofia"],
    "Canada": ["Montreal", "Toronto", "Vancouver"],
    "Czech Republic": ["Prague"],
    "Denmark": ["Copenhagen"],
    "Finland": ["Helsinki"],
    "France": ["Paris"],
    "Germany": ["Berlin", "Frankfurt"],
    "Greece": ["Athens"],
    "Hong Kong, SAR China": ["Hong Kong"],
    "Hungary": ["Budapest"],
    "Iceland": ["Reykjavik"],
    "India": ["Mumbai"],
    "Indonesia": ["Jakarta"],
    "Ireland": ["Dublin"],
    "Israel": ["Tel Aviv"],
    "Italy": ["Milan"],
    "Japan": ["Tokyo"],
    "Korea (South)": ["Seoul"],
    "Latvia": ["Riga"],
    "Malaysia": ["Kuala Lumpur"],
    "Mexico": ["Mexico City"],
    "Netherlands": ["Amsterdam"],
    "New Zealand": ["Auckland"],
    "Norway": ["Oslo"],
    "Philippines": ["Manila"],
    "Poland": ["Warsaw"],
    "Portugal": ["Lisbon"],
    "Romania": ["Bucharest"],
    "Russian Federation": ["Moscow"],
    "Serbia": ["Belgrade"],
    "Singapore": ["Singapore"],
    "Slovakia": ["Bratislava"],
    "Slovenia": ["Ljubljana"],
    "South Africa": ["Johannesburg"],
    "Spain": ["Madrid"],
    "Sweden": ["Stockholm"],
    "Switzerland": ["Zurich"],
    "Taiwan, Republic of China": ["Taipei"],
    "Thailand": ["Bangkok"],
    "Turkey": ["Istanbul"],
    "Ukraine": ["Kyiv"],
    "United Kingdom": ["London", "Manchester"],
    "USA": [
        "Atlanta",
        "Chicago",
        "Dallas",
        "Los Angeles",
        "Miami",
        "New York",
        "Phoenix",
        "Seattle",
        "Washington",
    ],
}

ALL_PRIVADO_COUNTRIES: tuple[str, ...] = tuple(STATIC_PRIVADO_CATALOG.keys())

_memory_cache_lock = asyncio.Lock()
_memory_cache_entries: Optional[list[VpnCountryCatalogEntry]] = None
_memory_cache_ts: float = 0.0


def build_static_catalog() -> list[VpnCountryCatalogEntry]:
    """Return the static 49-country PrivadoVPN fallback catalog."""
    return [
        VpnCountryCatalogEntry(
            country=country,
            cities=list(cities),
            server_count=len(cities),
        )
        for country, cities in sorted(STATIC_PRIVADO_CATALOG.items(), key=lambda item: item[0].lower())
    ]


def parse_gluetun_servers_payload(payload: Any) -> list[VpnCountryCatalogEntry]:
    """Parse Gluetun /gluetun/servers.json into sorted VpnCountryCatalogEntry items."""
    servers: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        privado_section = payload.get("privado")
        if isinstance(privado_section, dict) and isinstance(privado_section.get("servers"), list):
            servers = [s for s in privado_section["servers"] if isinstance(s, dict)]
        elif isinstance(privado_section, list):
            servers = [s for s in privado_section if isinstance(s, dict)]
        elif isinstance(payload.get("servers"), list):
            servers = [s for s in payload["servers"] if isinstance(s, dict)]
    elif isinstance(payload, list):
        servers = [s for s in payload if isinstance(s, dict)]

    if not servers:
        return []

    grouped: dict[str, dict[str, Any]] = {}
    for srv in servers:
        country = str(srv.get("country") or "").strip()
        if not country:
            continue
        bucket = grouped.setdefault(country, {"cities": set(), "count": 0})
        bucket["count"] += 1
        city = str(srv.get("city") or "").strip()
        if city:
            bucket["cities"].add(city)

    if not grouped:
        return []

    entries = [
        VpnCountryCatalogEntry(
            country=country,
            cities=sorted(info["cities"]),
            server_count=int(info["count"]),
        )
        for country, info in sorted(grouped.items(), key=lambda item: item[0].lower())
    ]
    return entries


async def _run_command(args: list[str], timeout_sec: float = 10.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "command timed out"
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


async def discover_first_running_privado_container() -> Optional[str]:
    """Return the name of the first running privado-vpn* container, or None."""
    try:
        rc, out, _ = await _run_command(
            [
                "docker",
                "ps",
                "--filter",
                "name=privado-vpn",
                "--filter",
                "status=running",
                "--format",
                "{{.Names}}",
            ],
            timeout_sec=8.0,
        )
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.debug("Docker container discovery failed: %s", exc)
        return None

    if rc != 0 or not out:
        return None

    names = [line.strip() for line in out.splitlines() if line.strip()]
    if not names:
        return None
    names.sort()
    return names[0]


async def fetch_gluetun_catalog_from_container(container_name: str) -> list[VpnCountryCatalogEntry]:
    """Read /gluetun/servers.json from a running PrivadoVPN Gluetun container."""
    rc, out, err = await _run_command(
        ["docker", "exec", container_name, "cat", "/gluetun/servers.json"],
        timeout_sec=12.0,
    )
    if rc != 0 or not out:
        log.debug("docker exec cat /gluetun/servers.json failed on %s: %s", container_name, err)
        return []
    try:
        payload = json.loads(out)
    except Exception as exc:
        log.warning("Failed to parse /gluetun/servers.json from %s: %s", container_name, exc)
        return []
    return parse_gluetun_servers_payload(payload)


def _read_disk_cache(cache_path: Path, ttl_sec: int = CATALOG_CACHE_TTL_SEC) -> Optional[list[VpnCountryCatalogEntry]]:
    if not cache_path.exists():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        ts = float(raw.get("ts", 0))
        if time.time() - ts > ttl_sec:
            return None
        items = raw.get("entries")
        if not isinstance(items, list) or not items:
            return None
        return [VpnCountryCatalogEntry.model_validate(item) for item in items]
    except Exception as exc:
        log.debug("Ignoring unreadable VPN catalog cache %s: %s", cache_path, exc)
        return None


def _write_disk_cache(cache_path: Path, entries: list[VpnCountryCatalogEntry]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": int(time.time()),
            "entries": [entry.model_dump() for entry in entries],
        }
        cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as exc:
        log.debug("Could not write VPN catalog cache %s: %s", cache_path, exc)


async def load_catalog(
    refresh: bool = False,
    storage: Optional[StoragePaths] = None,
) -> list[VpnCountryCatalogEntry]:
    """Load the PrivadoVPN country/city catalog (6h cache, live Gluetun discovery, static fallback)."""
    global _memory_cache_entries, _memory_cache_ts

    paths = storage or init_storage()
    cache_path = paths.tmp_dir / CATALOG_CACHE_FILENAME
    now = time.time()

    async with _memory_cache_lock:
        if (
            not refresh
            and _memory_cache_entries is not None
            and (now - _memory_cache_ts) < CATALOG_CACHE_TTL_SEC
        ):
            return [e.model_copy(deep=True) for e in _memory_cache_entries]

        if not refresh:
            disk_entries = _read_disk_cache(cache_path)
            if disk_entries:
                _memory_cache_entries = disk_entries
                _memory_cache_ts = now
                return [e.model_copy(deep=True) for e in disk_entries]

        container_name = await discover_first_running_privado_container()
        if container_name:
            live_entries = await fetch_gluetun_catalog_from_container(container_name)
            if live_entries:
                _memory_cache_entries = live_entries
                _memory_cache_ts = now
                _write_disk_cache(cache_path, live_entries)
                return [e.model_copy(deep=True) for e in live_entries]

        fallback = build_static_catalog()
        _memory_cache_entries = fallback
        _memory_cache_ts = now
        return [e.model_copy(deep=True) for e in fallback]


def clear_catalog_cache() -> None:
    """Reset the in-memory catalog cache (used in tests or explicit cache invalidation)."""
    global _memory_cache_entries, _memory_cache_ts
    _memory_cache_entries = None
    _memory_cache_ts = 0.0


class VpnCatalogService:
    """Service wrapper around load_catalog bound to application StoragePaths."""

    def __init__(self, storage: Optional[StoragePaths] = None) -> None:
        self.storage = storage or init_storage()

    async def get_catalog(self, refresh: bool = False) -> list[VpnCountryCatalogEntry]:
        return await load_catalog(refresh=refresh, storage=self.storage)

    def get_static_countries(self) -> tuple[str, ...]:
        return ALL_PRIVADO_COUNTRIES


__all__ = [
    "ALL_PRIVADO_COUNTRIES",
    "CATALOG_CACHE_TTL_SEC",
    "STATIC_PRIVADO_CATALOG",
    "VpnCatalogService",
    "build_static_catalog",
    "clear_catalog_cache",
    "discover_first_running_privado_container",
    "fetch_gluetun_catalog_from_container",
    "load_catalog",
    "parse_gluetun_servers_payload",
]
