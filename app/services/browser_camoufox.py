"""Camoufox (Firefox stealth equivalent) adapter supporting direct and Playwright WS attach modes."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Optional, Union

from app.config import validate_bind_host
from app.models import AppConfigModel, RunningBrowserHandle, ScreenshotRecord
from app.services.browser_patchright import (
    _ensure_playwright_browsers_path,
    _normalize_playwright_cookies,
    _proxy_url_to_playwright,
    find_free_cdp_port,
)
from app.services.capture_collector import CaptureCollector
from app.storage import (
    StoragePaths,
    get_session_artifact_dir,
    init_storage,
    safe_join,
    sanitize_filename,
)

log = logging.getLogger(__name__)


def _is_valid_public_exit_ip(ip_str: Optional[str]) -> bool:
    if not ip_str:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str.strip())
        return not (ip_obj.is_loopback or ip_obj.is_unspecified)
    except ValueError:
        return False


def _resolve_camoufox_headless(cfg: AppConfigModel) -> Union[bool, str]:
    if cfg.browser.virtual_display:
        if sys.platform.startswith("linux"):
            return "virtual"
        log.info("virtual_display=True requested on %s; using headless=True", sys.platform)
        return True
    return bool(cfg.browser.headless)


class BrowserCamoufoxAdapter:
    """Adapter managing a Camoufox stealth Firefox session (direct or Playwright WS)."""

    def __init__(
        self,
        storage: Optional[StoragePaths] = None,
        capture_collector: Optional[CaptureCollector] = None,
    ) -> None:
        self.storage = storage or init_storage()
        self.capture_collector = capture_collector
        self._handle: Optional[RunningBrowserHandle] = None
        self._camoufox_cm: Any = None
        self._closed = False

    def set_capture_collector(self, collector: Optional[CaptureCollector]) -> None:
        self.capture_collector = collector

    def _resolve_geoip_arg(
        self,
        cfg: AppConfigModel,
        proxy_url: Optional[str],
        resolved_exit_ip: Optional[str],
    ) -> Union[str, bool]:
        # Never pass geoip=True with a loopback ProxyRouter URL (127.0.0.1);
        # pass explicit resolved_exit_ip when available, otherwise False.
        if cfg.stealth.camoufox_geoip and _is_valid_public_exit_ip(resolved_exit_ip):
            return str(resolved_exit_ip).strip()
        if proxy_url:
            return False
        return False

    def _build_launch_kwargs(
        self,
        cfg: AppConfigModel,
        proxy_url: Optional[str],
        resolved_exit_ip: Optional[str],
    ) -> dict[str, Any]:
        browser_cfg = cfg.browser
        stealth_cfg = cfg.stealth

        headless_arg = _resolve_camoufox_headless(cfg)
        geoip_arg = self._resolve_geoip_arg(cfg, proxy_url, resolved_exit_ip)
        proxy_dict = _proxy_url_to_playwright(proxy_url)

        kwargs: dict[str, Any] = {
            "headless": headless_arg,
            "block_webrtc": bool(stealth_cfg.webrtc_disabled),
            "humanize": bool(stealth_cfg.camoufox_humanize and stealth_cfg.humanizer_enabled),
            "geoip": geoip_arg,
            "locale": browser_cfg.locale or "en-US",
            "window": (int(browser_cfg.viewport_width), int(browser_cfg.viewport_height)),
            "i_know_what_im_doing": True,
        }
        if proxy_dict is not None:
            kwargs["proxy"] = proxy_dict

        user_prefs: dict[str, Any] = {}
        if stealth_cfg.webrtc_disabled:
            user_prefs["media.peerconnection.enabled"] = False
        if browser_cfg.timezone and geoip_arg is False:
            # TZ env is handled via env/context timezone_id as well
            kwargs.setdefault("env", {})["TZ"] = browser_cfg.timezone
        if user_prefs:
            kwargs["firefox_user_prefs"] = user_prefs

        return kwargs

    async def launch(
        self,
        session_id: str,
        cfg: AppConfigModel,
        profile_dir: Optional[Path] = None,
        proxy_url: Optional[str] = None,
        cookies: Optional[list[dict[str, Any]]] = None,
        resolved_exit_ip: Optional[str] = None,
    ) -> RunningBrowserHandle:
        _ensure_playwright_browsers_path(self.storage)
        effective_mode = "ws" if cfg.browser.launch_mode in {"ws", "cdp"} else "direct"
        if effective_mode == "ws":
            return await self._launch_ws(
                session_id=session_id,
                cfg=cfg,
                profile_dir=profile_dir,
                proxy_url=proxy_url,
                cookies=cookies or [],
                resolved_exit_ip=resolved_exit_ip,
            )
        return await self._launch_direct(
            session_id=session_id,
            cfg=cfg,
            profile_dir=profile_dir,
            proxy_url=proxy_url,
            cookies=cookies or [],
            resolved_exit_ip=resolved_exit_ip,
        )

    async def _launch_direct(
        self,
        session_id: str,
        cfg: AppConfigModel,
        profile_dir: Optional[Path],
        proxy_url: Optional[str],
        cookies: list[dict[str, Any]],
        resolved_exit_ip: Optional[str],
    ) -> RunningBrowserHandle:
        from camoufox.async_api import AsyncCamoufox

        browser_cfg = cfg.browser
        stealth_cfg = cfg.stealth
        launch_kwargs = self._build_launch_kwargs(cfg, proxy_url, resolved_exit_ip)

        if profile_dir is not None:
            profile_path = Path(profile_dir).resolve()
            profile_path.mkdir(parents=True, exist_ok=True)
            launch_kwargs["persistent_context"] = True
            launch_kwargs["user_data_dir"] = str(profile_path)
            launch_kwargs["accept_downloads"] = True
            launch_kwargs["ignore_https_errors"] = bool(stealth_cfg.ignore_https_errors)
            launch_kwargs["viewport"] = {
                "width": int(browser_cfg.viewport_width),
                "height": int(browser_cfg.viewport_height),
            }
            if browser_cfg.timezone:
                launch_kwargs["timezone_id"] = browser_cfg.timezone
            if browser_cfg.user_agent:
                launch_kwargs["user_agent"] = browser_cfg.user_agent
        else:
            launch_kwargs["persistent_context"] = False

        cm = AsyncCamoufox(**launch_kwargs)
        entered = await cm.__aenter__()
        browser = None
        context = None

        try:
            if profile_dir is not None:
                context = entered
                browser = getattr(context, "browser", None)
            else:
                browser = entered
                ctx_opts: dict[str, Any] = {
                    "viewport": {
                        "width": int(browser_cfg.viewport_width),
                        "height": int(browser_cfg.viewport_height),
                    },
                    "locale": browser_cfg.locale or "en-US",
                    "accept_downloads": True,
                    "ignore_https_errors": bool(stealth_cfg.ignore_https_errors),
                }
                if browser_cfg.timezone:
                    ctx_opts["timezone_id"] = browser_cfg.timezone
                if browser_cfg.user_agent:
                    ctx_opts["user_agent"] = browser_cfg.user_agent
                context = await browser.new_context(**ctx_opts)

            if stealth_cfg.enabled and stealth_cfg.init_script and stealth_cfg.init_script.strip():
                await context.add_init_script(stealth_cfg.init_script.strip())

            if cookies:
                await self._inject_cookies_into_context(context, cookies)

            page = context.pages[0] if context.pages else await context.new_page()

            self._closed = False
            self._camoufox_cm = cm
            handle = RunningBrowserHandle(
                session_id=session_id,
                engine="camoufox",
                launch_mode="direct",
                headless=bool(browser_cfg.headless),
                context=context,
                browser=browser,
                page=page,
                playwright=None,
                cdp_endpoint=None,
                ws_endpoint=None,
                endpoint_label=None,
                close_fn=self.close,
            )
            self._handle = handle
            return handle
        except Exception:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass
            raise

    async def _launch_ws(
        self,
        session_id: str,
        cfg: AppConfigModel,
        profile_dir: Optional[Path],
        proxy_url: Optional[str],
        cookies: list[dict[str, Any]],
        resolved_exit_ip: Optional[str],
    ) -> RunningBrowserHandle:
        from camoufox.utils import launch_options as build_camoufox_launch_options
        from playwright.async_api import async_playwright

        browser_cfg = cfg.browser
        stealth_cfg = cfg.stealth
        bind_host = validate_bind_host(browser_cfg.cdp_bind_host)
        ws_port = find_free_cdp_port(bind_host, browser_cfg.cdp_port)

        base_kwargs = self._build_launch_kwargs(cfg, proxy_url, resolved_exit_ip)
        # launch_options expects boolean headless (virtual_display handled in _resolve_camoufox_headless)
        if base_kwargs.get("headless") == "virtual":
            base_kwargs["headless"] = True
        camou_opts = await asyncio.get_running_loop().run_in_executor(
            None, lambda: build_camoufox_launch_options(**base_kwargs)
        )

        server_cfg: dict[str, Any] = {
            "host": bind_host,
            "port": ws_port,
            "_sharedBrowser": True,
            "headless": bool(camou_opts.get("headless", bool(browser_cfg.headless))),
            "executablePath": str(camou_opts["executable_path"]),
            "args": list(camou_opts.get("args") or []),
            "env": {str(k): str(v) for k, v in (camou_opts.get("env") or {}).items()},
            "firefoxUserPrefs": dict(camou_opts.get("firefox_user_prefs") or {}),
        }
        if camou_opts.get("proxy"):
            server_cfg["proxy"] = camou_opts["proxy"]
        if profile_dir is not None:
            profile_path = Path(profile_dir).resolve()
            profile_path.mkdir(parents=True, exist_ok=True)
            server_cfg["_userDataDir"] = str(profile_path)

        self.storage.tmp_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = safe_join(self.storage.tmp_dir, f"camoufox_ws_{session_id}.json")
        cfg_path.write_text(json.dumps(server_cfg), encoding="utf-8")

        proc: Optional[asyncio.subprocess.Process] = None
        playwright = None
        browser = None
        context = None

        try:
            launch_cmd, launch_env = self._build_ws_server_command(cfg_path)
            proc = await asyncio.create_subprocess_exec(
                *launch_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=launch_env,
            )

            try:
                ws_endpoint = await self._read_ws_endpoint(proc, timeout_sec=25.0)
            except Exception:
                await self._terminate_process(proc)
                raise
        finally:
            try:
                cfg_path.unlink(missing_ok=True)
            except Exception:
                pass

        try:
            playwright = await async_playwright().start()
            browser = await playwright.firefox.connect(ws_endpoint)

            if profile_dir is not None and browser.contexts:
                context = browser.contexts[0]
            else:
                ctx_opts: dict[str, Any] = {
                    "viewport": {
                        "width": int(browser_cfg.viewport_width),
                        "height": int(browser_cfg.viewport_height),
                    },
                    "locale": browser_cfg.locale or "en-US",
                    "accept_downloads": True,
                    "ignore_https_errors": bool(stealth_cfg.ignore_https_errors),
                }
                if browser_cfg.timezone:
                    ctx_opts["timezone_id"] = browser_cfg.timezone
                if browser_cfg.user_agent:
                    ctx_opts["user_agent"] = browser_cfg.user_agent
                context = await browser.new_context(**ctx_opts)

            if stealth_cfg.enabled and stealth_cfg.init_script and stealth_cfg.init_script.strip():
                await context.add_init_script(stealth_cfg.init_script.strip())

            if cookies:
                await self._inject_cookies_into_context(context, cookies)

            page = context.pages[0] if context.pages else await context.new_page()

            self._closed = False
            self._camoufox_cm = None
            handle = RunningBrowserHandle(
                session_id=session_id,
                engine="camoufox",
                launch_mode="ws",
                headless=bool(browser_cfg.headless),
                context=context,
                browser=browser,
                page=page,
                playwright=playwright,
                cdp_endpoint=None,
                ws_endpoint=ws_endpoint,
                endpoint_label="Playwright WS",
                server_process=proc,
                close_fn=self.close,
            )
            self._handle = handle
            return handle
        except Exception:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass
            if playwright is not None:
                try:
                    await playwright.stop()
                except Exception:
                    pass
            if proc is not None and proc.returncode is None:
                await self._terminate_process(proc)
            raise

    async def _read_ws_endpoint(
        self,
        proc: asyncio.subprocess.Process,
        timeout_sec: float = 25.0,
    ) -> str:
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout_sec
        stderr_lines: list[str] = []

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                stderr_lines.append(line.decode("utf-8", errors="replace").strip())

        stderr_task = asyncio.create_task(_drain_stderr())
        try:
            while time.monotonic() < deadline:
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError as exc:
                    raise RuntimeError(
                        "Timed out waiting for Camoufox Playwright WS server endpoint."
                    ) from exc
                if not line_b:
                    await asyncio.sleep(0.05)
                    err_text = " | ".join(stderr_lines[-5:])
                    raise RuntimeError(
                        f"Camoufox WS server exited prematurely ({proc.returncode}): {err_text}"
                    )
                text = line_b.decode("utf-8", errors="replace").strip()
                if text.startswith("ws://") or text.startswith("wss://"):
                    return text
            raise RuntimeError("Camoufox WS server did not emit a ws:// endpoint.")
        finally:
            stderr_task.cancel()
            try:
                await stderr_task
            except asyncio.CancelledError:
                pass

    def _build_ws_server_command(self, cfg_path: Path) -> tuple[list[str], dict[str, str]]:
        """Prefer Playwright's node driver directly to avoid an intermediate python.exe wrapper."""
        try:
            from playwright._impl._driver import compute_driver_executable, get_driver_env

            node_exe, cli_js = compute_driver_executable()
            if Path(node_exe).exists() and Path(cli_js).exists():
                return (
                    [node_exe, cli_js, "launch-server", "--browser", "firefox", "--config", str(cfg_path)],
                    get_driver_env(),
                )
        except Exception as exc:
            log.debug("Falling back to python -m playwright launch-server (%s)", exc)

        return (
            [sys.executable, "-m", "playwright", "launch-server", "--browser", "firefox", "--config", str(cfg_path)],
            os.environ.copy(),
        )

    async def _terminate_process(self, proc: asyncio.subprocess.Process) -> None:
        try:
            if proc.returncode is None:
                if os.name == "nt" and getattr(proc, "pid", None):
                    try:
                        await asyncio.to_thread(
                            subprocess.run,
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            capture_output=True,
                            check=False,
                        )
                        await asyncio.wait_for(proc.wait(), timeout=4.0)
                    except Exception:
                        pass
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=4.0)
                    except Exception:
                        try:
                            proc.kill()
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except Exception:
                            pass
        finally:
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass

    async def _inject_cookies_into_context(
        self,
        context: Any,
        cookies: list[dict[str, Any]],
    ) -> None:
        normalized = _normalize_playwright_cookies(cookies)
        if not normalized:
            return
        try:
            await context.add_cookies(normalized)
        except Exception as exc:
            log.warning("Camoufox batch add_cookies failed (%s); trying per-cookie fallback", exc)
            for cookie in normalized:
                try:
                    await context.add_cookies([cookie])
                except Exception as item_exc:
                    log.debug("Skipped invalid cookie %s: %s", cookie.get("name"), item_exc)

    async def inject_cookies(self, cookies: list[dict[str, Any]]) -> None:
        if self._handle is None or self._handle.context is None:
            raise RuntimeError("Camoufox context is not active.")
        await self._inject_cookies_into_context(self._handle.context, cookies)

    async def extract_cookies(self) -> list[dict[str, Any]]:
        if self._handle is None or self._handle.context is None:
            return []
        try:
            cookies = await self._handle.context.cookies()
            return list(cookies) if isinstance(cookies, list) else []
        except Exception as exc:
            log.debug("Failed extracting Camoufox cookies: %s", exc)
            return []

    async def take_screenshot(self, full_page: bool = False) -> ScreenshotRecord:
        if self._handle is None or self._handle.context is None:
            raise RuntimeError("Camoufox session is not active.")
        if self.capture_collector is not None:
            rec = await self.capture_collector.take_screenshot(
                page=self._handle.page,
                full_page=full_page,
                reason="manual",
            )
            if rec is not None:
                return rec
            raise RuntimeError("Browser page closed before screenshot could be captured.")

        page = self._handle.page
        if page is None or page.is_closed():
            pages = list(getattr(self._handle.context, "pages", []) or [])
            page = next((p for p in reversed(pages) if not p.is_closed()), None)
        if page is None:
            raise RuntimeError("No open page available for screenshot.")

        shots_dir = get_session_artifact_dir(self.storage, self._handle.session_id, "screenshots")
        shot_id = uuid.uuid4().hex[:12]
        now = int(time.time())
        filename = sanitize_filename(f"shot_{now}_{shot_id}.png")
        dest_path = shots_dir / filename
        page_url = str(getattr(page, "url", "") or "") or None
        await page.screenshot(path=str(dest_path), full_page=bool(full_page))
        size_bytes = dest_path.stat().st_size if dest_path.exists() else 0
        url_path = (
            f"/api/artifacts/file?session_id={urllib.parse.quote(self._handle.session_id)}"
            f"&kind=screenshots&filename={urllib.parse.quote(filename)}"
        )
        return ScreenshotRecord(
            id=shot_id,
            session_id=self._handle.session_id,
            ts=now,
            filename=filename,
            url_path=url_path,
            page_url=page_url,
            full_page=bool(full_page),
            reason="manual",
            size_bytes=size_bytes,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        handle = self._handle
        cm = self._camoufox_cm
        self._handle = None
        self._camoufox_cm = None

        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
            except Exception as exc:
                log.debug("Error closing AsyncCamoufox context manager: %s", exc)
            return

        if handle is None:
            return

        if handle.context is not None:
            try:
                await handle.context.close()
            except Exception as exc:
                log.debug("Error closing Camoufox WS context: %s", exc)
        if handle.browser is not None:
            try:
                await handle.browser.close()
            except Exception as exc:
                log.debug("Error closing Camoufox WS browser: %s", exc)
        if handle.playwright is not None:
            try:
                await handle.playwright.stop()
            except Exception as exc:
                log.debug("Error stopping Camoufox WS playwright: %s", exc)
        if handle.server_process is not None:
            await self._terminate_process(handle.server_process)


__all__ = ["BrowserCamoufoxAdapter"]
