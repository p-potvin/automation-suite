"""Full QA Crawl runner (native Python port of run-full-qa-tor)."""

from __future__ import annotations

import asyncio
import random
import time
import urllib.parse
from typing import Any, Optional

from app.models import SessionLaunchRequest
from app.services.qa_helpers import (
    QaRunCancelled,
    QaRunContext,
    apply_referrer,
    click_configured_selectors,
    detect_challenge_or_block,
    exercise_media_controls,
    handle_site_gates,
    install_resource_blocker,
    send_tor_newnym,
    simulate_human_visit,
    slugify,
    write_json_artifact,
)
from app.services.qa_targets import QaTargetsService
from page_actions import extract_internal_links, recover_cookie_or_ad_tabs
from trace_recorder import TraceRecorder

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

DEFAULT_ACTIONS: list[str] = [
    "scroll",
    "watch_videos",
    "click_video_controls",
    "click_ads",
    "click_native_ad",
    "close_ads",
    "click_like",
    "click_favorites",
    "browse_links",
]


async def _run_single_site(
    ctx: QaRunContext,
    *,
    site_url: str,
    session_index: int,
    max_depth: int,
    max_pages: int,
    delay_ms: int,
    mobile_probability: float,
    referrer: str,
    block_resource_types: set[str],
    actions: set[str],
    tor_newnym: bool,
) -> dict[str, Any]:
    ctx.check_cancelled()
    parsed = urllib.parse.urlparse(site_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    host_slug = slugify(parsed.hostname or f"site-{session_index}")
    site_dir = ctx.artifact_dir / f"cycle-{ctx.cycle}" / f"s{session_index}-{host_slug}"
    site_dir.mkdir(parents=True, exist_ok=True)
    recorder = TraceRecorder(
        trace_path=str(site_dir / "trace.jsonl"),
        run_id=ctx.run_id,
        base_url=site_url,
        session_index=session_index,
    )

    if tor_newnym and ctx.cfg.proxy.mode == "tor":
        ok = await send_tor_newnym(
            ctx.cfg.proxy.tor_control_host,
            ctx.cfg.proxy.tor_control_port,
            "mypassword",
        )
        recorder.record("tor-newnym", success=ok)

    is_mobile = random.random() < mobile_probability
    launch_cfg = ctx.cfg.model_copy(deep=True)
    if is_mobile:
        launch_cfg.browser.viewport_width = 412
        launch_cfg.browser.viewport_height = 915
        if not launch_cfg.browser.user_agent:
            launch_cfg.browser.user_agent = MOBILE_UA
    else:
        launch_cfg.browser.viewport_width = 1920
        launch_cfg.browser.viewport_height = 1080
        if not launch_cfg.browser.user_agent:
            launch_cfg.browser.user_agent = DESKTOP_UA

    if launch_cfg.proxy.mode == "privado_fleet" and launch_cfg.proxy.worker_index is None:
        launch_cfg.proxy.worker_index = session_index % 10

    start_url = apply_referrer(site_url, referrer, ctx.targets.site_codes)
    await ctx.log("INFO", f"[s{session_index}] Launching {launch_cfg.browser.engine} ({'mobile' if is_mobile else 'desktop'}) -> {start_url}")

    summary = await ctx.session_manager.launch_session(
        SessionLaunchRequest(
            target_url=None,
            profile_id=None,
            config_override=launch_cfg,
            notes=f"qa_run:{ctx.run_id}:full_qa_crawl:s{session_index}",
        )
    )
    await ctx.register_session(summary.id)

    visited: list[str] = []
    queued: list[tuple[str, int]] = [(start_url, 0)]
    seen_urls: set[str] = {start_url}
    failures: list[dict[str, Any]] = []
    blocked_info: Optional[dict[str, Any]] = None
    max_depth_reached = 0
    actions_performed = 0

    try:
        handle = ctx.session_manager.get_live_handle(summary.id)
        if handle is None:
            raise RuntimeError(f"Live handle unavailable for session {summary.id}")
        page = handle.page
        context = handle.context

        await install_resource_blocker(page, block_resource_types)
        recorder.record("run-start", start_url=start_url, profile_type="mobile" if is_mobile else "desktop")

        while queued and len(visited) < max_pages:
            ctx.check_cancelled()
            current_url, depth = queued.pop(0)
            max_depth_reached = max(max_depth_reached, depth)
            recorder.record("navigation-start", url=current_url, depth=depth)

            status_code = 0
            try:
                resp = await page.goto(current_url, wait_until="domcontentloaded", timeout=25000)
                status_code = resp.status if resp else 0
            except Exception as exc:
                failures.append({"url": current_url, "depth": depth, "error": str(exc)})
                recorder.record("navigation-failed", url=current_url, error=str(exc))
                continue

            visited.append(current_url)
            recorder.record("navigation-complete", url=current_url, actual_url=page.url, status=status_code, depth=depth)

            safe_return_url = page.url if page.url.startswith(origin) else site_url
            page = await handle_site_gates(
                page,
                expected_origin=origin,
                safe_return_url=safe_return_url,
                targets=ctx.targets,
                recorder=recorder,
            )

            block_reason = await detect_challenge_or_block(page, status_code=status_code)
            if block_reason:
                blocked_info = {"url": current_url, "actual_url": page.url, "status": status_code, "reason": block_reason}
                recorder.record("challenge-or-block-detected", **blocked_info)
                await ctx.log("WARN", f"[s{session_index}] Challenge/block detected ({block_reason}) at {page.url}", session_id=summary.id)
                try:
                    await page.screenshot(path=str(site_dir / f"blocked-{len(visited)}.png"), full_page=True)
                except Exception:
                    pass
                break

            if "scroll" in actions:
                await simulate_human_visit(page, mouse_paths_enabled=ctx.cfg.stealth.mouse_paths_enabled)
                actions_performed += 1

            if "watch_videos" in actions or "click_video_controls" in actions:
                if await exercise_media_controls(page, recorder):
                    actions_performed += 1

            if "click_like" in actions and ctx.targets.video_action_selectors.get("like"):
                page, cnt = await click_configured_selectors(
                    page, context, origin, safe_return_url,
                    [ctx.targets.video_action_selectors["like"]],
                    recorder=recorder, max_clicks=1, action_label="click-like",
                )
                actions_performed += cnt

            if "click_favorites" in actions and ctx.targets.video_action_selectors.get("favorite"):
                page, cnt = await click_configured_selectors(
                    page, context, origin, safe_return_url,
                    [ctx.targets.video_action_selectors["favorite"]],
                    recorder=recorder, max_clicks=1, action_label="click-favorite",
                )
                actions_performed += cnt

            if "click_ads" in actions and ctx.targets.ad_click_selectors and random.random() < 0.35:
                page, cnt = await click_configured_selectors(
                    page, context, origin, safe_return_url,
                    ctx.targets.ad_click_selectors,
                    recorder=recorder, max_clicks=1, action_label="click-ad",
                )
                actions_performed += cnt

            if "click_native_ad" in actions and ctx.targets.native_ad_selectors and random.random() < 0.30:
                page, cnt = await click_configured_selectors(
                    page, context, origin, safe_return_url,
                    ctx.targets.native_ad_selectors,
                    recorder=recorder, max_clicks=1, action_label="click-native-ad",
                )
                actions_performed += cnt

            if "close_ads" in actions:
                page = await recover_cookie_or_ad_tabs(page, origin, safe_return_url)

            if depth < max_depth and "browse_links" in actions:
                try:
                    links = await extract_internal_links(page, origin)
                    for link in links:
                        if link not in seen_urls and len(seen_urls) < max_pages * 3:
                            seen_urls.add(link)
                            queued.append((link, depth + 1))
                except Exception:
                    pass

            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)

        result = {
            "site_url": site_url,
            "session_id": summary.id,
            "profile_type": "mobile" if is_mobile else "desktop",
            "visited_count": len(visited),
            "visited": visited,
            "failures_count": len(failures),
            "failures": failures,
            "blocked": blocked_info,
            "max_depth_reached": max_depth_reached,
            "actions_performed": actions_performed,
            "trace_path": str(site_dir / "trace.jsonl"),
        }
        write_json_artifact(site_dir / "results.json", result)
        return result
    finally:
        try:
            await ctx.session_manager.stop_session(summary.id)
        except Exception:
            pass


