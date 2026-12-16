"""Short-link funnel runner (native Python port of run-lucky-pills + rotator loop)."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from typing import Any, Optional

from app.models import ProfileCreate, SessionLaunchRequest
from app.services.qa_helpers import (
    QaRunContext,
    detect_challenge_or_block,
    handle_site_gates,
    write_json_artifact,
)
from app.services.qa_targets import QaTargetsService, normalize_http_url
from trace_recorder import TraceRecorder


async def _ensure_worker_profile(ctx: QaRunContext, worker_idx: int) -> Optional[str]:
    profile_name = f"qa-shortlink-worker-{worker_idx}"
    existing = await ctx.profile_service.list_profiles()
    for p in existing:
        if p.name == profile_name:
            return p.id
    created = await ctx.profile_service.create_profile(
        ProfileCreate(
            name=profile_name,
            engine=ctx.cfg.browser.engine if ctx.cfg.browser.engine in {"patchright", "camoufox"} else "patchright",
            locale=ctx.cfg.browser.locale,
            timezone=ctx.cfg.browser.timezone,
            notes="Auto-created per-worker profile for shortlink_funnel QA run",
        )
    )
    return created.id


async def run_shortlink_funnel(ctx: QaRunContext) -> dict[str, Any]:
    """
    Verify short-link resolution, outbound popup/navigation, and return domain.
    NEVER bypasses or solves CAPTCHA / Turnstile gates: if a challenge appears,
    captures evidence and stops cleanly with challenge_detected=True.
    """
    p = ctx.params
    raw_target = str(p.get("target_url") or "").strip()
    resolved_list = QaTargetsService.resolve_urls(
        ctx.targets,
        [raw_target] if raw_target else None,
    )
    if not resolved_list:
        raise ValueError("No target_url configured for shortlink_funnel.")
    target_url = resolved_list[0]
    parsed_target = urllib.parse.urlparse(target_url)
    origin = f"{parsed_target.scheme}://{parsed_target.netloc}"

    steps_count = max(1, min(10, int(p.get("steps_count") or 1)))
    nav_timeout_ms = max(5000, min(120000, int(p.get("nav_timeout_ms") or 45000)))
    wait_resolve_ms = max(1000, min(60000, int(p.get("wait_resolve_ms") or 20000)))
    shortlink_selector = str(p.get("shortlink_selector") or ctx.targets.shortlink_selector or "a[data-short-link]").strip()
    link_name = str(p.get("link_name") if p.get("link_name") is not None else ctx.targets.shortlink_link_name).strip()
    use_per_worker_profiles = bool(p.get("use_per_worker_profiles", True))

    raw_expected = p.get("expected_domains") or ctx.targets.shortlink_expected_domains
    if isinstance(raw_expected, str):
        expected_domains = [x.strip().lower() for x in raw_expected.split(",") if x.strip()]
    else:
        expected_domains = [str(x).strip().lower() for x in (raw_expected or []) if str(x).strip()]
    if not expected_domains and parsed_target.hostname:
        expected_domains = [parsed_target.hostname.lower()]

    raw_workers = p.get("worker_indices")
    if isinstance(raw_workers, str):
        worker_indices = [int(x.strip()) for x in raw_workers.split(",") if x.strip().isdigit()]
    elif isinstance(raw_workers, list):
        worker_indices = [int(x) for x in raw_workers]
    else:
        worker_indices = []

    cycle_dir = ctx.artifact_dir / f"cycle-{ctx.cycle}"
    cycle_dir.mkdir(parents=True, exist_ok=True)
    recorder = TraceRecorder(
        trace_path=str(cycle_dir / "trace.jsonl"),
        run_id=ctx.run_id,
        base_url=target_url,
        session_index=0,
    )

    step_results: list[dict[str, Any]] = []
    any_challenge = False

    for step_idx in range(steps_count):
        ctx.check_cancelled()
        worker_idx: Optional[int] = None
        if ctx.cfg.proxy.mode == "privado_fleet":
            if worker_indices:
                worker_idx = worker_indices[step_idx % len(worker_indices)]
            elif ctx.cfg.proxy.worker_index is not None:
                worker_idx = ctx.cfg.proxy.worker_index
            else:
                worker_idx = step_idx % 10

        profile_id = p.get("profile_id")
        if not profile_id and use_per_worker_profiles and worker_idx is not None:
            try:
                profile_id = await _ensure_worker_profile(ctx, worker_idx)
            except Exception:
                profile_id = None

        launch_cfg = ctx.cfg.model_copy(deep=True)
        if worker_idx is not None:
            launch_cfg.proxy.worker_index = worker_idx

        await ctx.log("INFO", f"[step {step_idx + 1}/{steps_count}] Launching {launch_cfg.browser.engine} (worker={worker_idx}) -> {target_url}")
        summary = await ctx.session_manager.launch_session(
            SessionLaunchRequest(
                target_url=None,
                profile_id=profile_id,
                config_override=launch_cfg,
                notes=f"qa_run:{ctx.run_id}:shortlink_funnel:step{step_idx}",
            )
        )
        await ctx.register_session(summary.id)

        started_ms = time.monotonic()
        step_entry: dict[str, Any] = {
            "step": step_idx + 1,
            "session_id": summary.id,
            "worker": worker_idx,
            "ok": False,
            "challenge_detected": False,
        }

        try:
            handle = ctx.session_manager.get_live_handle(summary.id)
            if handle is None:
                raise RuntimeError(f"Live handle unavailable for session {summary.id}")
            page = handle.page
            context = handle.context

            resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
            status_code = resp.status if resp else 0
            page = await handle_site_gates(
                page,
                expected_origin=origin,
                safe_return_url=target_url,
                targets=ctx.targets,
                recorder=recorder,
            )

            pre_block = await detect_challenge_or_block(page, status_code=status_code)
            if pre_block:
                any_challenge = True
                step_entry["challenge_detected"] = True
                step_entry["error"] = f"Challenge detected on landing page: {pre_block}"
                try:
                    await page.screenshot(path=str(cycle_dir / f"challenge-step-{step_idx + 1}.png"), full_page=True)
                except Exception:
                    pass
                step_results.append(step_entry)
                continue

            # Wait for shortlink href resolution (aria-busy != true and href != '/videos/' and non-empty)
            try:
                await page.wait_for_function(
                    """(sel) => {
                        const el = document.querySelector(sel);
                        if (!el) return false;
                        const href = el.getAttribute('href') || '';
                        const busy = el.getAttribute('aria-busy') === 'true';
                        return !busy && href.length > 0 && href !== '/videos/' && href !== '#';
                    }""",
                    arg=shortlink_selector,
                    timeout=wait_resolve_ms,
                )
            except Exception:
                pass

            link_loc = (
                page.get_by_role("link", name=link_name).first
                if link_name
                else page.locator(shortlink_selector).first
            )
            resolved_href = await link_loc.get_attribute("href")
            step_entry["resolved_href"] = resolved_href
            if not resolved_href or resolved_href in {"/videos/", "#"}:
                step_entry["error"] = f"Shortlink href never resolved (got: {resolved_href!r})"
                step_results.append(step_entry)
                continue

            # Click shortlink (may open a popup tab or navigate in same tab)
            target_page = page
            popup_task = asyncio.create_task(context.wait_for_event("page", timeout=8000))
            await link_loc.click(timeout=10000)
            try:
                popup = await popup_task
                await popup.wait_for_load_state("domcontentloaded", timeout=nav_timeout_ms)
                target_page = popup
            except Exception:
                await page.wait_for_load_state("domcontentloaded", timeout=nav_timeout_ms)

            dest_url = target_page.url
            step_entry["landed_url"] = dest_url
            recorder.record("shortlink-landed", step=step_idx + 1, resolved_href=resolved_href, landed_url=dest_url)

            gate_reason = await detect_challenge_or_block(target_page, status_code=200)
            if gate_reason:
                any_challenge = True
                step_entry["challenge_detected"] = True
                step_entry["error"] = (
                    f"Challenge/CAPTCHA gate detected at {dest_url} ({gate_reason}); "
                    "halted without bypassing."
                )
                try:
                    await target_page.screenshot(
                        path=str(cycle_dir / f"challenge-gate-step-{step_idx + 1}.png"),
                        full_page=True,
                    )
                except Exception:
                    pass
                recorder.record("challenge-detected", step=step_idx + 1, reason=gate_reason, url=dest_url)
            else:
                dest_host = (urllib.parse.urlparse(dest_url).hostname or "").lower()
                matched = any(exp in dest_host or exp in dest_url.lower() for exp in expected_domains)
                step_entry["ok"] = matched
                if not matched:
                    step_entry["error"] = f"Landed on {dest_url!r}, expected one of {expected_domains}"
        except Exception as exc:
            step_entry["error"] = str(exc)
            try:
                if handle is not None:
                    await handle.page.screenshot(
                        path=str(cycle_dir / f"fail-step-{step_idx + 1}.png"),
                        full_page=True,
                    )
            except Exception:
                pass
        finally:
            step_entry["duration_ms"] = int((time.monotonic() - started_ms) * 1000)
            try:
                await ctx.session_manager.stop_session(summary.id)
            except Exception:
                pass

        step_results.append(step_entry)
        await ctx.log(
            "INFO" if step_entry["ok"] else "WARN",
            f"[step {step_idx + 1}] ok={step_entry['ok']} challenge={step_entry['challenge_detected']} url={step_entry.get('landed_url', '')}",
            session_id=summary.id,
        )

    ok_count = sum(1 for r in step_results if r["ok"])
    summary_payload = {
        "cycle": ctx.cycle,
        "target_url": target_url,
        "steps_total": len(step_results),
        "steps_ok": ok_count,
        "challenge_detected": any_challenge,
        "steps": step_results,
        "finished_at": int(time.time()),
    }
    write_json_artifact(cycle_dir / "summary.json", summary_payload)
    await ctx.emit_progress(summary_payload)
    return summary_payload
