"""Time-series metrics aggregator with 1s ring buffer, 5s/60s SQLite rollups, and export."""

from __future__ import annotations

import asyncio
import csv
import inspect
import io
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from app.db import DatabaseManager
from app.models import (
    EventCallback,
    MetricSample,
    MetricsSummary,
    RotationEventRecord,
    SessionTelemetrySnapshot,
    WsEnvelope,
)

log = logging.getLogger(__name__)

WINDOW_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 5 * 60,
    "15m": 15 * 60,
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
}

MAX_RING_SAMPLES = 3600
FLUSH_RESOLUTION_SEC = 5
ROLLUP_RESOLUTION_SEC = 60
ROLLUP_BUCKET_COUNT = 12  # 12 x 5s = 60s

SnapshotProvider = Callable[[], list[SessionTelemetrySnapshot]]
HealthyExitsProvider = Callable[[], int | Awaitable[int]]


def parse_window_seconds(window: str) -> tuple[str, int]:
    cleaned = str(window or "15m").strip().lower()
    if cleaned not in WINDOW_SECONDS:
        allowed = ", ".join(WINDOW_SECONDS.keys())
        raise ValueError(f"Unsupported metrics window {window!r}; expected one of: {allowed}.")
    return cleaned, WINDOW_SECONDS[cleaned]


def _compute_p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values if v >= 0)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, int(math.ceil(0.95 * len(ordered))) - 1))
    return round(ordered[idx], 2)


def _compute_avg(values: list[float]) -> float:
    cleaned = [float(v) for v in values if v >= 0]
    if not cleaned:
        return 0.0
    return round(sum(cleaned) / len(cleaned), 2)


@dataclass
class _SessionBaseline:
    bytes_tx: int = 0
    bytes_rx: int = 0
    requests_count: int = 0
    errors_count: int = 0
    blocks_count: int = 0
    last_seen_mono: float = 0.0


