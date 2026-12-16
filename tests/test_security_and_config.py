"""Stage 2 Part 1: Foundation, security, config, storage, DB, theme, and legacy import tests."""

from __future__ import annotations

import importlib
import re
import time
import urllib.request
from pathlib import Path

import aiosqlite
import pytest
import yaml

from app.config import (
    MASKED_SECRET,
    AppSettings,
    mask_config,
    merge_config_preserving_secrets,
    validate_bind_host,
)
from app.db import DatabaseManager
from app.models import AppConfigModel
from app.storage import (
    REPO_ROOT,
    resolve_data_dir,
    safe_join,
    sanitize_filename,
)


# ---------------------------------------------------------------------------
# 1. Bind-host enforcement (Tailnet / Loopback only)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("100.71.101.21", "100.71.101.21"),
        ("  127.0.0.1  ", "127.0.0.1"),
        (" 100.71.101.21 ", "100.71.101.21"),
    ],
)
def test_validate_bind_host_allows_loopback_and_tailscale(raw_host: str, expected: str) -> None:
    assert validate_bind_host(raw_host) == expected


@pytest.mark.parametrize(
    "bad_host",
    [
        "0.0.0.0",
        "::",
        "",
        "   ",
        "localhost",
        "192.168.1.1",
        "8.8.8.8",
        "10.0.0.1",
        None,
        1234,
    ],
)
def test_validate_bind_host_rejects_wildcard_and_public_hosts(bad_host: object) -> None:
    with pytest.raises(ValueError):
        validate_bind_host(bad_host)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. AppSettings secret masking, merging, and YAML round-trip
# ---------------------------------------------------------------------------


def _build_secret_config() -> AppConfigModel:
    cfg = AppConfigModel()
    cfg.proxy.ipoasis_api_key = "ipoasis-secret-token-123"
    cfg.proxy.static_proxy_url = "http://proxyuser:proxypass@10.20.30.40:8080"
    cfg.automation.captcha_api_key = "captcha-secret-key-456"
    cfg.automation.multilogin_api_key = "ml-secret-key-789"
    cfg.automation.kameleo_api_token = "kameleo-secret-tok-000"
    return cfg


def test_mask_config_masks_all_secrets_and_sets_flags() -> None:
    raw = _build_secret_config()
    masked = mask_config(raw)

    assert masked.proxy.ipoasis_api_key == MASKED_SECRET
    assert masked.proxy.has_ipoasis_key is True
    assert masked.proxy.static_proxy_url is not None
    assert "proxypass" not in masked.proxy.static_proxy_url
    assert "proxyuser" not in masked.proxy.static_proxy_url
    assert "redacted:redacted@" in masked.proxy.static_proxy_url
    assert masked.proxy.has_static_proxy_secret is True

    assert masked.automation.captcha_api_key == MASKED_SECRET
    assert masked.automation.has_captcha_key is True
    assert masked.automation.multilogin_api_key == MASKED_SECRET
    assert masked.automation.has_multilogin_key is True
    assert masked.automation.kameleo_api_token == MASKED_SECRET
    assert masked.automation.has_kameleo_token is True

    # Original model must remain unmutated
    assert raw.proxy.ipoasis_api_key == "ipoasis-secret-token-123"


def test_merge_config_preserving_secrets_with_masked_and_none() -> None:
    existing = _build_secret_config()

    incoming_masked = {
        "browser": {"headless": True, "cdp_port": 9233},
        "proxy": {
            "ipoasis_api_key": MASKED_SECRET,
            "has_ipoasis_key": True,
            "static_proxy_url": "http://redacted:redacted@10.20.30.40:8080",
            "has_static_proxy_secret": True,
        },
        "automation": {
            "captcha_api_key": None,
            "multilogin_api_key": MASKED_SECRET,
            "kameleo_api_token": None,
        },
    }

    merged = merge_config_preserving_secrets(existing, incoming_masked, keep_existing=True)

    assert merged.browser.headless is True
    assert merged.browser.cdp_port == 9233
    assert merged.proxy.ipoasis_api_key == "ipoasis-secret-token-123"
    assert merged.proxy.static_proxy_url == "http://proxyuser:proxypass@10.20.30.40:8080"
    assert merged.automation.captcha_api_key == "captcha-secret-key-456"
    assert merged.automation.multilogin_api_key == "ml-secret-key-789"
    assert merged.automation.kameleo_api_token == "kameleo-secret-tok-000"
    assert merged.proxy.has_ipoasis_key is True
    assert merged.automation.has_captcha_key is True


