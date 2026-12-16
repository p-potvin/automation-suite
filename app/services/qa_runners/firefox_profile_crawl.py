"""Firefox/Camoufox profile crawl runner (native Python port)."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from app.models import ProfileCreate, SessionLaunchRequest
from app.services.qa_helpers import (
    QaRunContext,
    click_configured_selectors,
    detect_challenge_or_block,
    handle_site_gates,
    simulate_human_visit,
    write_json_artifact,
)
from app.services.qa_targets import QaTargetsService
from firefox_profile import copy_firefox_profile, resolve_firefox_profile_dir
from page_actions import extract_internal_links, recover_cookie_or_ad_tabs
from trace_recorder import TraceRecorder


async def run_firefox_profile_crawl(ctx: QaRunContext) -> dict[str, Any]:
    """
    Crawl a target site using Camoufox (or selected engine) with an isolated
    profile or a cloned local Firefox desktop profile.
    """
    p = ctx.params
    raw_url = str(p.get("start_url") or "").strip()
    resolved = QaTargetsService.resolve_urls(
        ctx.targets,
        [raw_url] if raw_url else None,
    )
    if not resolved:
        raise ValueError("No start_url configured for firefox_profile_crawl.")
    start_url = resolved[0]
    parsed = urllib.parse.urlparse(start_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    max_depth = max(1, min(10, int(p.get("max_depth") or 4)))
    max_pages = max(1, min(200, int(p.get("max_pages") or 20)))
    delay_ms = max(0, min(30000, int(p.get("delay_ms") if p.get("delay_ms") is not None else 750)))
    stop_after_failures = max(1, min(50, int(p.get("stop_after_failures") or 5)))
    allow_category_404 = bool(p.get("allow_category_404", False))
    click_random_actions = bool(p.get("click_random_actions", True))
    clone_desktop = bool(p.get("clone_desktop_firefox_profile", False))
    source_override = str(
        p.get("firefox_profile_source_dir")
        or ctx.targets.firefox_profile_source_dir
        or ""
    ).strip()

    cycle_dir = ctx.artifact_dir / f"cycle-{ctx.cycle}"
    cycle_dir.mkdir(parents=True, exist_ok=True)
    recorder = TraceRecorder(
        trace_path=str(cycle_dir / "trace.jsonl"),
        run_id=ctx.run_id,
        base_url=start_url,
        session_index=0,
    )

    profile_id = p.get("profile_id")
    cloned_from: Optional[str] = None
    if not profile_id and (clone_desktop or source_override):
        src_dir = Path(source_override) if source_override else Path(resolve_firefox_profile_dir())
        if not src_dir.exists():
            raise FileNotFoundError(f"Firefox source profile directory not found: {src_dir}")
        temp_profile = await ctx.profile_service.create_profile(
            ProfileCreate(
                name=f"qa-ff-{ctx.run_id}-c{ctx.cycle}",
                engine=ctx.cfg.browser.engine if ctx.cfg.browser.engine in {"patchright", "camoufox"} else "camoufox",
                locale=ctx.cfg.browser.locale,
                timezone=ctx.cfg.browser.timezone,
                notes=f"Cloned Firefox profile for {ctx.run_id}",
            )
        )
        dest_dir = await ctx.profile_service.get_profile_dir(temp_profile.id)
        copy_firefox_profile(str(src_dir), str(dest_dir))
        profile_id = temp_profile.id
        cloned_from = str(src_dir)

    await ctx.log("INFO", f"Starting {ctx.cfg.browser.engine} profile crawl -> {start_url} (profile={profile_id or 'ephemeral'})")
    summary = await ctx.session_manager.launch_session(
        SessionLaunchRequest(
            target_url=None,
            profile_id=profile_id,
            config_override=ctx.cfg,
            notes=f"qa_run:{ctx.run_id}:firefox_profile_crawl",
        )
    )
    await ctx.register_session(summary.id)

    visited: list[str] = []
    seen: set[str] = {start_url}
    queued: list[tuple[str, int, Optional[str]]] = [(start_url, 0, None)]
    failures: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    blocked_info: Optional[dict[str, Any]] = None
    max_depth_reached = 0

    try:
        handle = ctx.session_manager.get_live_handle(summary.id)
        if handle is None:
            raise RuntimeError(f"Live handle unavailable for session {summary.id}")
        page = handle.page
        context = handle.context
        recorder.record("run-start", mode="firefox-profile-crawl", start_url=start_url)

        while queued and len(visited) < max_pages and len(failures) < stop_after_failures:
            ctx.check_cancelled()
            current_url, depth, referrer = queued.pop(0)
            max_depth_reached = max(max_depth_reached, depth)
            recorder.record("navigation-start", url=current_url, depth=depth, referrer=referrer)

            try:
                await simulate_human_visit(page, mouse_paths_enabled=ctx.cfg.stealth.mouse_paths_enabled)
                resp = await page.goto(current_url, wait_until="domcontentloaded", timeout=30000)
                status_code = resp.status if resp else 0
            except Exception as exc:
                failures.append({"url": current_url, "depth": depth, "referrer": referrer, "error": str(exc)})
                recorder.record("navigation-failed", url=current_url, error=str(exc))
                continue

            visited.append(current_url)
            recorder.record("navigation-complete", url=current_url, actual_url=page.url, status=status_code, depth=depth)

            pathname = urllib.parse.urlparse(page.url).path.lower()
            is_allowed_cat_404 = allow_category_404 and status_code == 404 and pathname.startswith("/category/")
            is_soft_block = status_code in {401, 403, 405, 429}
            if status_code >= 400 and not is_soft_block and not is_allowed_cat_404:
                failures.append({"url": current_url, "depth": depth, "referrer": referrer, "status": status_code})

            safe_return_url = page.url if page.url.startswith(origin) else start_url
            page = await handle_site_gates(
                page,
                expected_origin=origin,
                safe_return_url=safe_return_url,
                targets=ctx.targets,
                recorder=recorder,
            )
            page = await recover_cookie_or_ad_tabs(page, origin, safe_return_url)

            block_reason = await detect_challenge_or_block(page, status_code=status_code)
            if block_reason:
                blocked_info = {"url": current_url, "actual_url": page.url, "status": status_code, "reason": block_reason}
                recorder.record("blocked", **blocked_info)
                try:
                    await page.screenshot(path=str(cycle_dir / f"blocked-{len(visited)}.png"), full_page=True)
                except Exception:
                    pass
                break

            title = ""
            try:
                title = await page.title()
            except Exception:
                pass
            results.append(
                {
                    "url": current_url,
                    "actual_url": page.url,
                    "depth": depth,
                    "status": status_code,
                    "title": title,
                    "referrer": referrer,
                }
            )

            if click_random_actions and ctx.targets.internal_link_selectors:
                page, _ = await click_configured_selectors(
                    page, context, origin, safe_return_url,
                    ctx.targets.internal_link_selectors[:4],
                    recorder=recorder, max_clicks=1, action_label="click-internal",
                )

            if depth < max_depth:
                try:
                    links = await extract_internal_links(page, origin)
                    for link in links:
                        if link not in seen and len(seen) < max_pages * 3:
                            seen.add(link)
                            queued.append((link, depth + 1, current_url))
                except Exception:
                    pass

            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)

        payload = {
            "cycle": ctx.cycle,
            "session_id": summary.id,
            "start_url": start_url,
            "profile_id": profile_id,
            "cloned_from": cloned_from,
            "visited_count": len(visited),
            "failures_count": len(failures),
            "failures": failures,
            "blocked": blocked_info,
            "challenge_detected": blocked_info is not None,
            "max_depth_reached": max_depth_reached,
            "results": results,
            "trace_path": str(cycle_dir / "trace.jsonl"),
            "finished_at": int(time.time()),
        }
        write_json_artifact(cycle_dir / "crawl-results.json", payload)
        await ctx.emit_progress(payload)
        return payload
    finally:
        try:
            await ctx.session_manager.stop_session(summary.id)
        except Exception:
            pass
