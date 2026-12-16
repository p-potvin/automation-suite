"""Shared pytest fixtures with isolated temp storage/DB and a local 127.0.0.1 HTTP test server."""

from __future__ import annotations

import json
import sys
import threading
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
import pytest_asyncio

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import AppSettings
from app.db import DatabaseManager
from app.storage import StoragePaths, init_storage


@pytest.fixture(autouse=True)
def _isolate_data_dir_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep all tests isolated from live E:\\automation-suite-data unless explicitly overridden."""
    isolated_root = tmp_path / "automation-suite-data"
    monkeypatch.setenv("AUTOMATION_DATA_DIR", str(isolated_root))
    return isolated_root


@pytest.fixture
def isolated_storage(tmp_path: Path) -> StoragePaths:
    """Create isolated StoragePaths inside tmp_path without touching live directories."""
    data_root = tmp_path / "storage-data"
    return init_storage(data_dir=data_root, set_playwright_env=False)


@pytest_asyncio.fixture
async def isolated_db(isolated_storage: StoragePaths) -> Iterator[DatabaseManager]:
    """Yield an initialized WAL-mode DatabaseManager backed by an isolated temp SQLite file."""
    db = DatabaseManager(isolated_storage.db_path)
    await db.init_db()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
def isolated_settings(
    tmp_path: Path,
    isolated_storage: StoragePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> AppSettings:
    """Provide AppSettings backed by isolated temp YAML/.env files and clean env vars."""
    for key in (
        "AUTOMATION_UI_HOST",
        "AUTOMATION_UI_PORT",
        "MAX_CONCURRENT_SESSIONS",
        "STEALTH_PROVIDER",
        "STEALTH_HEADLESS",
        "KAMELEO_API_URL",
        "KAMELEO_API_TOKEN",
        "MULTILOGIN_API_KEY",
        "IPOASIS_API_KEY",
        "IPOASIS_COUNTRY",
        "TOR_CONTROL_HOST",
        "TOR_CONTROL_PORT",
        "TOR_SOCKS_START_PORT",
        "TOR_SOCKS_PORT_COUNT",
        "PROXY_URL",
        "PRIVADO_FLEET_DIR",
    ):
        monkeypatch.delenv(key, raising=False)

    yaml_path = tmp_path / "settings.yaml"
    env_path = tmp_path / ".env"
    yaml_path.write_text("ui:\n  bind_host: 127.0.0.1\n  port: 8780\n", encoding="utf-8")
    env_path.write_text("", encoding="utf-8")

    return AppSettings(
        repo_root=tmp_path,
        storage=isolated_storage,
        settings_yaml_path=yaml_path,
        env_path=env_path,
    )


@dataclass(frozen=True)
class LocalTestServer:
    host: str
    port: int
    base_url: str

    def url(self, path: str = "/") -> str:
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"


class _TestHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str = "text/html; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Test-Server", "automation-suite")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in {"/", "/index.html"}:
            error_script = ""
            if query.get("error") == ["1"]:
                error_script = (
                    "console.error('test-page:error');"
                    "setTimeout(() => { throw new Error('test-page:uncaught'); }, 10);"
                )
            html = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Automation Suite Local Target</title></head>
<body>
  <h1>Automation Suite Local Target</h1>
  <a id="download-link" href="/download/sample-report.txt" download="sample-report.txt">Download Sample</a>
  <a id="headers-link" href="/headers">Inspect Headers</a>
  <script>
    console.log('test-page:ready');
    console.warn('test-page:warn');
    {error_script}
  </script>
</body>
</html>"""
            self._send(200, html.encode("utf-8"))
            return

        if path.startswith("/download/"):
            raw_name = path[len("/download/") :] or "sample-report.txt"
            filename = urllib.parse.unquote(raw_name).replace('"', "")
            payload = f"automation-suite-download:{filename}\n".encode("utf-8")
            self._send(
                200,
                payload,
                content_type="text/plain; charset=utf-8",
                extra_headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "X-Download-Filename": filename,
                },
            )
            return

        if path == "/headers":
            headers_dict = {k.lower(): v for k, v in self.headers.items()}
            payload = json.dumps({"path": path, "headers": headers_dict}).encode("utf-8")
            self._send(
                200,
                payload,
                content_type="application/json; charset=utf-8",
                extra_headers={"X-Custom-Echo": "true"},
            )
            return

        if path.startswith("/status/"):
            code_str = path[len("/status/") :].split("/")[0]
            try:
                code = max(100, min(599, int(code_str)))
            except ValueError:
                code = 400
            payload = json.dumps({"status": code}).encode("utf-8")
            self._send(code, payload, content_type="application/json; charset=utf-8")
            return

        self._send(404, b"Not Found", content_type="text/plain; charset=utf-8")


@pytest.fixture
def local_test_server() -> Iterator[LocalTestServer]:
    """Start a local 127.0.0.1 HTTP server serving HTML, console logs, downloads, and headers."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TestHttpHandler)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield LocalTestServer(host=host, port=port, base_url=f"http://{host}:{port}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
