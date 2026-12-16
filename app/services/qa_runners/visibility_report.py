"""Search visibility report runner (native Python port of run-search-visibility-report)."""

from __future__ import annotations

import asyncio
import random
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from app.models import SessionLaunchRequest
from app.services.qa_helpers import (
    QaRunContext,
    detect_challenge_or_block,
    handle_site_gates,
    simulate_human_visit,
    slugify,
    write_json_artifact,
)

SEARCH_ENGINE_HOSTS: dict[str, tuple[str, ...]] = {
    "google": ("google.", "gstatic.com", "googleusercontent.com"),
    "duckduckgo": ("duckduckgo.com", "duck.com"),
    "bing": ("bing.com", "microsoft.com", "msn.com"),
    "brave": ("brave.com", "search.brave.com"),
}


def build_engine_url(
    engine: str,
    *,
    keyword: str,
    safe_search: str,
    page_number: int,
    url_templates: Optional[dict[str, str]] = None,
) -> str:
    if url_templates and engine in url_templates:
        tpl = str(url_templates[engine])
        return tpl.format(
            keyword=urllib.parse.quote_plus(keyword),
            page=page_number,
            safe=safe_search,
        )

    q = urllib.parse.quote_plus(keyword)
    if engine == "google":
        safe = "active" if safe_search == "on" else "off"
        start = (page_number - 1) * 10
        return f"https://www.google.com/search?q={q}&num=10&start={start}&safe={safe}&pws=0"
    if engine == "duckduckgo":
        kp = "1" if safe_search == "on" else "-2"
        s = (page_number - 1) * 30
        return f"https://html.duckduckgo.com/html/?q={q}&s={s}&kp={kp}"
    if engine == "bing":
        adlt = "strict" if safe_search == "on" else "off"
        first = (page_number - 1) * 10 + 1
        return f"https://www.bing.com/search?q={q}&first={first}&count=10&adlt={adlt}"
    if engine == "brave":
        safesearch = "strict" if safe_search == "on" else "off"
        offset = (page_number - 1) * 10
        return f"https://search.brave.com/search?q={q}&offset={offset}&safesearch={safesearch}"
    raise ValueError(f"Unsupported search engine: {engine!r}")


def hostname_matches(hostname: str, target: str) -> bool:
    h = hostname.lower().strip()
    t = target.lower().strip()
    if not h or not t:
        return False
    return h == t or h.endswith(f".{t}")


def match_target_hostname(url: str, target_hostnames: list[str]) -> Optional[str]:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return None
    for target in target_hostnames:
        if hostname_matches(host, target):
            return target
    return None


def is_search_engine_url(url: str, engine: str, url_templates: Optional[dict[str, str]] = None) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if url_templates and engine in url_templates:
        tpl_host = (urllib.parse.urlparse(url_templates[engine]).hostname or "").lower()
        if tpl_host and host == tpl_host:
            return True
    return any(part in host for part in SEARCH_ENGINE_HOSTS.get(engine, ()))


async def _handle_ordinary_consent(page: Any) -> None:
    for label in ("Accept all", "I agree", "Accept", "Agree"):
        try:
            btn = page.get_by_role("button", name=label).first
            if await btn.count() > 0 and await btn.is_visible():
                await btn.click(timeout=3000)
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
                return
        except Exception:
            continue


async def _extract_serp_results(page: Any, engine: str, page_number: int) -> list[dict[str, Any]]:
    return await page.evaluate(
        """({ engineName, pageNo }) => {
            function resolveHref(href) {
                if (!href) return null;
                try {
                    const parsed = new URL(href, location.href);
                    const q = parsed.searchParams.get('q');
                    const uddg = parsed.searchParams.get('uddg');
                    return q || uddg || parsed.toString();
                } catch {
                    return null;
                }
            }
            function isSearchHost(url) {
                try {
                    const host = new URL(url).hostname.toLowerCase();
                    return [
                        'google.', 'gstatic.com', 'googleusercontent.com',
                        'duckduckgo.com', 'duck.com',
                        'bing.com', 'microsoft.com', 'msn.com',
                        'brave.com', 'search.brave.com',
                    ].some((h) => host.includes(h));
                } catch {
                    return true;
                }
            }
            function cleanText(val) {
                return (val || '').replace(/\\s+/g, ' ').trim();
            }
            const seen = new Set();
            const out = [];
            for (const anchor of Array.from(document.querySelectorAll('a[href]'))) {
                const url = resolveHref(anchor.href);
                if (!url || !/^https?:\\/\\//i.test(url) || isSearchHost(url)) continue;
                const normalized = url.replace(/#.*$/, '');
                if (seen.has(normalized)) continue;
                const container = anchor.closest('article, li, .g, .b_algo, .result, [data-testid], div') || anchor.parentElement;
                const text = cleanText(container?.innerText || anchor.textContent || '');
                const title = cleanText(anchor.textContent || text.split(' ').slice(0, 12).join(' '));
                if (!title || title.length < 2) continue;
                const sponsored = /sponsored|ad\\s*\\u00b7|advertisement/.test(text.toLowerCase());
                seen.add(normalized);
                out.push({
                    engine: engineName,
                    page: pageNo,
                    url: normalized,
                    title,
                    snippet: text.slice(0, 400),
                    resultType: sponsored ? 'ad' : 'organic',
                });
            }
            return out;
        }""",
        {"engineName": engine, "pageNo": page_number},
    )


