"""Playwright script library, path-safe storage, async/sync detection, and managed runner."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import io
import logging
import re
import sys
import time
import traceback
import urllib.parse
from pathlib import Path
from typing import Any, Literal, Optional

from app.config import AppSettings, redact_proxy_url
from app.models import (
    AppConfigModel,
    EventCallback,
    ScriptRecord,
    ScriptRunRequest,
    ScriptSaveRequest,
    SessionLaunchRequest,
    UpstreamTarget,
    VpnUnavailableError,
    WsEnvelope,
)
from app.services.profile_service import ProfileService
from app.services.proxy_router import ProxyRouter
from app.storage import StoragePaths, safe_join, sanitize_identifier
from proxy_rotation import fetch_ipoasis_proxy
from stealth_browser import STEALTH_INIT_SCRIPT

log = logging.getLogger(__name__)

BUILTIN_MAIN_SCRIPT = "main.py"
BUILTIN_PRESET_NAME = "builtin_main_flow.py"
BUILTIN_NAMES: frozenset[str] = frozenset({BUILTIN_MAIN_SCRIPT, BUILTIN_PRESET_NAME})

_ASYNC_HINT_RE = re.compile(r"\b(async\s+def\s+(run|main)\b|async_playwright)\b")
_SYNC_HINT_RE = re.compile(r"\b(def\s+(run|main)\b|sync_playwright)\b")


class ScriptPathError(ValueError):
    """Raised when a script name or path fails sanitization or escapes scripts_dir."""


class ScriptNotFoundError(FileNotFoundError):
    """Raised when a requested script does not exist."""


class ScriptProtectedError(PermissionError):
    """Raised when attempting to overwrite or delete a built-in preset script."""


class ScriptExecutionError(RuntimeError):
    """Raised when a script fails during execution."""


def detect_script_mode(content: str) -> Literal["async", "sync", "unknown"]:
    """Detect whether a Python Playwright script is async or sync."""
    try:
        tree = ast.parse(content)
        has_async_entry = False
        has_sync_entry = False
        has_async_pw = False
        has_sync_pw = False

        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in {"run", "main", "run_single_session"}:
                has_async_entry = True
            elif isinstance(node, ast.FunctionDef) and node.name in {"run", "main"}:
                has_sync_entry = True
            elif isinstance(node, ast.Name):
                if node.id == "async_playwright":
                    has_async_pw = True
                elif node.id == "sync_playwright":
                    has_sync_pw = True
            elif isinstance(node, ast.Attribute):
                if node.attr == "async_playwright":
                    has_async_pw = True
                elif node.attr == "sync_playwright":
                    has_sync_pw = True

        if has_async_entry or has_async_pw:
            return "async"
        if has_sync_entry or has_sync_pw:
            return "sync"
    except SyntaxError:
        pass

    if _ASYNC_HINT_RE.search(content):
        return "async"
    if _SYNC_HINT_RE.search(content):
        return "sync"
    return "unknown"


def _build_init_scripts(cfg: AppConfigModel) -> list[str]:
    scripts: list[str] = []
    if cfg.stealth.enabled:
        scripts.append(STEALTH_INIT_SCRIPT)
    if cfg.stealth.init_script:
        scripts.append(cfg.stealth.init_script)
    return scripts


class _AsyncContextWrapper:
    """Wraps a Playwright BrowserContext to inject pre-merged cookies."""

    def __init__(self, context: Any, cookies: list[dict[str, Any]], init_scripts: Optional[list[str]] = None) -> None:
        self._context = context
        self._cookies = cookies
        self._init_scripts = init_scripts or []
        self._seeded = False

    async def _seed_once(self) -> None:
        if self._seeded:
            return
        self._seeded = True
        for script_text in self._init_scripts:
            try:
                await self._context.add_init_script(script_text)
            except Exception:
                pass
        if self._cookies:
            try:
                await self._context.add_cookies(self._cookies)
            except Exception as exc:
                log.warning("Failed to inject profile cookies into script context: %s", exc)

    async def new_page(self, *args: Any, **kwargs: Any) -> Any:
        await self._seed_once()
        return await self._context.new_page(*args, **kwargs)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._context, item)


class _AsyncBrowserWrapper:
    """Wraps a Playwright Browser so new_context inherits proxy/locale/cookies."""

    def __init__(
        self,
        browser: Any,
        cfg: AppConfigModel,
        proxy_dict: Optional[dict[str, Any]],
        cookies: list[dict[str, Any]],
    ) -> None:
        self._browser = browser
        self._cfg = cfg
        self._proxy_dict = proxy_dict
        self._cookies = cookies

    async def new_context(self, **kwargs: Any) -> Any:
        if self._proxy_dict and "proxy" not in kwargs:
            kwargs["proxy"] = self._proxy_dict
        kwargs.setdefault(
            "viewport",
            {"width": self._cfg.browser.viewport_width, "height": self._cfg.browser.viewport_height},
        )
        if self._cfg.browser.locale and "locale" not in kwargs:
            kwargs["locale"] = self._cfg.browser.locale
        if self._cfg.browser.timezone and "timezone_id" not in kwargs:
            kwargs["timezone_id"] = self._cfg.browser.timezone
        if self._cfg.browser.user_agent and "user_agent" not in kwargs:
            kwargs["user_agent"] = self._cfg.browser.user_agent
        if self._cfg.stealth.ignore_https_errors and "ignore_https_errors" not in kwargs:
            kwargs["ignore_https_errors"] = True

        ctx = await self._browser.new_context(**kwargs)
        wrapper = _AsyncContextWrapper(ctx, self._cookies, _build_init_scripts(self._cfg))
        await wrapper._seed_once()
        return wrapper

    def __getattr__(self, item: str) -> Any:
        return getattr(self._browser, item)


class _AsyncBrowserTypeShim:
    """Intercepts browser_type.launch / launch_persistent_context to inject suite config."""

    def __init__(
        self,
        browser_type: Any,
        cfg: AppConfigModel,
        proxy_dict: Optional[dict[str, Any]],
        profile_dir: Optional[Path],
        cookies: list[dict[str, Any]],
        managed_browser: Any = None,
    ) -> None:
        self._browser_type = browser_type
        self._cfg = cfg
        self._proxy_dict = proxy_dict
        self._profile_dir = profile_dir
        self._cookies = cookies
        self._managed_browser = managed_browser

    async def launch(self, **kwargs: Any) -> Any:
        if self._managed_browser is not None:
            return _AsyncBrowserWrapper(self._managed_browser, self._cfg, self._proxy_dict, self._cookies)

        kwargs["headless"] = self._cfg.browser.headless
        if self._proxy_dict:
            kwargs["proxy"] = self._proxy_dict
        if getattr(self._browser_type, "name", "") == "chromium" and "channel" not in kwargs:
            if self._cfg.browser.channel in {"chrome", "msedge"}:
                kwargs["channel"] = self._cfg.browser.channel
        browser = await self._browser_type.launch(**kwargs)
        return _AsyncBrowserWrapper(browser, self._cfg, self._proxy_dict, self._cookies)

    async def launch_persistent_context(self, user_data_dir: str, **kwargs: Any) -> Any:
        target_dir = str(self._profile_dir) if self._profile_dir is not None else user_data_dir
        kwargs["headless"] = self._cfg.browser.headless
        if self._proxy_dict:
            kwargs["proxy"] = self._proxy_dict
        ctx = await self._browser_type.launch_persistent_context(target_dir, **kwargs)
        wrapper = _AsyncContextWrapper(ctx, self._cookies, _build_init_scripts(self._cfg))
        await wrapper._seed_once()
        return wrapper

    def __getattr__(self, item: str) -> Any:
        return getattr(self._browser_type, item)


class _AsyncPlaywrightShim:
    """Async Playwright facade supplied to user scripts."""

    def __init__(
        self,
        playwright: Any,
        cfg: AppConfigModel,
        proxy_dict: Optional[dict[str, Any]],
        profile_dir: Optional[Path],
        cookies: list[dict[str, Any]],
        managed_browser: Any = None,
    ) -> None:
        self._pw = playwright
        self.chromium = _AsyncBrowserTypeShim(
            playwright.chromium, cfg, proxy_dict, profile_dir, cookies, managed_browser
        )
        self.firefox = _AsyncBrowserTypeShim(
            playwright.firefox, cfg, proxy_dict, profile_dir, cookies, managed_browser
        )
        self.webkit = _AsyncBrowserTypeShim(
            playwright.webkit, cfg, proxy_dict, profile_dir, cookies, managed_browser
        )

    def __getattr__(self, item: str) -> Any:
        return getattr(self._pw, item)


class _SyncBrowserWrapper:
    """Wraps a sync Playwright Browser to inject context settings and cookies."""

    def __init__(
        self,
        browser: Any,
        cfg: AppConfigModel,
        proxy_dict: Optional[dict[str, Any]],
        cookies: list[dict[str, Any]],
    ) -> None:
        self._browser = browser
        self._cfg = cfg
        self._proxy_dict = proxy_dict
        self._cookies = cookies

    def new_context(self, **kwargs: Any) -> Any:
        if self._proxy_dict and "proxy" not in kwargs:
            kwargs["proxy"] = self._proxy_dict
        kwargs.setdefault(
            "viewport",
            {"width": self._cfg.browser.viewport_width, "height": self._cfg.browser.viewport_height},
        )
        if self._cfg.browser.locale and "locale" not in kwargs:
            kwargs["locale"] = self._cfg.browser.locale
        if self._cfg.browser.timezone and "timezone_id" not in kwargs:
            kwargs["timezone_id"] = self._cfg.browser.timezone
        if self._cfg.browser.user_agent and "user_agent" not in kwargs:
            kwargs["user_agent"] = self._cfg.browser.user_agent
        if self._cfg.stealth.ignore_https_errors and "ignore_https_errors" not in kwargs:
            kwargs["ignore_https_errors"] = True

        ctx = self._browser.new_context(**kwargs)
        for script_text in _build_init_scripts(self._cfg):
            try:
                ctx.add_init_script(script_text)
            except Exception:
                pass
        if self._cookies:
            try:
                ctx.add_cookies(self._cookies)
            except Exception as exc:
                log.warning("Failed to inject cookies into sync context: %s", exc)
        return ctx

    def __getattr__(self, item: str) -> Any:
        return getattr(self._browser, item)


class _SyncBrowserTypeShim:
    def __init__(
        self,
        browser_type: Any,
        cfg: AppConfigModel,
        proxy_dict: Optional[dict[str, Any]],
        profile_dir: Optional[Path],
        cookies: list[dict[str, Any]],
    ) -> None:
        self._browser_type = browser_type
        self._cfg = cfg
        self._proxy_dict = proxy_dict
        self._profile_dir = profile_dir
        self._cookies = cookies

    def launch(self, **kwargs: Any) -> Any:
        kwargs["headless"] = self._cfg.browser.headless
        if self._proxy_dict:
            kwargs["proxy"] = self._proxy_dict
        if getattr(self._browser_type, "name", "") == "chromium" and "channel" not in kwargs:
            if self._cfg.browser.channel in {"chrome", "msedge"}:
                kwargs["channel"] = self._cfg.browser.channel
        browser = self._browser_type.launch(**kwargs)
        return _SyncBrowserWrapper(browser, self._cfg, self._proxy_dict, self._cookies)

    def launch_persistent_context(self, user_data_dir: str, **kwargs: Any) -> Any:
        target_dir = str(self._profile_dir) if self._profile_dir is not None else user_data_dir
        kwargs["headless"] = self._cfg.browser.headless
        if self._proxy_dict:
            kwargs["proxy"] = self._proxy_dict
        kwargs.setdefault(
            "viewport",
            {"width": self._cfg.browser.viewport_width, "height": self._cfg.browser.viewport_height},
        )
        if self._cfg.browser.locale and "locale" not in kwargs:
            kwargs["locale"] = self._cfg.browser.locale
        if self._cfg.browser.timezone and "timezone_id" not in kwargs:
            kwargs["timezone_id"] = self._cfg.browser.timezone
        if self._cfg.browser.user_agent and "user_agent" not in kwargs:
            kwargs["user_agent"] = self._cfg.browser.user_agent
        if self._cfg.stealth.ignore_https_errors and "ignore_https_errors" not in kwargs:
            kwargs["ignore_https_errors"] = True
        if getattr(self._browser_type, "name", "") == "chromium" and "channel" not in kwargs:
            if self._cfg.browser.channel in {"chrome", "msedge"}:
                kwargs["channel"] = self._cfg.browser.channel
        ctx = self._browser_type.launch_persistent_context(target_dir, **kwargs)
        for script_text in _build_init_scripts(self._cfg):
            try:
                ctx.add_init_script(script_text)
            except Exception:
                pass
        if self._cookies:
            try:
                ctx.add_cookies(self._cookies)
            except Exception:
                pass
        return ctx

    def __getattr__(self, item: str) -> Any:
        return getattr(self._browser_type, item)


class _SyncPlaywrightShim:
    def __init__(
        self,
        playwright: Any,
        cfg: AppConfigModel,
        proxy_dict: Optional[dict[str, Any]],
        profile_dir: Optional[Path],
        cookies: list[dict[str, Any]],
    ) -> None:
        self._pw = playwright
        self.chromium = _SyncBrowserTypeShim(playwright.chromium, cfg, proxy_dict, profile_dir, cookies)
        self.firefox = _SyncBrowserTypeShim(playwright.firefox, cfg, proxy_dict, profile_dir, cookies)
        self.webkit = _SyncBrowserTypeShim(playwright.webkit, cfg, proxy_dict, profile_dir, cookies)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._pw, item)


class ScriptService:
    """Manages Playwright scripts on disk and runs async/sync scripts safely."""

    def __init__(
        self,
        storage: StoragePaths,
        settings: Optional[AppSettings] = None,
        profile_service: Optional[ProfileService] = None,
        on_event: Optional[EventCallback] = None,
    ) -> None:
        self.storage = storage
        self.scripts_dir = storage.scripts_dir.resolve()
        self.scripts_dir.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.profile_service = profile_service
        self.on_event = on_event

    def _validate_script_name(self, name: str, require_py: bool = True) -> str:
        raw = str(name or "").strip()
        if not raw:
            raise ScriptPathError("Script name cannot be empty.")
        if "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
            raise ScriptPathError(f"Invalid script path: {name!r}")
        if raw.startswith("."):
            raise ScriptPathError(f"Hidden filenames are not permitted: {name!r}")

        stem = raw[:-3] if raw.lower().endswith(".py") else raw
        if require_py and not raw.lower().endswith(".py"):
            raw = f"{stem}.py"

        safe_stem = sanitize_identifier(stem, default="", max_length=100)
        if not safe_stem or safe_stem != stem:
            raise ScriptPathError(
                f"Script name contains unsafe characters (allowed: letters, digits, ., _, -): {name!r}"
            )
        final_name = f"{safe_stem}.py"
        # Verify safe_join confinement
        resolved = safe_join(self.scripts_dir, final_name)
        if not resolved.is_relative_to(self.scripts_dir):
            raise ScriptPathError(f"Script path escapes scripts directory: {name!r}")
        return final_name

    def _resolve_script_path(self, name: str) -> Path:
        safe_name = self._validate_script_name(name, require_py=True)
        resolved = safe_join(self.scripts_dir, safe_name)
        if not resolved.is_relative_to(self.scripts_dir):
            raise ScriptPathError(f"Path traversal blocked: {name!r}")
        return resolved

    def _get_builtin_main_record(self, include_content: bool = False) -> ScriptRecord:
        main_path = self.storage.repo_root / "main.py"
        if main_path.exists():
            content = main_path.read_text(encoding="utf-8", errors="replace")
            stat = main_path.stat()
            size_bytes = stat.st_size
            updated_at = int(stat.st_mtime)
        else:
            content = (
                "from patchright.async_api import async_playwright\n\n"
                "async def run(playwright):\n"
                "    browser = await playwright.chromium.launch(headless=True)\n"
                "    context = await browser.new_context()\n"
                "    page = await context.new_page()\n"
                "    await page.goto('https://example.com')\n"
                "    await context.close()\n"
                "    await browser.close()\n"
            )
            size_bytes = len(content.encode("utf-8"))
            updated_at = int(time.time())

        return ScriptRecord(
            name=BUILTIN_MAIN_SCRIPT,
            path=str(main_path),
            size_bytes=size_bytes,
            updated_at=updated_at,
            is_builtin=True,
            mode=detect_script_mode(content),
            content=content if include_content else None,
        )

    async def list_scripts(self) -> list[ScriptRecord]:
        records: list[ScriptRecord] = [self._get_builtin_main_record(include_content=False)]
        if self.scripts_dir.exists():
            for path in sorted(self.scripts_dir.glob("*.py"), key=lambda p: p.name.lower()):
                if not path.is_file():
                    continue
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    stat = path.stat()
                    records.append(
                        ScriptRecord(
                            name=path.name,
                            path=str(path),
                            size_bytes=stat.st_size,
                            updated_at=int(stat.st_mtime),
                            is_builtin=False,
                            mode=detect_script_mode(content),
                            content=None,
                        )
                    )
                except Exception as exc:
                    log.warning("Failed to inspect script %s: %s", path, exc)
        return records

    async def get_script(self, name: str) -> ScriptRecord:
        raw = str(name or "").strip()
        if raw in BUILTIN_NAMES:
            return self._get_builtin_main_record(include_content=True)

        path = self._resolve_script_path(raw)
        if not path.exists() or not path.is_file():
            raise ScriptNotFoundError(f"Script not found: {raw}")

        content = path.read_text(encoding="utf-8", errors="replace")
        stat = path.stat()
        return ScriptRecord(
            name=path.name,
            path=str(path),
            size_bytes=stat.st_size,
            updated_at=int(stat.st_mtime),
            is_builtin=False,
            mode=detect_script_mode(content),
            content=content,
        )

    async def save_script(self, req: ScriptSaveRequest) -> ScriptRecord:
        raw = str(req.name or "").strip()
        if raw in BUILTIN_NAMES:
            raise ScriptProtectedError(f"Cannot overwrite built-in preset script: {raw}")

        path = self._resolve_script_path(raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(req.content, encoding="utf-8")
        stat = path.stat()
        return ScriptRecord(
            name=path.name,
            path=str(path),
            size_bytes=stat.st_size,
            updated_at=int(stat.st_mtime),
            is_builtin=False,
            mode=detect_script_mode(req.content),
            content=req.content,
        )

    async def delete_script(self, name: str) -> bool:
        raw = str(name or "").strip()
        if raw in BUILTIN_NAMES:
            raise ScriptProtectedError(f"Built-in preset '{raw}' cannot be deleted.")

        path = self._resolve_script_path(raw)
        if not path.exists() or not path.is_file():
            raise ScriptNotFoundError(f"Script not found: {raw}")
        path.unlink()
        return True

    async def _emit(self, event_type: str, data: dict[str, Any], session_id: Optional[str] = None) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic="session",
                    type=event_type,
                    session_id=session_id,
                    data=data,
                )
            )
        except Exception:
            pass

    @staticmethod
    def _parse_static_proxy_upstream(proxy_url: Optional[str]) -> UpstreamTarget:
        raw = (proxy_url or "").strip()
        if not raw:
            raise ValueError("static_proxy mode requires proxy.static_proxy_url to be configured.")
        parsed = urllib.parse.urlparse(raw)
        if not parsed.scheme or not parsed.hostname or not parsed.port:
            raise ValueError(f"Invalid static_proxy_url: {redact_proxy_url(raw)}")
        kind = "socks5" if parsed.scheme.lower().startswith("socks") else "http"
        return UpstreamTarget(
            kind=kind,  # type: ignore[arg-type]
            host=parsed.hostname,
            port=int(parsed.port),
            username=urllib.parse.unquote(parsed.username) if parsed.username else None,
            password=urllib.parse.unquote(parsed.password) if parsed.password else None,
            label="static_proxy",
        )

    async def _resolve_script_upstream(
        self,
        cfg: AppConfigModel,
        session_runner: Any = None,
    ) -> UpstreamTarget:
        if session_runner is not None and hasattr(session_runner, "_resolve_upstream"):
            upstream, *_ = await session_runner._resolve_upstream(cfg)
            return upstream

        proxy_cfg = cfg.proxy
        mode = proxy_cfg.mode
        if mode == "privado_fleet":
            if not proxy_cfg.allow_direct_fallback:
                raise VpnUnavailableError(
                    "PrivadoVPN fleet is unavailable for script execution (fail-closed)."
                )
            return UpstreamTarget(kind="direct", label="direct-fallback")

        if mode == "tor":
            return UpstreamTarget(
                kind="socks5",
                host="127.0.0.1",
                port=int(proxy_cfg.tor_socks_start_port),
                label="tor",
            )

        if mode == "static_proxy":
            return self._parse_static_proxy_upstream(proxy_cfg.static_proxy_url)

        if mode == "ipoasis":
            api_key = (proxy_cfg.ipoasis_api_key or "").strip()
            if not api_key:
                raise ValueError("ipoasis mode requires proxy.ipoasis_api_key to be configured.")
            import aiohttp

            async with aiohttp.ClientSession() as http_sess:
                proxy_dict = await fetch_ipoasis_proxy(
                    http_sess,
                    api_key,
                    country=proxy_cfg.ipoasis_country or "US",
                )
            server = str(proxy_dict.get("server") or "")
            parsed = urllib.parse.urlparse(server)
            if not parsed.hostname or not parsed.port:
                raise ValueError("ipoasis returned an invalid proxy server")
            kind = "socks5" if parsed.scheme.lower().startswith("socks") else "http"
            return UpstreamTarget(
                kind=kind,  # type: ignore[arg-type]
                host=parsed.hostname,
                port=int(parsed.port),
                username=str(proxy_dict.get("username") or "") or None,
                password=str(proxy_dict.get("password") or "") or None,
                label="ipoasis",
            )

        return UpstreamTarget(kind="direct", label="direct")

    async def _prepare_script_proxy(
        self,
        cfg: AppConfigModel,
        session_runner: Any = None,
    ) -> tuple[Optional[dict[str, Any]], Optional[ProxyRouter]]:
        upstream = await self._resolve_script_upstream(cfg, session_runner=session_runner)
        if upstream.kind == "direct":
            return None, None
        router = ProxyRouter(upstream=upstream, bind_host="127.0.0.1")
        await router.start()
        return {"server": router.local_url}, router

    async def _exec_async_script(
        self,
        script: ScriptRecord,
        req: ScriptRunRequest,
        cfg: AppConfigModel,
        profile_dir: Optional[Path],
        cookies: list[dict[str, Any]],
        session_runner: Any = None,
    ) -> dict[str, Any]:
        stdout_buf = io.StringIO()
        managed_summary = None
        managed_browser = None
        playwright_obj = None
        owns_playwright = False
        script_router: Optional[ProxyRouter] = None
        proxy_dict: Optional[dict[str, Any]] = None

        # If a SessionManager is passed and we can attach over CDP/WS, launch managed session
        if session_runner is not None and hasattr(session_runner, "launch_session"):
            try:
                launch_cfg = cfg.model_copy(deep=True)
                if launch_cfg.browser.engine == "patchright":
                    launch_cfg.browser.launch_mode = "cdp"
                elif launch_cfg.browser.engine == "camoufox":
                    launch_cfg.browser.launch_mode = "ws"
                managed_summary = await session_runner.launch_session(
                    SessionLaunchRequest(
                        target_url=req.target_url,
                        profile_id=req.profile_id,
                        script_name=script.name,
                        config_override=launch_cfg,
                    )
                )
            except VpnUnavailableError:
                raise
            except Exception as exc:
                log.warning("SessionRunner launch skipped/failed (%s); falling back to direct runner", exc)
                managed_summary = None

        try:
            if managed_summary is None or not (managed_summary.cdp_endpoint or managed_summary.ws_endpoint):
                proxy_dict, script_router = await self._prepare_script_proxy(
                    cfg, session_runner=session_runner
                )

            if cfg.browser.engine == "patchright":
                from patchright.async_api import async_playwright
            else:
                from playwright.async_api import async_playwright

            playwright_obj = await async_playwright().start()
            owns_playwright = True

            if managed_summary is not None:
                if managed_summary.cdp_endpoint:
                    managed_browser = await playwright_obj.chromium.connect_over_cdp(
                        managed_summary.cdp_endpoint
                    )
                elif managed_summary.ws_endpoint:
                    managed_browser = await playwright_obj.firefox.connect(managed_summary.ws_endpoint)

            shim = _AsyncPlaywrightShim(
                playwright_obj,
                cfg=cfg,
                proxy_dict=proxy_dict,
                profile_dir=profile_dir,
                cookies=cookies,
                managed_browser=managed_browser,
            )

            namespace: dict[str, Any] = {
                "__name__": f"automation_script_{sanitize_identifier(script.name)}",
                "__file__": script.path,
            }
            code_obj = compile(script.content or "", script.path, "exec")
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stdout_buf):
                exec(code_obj, namespace)
                entry = (
                    namespace.get("run")
                    or namespace.get("main")
                    or namespace.get("run_single_session")
                )
                if entry is None:
                    raise ScriptExecutionError(
                        f"Async script '{script.name}' must define async def run(playwright) or main()."
                    )

                if entry.__name__ == "run_single_session":
                    target_cfg = {"url": req.target_url or "https://example.com"}
                    result = entry(0, target_cfg, playwright=shim)
                else:
                    sig = inspect.signature(entry)
                    params = list(sig.parameters.keys())
                    if not params:
                        result = entry()
                    elif params[0] in {"page", "pg"}:
                        browser = await (
                            shim.firefox.launch()
                            if cfg.browser.engine == "camoufox"
                            else shim.chromium.launch()
                        )
                        ctx = await browser.new_context()
                        page = await ctx.new_page()
                        try:
                            result = entry(page)
                            if inspect.isawaitable(result):
                                await result
                        finally:
                            await ctx.close()
                            if managed_browser is None:
                                await browser.close()
                        result = None
                    elif params[0] in {"context", "ctx"}:
                        browser = await (
                            shim.firefox.launch()
                            if cfg.browser.engine == "camoufox"
                            else shim.chromium.launch()
                        )
                        ctx = await browser.new_context()
                        try:
                            result = entry(ctx)
                            if inspect.isawaitable(result):
                                await result
                        finally:
                            await ctx.close()
                            if managed_browser is None:
                                await browser.close()
                        result = None
                    else:
                        result = entry(shim)

                if inspect.isawaitable(result):
                    await result
        finally:
            if owns_playwright and playwright_obj is not None:
                try:
                    await playwright_obj.stop()
                except Exception:
                    pass
            if script_router is not None:
                try:
                    await script_router.stop()
                except Exception:
                    pass
            if managed_summary is not None and session_runner is not None and hasattr(session_runner, "stop_session"):
                try:
                    await session_runner.stop_session(managed_summary.id)
                except Exception:
                    pass

        return {
            "output": stdout_buf.getvalue(),
            "session_id": managed_summary.id if managed_summary else None,
        }

    def _exec_sync_script(
        self,
        script: ScriptRecord,
        req: ScriptRunRequest,
        cfg: AppConfigModel,
        profile_dir: Optional[Path],
        cookies: list[dict[str, Any]],
        proxy_dict: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        stdout_buf = io.StringIO()

        if cfg.browser.engine == "patchright":
            from patchright.sync_api import sync_playwright
        else:
            from playwright.sync_api import sync_playwright

        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stdout_buf):
            with sync_playwright() as pw:
                shim = _SyncPlaywrightShim(
                    pw,
                    cfg=cfg,
                    proxy_dict=proxy_dict,
                    profile_dir=profile_dir,
                    cookies=cookies,
                )
                namespace: dict[str, Any] = {
                    "__name__": f"automation_script_{sanitize_identifier(script.name)}",
                    "__file__": script.path,
                }
                code_obj = compile(script.content or "", script.path, "exec")
                exec(code_obj, namespace)

                entry = namespace.get("run") or namespace.get("main")
                if entry is None:
                    raise ScriptExecutionError(
                        f"Sync script '{script.name}' must define def run(playwright) or def main()."
                    )

                sig = inspect.signature(entry)
                params = list(sig.parameters.keys())
                if not params:
                    entry()
                elif params[0] in {"page", "pg"}:
                    browser = (
                        shim.firefox.launch()
                        if cfg.browser.engine == "camoufox"
                        else shim.chromium.launch()
                    )
                    ctx = browser.new_context()
                    page = ctx.new_page()
                    try:
                        entry(page)
                    finally:
                        ctx.close()
                        browser.close()
                elif params[0] in {"context", "ctx"}:
                    browser = (
                        shim.firefox.launch()
                        if cfg.browser.engine == "camoufox"
                        else shim.chromium.launch()
                    )
                    ctx = browser.new_context()
                    try:
                        entry(ctx)
                    finally:
                        ctx.close()
                        browser.close()
                else:
                    entry(shim)

        return {"output": stdout_buf.getvalue(), "session_id": None}

    async def run_script(
        self,
        req: ScriptRunRequest,
        session_runner: Any = None,
    ) -> dict[str, Any]:
        script = await self.get_script(req.script_name)
        mode = detect_script_mode(script.content or "")

        if req.config_override is not None:
            cfg = req.config_override.model_copy(deep=True)
        elif self.settings is not None:
            cfg = self.settings.get_unmasked_config()
        else:
            cfg = AppConfigModel()

        profile_dir: Optional[Path] = None
        cookies: list[dict[str, Any]] = []
        if req.profile_id and self.profile_service is not None:
            profile_dir = await self.profile_service.get_profile_dir(req.profile_id)
            cookies = await self.profile_service.resolve_launch_cookies(req.profile_id)

        started_ms = int(time.time() * 1000)
        await self._emit(
            "script.started",
            {"script_name": script.name, "mode": mode, "profile_id": req.profile_id},
        )

        sync_router: Optional[ProxyRouter] = None
        try:
            if mode == "sync":
                sync_proxy_dict, sync_router = await self._prepare_script_proxy(
                    cfg, session_runner=session_runner
                )
                res = await asyncio.to_thread(
                    self._exec_sync_script,
                    script,
                    req,
                    cfg,
                    profile_dir,
                    cookies,
                    sync_proxy_dict,
                )
            else:
                res = await self._exec_async_script(
                    script,
                    req,
                    cfg,
                    profile_dir,
                    cookies,
                    session_runner=session_runner,
                )

            duration_ms = max(0, int(time.time() * 1000) - started_ms)
            payload = {
                "status": "completed",
                "script_name": script.name,
                "mode": mode,
                "session_id": res.get("session_id"),
                "output": res.get("output", ""),
                "duration_ms": duration_ms,
                "error": None,
            }
            await self._emit("script.finished", payload, session_id=res.get("session_id"))
            return payload
        except VpnUnavailableError as exc:
            duration_ms = max(0, int(time.time() * 1000) - started_ms)
            await self._emit(
                "script.error",
                {
                    "status": "error",
                    "script_name": script.name,
                    "mode": mode,
                    "session_id": None,
                    "output": "",
                    "duration_ms": duration_ms,
                    "error": str(exc),
                },
            )
            raise
        except Exception as exc:
            duration_ms = max(0, int(time.time() * 1000) - started_ms)
            tb = traceback.format_exc()
            log.error("Script '%s' execution failed: %s", script.name, exc)
            payload = {
                "status": "error",
                "script_name": script.name,
                "mode": mode,
                "session_id": None,
                "output": tb,
                "duration_ms": duration_ms,
                "error": str(exc),
            }
            await self._emit("script.error", payload)
            raise ScriptExecutionError(str(exc)) from exc
        finally:
            if sync_router is not None:
                try:
                    await sync_router.stop()
                except Exception:
                    pass


__all__ = [
    "BUILTIN_MAIN_SCRIPT",
    "BUILTIN_NAMES",
    "BUILTIN_PRESET_NAME",
    "ScriptExecutionError",
    "ScriptNotFoundError",
    "ScriptPathError",
    "ScriptProtectedError",
    "ScriptService",
    "detect_script_mode",
]
