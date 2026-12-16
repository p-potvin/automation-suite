"""Stage 2 Part 2: Profiles, cookie scoping, script runner, and codegen service/route tests."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import types
from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.api.profile_routes import router as profile_router
from app.api.script_routes import router as script_router
from app.config import MASKED_SECRET, AppSettings
from app.db import DatabaseManager
from app.models import (
    AppConfigModel,
    CodegenStartRequest,
    CookieItem,
    CookiePoolCreate,
    ProfileCreate,
    ScriptRunRequest,
    ScriptSaveRequest,
)
from app.services.codegen_service import CodegenService
from app.services.cookie_service import CookieService, CookieValidationError
from app.services.profile_service import ProfileInUseError, ProfileService
from app.services.script_service import ScriptService, detect_script_mode
from app.storage import StoragePaths


@pytest.fixture
def m4_storage(tmp_path: Path, isolated_storage: StoragePaths) -> StoragePaths:
    """Isolate scripts_dir as well so script CRUD tests never touch REPO_ROOT/scripts."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    return dataclasses.replace(isolated_storage, scripts_dir=scripts_dir)


@pytest_asyncio.fixture
async def m4_app(
    isolated_db: DatabaseManager,
    m4_storage: StoragePaths,
    isolated_settings: AppSettings,
) -> AsyncIterator[dict[str, Any]]:
    active_ids: set[str] = set()
    events: list[Any] = []

    async def on_event(env: Any) -> None:
        events.append(env)

    cookie_svc = CookieService(isolated_db)
    profile_svc = ProfileService(
        db=isolated_db,
        storage=m4_storage,
        is_profile_active=lambda pid: pid in active_ids,
        cookie_service=cookie_svc,
    )
    script_svc = ScriptService(
        storage=m4_storage,
        settings=isolated_settings,
        profile_service=profile_svc,
        on_event=on_event,
    )
    codegen_svc = CodegenService(
        storage=m4_storage,
        cookie_service=cookie_svc,
        profile_service=profile_svc,
        on_event=on_event,
    )

    api = FastAPI()
    api.include_router(profile_router)
    api.include_router(script_router)
    api.state.db = isolated_db
    api.state.storage = m4_storage
    api.state.settings = isolated_settings
    api.state.cookie_service = cookie_svc
    api.state.profile_service = profile_svc
    api.state.script_service = script_svc
    api.state.codegen_service = codegen_svc
    api.state.session_manager = None
    api.state.vpn_fleet = None

    transport = httpx.ASGITransport(app=api)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "app": api,
            "client": client,
            "db": isolated_db,
            "storage": m4_storage,
            "settings": isolated_settings,
            "cookie_service": cookie_svc,
            "profile_service": profile_svc,
            "script_service": script_svc,
            "codegen_service": codegen_svc,
            "active_ids": active_ids,
            "events": events,
        }


