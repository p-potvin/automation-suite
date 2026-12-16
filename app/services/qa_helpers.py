"""Shared async helpers, challenge detection, and execution context for QA runners."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.models import AppConfigModel, QaTargetsConfig
from app.services.profile_service import ProfileService
from app.services.session_manager import SessionManager
from app.services.vpn_fleet import VpnFleet
from humanizer import Humanizer
from page_actions import (
    accept_cookie_overlay_if_visible,
    acknowledge_age_gate_if_present,
    classify_page_url,
    is_likely_blocked,
    recover_cookie_or_ad_tabs,
)
from trace_recorder import TraceRecorder

log = logging.getLogger(__name__)

CHALLENGE_IFRAME_SELECTORS: tuple[str, ...] = (
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="hcaptcha.com"]',
    'iframe[src*="recaptcha"]',
)


class QaRunCancelled(asyncio.CancelledError):
    """Raised cooperatively when a QA run is stopped/cancelled."""


@dataclass
class QaRunContext:
    run_id: str
    cycle: int
    artifact_dir: Path
    cfg: AppConfigModel
    targets: QaTargetsConfig
    params: dict[str, Any]
    session_manager: SessionManager
    vpn_fleet: VpnFleet
    profile_service: ProfileService
    stop_event: asyncio.Event
    _log_cb: Callable[[str, str, Optional[str], dict[str, Any]], Awaitable[None]]
    _session_cb: Callable[[str], Awaitable[None]]
    _progress_cb: Callable[[dict[str, Any]], Awaitable[None]]
    session_ids: list[str] = field(default_factory=list)

    async def log(
        self,
        level: str,
        message: str,
        *,
        session_id: Optional[str] = None,
        **data: Any,
    ) -> None:
        await self._log_cb(level, message, session_id, data)

    async def register_session(self, session_id: str) -> None:
        if session_id not in self.session_ids:
            self.session_ids.append(session_id)
        await self._session_cb(session_id)

    async def emit_progress(self, summary: dict[str, Any]) -> None:
        await self._progress_cb(summary)

    def check_cancelled(self) -> None:
        if self.stop_event.is_set():
            raise QaRunCancelled("QA run stopped by operator.")


def slugify(value: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(value or "").strip().lower()).strip("-._")
    return (cleaned or "item")[:max_len]


def apply_referrer(url: str, referrer: str, site_codes: Optional[dict[str, str]] = None) -> str:
    ref = str(referrer or "").strip()
    if not ref or ref.lower() == "none":
        return url
    codes = {k.strip().lower(): v for k, v in (site_codes or {}).items()}
    if ref.lower() in codes:
        param = f"ref={urllib.parse.quote(ref.lower())}"
    else:
        try:
            host = urllib.parse.urlparse(ref).hostname or ref
        except Exception:
            host = ref
        param = f"utm_source={urllib.parse.quote(host)}&utm_medium=referral"
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{param}"


async def detect_challenge_or_block(page: Any, status_code: int = 200) -> Optional[str]:
    """
    Detect HTTP blocks, challenge/CAPTCHA iframes, or challenge text without interacting with them.
    Returns a short reason string or None.
    """
    if status_code in {403, 429}:
        return f"http_{status_code}"

    for selector in CHALLENGE_IFRAME_SELECTORS:
        try:
            loc = page.locator(selector).first
            if await loc.count() > 0:
                return f"challenge_iframe:{selector}"
        except Exception:
            continue

    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        body_text = await page.locator("body").inner_text(timeout=3000)
    except Exception:
        body_text = ""

    combined = f"{title}\n{body_text}".strip()
    if len(combined) >= 50 and is_likely_blocked(body_text, title):
        return "challenge_text"
    return None


async def install_resource_blocker(
    page: Any,
    block_resource_types: Optional[set[str]] = None,
    *,
    block_third_party: bool = False,
    origin: Optional[str] = None,
) -> None:
    blocked_types = {t.strip().lower() for t in (block_resource_types or set()) if t.strip()}
    if not blocked_types and not block_third_party:
        return

    own_host = ""
    if origin:
        try:
            own_host = urllib.parse.urlparse(origin).netloc.lower()
        except Exception:
            own_host = ""

    async def _route_handler(route: Any) -> None:
        req = route.request
        rtype = str(getattr(req, "resource_type", "") or "").lower()
        if rtype in blocked_types:
            await route.abort()
            return
        if block_third_party and own_host:
            try:
                req_host = urllib.parse.urlparse(req.url).netloc.lower()
                if req_host and req_host != own_host and rtype not in {"document", "script", "xhr", "fetch", "stylesheet"}:
                    await route.abort()
                    return
            except Exception:
                pass
        await route.continue_()

    await page.route("**/*", _route_handler)


async def simulate_human_visit(page: Any, *, mouse_paths_enabled: bool = True) -> dict[str, Any]:
    """Perform natural human-like pauses, mouse paths, scrolling, and pointer moves."""
    telemetry: dict[str, Any] = {"scrolls": 0, "mouse_moves": 0, "natural_path_replayed": False}
    await asyncio.sleep(random.uniform(0.25, 0.55))

    if mouse_paths_enabled:
        try:
            telemetry["natural_path_replayed"] = bool(await Humanizer.replay_mouse_path(page))
        except Exception:
            pass

    try:
        viewport = await page.evaluate("() => ({ width: window.innerWidth, height: window.innerHeight })")
    except Exception:
        viewport = {"width": 1280, "height": 720}
    max_x = max(120, int(viewport.get("width", 1280)) - 40)
    max_y = max(120, int(viewport.get("height", 720)) - 40)

    for _ in range(2):
        dy = random.randint(150, 420)
        try:
            await page.mouse.wheel(0, dy)
            telemetry["scrolls"] += 1
        except Exception:
            break
        await asyncio.sleep(random.uniform(0.15, 0.35))

    for _ in range(3):
        try:
            await page.mouse.move(random.randint(40, max_x), random.randint(40, max_y), steps=6)
            telemetry["mouse_moves"] += 1
        except Exception:
            break
        await asyncio.sleep(random.uniform(0.08, 0.2))

    return telemetry


async def exercise_media_controls(page: Any, recorder: Optional[TraceRecorder] = None) -> bool:
    """Attempt lightweight play/mute/pause interaction on visible <video> elements."""
    try:
        video = page.locator("video").first
        if await video.count() == 0 or not await video.is_visible():
            return False
        await page.evaluate(
            """() => {
                const v = document.querySelector('video');
                if (!v) return false;
                v.muted = true;
                if (v.paused) { v.play().catch(() => {}); }
                return true;
            }"""
        )
        await asyncio.sleep(0.4)
        if recorder:
            recorder.record("media-controls-exercised", url=page.url)
        return True
    except Exception:
        return False


async def click_configured_selectors(
    page: Any,
    context: Any,
    origin: str,
    safe_return_url: str,
    selectors: list[str],
    *,
    recorder: Optional[TraceRecorder] = None,
    max_clicks: int = 1,
    action_label: str = "selector-click",
) -> tuple[Any, int]:
    """Click up to max_clicks visible elements from selectors, recovering off-origin tabs."""
    clicked = 0
    active_page = page
    for sel in selectors:
        if clicked >= max_clicks:
            break
        try:
            loc = active_page.locator(sel).first
            if await loc.count() == 0 or not await loc.is_visible():
                continue
            box = await loc.bounding_box()
            if box:
                await active_page.mouse.move(
                    box["x"] + box["width"] / 2,
                    box["y"] + box["height"] / 2,
                    steps=6,
                )
            await loc.click(timeout=5000)
            clicked += 1
            if recorder:
                recorder.record(action_label, selector=sel, url=active_page.url)
            await asyncio.sleep(0.35)
            active_page = await recover_cookie_or_ad_tabs(active_page, origin, safe_return_url)
        except Exception:
            continue
    return active_page, clicked


async def handle_site_gates(
    page: Any,
    *,
    expected_origin: str,
    safe_return_url: str,
    targets: QaTargetsConfig,
    recorder: Optional[TraceRecorder] = None,
) -> Any:
    """Handle configured cookie consent overlay and optional age-gate prompts."""
    active_page = page
    cookie_sel = targets.cookie_overlay_selector.strip() or "#ch2-dialog"
    accept_sel = targets.cookie_overlay_accept_selector.strip() or "button.ch2-allow-all-btn"
    if cookie_sel == "#ch2-dialog" and accept_sel == "button.ch2-allow-all-btn":
        active_page = await accept_cookie_overlay_if_visible(active_page, expected_origin, safe_return_url)
    else:
        try:
            dialog = active_page.locator(cookie_sel).first
            if await dialog.is_visible(timeout=1200):
                btn = active_page.locator(accept_sel).first
                await btn.click(timeout=5000)
                if recorder:
                    recorder.record("cookie-overlay-accepted", selector=accept_sel, url=active_page.url)
                active_page = await recover_cookie_or_ad_tabs(active_page, expected_origin, safe_return_url)
        except Exception:
            pass

    active_page = await acknowledge_age_gate_if_present(
        active_page,
        expected_origin=expected_origin,
        safe_return_url=safe_return_url,
    )
    return active_page


async def send_tor_newnym(host: str, port: int, password: str) -> bool:
    """Send SIGNAL NEWNYM to Tor control port."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
        try:
            writer.write(f'AUTHENTICATE "{password}"\r\n'.encode("utf-8"))
            await writer.drain()
            auth_resp = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="replace")
            if not auth_resp.startswith("250"):
                return False
            writer.write(b"SIGNAL NEWNYM\r\n")
            await writer.drain()
            sig_resp = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="replace")
            return sig_resp.startswith("250")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
    except Exception as exc:
        log.debug("Tor NEWNYM failed (%s:%s): %s", host, port, exc)
        return False


def write_json_artifact(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


__all__ = [
    "CHALLENGE_IFRAME_SELECTORS",
    "QaRunCancelled",
    "QaRunContext",
    "apply_referrer",
    "classify_page_url",
    "click_configured_selectors",
    "detect_challenge_or_block",
    "exercise_media_controls",
    "handle_site_gates",
    "install_resource_blocker",
    "send_tor_newnym",
    "simulate_human_visit",
    "slugify",
    "write_json_artifact",
]
