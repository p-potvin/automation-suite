"""Playwright/Patchright codegen subprocess runner with live event streaming and temp storage cleanup."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Optional

from app.config import redact_proxy_url
from app.models import CodegenStartRequest, CodegenStatus, EventCallback, WsEnvelope
from app.services.cookie_service import CookieService, merge_cookies
from app.services.profile_service import ProfileService
from app.storage import StoragePaths, safe_join, sanitize_identifier

log = logging.getLogger(__name__)


class CodegenAlreadyRunningError(RuntimeError):
    """Raised when a codegen recorder process is already active."""


class CodegenValidationError(ValueError):
    """Raised when codegen arguments or output names are invalid."""


def _slug_from_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "page"
    except Exception:
        host = "page"
    return sanitize_identifier(host.replace(".", "_"), default="page", max_length=40)


class CodegenService:
    """Manages patchright/playwright codegen subprocesses and temp storage_state cleanup."""

    def __init__(
        self,
        storage: StoragePaths,
        cookie_service: Optional[CookieService] = None,
        profile_service: Optional[ProfileService] = None,
        on_event: Optional[EventCallback] = None,
    ) -> None:
        self.storage = storage
        self.cookie_service = cookie_service
        self.profile_service = profile_service
        self.on_event = on_event

        self._lock = asyncio.Lock()
        self._process: Optional[asyncio.subprocess.Process] = None
        self._monitor_task: Optional[asyncio.Task[None]] = None
        self._status = CodegenStatus(running=False)

    async def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic="codegen",
                    type=event_type,
                    data=data,
                )
            )
        except Exception:
            pass

    def _resolve_output_path(self, req: CodegenStartRequest) -> tuple[str, Path]:
        self.storage.scripts_dir.mkdir(parents=True, exist_ok=True)
        if req.output_name and req.output_name.strip():
            raw = req.output_name.strip()
            if "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
                raise CodegenValidationError(f"Invalid codegen output name: {raw!r}")
            stem = raw[:-3] if raw.lower().endswith(".py") else raw
            safe_stem = sanitize_identifier(stem, default="", max_length=80)
            if not safe_stem or safe_stem != stem:
                raise CodegenValidationError(f"Invalid codegen output name: {raw!r}")
            filename = f"{safe_stem}.py"
        else:
            slug = _slug_from_url(req.target_url)
            filename = f"recorded_{slug}_{int(time.time())}.py"

        output_path = safe_join(self.storage.scripts_dir, filename)
        if not output_path.is_relative_to(self.storage.scripts_dir.resolve()):
            raise CodegenValidationError(f"Output path escapes scripts_dir: {filename}")
        return filename, output_path

    def build_codegen_command(
        self,
        req: CodegenStartRequest,
        output_path: Path,
        proxy_url: Optional[str] = None,
        load_storage_path: Optional[Path] = None,
        save_storage_path: Optional[Path] = None,
    ) -> list[str]:
        """Construct the exact patchright/playwright codegen CLI command."""
        if req.engine == "patchright":
            cmd = [sys.executable, "-m", "patchright", "codegen"]
        else:
            cmd = [sys.executable, "-m", "playwright", "codegen", "-b", "firefox"]

        cmd.extend(["--target", "python-async", "--output", str(output_path)])

        if proxy_url:
            cmd.extend(["--proxy-server", proxy_url])
        if load_storage_path is not None:
            cmd.extend(["--load-storage", str(load_storage_path)])
        if save_storage_path is not None:
            cmd.extend(["--save-storage", str(save_storage_path)])

        if req.target_url and req.target_url.strip():
            cmd.append(req.target_url.strip())

        return cmd

    async def _prepare_temp_storage(
        self,
        job_id: str,
        req: CodegenStartRequest,
    ) -> tuple[Optional[Path], Optional[Path]]:
        """
        Prepare temporary storage_state JSON path inside StoragePaths.tmp_dir.
        Returns (tmp_storage_path, load_storage_path_if_seeded).
        """
        need_load = bool(req.profile_id or req.pool_id)
        need_save = bool(req.import_cookies_on_exit)
        if not (need_load or need_save):
            return None, None

        self.storage.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = safe_join(self.storage.tmp_dir, f"codegen_storage_{job_id}.json")

        pool_cookies: list[dict[str, Any]] = []
        if req.pool_id and self.cookie_service is not None:
            try:
                pool_cookies = await self.cookie_service.export_cookies_json(pool_id=req.pool_id)
            except Exception as exc:
                log.warning("Could not load pool cookies for codegen seed: %s", exc)

        profile_cookies: list[dict[str, Any]] = []
        if req.profile_id and self.profile_service is not None:
            try:
                profile_cookies = await self.profile_service.resolve_launch_cookies(req.profile_id)
            except Exception as exc:
                log.warning("Could not load profile cookies for codegen seed: %s", exc)

        if profile_cookies and pool_cookies:
            seed_cookies = merge_cookies(pool_cookies, profile_cookies)
        else:
            seed_cookies = profile_cookies or pool_cookies

        load_path: Optional[Path] = None
        if need_load:
            tmp_path.write_text(
                json.dumps({"cookies": seed_cookies, "origins": []}, indent=2),
                encoding="utf-8",
            )
            load_path = tmp_path

        return tmp_path, load_path

    async def _import_saved_cookies(self, tmp_path: Path, req: CodegenStartRequest) -> int:
        if not tmp_path.exists() or self.cookie_service is None:
            return 0
        if not (req.profile_id or req.pool_id):
            return 0
        try:
            raw = json.loads(tmp_path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Failed to parse temporary codegen storage JSON: %s", exc)
            return 0

        cookies = raw.get("cookies") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        if not isinstance(cookies, list) or not cookies:
            return 0
        imported_count = 0
        if req.profile_id:
            imported_count = await self.cookie_service.import_cookies_json(
                cookies,
                profile_id=req.profile_id,
                pool_id=None,
            )
        if req.pool_id:
            pool_count = await self.cookie_service.import_cookies_json(
                cookies,
                profile_id=None,
                pool_id=req.pool_id,
            )
            if not req.profile_id:
                imported_count = pool_count
        return imported_count

    @staticmethod
    def _delete_temp_storage(tmp_path: Optional[Path]) -> None:
        if tmp_path is None:
            return
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception as exc:
            log.warning("Failed to delete temp storage state %s: %s", tmp_path, exc)

    async def _pump_stream(self, stream: Optional[asyncio.StreamReader], stream_name: str, job_id: str) -> None:
        if stream is None:
            return
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                await self._emit(
                    "codegen.output",
                    {"job_id": job_id, "stream": stream_name, "line": text},
                )

    async def _monitor_process(
        self,
        proc: asyncio.subprocess.Process,
        job_id: str,
        req: CodegenStartRequest,
        tmp_storage_path: Optional[Path],
    ) -> None:
        imported_count = 0
        exit_code: Optional[int] = None
        error_msg: Optional[str] = None
        try:
            await asyncio.gather(
                self._pump_stream(proc.stdout, "stdout", job_id),
                self._pump_stream(proc.stderr, "stderr", job_id),
                return_exceptions=True,
            )
            exit_code = await proc.wait()
            if req.import_cookies_on_exit and tmp_storage_path is not None:
                imported_count = await self._import_saved_cookies(tmp_storage_path, req)
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            exit_code = proc.returncode
            raise
        except Exception as exc:
            error_msg = str(exc)
            log.error("Codegen monitor error: %s", exc)
        finally:
            # Mandatory security cleanup: delete plaintext storage_state.json immediately
            self._delete_temp_storage(tmp_storage_path)
            self._status.running = False
            self._status.finished_at = int(time.time())
            self._status.exit_code = exit_code
            self._status.imported_cookies_count = imported_count
            if error_msg:
                self._status.error = error_msg
            self._process = None
            await self._emit("codegen.finished", self._status.model_dump())

    async def start_codegen(
        self,
        req: CodegenStartRequest,
        proxy_url: Optional[str] = None,
    ) -> CodegenStatus:
        """Start codegen subprocess and monitor its output + cleanup."""
        async with self._lock:
            if self._status.running and self._process is not None and self._process.returncode is None:
                raise CodegenAlreadyRunningError("A codegen recorder session is already running.")

            parsed = urllib.parse.urlparse((req.target_url or "").strip())
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise CodegenValidationError(
                    f"target_url must be a valid http/https URL: {req.target_url!r}"
                )

            output_name, output_path = self._resolve_output_path(req)
            job_id = f"cg_{uuid.uuid4().hex[:10]}"
            tmp_storage_path, load_storage_path = await self._prepare_temp_storage(job_id, req)
            save_storage_path = tmp_storage_path if req.import_cookies_on_exit else None

            cmd = self.build_codegen_command(
                req=req,
                output_path=output_path,
                proxy_url=proxy_url,
                load_storage_path=load_storage_path,
                save_storage_path=save_storage_path,
            )

            env = os.environ.copy()
            env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(self.storage.browsers_dir))

            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
            except Exception as exc:
                self._delete_temp_storage(tmp_storage_path)
                self._status = CodegenStatus(
                    running=False,
                    job_id=job_id,
                    engine=req.engine,
                    output_name=output_name,
                    output_path=str(output_path),
                    target_url=req.target_url,
                    started_at=int(time.time()),
                    finished_at=int(time.time()),
                    error=str(exc),
                )
                raise

            self._process = proc
            self._status = CodegenStatus(
                running=True,
                job_id=job_id,
                engine=req.engine,
                output_name=output_name,
                output_path=str(output_path),
                target_url=req.target_url,
                started_at=int(time.time()),
                finished_at=None,
                exit_code=None,
                proxy_redacted=redact_proxy_url(proxy_url) if proxy_url else None,
                imported_cookies_count=0,
                error=None,
            )
            await self._emit("codegen.started", self._status.model_dump())
            self._monitor_task = asyncio.create_task(
                self._monitor_process(proc, job_id, req, tmp_storage_path)
            )
            return self._status.model_copy(deep=True)

    async def stop_codegen(self) -> CodegenStatus:
        """Terminate running codegen subprocess and wait for storage cleanup."""
        async with self._lock:
            proc = self._process
            task = self._monitor_task

        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except Exception:
                    task.cancel()
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        return self.get_status()

    def get_status(self) -> CodegenStatus:
        return self._status.model_copy(deep=True)


__all__ = [
    "CodegenAlreadyRunningError",
    "CodegenService",
    "CodegenValidationError",
]
