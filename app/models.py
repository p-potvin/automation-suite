"""Shared Pydantic v2 schemas, enums, callbacks, and service data models."""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

ALLOWED_BIND_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "100.71.101.21"})


def validate_bind_host_value(host: str) -> str:
    """Ensure listening sockets bind strictly to loopback or the Tailscale interface."""
    if not isinstance(host, str):
        raise ValueError("Bind host must be a string.")
    cleaned = host.strip()
    if not cleaned or cleaned not in ALLOWED_BIND_HOSTS:
        raise ValueError(
            f"Forbidden bind host {host!r}; allowed hosts are {sorted(ALLOWED_BIND_HOSTS)}."
        )
    return cleaned

BrowserEngine = Literal["patchright", "camoufox", "kameleo", "multilogin"]
LaunchMode = Literal["direct", "cdp", "ws"]
BrowserChannel = Literal["chrome", "chromium", "msedge"]
ProxyMode = Literal["privado_fleet", "tor", "static_proxy", "ipoasis", "direct"]
RotationCriterion = Literal[
    "per_session",
    "timed_interval",
    "request_count",
    "bandwidth_threshold",
    "manual",
    "on_error_failover",
]
RotationStrategy = Literal[
    "round_robin",
    "random",
    "country_pool",
    "vpn10_rotate",
    "least_errors",
]
SessionStatus = Literal[
    "starting",
    "running",
    "stopping",
    "stopped",
    "error",
    "interrupted",
]
VpnFleetState = Literal[
    "running",
    "partial",
    "fleet_stopped",
    "engine_stopped",
    "unknown",
]
WsTopic = Literal[
    "session",
    "capture.console",
    "capture.network",
    "capture.screenshot",
    "capture.download",
    "vpn",
    "metrics",
    "codegen",
    "qa_run",
]


QaRunKind = Literal[
    "full_qa_crawl",
    "shortlink_funnel",
    "own_domain_stealth",
    "visibility_report",
    "firefox_profile_crawl",
]
QaRunStatus = Literal[
    "queued",
    "running",
    "stopping",
    "completed",
    "failed",
    "cancelled",
    "challenge_detected",
]


class VpnUnavailableError(RuntimeError):
    """Raised when fail-closed VPN routing is requested and no healthy exit exists."""


class WsEnvelope(BaseModel):
    topic: WsTopic
    type: str
    ts: int = Field(default_factory=lambda: int(time.time()))
    session_id: Optional[str] = None
    data: dict[str, Any] = Field(default_factory=dict)


class BrowserConfig(BaseModel):
    engine: BrowserEngine = "patchright"
    headless: bool = False
    virtual_display: bool = False
    launch_mode: LaunchMode = "direct"
    cdp_port: int = Field(default=9222, ge=1024, le=65535)
    cdp_bind_host: str = "127.0.0.1"
    channel: BrowserChannel = "chrome"
    viewport_width: int = Field(default=1280, ge=320, le=7680)
    viewport_height: int = Field(default=720, ge=240, le=4320)
    locale: str = "en-US"
    timezone: Optional[str] = None
    user_agent: Optional[str] = None
    screenshot_interval_sec: float = Field(default=0.0, ge=0.0, le=3600.0)

    @field_validator("cdp_bind_host")
    @classmethod
    def _validate_cdp_bind_host(cls, value: str) -> str:
        return validate_bind_host_value(value)


class StealthConfig(BaseModel):
    enabled: bool = True
    humanizer_enabled: bool = True
    mouse_paths_enabled: bool = True
    init_script: Optional[str] = None
    webrtc_disabled: bool = True
    camoufox_humanize: bool = True
    camoufox_geoip: bool = True
    ignore_https_errors: bool = False


class ProxyVpnConfig(BaseModel):
    mode: ProxyMode = "privado_fleet"
    worker_index: Optional[int] = Field(default=None, ge=0, le=50)
    country: Optional[str] = None
    city: Optional[str] = None
    allow_direct_fallback: bool = False
    static_proxy_url: Optional[str] = None
    has_static_proxy_secret: bool = False
    ipoasis_country: str = "US"
    ipoasis_api_key: Optional[str] = None
    has_ipoasis_key: bool = False
    tor_control_host: str = "127.0.0.1"
    tor_control_port: int = Field(default=9051, ge=1, le=65535)
    tor_socks_start_port: int = Field(default=20000, ge=1024, le=65535)
    tor_socks_port_count: int = Field(default=50, ge=1, le=500)


