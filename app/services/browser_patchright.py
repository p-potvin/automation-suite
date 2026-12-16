"""Patchright (Chromium) stealth browser adapter supporting direct and CDP attach modes."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx

from app.config import validate_bind_host
from app.models import AppConfigModel, RunningBrowserHandle, ScreenshotRecord
from app.services.capture_collector import CaptureCollector
from app.storage import StoragePaths, get_session_artifact_dir, init_storage, sanitize_filename
from stealth_browser import STEALTH_INIT_SCRIPT, STEALTH_LAUNCH_ARGS

log = logging.getLogger(__name__)

CDP_PORT_MIN = 9222
CDP_PORT_MAX = 9299


def _is_port_free(host: str, port: int) -> bool:
    p = int(port)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.15)
        if probe.connect_ex((host, p)) == 0:
            return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        elif os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, p))
            return True
        except OSError:
            return False


def find_free_cdp_port(bind_host: str, preferred_port: int = CDP_PORT_MIN) -> int:
    host = validate_bind_host(bind_host)
    port = int(preferred_port)
    if _is_port_free(host, port):
        return port
    for candidate in range(CDP_PORT_MIN, CDP_PORT_MAX + 1):
        if _is_port_free(host, candidate):
            return candidate
    raise RuntimeError(
        f"No free CDP port available on {host} in range {CDP_PORT_MIN}..{CDP_PORT_MAX}."
    )


def _proxy_url_to_playwright(proxy_url: Optional[str]) -> Optional[dict[str, str]]:
    if not proxy_url:
        return None
    parsed = urllib.parse.urlparse(proxy_url)
    if not parsed.scheme or not parsed.hostname or not parsed.port:
        return {"server": proxy_url}
    cfg: dict[str, str] = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        cfg["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        cfg["password"] = urllib.parse.unquote(parsed.password)
    return cfg


def _normalize_playwright_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw in cookies or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        domain = str(raw.get("domain") or "").strip()
        if not name or not domain:
            continue
        entry: dict[str, Any] = {
            "name": name,
            "value": str(raw.get("value") or ""),
            "domain": domain,
            "path": str(raw.get("path") or "/"),
            "httpOnly": bool(raw.get("httpOnly", raw.get("http_only", False))),
            "secure": bool(raw.get("secure", False)),
        }
        same_site = raw.get("sameSite", raw.get("same_site"))
        if same_site in {"Strict", "Lax", "None"}:
            entry["sameSite"] = same_site
        expires = raw.get("expires")
        if expires is not None:
            try:
                exp_val = float(expires)
                if exp_val > 0:
                    entry["expires"] = exp_val
            except (TypeError, ValueError):
                pass
        normalized.append(entry)
    return normalized


def _ensure_playwright_browsers_path(storage: StoragePaths) -> None:
    current = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if current and Path(current).exists() and any(Path(current).iterdir()):
        return
    if storage.browsers_dir.exists() and any(storage.browsers_dir.iterdir()):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(storage.browsers_dir)
        return
    canonical = Path(r"E:\automation-suite-data\browsers")
    if canonical.exists() and any(canonical.iterdir()):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(canonical)
        return
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(storage.browsers_dir))


class BrowserPatchrightAdapter:
    """Adapter managing a Patchright Chromium browser session (direct or CDP)."""

    def __init__(
        self,
        storage: Optional[StoragePaths] = None,
        capture_collector: Optional[CaptureCollector] = None,
    ) -> None:
        self.storage = storage or init_storage()
        self.capture_collector = capture_collector
        self._handle: Optional[RunningBrowserHandle] = None
        self._closed = False

    def set_capture_collector(self, collector: Optional[CaptureCollector]) -> None:
        self.capture_collector = collector

    async def _resolve_cdp_ws_endpoint(
        self,
        bind_host: str,
        port: int,
        timeout_sec: float = 8.0,
    ) -> tuple[str, Optional[str]]:
        cdp_base = f"http://{bind_host}:{port}"
        version_url = f"{cdp_base}/json/version"
        deadline = time.monotonic() + timeout_sec
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    resp = await client.get(version_url)
                    if resp.status_code == 200:
                        data = resp.json()
                        ws_url = str(data.get("webSocketDebuggerUrl") or "").strip() or None
                        return cdp_base, ws_url
                except Exception:
                    pass
                await asyncio.sleep(0.2)
        return cdp_base, None

    def _build_init_script(self, cfg: AppConfigModel) -> Optional[str]:
        parts: list[str] = []
        if cfg.stealth.enabled:
            parts.append(STEALTH_INIT_SCRIPT.strip())
        if cfg.stealth.init_script and cfg.stealth.init_script.strip():
            parts.append(cfg.stealth.init_script.strip())
        if not parts:
            return None
        return "\n\n".join(parts)

    async def launch(
        self,
        session_id: str,
        cfg: AppConfigModel,
        profile_dir: Optional[Path] = None,
        proxy_url: Optional[str] = None,
        cookies: Optional[list[dict[str, Any]]] = None,
    ) -> RunningBrowserHandle:
        _ensure_playwright_browsers_path(self.storage)
        from patchright.async_api import async_playwright

        browser_cfg = cfg.browser
        stealth_cfg = cfg.stealth
        launch_mode = "cdp" if browser_cfg.launch_mode == "cdp" else "direct"

        args: list[str] = []
        if stealth_cfg.enabled:
            args.extend(STEALTH_LAUNCH_ARGS)
        if stealth_cfg.webrtc_disabled:
            args.append("--webrtc-ip-handling-policy=disable_non_proxied_udp")

        cdp_bind_host: Optional[str] = None
        cdp_port: Optional[int] = None
        if launch_mode == "cdp":
            cdp_bind_host = validate_bind_host(browser_cfg.cdp_bind_host)
            cdp_port = find_free_cdp_port(cdp_bind_host, browser_cfg.cdp_port)
            args.append(f"--remote-debugging-address={cdp_bind_host}")
            args.append(f"--remote-debugging-port={cdp_port}")

        proxy_dict = _proxy_url_to_playwright(proxy_url)

        common_ctx_opts: dict[str, Any] = {
            "viewport": {
                "width": int(browser_cfg.viewport_width),
                "height": int(browser_cfg.viewport_height),
            },
            "locale": browser_cfg.locale or "en-US",
            "accept_downloads": True,
            "ignore_https_errors": bool(stealth_cfg.ignore_https_errors),
        }
        if browser_cfg.timezone:
            common_ctx_opts["timezone_id"] = browser_cfg.timezone
        if browser_cfg.user_agent:
            common_ctx_opts["user_agent"] = browser_cfg.user_agent
        if proxy_dict is not None:
            common_ctx_opts["proxy"] = proxy_dict

        launch_kwargs: dict[str, Any] = {
            "headless": bool(browser_cfg.headless),
            "args": args,
        }
        if stealth_cfg.enabled:
            launch_kwargs["ignore_default_args"] = ["--enable-automation"]
        if browser_cfg.channel in {"chrome", "msedge"}:
            launch_kwargs["channel"] = browser_cfg.channel

        playwright = await async_playwright().start()
        browser = None
        context = None
        page = None

        try:
            if profile_dir is not None:
                profile_path = Path(profile_dir).resolve()
                profile_path.mkdir(parents=True, exist_ok=True)
                try:
                    context = await playwright.chromium.launch_persistent_context(
                        str(profile_path),
                        **launch_kwargs,
                        **common_ctx_opts,
                    )
                except Exception as exc:
                    if browser_cfg.channel in {"chrome", "msedge"} and "executable" in str(exc).lower():
                        raise RuntimeError(
                            f"Browser channel '{browser_cfg.channel}' is not available on this host "
                            f"({exc}). Switch channel to 'chromium' or install {browser_cfg.channel}."
                        ) from exc
                    raise
                browser = getattr(context, "browser", None)
            else:
                if proxy_dict is not None:
                    launch_kwargs["proxy"] = proxy_dict
                try:
                    browser = await playwright.chromium.launch(**launch_kwargs)
                except Exception as exc:
                    if browser_cfg.channel in {"chrome", "msedge"} and "executable" in str(exc).lower():
                        raise RuntimeError(
                            f"Browser channel '{browser_cfg.channel}' is not available on this host "
                            f"({exc}). Switch channel to 'chromium' or install {browser_cfg.channel}."
                        ) from exc
                    raise
                context = await browser.new_context(**common_ctx_opts)

            init_script = self._build_init_script(cfg)
            if init_script:
                await context.add_init_script(init_script)

            if cookies:
                await self._inject_cookies_into_context(context, cookies)

            page = context.pages[0] if context.pages else await context.new_page()

            cdp_endpoint: Optional[str] = None
            ws_endpoint: Optional[str] = None
            endpoint_label: Optional[str] = None
            if launch_mode == "cdp" and cdp_bind_host is not None and cdp_port is not None:
                cdp_endpoint, ws_endpoint = await self._resolve_cdp_ws_endpoint(
                    cdp_bind_host, cdp_port
                )
                endpoint_label = "CDP"

            self._closed = False
            handle = RunningBrowserHandle(
                session_id=session_id,
                engine="patchright",
                launch_mode=launch_mode,
                headless=bool(browser_cfg.headless),
                context=context,
                browser=browser,
                page=page,
                playwright=playwright,
                cdp_endpoint=cdp_endpoint,
                ws_endpoint=ws_endpoint,
                endpoint_label=endpoint_label,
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
            try:
                await playwright.stop()
            except Exception:
                pass
            raise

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
            log.warning("Batch add_cookies failed (%s); trying per-cookie fallback", exc)
            for cookie in normalized:
                try:
                    await context.add_cookies([cookie])
                except Exception as item_exc:
                    log.debug("Skipped invalid cookie %s: %s", cookie.get("name"), item_exc)

    async def inject_cookies(self, cookies: list[dict[str, Any]]) -> None:
        if self._handle is None or self._handle.context is None:
            raise RuntimeError("Patchright context is not active.")
        await self._inject_cookies_into_context(self._handle.context, cookies)

    async def extract_cookies(self) -> list[dict[str, Any]]:
        if self._handle is None or self._handle.context is None:
            return []
        try:
            cookies = await self._handle.context.cookies()
            return list(cookies) if isinstance(cookies, list) else []
        except Exception as exc:
            log.debug("Failed extracting Patchright cookies: %s", exc)
            return []

    async def take_screenshot(self, full_page: bool = False) -> ScreenshotRecord:
        if self._handle is None or self._handle.context is None:
            raise RuntimeError("Patchright session is not active.")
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
        self._handle = None
        if handle is None:
            return

        if handle.context is not None:
            try:
                await handle.context.close()
            except Exception as exc:
                log.debug("Error closing Patchright context: %s", exc)
        if handle.browser is not None:
            try:
                await handle.browser.close()
            except Exception as exc:
                log.debug("Error closing Patchright browser: %s", exc)
        if handle.playwright is not None:
            try:
                await handle.playwright.stop()
            except Exception as exc:
                log.debug("Error stopping Patchright playwright: %s", exc)


__all__ = [
    "BrowserPatchrightAdapter",
    "CDP_PORT_MAX",
    "CDP_PORT_MIN",
    "find_free_cdp_port",
]