async def run_full_qa_crawl(ctx: QaRunContext) -> dict[str, Any]:
    """Execute full QA crawl across configured sites with optional concurrency."""
    p = ctx.params
    raw_sites = p.get("sites")
    if isinstance(raw_sites, str):
        raw_sites = [s.strip() for s in raw_sites.split(",") if s.strip()]
    sites = QaTargetsService.resolve_urls(ctx.targets, raw_sites)
    if not sites:
        raise ValueError("No target sites configured. Add site_codes or own_domains in Local Targets Config or pass params.sites.")

    concurrent = max(1, min(6, int(p.get("concurrent_sessions") or 1)))
    max_depth = max(1, min(10, int(p.get("max_depth") or 4)))
    max_pages = max(1, min(200, int(p.get("max_pages") or 12)))
    delay_ms = max(0, min(30000, int(p.get("delay_ms") if p.get("delay_ms") is not None else 750)))
    mobile_prob = max(0.0, min(1.0, float(p.get("mobile_probability") if p.get("mobile_probability") is not None else 0.3)))
    referrer = str(p.get("referrer") or "").strip()
    tor_newnym = bool(p.get("tor_newnym_per_session", False))

    raw_block_types = p.get("block_resource_types", ["image", "font"])
    if isinstance(raw_block_types, str):
        raw_block_types = [x.strip() for x in raw_block_types.split(",") if x.strip()]
    block_types = {str(x).strip().lower() for x in (raw_block_types or []) if str(x).strip()}

    raw_actions = p.get("actions", DEFAULT_ACTIONS)
    if isinstance(raw_actions, str):
        raw_actions = [x.strip() for x in raw_actions.split(",") if x.strip()]
    actions = {str(x).strip() for x in (raw_actions or DEFAULT_ACTIONS) if str(x).strip()}

    sem = asyncio.Semaphore(concurrent)
    site_results: list[dict[str, Any]] = []

    async def _worker(idx: int, url: str) -> dict[str, Any]:
        async with sem:
            return await _run_single_site(
                ctx,
                site_url=url,
                session_index=idx,
                max_depth=max_depth,
                max_pages=max_pages,
                delay_ms=delay_ms,
                mobile_probability=mobile_prob,
                referrer=referrer,
                block_resource_types=block_types,
                actions=actions,
                tor_newnym=tor_newnym,
            )

    tasks = [asyncio.create_task(_worker(i, url)) for i, url in enumerate(sites)]
    try:
        site_results = await asyncio.gather(*tasks)
    except QaRunCancelled:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    total_visited = sum(int(r.get("visited_count", 0)) for r in site_results)
    total_failures = sum(int(r.get("failures_count", 0)) for r in site_results)
    blocked_sites = [r for r in site_results if r.get("blocked")]
    summary = {
        "cycle": ctx.cycle,
        "sites_count": len(sites),
        "total_visited": total_visited,
        "total_failures": total_failures,
        "blocked_count": len(blocked_sites),
        "challenge_detected": len(blocked_sites) > 0,
        "sites": site_results,
        "finished_at": int(time.time()),
    }
    write_json_artifact(ctx.artifact_dir / f"cycle-{ctx.cycle}-summary.json", summary)
    await ctx.emit_progress(summary)
    return summary
