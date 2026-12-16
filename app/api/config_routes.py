"""FastAPI routes for application configuration, presets, YAML import/export, and reset."""

from __future__ import annotations

import json
import urllib.parse
from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ValidationError

from app.config import (
    APP_CONFIG_DB_KEY,
    MASKED_SECRET,
    AppSettings,
    mask_config,
    validate_bind_host,
)
from app.models import AppConfigModel

router = APIRouter(prefix="/api/config", tags=["config"])

_PRESET_PROXY_SECRET_KEYS: tuple[str, ...] = (
    "ipoasis_api_key",
    "has_ipoasis_key",
    "has_static_proxy_secret",
)
_PRESET_AUTOMATION_SECRET_KEYS: tuple[str, ...] = (
    "captcha_api_key",
    "has_captcha_key",
    "multilogin_api_key",
    "has_multilogin_key",
    "kameleo_api_token",
    "has_kameleo_token",
)


def _strip_preset_secrets(preset_data: dict[str, Any]) -> dict[str, Any]:
    """Remove secret fields and has_* flags from a preset dictionary."""
    cleaned = json.loads(json.dumps(preset_data))
    cleaned.pop("presets", None)

    proxy_sec = cleaned.get("proxy")
    if isinstance(proxy_sec, dict):
        for key in _PRESET_PROXY_SECRET_KEYS:
            proxy_sec.pop(key, None)
        raw_proxy = proxy_sec.get("static_proxy_url")
        if isinstance(raw_proxy, str):
            stripped_proxy = raw_proxy.strip()
            has_creds = False
            try:
                parsed = urllib.parse.urlparse(stripped_proxy)
                has_creds = bool(parsed.username or parsed.password)
            except Exception:
                has_creds = "@" in stripped_proxy
            if (
                stripped_proxy == MASKED_SECRET
                or "redacted:redacted@" in stripped_proxy
                or has_creds
            ):
                proxy_sec.pop("static_proxy_url", None)

    auto_sec = cleaned.get("automation")
    if isinstance(auto_sec, dict):
        for key in _PRESET_AUTOMATION_SECRET_KEYS:
            auto_sec.pop(key, None)

    return cleaned


class ConfigPresetRequest(BaseModel):
    action: Literal["save", "apply", "delete"] = "save"
    name: str
    config: Optional[dict[str, Any]] = None


def _get_app_settings(request: Request) -> AppSettings:
    settings = getattr(request.app.state, "app_settings", None) or getattr(
        request.app.state, "settings", None
    )
    if settings is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AppSettings is not initialized.",
        )
    return settings


def _sync_rotation_engine(request: Request, settings: AppSettings) -> None:
    engine = getattr(request.app.state, "rotation_engine", None)
    if engine is not None:
        engine.update_policy(settings.get_unmasked_config().rotation, apply_to_active=True)


@router.get("", response_model=AppConfigModel)
async def get_config(request: Request) -> AppConfigModel:
    settings = _get_app_settings(request)
    return settings.get_masked_config()


