"""Stage 2 Part 5: M5 MetricsService, WsHub, config_routes, server lifespan, and run_ui CLI tests."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.config import MASKED_SECRET, AppSettings
from app.db import DatabaseManager
from app.models import RotationEventRecord, SessionTelemetrySnapshot, WsEnvelope
from app.server import create_app
from app.services.metrics_service import (
    FLUSH_RESOLUTION_SEC,
    ROLLUP_RESOLUTION_SEC,
    MetricsService,
)
from app.services.ws_hub import WsHub
from app.storage import REPO_ROOT, StoragePaths


@pytest_asyncio.fixture
async def m5_app(
    isolated_db: DatabaseManager,
    isolated_storage: StoragePaths,
    isolated_settings: AppSettings,
) -> AsyncIterator[dict[str, Any]]:
    # Seed a stale running session to verify startup reconciliation on lifespan enter
    await isolated_db.execute(
        """
        INSERT INTO session_runs (id, status, engine, headless, launch_mode, started_at)
        VALUES ('stale_boot_1', 'running', 'patchright', 1, 'direct', 1000)
        """
    )

    api = create_app(
        storage=isolated_storage,
        db=isolated_db,
        app_settings=isolated_settings,
    )
    async with api.router.lifespan_context(api):
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield {
                "app": api,
                "client": client,
                "db": isolated_db,
                "storage": isolated_storage,
                "settings": isolated_settings,
            }


# ---------------------------------------------------------------------------
# 1. MetricsService: 1s ring, 5s persistence, 60s rollups, windows, export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_metrics_service_ring_5s_60s_rollups_and_windows(
    isolated_db: DatabaseManager,
) -> None:
    emitted: list[WsEnvelope] = []

    async def on_event(env: WsEnvelope) -> None:
        emitted.append(env)

    # flush_interval_sec=1 lets 12 sample_once calls exercise both 5s writes and 60s rollup
    svc = MetricsService(
        db=isolated_db,
        on_event=on_event,
        sample_interval_sec=1.0,
        flush_interval_sec=1,
        max_ring_size=60,
    )

    tx_acc = 0
    rx_acc = 0
    for i in range(12):
        tx_acc += 1000
        rx_acc += 2500
        svc._last_sample_mono = time.monotonic() - 1.0
        svc.record_snapshot(
            SessionTelemetrySnapshot(
                session_id="sess_m1",
                bytes_tx=tx_acc,
                bytes_rx=rx_acc,
                requests_count=i + 1,
                errors_count=1 if i >= 5 else 0,
                blocks_count=1 if i >= 9 else 0,
                latencies_ms=[12.0, 24.0, 80.0],
            )
        )
        sample = await svc.sample_once()
        assert sample.bytes_per_sec_tx > 0
        assert sample.bytes_per_sec_rx > 0

    assert len(svc._ring) == 12
    assert len(emitted) == 12
    assert all(ev.topic == "metrics" and ev.type == "metrics.tick" for ev in emitted)

    rows_5s = await isolated_db.fetchall(
        "SELECT * FROM metric_samples WHERE resolution_sec = ?", (FLUSH_RESOLUTION_SEC,)
    )
    rows_60s = await isolated_db.fetchall(
        "SELECT * FROM metric_samples WHERE resolution_sec = ?", (ROLLUP_RESOLUTION_SEC,)
    )
    assert len(rows_5s) == 12
    assert len(rows_60s) == 1
    assert rows_60s[0]["bytes_tx_delta"] == 12000
    assert rows_60s[0]["bytes_rx_delta"] == 30000

    # Insert a rotation event and verify get_rotations + get_summary
    now = int(time.time())
    await isolated_db.execute(
        """
        INSERT INTO rotation_events (id, ts, session_id, trigger, from_worker, to_worker, country, success)
        VALUES ('rot_m1', ?, 'sess_m1', 'manual', 0, 1, 'Germany', 1)
        """,
        (now,),
    )
    rotations = await svc.get_rotations(limit=10)
    assert len(rotations) == 1 and rotations[0].id == "rot_m1"

    for win in ("5m", "15m", "1h", "6h", "24h", "7d"):
        ts_series = await svc.get_timeseries(window=win)
        assert len(ts_series) >= 1
        summary = await svc.get_summary(window=win)
        assert summary.window == win
        assert summary.bytes_tx_total == 12000
        assert summary.bytes_rx_total == 30000
        assert summary.requests_total == 12
        assert summary.errors_total == 1
        assert summary.blocks_total == 1
        assert summary.rotations_total == 1

    with pytest.raises(ValueError):
        await svc.get_timeseries(window="99y")


@pytest.mark.asyncio
async def test_metrics_api_routes_and_json_csv_export(m5_app: dict[str, Any]) -> None:
    client: httpx.AsyncClient = m5_app["client"]
    app = m5_app["app"]
    metrics_svc: MetricsService = app.state.metrics_service

    metrics_svc._last_sample_mono = time.monotonic() - 1.0
    metrics_svc.record_snapshot(
        SessionTelemetrySnapshot(
            session_id="sess_api_1",
            bytes_tx=4096,
            bytes_rx=8192,
            requests_count=5,
            errors_count=1,
            blocks_count=0,
            latencies_ms=[15.0, 45.0],
        )
    )
    await metrics_svc.sample_once()
    await metrics_svc.flush_pending()

    sum_resp = await client.get("/api/metrics/summary?window=15m")
    assert sum_resp.status_code == 200
    assert sum_resp.json()["bytes_tx_total"] == 4096
    assert sum_resp.json()["bytes_rx_total"] == 8192

    ts_resp = await client.get("/api/metrics/timeseries?window=1h")
    assert ts_resp.status_code == 200
    assert len(ts_resp.json()) >= 1

    rot_resp = await client.get("/api/metrics/rotations?limit=20")
    assert rot_resp.status_code == 200

    bad_win = await client.get("/api/metrics/summary?window=bad")
    assert bad_win.status_code == 400

    # JSON export
    exp_json = await client.get("/api/metrics/export?window=15m&format=json")
    assert exp_json.status_code == 200
    assert "application/json" in exp_json.headers["content-type"]
    parsed_json = json.loads(exp_json.text)
    assert parsed_json["bytes_tx_total"] == 4096

    # CSV export
    exp_csv = await client.get("/api/metrics/export?window=15m&format=csv")
    assert exp_csv.status_code == 200
    assert "text/csv" in exp_csv.headers["content-type"]
    rows = list(csv.reader(io.StringIO(exp_csv.text)))
    assert rows[0][:5] == [
        "ts",
        "session_id",
        "bytes_per_sec_tx",
        "bytes_per_sec_rx",
        "bytes_tx_total",
    ]
    assert len(rows) >= 2


# ---------------------------------------------------------------------------
# 2. WsHub & WS /ws: topic filtering, broadcast fanout, disconnect cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_hub_unit_topic_filtering_fanout_and_dead_cleanup() -> None:
    hub = WsHub(send_timeout_sec=1.0)

    class _FakeWs:
        def __init__(self, fail_send: bool = False) -> None:
            self.accepted = False
            self.fail_send = fail_send
            self.sent: list[dict[str, Any]] = []

        async def accept(self) -> None:
            self.accepted = True

        async def send_json(self, payload: dict[str, Any]) -> None:
            if self.fail_send:
                raise ConnectionError("socket gone")
            self.sent.append(payload)

    ws_metrics = _FakeWs()
    ws_all = _FakeWs()
    ws_dead = _FakeWs(fail_send=True)

    await hub.connect(ws_metrics, topics="metrics,vpn")  # type: ignore[arg-type]
    await hub.connect(ws_all, topics=None)  # type: ignore[arg-type]
    await hub.connect(ws_dead, topics="metrics")  # type: ignore[arg-type]
    assert hub.connection_count == 3

    delivered_1 = await hub.broadcast(WsEnvelope(topic="session", type="session.started", data={"id": "s1"}))
    assert delivered_1 == 1
    assert len(ws_all.sent) == 1
    assert len(ws_metrics.sent) == 0

    delivered_2 = await hub.broadcast(WsEnvelope(topic="metrics", type="metrics.tick", data={"tx": 10}))
    assert delivered_2 == 2
    assert len(ws_metrics.sent) == 1
    assert len(ws_all.sent) == 2
    # Dead client was pruned on send failure
    assert hub.connection_count == 2

    # Dynamic subscribe change via message
    await hub.update_topics_from_message(ws_metrics, {"subscribe": ["session"]})  # type: ignore[arg-type]
    await hub.broadcast(WsEnvelope(topic="session", type="session.stopped", data={"id": "s1"}))
    assert len(ws_metrics.sent) == 2

    await hub.disconnect(ws_metrics)  # type: ignore[arg-type]
    await hub.disconnect(ws_all)  # type: ignore[arg-type]
    assert hub.connection_count == 0


def test_websocket_endpoint_filtering_and_disconnect(
    tmp_path: Path,
    isolated_storage: StoragePaths,
    isolated_settings: AppSettings,
) -> None:
    db = DatabaseManager(tmp_path / "ws_test.db")
    api = create_app(storage=isolated_storage, db=db, app_settings=isolated_settings)

    with TestClient(api) as client:
        hub: WsHub = api.state.ws_hub
        with client.websocket_connect("/ws?topics=metrics,vpn") as ws:
            assert hub.connection_count == 1
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}

            # Session event filtered out; vpn event delivered
            client.portal.call(
                hub.broadcast,
                WsEnvelope(topic="session", type="session.started", data={"id": "s1"}),
            )
            client.portal.call(
                hub.broadcast,
                WsEnvelope(topic="vpn", type="vpn.rotated", data={"worker": 1}),
            )
            msg1 = ws.receive_json()
            assert msg1["topic"] == "vpn"
            assert msg1["type"] == "vpn.rotated"

            # Re-subscribe via {"subscribe": ["session"]}
            ws.send_json({"subscribe": ["session"]})
            # Give server loop a brief tick to process subscribe frame
            client.portal.call(lambda: __import__("asyncio").sleep(0.05))
            client.portal.call(
                hub.broadcast,
                WsEnvelope(topic="metrics", type="metrics.tick", data={"x": 1}),
            )
            client.portal.call(
                hub.broadcast,
                WsEnvelope(topic="session", type="session.stopped", data={"id": "s1"}),
            )
            msg2 = ws.receive_json()
            assert msg2["topic"] == "session"
            assert msg2["type"] == "session.stopped"

        # Disconnect cleanup removes client
        client.portal.call(lambda: __import__("asyncio").sleep(0.05))
        assert hub.connection_count == 0


# ---------------------------------------------------------------------------
# 3. config_routes: masking, secret preservation, bind-host 400, presets, reset, YAML
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_config_routes_secrets_bind_host_presets_reset_and_yaml(
    m5_app: dict[str, Any],
) -> None:
    client: httpx.AsyncClient = m5_app["client"]
    settings: AppSettings = m5_app["settings"]

    # Seed secrets & update non-secret config via PUT /api/config
    put_resp = await client.put(
        "/api/config",
        json={
            "browser": {"headless": True, "cdp_port": 9231},
            "proxy": {
                "ipoasis_api_key": "secret-ipoasis-999",
                "static_proxy_url": "http://user1:pass1@127.0.0.1:18888",
            },
            "automation": {"captcha_api_key": "secret-cap-111"},
        },
    )
    assert put_resp.status_code == 200
    body = put_resp.json()
    assert body["proxy"]["ipoasis_api_key"] == MASKED_SECRET
    assert body["proxy"]["has_ipoasis_key"] is True
    assert "pass1" not in (body["proxy"]["static_proxy_url"] or "")
    assert body["automation"]["captcha_api_key"] == MASKED_SECRET

    # GET /api/config returns masked values
    get_resp = await client.get("/api/config")
    assert get_resp.status_code == 200
    assert get_resp.json()["proxy"]["ipoasis_api_key"] == MASKED_SECRET

    # PUT /api/config with "****" preserves stored secrets
    put_masked = await client.put(
        "/api/config",
        json={
            "ui": {"accent": "violet"},
            "proxy": {"ipoasis_api_key": MASKED_SECRET, "has_ipoasis_key": True},
        },
    )
    assert put_masked.status_code == 200
    assert put_masked.json()["ui"]["accent"] == "violet"
    assert settings.get_unmasked_config().proxy.ipoasis_api_key == "secret-ipoasis-999"

    # Reject 0.0.0.0 on ui.bind_host and browser.cdp_bind_host -> 400
    bad_ui = await client.put("/api/config", json={"ui": {"bind_host": "0.0.0.0"}})
    assert bad_ui.status_code == 400
    bad_cdp = await client.put("/api/config", json={"browser": {"cdp_bind_host": "0.0.0.0"}})
    assert bad_cdp.status_code == 400

    # Presets: reject invalid bind hosts, strip secrets on save, preserve secrets on apply
    bad_preset_ui = await client.post(
        "/api/config/presets",
        json={"action": "save", "name": "bad-ui", "config": {"ui": {"bind_host": "0.0.0.0"}}},
    )
    assert bad_preset_ui.status_code in {400, 422}
    bad_preset_cdp = await client.post(
        "/api/config/presets",
        json={"action": "save", "name": "bad-cdp", "config": {"browser": {"cdp_bind_host": "::"}}},
    )
    assert bad_preset_cdp.status_code in {400, 422}

    save_preset = await client.post(
        "/api/config/presets",
        json={"action": "save", "name": "fast-headless"},
    )
    assert save_preset.status_code == 200
    saved_preset_dict = save_preset.json()["presets"]["fast-headless"]
    assert "fast-headless" in save_preset.json()["presets"]
    # Secrets and credentialed static_proxy_url must be stripped from preset storage
    assert "ipoasis_api_key" not in saved_preset_dict.get("proxy", {})
    assert "has_ipoasis_key" not in saved_preset_dict.get("proxy", {})
    assert "static_proxy_url" not in saved_preset_dict.get("proxy", {})
    assert "captcha_api_key" not in saved_preset_dict.get("automation", {})

    presets_list = (await client.get("/api/config/presets")).json()
    assert "fast-headless" in presets_list

    await client.put("/api/config", json={"browser": {"headless": False, "cdp_port": 9222}})
    apply_preset = await client.post(
        "/api/config/presets",
        json={"action": "apply", "name": "fast-headless"},
    )
    assert apply_preset.status_code == 200
    assert apply_preset.json()["config"]["browser"]["headless"] is True
    assert apply_preset.json()["config"]["browser"]["cdp_port"] == 9231
    # Existing stored secrets preserved on preset apply
    assert settings.get_unmasked_config().proxy.ipoasis_api_key == "secret-ipoasis-999"
    assert settings.get_unmasked_config().automation.captcha_api_key == "secret-cap-111"
    assert settings.get_unmasked_config().proxy.static_proxy_url == "http://user1:pass1@127.0.0.1:18888"

    del_preset = await client.post(
        "/api/config/presets",
        json={"action": "delete", "name": "fast-headless"},
    )
    assert del_preset.status_code == 200
    assert "fast-headless" not in del_preset.json()["presets"]

    # YAML export & import
    yaml_exp = await client.get("/api/config/export-yaml")
    assert yaml_exp.status_code == 200
    assert "secret-ipoasis-999" not in yaml_exp.text
    yaml_imp = await client.post(
        "/api/config/import-yaml",
        content=yaml_exp.text.replace("cdp_port: 9231", "cdp_port: 9244"),
        headers={"Content-Type": "application/x-yaml"},
    )
    assert yaml_imp.status_code == 200
    assert yaml_imp.json()["browser"]["cdp_port"] == 9244
    assert settings.get_unmasked_config().proxy.ipoasis_api_key == "secret-ipoasis-999"

    # Reset restores file defaults
    reset_resp = await client.post("/api/config/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["browser"]["cdp_port"] == 9222


# ---------------------------------------------------------------------------
# 4. server.py health, startup reconciliation & run_ui.py --check CLI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_health_and_startup_reconciliation(m5_app: dict[str, Any]) -> None:
    client: httpx.AsyncClient = m5_app["client"]
    db: DatabaseManager = m5_app["db"]

    health = await client.get("/api/health")
    assert health.status_code == 200
    h = health.json()
    assert h["status"] == "ok"
    assert h["bind_host"] == "127.0.0.1"
    assert h["reconciled_stale_runs"] == 1

    row = await db.fetchone("SELECT status, ended_at FROM session_runs WHERE id = 'stale_boot_1'")
    assert row is not None
    assert row["status"] == "interrupted"
    assert row["ended_at"] is not None

    idx_resp = await client.get("/")
    assert idx_resp.status_code == 200


def test_run_ui_check_cli_accepts_loopback_and_rejects_wildcard(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["AUTOMATION_DATA_DIR"] = str(tmp_path / "cli-check-data")

    ok_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "run_ui.py"), "--host", "127.0.0.1", "--port", "0", "--check"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok_proc.returncode == 0, f"stdout={ok_proc.stdout}\nstderr={ok_proc.stderr}"
    assert "OK: automation-suite healthy" in ok_proc.stdout

    bad_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "run_ui.py"), "--host", "0.0.0.0", "--check"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert bad_proc.returncode != 0
    assert "Forbidden bind host" in bad_proc.stderr