class RotationPolicyConfig(BaseModel):
    enabled: bool = True
    per_session: bool = True
    timed_interval_sec: int = Field(default=0, ge=0, le=86400)
    request_count_threshold: int = Field(default=0, ge=0, le=1000000)
    bandwidth_threshold_mb: float = Field(default=0.0, ge=0.0, le=1000000.0)
    on_error_failover: bool = True
    error_status_codes: list[int] = Field(default_factory=lambda: [403, 429])
    error_streak_threshold: int = Field(default=2, ge=1, le=100)
    strategy: RotationStrategy = "round_robin"
    close_active_tunnels: bool = False
    recycle_context: bool = False
    allowed_countries: list[str] = Field(default_factory=list)
    preferred_city: Optional[str] = None


class UiConfig(BaseModel):
    bind_host: str = "127.0.0.1"
    port: int = Field(default=8780, ge=1024, le=65535)
    theme: Literal["light", "dark"] = "light"
    accent: Literal["red", "sky", "violet", "pink", "amber"] = "red"
    retention_days: int = Field(default=14, ge=1, le=365)

    @field_validator("bind_host")
    @classmethod
    def _validate_bind_host(cls, value: str) -> str:
        return validate_bind_host_value(value)


class AutomationConfig(BaseModel):
    max_concurrent_sessions: int = Field(default=1, ge=1, le=32)
    max_retries: int = Field(default=3, ge=0, le=20)
    base_delay: float = Field(default=2.0, ge=0.0)
    max_delay: float = Field(default=5.0, ge=0.0)
    crawl_enabled: bool = False
    crawl_max_depth: int = Field(default=2, ge=1, le=10)
    crawl_max_pages: int = Field(default=20, ge=1, le=500)
    crawl_delay_ms: int = Field(default=750, ge=0)
    captcha_api_key: Optional[str] = None
    has_captcha_key: bool = False
    multilogin_api_key: Optional[str] = None
    has_multilogin_key: bool = False
    kameleo_api_url: str = "http://localhost:5050"
    kameleo_api_token: Optional[str] = None
    has_kameleo_token: bool = False