@router.put("", response_model=AppConfigModel)
async def update_config(
    request: Request,
    payload: dict[str, Any] = Body(...),
) -> AppConfigModel:
    settings = _get_app_settings(request)
    db = getattr(request.app.state, "db", None)
    try:
        masked = await settings.update_config(payload, db=db, keep_existing=True)
    except (ValueError, ValidationError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _sync_rotation_engine(request, settings)
    return masked


@router.get("/presets")
async def list_presets(request: Request) -> dict[str, dict[str, Any]]:
    settings = _get_app_settings(request)
    return settings.get_masked_config().presets


@router.post("/presets")
async def manage_presets(
    request: Request,
    payload: ConfigPresetRequest,
) -> dict[str, Any]:
    settings = _get_app_settings(request)
    db = getattr(request.app.state, "db", None)

    preset_name = payload.name.strip()
    if not preset_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Preset name cannot be empty.")

    if payload.action == "save":
        if payload.config is not None:
            raw_preset = dict(payload.config)
            raw_preset.pop("presets", None)
            try:
                candidate = mask_config(AppConfigModel.model_validate(raw_preset))
                validate_bind_host(candidate.ui.bind_host)
                validate_bind_host(candidate.browser.cdp_bind_host)
            except (ValueError, ValidationError) as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
            preset_data = _strip_preset_secrets(candidate.model_dump(exclude={"presets"}))
        else:
            current_masked = settings.get_masked_config()
            try:
                validate_bind_host(current_masked.ui.bind_host)
                validate_bind_host(current_masked.browser.cdp_bind_host)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
            preset_data = _strip_preset_secrets(current_masked.model_dump(exclude={"presets"}))

        settings._config.presets[preset_name] = preset_data
        if db is not None:
            await db.set_app_config(APP_CONFIG_DB_KEY, settings._config.model_dump_json())
        masked = settings.get_masked_config()
        return {
            "status": "saved",
            "name": preset_name,
            "presets": masked.presets,
            "config": masked.model_dump(),
        }

    if payload.action == "apply":
        preset_data = settings._config.presets.get(preset_name)
        if preset_data is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Preset not found: {preset_name}",
            )
        clean_preset = _strip_preset_secrets(preset_data)
        try:
            masked = await settings.update_config(clean_preset, db=db, keep_existing=True)
        except (ValueError, ValidationError, TypeError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        _sync_rotation_engine(request, settings)
        return {
            "status": "applied",
            "name": preset_name,
            "presets": masked.presets,
            "config": masked.model_dump(),
        }

    # action == "delete"
    if preset_name not in settings._config.presets:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Preset not found: {preset_name}",
        )
    del settings._config.presets[preset_name]
    if db is not None:
        await db.set_app_config(APP_CONFIG_DB_KEY, settings._config.model_dump_json())
    masked = settings.get_masked_config()
    return {
        "status": "deleted",
        "name": preset_name,
        "presets": masked.presets,
        "config": masked.model_dump(),
    }


@router.post("/reset", response_model=AppConfigModel)
async def reset_config(request: Request) -> AppConfigModel:
    settings = _get_app_settings(request)
    db = getattr(request.app.state, "db", None)
    masked = settings.reload()
    if db is not None:
        await db.set_app_config(APP_CONFIG_DB_KEY, settings.get_unmasked_config().model_dump_json())
    _sync_rotation_engine(request, settings)
    return masked


@router.get("/export-yaml", response_class=PlainTextResponse)
async def export_config_yaml(request: Request) -> PlainTextResponse:
    settings = _get_app_settings(request)
    yaml_text = settings.export_yaml(masked=True)
    return PlainTextResponse(
        content=yaml_text,
        media_type="application/x-yaml",
        headers={"Content-Disposition": 'attachment; filename="automation-suite-config.yaml"'},
    )


@router.post("/import-yaml", response_model=AppConfigModel)
async def import_config_yaml(request: Request) -> AppConfigModel:
    settings = _get_app_settings(request)
    db = getattr(request.app.state, "db", None)

    raw_bytes = await request.body()
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not raw_text:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty YAML config body.")

    content_type = (request.headers.get("content-type") or "").lower()
    yaml_text = raw_text
    if "application/json" in content_type or raw_text.startswith("{"):
        try:
            parsed_json = json.loads(raw_text)
            if isinstance(parsed_json, dict) and ("yaml" in parsed_json or "content" in parsed_json):
                yaml_text = str(parsed_json.get("yaml") or parsed_json.get("content") or "")
        except json.JSONDecodeError:
            pass

    try:
        masked = await settings.import_yaml(yaml_text, db=db, keep_existing=True)
    except (ValueError, ValidationError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid YAML: {exc}") from exc

    _sync_rotation_engine(request, settings)
    return masked


__all__ = ["ConfigPresetRequest", "router"]