def _render_markdown_report(
    *,
    run_id: str,
    cycle: int,
    target_hostnames: list[str],
    sessions: list[dict[str, Any]],
) -> str:
    lines = [
        f"# Search Visibility Report (`{run_id}` / cycle {cycle})",
        "",
        f"- Target hostnames: {', '.join(target_hostnames) or '(none)'}",
        f"- Sessions executed: {len(sessions)}",
        "",
        "| Session | Engine | Keyword | Status | Pages | Results | First Matches |",
        "| --- | --- | --- | --- | ---: | ---: | --- |",
    ]
    for s in sessions:
        matches = []
        for host, hit in (s.get("first_appearance") or {}).items():
            if hit:
                matches.append(f"{host}: p{hit['page']} #{hit['rank']}")
        lines.append(
            f"| {s['session_label']} | {s['engine']} | {s['keyword']} | {s['status']} | "
            f"{s['pages_checked']} | {s['results_count']} | {', '.join(matches) or '—'} |"
        )
    return "\n".join(lines) + "\n"


async def run_visibility_report(ctx: QaRunContext) -> dict[str, Any]:
    """Check search visibility across engines and keywords and emit JSON + Markdown reports."""
    p = ctx.params
    raw_engines = p.get("engines") or ["duckduckgo", "bing", "google", "brave"]
    if isinstance(raw_engines, str):
        engines = [x.strip().lower() for x in raw_engines.split(",") if x.strip()]
    else:
        engines = [str(x).strip().lower() for x in raw_engines if str(x).strip()]

    raw_keywords = p.get("keywords") or ctx.targets.default_keywords
    if isinstance(raw_keywords, str):
        keywords = [x.strip() for x in raw_keywords.split(",") if x.strip()]
    else:
        keywords = [str(x).strip() for x in (raw_keywords or []) if str(x).strip()]
    if not keywords:
        raise ValueError("No keywords configured. Add default_keywords in Local Targets Config or pass params.keywords.")

    raw_targets = p.get("target_hostnames") or ctx.targets.target_hostnames
    if isinstance(raw_targets, str):
        target_hostnames = [x.strip().lower() for x in raw_targets.split(",") if x.strip()]
    else:
        target_hostnames = [str(x).strip().lower() for x in (raw_targets or []) if str(x).strip()]
    if not target_hostnames:
        for u in list(ctx.targets.site_codes.values()) + list(ctx.targets.own_domains):
            host = (urllib.parse.urlparse(u).hostname or "").lower()
            if host and host not in target_hostnames:
                target_hostnames.append(host)

    max_pages = max(1, min(5, int(p.get("max_pages") or 2)))
    safe_search_cfg = str(p.get("safe_search") or "off").strip().lower()
    click_targets = bool(p.get("click_targets", True))
    own_domain_stealth = bool(p.get("own_domain_stealth", True))
    nav_timeout_ms = max(5000, min(120000, int(p.get("navigation_timeout_ms") or 30000)))
    capture_screenshots = bool(p.get("capture_screenshots", True))
    url_templates = p.get("engine_url_templates") if isinstance(p.get("engine_url_templates"), dict) else None

    cycle_dir = ctx.artifact_dir / f"cycle-{ctx.cycle}"
    screenshots_dir = cycle_dir / "screenshots"
    cycle_dir.mkdir(parents=True, exist_ok=True)
    if capture_screenshots:
        screenshots_dir.mkdir(parents=True, exist_ok=True)

    session_reports: list[dict[str, Any]] = []
    any_challenge = False
    idx = 0

    for engine in engines:
        for keyword in keywords:
            ctx.check_cancelled()
            session_label = f"{idx + 1:03d}-{engine}-{slugify(keyword, 24)}"
            safe_search = (
                safe_search_cfg
                if safe_search_cfg in {"on", "off"}
                else ("on" if random.random() >= 0.5 else "off")
            )

            launch_cfg = ctx.cfg.model_copy(deep=True)
            if launch_cfg.proxy.mode == "privado_fleet" and launch_cfg.proxy.worker_index is None:
                launch_cfg.proxy.worker_index = idx % 10

            await ctx.log("INFO", f"[{session_label}] Querying {engine} for {keyword!r}")
            summary = await ctx.session_manager.launch_session(
                SessionLaunchRequest(
                    target_url=None,
                    profile_id=p.get("profile_id"),
                    config_override=launch_cfg,
                    notes=f"qa_run:{ctx.run_id}:visibility_report:{session_label}",
                )
            )
            await ctx.register_session(summary.id)

            first_appearance: dict[str, Optional[dict[str, Any]]] = {h: None for h in target_hostnames}
            serp_session: dict[str, Any] = {
                "session_id": summary.id,
                "session_label": session_label,
                "engine": engine,
                "keyword": keyword,
                "safe_search": safe_search,
                "status": "not_run",
                "pages_checked": 0,
                "results_count": 0,
                "first_appearance": first_appearance,
                "landings": [],
                "errors": [],
            }

            try:
                handle = ctx.session_manager.get_live_handle(summary.id)
                if handle is None:
                    raise RuntimeError(f"Live handle unavailable for session {summary.id}")
                page = handle.page

                for page_no in range(1, max_pages + 1):
                    ctx.check_cancelled()
                    search_url = build_engine_url(
                        engine,
                        keyword=keyword,
                        safe_search=safe_search,
                        page_number=page_no,
                        url_templates=url_templates,
                    )
                    try:
                        resp = await page.goto(search_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                        status_code = resp.status if resp else 0
                    except Exception as exc:
                        serp_session["status"] = "failed"
                        serp_session["errors"].append({"page": page_no, "error": str(exc)})
                        break

                    await _handle_ordinary_consent(page)
                    serp_session["pages_checked"] = page_no

                    block_reason = await detect_challenge_or_block(page, status_code=status_code)
                    if block_reason:
                        any_challenge = True
                        serp_session["status"] = "blocked_or_challenged"
                        serp_session["block_reason"] = block_reason
                        if capture_screenshots:
                            try:
                                await page.screenshot(
                                    path=str(screenshots_dir / f"{session_label}-blocked-p{page_no}.png"),
                                    full_page=True,
                                )
                            except Exception:
                                pass
                        break

                    page_results = await _extract_serp_results(page, engine, page_no)
                    organic = [r for r in page_results if r.get("resultType") != "ad"]
                    for rank_idx, item in enumerate(organic):
                        rank = (page_no - 1) * 10 + rank_idx + 1
                        item["rank"] = rank
                        matched_host = match_target_hostname(item["url"], target_hostnames)
                        if matched_host and first_appearance.get(matched_host) is None:
                            first_appearance[matched_host] = {
                                "hostname": matched_host,
                                "page": page_no,
                                "rank": rank,
                                "url": item["url"],
                                "title": item["title"],
                            }

                    serp_session["results_count"] += len(organic)
                    if capture_screenshots and page_no == 1:
                        try:
                            await page.screenshot(
                                path=str(screenshots_dir / f"{session_label}-p1.png"),
                                full_page=True,
                            )
                        except Exception:
                            pass

                    if target_hostnames and all(first_appearance.get(h) is not None for h in target_hostnames):
                        break
                    if not is_search_engine_url(page.url, engine, url_templates=url_templates):
                        break

                if click_targets and serp_session["status"] != "blocked_or_challenged":
                    for host, found in first_appearance.items():
                        if not found:
                            continue
                        try:
                            lresp = await page.goto(found["url"], wait_until="domcontentloaded", timeout=nav_timeout_ms)
                            lstatus = lresp.status if lresp else 0
                            parsed_l = urllib.parse.urlparse(page.url)
                            page = await handle_site_gates(
                                page,
                                expected_origin=f"{parsed_l.scheme}://{parsed_l.netloc}",
                                safe_return_url=page.url,
                                targets=ctx.targets,
                            )
                            if own_domain_stealth:
                                await simulate_human_visit(page, mouse_paths_enabled=ctx.cfg.stealth.mouse_paths_enabled)
                            serp_session["landings"].append(
                                {"hostname": host, "url": found["url"], "final_url": page.url, "status": lstatus}
                            )
                        except Exception as exc:
                            serp_session["landings"].append(
                                {"hostname": host, "url": found["url"], "error": str(exc)}
                            )

                if serp_session["status"] == "not_run":
                    serp_session["status"] = (
                        "no_results_extracted"
                        if serp_session["pages_checked"] > 0 and serp_session["results_count"] == 0
                        else "ok"
                    )
            finally:
                try:
                    await ctx.session_manager.stop_session(summary.id)
                except Exception:
                    pass

            session_reports.append(serp_session)
            idx += 1

    md_text = _render_markdown_report(
        run_id=ctx.run_id,
        cycle=ctx.cycle,
        target_hostnames=target_hostnames,
        sessions=session_reports,
    )
    (cycle_dir / "report.md").write_text(md_text, encoding="utf-8")

    summary_payload = {
        "cycle": ctx.cycle,
        "engines": engines,
        "keywords_count": len(keywords),
        "target_hostnames": target_hostnames,
        "sessions_total": len(session_reports),
        "challenge_detected": any_challenge,
        "sessions": session_reports,
        "report_md_path": str(cycle_dir / "report.md"),
        "finished_at": int(time.time()),
    }
    write_json_artifact(cycle_dir / "report.json", summary_payload)
    await ctx.emit_progress(summary_payload)
    return summary_payload