def test_merge_config_rejects_invalid_bind_host() -> None:
    existing = AppConfigModel()
    with pytest.raises(ValueError, match="Forbidden bind host"):
        merge_config_preserving_secrets(existing, {"ui": {"bind_host": "0.0.0.0"}})
    with pytest.raises(ValueError, match="Forbidden bind host"):
        merge_config_preserving_secrets(existing, {"browser": {"cdp_bind_host": "::"}})


@pytest.mark.asyncio
async def test_app_settings_yaml_round_trip_and_db_persistence(
    isolated_settings: AppSettings,
    isolated_db: DatabaseManager,
) -> None:
    await isolated_settings.update_config(
        {
            "proxy": {
                "ipoasis_api_key": "live-ipoasis-secret",
                "static_proxy_url": "http://u1:p1@127.0.0.1:18888",
            },
            "automation": {
                "captcha_api_key": "live-captcha-secret",
                "kameleo_api_token": "live-kameleo-secret",
            },
        },
        db=isolated_db,
    )

    exported_yaml = isolated_settings.export_yaml(masked=True)
    for secret in ("live-ipoasis-secret", "p1", "live-captcha-secret", "live-kameleo-secret"):
        assert secret not in exported_yaml

    parsed = yaml.safe_load(exported_yaml)
    parsed["browser"]["viewport_width"] = 1440
    parsed["ui"]["accent"] = "sky"
    updated_yaml = yaml.safe_dump(parsed, sort_keys=False)

    masked_after_import = await isolated_settings.import_yaml(updated_yaml, db=isolated_db)
    assert masked_after_import.browser.viewport_width == 1440
    assert masked_after_import.ui.accent == "sky"
    assert masked_after_import.proxy.ipoasis_api_key == MASKED_SECRET
    assert masked_after_import.automation.captcha_api_key == MASKED_SECRET

    unmasked = isolated_settings.get_unmasked_config()
    assert unmasked.proxy.ipoasis_api_key == "live-ipoasis-secret"
    assert unmasked.proxy.static_proxy_url == "http://u1:p1@127.0.0.1:18888"
    assert unmasked.automation.captcha_api_key == "live-captcha-secret"
    assert unmasked.automation.kameleo_api_token == "live-kameleo-secret"

    # Reload into a fresh AppSettings instance from DB and confirm secrets survived
    reloaded = AppSettings(
        repo_root=isolated_settings.repo_root,
        storage=isolated_settings.storage,
        settings_yaml_path=isolated_settings.settings_yaml_path,
        env_path=isolated_settings.env_path,
    )
    masked_reloaded = await reloaded.load_from_db(isolated_db)
    assert masked_reloaded.browser.viewport_width == 1440
    assert masked_reloaded.proxy.has_ipoasis_key is True
    assert reloaded.get_unmasked_config().proxy.ipoasis_api_key == "live-ipoasis-secret"


# ---------------------------------------------------------------------------
# 3. Storage hygiene, path traversal, and Windows reserved name sanitization
# ---------------------------------------------------------------------------


def test_resolve_data_dir_defaults_to_e_drive_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUTOMATION_DATA_DIR", raising=False)
    resolved = resolve_data_dir()
    if Path("E:\\").exists():
        assert resolved == Path("E:\\automation-suite-data").resolve()
        assert resolved.drive.upper() == "E:"
    else:
        assert resolved.drive.upper() in {"E:", "F:", "G:", REPO_ROOT.drive.upper()}


@pytest.mark.parametrize(
    ("raw_name", "expected_not_reserved"),
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\Windows\\System32\\cmd.exe", "cmd.exe"),
        ("CON", "_CON"),
        ("NUL", "_NUL"),
        ("COM1", "_COM1"),
        ("con.txt", "_con.txt"),
        ("nul.log", "_nul.log"),
        ("com1.json", "_com1.json"),
        ("..", "_"),
        (".", "file"),
        ("", "file"),
    ],
)
def test_sanitize_filename_blocks_traversal_and_reserved_names(
    raw_name: str,
    expected_not_reserved: str,
) -> None:
    cleaned = sanitize_filename(raw_name)
    assert ".." not in cleaned
    assert "/" not in cleaned
    assert "\\" not in cleaned
    assert cleaned == expected_not_reserved


