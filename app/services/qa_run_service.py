"""Orchestration service for QA automation runs, continuous loops, logs, and artifacts."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.config import AppSettings
from app.db import DatabaseManager
from app.models import (
    AppConfigModel,
    EventCallback,
    QaRunKind,
    QaRunLogEntry,
    QaRunPresetInfo,
    QaRunRequest,
    QaRunStatus,
    QaRunSummary,
    VpnRotateRequest,
    WsEnvelope,
)
from app.services.profile_service import ProfileService
from app.services.qa_helpers import QaRunCancelled, QaRunContext
from app.services.qa_runners import QA_RUN_PRESETS, QA_RUNNER_FUNCS
from app.services.qa_targets import QaTargetsService
from app.services.session_manager import SessionManager
from app.services.vpn_fleet import VpnFleet
from app.storage import StoragePaths, safe_join, sanitize_identifier

log = logging.getLogger(__name__)


@dataclass
class _ActiveQaRun:
    summary: QaRunSummary
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task[Any]] = None
    logs: deque[QaRunLogEntry] = field(default_factory=lambda: deque(maxlen=1000))


class QaRunService:
    """Manages lifecycle, continuous loops, DB persistence, logs, and artifacts for QA runs."""

    def __init__(
        self,
        *,
        storage: StoragePaths,
        db: DatabaseManager,
        settings: AppSettings,
        session_manager: SessionManager,
        vpn_fleet: VpnFleet,
        profile_service: ProfileService,
        targets_service: QaTargetsService,
        on_event: Optional[EventCallback] = None,
    ) -> None:
        self.storage = storage
        self.db = db
        self.settings = settings
        self.session_manager = session_manager
        self.vpn_fleet = vpn_fleet
        self.profile_service = profile_service
        self.targets_service = targets_service
        self.on_event = on_event
        self._active: dict[str, _ActiveQaRun] = {}

    @staticmethod
    def list_presets() -> list[QaRunPresetInfo]:
        return list(QA_RUN_PRESETS.values())

    async def _emit(self, event_type: str, run_id: str, data: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic="qa_run",
                    type=event_type,
                    ts=int(time.time()),
                    session_id=None,
                    data={"run_id": run_id, **data},
                )
            )
        except Exception:
            log.debug("QaRunService event emit failed", exc_info=True)

    async def reconcile_stale_runs(self) -> int:
        now = int(time.time())
        updated = await self.db.execute(
            """
            UPDATE qa_runs
            SET status = 'cancelled',
                ended_at = COALESCE(ended_at, ?),
                error_message = COALESCE(error_message, 'Interrupted by server restart')
            WHERE status IN ('queued', 'running', 'stopping')
            """,
            (now,),
        )
        return max(0, int(updated))

    async def shutdown(self) -> None:
        for run_id in list(self._active.keys()):
            try:
                await self.stop_run(run_id, wait_timeout=5.0)
            except Exception as exc:
                log.debug("Error stopping QA run %s on shutdown: %s", run_id, exc)

    def _build_run_config(self, req: QaRunRequest, preset: QaRunPresetInfo) -> AppConfigModel:
        cfg = self.settings.get_unmasked_config()
        cfg.browser.engine = req.engine or preset.default_engine
        if req.headless is not None:
            cfg.browser.headless = req.headless
        else:
            cfg.browser.headless = preset.default_headless
        if req.proxy_mode is not None:
            cfg.proxy.mode = req.proxy_mode
        if req.worker_index is not None:
            cfg.proxy.worker_index = req.worker_index
        if req.country:
            cfg.proxy.country = req.country
        return cfg

    async def _persist_summary(self, summary: QaRunSummary) -> None:
        await self.db.execute(
            """
            INSERT INTO qa_runs (
                id, kind, label, status, engine, headless, proxy_mode,
                loop_enabled, loop_interval_sec, cycle_count, started_at, ended_at,
                params_json, summary_json, artifact_dir, session_ids_json, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                cycle_count = excluded.cycle_count,
                ended_at = excluded.ended_at,
                summary_json = excluded.summary_json,
                session_ids_json = excluded.session_ids_json,
                error_message = excluded.error_message
            """,
            (
                summary.id,
                summary.kind,
                summary.label,
                summary.status,
                summary.engine,
                1 if summary.headless else 0,
                summary.proxy_mode,
                1 if summary.loop_enabled else 0,
                summary.loop_interval_sec,
                summary.cycle_count,
                summary.started_at,
                summary.ended_at,
                json.dumps(summary.params, ensure_ascii=False),
                json.dumps(summary.summary, ensure_ascii=False),
                summary.artifact_dir,
                json.dumps(summary.session_ids, ensure_ascii=False),
                summary.error_message,
            ),
        )

    async def start_run(self, req: QaRunRequest) -> QaRunSummary:
        if req.kind not in QA_RUNNER_FUNCS:
            raise ValueError(f"Unknown QA run kind: {req.kind!r}")
        preset = QA_RUN_PRESETS[req.kind]
        cfg = self._build_run_config(req, preset)

        merged_params = dict(preset.default_params)
        merged_params.update(req.params or {})
        if req.profile_id:
            merged_params.setdefault("profile_id", req.profile_id)

        run_id = f"qa_{uuid.uuid4().hex[:12]}"
        artifact_dir = safe_join(self.storage.qa_runs_dir, run_id)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        started_at = int(time.time())

        summary = QaRunSummary(
            id=run_id,
            kind=req.kind,
            label=(req.label or preset.title).strip() or preset.title,
            status="running",
            engine=cfg.browser.engine,
            headless=bool(cfg.browser.headless),
            proxy_mode=cfg.proxy.mode,
            loop_enabled=bool(req.loop_enabled),
            loop_interval_sec=int(req.loop_interval_sec if req.loop_enabled else 0),
            cycle_count=0,
            started_at=started_at,
            params=merged_params,
            summary={},
            artifact_dir=str(artifact_dir),
            session_ids=[],
        )

        active = _ActiveQaRun(summary=summary)
        self._active[run_id] = active
        await self._persist_summary(summary)
        await self._emit("qa_run.started", run_id, summary.model_dump())

        active.task = asyncio.create_task(
            self._execute_run_loop(active, cfg, req),
            name=f"qa-run-{run_id}",
        )
        return summary.model_copy(deep=True)

    async def _append_log(
        self,
        active: _ActiveQaRun,
        level: str,
        message: str,
        session_id: Optional[str],
        data: dict[str, Any],
    ) -> None:
        entry = QaRunLogEntry(
            ts=int(time.time()),
            level=level.upper(),
            message=message,
            cycle=max(1, active.summary.cycle_count),
            session_id=session_id,
            data=data,
        )
        active.logs.append(entry)
        log_path = Path(active.summary.artifact_dir) / "run.log.jsonl"
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(entry.model_dump_json() + "\n")
        except Exception:
            pass
        await self._emit("qa_run.log", active.summary.id, entry.model_dump())

    async def _execute_run_loop(
        self,
        active: _ActiveQaRun,
        cfg: AppConfigModel,
        req: QaRunRequest,
    ) -> None:
        summary = active.summary
        runner = QA_RUNNER_FUNCS[summary.kind]
        artifact_dir = Path(summary.artifact_dir)
        max_cycles = int(req.loop_max_cycles or 0) if req.loop_enabled else 1
        final_status: QaRunStatus = "completed"

        try:
            while not active.stop_event.is_set():
                summary.cycle_count += 1
                cycle_num = summary.cycle_count
                await self._persist_summary(summary)

                if req.rotate_vpn_each_cycle and cfg.proxy.mode == "privado_fleet" and cycle_num > 1:
                    await self._append_log(active, "INFO", f"Rotating PrivadoVPN exit before cycle {cycle_num}...", None, {})
                    try:
                        await self.vpn_fleet.rotate_exit(
                            VpnRotateRequest(
                                mode="list",
                                worker_index=cfg.proxy.worker_index,
                                country=cfg.proxy.country,
                                city=cfg.proxy.city,
                            )
                        )
                    except Exception as rot_exc:
                        await self._append_log(active, "WARN", f"Pre-cycle VPN rotation skipped/failed: {rot_exc}", None, {})

                targets = self.targets_service.load()

                async def _log_cb(level: str, msg: str, sess_id: Optional[str], data: dict[str, Any]) -> None:
                    await self._append_log(active, level, msg, sess_id, data)

                async def _sess_cb(sess_id: str) -> None:
                    if sess_id not in summary.session_ids:
                        summary.session_ids.append(sess_id)
                        await self._persist_summary(summary)

                async def _prog_cb(prog: dict[str, Any]) -> None:
                    summary.summary = prog
                    await self._persist_summary(summary)
                    await self._emit("qa_run.progress", summary.id, summary.model_dump())

                ctx = QaRunContext(
                    run_id=summary.id,
                    cycle=cycle_num,
                    artifact_dir=artifact_dir,
                    cfg=cfg.model_copy(deep=True),
                    targets=targets,
                    params=dict(summary.params),
                    session_manager=self.session_manager,
                    vpn_fleet=self.vpn_fleet,
                    profile_service=self.profile_service,
                    stop_event=active.stop_event,
                    _log_cb=_log_cb,
                    _session_cb=_sess_cb,
                    _progress_cb=_prog_cb,
                )

                await self._append_log(active, "INFO", f"Starting cycle {cycle_num} ({summary.kind})", None, {})
                cycle_result = await runner(ctx)
                summary.summary = cycle_result

                if cycle_result.get("challenge_detected"):
                    final_status = "challenge_detected"
                    if not req.loop_enabled:
                        break

                if not req.loop_enabled:
                    break
                if max_cycles > 0 and cycle_num >= max_cycles:
                    break

                await self._append_log(
                    active,
                    "INFO",
                    f"Cycle {cycle_num} complete; waiting {req.loop_interval_sec}s before next cycle",
                    None,
                    {},
                )
                try:
                    await asyncio.wait_for(active.stop_event.wait(), timeout=float(req.loop_interval_sec))
                    break
                except asyncio.TimeoutError:
                    continue

            if active.stop_event.is_set():
                final_status = "cancelled"
        except (QaRunCancelled, asyncio.CancelledError):
            final_status = "cancelled"
            await self._append_log(active, "WARN", "QA run cancelled.", None, {})
        except Exception as exc:
            final_status = "failed"
            summary.error_message = str(exc)
            await self._append_log(active, "ERROR", f"QA run failed: {exc}", None, {})
        finally:
            summary.status = final_status
            summary.ended_at = int(time.time())
            await self._persist_summary(summary)
            event_name = {
                "completed": "qa_run.completed",
                "challenge_detected": "qa_run.completed",
                "cancelled": "qa_run.stopped",
                "failed": "qa_run.failed",
            }.get(final_status, "qa_run.completed")
            await self._emit(event_name, summary.id, summary.model_dump())
            self._active.pop(summary.id, None)

    async def stop_run(self, run_id: str, wait_timeout: float = 8.0) -> QaRunSummary:
        active = self._active.get(run_id)
        if active is None:
            existing = await self.get_run(run_id)
            if existing is None:
                raise KeyError(f"QA run not found: {run_id}")
            return existing

        active.summary.status = "stopping"
        active.stop_event.set()
        await self._persist_summary(active.summary)

        # Stop any child sessions still running for this QA run
        for sid in list(active.summary.session_ids):
            if self.session_manager.get_live_handle(sid) is not None:
                try:
                    await self.session_manager.stop_session(sid)
                except Exception:
                    pass

        if active.task is not None and not active.task.done():
            active.task.cancel()
            try:
                await asyncio.wait_for(active.task, timeout=wait_timeout)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass

        refreshed = await self.get_run(run_id)
        return refreshed or active.summary

    def _row_to_summary(self, row: Any) -> QaRunSummary:
        return QaRunSummary(
            id=row["id"],
            kind=row["kind"],
            label=row["label"],
            status=row["status"],
            engine=row["engine"],
            headless=bool(row["headless"]),
            proxy_mode=row["proxy_mode"],
            loop_enabled=bool(row["loop_enabled"]),
            loop_interval_sec=int(row["loop_interval_sec"] or 0),
            cycle_count=int(row["cycle_count"] or 0),
            started_at=int(row["started_at"]),
            ended_at=int(row["ended_at"]) if row["ended_at"] is not None else None,
            params=json.loads(row["params_json"] or "{}"),
            summary=json.loads(row["summary_json"] or "{}"),
            artifact_dir=row["artifact_dir"],
            session_ids=json.loads(row["session_ids_json"] or "[]"),
            error_message=row["error_message"],
        )

    async def list_runs(self, limit: int = 50) -> list[QaRunSummary]:
        rows = await self.db.fetchall(
            "SELECT * FROM qa_runs ORDER BY started_at DESC LIMIT ?",
            (max(1, min(500, int(limit))),),
        )
        out: list[QaRunSummary] = []
        for r in rows:
            item = self._row_to_summary(r)
            active = self._active.get(item.id)
            if active is not None:
                out.append(active.summary.model_copy(deep=True))
            else:
                out.append(item)
        return out

    async def get_run(self, run_id: str) -> Optional[QaRunSummary]:
        active = self._active.get(run_id)
        if active is not None:
            return active.summary.model_copy(deep=True)
        row = await self.db.fetchone("SELECT * FROM qa_runs WHERE id = ?", (run_id,))
        return self._row_to_summary(row) if row else None

    async def get_logs(self, run_id: str, limit: int = 500) -> list[QaRunLogEntry]:
        active = self._active.get(run_id)
        if active is not None:
            return list(active.logs)[-limit:]

        run = await self.get_run(run_id)
        if run is None:
            raise KeyError(f"QA run not found: {run_id}")
        log_path = Path(run.artifact_dir) / "run.log.jsonl"
        if not log_path.exists():
            return []
        entries: list[QaRunLogEntry] = []
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entries.append(QaRunLogEntry.model_validate_json(stripped))
            except Exception:
                continue
        return entries

    async def list_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        run = await self.get_run(run_id)
        if run is None:
            raise KeyError(f"QA run not found: {run_id}")
        root = Path(run.artifact_dir).resolve()
        if not root.exists():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            st = p.stat()
            items.append(
                {
                    "name": rel,
                    "size_bytes": st.st_size,
                    "updated_at": int(st.st_mtime),
                }
            )
        return items

    async def resolve_artifact_file(self, run_id: str, rel_path: str) -> Path:
        run = await self.get_run(run_id)
        if run is None:
            raise KeyError(f"QA run not found: {run_id}")
        raw = str(rel_path or "").strip().replace("\\", "/")
        if not raw or raw.startswith("/") or ".." in raw or "\x00" in raw:
            raise ValueError(f"Unsafe artifact path: {rel_path!r}")
        parts = [seg for seg in raw.split("/") if seg]
        if not parts:
            raise ValueError(f"Empty artifact path: {rel_path!r}")
        base = Path(run.artifact_dir).resolve()
        target = safe_join(base, *parts)
        if not target.is_relative_to(base):
            raise ValueError("Artifact path escapes run directory.")
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {rel_path}")
        return target

    async def delete_run(self, run_id: str) -> bool:
        if run_id in self._active:
            raise RuntimeError("Cannot delete an active QA run; stop it first.")
        run = await self.get_run(run_id)
        if run is None:
            return False
        await self.db.execute("DELETE FROM qa_runs WHERE id = ?", (run_id,))
        try:
            art = Path(run.artifact_dir).resolve()
            if art.exists() and art.is_relative_to(self.storage.qa_runs_dir.resolve()):
                shutil.rmtree(art, ignore_errors=True)
        except Exception:
            pass
        return True


__all__ = ["QaRunService"]
