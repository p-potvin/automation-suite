"""Browser session capture collector for console, screenshots, downloads, network, and lifecycle events."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
import urllib.parse
import uuid
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.models import (
    BrowserEvent,
    ConsoleEntry,
    DownloadRecord,
    EventCallback,
    NetworkEvent,
    ScreenshotRecord,
    WsEnvelope,
)
from app.storage import StoragePaths, get_session_artifact_dir, sanitize_filename
from trace_recorder import AntiBotMetrics, TraceRecorder

log = logging.getLogger(__name__)

HttpEventHook = Callable[[str, Optional[int], bool, bool], Awaitable[None] | None]

MAX_CONSOLE_BUFFER = 2000
MAX_NETWORK_BUFFER = 5000
MAX_BROWSER_EVENT_BUFFER = 2000
MAX_LATENCY_SAMPLES = 1000
MAX_INFLIGHT_REQUESTS = 5000
BLOCK_STATUS_CODES: frozenset[int] = frozenset({403, 429})


def _is_target_closed_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if "TargetClosed" in name or "ClosedError" in name:
        return True
    msg = str(exc).lower()
    return (
        "target page, context or browser has been closed" in msg
        or "target closed" in msg
        or "browser has been closed" in msg
        or "context has been closed" in msg
        or "page has been closed" in msg
    )


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class CaptureCollector:
    """Attaches to Playwright/Patchright/Camoufox BrowserContexts to capture all session telemetry."""

    def __init__(
        self,
        session_id: str,
        storage: StoragePaths,
        on_event: Optional[EventCallback] = None,
        http_event_hook: Optional[HttpEventHook] = None,
        expected_origin: Optional[str] = None,
        platform: str = "automation-suite",
        profile_id: str = "",
        mode: str = "stealth",
    ) -> None:
        self.session_id = session_id
        self.storage = storage
        self.on_event = on_event
        self.http_event_hook = http_event_hook
        self.expected_origin = expected_origin
        self.platform = platform

        self.session_dir = get_session_artifact_dir(storage, session_id)
        self.screenshots_dir = get_session_artifact_dir(storage, session_id, "screenshots")
        self.downloads_dir = get_session_artifact_dir(storage, session_id, "downloads")

        self.console_jsonl = self.session_dir / "console.jsonl"
        self.network_jsonl = self.session_dir / "network.jsonl"
        self.events_jsonl = self.session_dir / "events.jsonl"
        self.screenshots_jsonl = self.session_dir / "screenshots.jsonl"
        self.downloads_jsonl = self.session_dir / "downloads.jsonl"

        self.trace_recorder = TraceRecorder(
            trace_path=str(self.session_dir / "trace.jsonl"),
            run_id=session_id,
            base_url=expected_origin,
        )
        self.antibot_metrics = AntiBotMetrics(
            platform=platform,
            profile_id=profile_id,
            mode=mode,
        )

        self._context: Any = None
        self._attached_page_ids: set[int] = set()
        self._attached_context_ids: set[int] = set()
        self._cdp_sessions: dict[int, Any] = {}
        self._error_script_installed_ctx_ids: set[int] = set()
        self._recent_console_keys: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._screenshot_task: Optional[asyncio.Task[Any]] = None
        self._stopped = False

        self._console_entries: deque[ConsoleEntry] = deque(maxlen=MAX_CONSOLE_BUFFER)
        self._network_events: deque[NetworkEvent] = deque(maxlen=MAX_NETWORK_BUFFER)
        self._browser_events: deque[BrowserEvent] = deque(maxlen=MAX_BROWSER_EVENT_BUFFER)
        self._screenshots: list[ScreenshotRecord] = []
        self._downloads: list[DownloadRecord] = []
        self._latencies_ms: deque[float] = deque(maxlen=MAX_LATENCY_SAMPLES)
        self._req_started: OrderedDict[int, float] = OrderedDict()

        self.requests_count: int = 0
        self.errors_count: int = 0
        self.blocks_count: int = 0
        self.screenshots_count: int = 0
        self.downloads_count: int = 0

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _append_jsonl(self, path: Path, payload: dict[str, Any]) -> None:
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception as exc:
            log.debug("Failed writing JSONL %s: %s", path, exc)

    async def _emit(self, topic: str, event_type: str, data: dict[str, Any]) -> None:
        if self.on_event is None or self._stopped:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic=topic,  # type: ignore[arg-type]
                    type=event_type,
                    ts=int(time.time()),
                    session_id=self.session_id,
                    data=data,
                )
            )
        except Exception:
            log.debug("CaptureCollector on_event callback failed", exc_info=True)

    def _emit_sync(self, topic: str, event_type: str, data: dict[str, Any]) -> None:
        if self.on_event is None or self._stopped:
            return
        try:
            loop = asyncio.get_running_loop()
            if not loop.is_closed():
                self._spawn_task(self._emit(topic, event_type, data))
        except RuntimeError:
            pass

    def _notify_http_hook(
        self,
        status_code: Optional[int],
        is_error: bool,
        is_blocked: bool,
    ) -> None:
        if self.http_event_hook is None or self._stopped:
            return
        try:
            res = self.http_event_hook(self.session_id, status_code, is_error, is_blocked)
            if inspect.isawaitable(res):
                self._spawn_task(res)
        except Exception:
            log.debug("CaptureCollector http_event_hook failed", exc_info=True)

    def _is_patchright_context(self, context: Any = None) -> bool:
        if self.platform == "patchright":
            return True
        target = context or self._context
        if target is None:
            return False
        mod = getattr(type(target), "__module__", "") or ""
        return "patchright" in mod

    def attach_context(self, context: Any, expected_origin: Optional[str] = None) -> None:
        """Attach listeners immediately to all existing context.pages and future popups."""
        if context is None:
            return
        if expected_origin is not None:
            self.expected_origin = expected_origin

        self._context = context
        ctx_id = id(context)
        if ctx_id not in self._attached_context_ids:
            self._attached_context_ids.add(ctx_id)
            try:
                context.on("page", self._on_new_page)
            except Exception as exc:
                log.debug("Failed attaching context page listener: %s", exc)
            if self._is_patchright_context(context):
                self._spawn_task(self._install_patchright_error_forwarder(context))

        try:
            existing_pages = list(getattr(context, "pages", []) or [])
        except Exception:
            existing_pages = []
        for page in existing_pages:
            self._attach_page(page, is_existing=True)

    async def prepare_context(self) -> None:
        """Await async capture hooks (e.g. Patchright CDP Console.enable) before initial navigation."""
        if self._context is None or not self._is_patchright_context(self._context):
            return
        await self._install_patchright_error_forwarder(self._context)
        for page in list(getattr(self._context, "pages", []) or []):
            await self._attach_patchright_cdp_console(page)

    async def _install_patchright_error_forwarder(self, context: Any) -> None:
        ctx_id = id(context)
        if ctx_id in self._error_script_installed_ctx_ids:
            return
        self._error_script_installed_ctx_ids.add(ctx_id)
        try:
            await context.add_init_script(
                """