# ---------------------------------------------------------------------------
# 1. Profile CRUD, clone, active-profile 409 guard, Firefox import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_crud_clone_and_active_409_guard(m4_app: dict[str, Any]) -> None:
    client: httpx.AsyncClient = m4_app["client"]
    storage: StoragePaths = m4_app["storage"]
    active_ids: set[str] = m4_app["active_ids"]

    # Whitespace-only name -> 400 Bad Request (not 409)
    ws_resp = await client.post("/api/profiles", json={"name": "   ", "engine": "patchright"})
    assert ws_resp.status_code == 400

    # Create
    resp = await client.post(
        "/api/profiles",
        json={
            "name": "Alpha Worker",
            "engine": "patchright",
            "locale": "en-CA",
            "timezone": "America/Toronto",
            "notes": "primary",
        },
    )
    assert resp.status_code == 201
    created = resp.json()
    pid = created["id"]
    profile_dir = Path(created["dir_path"])
    assert profile_dir.is_dir()
    assert profile_dir.is_relative_to(storage.profiles_dir.resolve())

    # Duplicate name -> 409
    dup_resp = await client.post("/api/profiles", json={"name": "alpha worker", "engine": "patchright"})
    assert dup_resp.status_code == 409

    # Update & Get
    upd_resp = await client.patch(f"/api/profiles/{pid}", json={"notes": "updated-notes"})
    assert upd_resp.status_code == 200
    assert upd_resp.json()["notes"] == "updated-notes"

    # Populate profile directory with real + lock/cache files and attach a bound cookie
    (profile_dir / "prefs.txt").write_text("user_pref=1", encoding="utf-8")
    (profile_dir / "parent.lock").write_text("locked", encoding="utf-8")
    (profile_dir / "cache2").mkdir()
    (profile_dir / "cache2" / "junk.bin").write_bytes(b"123")

    pool_resp = await client.post("/api/cookie-pools", json={"name": "shared-pool-1"})
    assert pool_resp.status_code == 201
    pool_id = pool_resp.json()["id"]
    await client.post(f"/api/profiles/{pid}/pools/{pool_id}")
    await client.post(
        "/api/cookies",
        json={
            "profile_id": pid,
            "name": "sid",
            "value": "alpha-cookie",
            "domain": ".example.com",
        },
    )

    # Active-profile 409 guard blocks clone & delete
    active_ids.add(pid)
    clone_blocked = await client.post(f"/api/profiles/{pid}/clone", json={"name": "Alpha Clone"})
    assert clone_blocked.status_code == 409
    del_blocked = await client.delete(f"/api/profiles/{pid}")
    assert del_blocked.status_code == 409
    assert profile_dir.exists()

    # Inactive -> clone succeeds, copies non-lock/non-cache files, bound cookies, and pool links
    active_ids.remove(pid)
    clone_resp = await client.post(f"/api/profiles/{pid}/clone", json={"name": "Alpha Clone"})
    assert clone_resp.status_code == 201
    cloned = clone_resp.json()
    cloned_dir = Path(cloned["dir_path"])
    assert (cloned_dir / "prefs.txt").read_text(encoding="utf-8") == "user_pref=1"
    assert not (cloned_dir / "parent.lock").exists()
    assert not (cloned_dir / "cache2").exists()
    assert cloned["cookie_count"] == 1
    assert cloned["shared_pool_ids"] == [pool_id]

    # Delete cloned profile removes DB record & directory
    del_resp = await client.delete(f"/api/profiles/{cloned['id']}")
    assert del_resp.status_code == 200
    assert not cloned_dir.exists()
    get_gone = await client.get(f"/api/profiles/{cloned['id']}")
    assert get_gone.status_code == 404


