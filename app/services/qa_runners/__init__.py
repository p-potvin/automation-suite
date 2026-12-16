"""Registry of native Python QA automation run presets and runner functions."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from app.models import QaRunKind, QaRunPresetInfo
from app.services.qa_helpers import QaRunContext
from app.services.qa_runners.firefox_profile_crawl import run_firefox_profile_crawl
from app.services.qa_runners.full_qa_crawl import run_full_qa_crawl
from app.services.qa_runners.own_domain_stealth import run_own_domain_stealth
from app.services.qa_runners.shortlink_funnel import run_shortlink_funnel
from app.services.qa_runners.visibility_report import run_visibility_report

QaRunnerFunc = Callable[[QaRunContext], Awaitable[dict[str, Any]]]

QA_RUNNER_FUNCS: dict[QaRunKind, QaRunnerFunc] = {
    "full_qa_crawl": run_full_qa_crawl,
    "shortlink_funnel": run_shortlink_funnel,
    "own_domain_stealth": run_own_domain_stealth,
    "visibility_report": run_visibility_report,
    "firefox_profile_crawl": run_firefox_profile_crawl,
}

QA_RUN_PRESETS: dict[QaRunKind, QaRunPresetInfo] = {
    "full_qa_crawl": QaRunPresetInfo(
        kind="full_qa_crawl",
        title="Full QA Crawl",
        description="Multi-site concurrent stealth crawl with desktop/mobile viewport mix, human actions, and JSONL trace capture.",
        default_engine="patchright",
        default_headless=True,
        supports_loop=True,
        default_params={
            "sites": "",
            "concurrent_sessions": 1,
            "max_depth": 4,
            "max_pages": 12,
            "delay_ms": 750,
            "mobile_probability": 0.3,
            "referrer": "",
            "block_resource_types": "image,font",
        },
        param_schema=[
            {"key": "sites", "label": "Sites / Codes (comma-sep, blank=all)", "type": "text"},
            {"key": "concurrent_sessions", "label": "Concurrent Sessions", "type": "number", "min": 1, "max": 6},
            {"key": "max_depth", "label": "Max Depth", "type": "number", "min": 1, "max": 10},
            {"key": "max_pages", "label": "Max Pages / Site", "type": "number", "min": 1, "max": 200},
            {"key": "delay_ms", "label": "Delay (ms)", "type": "number", "min": 0, "max": 30000},
            {"key": "mobile_probability", "label": "Mobile Probability (0-1)", "type": "number", "step": "0.1", "min": 0, "max": 1},
            {"key": "referrer", "label": "Referrer (code or URL)", "type": "text"},
            {"key": "block_resource_types", "label": "Block Resource Types", "type": "text"},
        ],
    ),
    "shortlink_funnel": QaRunPresetInfo(
        kind="shortlink_funnel",
        title="Short-Link Funnel",
        description="Verifies short-link resolution & return-domain landing across VPN workers with per-worker persistent profiles.",
        default_engine="patchright",
        default_headless=False,
        supports_loop=True,
        default_params={
            "target_url": "",
            "steps_count": 1,
            "nav_timeout_ms": 45000,
            "wait_resolve_ms": 20000,
            "use_per_worker_profiles": True,
        },
        param_schema=[
            {"key": "target_url", "label": "Target URL / Code (blank=first target)", "type": "text"},
            {"key": "steps_count", "label": "Steps (round-robin workers)", "type": "number", "min": 1, "max": 10},
            {"key": "nav_timeout_ms", "label": "Nav Timeout (ms)", "type": "number", "min": 5000, "max": 120000},
            {"key": "wait_resolve_ms", "label": "Link Resolve Timeout (ms)", "type": "number", "min": 1000, "max": 60000},
            {"key": "use_per_worker_profiles", "label": "Per-Worker Persistent Profiles", "type": "boolean"},
        ],
    ),
    "own_domain_stealth": QaRunPresetInfo(
        kind="own_domain_stealth",
        title="Own-Domain Stealth",
        description="Lightweight stealth crawl on own domains with resource blocking, natural mouse paths, and off-origin tab recovery.",
        default_engine="patchright",
        default_headless=True,
        supports_loop=True,
        default_params={
            "domains": "",
            "max_depth": 3,
            "max_pages": 10,
            "delay_ms": 750,
            "block_resource_types": "image,media,font",
            "block_third_party": False,
        },
        param_schema=[
            {"key": "domains", "label": "Domains (comma-sep, blank=own_domains)", "type": "text"},
            {"key": "max_depth", "label": "Max Depth", "type": "number", "min": 1, "max": 10},
            {"key": "max_pages", "label": "Max Pages", "type": "number", "min": 1, "max": 200},
            {"key": "delay_ms", "label": "Delay (ms)", "type": "number", "min": 0, "max": 30000},
            {"key": "block_resource_types", "label": "Block Resource Types", "type": "text"},
            {"key": "block_third_party", "label": "Block Third-Party Assets", "type": "boolean"},
        ],
    ),
    "visibility_report": QaRunPresetInfo(
        kind="visibility_report",
        title="Search Visibility Report",
        description="Checks SERP rankings across DuckDuckGo, Bing, Google, and Brave for configured keywords and outputs JSON + Markdown.",
        default_engine="patchright",
        default_headless=True,
        supports_loop=True,
        default_params={
            "engines": "duckduckgo,bing",
            "keywords": "",
            "target_hostnames": "",
            "max_pages": 2,
            "safe_search": "off",
            "click_targets": True,
            "capture_screenshots": True,
        },
        param_schema=[
            {"key": "engines", "label": "Engines (duckduckgo,bing,google,brave)", "type": "text"},
            {"key": "keywords", "label": "Keywords (comma-sep, blank=defaults)", "type": "text"},
            {"key": "target_hostnames", "label": "Target Hostnames (comma-sep)", "type": "text"},
            {"key": "max_pages", "label": "Max SERP Pages", "type": "number", "min": 1, "max": 5},
            {"key": "safe_search", "label": "Safe Search (off/on/random)", "type": "text"},
            {"key": "click_targets", "label": "Visit Matched Targets", "type": "boolean"},
            {"key": "capture_screenshots", "label": "Capture SERP Screenshots", "type": "boolean"},
        ],
    ),
    "firefox_profile_crawl": QaRunPresetInfo(
        kind="firefox_profile_crawl",
        title="Firefox / Camoufox Profile Crawl",
        description="Stealth Firefox/Camoufox crawl using an isolated or cloned desktop Firefox profile with internal link discovery.",
        default_engine="camoufox",
        default_headless=False,
        supports_loop=True,
        default_params={
            "start_url": "",
            "max_depth": 4,
            "max_pages": 20,
            "delay_ms": 750,
            "stop_after_failures": 5,
            "allow_category_404": False,
            "clone_desktop_firefox_profile": False,
        },
        param_schema=[
            {"key": "start_url", "label": "Start URL / Code (blank=first target)", "type": "text"},
            {"key": "max_depth", "label": "Max Depth", "type": "number", "min": 1, "max": 10},
            {"key": "max_pages", "label": "Max Pages", "type": "number", "min": 1, "max": 200},
            {"key": "delay_ms", "label": "Delay (ms)", "type": "number", "min": 0, "max": 30000},
            {"key": "stop_after_failures", "label": "Stop After Failures", "type": "number", "min": 1, "max": 50},
            {"key": "allow_category_404", "label": "Allow /category/ 404s", "type": "boolean"},
            {"key": "clone_desktop_firefox_profile", "label": "Clone Local Firefox Profile", "type": "boolean"},
        ],
    ),
}

__all__ = [
    "QA_RUNNER_FUNCS",
    "QA_RUN_PRESETS",
    "QaRunnerFunc",
]
