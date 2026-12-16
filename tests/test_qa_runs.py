"""Tests for the 5 ported native Python QA automation runs, API routes, UI, and repo hygiene."""

from __future__ import annotations

import asyncio
import dataclasses
import http.server
import json
import socketserver
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppSettings
from app.models import QaRunRequest, QaTargetsConfig
from app.server import create_app
from app.services.vpn_fleet import VpnFleet
from app.storage import REPO_ROOT, init_storage


class _MockQaHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            html = """<!doctype html>
<html><head><title>Mock Catalog Home</title></head>
<body>
  <h1>Mock Catalog</h1>
  <nav class="st-header__nav">
    <a href="/page2">Page 2</a>
    <a href="/videos/sample-1">Sample Item</a>
  </nav>
  <a data-short-link="exeio" href="/redirect-target">Feeling Lucky</a>
  <video muted width="160" height="90"></video>
</body></html>"""
            self._send_html(200, html)
        elif path == "/page2":
            self._send_html(
                200,
                "<!doctype html><html><head><title>Page 2</title></head><body><h1>Second Page</h1><a href='/'>Home</a></body></html>",
            )
        elif path == "/videos/sample-1":
            self._send_html(
                200,
                "<!doctype html><html><head><title>Sample Item</title></head><body><h1>Item Detail</h1></body></html>",
            )
        elif path == "/redirect-target":
            self._send_html(
                200,
                "<!doctype html><html><head><title>Landed OK</title></head><body><h1>Returned to Site</h1></body></html>",
            )
        elif path == "/challenge-home":
            html = """<!doctype html>
<html><head><title>Challenge Entry</title></head>
<body>
  <a data-short-link="exeio" href="/challenge-gate">Feeling Lucky</a>
</body></html>"""
            self._send_html(200, html)
        elif path == "/challenge-gate":
            html = """<!doctype html>
<html><head><title>Security Check</title></head>
<body>
  <h1>Please complete the security check</h1>
  <p>Verify you are human before continuing to the destination page.</p>
  <iframe src="https://challenges.cloudflare.com/turnstile/mock"></iframe>
</body></html>"""
            self._send_html(200, html)
        elif path == "/serp":
            html = """<!doctype html>
<html><head><title>Mock Search Results</title></head>
<body>
  <div class="result">
    <a href="http://127.0.0.1:__PORT__/page2">Mock Target Listing</a>
    <p>Organic search result pointing to our mock target domain.</p>
  </div>
</body></html>""".replace("__PORT__", str(self.server.server_port))
            self._send_html(200, html)
        else:
            self._send_html(404, "<!doctype html><html><body>Not found</body></html>")

    def _send_html(self, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def mock_qa_site() -> Iterator[str]:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _MockQaHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.fixture
def qa_test_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "qa-data"
    scripts_dir = tmp_path / "qa-scripts"
    fleet_dir = tmp_path / "qa-fleet"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    fleet_dir.mkdir(parents=True, exist_ok=True)

    storage = dataclasses.replace(
        init_storage(data_dir=data_dir, set_playwright_env=False),
        scripts_dir=scripts_dir,
    )
    yaml_path = tmp_path / "settings.yaml"
    env_path = tmp_path / ".env"
    yaml_path.write_text("ui:\n  bind_host: 127.0.0.1\n  port: 8780\n", encoding="utf-8")
    env_path.write_text(f"PRIVADO_FLEET_DIR={fleet_dir}\n", encoding="utf-8")

    async def _mock_docker_down(self, args, cwd=None, timeout_sec: float = 30.0):
        return 1, "", "docker stopped in qa test"

    monkeypatch.setattr(VpnFleet, "_run_exec", _mock_docker_down)

    settings = AppSettings(
        repo_root=tmp_path,
        storage=storage,
        settings_yaml_path=yaml_path,
        env_path=env_path,
    )
    return create_app(storage=storage, app_settings=settings), storage


def test_public_repo_hygiene_no_restricted_domains() -> None:
    """Ensure no adult domain names or prohibited terms appear in tracked app/test files."""
    import base64

    encoded_tokens = (
        b"ZnVsbHh4eA==",
        b"MXBvcm5odWI=",
        b"c2V4eXBybg==",
        b"b25seWZhbnM=",
        b"Y2hhdHVyYmF0ZQ==",
        b"Y2Ftc29kYQ==",
        b"ZmxpcnQ0ZnJlZQ==",
    )
    blocked_tokens = tuple(base64.b64decode(t).decode("ascii") for t in encoded_tokens)
    scan_dirs = [REPO_ROOT / "app", REPO_ROOT / "tests", REPO_ROOT / "run_ui.py"]
    hits: list[str] = []
    for entry in scan_dirs:
        files = [entry] if entry.is_file() else list(entry.rglob("*"))
        for f in files:
            if (
                not f.is_file()
                or "__pycache__" in f.parts
                or f.suffix.lower() in {".woff2", ".png", ".jpg", ".svg", ".pyc"}
            ):
                continue
            text = f.read_text(encoding="utf-8", errors="replace").lower()
            for tok in blocked_tokens:
                if tok in text:
                    hits.append(f"{f.relative_to(REPO_ROOT)}:{tok}")
    assert hits == [], f"Prohibited tokens found in public repo files: {hits}"


def test_qa_presets_and_targets_roundtrip(qa_test_app) -> None:
    app, _storage = qa_test_app
    with TestClient(app) as client:
        res = client.get("/api/qa-runs/presets")
        assert res.status_code == 200
        kinds = {p["kind"] for p in res.json()}
        assert kinds == {
            "full_qa_crawl",
            "shortlink_funnel",
            "own_domain_stealth",
            "visibility_report",
            "firefox_profile_crawl",
        }

        payload = QaTargetsConfig(
            site_codes={"alpha": "https://example.com"},
            own_domains=["https://example.com"],
            target_hostnames=["example.com"],
            default_keywords=["example keyword"],
            shortlink_selector='a[data-short-link="demo"]',
            shortlink_link_name="Go",
            shortlink_expected_domains=["example.com"],
        ).model_dump()
        put_res = client.put("/api/qa-runs/targets", json=payload)
        assert put_res.status_code == 200
        get_res = client.get("/api/qa-runs/targets")
        assert get_res.status_code == 200
        assert get_res.json()["site_codes"] == {"alpha": "https://example.com"}
        assert get_res.json()["default_keywords"] == ["example keyword"]


async def _wait_for_qa_run(client: httpx.AsyncClient, run_id: str, timeout: float = 45.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = await client.get(f"/api/qa-runs/{run_id}")
        assert r.status_code == 200
        data = r.json()
        if data["status"] not in {"queued", "running", "stopping"}:
            return data
        await asyncio.sleep(0.2)
    raise TimeoutError(f"QA run {run_id} did not finish within {timeout}s")


@pytest.mark.asyncio
async def test_all_five_qa_runs_execute_and_respect_challenge_gate(qa_test_app, mock_qa_site: str) -> None:
    app, _storage = qa_test_app
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8780") as client:
            # Seed local targets for the mock server
            t_res = await client.put(
                "/api/qa-runs/targets",
                json={
                    "site_codes": {"mock": mock_qa_site},
                    "own_domains": [mock_qa_site],
                    "target_hostnames": ["127.0.0.1"],
                    "default_keywords": ["mock keyword"],
                    "shortlink_selector": 'a[data-short-link="exeio"]',
                    "shortlink_link_name": "Feeling Lucky",
                    "shortlink_expected_domains": ["127.0.0.1"],
                },
            )
            assert t_res.status_code == 200

            # 1. full_qa_crawl
            r1 = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "full_qa_crawl",
                    "engine": "patchright",
                    "headless": True,
                    "proxy_mode": "direct",
                    "params": {"sites": mock_qa_site, "max_pages": 3, "max_depth": 2, "delay_ms": 0},
                },
            )
            assert r1.status_code == 200
            done1 = await _wait_for_qa_run(client, r1.json()["id"])
            assert done1["status"] == "completed", done1
            assert done1["summary"]["total_visited"] >= 1

            # 2a. shortlink_funnel (normal redirect)
            r2 = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "shortlink_funnel",
                    "engine": "patchright",
                    "headless": True,
                    "proxy_mode": "direct",
                    "params": {"target_url": mock_qa_site, "steps_count": 1, "use_per_worker_profiles": False},
                },
            )
            assert r2.status_code == 200
            done2 = await _wait_for_qa_run(client, r2.json()["id"])
            assert done2["status"] == "completed", done2
            assert done2["summary"]["steps_ok"] == 1

            # 2b. shortlink_funnel (challenge gate detected -> stops cleanly without bypassing)
            r2b = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "shortlink_funnel",
                    "engine": "patchright",
                    "headless": True,
                    "proxy_mode": "direct",
                    "params": {
                        "target_url": f"{mock_qa_site}/challenge-home",
                        "steps_count": 1,
                        "use_per_worker_profiles": False,
                    },
                },
            )
            assert r2b.status_code == 200
            done2b = await _wait_for_qa_run(client, r2b.json()["id"])
            assert done2b["status"] == "challenge_detected", done2b
            assert done2b["summary"]["challenge_detected"] is True

            # 3. own_domain_stealth
            r3 = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "own_domain_stealth",
                    "engine": "patchright",
                    "headless": True,
                    "proxy_mode": "direct",
                    "params": {"domains": mock_qa_site, "max_pages": 2, "max_depth": 2, "delay_ms": 0},
                },
            )
            assert r3.status_code == 200
            done3 = await _wait_for_qa_run(client, r3.json()["id"])
            assert done3["status"] == "completed", done3
            assert done3["summary"]["total_visited"] >= 1

            # 4. visibility_report (pointed at local mock SERP)
            r4 = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "visibility_report",
                    "engine": "patchright",
                    "headless": True,
                    "proxy_mode": "direct",
                    "params": {
                        "engines": "duckduckgo",
                        "keywords": "mock keyword",
                        "target_hostnames": "127.0.0.1",
                        "max_pages": 1,
                        "click_targets": True,
                        "capture_screenshots": False,
                        "engine_url_templates": {"duckduckgo": f"{mock_qa_site}/serp?q={{keyword}}&p={{page}}"},
                    },
                },
            )
            assert r4.status_code == 200
            done4 = await _wait_for_qa_run(client, r4.json()["id"])
            assert done4["status"] == "completed", done4
            arts4 = (await client.get(f"/api/qa-runs/{done4['id']}/artifacts")).json()
            art_names = {a["name"] for a in arts4}
            assert any(n.endswith("report.md") for n in art_names)
            assert any(n.endswith("report.json") for n in art_names)

            # Traversal guard check on artifact endpoint
            trav = await client.get(f"/api/qa-runs/{done4['id']}/artifacts/..%2F..%2Fsettings.yaml")
            assert trav.status_code in {400, 404}

            # 5. firefox_profile_crawl (headless Camoufox / Firefox stealth engine)
            r5 = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "firefox_profile_crawl",
                    "engine": "camoufox",
                    "headless": True,
                    "proxy_mode": "direct",
                    "params": {
                        "start_url": mock_qa_site,
                        "max_pages": 2,
                        "max_depth": 2,
                        "delay_ms": 0,
                        "clone_desktop_firefox_profile": False,
                    },
                },
            )
            assert r5.status_code == 200
            done5 = await _wait_for_qa_run(client, r5.json()["id"], timeout=60.0)
            assert done5["status"] == "completed", done5
            assert done5["summary"]["visited_count"] >= 1

            # 6. Continuous loop start + stop
            r6 = await client.post(
                "/api/qa-runs/start",
                json={
                    "kind": "own_domain_stealth",
                    "engine": "patchright",
                    "headless": True,
                    "proxy_mode": "direct",
                    "loop_enabled": True,
                    "loop_interval_sec": 300,
                    "params": {"domains": mock_qa_site, "max_pages": 1, "delay_ms": 0},
                },
            )
            assert r6.status_code == 200
            run6_id = r6.json()["id"]
            await asyncio.sleep(0.3)
            stop_res = await client.post(f"/api/qa-runs/{run6_id}/stop")
            assert stop_res.status_code == 200
            assert stop_res.json()["status"] in {"cancelled", "completed", "stopping"}
