"""Own-domain stealth crawler runner (native Python port of run-own-domain-stealth)."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from typing import Any, Optional

from app.models import SessionLaunchRequest
from app.services.qa_helpers import (
    QaRunContext,
    click_configured_selectors,
    detect_challenge_or_block,
    exercise_media_controls,
    handle_site_gates,
    install_resource_blocker,
    simulate_human_visit,
    slugify,
    write_json_artifact,
)
from app.services.qa_targets import QaTargetsService
from page_actions import extract_internal_links, recover_cookie_or_ad_tabs
from trace_recorder import TraceRecorder


async def run_own_domain_stealth(ctx: QaRunContext) -> dict[str, Any]:
    """Crawl configured own domains with resource blocking, natural mouse paths, and tab recovery."""
    p = ctx.params
    raw_domains = p.get("domains")
    if isinstance(raw_domains, str):
        raw_domains = [x.strip() for x in raw_domains.split(",") if x.strip()]
    domains = QaTargetsService.resolve_urls(ctx.targets, raw_domains, fallback_to_own_domains=True)
    if not domains:
        raise ValueError("No own domains configured. Set own_domains in Local Targets Config or pass params.domains.")

    max_depth = max(1, min(10, int(p.get("max_depth") or 3)))
    max_pages = max(1, min(200, int(p.get("max_pages") or 10)))
    delay_ms = max(0, min(30000, int(p.get("delay_ms") if p.get("delay_ms") is not None else 750)))
    nav_timeout_ms = max(5000, min(120000, int(p.get("navigation_timeout_ms") or 30000)))
    block_third_party = bool(p.get("block_third_party", False))

    raw_block_types = p.get("block_resource_types", ["image", "media", "font"])
    if isinstance(raw_block_types, str):
        raw_block_types = [x.strip() for x in raw_block_types.split(",") if x.strip()]
    block_types = {str(x).strip().lower() for x in (raw_block_types or []) if str(x).strip()}

    raw_actions = p.get("actions", ["scroll", "close_ads"])
    if isinstance(raw_actions, str):
        raw_actions = [x.strip() for x in raw_actions.split(",") if x.strip()]
    actions = {str(x).strip() for x in (raw_actions or ["scroll", "close_ads"]) if str(x).strip()}

    domain_reports: list[dict[str, Any]] = []

    for idx, base_url in enumerate(domains):
        ctx.check_cancelled()
        parsed = urllib.parse.urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        domain_dir = ctx.artifact_dir / f"cycle-{ctx.cycle}" / slugify(parsed.hostname or f"domain-{idx}")
        domain_dir.mkdir(parents=True, exist_ok=True)
        recorder = TraceRecorder(
            trace_path=str(domain_dir / "trace.jsonl"),
            run_id=ctx.run_id,
            base_url=base_url,
            session_index=idx,
        )

        launch_cfg = ctx.cfg.model_copy(deep=True)
        if launch_cfg.proxy.mode == "privado_fleet" and launch_cfg.proxy.worker_index is None:
            launch_cfg.proxy.worker_index = idx % 10

        await ctx.log("INFO", f"[domain {idx + 1}/{len(domains)}] Starting own-domain stealth crawl -> {base_url}")
        summary = await ctx.session_manager.launch_session(
            SessionLaunchRequest(
                target_url=None,
                profile_id=p.get("profile_id"),
                config_override=launch_cfg,
                notes=f"qa_run:{ctx.run_id}:own_domain_stealth:{idx}",
            )
        )
        await ctx.register_session(summary.id)

        visited: list[str] = []
        seen: set[str] = {base_url}
        queued: list[tuple[str, int]] = [(base_url, 0)]
        failures: list[dict[str, Any]] = []
        blocked_info: Optional[dict[str, Any]] = None

        try:
            handle = ctx.session_manager.get_live_handle(summary.id)
            if handle is None:
                raise RuntimeError(f"Live handle unavailable for session {summary.id}")
            page = handle.page
            context = handle.context
            await install_resource_blocker(
                page,
                block_types,
                block_third_party=block_third_party,
                origin=origin,
            )

            while queued and len(visited) < max_pages:
                ctx.check_cancelled()
                current_url, depth = queued.pop(0)
                recorder.record("navigation-start", url=current_url, depth=depth)

                try:
                    resp = await page.goto(current_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                    status_code = resp.status if resp else 0
                except Exception as exc:
                    failures.append({"url": current_url, "depth": depth, "error": str(exc)})
                    recorder.record("navigation-failed", url=current_url, error=str(exc))
                    continue

                visited.append(current_url)
                recorder.record("navigation-complete", url=current_url, actual_url=page.url, status=status_code, depth=depth)

                safe_return_url = page.url if page.url.startswith(origin) else base_url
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
                    recorder.record("blocked", **blocked_info)
                    try:
                        await page.screenshot(path=str(domain_dir / f"blocked-{len(visited)}.png"), full_page=True)
                    except Exception:
                        pass
                    break

                if "scroll" in actions:
                    telemetry = await simulate_human_visit(page, mouse_paths_enabled=ctx.cfg.stealth.mouse_paths_enabled)
                    recorder.record("human-behavior", url=page.url, telemetry=telemetry)

                if "click_video_controls" in actions or "watch_videos" in actions:
                    await exercise_media_controls(page, recorder)

                if "click_ads" in actions and ctx.targets.ad_click_selectors:
                    page, _ = await click_configured_selectors(
                        page, context, origin, safe_return_url,
                        ctx.targets.ad_click_selectors,
                        recorder=recorder, max_clicks=1, action_label="click-ad",
                    )

                if "close_ads" in actions:
                    page = await recover_cookie_or_ad_tabs(page, origin, safe_return_url)

                if depth < max_depth:
                    try:
                        links = await extract_internal_links(page, origin)
                        for link in links:
                            if link not in seen and len(seen) < max_pages * 3:
                                seen.add(link)
                                queued.append((link, depth + 1))
                    except Exception:
                        pass

                if delay_ms > 0:
                    await asyncio.sleep(delay_ms / 1000.0)

            report = {
                "base_url": base_url,
                "session_id": summary.id,
                "visited_count": len(visited),
                "visited": visited,
                "failures_count": len(failures),
                "failures": failures,
                "blocked": blocked_info,
                "trace_path": str(domain_dir / "trace.jsonl"),
            }
            write_json_artifact(domain_dir / "results.json", report)
            domain_reports.append(report)
        finally:
            try:
                await ctx.session_manager.stop_session(summary.id)
            except Exception:
                pass

    summary_payload = {
        "cycle": ctx.cycle,
        "domains_count": len(domains),
        "total_visited": sum(r["visited_count"] for r in domain_reports),
        "total_failures": sum(r["failures_count"] for r in domain_reports),
        "challenge_detected": any(bool(r.get("blocked")) for r in domain_reports),
        "domains": domain_reports,
        "finished_at": int(time.time()),
    }
    write_json_artifact(ctx.artifact_dir / f"cycle-{ctx.cycle}-summary.json", summary_payload)
    await ctx.emit_progress(summary_payload)
    return summary_payload