class AppConfigModel(BaseModel):
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    stealth: StealthConfig = Field(default_factory=StealthConfig)
    proxy: ProxyVpnConfig = Field(default_factory=ProxyVpnConfig)
    rotation: RotationPolicyConfig = Field(default_factory=RotationPolicyConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    automation: AutomationConfig = Field(default_factory=AutomationConfig)
    presets: dict[str, dict[str, Any]] = Field(default_factory=dict)


class SessionLaunchRequest(BaseModel):
    target_url: Optional[str] = None
    profile_id: Optional[str] = None
    script_name: Optional[str] = None
    config_override: Optional[AppConfigModel] = None
    browser: Optional[BrowserConfig] = None
    stealth: Optional[StealthConfig] = None
    proxy: Optional[ProxyVpnConfig] = None
    rotation: Optional[RotationPolicyConfig] = None
    notes: Optional[str] = None


class SessionSummary(BaseModel):
    id: str
    status: SessionStatus
    engine: BrowserEngine
    headless: bool
    launch_mode: LaunchMode
    cdp_endpoint: Optional[str] = None
    ws_endpoint: Optional[str] = None
    endpoint_label: Optional[str] = None
    profile_id: Optional[str] = None
    script_name: Optional[str] = None
    target_url: Optional[str] = None
    vpn_worker_index: Optional[int] = None
    egress_ip: Optional[str] = None
    egress_country: Optional[str] = None
    egress_city: Optional[str] = None
    proxy_redacted: Optional[str] = None
    started_at: int
    ended_at: Optional[int] = None
    bytes_tx: int = 0
    bytes_rx: int = 0
    requests_count: int = 0
    errors_count: int = 0
    blocks_count: int = 0
    rotations_count: int = 0
    screenshots_count: int = 0
    downloads_count: int = 0
    error_message: Optional[str] = None


class ConsoleEntry(BaseModel):
    id: Optional[str] = None
    session_id: str
    ts: int
    level: str
    text: str
    url: Optional[str] = None
    line_number: Optional[int] = None
    column_number: Optional[int] = None


class NetworkEvent(BaseModel):
    id: Optional[str] = None
    session_id: str
    ts: int
    event_type: Literal["request", "response", "requestfailed", "requestfinished"]
    method: str = "GET"
    url: str
    resource_type: Optional[str] = None
    status: Optional[int] = None
    latency_ms: Optional[float] = None
    bytes_tx: int = 0
    bytes_rx: int = 0
    failure_text: Optional[str] = None


class BrowserEvent(BaseModel):
    id: Optional[str] = None
    session_id: str
    ts: int
    event_type: str
    page_url: Optional[str] = None
    title: Optional[str] = None
    details: dict[str, Any] = Field(default_factory=dict)


class ScreenshotRecord(BaseModel):
    id: str
    session_id: str
    ts: int
    filename: str
    url_path: str
    page_url: Optional[str] = None
    full_page: bool = False
    reason: str = "manual"
    size_bytes: int = 0


class DownloadRecord(BaseModel):
    id: str
    session_id: str
    ts: int
    suggested_filename: str
    saved_filename: str
    url: Optional[str] = None
    url_path: Optional[str] = None
    size_bytes: int = 0
    sha256: Optional[str] = None
    status: Literal["in_progress", "completed", "failed"] = "completed"
    error: Optional[str] = None


class UpstreamTarget(BaseModel):
    kind: Literal["http", "socks5", "direct"]
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    worker_index: Optional[int] = None
    label: str = ""
    close_active_tunnels: bool = False


class ProxyCounters(BaseModel):
    bytes_tx: int = 0
    bytes_rx: int = 0
    connect_count: int = 0
    connect_errors: int = 0


class VpnWorkerStatus(BaseModel):
    worker_index: int
    vpn_container: str
    proxy_container: str
    bind_host: str = "100.71.101.21"
    proxy_port: int
    container_state: str = "unknown"
    healthy: bool = False
    configured_country: Optional[str] = None
    configured_city: Optional[str] = None
    egress_ip: Optional[str] = None
    egress_country: Optional[str] = None
    egress_city: Optional[str] = None
    latency_ms: Optional[float] = None
    last_checked_at: Optional[int] = None
    last_error: Optional[str] = None
    is_rotator: bool = False


class VpnJobAccepted(BaseModel):
    job_id: str
    status: str = "accepted"
    started_at: int
    action: Optional[str] = None


class VpnJobStatus(BaseModel):
    job_id: str
    action: str
    status: Literal["queued", "running", "completed", "failed"]
    started_at: int
    finished_at: Optional[int] = None
    progress: Optional[str] = None
    error: Optional[str] = None


class VpnFleetStatus(BaseModel):
    state: VpnFleetState
    docker_available: bool = False
    fleet_dir: str
    healthy_count: int = 0
    total_count: int = 0
    workers: list[VpnWorkerStatus] = Field(default_factory=list)
    rotator_state: dict[str, Any] = Field(default_factory=dict)
    active_job: Optional[VpnJobStatus] = None
    message: Optional[str] = None


class VpnCountryCatalogEntry(BaseModel):
    country: str
    cities: list[str] = Field(default_factory=list)
    server_count: int = 0


class VpnRotateRequest(BaseModel):
    worker_index: Optional[int] = Field(default=10, ge=0, le=50)
    country: Optional[str] = None
    city: Optional[str] = None
    mode: Optional[str] = None
    strategy: Optional[str] = None
    session_id: Optional[str] = None


class RotationEventRecord(BaseModel):
    id: str
    ts: int
    session_id: Optional[str] = None
    trigger: str
    from_worker: Optional[int] = None
    to_worker: Optional[int] = None
    from_ip: Optional[str] = None
    to_ip: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    success: bool = True
    error: Optional[str] = None


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    engine: Literal["patchright", "camoufox"] = "patchright"
    user_agent: Optional[str] = None
    locale: str = "en-US"
    timezone: Optional[str] = None
    notes: Optional[str] = None


class ProfileUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    user_agent: Optional[str] = None
    locale: Optional[str] = None
    timezone: Optional[str] = None
    notes: Optional[str] = None


class ProfileRecord(BaseModel):
    id: str
    name: str
    engine: Literal["patchright", "camoufox"]
    dir_path: str
    user_agent: Optional[str] = None
    locale: str = "en-US"
    timezone: Optional[str] = None
    notes: Optional[str] = None
    cookie_count: int = 0
    shared_pool_ids: list[str] = Field(default_factory=list)
    is_active: bool = False
    created_at: int
    updated_at: int


class CookieItem(BaseModel):
    id: Optional[str] = None
    profile_id: Optional[str] = None
    pool_id: Optional[str] = None
    name: str
    value: str
    has_value: bool = True
    masked: bool = False
    domain: str
    path: str = "/"
    expires: Optional[float] = None
    http_only: bool = False
    secure: bool = False
    same_site: Optional[Literal["Strict", "Lax", "None"]] = "Lax"
    updated_at: Optional[int] = None


class CookiePoolCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = None


class CookiePoolRecord(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    cookie_count: int = 0
    profile_ids: list[str] = Field(default_factory=list)
    created_at: int


class ScriptRecord(BaseModel):
    name: str
    path: str
    size_bytes: int
    updated_at: int
    is_builtin: bool = False
    mode: Literal["async", "sync", "unknown"] = "unknown"
    content: Optional[str] = None


class ScriptSaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    content: str


class ScriptRunRequest(BaseModel):
    script_name: str
    profile_id: Optional[str] = None
    target_url: Optional[str] = None
    config_override: Optional[AppConfigModel] = None


class CodegenStartRequest(BaseModel):
    target_url: str = "https://example.com"
    engine: Literal["patchright", "camoufox", "firefox"] = "patchright"
    output_name: Optional[str] = None
    profile_id: Optional[str] = None
    pool_id: Optional[str] = None
    use_vpn: bool = True
    worker_index: Optional[int] = None
    country: Optional[str] = None
    city: Optional[str] = None
    import_cookies_on_exit: bool = True


class CodegenStatus(BaseModel):
    running: bool = False
    job_id: Optional[str] = None
    engine: Optional[str] = None
    output_name: Optional[str] = None
    output_path: Optional[str] = None
    target_url: Optional[str] = None
    started_at: Optional[int] = None
    finished_at: Optional[int] = None
    exit_code: Optional[int] = None
    proxy_redacted: Optional[str] = None
    imported_cookies_count: int = 0
    error: Optional[str] = None


class MetricSample(BaseModel):
    ts: int
    session_id: Optional[str] = None
    bytes_per_sec_tx: float = 0.0
    bytes_per_sec_rx: float = 0.0
    bytes_tx_total: int = 0
    bytes_rx_total: int = 0
    bytes_tx_delta: int = 0
    bytes_rx_delta: int = 0
    requests_delta: int = 0
    errors_delta: int = 0
    blocks_delta: int = 0
    avg_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    active_sessions: int = 0
    healthy_exits: int = 0


class MetricsSummary(BaseModel):
    window: str = "15m"
    bytes_per_sec_tx: float = 0.0
    bytes_per_sec_rx: float = 0.0
    bytes_tx_total: int = 0
    bytes_rx_total: int = 0
    requests_total: int = 0
    errors_total: int = 0
    blocks_total: int = 0
    error_rate: float = 0.0
    avg_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    active_sessions: int = 0
    healthy_exits: int = 0
    rotations_total: int = 0
    samples: list[MetricSample] = Field(default_factory=list)


class SessionTelemetrySnapshot(BaseModel):
    session_id: str
    ts: int = Field(default_factory=lambda: int(time.time()))
    bytes_tx: int = 0
    bytes_rx: int = 0
    requests_count: int = 0
    errors_count: int = 0
    blocks_count: int = 0
    latencies_ms: list[float] = Field(default_factory=list)


class RunningBrowserHandle(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    session_id: str
    engine: BrowserEngine
    launch_mode: LaunchMode
    headless: bool
    context: Any = None
    browser: Any = None
    page: Any = None
    playwright: Any = None
    cdp_endpoint: Optional[str] = None
    ws_endpoint: Optional[str] = None
    endpoint_label: Optional[str] = None
    server_process: Any = None
    close_fn: Optional[Callable[[], Awaitable[None]]] = None


EventCallback = Callable[[WsEnvelope], Awaitable[None]]
MetricsHook = Callable[[SessionTelemetrySnapshot], None]
ActiveProfileChecker = Callable[[str], bool]

class QaTargetsConfig(BaseModel):
    """Local-only target URLs, site codes, keywords, and selectors for QA runs."""

    site_codes: dict[str, str] = Field(default_factory=dict)
    own_domains: list[str] = Field(default_factory=list)
    target_hostnames: list[str] = Field(default_factory=list)
    default_keywords: list[str] = Field(default_factory=list)
    shortlink_selector: str = "a[data-short-link]"
    shortlink_link_name: str = ""
    shortlink_expected_domains: list[str] = Field(default_factory=list)
    cookie_overlay_selector: str = "#ch2-dialog"
    cookie_overlay_accept_selector: str = "button.ch2-allow-all-btn"
    ad_click_selectors: list[str] = Field(
        default_factory=lambda: [
            'a[rel*="sponsored" i][href]',
            'a[href*="/go/" i]',
            'a[href*="/click/" i]',
            '[data-ad] a[href]',
            '[id^="ad-"] a[href]',
            '[class~="ad"] a[href]',
            'ins a[href]',
        ]
    )
    native_ad_selectors: list[str] = Field(
        default_factory=lambda: [
            ".aff-banner-sticky a[href]",
            ".aff-banner-content a[href]",
            ".aff-popover-content a[href]",
            ".aff-interstitial-body a[href]",
            '[id^="aff-"] a[href]',
        ]
    )
    internal_link_selectors: list[str] = Field(
        default_factory=lambda: [
            ".st-header__nav a",
            ".st-suggestions__list a",
            ".st-pill a",
            'a[href*="/videos/"]',
            'a[href*="/category/"]',
            'a[href*="/featured"]',
            'a[href*="/trending"]',
            'a[href*="/hot"]',
            'a[href*="/new"]',
        ]
    )
    video_action_selectors: dict[str, str] = Field(
        default_factory=lambda: {
            "like": "#like-btn",
            "dislike": "#dislike-btn",
            "favorite": "#details-fav-btn",
            "featured": ".st-header__nav a",
        }
    )
    account_selectors: dict[str, str] = Field(
        default_factory=lambda: {
            "account_link": ".st-header__account",
            "register_tab": "#st-tab-register",
            "register_form": "#st-register-form",
        }
    )
    firefox_profile_source_dir: Optional[str] = None


class QaRunRequest(BaseModel):
    kind: QaRunKind
    label: Optional[str] = None
    engine: Optional[BrowserEngine] = None
    headless: Optional[bool] = None
    proxy_mode: Optional[ProxyMode] = None
    profile_id: Optional[str] = None
    worker_index: Optional[int] = Field(default=None, ge=0, le=50)
    country: Optional[str] = None
    loop_enabled: bool = False
    loop_interval_sec: int = Field(default=900, ge=5, le=86400)
    loop_max_cycles: int = Field(default=0, ge=0, le=10000)
    rotate_vpn_each_cycle: bool = False
    params: dict[str, Any] = Field(default_factory=dict)


class QaRunSummary(BaseModel):
    id: str
    kind: QaRunKind
    label: str
    status: QaRunStatus
    engine: BrowserEngine
    headless: bool
    proxy_mode: ProxyMode
    loop_enabled: bool = False
    loop_interval_sec: int = 0
    cycle_count: int = 0
    started_at: int
    ended_at: Optional[int] = None
    params: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)
    artifact_dir: str
    session_ids: list[str] = Field(default_factory=list)
    error_message: Optional[str] = None


class QaRunPresetInfo(BaseModel):
    kind: QaRunKind
    title: str
    description: str
    default_engine: BrowserEngine
    default_headless: bool
    supports_loop: bool = True
    default_params: dict[str, Any] = Field(default_factory=dict)
    param_schema: list[dict[str, Any]] = Field(default_factory=list)


class QaRunLogEntry(BaseModel):
    ts: int
    level: str = "INFO"
    message: str
    cycle: int = 1
    session_id: Optional[str] = None
    data: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "ALLOWED_BIND_HOSTS",
    "ActiveProfileChecker",
    "AppConfigModel",
    "AutomationConfig",
    "BrowserChannel",
    "BrowserConfig",
    "BrowserEngine",
    "BrowserEvent",
    "CodegenStartRequest",
    "CodegenStatus",
    "ConsoleEntry",
    "CookieItem",
    "CookiePoolCreate",
    "CookiePoolRecord",
    "DownloadRecord",
    "EventCallback",
    "LaunchMode",
    "MetricSample",
    "MetricsHook",
    "MetricsSummary",
    "NetworkEvent",
    "ProfileCreate",
    "ProfileRecord",
    "ProfileUpdate",
    "ProxyCounters",
    "ProxyMode",
    "ProxyVpnConfig",
    "QaRunKind",
    "QaRunLogEntry",
    "QaRunPresetInfo",
    "QaRunRequest",
    "QaRunStatus",
    "QaRunSummary",
    "QaTargetsConfig",
    "RotationCriterion",
    "RotationEventRecord",
    "RotationPolicyConfig",
    "RotationStrategy",
    "RunningBrowserHandle",
    "ScreenshotRecord",
    "ScriptRecord",
    "ScriptRunRequest",
    "ScriptSaveRequest",
    "SessionLaunchRequest",
    "SessionStatus",
    "SessionSummary",
    "SessionTelemetrySnapshot",
    "StealthConfig",
    "UiConfig",
    "UpstreamTarget",
    "VpnCountryCatalogEntry",
    "VpnFleetState",
    "VpnFleetStatus",
    "VpnJobAccepted",
    "VpnJobStatus",
    "VpnRotateRequest",
    "VpnUnavailableError",
    "VpnWorkerStatus",
    "WsEnvelope",
    "WsTopic",
    "validate_bind_host_value",
]
