"""Multi-criteria VPN exit rotation engine (per_session, timed_interval, request_count, bandwidth, manual, failover)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from app.models import (
    EventCallback,
    RotationEventRecord,
    RotationPolicyConfig,
    UpstreamTarget,
    VpnUnavailableError,
    VpnWorkerStatus,
    WsEnvelope,
)
from app.services.proxy_router import ProxyRouter
from app.services.vpn_fleet import ROTATOR_WORKER_INDEX, VpnFleet

log = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SEC = 5.0
WATCHER_POLL_SEC = 1.0


@dataclass
class _SessionRotationState:
    session_id: str
    policy: RotationPolicyConfig
    router: ProxyRouter
    current_worker: int
    registered_at: float = field(default_factory=time.monotonic)
    last_rotated_at: float = 0.0
    last_interval_at: float = field(default_factory=time.monotonic)
    requests_since_rotation: int = 0
    bytes_at_last_rotation: int = 0
    consecutive_errors: int = 0
    rotations_count: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class RotationEngine:
    """Coordinates exit selection, 6 rotation triggers, cooldowns, and rotation audit events."""

    def __init__(
        self,
        vpn_fleet: VpnFleet,
        default_policy: Optional[RotationPolicyConfig] = None,
        on_event: Optional[EventCallback] = None,
        on_recycle_context: Optional[Callable[[str, RotationEventRecord], Any]] = None,
        on_rotation_applied: Optional[Callable[[RotationEventRecord], Any]] = None,
        cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
        watcher_poll_sec: float = WATCHER_POLL_SEC,
    ) -> None:
        self.vpn_fleet = vpn_fleet
        self.default_policy = (
            default_policy.model_copy(deep=True)
            if default_policy is not None
            else RotationPolicyConfig()
        )
        self.on_event = on_event
        self.on_recycle_context = on_recycle_context
        self.on_rotation_applied = on_rotation_applied
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self.watcher_poll_sec = max(0.1, float(watcher_poll_sec))

        self._sessions: dict[str, _SessionRotationState] = {}
        self._rr_cursor: int = -1
        self._worker_error_counts: dict[int, int] = {}
        self._worker_backoff_until: dict[int, float] = {}
        self._watcher_task: Optional[asyncio.Task[Any]] = None
        self._running: bool = False

    def set_event_callback(self, on_event: Optional[EventCallback]) -> None:
        self.on_event = on_event

    def set_rotation_applied_callback(
        self,
        on_rotation_applied: Optional[Callable[[RotationEventRecord], Any]],
    ) -> None:
        self.on_rotation_applied = on_rotation_applied

    def get_policy(self) -> RotationPolicyConfig:
        return self.default_policy.model_copy(deep=True)

    def update_policy(self, policy: RotationPolicyConfig, apply_to_active: bool = True) -> RotationPolicyConfig:
        self.default_policy = policy.model_copy(deep=True)
        if apply_to_active:
            for state in self._sessions.values():
                state.policy = policy.model_copy(deep=True)
        return self.get_policy()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._watcher_task = asyncio.create_task(self._watcher_loop())

    async def stop(self) -> None:
        self._running = False
        if self._watcher_task is not None:
            self._watcher_task.cancel()
            try:
                await self._watcher_task
            except asyncio.CancelledError:
                pass
            self._watcher_task = None

    async def _emit_rotation(self, record: RotationEventRecord) -> None:
        if self.on_event is None:
            return
        try:
            await self.on_event(
                WsEnvelope(
                    topic="vpn",
                    type="vpn.rotated",
                    ts=record.ts,
                    session_id=record.session_id,
                    data=record.model_dump(),
                )
            )
        except Exception:
            log.debug("RotationEngine on_event failed", exc_info=True)

    def _filter_candidate_workers(
        self,
        workers: list[VpnWorkerStatus],
        policy: RotationPolicyConfig,
        *,
        country: Optional[str] = None,
        city: Optional[str] = None,
        exclude_worker: Optional[int] = None,
    ) -> list[VpnWorkerStatus]:
        now = time.monotonic()
        healthy = [w for w in workers if w.healthy]
        if not healthy:
            return []

        # Filter out workers temporarily in failover backoff if alternatives exist
        not_backed_off = [w for w in healthy if self._worker_backoff_until.get(w.worker_index, 0.0) <= now]
        pool = not_backed_off or healthy

        allowed_countries = {c.strip().lower() for c in policy.allowed_countries if c.strip()}
        if country and country.strip():
            target_c = country.strip().lower()
            by_country = [
                w
                for w in pool
                if (w.configured_country or "").strip().lower() == target_c
                or (w.egress_country or "").strip().lower() == target_c
            ]
            if by_country:
                pool = by_country
        elif allowed_countries:
            by_allowed = [
                w
                for w in pool
                if (w.configured_country or "").strip().lower() in allowed_countries
                or (w.egress_country or "").strip().lower() in allowed_countries
            ]
            if by_allowed:
                pool = by_allowed

        effective_city = (city or policy.preferred_city or "").strip().lower()
        if effective_city:
            by_city = [
                w
                for w in pool
                if (w.configured_city or "").strip().lower() == effective_city
                or (w.egress_city or "").strip().lower() == effective_city
            ]
            if by_city:
                pool = by_city

        if exclude_worker is not None and len(pool) > 1:
            filtered = [w for w in pool if w.worker_index != exclude_worker]
            if filtered:
                pool = filtered

        return pool

    def _pick_worker_by_strategy(
        self,
        candidates: list[VpnWorkerStatus],
        policy: RotationPolicyConfig,
    ) -> VpnWorkerStatus:
        if len(candidates) == 1:
            return candidates[0]

        strategy = policy.strategy
        if strategy == "random":
            return random.choice(candidates)
        if strategy == "least_errors":
            return min(
                candidates,
                key=lambda w: (
                    self._worker_error_counts.get(w.worker_index, 0),
                    w.latency_ms if w.latency_ms is not None else 99999.0,
                    w.worker_index,
                ),
            )
        if strategy == "vpn10_rotate":
            rotator = next((w for w in candidates if w.worker_index == ROTATOR_WORKER_INDEX), None)
            if rotator is not None:
                return rotator

        # round_robin / country_pool default
        ordered = sorted(candidates, key=lambda w: w.worker_index)
        self._rr_cursor = (self._rr_cursor + 1) % len(ordered)
        return ordered[self._rr_cursor]

    def select_worker_for_new_session(
        self,
        policy: RotationPolicyConfig,
        *,
        preferred_worker_index: Optional[int] = None,
        country: Optional[str] = None,
        city: Optional[str] = None,
        allow_direct_fallback: bool = False,
    ) -> VpnWorkerStatus:
        """Select a healthy PrivadoVPN worker for a new session or raise VpnUnavailableError."""
        workers = self.vpn_fleet.get_cached_workers()

        if preferred_worker_index is not None:
            pinned = next(
                (w for w in workers if w.worker_index == preferred_worker_index and w.healthy),
                None,
            )
            if pinned is not None:
                return pinned
            if not allow_direct_fallback:
                raise VpnUnavailableError(
                    f"Requested PrivadoVPN worker {preferred_worker_index} is not healthy."
                )

        candidates = self._filter_candidate_workers(
            workers,
            policy,
            country=country,
            city=city,
        )
        if not candidates:
            if allow_direct_fallback:
                raise VpnUnavailableError("No healthy PrivadoVPN worker available (fallback allowed).")
            raise VpnUnavailableError(
                "No healthy PrivadoVPN workers available; fail-closed policy refused launch."
            )

        if not policy.per_session:
            ordered = sorted(candidates, key=lambda w: w.worker_index)
            return ordered[0]

        return self._pick_worker_by_strategy(candidates, policy)

    async def ensure_worker_for_new_session(
        self,
        policy: RotationPolicyConfig,
        *,
        preferred_worker_index: Optional[int] = None,
        country: Optional[str] = None,
        city: Optional[str] = None,
        allow_direct_fallback: bool = False,
    ) -> VpnWorkerStatus:
        """Ensure healthy worker selection with verified egress_ip, probing on demand."""
        workers = self.vpn_fleet.get_cached_workers()
        if not any(w.healthy for w in workers):
            await self.vpn_fleet.get_status(probe=True)

        probed_indices: set[int] = set()
        max_attempts = max(1, len(self.vpn_fleet.get_cached_workers()) + 1)
        for _ in range(max_attempts):
            worker = self.select_worker_for_new_session(
                policy,
                preferred_worker_index=preferred_worker_index,
                country=country,
                city=city,
                allow_direct_fallback=allow_direct_fallback,
            )
            if worker.egress_ip:
                return worker
            if worker.worker_index in probed_indices:
                break
            probed_indices.add(worker.worker_index)

            probed = await self.vpn_fleet.probe_worker(worker.worker_index)
            if probed.healthy and probed.egress_ip:
                return probed
            if preferred_worker_index is not None:
                raise VpnUnavailableError(
                    f"Requested PrivadoVPN worker {preferred_worker_index} failed egress probe: "
                    f"{probed.last_error or 'unreachable'}"
                )

        raise VpnUnavailableError(
            "No healthy PrivadoVPN worker with reachable egress IP available."
        )

    def build_upstream_target(
        self,
        worker: VpnWorkerStatus,
        *,
        close_active_tunnels: bool = False,
    ) -> UpstreamTarget:
        return UpstreamTarget(
            kind="http",
            host=worker.bind_host,
            port=worker.proxy_port,
            worker_index=worker.worker_index,
            label=worker.vpn_container,
            close_active_tunnels=close_active_tunnels,
        )

    def register_session(
        self,
        session_id: str,
        policy: RotationPolicyConfig,
        router: ProxyRouter,
        initial_worker: int,
    ) -> None:
        counters = router.get_counters()
        now = time.monotonic()
        self._sessions[session_id] = _SessionRotationState(
            session_id=session_id,
            policy=policy.model_copy(deep=True),
            router=router,
            current_worker=initial_worker,
            registered_at=now,
            last_rotated_at=0.0,
            last_interval_at=now,
            requests_since_rotation=0,
            bytes_at_last_rotation=counters.bytes_tx + counters.bytes_rx,
            consecutive_errors=0,
        )

    def unregister_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def get_session_state(self, session_id: str) -> Optional[dict[str, Any]]:
        state = self._sessions.get(session_id)
        if state is None:
            return None
        return {
            "session_id": state.session_id,
            "current_worker": state.current_worker,
            "requests_since_rotation": state.requests_since_rotation,
            "consecutive_errors": state.consecutive_errors,
            "rotations_count": state.rotations_count,
        }

    def _cooldown_ready(self, state: _SessionRotationState) -> bool:
        if state.last_rotated_at <= 0.0:
            return True
        return (time.monotonic() - state.last_rotated_at) >= self.cooldown_sec

    async def _rotate_session(
        self,
        state: _SessionRotationState,
        trigger: str,
        *,
        country: Optional[str] = None,
        city: Optional[str] = None,
        force: bool = False,
    ) -> Optional[RotationEventRecord]:
        async with state.lock:
            if not force and not self._cooldown_ready(state):
                return None

            policy = state.policy
            from_worker = state.current_worker
            workers = self.vpn_fleet.get_cached_workers()
            from_worker_obj = next((w for w in workers if w.worker_index == from_worker), None)
            from_ip = from_worker_obj.egress_ip if from_worker_obj else None

            if trigger == "on_error_failover":
                self._worker_error_counts[from_worker] = self._worker_error_counts.get(from_worker, 0) + 1
                self._worker_backoff_until[from_worker] = time.monotonic() + max(self.cooldown_sec, 10.0)

            now_epoch = int(time.time())
            event_id = uuid.uuid4().hex[:12]

            # Use vpn10 rotator if explicitly requested via country/city or strategy == vpn10_rotate
            if policy.strategy == "vpn10_rotate" or (country and country.strip()) or (city and city.strip()):
                rotator_event = await self.vpn_fleet.rotate_rotator(
                    country=country,
                    city=city,
                    session_id=state.session_id,
                    trigger=trigger,
                )
                target_worker_idx = ROTATOR_WORKER_INDEX
                workers = self.vpn_fleet.get_cached_workers()
                target_worker = next(
                    (w for w in workers if w.worker_index == target_worker_idx),
                    None,
                )
                if rotator_event.success and target_worker is not None:
                    upstream = self.build_upstream_target(
                        target_worker,
                        close_active_tunnels=(policy.close_active_tunnels or policy.recycle_context),
                    )
                    await state.router.set_upstream(upstream)
                    self._reset_session_counters_after_rotation(state, target_worker_idx)
                    if policy.recycle_context and self.on_recycle_context is not None:
                        await self._invoke_recycle_callback(state.session_id, rotator_event)
                await self._invoke_rotation_applied(rotator_event)
                return rotator_event

            candidates = self._filter_candidate_workers(
                workers,
                policy,
                country=country,
                city=city,
                exclude_worker=from_worker,
            )
            if not candidates:
                record = RotationEventRecord(
                    id=event_id,
                    ts=now_epoch,
                    session_id=state.session_id,
                    trigger=trigger,
                    from_worker=from_worker,
                    to_worker=None,
                    from_ip=from_ip,
                    to_ip=None,
                    country=country,
                    city=city,
                    success=False,
                    error="No healthy PrivadoVPN worker available for rotation.",
                )
                await self.vpn_fleet.record_rotation_event(record)
                await self._emit_rotation(record)
                await self._invoke_rotation_applied(record)
                return record

            next_worker = self._pick_worker_by_strategy(candidates, policy)
            upstream = self.build_upstream_target(
                next_worker,
                close_active_tunnels=(policy.close_active_tunnels or policy.recycle_context),
            )
            await state.router.set_upstream(upstream)
            self._reset_session_counters_after_rotation(state, next_worker.worker_index)

            record = RotationEventRecord(
                id=event_id,
                ts=now_epoch,
                session_id=state.session_id,
                trigger=trigger,
                from_worker=from_worker,
                to_worker=next_worker.worker_index,
                from_ip=from_ip,
                to_ip=next_worker.egress_ip,
                country=next_worker.egress_country or next_worker.configured_country,
                city=next_worker.egress_city or next_worker.configured_city,
                success=True,
                error=None,
            )
            await self.vpn_fleet.record_rotation_event(record)
            await self._emit_rotation(record)

            if policy.recycle_context and self.on_recycle_context is not None:
                await self._invoke_recycle_callback(state.session_id, record)

            await self._invoke_rotation_applied(record)
            return record

    def _reset_session_counters_after_rotation(
        self,
        state: _SessionRotationState,
        new_worker: int,
    ) -> None:
        counters = state.router.get_counters()
        now = time.monotonic()
        state.current_worker = new_worker
        state.last_rotated_at = now
        state.last_interval_at = now
        state.requests_since_rotation = 0
        state.consecutive_errors = 0
        state.bytes_at_last_rotation = counters.bytes_tx + counters.bytes_rx
        state.rotations_count += 1

    async def _invoke_recycle_callback(
        self,
        session_id: str,
        record: RotationEventRecord,
    ) -> None:
        if self.on_recycle_context is None:
            return
        try:
            res = self.on_recycle_context(session_id, record)
            if inspect.isawaitable(res):
                await res
        except Exception:
            log.debug("on_recycle_context callback failed", exc_info=True)

    async def _invoke_rotation_applied(
        self,
        record: RotationEventRecord,
    ) -> None:
        if self.on_rotation_applied is None:
            return
        try:
            res = self.on_rotation_applied(record)
            if inspect.isawaitable(res):
                await res
        except Exception:
            log.debug("on_rotation_applied callback failed", exc_info=True)

    async def notify_http_event(
        self,
        session_id: str,
        status_code: Optional[int],
        is_error: bool,
        is_blocked: bool,
    ) -> Optional[RotationEventRecord]:
        """Handle HTTP request/response/block events for request_count, bandwidth, and failover triggers."""
        state = self._sessions.get(session_id)
        if state is None or not state.policy.enabled:
            return None

        policy = state.policy
        state.requests_since_rotation += 1

        is_failover_signal = bool(
            is_error
            or is_blocked
            or (status_code is not None and status_code in policy.error_status_codes)
        )
        if is_failover_signal:
            state.consecutive_errors += 1
        else:
            state.consecutive_errors = 0

        if policy.on_error_failover and state.consecutive_errors >= policy.error_streak_threshold:
            rotated = await self._rotate_session(state, trigger="on_error_failover")
            if rotated is not None:
                return rotated

        if (
            policy.request_count_threshold > 0
            and state.requests_since_rotation >= policy.request_count_threshold
        ):
            rotated = await self._rotate_session(state, trigger="request_count")
            if rotated is not None:
                return rotated

        if policy.bandwidth_threshold_mb > 0:
            counters = state.router.get_counters()
            delta_bytes = (counters.bytes_tx + counters.bytes_rx) - state.bytes_at_last_rotation
            if delta_bytes >= int(policy.bandwidth_threshold_mb * 1024 * 1024):
                rotated = await self._rotate_session(state, trigger="bandwidth_threshold")
                if rotated is not None:
                    return rotated

        return None

    async def notify_proxy_error(self, session_id: str) -> Optional[RotationEventRecord]:
        """Convenience hook for ProxyRouter connect errors."""
        return await self.notify_http_event(
            session_id=session_id,
            status_code=None,
            is_error=True,
            is_blocked=False,
        )

    async def check_session_timers_and_bandwidth(self, session_id: str) -> Optional[RotationEventRecord]:
        """Evaluate timed_interval and bandwidth_threshold triggers for a single session."""
        state = self._sessions.get(session_id)
        if state is None or not state.policy.enabled:
            return None

        policy = state.policy
        now = time.monotonic()

        if policy.timed_interval_sec > 0 and (now - state.last_interval_at) >= policy.timed_interval_sec:
            rotated = await self._rotate_session(state, trigger="timed_interval")
            if rotated is not None:
                return rotated

        if policy.bandwidth_threshold_mb > 0:
            counters = state.router.get_counters()
            delta_bytes = (counters.bytes_tx + counters.bytes_rx) - state.bytes_at_last_rotation
            if delta_bytes >= int(policy.bandwidth_threshold_mb * 1024 * 1024):
                rotated = await self._rotate_session(state, trigger="bandwidth_threshold")
                if rotated is not None:
                    return rotated

        return None

    async def trigger_manual_rotation(
        self,
        session_id: Optional[str],
        country: Optional[str] = None,
        city: Optional[str] = None,
    ) -> RotationEventRecord:
        """Manually rotate a specific session's exit or rotate the vpn10 rotator container."""
        if session_id is not None:
            state = self._sessions.get(session_id)
            if state is None:
                raise KeyError(f"Unknown active session {session_id!r}")
            record = await self._rotate_session(
                state,
                trigger="manual",
                country=country,
                city=city,
                force=True,
            )
            assert record is not None
            return record

        return await self.vpn_fleet.rotate_rotator(
            country=country,
            city=city,
            session_id=None,
            trigger="manual",
        )

    async def _watcher_loop(self) -> None:
        while self._running:
            try:
                for sid in list(self._sessions.keys()):
                    await self.check_session_timers_and_bandwidth(sid)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("RotationEngine watcher iteration error", exc_info=True)
            await asyncio.sleep(self.watcher_poll_sec)


__all__ = [
    "DEFAULT_COOLDOWN_SEC",
    "RotationEngine",
    "WATCHER_POLL_SEC",
]