def test_safe_join_blocks_escapes_and_allows_nested_paths(tmp_path: Path) -> None:
    base = tmp_path / "artifacts"
    base.mkdir()

    valid = safe_join(base, "sess-1", "downloads", "report.txt")
    assert valid == (base / "sess-1" / "downloads" / "report.txt").resolve()

    for bad_parts in (
        ("..", "escape.txt"),
        ("sess-1", "..", "escape.txt"),
        ("a/b",),
        ("a\\b",),
        ("",),
        (".",),
        ("..secret",),
    ):
        with pytest.raises(ValueError):
            safe_join(base, *bad_parts)


# ---------------------------------------------------------------------------
# 4. SQLite DB: WAL mode, schema tables, throughput columns, retention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_db_wal_mode_tables_and_metric_columns(isolated_db: DatabaseManager) -> None:
    mode_row = await isolated_db.fetchone("PRAGMA journal_mode;")
    assert mode_row is not None
    assert str(mode_row[0]).lower() == "wal"

    table_rows = await isolated_db.fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    table_names = {row["name"] for row in table_rows}
    expected_tables = {
        "schema_migrations",
        "app_configs",
        "profiles",
        "cookie_pools",
        "profile_shared_pools",
        "cookies",
        "session_runs",
        "metric_samples",
        "rotation_events",
    }
    assert expected_tables <= table_names

    col_rows = await isolated_db.fetchall("PRAGMA table_info(metric_samples)")
    col_names = {row["name"] for row in col_rows}
    assert "bytes_per_sec_tx" in col_names
    assert "bytes_per_sec_rx" in col_names