(() => {
  if (window.__vwErrorForwarderInstalled) return;
  window.__vwErrorForwarderInstalled = true;
  window.addEventListener("error", (ev) => {
    try {
      const msg = ev.message || (ev.error && ev.error.message) || String(ev.error || "Uncaught Error");
      console.error("__VW_PAGEERROR__:" + msg);
    } catch {}
  });
  window.addEventListener("unhandledrejection", (ev) => {
    try {
      const reason = ev.reason;
      const msg = (reason && reason.message) ? reason.message : String(reason || "UnhandledRejection");
      console.error("__VW_PAGEERROR__:" + msg);
    } catch {}
  });
})();
                """.strip()
            )
        except Exception as exc:
            log.debug("Failed installing Patchright error forwarder: %s", exc)

    async def _attach_patchright_cdp_console(self, page: Any) -> None:
        if page is None or self._context is None or not self._is_patchright_context(self._context):
            return
        pid = id(page)
        if pid in self._cdp_sessions:
            return
        if not hasattr(self._context, "new_cdp_session"):
            return
        try:
            cdp = await self._context.new_cdp_session(page)
            self._cdp_sessions[pid] = cdp
            cdp.on("Console.messageAdded", self._on_cdp_console_message)
            await cdp.send("Console.enable")
        except Exception as exc:
            log.debug("Patchright CDP Console.enable unavailable: %s", exc)

    def _on_cdp_console_message(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        msg = payload.get("message")
        if not isinstance(msg, dict):
            return
        source = str(msg.get("source") or "")
        # Native page.on("console") already captures network/log entries; CDP Console.enable
        # fills in Patchright's suppressed console-api calls without enabling Runtime.enable.
        if source and source != "console-api":
            return
        raw_text = str(msg.get("text") or "")
        level = str(msg.get("level") or "log")
        url = msg.get("url")
        line_num = msg.get("line")
        col_num = msg.get("column")

        if raw_text.startswith("__VW_PAGEERROR__:"):
            level = "pageerror"
            text = raw_text[len("__VW_PAGEERROR__:") :].strip()
        else:
            text = raw_text

        self._record_console_entry(
            level=level,
            text=text,
            url=str(url) if url else None,
            line_number=int(line_num) if isinstance(line_num, int) else None,
            column_number=int(col_num) if isinstance(col_num, int) else None,
        )

    def _on_new_page(self, page: Any) -> None:
        self._attach_page(page, is_existing=False)

    def _attach_page(self, page: Any, is_existing: bool = False) -> None:
        if page is None:
            return
        pid = id(page)
        if pid in self._attached_page_ids:
            return
        self._attached_page_ids.add(pid)

        page_url = ""
        try:
            page_url = str(getattr(page, "url", "") or "")
        except Exception:
            page_url = ""

        self._record_browser_event(
            "page-created",
            page_url=page_url,
            details={"pre_existing": is_existing},
        )

        try:
            page.on("console", self._on_console)
            page.on("pageerror", self._on_pageerror)
            page.on("request", self._on_request)
            page.on("response", self._on_response)
            page.on("requestfailed", self._on_requestfailed)
            page.on("requestfinished", self._on_requestfinished)
            page.on("download", self._on_download)
            page.on("framenavigated", lambda frame: self._on_framenavigated(page, frame))
            page.on("domcontentloaded", lambda *_: self._on_page_lifecycle(page, "domcontentloaded"))
            page.on("load", lambda *_: self._on_page_lifecycle(page, "load"))
            page.on("dialog", lambda dialog: self._on_dialog(page, dialog))
            page.on("crash", lambda *_: self._on_page_lifecycle(page, "crash"))
            page.on("close", lambda *_: self._on_page_closed(page))
        except Exception as exc:
            log.debug("Failed attaching listeners to page: %s", exc)

        if self._is_patchright_context(self._context):
            self._spawn_task(self._attach_patchright_cdp_console(page))

    def _record_browser_event(
        self,
        event_type: str,
        page_url: Optional[str] = None,
        title: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> BrowserEvent:
        ev = BrowserEvent(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            ts=int(time.time()),
            event_type=event_type,
            page_url=page_url,
            title=title,
            details=details or {},
        )
        self._browser_events.append(ev)
        dumped = ev.model_dump()
        self._append_jsonl(self.events_jsonl, dumped)
        self.trace_recorder.record(f"browser.{event_type}", page_url=page_url, details=ev.details)
        self._emit_sync("session", f"browser.{event_type}", dumped)
        return ev

    def _record_console_entry(
        self,
        *,
        level: str,
        text: str,
        url: Optional[str] = None,
        line_number: Optional[int] = None,
        column_number: Optional[int] = None,
    ) -> None:
        now_mono = time.monotonic()
        dedup_key = (level, text)
        prev = self._recent_console_keys.get(dedup_key)
        if prev is not None and (now_mono - prev) < 0.5:
            return
        self._recent_console_keys[dedup_key] = now_mono
        self._recent_console_keys.move_to_end(dedup_key)
        while len(self._recent_console_keys) > 256:
            self._recent_console_keys.popitem(last=False)

        entry = ConsoleEntry(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            ts=int(time.time()),
            level=level,
            text=text,
            url=url,
            line_number=line_number,
            column_number=column_number,
        )
        if level in {"error", "pageerror"}:
            self.errors_count += 1
        self._console_entries.append(entry)
        dumped = entry.model_dump()
        self._append_jsonl(self.console_jsonl, dumped)
        ev_type = "console.pageerror" if level == "pageerror" else f"console.{level}"
        self._emit_sync("capture.console", ev_type, dumped)

    def _on_console(self, msg: Any) -> None:
        try:
            level = str(getattr(msg, "type", "log") or "log")
            text = str(getattr(msg, "text", "") or "")
            loc = getattr(msg, "location", None) or {}
            url = loc.get("url") if isinstance(loc, dict) else None
            line_num = loc.get("lineNumber") if isinstance(loc, dict) else None
            col_num = loc.get("columnNumber") if isinstance(loc, dict) else None
        except Exception:
            level = "log"
            text = str(msg)
            url = None
            line_num = None
            col_num = None

        self._record_console_entry(
            level=level,
            text=text,
            url=url,
            line_number=line_num,
            column_number=col_num,
        )

    def _on_pageerror(self, err: Any) -> None:
        self._record_console_entry(
            level="pageerror",
            text=str(err),
        )

    def _on_request(self, request: Any) -> None:
        req_id = id(request)
        self._req_started[req_id] = time.perf_counter()
        self._req_started.move_to_end(req_id)
        while len(self._req_started) > MAX_INFLIGHT_REQUESTS:
            self._req_started.popitem(last=False)

        try:
            method = str(getattr(request, "method", "GET") or "GET")
            url = str(getattr(request, "url", "") or "")
            resource_type = getattr(request, "resource_type", None)
        except Exception:
            method = "GET"
            url = ""
            resource_type = None

        if url and url not in self.antibot_metrics.visited_endpoints:
            if len(self.antibot_metrics.visited_endpoints) < 1000:
                self.antibot_metrics.visited_endpoints.append(url)

        ev = NetworkEvent(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            ts=int(time.time()),
            event_type="request",
            method=method,
            url=url,
            resource_type=str(resource_type) if resource_type else None,
        )
        self._network_events.append(ev)
        dumped = ev.model_dump()
        self._append_jsonl(self.network_jsonl, dumped)
        self._emit_sync("capture.network", "network.request", dumped)

    def _on_response(self, response: Any) -> None:
        self.requests_count += 1
        try:
            self.antibot_metrics.check_response(response)
        except Exception:
            pass

        try:
            req = getattr(response, "request", None)
            req_id = id(req) if req is not None else 0
            started = self._req_started.get(req_id)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2) if started is not None else None
            method = str(getattr(req, "method", "GET") or "GET") if req is not None else "GET"
            resource_type = getattr(req, "resource_type", None) if req is not None else None
            url = str(getattr(response, "url", "") or "")
            status_code = int(getattr(response, "status", 0) or 0)
        except Exception:
            latency_ms = None
            method = "GET"
            resource_type = None
            url = ""
            status_code = 0

        if latency_ms is not None and latency_ms >= 0:
            self._latencies_ms.append(latency_ms)

        is_blocked = status_code in BLOCK_STATUS_CODES
        is_error = status_code >= 400
        if is_blocked:
            self.blocks_count += 1
        if is_error:
            self.errors_count += 1

        ev = NetworkEvent(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            ts=int(time.time()),
            event_type="response",
            method=method,
            url=url,
            resource_type=str(resource_type) if resource_type else None,
            status=status_code or None,
            latency_ms=latency_ms,
        )
        self._network_events.append(ev)
        dumped = ev.model_dump()
        self._append_jsonl(self.network_jsonl, dumped)
        self._emit_sync("capture.network", "network.response", dumped)
        self._notify_http_hook(status_code or None, is_error, is_blocked)

    def _on_requestfailed(self, request: Any) -> None:
        self.requests_count += 1
        self.errors_count += 1
        req_id = id(request)
        started = self._req_started.pop(req_id, None)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2) if started is not None else None
        try:
            method = str(getattr(request, "method", "GET") or "GET")
            url = str(getattr(request, "url", "") or "")
            resource_type = getattr(request, "resource_type", None)
            failure = getattr(request, "failure", None)
            failure_text = str(failure) if failure else "requestfailed"
        except Exception:
            method = "GET"
            url = ""
            resource_type = None
            failure_text = "requestfailed"

        ev = NetworkEvent(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            ts=int(time.time()),
            event_type="requestfailed",
            method=method,
            url=url,
            resource_type=str(resource_type) if resource_type else None,
            latency_ms=latency_ms,
            failure_text=failure_text,
        )
        self._network_events.append(ev)
        dumped = ev.model_dump()
        self._append_jsonl(self.network_jsonl, dumped)
        self._emit_sync("capture.network", "network.requestfailed", dumped)
        self._notify_http_hook(None, True, False)

    def _on_requestfinished(self, request: Any) -> None:
        req_id = id(request)
        started = self._req_started.pop(req_id, None)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2) if started is not None else None
        try:
            method = str(getattr(request, "method", "GET") or "GET")
            url = str(getattr(request, "url", "") or "")
            resource_type = getattr(request, "resource_type", None)
        except Exception:
            method = "GET"
            url = ""
            resource_type = None

        ev = NetworkEvent(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            ts=int(time.time()),
            event_type="requestfinished",
            method=method,
            url=url,
            resource_type=str(resource_type) if resource_type else None,
            latency_ms=latency_ms,
        )
        self._network_events.append(ev)
        dumped = ev.model_dump()
        self._append_jsonl(self.network_jsonl, dumped)
        self._emit_sync("capture.network", "network.requestfinished", dumped)

    def _on_framenavigated(self, page: Any, frame: Any) -> None:
        try:
            if getattr(page, "main_frame", None) is not None and frame != page.main_frame:
                return
            url = str(getattr(frame, "url", "") or "")
        except Exception:
            url = ""
        self._record_browser_event("framenavigated", page_url=url)

    def _on_page_lifecycle(self, page: Any, event_type: str) -> None:
        try:
            url = str(getattr(page, "url", "") or "")
        except Exception:
            url = ""
        self._record_browser_event(event_type, page_url=url)

    def _on_page_closed(self, page: Any) -> None:
        pid = id(page)
        self._attached_page_ids.discard(pid)
        self._cdp_sessions.pop(pid, None)
        try:
            url = str(getattr(page, "url", "") or "")
        except Exception:
            url = ""
        self._record_browser_event("page-closed", page_url=url)

    def _on_dialog(self, page: Any, dialog: Any) -> None:
        try:
            dlg_type = str(getattr(dialog, "type", "dialog") or "dialog")
            message = str(getattr(dialog, "message", "") or "")
            url = str(getattr(page, "url", "") or "")
        except Exception:
            dlg_type = "dialog"
            message = ""
            url = ""
        self._record_browser_event(
            "dialog",
            page_url=url,
            details={"dialog_type": dlg_type, "message": message[:500]},
        )

        async def _dismiss() -> None:
            try:
                await dialog.dismiss()
            except Exception:
                pass

        self._spawn_task(_dismiss())

    def _on_download(self, download: Any) -> None:
        self._spawn_task(self._handle_download(download))

    def _unique_download_path(self, filename: str) -> tuple[str, Path]:
        candidate_name = filename
        dest = self.downloads_dir / candidate_name
        if not dest.exists():
            return candidate_name, dest
        stem, dot, ext = candidate_name.partition(".")
        for idx in range(1, 1000):
            alt = f"{stem}_{idx}.{ext}" if dot else f"{stem}_{idx}"
            alt_path = self.downloads_dir / alt
            if not alt_path.exists():
                return alt, alt_path
        unique = f"{uuid.uuid4().hex[:6]}_{candidate_name}"
        return unique, self.downloads_dir / unique

    async def _handle_download(self, download: Any) -> None:
        dl_id = uuid.uuid4().hex[:12]
        now = int(time.time())
        try:
            suggested = str(getattr(download, "suggested_filename", "") or f"download_{dl_id}.bin")
            url = str(getattr(download, "url", "") or "")
        except Exception:
            suggested = f"download_{dl_id}.bin"
            url = ""

        safe_name = sanitize_filename(suggested, default=f"download_{dl_id}.bin")
        saved_name, dest_path = self._unique_download_path(safe_name)
        url_path = (
            f"/api/artifacts/file?session_id={urllib.parse.quote(self.session_id)}"
            f"&kind=downloads&filename={urllib.parse.quote(saved_name)}"
        )

        try:
            await download.save_as(str(dest_path))
            size_bytes = dest_path.stat().st_size if dest_path.exists() else 0
            sha256 = _compute_sha256(dest_path) if dest_path.exists() else None
            record = DownloadRecord(
                id=dl_id,
                session_id=self.session_id,
                ts=now,
                suggested_filename=suggested,
                saved_filename=saved_name,
                url=url or None,
                url_path=url_path,
                size_bytes=size_bytes,
                sha256=sha256,
                status="completed",
                error=None,
            )
            self.downloads_count += 1
            self._downloads.append(record)
            dumped = record.model_dump()
            self._append_jsonl(self.downloads_jsonl, dumped)
            await self._emit("capture.download", "download.completed", dumped)
        except Exception as exc:
            record = DownloadRecord(
                id=dl_id,
                session_id=self.session_id,
                ts=now,
                suggested_filename=suggested,
                saved_filename=saved_name,
                url=url or None,
                url_path=None,
                size_bytes=0,
                sha256=None,
                status="failed",
                error=str(exc),
            )
            self._downloads.append(record)
            dumped = record.model_dump()
            self._append_jsonl(self.downloads_jsonl, dumped)
            await self._emit("capture.download", "download.failed", dumped)

    def _resolve_active_page(self, page: Any = None) -> Any:
        if page is not None:
            try:
                if not page.is_closed():
                    return page
            except Exception:
                pass
        if self._context is None:
            return None
        try:
            pages = list(getattr(self._context, "pages", []) or [])
        except Exception:
            return None
        for candidate in reversed(pages):
            try:
                if not candidate.is_closed():
                    return candidate
            except Exception:
                continue
        return None

    async def take_screenshot(
        self,
        page: Any = None,
        full_page: bool = False,
        reason: str = "manual",
    ) -> Optional[ScreenshotRecord]:
        """Capture a PNG screenshot safely, ignoring TargetClosedError when browser closes mid-capture."""
        target_page = self._resolve_active_page(page)
        if target_page is None:
            return None

        shot_id = uuid.uuid4().hex[:12]
        now = int(time.time())
        filename = sanitize_filename(f"shot_{now}_{shot_id}.png", default=f"shot_{shot_id}.png")
        dest_path = self.screenshots_dir / filename

        try:
            page_url = str(getattr(target_page, "url", "") or "") or None
            await target_page.screenshot(path=str(dest_path), full_page=bool(full_page))
        except Exception as exc:
            if _is_target_closed_error(exc):
                log.debug("Ignoring closed target during screenshot (%s): %s", self.session_id, exc)
                return None
            raise

        size_bytes = dest_path.stat().st_size if dest_path.exists() else 0
        url_path = (
            f"/api/artifacts/file?session_id={urllib.parse.quote(self.session_id)}"
            f"&kind=screenshots&filename={urllib.parse.quote(filename)}"
        )
        record = ScreenshotRecord(
            id=shot_id,
            session_id=self.session_id,
            ts=now,
            filename=filename,
            url_path=url_path,
            page_url=page_url,
            full_page=bool(full_page),
            reason=reason,
            size_bytes=size_bytes,
        )
        self.screenshots_count += 1
        self._screenshots.append(record)
        dumped = record.model_dump()
        self._append_jsonl(self.screenshots_jsonl, dumped)
        await self._emit("capture.screenshot", "screenshot.captured", dumped)
        return record

    def start_screenshot_loop(self, interval_sec: float) -> None:
        if interval_sec <= 0 or self._screenshot_task is not None:
            return

        async def _loop() -> None:
            while not self._stopped:
                await asyncio.sleep(interval_sec)
                if self._stopped:
                    break
                try:
                    await self.take_screenshot(full_page=False, reason="interval")
                except Exception as exc:
                    if not _is_target_closed_error(exc):
                        log.debug("Interval screenshot failed (%s): %s", self.session_id, exc)

        self._screenshot_task = asyncio.create_task(_loop())

    async def stop(self) -> None:
        self._stopped = True
        if self._screenshot_task is not None:
            self._screenshot_task.cancel()
            try:
                await self._screenshot_task
            except asyncio.CancelledError:
                pass
            self._screenshot_task = None

        pending = [t for t in list(self._background_tasks) if not t.done()]
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=3.0,
                )
            except asyncio.TimeoutError:
                for t in pending:
                    t.cancel()

    def get_console_entries(self, limit: int = 200) -> list[ConsoleEntry]:
        safe_limit = max(1, min(MAX_CONSOLE_BUFFER, int(limit)))
        return list(self._console_entries)[-safe_limit:]

    def get_network_events(self, limit: int = 200) -> list[NetworkEvent]:
        safe_limit = max(1, min(MAX_NETWORK_BUFFER, int(limit)))
        return list(self._network_events)[-safe_limit:]

    def get_browser_events(self, limit: int = 200) -> list[BrowserEvent]:
        safe_limit = max(1, min(MAX_BROWSER_EVENT_BUFFER, int(limit)))
        return list(self._browser_events)[-safe_limit:]

    def get_screenshots(self) -> list[ScreenshotRecord]:
        return list(self._screenshots)

    def get_downloads(self) -> list[DownloadRecord]:
        return list(self._downloads)

    def get_recent_latencies(self) -> list[float]:
        return list(self._latencies_ms)


__all__ = [
    "CaptureCollector",
    "HttpEventHook",
]
