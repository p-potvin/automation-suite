"""Configuration management, bind-host enforcement, and secret-preserving updates."""

from __future__ import annotations

import copy
import logging
import os
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union

import yaml
from dotenv import dotenv_values

from app.models import ALLOWED_BIND_HOSTS, AppConfigModel, validate_bind_host_value
from app.storage import REPO_ROOT, StoragePaths, init_storage
from proxy_rotation import redact_proxy_url as _legacy_redact_proxy_url

if TYPE_CHECKING:
    from app.db import DatabaseManager

log = logging.getLogger(__name__)

MASKED_SECRET = "****"
DEFAULT_PRIVADO_FLEET_DIR = r"D:\prom-king\privado-vpn-fleet"
APP_CONFIG_DB_KEY = "app_config"


def validate_bind_host(host: str) -> str:
    """Ensure listening sockets bind strictly to loopback or the Tailscale interface."""
    return validate_bind_host_value(host)


def _is_placeholder_secret(value: Optional[str]) -> bool:
    if value is None:
        return True
    stripped = str(value).strip()
    if not stripped or stripped == MASKED_SECRET:
        return True
    upper = stripped.upper()
    return upper.startswith("YOUR_") or upper.startswith("CHANGEME")


def _clean_secret(value: Optional[str]) -> Optional[str]:
    if _is_placeholder_secret(value):
        return None
    return str(value).strip()


def redact_proxy_url(proxy_url: Optional[str]) -> Optional[str]:
    if not proxy_url:
        return None
    return _legacy_redact_proxy_url(proxy_url)


def _proxy_has_credentials(proxy_url: Optional[str]) -> bool:
    if not proxy_url:
        return False
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        return bool(parsed.username or parsed.password)
    except Exception:
        return False


def _is_redacted_proxy(proxy_url: Optional[str]) -> bool:
    if not proxy_url:
        return False
    return "redacted:redacted@" in proxy_url or proxy_url.strip() in {"redacted", MASKED_SECRET}


def mask_config(cfg: AppConfigModel) -> AppConfigModel:
    """Return a deep copy of AppConfigModel with all secrets masked and has_* flags set."""
    masked = cfg.model_copy(deep=True)

    ipoasis_secret = _clean_secret(masked.proxy.ipoasis_api_key)
    masked.proxy.has_ipoasis_key = ipoasis_secret is not None
    masked.proxy.ipoasis_api_key = MASKED_SECRET if ipoasis_secret else None

    if masked.proxy.static_proxy_url:
        has_creds = _proxy_has_credentials(masked.proxy.static_proxy_url)
        masked.proxy.has_static_proxy_secret = has_creds
        masked.proxy.static_proxy_url = (
            redact_proxy_url(masked.proxy.static_proxy_url) if has_creds else masked.proxy.static_proxy_url
        )
    else:
        masked.proxy.has_static_proxy_secret = False

    captcha_secret = _clean_secret(masked.automation.captcha_api_key)
    masked.automation.has_captcha_key = captcha_secret is not None
    masked.automation.captcha_api_key = MASKED_SECRET if captcha_secret else None

    ml_secret = _clean_secret(masked.automation.multilogin_api_key)
    masked.automation.has_multilogin_key = ml_secret is not None
    masked.automation.multilogin_api_key = MASKED_SECRET if ml_secret else None

    kameleo_secret = _clean_secret(masked.automation.kameleo_api_token)
    masked.automation.has_kameleo_token = kameleo_secret is not None
    masked.automation.kameleo_api_token = MASKED_SECRET if kameleo_secret else None

    return masked