class MetricsService:
    """Collects session telemetry, emits 1s WS ticks, and persists 5s/60s SQLite rollups."""

    def __init__(
        self,
        db: DatabaseManager,
        on_event: Optional[EventCallback] = None,
        snapshot_provider: Optional[SnapshotProvider] = None,
        healthy_exits_provider: Optional[HealthyExitsProvider] = None,
        sample_interval_sec: float = 1.0,
        flush_interval_sec: int = FLUSH_RESOLUTION_SEC,
        max_ring_size: int = MAX_RING_SAMPLES,
    ) -> None:
        self.db = db
        self.on_event = on_event
        self.snapshot_provider = snapshot_provider
        self.healthy_exits_provider = healthy_exits_provider
        self.sample_interval_sec = max(0.1, float(sample_interval_sec))
        self.flush_interval_sec = max(1, int(flush_interval_sec))

        self._ring: deque[MetricSample] = deque(maxlen=max(10, int(max_ring_size)))
        self._baselines: dict[str, _SessionBaseline] = {}

        self._cumulative_tx_total: int = 0
        self._cumulative_rx_total: int = 0

        self._pending_tx_delta: int = 0
        self._pending_rx_delta: int = 0
        self._pending_requests_delta: int = 0
        self._pending_errors_delta: int = 0
        self._pending_blocks_delta: int = 0
        self._pending_latencies: list[float] = []
        self._seen_in_tick: set[str] = set()

        self._bucket_5s: list[MetricSample] = []
        self._bucket_60s: list[MetricSample] = []

        self._last_sample_mono: Optional[float] = None
        self._sampler_task: Optional[asyncio.Task[Any]] = None
        self._running: bool = False
        self._initialized_totals: bool = False

    def set_event_callback(self, on_event: Optional[EventCallback]) -> None:
        self.on_event = on_event

    def set_providers(
        self,
        snapshot_provider: Optional[SnapshotProvider] = None,
        healthy_exits_provider: Optional[HealthyExitsProvider] = None,
    ) -> None:
        if snapshot_provider is not None:
            self.snapshot_provider = snapshot_provider
        if healthy_exits_provider is not None:
            self.healthy_exits_provider = healthy_exits_provider

    async def _load_initial_totals(self) -> None:
        if self._initialized_totals:
            return
        self._initialized_totals = True
        try:
            row = await self.db.fetchone(
                """
                SELECT COALESCE(MAX(bytes_tx_total), 0) AS tx_total,
                       COALESCE(MAX(bytes_rx_total), 0) AS rx_total
                FROM metric_samples
                WHERE session_id IS NULL
                """
            )
            if row is not None:
                self._cumulative_tx_total = max(self._cumulative_tx_total, int(row["tx_total"] or 0))
                self._cumulative_rx_total = max(self._cumulative_rx_total, int(row["rx_total"] or 0))
        except Exception as exc:
            log.debug("Could not load historical metric totals: %s", exc)

    async def start(self) -> None:
        if self._running:
            return
        await self._load_initial_totals()
        self._running = True
        self._last_sample_mono = time.monotonic()
        self._sampler_task = asyncio.create_task(self._sampler_loop())

    async def stop(self) -> None:
        self._running = False
        if self._sampler_task is not None:
            self._sampler_task.cancel()
            try:
                await self._sampler_task
            except asyncio.CancelledError:
                pass
            self._sampler_task = None

        await self.flush_pending()

    def record_snapshot(self, snapshot: SessionTelemetrySnapshot) -> None:
        """MetricsHook-compatible ingestion of per-session cumulative telemetry."""
        now_mono = time.monotonic()
        sid = snapshot.session_id
        prev = self._baselines.get(sid)

        if prev is None:
            tx_delta = max(0, int(snapshot.bytes_tx))
            rx_delta = max(0, int(snapshot.bytes_rx))
            req_delta = max(0, int(snapshot.requests_count))
            err_delta = max(0, int(snapshot.errors_count))
            blk_delta = max(0, int(snapshot.blocks_count))
            self._baselines[sid] = _SessionBaseline(
                bytes_tx=max(0, int(snapshot.bytes_tx)),
                bytes_rx=max(0, int(snapshot.bytes_rx)),
                requests_count=max(0, int(snapshot.requests_count)),
                errors_count=max(0, int(snapshot.errors_count)),
                blocks_count=max(0, int(snapshot.blocks_count)),
                last_seen_mono=now_mono,
            )
        else:
            tx_delta = max(0, int(snapshot.bytes_tx) - prev.bytes_tx)
            rx_delta = max(0, int(snapshot.bytes_rx) - prev.bytes_rx)
            req_delta = max(0, int(snapshot.requests_count) - prev.requests_count)
            err_delta = max(0, int(snapshot.errors_count) - prev.errors_count)
            blk_delta = max(0, int(snapshot.blocks_count) - prev.blocks_count)
            prev.bytes_tx = max(prev.bytes_tx, int(snapshot.bytes_tx))
            prev.bytes_rx = max(prev.bytes_rx, int(snapshot.bytes_rx))
            prev.requests_count = max(prev.requests_count, int(snapshot.requests_count))
            prev.errors_count = max(prev.errors_count, int(snapshot.errors_count))
            prev.blocks_count = max(prev.blocks_count, int(snapshot.blocks_count))
            prev.last_seen_mono = now_mono

        self._cumulative_tx_total += tx_delta
        self._cumulative_rx_total += rx_delta
        self._pending_tx_delta += tx_delta
        self._pending_rx_delta += rx_delta
        self._pending_requests_delta += req_delta
        self._pending_errors_delta += err_delta
        self._pending_blocks_delta += blk_delta
        self._seen_in_tick.add(sid)

        if snapshot.latencies_ms:
            # Keep bounded recent latency window for the tick
            self._pending_latencies.extend(snapshot.latencies_ms[-200:])
            if len(self._pending_latencies) > 2000:
                self._pending_latencies = self._pending_latencies[-2000:]

    async def _resolve_healthy_exits(self) -> int:
        if self.healthy_exits_provider is None:
            return 0
        try:
            res = self.healthy_exits_provider()
            if inspect.isawaitable(res):
                res = await res
            return max(0, int(res or 0))
        except Exception:
            return 0

    async def _emit_tick(self, sample: MetricSample) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic="metrics",
                    type="metrics.tick",
                    ts=sample.ts,
                    session_id=None,
                    data=sample.model_dump(),
                )
            )
        except Exception:
            log.debug("MetricsService on_event callback failed", exc_info=True)

    @staticmethod
    def _aggregate_samples(samples: list[MetricSample], span_sec: float) -> MetricSample:
        last = samples[-1]
        tx_delta = sum(s.bytes_tx_delta for s in samples)
        rx_delta = sum(s.bytes_rx_delta for s in samples)
        req_delta = sum(s.requests_delta for s in samples)
        err_delta = sum(s.errors_delta for s in samples)
        blk_delta = sum(s.blocks_delta for s in samples)
        safe_span = max(1.0, float(span_sec))

        non_zero_avg = [s.avg_latency_ms for s in samples if s.avg_latency_ms > 0]
        non_zero_p95 = [s.p95_latency_ms for s in samples if s.p95_latency_ms > 0]

        return MetricSample(
            ts=last.ts,
            session_id=None,
            bytes_per_sec_tx=round(tx_delta / safe_span, 2),
            bytes_per_sec_rx=round(rx_delta / safe_span, 2),
            bytes_tx_total=last.bytes_tx_total,
            bytes_rx_total=last.bytes_rx_total,
            bytes_tx_delta=tx_delta,
            bytes_rx_delta=rx_delta,
            requests_delta=req_delta,
            errors_delta=err_delta,
            blocks_delta=blk_delta,
            avg_latency_ms=_compute_avg(non_zero_avg),
            p95_latency_ms=round(max(non_zero_p95), 2) if non_zero_p95 else 0.0,
            active_sessions=max(s.active_sessions for s in samples),
            healthy_exits=last.healthy_exits,
        )

    async def _persist_sample(self, sample: MetricSample, resolution_sec: int) -> None:
        await self.db.execute(
            """
            INSERT INTO metric_samples (
                ts, session_id, resolution_sec, bytes_per_sec_tx, bytes_per_sec_rx,
                bytes_tx_total, bytes_rx_total, bytes_tx_delta, bytes_rx_delta,
                requests_delta, errors_delta, blocks_delta,
                avg_latency_ms, p95_latency_ms, active_sessions, healthy_exits
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sample.ts,
                sample.session_id,
                int(resolution_sec),
                float(sample.bytes_per_sec_tx),
                float(sample.bytes_per_sec_rx),
                int(sample.bytes_tx_total),
                int(sample.bytes_rx_total),
                int(sample.bytes_tx_delta),
                int(sample.bytes_rx_delta),
                int(sample.requests_delta),
                int(sample.errors_delta),
                int(sample.blocks_delta),
                float(sample.avg_latency_ms),
                float(sample.p95_latency_ms),
                int(sample.active_sessions),
                int(sample.healthy_exits),
            ),
        )

    async def flush_pending(self) -> None:
        """Flush buffered 5s and 60s rollups to SQLite."""
        if self._bucket_5s:
            agg_5s = self._aggregate_samples(
                self._bucket_5s,
                span_sec=max(len(self._bucket_5s) * self.sample_interval_sec, float(self.flush_interval_sec)),
            )
            self._bucket_5s.clear()
            await self._persist_sample(agg_5s, FLUSH_RESOLUTION_SEC)
            self._bucket_60s.append(agg_5s)

        if self._bucket_60s:
            agg_60s = self._aggregate_samples(
                self._bucket_60s,
                span_sec=max(len(self._bucket_60s) * FLUSH_RESOLUTION_SEC, ROLLUP_RESOLUTION_SEC),
            )
            self._bucket_60s.clear()
            await self._persist_sample(agg_60s, ROLLUP_RESOLUTION_SEC)

    async def sample_once(self) -> MetricSample:
        """Collect one 1-second sample, update ring buffer, emit WS tick, and flush rollups."""
        await self._load_initial_totals()

        now_epoch = int(time.time())
        now_mono = time.monotonic()
        dt_sec = (
            max(0.1, now_mono - self._last_sample_mono)
            if self._last_sample_mono is not None
            else self.sample_interval_sec
        )
        self._last_sample_mono = now_mono

        snaps: Optional[list[SessionTelemetrySnapshot]] = None
        if self.snapshot_provider is not None:
            try:
                snaps = self.snapshot_provider()
            except Exception as exc:
                log.debug("snapshot_provider failed: %s", exc)
                snaps = []

        if snaps is not None:
            for snap in snaps:
                self.record_snapshot(snap)
            active_sessions = len(snaps)
            # Prune baselines of sessions no longer active so memory stays bounded
            active_ids = {s.session_id for s in snaps}
            for sid in list(self._baselines.keys()):
                if sid not in active_ids and (now_mono - self._baselines[sid].last_seen_mono) > 60.0:
                    self._baselines.pop(sid, None)
        else:
            active_sessions = len(self._seen_in_tick)
            for sid in list(self._baselines.keys()):
                if (now_mono - self._baselines[sid].last_seen_mono) > 60.0:
                    self._baselines.pop(sid, None)

        healthy_exits = await self._resolve_healthy_exits()

        tx_delta = self._pending_tx_delta
        rx_delta = self._pending_rx_delta
        req_delta = self._pending_requests_delta
        err_delta = self._pending_errors_delta
        blk_delta = self._pending_blocks_delta
        latencies = list(self._pending_latencies)

        self._pending_tx_delta = 0
        self._pending_rx_delta = 0
        self._pending_requests_delta = 0
        self._pending_errors_delta = 0
        self._pending_blocks_delta = 0
        self._pending_latencies.clear()
        self._seen_in_tick.clear()

        sample = MetricSample(
            ts=now_epoch,
            session_id=None,
            bytes_per_sec_tx=round(tx_delta / dt_sec, 2),
            bytes_per_sec_rx=round(rx_delta / dt_sec, 2),
            bytes_tx_total=self._cumulative_tx_total,
            bytes_rx_total=self._cumulative_rx_total,
            bytes_tx_delta=tx_delta,
            bytes_rx_delta=rx_delta,
            requests_delta=req_delta,
            errors_delta=err_delta,
            blocks_delta=blk_delta,
            avg_latency_ms=_compute_avg(latencies),
            p95_latency_ms=_compute_p95(latencies),
            active_sessions=active_sessions,
            healthy_exits=healthy_exits,
        )
        self._ring.append(sample)
        await self._emit_tick(sample)

        self._bucket_5s.append(sample)
        if len(self._bucket_5s) >= self.flush_interval_sec:
            agg_5s = self._aggregate_samples(
                self._bucket_5s,
                span_sec=max(len(self._bucket_5s) * self.sample_interval_sec, float(self.flush_interval_sec)),
            )
            self._bucket_5s.clear()
            await self._persist_sample(agg_5s, FLUSH_RESOLUTION_SEC)
            self._bucket_60s.append(agg_5s)

            if len(self._bucket_60s) >= ROLLUP_BUCKET_COUNT:
                agg_60s = self._aggregate_samples(
                    self._bucket_60s,
                    span_sec=len(self._bucket_60s) * FLUSH_RESOLUTION_SEC,
                )
                self._bucket_60s.clear()
                await self._persist_sample(agg_60s, ROLLUP_RESOLUTION_SEC)

        return sample

    async def _sampler_loop(self) -> None:
        while self._running:
            try:
                await self.sample_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("MetricsService sampler loop error", exc_info=True)
            await asyncio.sleep(self.sample_interval_sec)

    @staticmethod
    def _row_to_sample(row: Any) -> MetricSample:
        return MetricSample(
            ts=int(row["ts"]),
            session_id=row["session_id"],
            bytes_per_sec_tx=float(row["bytes_per_sec_tx"] or 0.0),
            bytes_per_sec_rx=float(row["bytes_per_sec_rx"] or 0.0),
            bytes_tx_total=int(row["bytes_tx_total"] or 0),
            bytes_rx_total=int(row["bytes_rx_total"] or 0),
            bytes_tx_delta=int(row["bytes_tx_delta"] or 0),
            bytes_rx_delta=int(row["bytes_rx_delta"] or 0),
            requests_delta=int(row["requests_delta"] or 0),
            errors_delta=int(row["errors_delta"] or 0),
            blocks_delta=int(row["blocks_delta"] or 0),
            avg_latency_ms=float(row["avg_latency_ms"] or 0.0),
            p95_latency_ms=float(row["p95_latency_ms"] or 0.0),
            active_sessions=int(row["active_sessions"] or 0),
            healthy_exits=int(row["healthy_exits"] or 0),
        )

    async def _fetch_db_samples(self, cutoff_ts: int, resolution_sec: int) -> list[MetricSample]:
        rows = await self.db.fetchall(
            """
            SELECT ts, session_id, bytes_per_sec_tx, bytes_per_sec_rx,
                   bytes_tx_total, bytes_rx_total, bytes_tx_delta, bytes_rx_delta,
                   requests_delta, errors_delta, blocks_delta,
                   avg_latency_ms, p95_latency_ms, active_sessions, healthy_exits
            FROM metric_samples
            WHERE resolution_sec = ? AND ts >= ? AND session_id IS NULL
            ORDER BY ts ASC
            """,
            (int(resolution_sec), int(cutoff_ts)),
        )
        return [self._row_to_sample(r) for r in rows]

    async def get_timeseries(self, window: str = "15m") -> list[MetricSample]:
        _, seconds = parse_window_seconds(window)
        now = int(time.time())
        cutoff = now - seconds

        ring_samples = [s for s in self._ring if s.ts >= cutoff]

        if seconds <= 3600:
            earliest_ring_ts = ring_samples[0].ts if ring_samples else now + 1
            db_samples = await self._fetch_db_samples(cutoff, FLUSH_RESOLUTION_SEC)
            prior_db = [s for s in db_samples if s.ts < earliest_ring_ts]
            return prior_db + ring_samples

        rollup_samples = await self._fetch_db_samples(cutoff, ROLLUP_RESOLUTION_SEC)
        if not rollup_samples:
            rollup_samples = await self._fetch_db_samples(cutoff, FLUSH_RESOLUTION_SEC)

        last_db_ts = rollup_samples[-1].ts if rollup_samples else cutoff - 1
        tail_ring = [s for s in ring_samples if s.ts > last_db_ts]
        return rollup_samples + tail_ring

    async def get_summary(self, window: str = "15m") -> MetricsSummary:
        norm_window, seconds = parse_window_seconds(window)
        now = int(time.time())
        cutoff = now - seconds

        samples = await self.get_timeseries(norm_window)
        requests_total = sum(s.requests_delta for s in samples)
        errors_total = sum(s.errors_delta for s in samples)
        blocks_total = sum(s.blocks_delta for s in samples)
        error_rate = round(errors_total / requests_total, 4) if requests_total > 0 else 0.0

        non_zero_avg = [s.avg_latency_ms for s in samples if s.avg_latency_ms > 0]
        non_zero_p95 = [s.p95_latency_ms for s in samples if s.p95_latency_ms > 0]

        latest = samples[-1] if samples else None
        active_sessions = latest.active_sessions if latest else 0
        healthy_exits = latest.healthy_exits if latest else await self._resolve_healthy_exits()

        rot_row = await self.db.fetchone(
            "SELECT COUNT(*) AS cnt FROM rotation_events WHERE ts >= ?",
            (cutoff,),
        )
        rotations_total = int(rot_row["cnt"] or 0) if rot_row is not None else 0

        return MetricsSummary(
            window=norm_window,
            bytes_per_sec_tx=latest.bytes_per_sec_tx if latest else 0.0,
            bytes_per_sec_rx=latest.bytes_per_sec_rx if latest else 0.0,
            bytes_tx_total=latest.bytes_tx_total if latest else self._cumulative_tx_total,
            bytes_rx_total=latest.bytes_rx_total if latest else self._cumulative_rx_total,
            requests_total=requests_total,
            errors_total=errors_total,
            blocks_total=blocks_total,
            error_rate=error_rate,
            avg_latency_ms=_compute_avg(non_zero_avg),
            p95_latency_ms=round(max(non_zero_p95), 2) if non_zero_p95 else 0.0,
            active_sessions=active_sessions,
            healthy_exits=healthy_exits,
            rotations_total=rotations_total,
            samples=samples,
        )

    async def get_rotations(self, limit: int = 100) -> list[RotationEventRecord]:
        safe_limit = max(1, min(1000, int(limit)))
        rows = await self.db.fetchall(
            """
            SELECT id, ts, session_id, trigger, from_worker, to_worker,
                   from_ip, to_ip, country, city, success, error
            FROM rotation_events
            ORDER BY ts DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        return [
            RotationEventRecord(
                id=str(r["id"]),
                ts=int(r["ts"]),
                session_id=r["session_id"],
                trigger=str(r["trigger"]),
                from_worker=r["from_worker"],
                to_worker=r["to_worker"],
                from_ip=r["from_ip"],
                to_ip=r["to_ip"],
                country=r["country"],
                city=r["city"],
                success=bool(r["success"]),
                error=r["error"],
            )
            for r in rows
        ]

    async def export_metrics(self, window: str = "15m", fmt: str = "json") -> tuple[str, str]:
        norm_fmt = str(fmt or "json").strip().lower()
        if norm_fmt not in {"json", "csv"}:
            raise ValueError(f"Unsupported export format {fmt!r}; expected 'json' or 'csv'.")

        summary = await self.get_summary(window=window)
        if norm_fmt == "json":
            return json.dumps(summary.model_dump(), indent=2), "application/json"

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "ts",
                "session_id",
                "bytes_per_sec_tx",
                "bytes_per_sec_rx",
                "bytes_tx_total",
                "bytes_rx_total",
                "bytes_tx_delta",
                "bytes_rx_delta",
                "requests_delta",
                "errors_delta",
                "blocks_delta",
                "avg_latency_ms",
                "p95_latency_ms",
                "active_sessions",
                "healthy_exits",
            ]
        )
        for sample in summary.samples:
            writer.writerow(
                [
                    sample.ts,
                    sample.session_id or "",
                    sample.bytes_per_sec_tx,
                    sample.bytes_per_sec_rx,
                    sample.bytes_tx_total,
                    sample.bytes_rx_total,
                    sample.bytes_tx_delta,
                    sample.bytes_rx_delta,
                    sample.requests_delta,
                    sample.errors_delta,
                    sample.blocks_delta,
                    sample.avg_latency_ms,
                    sample.p95_latency_ms,
                    sample.active_sessions,
                    sample.healthy_exits,
                ]
            )
        return buf.getvalue(), "text/csv"


__all__ = [
    "FLUSH_RESOLUTION_SEC",
    "MAX_RING_SAMPLES",
    "MetricsService",
    "ROLLUP_RESOLUTION_SEC",
    "WINDOW_SECONDS",
    "parse_window_seconds",
]
