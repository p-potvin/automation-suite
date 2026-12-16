"""Local-only QA target configuration store (stored off-repo under AUTOMATION_DATA_DIR)."""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
from pathlib import Path
from typing import Iterable, Optional

from app.models import QaTargetsConfig
from app.storage import StoragePaths

log = logging.getLogger(__name__)


def normalize_http_url(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    if not value.startswith(("http://", "https://")):
        value = f"https://{value}"
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return value.rstrip("/")


class QaTargetsService:
    """Manages local-only QA target URLs, site codes, keywords, and selectors."""

    def __init__(self, storage: StoragePaths) -> None:
        self.storage = storage
        self.path: Path = storage.qa_targets_path

    def load(self) -> QaTargetsConfig:
        if not self.path.exists() or not self.path.is_file():
            return QaTargetsConfig()
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
            if not raw.strip():
                return QaTargetsConfig()
            data = json.loads(raw)
            return QaTargetsConfig.model_validate(data)
        except Exception as exc:
            log.warning("Failed to load QA targets from %s (%s); using defaults", self.path, exc)
            return QaTargetsConfig()

    def save(self, cfg: QaTargetsConfig) -> QaTargetsConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = cfg.model_dump(mode="json")
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, self.path)
        return cfg

    @staticmethod
    def resolve_urls(
        targets: QaTargetsConfig,
        raw_items: Optional[Iterable[str]] = None,
        *,
        fallback_to_own_domains: bool = True,
    ) -> list[str]:
        """Resolve site codes or URLs into normalized http(s) URLs."""
        items = [str(x).strip() for x in (raw_items or []) if str(x).strip()]
        code_map = {k.strip().lower(): v for k, v in targets.site_codes.items() if k.strip() and v.strip()}

        if not items:
            if code_map:
                items = list(code_map.values())
            elif fallback_to_own_domains and targets.own_domains:
                items = list(targets.own_domains)

        resolved: list[str] = []
        seen: set[str] = set()
        for item in items:
            mapped = code_map.get(item.lower(), item)
            normalized = normalize_http_url(mapped)
            if normalized and normalized not in seen:
                seen.add(normalized)
                resolved.append(normalized)
        return resolved


__all__ = ["QaTargetsService", "normalize_http_url"]