@pytest.mark.asyncio
async def test_firefox_profile_import_by_path_and_ini_name(
    m4_app: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: httpx.AsyncClient = m4_app["client"]
    storage: StoragePaths = m4_app["storage"]

    # Build a fake Firefox profile directory
    ff_root = tmp_path / "appdata" / "Mozilla" / "Firefox"
    ff_profile = ff_root / "Profiles" / "abc123.default-release"
    ff_profile.mkdir(parents=True)
    (ff_profile / "prefs.js").write_text('user_pref("browser.startup.homepage", "about:blank");', encoding="utf-8")
    (ff_profile / "cookies.sqlite").write_bytes(b"sqlite-placeholder")
    (ff_profile / "parent.lock").write_text("lock", encoding="utf-8")
    (ff_root / "profiles.ini").write_text(
        "[Profile0]\nName=WorkFox\nIsRelative=1\nPath=Profiles/abc123.default-release\nDefault=1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))

    # Import by explicit directory path
    r1 = await client.post(
        "/api/profiles/import-firefox",
        json={"source": str(ff_profile), "name": "ImportedPath"},
    )
    assert r1.status_code == 201
    d1 = r1.json()
    assert d1["engine"] == "camoufox"
    p1_dir = Path(d1["dir_path"])
    assert p1_dir.is_relative_to(storage.profiles_dir.resolve())
    assert (p1_dir / "prefs.js").is_file()
    assert (p1_dir / "cookies.sqlite").is_file()
    assert not (p1_dir / "parent.lock").exists()

    # Import by profiles.ini Name
    r2 = await client.post(
        "/api/profiles/import-firefox",
        json={"source": "WorkFox", "name": "ImportedByName"},
    )
    assert r2.status_code == 201
    assert r2.json()["engine"] == "camoufox"


# ---------------------------------------------------------------------------
# 2. Cookie scoping, masking, promote/copy, JSON import/export, merge & sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cookie_scoping_masking_and_secret_preservation(m4_app: dict[str, Any]) -> None:
    client: httpx.AsyncClient = m4_app["client"]
    cookie_svc: CookieService = m4_app["cookie_service"]

    prof = (await client.post("/api/profiles", json={"name": "CookieProf", "engine": "patchright"})).json()
    pool = (await client.post("/api/cookie-pools", json={"name": "PoolAlpha"})).json()
    pid, pool_id = prof["id"], pool["id"]

    # Mutually exclusive scoping check (neither or both -> 400 / CookieValidationError)
    with pytest.raises(CookieValidationError):
        await cookie_svc.upsert_cookie(
            CookieItem(profile_id=pid, pool_id=pool_id, name="bad", value="1", domain=".example.com")
        )
    bad_resp = await client.post(
        "/api/cookies",
        json={"name": "orphan", "value": "1", "domain": ".example.com"},
    )
    assert bad_resp.status_code == 400

    # Upsert bound cookie -> masked by default
    saved = await client.post(
        "/api/cookies",
        json={
            "profile_id": pid,
            "name": "auth_tok",
            "value": "super-secret-cookie-val",
            "domain": ".example.com",
            "path": "/",
            "http_only": True,
            "secure": True,
        },
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["value"] == MASKED_SECRET
    assert body["has_value"] is True
    assert body["masked"] is True

    # List masked vs unmask=true
    listed_masked = (await client.get(f"/api/cookies?profile_id={pid}")).json()
    assert listed_masked[0]["value"] == MASKED_SECRET
    listed_unmasked = (await client.get(f"/api/cookies?profile_id={pid}&unmask=true")).json()
    assert listed_unmasked[0]["value"] == "super-secret-cookie-val"
    assert listed_unmasked[0]["masked"] is False

    # Updating metadata with value="****" OR (masked=True, value="") preserves original secret
    upd = await client.put(
        "/api/cookies?unmask=true",
        json={
            "id": body["id"],
            "profile_id": pid,
            "name": "auth_tok",
            "value": MASKED_SECRET,
            "domain": ".example.com",
            "path": "/",
            "same_site": "Strict",
        },
    )
    assert upd.status_code == 200
    assert upd.json()["value"] == "super-secret-cookie-val"
    assert upd.json()["same_site"] == "Strict"

    upd_blank_masked = await client.put(
        "/api/cookies?unmask=true",
        json={
            "id": body["id"],
            "profile_id": pid,
            "name": "auth_tok",
            "value": "",
            "masked": True,
            "domain": ".example.com",
            "path": "/",
            "http_only": True,
            "same_site": "Lax",
        },
    )
    assert upd_blank_masked.status_code == 200
    assert upd_blank_masked.json()["value"] == "super-secret-cookie-val"
    assert upd_blank_masked.json()["same_site"] == "Lax"


@pytest.mark.asyncio
async def test_cookie_promote_copy_json_roundtrip_merge_and_sync(m4_app: dict[str, Any]) -> None:
    client: httpx.AsyncClient = m4_app["client"]
    cookie_svc: CookieService = m4_app["cookie_service"]

    p1 = (await client.post("/api/profiles", json={"name": "P1", "engine": "patchright"})).json()["id"]
    p2 = (await client.post("/api/profiles", json={"name": "P2", "engine": "camoufox"})).json()["id"]
    pool = (await client.post("/api/cookie-pools", json={"name": "SharedPool"})).json()["id"]

    # Import Playwright JSON into shared pool
    imp = await client.post(
        "/api/cookies/import",
        json={
            "pool_id": pool,
            "cookies": [
                {
                    "name": "session",
                    "value": "shared-session-val",
                    "domain": ".site.test",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                },
                {
                    "name": "prefs",
                    "value": "theme=light",
                    "domain": ".site.test",
                    "path": "/",
                },
            ],
        },
    )
    assert imp.status_code == 200
    assert imp.json()["imported"] == 2

    # Export Playwright JSON from shared pool
    exported = (await client.get(f"/api/cookies/export?pool_id={pool}")).json()
    assert len(exported) == 2
    by_name = {c["name"]: c for c in exported}
    assert by_name["session"]["value"] == "shared-session-val"
    assert by_name["session"]["httpOnly"] is True

    # Attach pool to P1 and add a conflicting bound cookie on (name, domain, path)
    await client.post(f"/api/profiles/{p1}/pools/{pool}")
    bound_override = (
        await client.post(
            "/api/cookies",
            json={
                "profile_id": p1,
                "name": "session",
                "value": "bound-override-val",
                "domain": ".site.test",
                "path": "/",
            },
        )
    ).json()

    # Launch cookies masked by default, and bound > shared when unmasked
    launch_masked = (await client.get(f"/api/profiles/{p1}/launch-cookies")).json()
    assert all(c["value"] == MASKED_SECRET and c["masked"] is True for c in launch_masked)

    launch_unmasked = (await client.get(f"/api/profiles/{p1}/launch-cookies?unmask=true")).json()
    merged_map = {c["name"]: c["value"] for c in launch_unmasked}
    assert merged_map == {
        "session": "bound-override-val",
        "prefs": "theme=light",
    }

    # Promote a P1-only bound cookie to shared pool, then copy to P2
    p1_only = (
        await client.post(
            "/api/cookies",
            json={
                "profile_id": p1,
                "name": "token_x",
                "value": "val-x",
                "domain": ".api.test",
                "path": "/",
            },
        )
    ).json()
    promoted = (
        await client.post(
            f"/api/cookies/{p1_only['id']}/promote?unmask=true",
            json={"pool_id": pool, "remove_source": True},
        )
    ).json()
    assert promoted["pool_id"] == pool
    assert promoted["profile_id"] is None
    assert promoted["value"] == "val-x"
    # Source bound cookie removed when remove_source=True
    p1_bound_names = {c["name"] for c in (await client.get(f"/api/cookies?profile_id={p1}")).json()}
    assert "token_x" not in p1_bound_names

    copied = (
        await client.post(
            f"/api/cookies/{promoted['id']}/copy?unmask=true",
            json={"profile_id": p2},
        )
    ).json()
    assert copied["profile_id"] == p2
    assert copied["pool_id"] is None
    assert copied["value"] == "val-x"

    # sync_session_cookies updates P1 bound cookies AND refreshes matching keys in attached SharedPool
    sync_stats = await cookie_svc.sync_session_cookies(
        p1,
        [
            {"name": "prefs", "value": "theme=dark", "domain": ".site.test", "path": "/"},
            {"name": "ephemeral", "value": "only-bound", "domain": ".site.test", "path": "/"},
        ],
    )
    assert sync_stats == {"bound_upserted": 2, "shared_updated": 1}
    pool_after = {
        c["name"]: c["value"]
        for c in (await client.get(f"/api/cookies?pool_id={pool}&unmask=true")).json()
    }
    assert pool_after["prefs"] == "theme=dark"
    assert "ephemeral" not in pool_after
    assert bound_override["id"]


# ---------------------------------------------------------------------------
# 3. Script CRUD, traversal 400, built-in 403, async/sync execution, codegen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_script_crud_traversal_400_and_builtin_403(m4_app: dict[str, Any]) -> None:
    client: httpx.AsyncClient = m4_app["client"]

    # List always includes built-in main.py
    listed = (await client.get("/api/scripts")).json()
    assert any(s["name"] == "main.py" and s["is_builtin"] is True for s in listed)

    # Built-in main.py read works, overwrite/delete -> 403
    main_get = await client.get("/api/scripts/main.py")
    assert main_get.status_code == 200
    assert main_get.json()["is_builtin"] is True

    for protected_name in ("main.py", "builtin_main_flow.py"):
        p_save = await client.post("/api/scripts", json={"name": protected_name, "content": "print(1)"})
        assert p_save.status_code == 403
        p_del = await client.delete(f"/api/scripts/{protected_name}")
        assert p_del.status_code == 403

    # Path traversal blocked -> 400
    for bad_name in ("../escape.py", "..\\escape.py", "nested/evil.py", ".hidden.py"):
        r_save = await client.post("/api/scripts", json={"name": bad_name, "content": "print(1)"})
        assert r_save.status_code == 400

    for encoded_bad in ("..%2Fescape.py", "nested%2Fevil.py"):
        assert (await client.get(f"/api/scripts/{encoded_bad}")).status_code == 400
        assert (await client.delete(f"/api/scripts/{encoded_bad}")).status_code == 400

    # Save / get / list / delete normal script
    save_resp = await client.post(
        "/api/scripts",
        json={"name": "smoke_check", "content": "async def run(page):\n    print('ok')\n"},
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["name"] == "smoke_check.py"
    assert save_resp.json()["mode"] == "async"

    get_resp = await client.get("/api/scripts/smoke_check.py")
    assert get_resp.status_code == 200
    assert "print('ok')" in get_resp.json()["content"]

    del_resp = await client.delete("/api/scripts/smoke_check.py")
    assert del_resp.status_code == 200
    assert (await client.get("/api/scripts/smoke_check.py")).status_code == 404


def _install_fake_patchright_modules(monkeypatch: pytest.MonkeyPatch, call_log: list[dict[str, Any]]) -> None:
    """Install lightweight fake patchright.async_api and patchright.sync_api in sys.modules."""

    class _FakePage:
        async def goto(self, url: str) -> None:
            call_log.append({"op": "async.goto", "url": url})

    class _FakeSyncPage:
        def goto(self, url: str) -> None:
            call_log.append({"op": "sync.goto", "url": url})

    class _FakeAsyncContext:
        async def add_init_script(self, script: str) -> None:
            call_log.append({"op": "async.add_init_script", "script": script})

        async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
            call_log.append({"op": "async.add_cookies", "cookies": cookies})

        async def new_page(self) -> _FakePage:
            return _FakePage()

        async def close(self) -> None:
            call_log.append({"op": "async.ctx_close"})

    class _FakeSyncContext:
        def add_init_script(self, script: str) -> None:
            call_log.append({"op": "sync.add_init_script", "script": script})

        def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
            call_log.append({"op": "sync.add_cookies", "cookies": cookies})

        def new_page(self) -> _FakeSyncPage:
            return _FakeSyncPage()

        def close(self) -> None:
            call_log.append({"op": "sync.ctx_close"})

    class _FakeAsyncBrowser:
        async def new_context(self, **kwargs: Any) -> _FakeAsyncContext:
            call_log.append({"op": "async.new_context", "kwargs": kwargs})
            return _FakeAsyncContext()

        async def close(self) -> None:
            call_log.append({"op": "async.browser_close"})

    class _FakeSyncBrowser:
        def new_context(self, **kwargs: Any) -> _FakeSyncContext:
            call_log.append({"op": "sync.new_context", "kwargs": kwargs})
            return _FakeSyncContext()

        def close(self) -> None:
            call_log.append({"op": "sync.browser_close"})

    class _FakeAsyncBrowserType:
        name = "chromium"

        async def launch(self, **kwargs: Any) -> _FakeAsyncBrowser:
            call_log.append({"op": "async.launch", "kwargs": kwargs})
            return _FakeAsyncBrowser()

        async def launch_persistent_context(self, user_data_dir: str, **kwargs: Any) -> _FakeAsyncContext:
            call_log.append({"op": "async.launch_persistent", "dir": user_data_dir, "kwargs": kwargs})
            return _FakeAsyncContext()

    class _FakeSyncBrowserType:
        name = "chromium"

        def launch(self, **kwargs: Any) -> _FakeSyncBrowser:
            call_log.append({"op": "sync.launch", "kwargs": kwargs})
            return _FakeSyncBrowser()

        def launch_persistent_context(self, user_data_dir: str, **kwargs: Any) -> _FakeSyncContext:
            call_log.append({"op": "sync.launch_persistent", "dir": user_data_dir, "kwargs": kwargs})
            return _FakeSyncContext()

    class _FakeAsyncPlaywright:
        def __init__(self) -> None:
            self.chromium = _FakeAsyncBrowserType()
            self.firefox = _FakeAsyncBrowserType()
            self.webkit = _FakeAsyncBrowserType()

        async def stop(self) -> None:
            call_log.append({"op": "async.pw_stop"})

    class _FakeSyncPlaywright:
        def __init__(self) -> None:
            self.chromium = _FakeSyncBrowserType()
            self.firefox = _FakeSyncBrowserType()
            self.webkit = _FakeSyncBrowserType()

        def __enter__(self) -> _FakeSyncPlaywright:
            return self

        def __exit__(self, *args: object) -> None:
            call_log.append({"op": "sync.pw_exit"})

    class _AsyncEntry:
        async def start(self) -> _FakeAsyncPlaywright:
            return _FakeAsyncPlaywright()

    pkg = types.ModuleType("patchright")
    async_mod = types.ModuleType("patchright.async_api")
    sync_mod = types.ModuleType("patchright.sync_api")
    async_mod.async_playwright = lambda: _AsyncEntry()  # type: ignore[attr-defined]
    sync_mod.sync_playwright = lambda: _FakeSyncPlaywright()  # type: ignore[attr-defined]
    pkg.async_api = async_mod  # type: ignore[attr-defined]
    pkg.sync_api = sync_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "patchright", pkg)
    monkeypatch.setitem(sys.modules, "patchright.async_api", async_mod)
    monkeypatch.setitem(sys.modules, "patchright.sync_api", sync_mod)


@pytest.mark.asyncio
async def test_script_async_and_sync_execution_harness(
    m4_app: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: httpx.AsyncClient = m4_app["client"]
    call_log: list[dict[str, Any]] = []
    _install_fake_patchright_modules(monkeypatch, call_log)

    assert detect_script_mode("async def run(pw):\n    pass\n") == "async"
    assert detect_script_mode("def run(pw):\n    pass\n") == "sync"
    assert detect_script_mode("x = 1 + 2\n") == "unknown"

    prof = (await client.post("/api/profiles", json={"name": "ScriptRunnerProf", "engine": "patchright"})).json()
    pid = prof["id"]
    await client.post(
        "/api/cookies",
        json={"profile_id": pid, "name": "runner_ck", "value": "ckval", "domain": ".local.test"},
    )

    # Save async script (playwright param) & sync script (page param)
    async_code = (
        "async def run(playwright):\n"
        "    browser = await playwright.chromium.launch()\n"
        "    ctx = await browser.new_context()\n"
        "    page = await ctx.new_page()\n"
        "    await page.goto('http://127.0.0.1/async')\n"
        "    print('ASYNC_SCRIPT_OK')\n"
        "    await ctx.close()\n"
        "    await browser.close()\n"
    )
    sync_code = (
        "def run(page):\n"
        "    page.goto('http://127.0.0.1/sync')\n"
        "    print('SYNC_SCRIPT_OK')\n"
    )

    await client.post("/api/scripts", json={"name": "async_demo.py", "content": async_code})
    await client.post("/api/scripts", json={"name": "sync_demo.py", "content": sync_code})

    cfg_override = AppConfigModel()
    cfg_override.browser.engine = "patchright"
    cfg_override.browser.headless = True
    cfg_override.proxy.mode = "static_proxy"
    cfg_override.proxy.static_proxy_url = "http://127.0.0.1:18888"
    cfg_override.stealth.init_script = "window.__stealth = true;"

    r_async = await client.post(
        "/api/scripts/run",
        json={
            "script_name": "async_demo.py",
            "profile_id": pid,
            "config_override": cfg_override.model_dump(),
        },
    )
    assert r_async.status_code == 200
    a_body = r_async.json()
    assert a_body["status"] == "completed"
    assert a_body["mode"] == "async"
    assert "ASYNC_SCRIPT_OK" in a_body["output"]

    r_sync = await client.post(
        "/api/scripts/run",
        json={
            "script_name": "sync_demo.py",
            "profile_id": pid,
            "config_override": cfg_override.model_dump(),
        },
    )
    assert r_sync.status_code == 200
    s_body = r_sync.json()
    assert s_body["status"] == "completed"
    assert s_body["mode"] == "sync"
    assert "SYNC_SCRIPT_OK" in s_body["output"]

    ops = [entry["op"] for entry in call_log]
    assert "async.goto" in ops
    assert "sync.goto" in ops
    assert "async.add_cookies" in ops
    assert "sync.add_cookies" in ops
    assert "async.add_init_script" in ops
    assert "sync.add_init_script" in ops

    # Fail-closed privado_fleet (allow_direct_fallback=False) -> HTTP 503 for BOTH async & sync scripts
    fail_closed_cfg = AppConfigModel()
    fail_closed_cfg.browser.engine = "patchright"
    fail_closed_cfg.browser.headless = True
    fail_closed_cfg.proxy.mode = "privado_fleet"
    fail_closed_cfg.proxy.allow_direct_fallback = False

    r_fail_async = await client.post(
        "/api/scripts/run",
        json={"script_name": "async_demo.py", "config_override": fail_closed_cfg.model_dump()},
    )
    assert r_fail_async.status_code == 503

    r_fail_sync = await client.post(
        "/api/scripts/run",
        json={"script_name": "sync_demo.py", "config_override": fail_closed_cfg.model_dump()},
    )
    assert r_fail_sync.status_code == 503

    # Sync script using launch_persistent_context gets ProxyRouter + init_script + cookies injected
    call_log.clear()
    sync_persist_code = (
        "def run(playwright):\n"
        "    ctx = playwright.chromium.launch_persistent_context('ignored_dir')\n"
        "    page = ctx.new_page()\n"
        "    page.goto('http://127.0.0.1/sync-persist')\n"
        "    ctx.close()\n"
    )
    await client.post("/api/scripts", json={"name": "sync_persist.py", "content": sync_persist_code})
    r_sync_persist = await client.post(
        "/api/scripts/run",
        json={
            "script_name": "sync_persist.py",
            "profile_id": pid,
            "config_override": cfg_override.model_dump(),
        },
    )
    assert r_sync_persist.status_code == 200
    persist_calls = [e for e in call_log if e["op"] == "sync.launch_persistent"]
    assert len(persist_calls) == 1
    assert persist_calls[0]["kwargs"]["proxy"]["server"].startswith("http://127.0.0.1:")
    assert any(e["op"] == "sync.add_init_script" and "window.__stealth = true;" in e["script"] for e in call_log)
    assert any(e["op"] == "sync.add_cookies" for e in call_log)


@pytest.mark.asyncio
async def test_codegen_cli_args_and_temp_storage_cleanup(
    m4_app: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codegen_svc: CodegenService = m4_app["codegen_service"]
    storage: StoragePaths = m4_app["storage"]
    client: httpx.AsyncClient = m4_app["client"]

    prof = (await client.post("/api/profiles", json={"name": "CodegenProf", "engine": "patchright"})).json()
    pid = prof["id"]
    await client.post(
        "/api/cookies",
        json={"profile_id": pid, "name": "seed_ck", "value": "seed_val", "domain": ".example.com"},
    )

    out_path = storage.scripts_dir / "recorded_test.py"
    load_p = storage.tmp_dir / "load.json"
    save_p = storage.tmp_dir / "save.json"

    # 1. Verify exact CLI command construction for Patchright vs Camoufox/Firefox
    pr_cmd = codegen_svc.build_codegen_command(
        CodegenStartRequest(target_url="https://example.com", engine="patchright"),
        output_path=out_path,
        proxy_url="http://127.0.0.1:18888",
        load_storage_path=load_p,
        save_storage_path=save_p,
    )
    assert pr_cmd[:4] == [sys.executable, "-m", "patchright", "codegen"]
    assert "--output" in pr_cmd and str(out_path) in pr_cmd
    assert "--proxy-server" in pr_cmd and "http://127.0.0.1:18888" in pr_cmd
    assert "--load-storage" in pr_cmd and str(load_p) in pr_cmd
    assert "--save-storage" in pr_cmd and str(save_p) in pr_cmd
    assert pr_cmd[-1] == "https://example.com"

    fx_cmd = codegen_svc.build_codegen_command(
        CodegenStartRequest(target_url="https://example.org", engine="camoufox"),
        output_path=out_path,
    )
    assert fx_cmd[:6] == [sys.executable, "-m", "playwright", "codegen", "-b", "firefox"]

    # 2. Run start_codegen with a fast dummy python process that writes cookies to save_storage
    captured_tmp_paths: list[Path] = []

    def _fake_build_cmd(
        req: CodegenStartRequest,
        output_path: Path,
        proxy_url: str | None = None,
        load_storage_path: Path | None = None,
        save_storage_path: Path | None = None,
    ) -> list[str]:
        assert load_storage_path is not None and load_storage_path.exists()
        assert save_storage_path is not None
        captured_tmp_paths.append(save_storage_path)
        py_snippet = (
            "import json, pathlib;"
            f"p = pathlib.Path(r'{save_storage_path}');"
            "data = json.loads(p.read_text(encoding='utf-8'));"
            "assert len(data['cookies']) == 1;"
            "data['cookies'].append({'name':'recorded_ck','value':'new_val','domain':'.example.com','path':'/'});"
            "p.write_text(json.dumps(data), encoding='utf-8');"
            f"pathlib.Path(r'{output_path}').write_text('async def run(pw): pass\\n', encoding='utf-8');"
            "print('codegen-finished')"
        )
        return [sys.executable, "-c", py_snippet]

    monkeypatch.setattr(codegen_svc, "build_codegen_command", _fake_build_cmd)

    started = await codegen_svc.start_codegen(
        CodegenStartRequest(
            target_url="https://example.com",
            engine="patchright",
            output_name="recorded_flow",
            profile_id=pid,
            import_cookies_on_exit=True,
        ),
        proxy_url="http://secretuser:secretpass@127.0.0.1:18888",
    )
    assert started.running is True
    assert started.proxy_redacted is not None
    assert "secretpass" not in started.proxy_redacted

    # Wait for monitor task completion
    assert codegen_svc._monitor_task is not None
    await asyncio.wait_for(codegen_svc._monitor_task, timeout=5.0)

    final_status = codegen_svc.get_status()
    assert final_status.running is False
    assert final_status.exit_code == 0
    assert final_status.imported_cookies_count == 2

    # Mandatory cleanup: temp storage_state.json must be deleted on exit
    assert len(captured_tmp_paths) == 1
    assert not captured_tmp_paths[0].exists()
    assert list(storage.tmp_dir.glob("codegen_storage_*.json")) == []

    # Recorded cookie was imported into profile
    unmasked_cookies = (await client.get(f"/api/cookies?profile_id={pid}&unmask=true")).json()
    assert {c["name"]: c["value"] for c in unmasked_cookies} == {
        "seed_ck": "seed_val",
        "recorded_ck": "new_val",
    }

    # 3. _import_saved_cookies imports into BOTH profile_id AND pool_id when both are set
    pool = (await client.post("/api/cookie-pools", json={"name": "CodegenPool"})).json()
    pool_id = pool["id"]
    both_tmp = storage.tmp_dir / "codegen_both_test.json"
    both_tmp.write_text(
        json.dumps(
            {
                "cookies": [
                    {"name": "both_ck", "value": "both_val", "domain": ".example.com", "path": "/"}
                ]
            }
        ),
        encoding="utf-8",
    )
    try:
        imported_both = await codegen_svc._import_saved_cookies(
            both_tmp,
            CodegenStartRequest(
                target_url="https://example.com",
                profile_id=pid,
                pool_id=pool_id,
            ),
        )
        assert imported_both == 1
        prof_ck = {c["name"]: c["value"] for c in (await client.get(f"/api/cookies?profile_id={pid}&unmask=true")).json()}
        pool_ck = {c["name"]: c["value"] for c in (await client.get(f"/api/cookies?pool_id={pool_id}&unmask=true")).json()}
        assert prof_ck["both_ck"] == "both_val"
        assert pool_ck["both_ck"] == "both_val"
    finally:
        both_tmp.unlink(missing_ok=True)