@pytest.mark.asyncio
async def test_db_migration_adds_throughput_columns_on_legacy_table(tmp_path: Path) -> None:
    legacy_db_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(str(legacy_db_path)) as conn:
        await conn.execute(
            """
            CREATE TABLE metric_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                session_id TEXT,
                resolution_sec INTEGER NOT NULL DEFAULT 5,
                bytes_tx_total INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await conn.commit()

    db = DatabaseManager(legacy_db_path)
    await db.init_db()
    try:
        col_rows = await db.fetchall("PRAGMA table_info(metric_samples)")
        col_names = {row["name"] for row in col_rows}
        assert "bytes_per_sec_tx" in col_names
        assert "bytes_per_sec_rx" in col_names
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_db_retention_pruning_removes_old_and_keeps_recent_and_running(
    isolated_db: DatabaseManager,
) -> None:
    now = int(time.time())
    old_ts = now - (20 * 86400)
    recent_ts = now - 60

    await isolated_db.execute(
        "INSERT INTO metric_samples (ts, bytes_per_sec_tx, bytes_per_sec_rx) VALUES (?, ?, ?)",
        (old_ts, 100.0, 200.0),
    )
    await isolated_db.execute(
        "INSERT INTO metric_samples (ts, bytes_per_sec_tx, bytes_per_sec_rx) VALUES (?, ?, ?)",
        (recent_ts, 300.0, 400.0),
    )

    await isolated_db.execute(
        "INSERT INTO rotation_events (id, ts, trigger) VALUES (?, ?, ?)",
        ("rot-old", old_ts, "manual"),
    )
    await isolated_db.execute(
        "INSERT INTO rotation_events (id, ts, trigger) VALUES (?, ?, ?)",
        ("rot-new", recent_ts, "manual"),
    )

    await isolated_db.execute(
        """
        INSERT INTO session_runs (id, status, engine, headless, launch_mode, started_at, ended_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("sess-old-stopped", "stopped", "patchright", 1, "direct", old_ts - 10, old_ts),
    )
    await isolated_db.execute(
        """
        INSERT INTO session_runs (id, status, engine, headless, launch_mode, started_at, ended_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("sess-old-running", "running", "patchright", 1, "direct", old_ts, None),
    )
    await isolated_db.execute(
        """
        INSERT INTO session_runs (id, status, engine, headless, launch_mode, started_at, ended_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("sess-recent-stopped", "stopped", "camoufox", 1, "direct", recent_ts - 10, recent_ts),
    )

    summary = await isolated_db.prune_retention(retention_days=14)
    assert summary["metric_samples_deleted"] == 1
    assert summary["rotation_events_deleted"] == 1
    assert summary["session_runs_deleted"] == 1

    metrics_left = await isolated_db.fetchall("SELECT ts FROM metric_samples")
    assert [row["ts"] for row in metrics_left] == [recent_ts]

    rotations_left = await isolated_db.fetchall("SELECT id FROM rotation_events")
    assert [row["id"] for row in rotations_left] == ["rot-new"]

    sessions_left = await isolated_db.fetchall("SELECT id FROM session_runs ORDER BY id")
    assert [row["id"] for row in sessions_left] == ["sess-old-running", "sess-recent-stopped"]


# ---------------------------------------------------------------------------
# 5. VaultNoir light theme assets & tokens
# ---------------------------------------------------------------------------


def test_vaultnoir_light_theme_assets_and_tokens_present() -> None:
    theme_dir = REPO_ROOT / "app" / "ui" / "static" / "theme"
    required_files = [
        theme_dir / "tokens.css",
        theme_dir / "vaultnoir.css",
        theme_dir / "components.css",
        theme_dir / "sprite.svg",
        theme_dir / "fonts" / "fonts.css",
    ]
    for asset in required_files:
        assert asset.is_file(), f"Missing theme asset: {asset}"
        assert asset.stat().st_size > 0, f"Empty theme asset: {asset}"

    fonts_css = (theme_dir / "fonts" / "fonts.css").read_text(encoding="utf-8")
    for woff2 in re.findall(r"url\(\./([^)]+\.woff2)\)", fonts_css):
        font_file = theme_dir / "fonts" / woff2
        assert font_file.is_file(), f"Missing font referenced by fonts.css: {font_file}"

    tokens_css = (theme_dir / "tokens.css").read_text(encoding="utf-8")
    light_block_match = re.search(r':root\[data-theme="light"\]\s*\{([^}]*)\}', tokens_css)
    assert light_block_match is not None, "Missing :root[data-theme='light'] block in tokens.css"
    light_block = light_block_match.group(1)
    assert "--vwnr-bg: #f4f5f7;" in light_block
    for token in ("--vwnr-surface:", "--vwnr-line:", "--vwnr-text:", "--vwnr-muted:"):
        assert token in light_block
    for i in range(1, 6):
        assert f"--vwnr-cat-{i}:" in tokens_css
        assert f"--vwnr-ramp-{i}:" in tokens_css


# ---------------------------------------------------------------------------
# 6. Legacy backward-compatibility imports & local test server smoke
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("module_name", "expected_attrs"),
    [
        ("main", ("load_config", "run_single_session", "run_concurrent_sessions")),
        ("stealth_browser", ("create_stealth_context", "STEALTH_INIT_SCRIPT", "STEALTH_LAUNCH_ARGS")),
        ("browser_controller", ("BrowserController",)),
        (
            "proxy_rotation",
            (
                "resolve_proxy",
                "get_patchright_proxy",
                "redact_proxy_url",
                "send_tor_newnym",
                "fetch_ipoasis_proxy",
            ),
        ),
        ("firefox_profile", ("parse_profiles_ini", "resolve_firefox_profile_dir", "copy_firefox_profile")),
        ("trace_recorder", ("TraceRecorder", "AntiBotMetrics")),
        (
            "page_actions",
            (
                "normalize_internal_url",
                "classify_page_url",
                "is_likely_blocked",
                "recover_cookie_or_ad_tabs",
                "accept_cookie_overlay_if_visible",
                "acknowledge_age_gate_if_present",
                "crawl_links_breadth_first",
            ),
        ),
        ("humanizer", ("Humanizer", "load_natural_mouse_path_library")),
    ],
)
def test_legacy_module_imports_remain_backward_compatible(
    module_name: str,
    expected_attrs: tuple[str, ...],
) -> None:
    mod = importlib.import_module(module_name)
    for attr in expected_attrs:
        assert hasattr(mod, attr), f"{module_name} missing expected symbol {attr}"


def test_local_test_server_fixture_serves_html_headers_and_download(local_test_server) -> None:
    assert local_test_server.host == "127.0.0.1"

    with urllib.request.urlopen(local_test_server.url("/"), timeout=5) as resp:
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert resp.headers.get("X-Test-Server") == "automation-suite"
        assert "console.log('test-page:ready')" in html

    with urllib.request.urlopen(local_test_server.url("/download/sample-report.txt"), timeout=5) as resp:
        body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "attachment; filename=\"sample-report.txt\"" in (resp.headers.get("Content-Disposition") or "")
        assert "automation-suite-download:sample-report.txt" in body
