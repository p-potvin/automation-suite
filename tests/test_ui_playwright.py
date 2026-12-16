"""Stage 2 Part 6: Playwright GUI verification for the Light-Flipped VaultNoir 6-view SPA."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
import uvicorn

from app.config import MASKED_SECRET, AppSettings
from app.server import create_app
from app.services.vpn_fleet import VpnFleet
from app.storage import REPO_ROOT, init_storage


@pytest.fixture
def live_ui_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Run the real FastAPI + VaultNoir SPA on 127.0.0.1:<ephemeral_port> with isolated data."""
    data_dir = tmp_path / "ui-data"
    scripts_dir = tmp_path / "ui-scripts"
    fleet_dir = tmp_path / "ui-fleet"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    fleet_dir.mkdir(parents=True, exist_ok=True)

    storage = dataclasses.replace(init_storage(data_dir=data_dir, set_playwright_env=False), scripts_dir=scripts_dir)
    yaml_path = tmp_path / "settings.yaml"
    env_path = tmp_path / ".env"
    yaml_path.write_text("ui:\n  bind_host: 127.0.0.1\n  port: 8780\n", encoding="utf-8")
    env_path.write_text(f"PRIVADO_FLEET_DIR={fleet_dir}\n", encoding="utf-8")

    for key in (
        "AUTOMATION_UI_HOST",
        "AUTOMATION_UI_PORT",
        "IPOASIS_API_KEY",
        "MULTILOGIN_API_KEY",
        "KAMELEO_API_TOKEN",
        "PROXY_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    async def _mock_docker_down(self, args, cwd=None, timeout_sec: float = 30.0):
        return 1, "", "docker stopped in ui test"

    monkeypatch.setattr(VpnFleet, "_run_exec", _mock_docker_down)

    settings = AppSettings(
        repo_root=tmp_path,
        storage=storage,
        settings_yaml_path=yaml_path,
        env_path=env_path,
    )
    # Seed a secret so the UI test can confirm masking & secret preservation across save/reload
    settings._config.proxy.ipoasis_api_key = "ui-test-ipoasis-secret"
    settings._config.proxy.has_ipoasis_key = True

    state_holder: dict[str, Any] = {}
    ready_ev = threading.Event()
    stop_loop_ref: dict[str, Any] = {}

    def _serve() -> None:
        async def _runner() -> None:
            api = create_app(storage=storage, app_settings=settings)
            config = uvicorn.Config(
                api,
                host="127.0.0.1",
                port=0,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(config)
            stop_loop_ref["server"] = server
            serve_task = asyncio.create_task(server.serve())
            try:
                deadline = time.monotonic() + 15.0
                while not server.started:
                    if serve_task.done():
                        raise RuntimeError(f"Server exited early: {serve_task.exception()}")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for uvicorn UI server")
                    await asyncio.sleep(0.05)

                bound_sockets: list[tuple[str, int]] = []
                for srv in getattr(server, "servers", []) or []:
                    for sock in getattr(srv, "sockets", []) or []:
                        sn = sock.getsockname()
                        bound_sockets.append((str(sn[0]), int(sn[1])))

                state_holder["sockets"] = bound_sockets
                state_holder["host"] = bound_sockets[0][0]
                state_holder["port"] = bound_sockets[0][1]
                state_holder["base_url"] = f"http://{bound_sockets[0][0]}:{bound_sockets[0][1]}"
                state_holder["app"] = api
                state_holder["settings"] = settings
                ready_ev.set()

                await serve_task
            except Exception as exc:
                state_holder["error"] = exc
                ready_ev.set()

        asyncio.run(_runner())

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    assert ready_ev.wait(timeout=15.0), "UI server startup timed out"
    if "error" in state_holder:
        raise state_holder["error"]

    try:
        yield state_holder
    finally:
        server = stop_loop_ref.get("server")
        if server is not None:
            server.should_exit = True
        thread.join(timeout=10.0)


def test_ui_css_and_charts_contain_zero_raw_hex_codes() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    app_css = (REPO_ROOT / "app" / "ui" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    charts_js = (REPO_ROOT / "app" / "ui" / "static" / "js" / "charts.js").read_text(encoding="utf-8")
    assert hex_re.findall(app_css) == []
    assert hex_re.findall(charts_js) == []


@pytest.mark.asyncio
async def test_vaultnoir_six_view_spa_playwright_gui(live_ui_server: dict[str, Any]) -> None:
    from patchright.async_api import async_playwright

    base_url: str = live_ui_server["base_url"]
    sockets: list[tuple[str, int]] = live_ui_server["sockets"]
    settings: AppSettings = live_ui_server["settings"]

    # 1. Verify listening sockets are strictly 127.0.0.1 and never 0.0.0.0
    assert len(sockets) >= 1
    for ip, port in sockets:
        assert ip == "127.0.0.1"
        assert ip != "0.0.0.0"
        assert port > 0

    # Cross-check HTTP health & root HTML via httpx before browser launch
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as http_cli:
        h = await http_cli.get(f"{base_url}/api/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"
        assert h.json()["bind_host"] == "127.0.0.1"
        root_html = await http_cli.get(f"{base_url}/")
        assert root_html.status_code == 200
        assert 'data-theme="light"' in root_html.text

    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[str] = []
    bad_responses: list[str] = []

    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=True)
    context = await browser.new_context(viewport={"width": 1440, "height": 900})
    page = await context.new_page()

    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("requestfailed", lambda req: failed_requests.append(f"{req.method} {req.url}: {req.failure}"))
    page.on(
        "response",
        lambda resp: bad_responses.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
    )

    try:
        await page.goto(base_url, wait_until="networkidle")
        await page.wait_for_selector("#cfg-save-btn")

        # 2. Root VaultNoir light theme & computed --vwnr-bg (#f4f5f7)
        root_attrs = await page.evaluate(
            """() => {
                const el = document.documentElement;
                const cs = getComputedStyle(el);
                const htmlBg = getComputedStyle(el).backgroundColor;
                return {
                    cls: el.className,
                    theme: el.getAttribute('data-theme'),
                    accent: el.getAttribute('data-accent'),
                    vwnrBg: cs.getPropertyValue('--vwnr-bg').trim().toLowerCase(),
                    htmlBg,
                };
            }"""
        )
        assert "vwnr" in root_attrs["cls"]
        assert root_attrs["theme"] == "light"
        assert root_attrs["accent"] == "red"
        assert root_attrs["vwnrBg"] == "#f4f5f7"
        assert root_attrs["htmlBg"] == "rgb(244, 245, 247)"

        # Hover & focus state check on primary CTA + nav link
        await page.locator("#cfg-launch-btn").hover()
        await page.locator("#cfg-launch-btn").focus()
        focused_id = await page.evaluate("() => document.activeElement?.id || ''")
        assert focused_id == "cfg-launch-btn"

        # 3. Config view: verify masked secret, edit viewport_width & headless, save, reload
        api_key_val = await page.locator('input[name="proxy.ipoasis_api_key"]').input_value()
        assert api_key_val == MASKED_SECRET

        await page.locator('input[name="browser.viewport_width"]').fill("1440")
        headless_chk = page.locator('input[name="browser.headless"]')
        if not await headless_chk.is_checked():
            await page.locator('label.vwnr-switch:has(input[name="browser.headless"])').click()
        await page.locator("#cfg-save-btn").click()
        await page.wait_for_timeout(300)

        await page.reload(wait_until="networkidle")
        await page.wait_for_selector('input[name="browser.viewport_width"]')
        assert await page.locator('input[name="browser.viewport_width"]').input_value() == "1440"
        assert await page.locator('input[name="browser.headless"]').is_checked() is True
        assert await page.locator('input[name="proxy.ipoasis_api_key"]').input_value() == MASKED_SECRET
        assert settings.get_unmasked_config().proxy.ipoasis_api_key == "ui-test-ipoasis-secret"

        # 4. Navigate across all 6 views via topbar clicks (>= 2 links deep and back)
        for view_key, heading_sub in (
            ("sessions", "Sessions & Live Capture"),
            ("vpn", "PrivadoVPN Docker Fleet"),
            ("scripts", "Playwright Scripts & Codegen"),
            ("qa-runs", "QA Automation Runs"),
            ("profiles", "Browser Profiles & Cookie Scoping"),
            ("metrics", "Operational Metrics & KPIs"),
            ("config", "Launcher & Configuration"),
        ):
            await page.locator(f'.vwnr-nav a[data-view="{view_key}"]').click()
            await page.wait_for_selector("h1")
            h1_text = await page.locator("h1").inner_text()
            assert heading_sub in h1_text

        # Navigate via G+C/S/V/R/P/M keyboard shortcuts (blur active element first so key handler runs)
        await page.evaluate("() => document.activeElement?.blur?.()")
        for key, heading_sub in (
            ("s", "Sessions & Live Capture"),
            ("v", "PrivadoVPN Docker Fleet"),
            ("r", "Playwright Scripts & Codegen"),
            ("q", "QA Automation Runs"),
            ("p", "Browser Profiles & Cookie Scoping"),
            ("m", "Operational Metrics & KPIs"),
            ("c", "Launcher & Configuration"),
        ):
            await page.keyboard.press("g")
            await page.keyboard.press(key)
            await page.wait_for_function(
                "(expected) => document.querySelector('h1')?.textContent?.includes(expected)",
                arg=heading_sub,
            )

        # 5. Empty state checks in Sessions -> VPN Rotation History -> Profiles
        await page.locator('.vwnr-nav a[data-view="sessions"]').click()
        await page.wait_for_selector(".vwnr-empty")
        assert "No browser sessions yet" in await page.locator("#app-main").inner_text()

        # 6. VPN Fleet view: status badge + catalog country search + empty rotation history
        await page.locator('.vwnr-nav a[data-view="vpn"]').click()
        await page.wait_for_selector("#vpn-catalog-search")
        vpn_text = await page.locator("#app-main").inner_text()
        assert "engine_stopped" in vpn_text
        assert "No exit rotations recorded yet" in vpn_text

        await page.locator("#vpn-catalog-search").fill("Germany")
        await page.wait_for_function(
            "() => document.querySelectorAll('.as-catalog-card').length === 1"
        )
        assert "Frankfurt" in await page.locator("#vpn-catalog-wrap").inner_text()
        await page.locator("#vpn-catalog-search").fill("")

        # 7. Scripts view: inspect script list + open & close New Script modal + inspect Codegen panel
        await page.locator('.vwnr-nav a[data-view="scripts"]').click()
        await page.wait_for_selector("#scr-new-btn")
        assert "main.py" in await page.locator("#app-main").inner_text()
        assert await page.locator("#cg-start-btn").is_visible()
        assert await page.locator("#cg-log-box").is_visible()

        await page.locator("#scr-new-btn").click()
        await page.wait_for_selector("#modal-scr-name")
        await page.locator("#modal-scr-cancel").click()
        await page.wait_for_function("() => !document.querySelector('#modal-scr-name')")

        # 7b. QA Runs view: 5 preset cards + Local Targets Config editor save
        await page.locator('.vwnr-nav a[data-view="qa-runs"]').click()
        await page.wait_for_selector(".as-preset-card")
        preset_count = await page.locator(".as-preset-card").count()
        assert preset_count == 5
        await page.locator("#qa-toggle-targets-btn").click()
        await page.wait_for_selector("#qa-targets-panel")
        await page.locator("#qa-tgt-codes").fill("demo=https://example.com")
        await page.locator("#qa-targets-save-btn").click()
        await page.wait_for_timeout(200)

        # 8. Profiles & Cookies view: empty state -> create profile -> add cookie -> verify mask vs Reveal
        await page.locator('.vwnr-nav a[data-view="profiles"]').click()
        await page.wait_for_selector("#prof-create-btn")
        assert "No profiles yet" in await page.locator("#app-main").inner_text()

        await page.locator("#prof-create-btn").click()
        await page.wait_for_selector("#modal-prof-name")
        await page.locator("#modal-prof-name").fill("ui-profile-1")
        await page.locator("#modal-prof-submit").click()
        await page.wait_for_function(
            "() => document.querySelector('#app-main')?.textContent?.includes('ui-profile-1')"
        )

        await page.locator("#ck-add-btn").click()
        await page.wait_for_selector("#mc-name")
        await page.locator("#mc-name").fill("ui_ck")
        await page.locator("#mc-domain").fill(".example.com")
        await page.locator("#mc-value").fill("secret-ui-val")
        await page.locator("#mc-save").click()
        await page.wait_for_function(
            "() => document.querySelector('#app-main')?.textContent?.includes('ui_ck')"
        )

        # Masked by default
        table_text_masked = await page.locator("table.vwnr-table").inner_text()
        assert MASKED_SECRET in table_text_masked
        assert "secret-ui-val" not in table_text_masked

        # Edit masked cookie metadata while leaving #mc-value blank -> secret preserved!
        await page.locator('[data-ck-edit]').first.click()
        await page.wait_for_selector("#mc-save")
        assert await page.locator("#mc-value").input_value() == ""
        await page.locator("#mc-samesite").select_option("Strict")
        await page.locator('label.vwnr-switch:has(#mc-httponly)').click()
        await page.locator("#mc-save").click()
        await page.wait_for_function(
            "() => document.querySelector('table.vwnr-table')?.textContent?.includes('Strict')"
        )

        # Click Reveal Values -> original secret preserved alongside updated metadata
        await page.locator("#ck-unmask-btn").click()
        await page.wait_for_function(
            "() => document.querySelector('table.vwnr-table')?.textContent?.includes('secret-ui-val')"
        )
        revealed_text = await page.locator("table.vwnr-table").inner_text()
        assert "HttpOnly" in revealed_text
        assert "Strict" in revealed_text

        # 9. Metrics view: 4 Canvas elements with non-zero bounding boxes + accent & theme switches
        await page.locator('.vwnr-nav a[data-view="metrics"]').click()
        await page.wait_for_selector("#chart-throughput")

        for canvas_id in ("#chart-throughput", "#chart-requests", "#chart-latency", "#chart-health"):
            box = await page.locator(canvas_id).bounding_box()
            assert box is not None
            assert box["width"] >= 200
            assert box["height"] >= 150

        # Toggle accent -> sky, verify token updates
        await page.locator('[data-accent-choice="sky"]').click()
        await page.wait_for_function(
            "() => document.documentElement.getAttribute('data-accent') === 'sky'"
        )
        sky_accent = await page.evaluate(
            "() => getComputedStyle(document.documentElement).getPropertyValue('--vwnr-accent').trim().toLowerCase()"
        )
        assert sky_accent == "#0d8dc1"

        # Toggle theme -> dark -> light and confirm computed --vwnr-bg updates
        await page.locator("#theme-toggle-btn").click()
        await page.wait_for_function(
            "() => document.documentElement.getAttribute('data-theme') === 'dark'"
        )
        dark_bg = await page.evaluate(
            "() => getComputedStyle(document.documentElement).getPropertyValue('--vwnr-bg').trim().toLowerCase()"
        )
        assert dark_bg == "#0a0b0e"

        await page.locator("#theme-toggle-btn").click()
        await page.wait_for_function(
            "() => document.documentElement.getAttribute('data-theme') === 'light'"
        )
        light_bg = await page.evaluate(
            "() => getComputedStyle(document.documentElement).getPropertyValue('--vwnr-bg').trim().toLowerCase()"
        )
        assert light_bg == "#f4f5f7"

        # 10. Rapid view switching (vpn -> metrics -> scripts -> sessions) settles on #sessions
        for target in ("vpn", "metrics", "scripts", "sessions"):
            await page.locator(f'.vwnr-nav a[data-view="{target}"]').click()
        await page.wait_for_function(
            "() => window.location.hash === '#sessions' && document.querySelector('#app-main h1')?.textContent?.includes('Sessions & Live Capture')"
        )

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert failed_requests == [], f"Failed requests: {failed_requests}"
        assert bad_responses == [], f"HTTP >=400 responses: {bad_responses}"
    finally:
        await context.close()
        await browser.close()
        await pw.stop()