def _deep_merge_dicts(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in updates.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _resolve_secret_update(
    existing_val: Optional[str],
    incoming_val: Any,
    has_flag: Optional[bool],
    keep_existing: bool,
) -> Optional[str]:
    if incoming_val == MASKED_SECRET:
        return existing_val
    if incoming_val is None or (isinstance(incoming_val, str) and incoming_val.strip() == ""):
        if keep_existing:
            return existing_val
        return None
    cleaned = _clean_secret(str(incoming_val))
    if cleaned is None and keep_existing:
        return existing_val
    return cleaned


def merge_config_preserving_secrets(
    existing: AppConfigModel,
    incoming: Union[AppConfigModel, dict[str, Any]],
    keep_existing: bool = True,
) -> AppConfigModel:
    """Merge incoming config changes while validating bind hosts and preserving secrets."""
    existing_dict = existing.model_dump()
    if isinstance(incoming, AppConfigModel):
        incoming_dict = incoming.model_dump(exclude_unset=True)
        # If passed a full model (e.g. from JSON body), include all top-level sections
        if not incoming_dict:
            incoming_dict = incoming.model_dump()
    elif isinstance(incoming, dict):
        incoming_dict = copy.deepcopy(incoming)
    else:
        raise TypeError("incoming config must be AppConfigModel or dict")

    merged_dict = _deep_merge_dicts(existing_dict, incoming_dict)
    candidate = AppConfigModel.model_validate(merged_dict)

    # Validate bind hosts strictly
    candidate.ui.bind_host = validate_bind_host(candidate.ui.bind_host)
    candidate.browser.cdp_bind_host = validate_bind_host(candidate.browser.cdp_bind_host)

    # Preserve or update secret fields
    inc_proxy = incoming_dict.get("proxy") if isinstance(incoming_dict.get("proxy"), dict) else {}
    if "ipoasis_api_key" in inc_proxy:
        candidate.proxy.ipoasis_api_key = _resolve_secret_update(
            existing.proxy.ipoasis_api_key,
            inc_proxy.get("ipoasis_api_key"),
            inc_proxy.get("has_ipoasis_key"),
            keep_existing,
        )
    else:
        candidate.proxy.ipoasis_api_key = existing.proxy.ipoasis_api_key

    if "static_proxy_url" in inc_proxy:
        raw_proxy = inc_proxy.get("static_proxy_url")
        if _is_redacted_proxy(raw_proxy) or raw_proxy == MASKED_SECRET:
            candidate.proxy.static_proxy_url = existing.proxy.static_proxy_url
        elif raw_proxy is None or (isinstance(raw_proxy, str) and raw_proxy.strip() == ""):
            candidate.proxy.static_proxy_url = (
                existing.proxy.static_proxy_url if keep_existing else None
            )
        else:
            candidate.proxy.static_proxy_url = str(raw_proxy).strip()
    else:
        candidate.proxy.static_proxy_url = existing.proxy.static_proxy_url

    inc_auto = incoming_dict.get("automation") if isinstance(incoming_dict.get("automation"), dict) else {}
    for field_name, flag_name in (
        ("captcha_api_key", "has_captcha_key"),
        ("multilogin_api_key", "has_multilogin_key"),
        ("kameleo_api_token", "has_kameleo_token"),
    ):
        existing_secret = getattr(existing.automation, field_name)
        if field_name in inc_auto:
            resolved = _resolve_secret_update(
                existing_secret,
                inc_auto.get(field_name),
                inc_auto.get(flag_name),
                keep_existing,
            )
            setattr(candidate.automation, field_name, resolved)
        else:
            setattr(candidate.automation, field_name, existing_secret)

    # Keep boolean flags accurate
    candidate.proxy.has_ipoasis_key = _clean_secret(candidate.proxy.ipoasis_api_key) is not None
    candidate.proxy.has_static_proxy_secret = _proxy_has_credentials(candidate.proxy.static_proxy_url)
    candidate.automation.has_captcha_key = _clean_secret(candidate.automation.captcha_api_key) is not None
    candidate.automation.has_multilogin_key = _clean_secret(candidate.automation.multilogin_api_key) is not None
    candidate.automation.has_kameleo_token = _clean_secret(candidate.automation.kameleo_api_token) is not None

    return candidate


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class AppSettings:
    """Loads, merges, masks, and persists application configuration."""

    def __init__(
        self,
        repo_root: Optional[Path] = None,
        storage: Optional[StoragePaths] = None,
        settings_yaml_path: Optional[Path] = None,
        env_path: Optional[Path] = None,
    ) -> None:
        self.repo_root = (repo_root or REPO_ROOT).resolve()
        self.storage = storage or init_storage()
        self.settings_yaml_path = settings_yaml_path or (self.repo_root / "config" / "settings.yaml")
        self.env_path = env_path or (self.repo_root / ".env")
        self._config: AppConfigModel = self._load_file_defaults()

    @property
    def privado_fleet_dir(self) -> Path:
        env_map = self._read_env_map()
        raw = env_map.get("PRIVADO_FLEET_DIR") or DEFAULT_PRIVADO_FLEET_DIR
        return Path(raw)

    def _read_env_map(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        if self.env_path.exists():
            raw = dotenv_values(self.env_path)
            for k, v in raw.items():
                if v is not None:
                    merged[str(k)] = str(v)
        for k, v in os.environ.items():
            merged[k] = v
        return merged

    def _load_file_defaults(self) -> AppConfigModel:
        cfg = AppConfigModel()
        yaml_data: dict[str, Any] = {}
        if self.settings_yaml_path.exists():
            try:
                loaded = yaml.safe_load(self.settings_yaml_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    yaml_data = loaded
            except Exception as exc:
                log.warning("Failed to parse %s: %s", self.settings_yaml_path, exc)

        # Map legacy settings.yaml sections
        stealth_y = yaml_data.get("stealth") if isinstance(yaml_data.get("stealth"), dict) else {}
        if stealth_y:
            provider = str(stealth_y.get("provider", "")).lower()
            if provider in {"patchright", "camoufox", "kameleo", "multilogin"}:
                cfg.browser.engine = provider  # type: ignore[assignment]
            if "headless" in stealth_y:
                cfg.browser.headless = _parse_bool(stealth_y["headless"], cfg.browser.headless)

        proxy_y = yaml_data.get("proxy") if isinstance(yaml_data.get("proxy"), dict) else {}
        if proxy_y.get("ipoasis_country"):
            cfg.proxy.ipoasis_country = str(proxy_y["ipoasis_country"])

        auto_y = yaml_data.get("automation") if isinstance(yaml_data.get("automation"), dict) else {}
        if auto_y:
            if "max_retries" in auto_y:
                cfg.automation.max_retries = int(auto_y["max_retries"])
            if "base_delay" in auto_y:
                cfg.automation.base_delay = float(auto_y["base_delay"])
            if "max_delay" in auto_y:
                cfg.automation.max_delay = float(auto_y["max_delay"])
            if "ip_rotation_interval" in auto_y:
                cfg.rotation.request_count_threshold = max(0, int(auto_y["ip_rotation_interval"]))
            captcha_key = _clean_secret(auto_y.get("captcha_api_key"))
            if captcha_key:
                cfg.automation.captcha_api_key = captcha_key

        ml_y = yaml_data.get("multilogin") if isinstance(yaml_data.get("multilogin"), dict) else {}
        if ml_y:
            ml_key = _clean_secret(ml_y.get("api_key"))
            if ml_key:
                cfg.automation.multilogin_api_key = ml_key

        crawl_y = yaml_data.get("crawl") if isinstance(yaml_data.get("crawl"), dict) else {}
        if crawl_y:
            if "enabled" in crawl_y:
                cfg.automation.crawl_enabled = _parse_bool(crawl_y["enabled"], False)
            if "max_depth" in crawl_y:
                cfg.automation.crawl_max_depth = int(crawl_y["max_depth"])
            if "max_pages" in crawl_y:
                cfg.automation.crawl_max_pages = int(crawl_y["max_pages"])
            if "delay_ms" in crawl_y:
                cfg.automation.crawl_delay_ms = int(crawl_y["delay_ms"])

        # Structured modern sections in YAML if present
        structured_overlay: dict[str, Any] = {}
        for section in ("browser", "ui", "rotation"):
            if isinstance(yaml_data.get(section), dict):
                structured_overlay[section] = yaml_data[section]
        if structured_overlay:
            cfg = merge_config_preserving_secrets(cfg, structured_overlay, keep_existing=True)

        # Overlay .env / process environment variables
        env = self._read_env_map()
        if env.get("AUTOMATION_UI_HOST"):
            cfg.ui.bind_host = validate_bind_host(env["AUTOMATION_UI_HOST"])
        if env.get("AUTOMATION_UI_PORT"):
            cfg.ui.port = int(env["AUTOMATION_UI_PORT"])
        if env.get("MAX_CONCURRENT_SESSIONS"):
            cfg.automation.max_concurrent_sessions = max(1, int(env["MAX_CONCURRENT_SESSIONS"]))
        if env.get("STEALTH_PROVIDER", "").lower() in {"patchright", "camoufox", "kameleo", "multilogin"}:
            cfg.browser.engine = env["STEALTH_PROVIDER"].lower()  # type: ignore[assignment]
        if "STEALTH_HEADLESS" in env:
            cfg.browser.headless = _parse_bool(env["STEALTH_HEADLESS"], cfg.browser.headless)

        if env.get("KAMELEO_API_URL"):
            cfg.automation.kameleo_api_url = env["KAMELEO_API_URL"]
        if _clean_secret(env.get("KAMELEO_API_TOKEN")):
            cfg.automation.kameleo_api_token = _clean_secret(env.get("KAMELEO_API_TOKEN"))
        if _clean_secret(env.get("MULTILOGIN_API_KEY")):
            cfg.automation.multilogin_api_key = _clean_secret(env.get("MULTILOGIN_API_KEY"))
        if _clean_secret(env.get("IPOASIS_API_KEY")):
            cfg.proxy.ipoasis_api_key = _clean_secret(env.get("IPOASIS_API_KEY"))
        if env.get("IPOASIS_COUNTRY"):
            cfg.proxy.ipoasis_country = env["IPOASIS_COUNTRY"]

        if env.get("TOR_CONTROL_HOST"):
            cfg.proxy.tor_control_host = env["TOR_CONTROL_HOST"]
        if env.get("TOR_CONTROL_PORT"):
            cfg.proxy.tor_control_port = int(env["TOR_CONTROL_PORT"])
        if env.get("TOR_SOCKS_START_PORT"):
            cfg.proxy.tor_socks_start_port = int(env["TOR_SOCKS_START_PORT"])
        if env.get("TOR_SOCKS_PORT_COUNT"):
            cfg.proxy.tor_socks_port_count = int(env["TOR_SOCKS_PORT_COUNT"])

        if env.get("PROXY_URL") and not env.get("PRIVADO_FLEET_DIR"):
            cfg.proxy.static_proxy_url = env["PROXY_URL"]

        # Refresh secret presence flags
        cfg.proxy.has_ipoasis_key = _clean_secret(cfg.proxy.ipoasis_api_key) is not None
        cfg.proxy.has_static_proxy_secret = _proxy_has_credentials(cfg.proxy.static_proxy_url)
        cfg.automation.has_captcha_key = _clean_secret(cfg.automation.captcha_api_key) is not None
        cfg.automation.has_multilogin_key = _clean_secret(cfg.automation.multilogin_api_key) is not None
        cfg.automation.has_kameleo_token = _clean_secret(cfg.automation.kameleo_api_token) is not None

        validate_bind_host(cfg.ui.bind_host)
        validate_bind_host(cfg.browser.cdp_bind_host)
        return cfg

    def reload(self) -> AppConfigModel:
        self._config = self._load_file_defaults()
        return self.get_masked_config()

    def get_unmasked_config(self) -> AppConfigModel:
        return self._config.model_copy(deep=True)

    def get_masked_config(self) -> AppConfigModel:
        return mask_config(self._config)

    async def load_from_db(self, db: "DatabaseManager") -> AppConfigModel:
        raw_json = await db.get_app_config(APP_CONFIG_DB_KEY)
        if raw_json:
            import json

            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                self._config = merge_config_preserving_secrets(self._config, parsed, keep_existing=True)
        return self.get_masked_config()

    async def update_config(
        self,
        incoming: Union[AppConfigModel, dict[str, Any]],
        db: Optional["DatabaseManager"] = None,
        keep_existing: bool = True,
    ) -> AppConfigModel:
        updated = merge_config_preserving_secrets(self._config, incoming, keep_existing=keep_existing)
        self._config = updated
        if db is not None:
            await db.set_app_config(APP_CONFIG_DB_KEY, updated.model_dump_json())
        return self.get_masked_config()

    def export_yaml(self, masked: bool = True) -> str:
        model = self.get_masked_config() if masked else self.get_unmasked_config()
        return yaml.safe_dump(model.model_dump(), sort_keys=False, allow_unicode=True)

    async def import_yaml(
        self,
        yaml_text: str,
        db: Optional["DatabaseManager"] = None,
        keep_existing: bool = True,
    ) -> AppConfigModel:
        parsed = yaml.safe_load(yaml_text)
        if not isinstance(parsed, dict):
            raise ValueError("YAML config must deserialize to a mapping/object.")
        return await self.update_config(parsed, db=db, keep_existing=keep_existing)


__all__ = [
    "ALLOWED_BIND_HOSTS",
    "APP_CONFIG_DB_KEY",
    "DEFAULT_PRIVADO_FLEET_DIR",
    "MASKED_SECRET",
    "AppSettings",
    "mask_config",
    "merge_config_preserving_secrets",
    "redact_proxy_url",
    "validate_bind_host",
]
