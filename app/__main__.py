"""Module launcher and CLI entrypoint for the automation-suite operational UI & API server."""

from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time
import webbrowser
from typing import Optional

import httpx
import uvicorn

from app.config import ALLOWED_BIND_HOSTS, AppSettings, validate_bind_host
from app.server import create_app
from app.storage import init_storage


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="automation-suite",
        description="Launch the automation-suite FastAPI UI and control server.",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Listening IP address (strictly 127.0.0.1 or 100.71.101.21).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Listening TCP port (default: 8780).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the UI in the default web browser once listening.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Boot server, verify /api/health returns 200 OK and socket bind host is allowed, then exit.",
    )
    return parser


def _resolve_bind_params(host_arg: Optional[str], port_arg: Optional[int]) -> tuple[str, int]:
    storage = init_storage()
    settings = AppSettings(storage=storage)
    cfg = settings.get_unmasked_config()

    raw_host = host_arg if host_arg is not None else cfg.ui.bind_host
    validated_host = validate_bind_host(raw_host)

    raw_port = port_arg if port_arg is not None else cfg.ui.port
    port = int(raw_port)
    if port < 0 or port > 65535:
        raise ValueError(f"Invalid TCP port: {port}")
    return validated_host, port


async def _run_health_check(host: str, port: int) -> int:
    app = create_app()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    try:
        deadline = time.monotonic() + 15.0
        while not server.started:
            if serve_task.done():
                exc = serve_task.exception()
                raise RuntimeError(f"Server failed to start: {exc}")
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for server startup during --check.")
            await asyncio.sleep(0.05)

        bound_port = port
        for srv in getattr(server, "servers", []) or []:
            for sock in getattr(srv, "sockets", []) or []:
                sockname = sock.getsockname()
                bound_ip = str(sockname[0])
                bound_port = int(sockname[1])
                if bound_ip not in ALLOWED_BIND_HOSTS:
                    raise RuntimeError(
                        f"Socket bound to forbidden address {bound_ip!r}; expected {sorted(ALLOWED_BIND_HOSTS)}."
                    )

        health_url = f"http://{host}:{bound_port}/api/health"
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(health_url)
            if resp.status_code != 200:
                raise RuntimeError(f"Health check returned HTTP {resp.status_code}: {resp.text}")
            body = resp.json()
            if body.get("status") != "ok":
                raise RuntimeError(f"Unexpected health payload: {body}")

        print(f"OK: automation-suite healthy at {health_url} (bind={host}:{bound_port})")
        return 0
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=10.0)
        except asyncio.TimeoutError:
            serve_task.cancel()
        except Exception:
            pass


def _open_browser_later(url: str) -> None:
    def _worker() -> None:
        time.sleep(0.8)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        host, port = _resolve_bind_params(args.host, args.port)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.check:
        try:
            return asyncio.run(_run_health_check(host, port))
        except Exception as exc:
            print(f"Health check failed: {exc}", file=sys.stderr)
            return 1

    if port == 0:
        port = 8780

    if args.open:
        _open_browser_later(f"http://{host}:{port}/")

    uvicorn.run(
        "app.server:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
