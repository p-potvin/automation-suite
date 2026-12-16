/**
 * View 1: Launcher & Config (G+C)
 * Visually editable forms for browser, stealth, proxy/VPN, rotation, automation, and UI config,
 * plus Presets, YAML import/export, Reset, Save Config, and Launch Session Now CTA.
 */

import { api } from "../api.js";
import { applyTheme } from "../app.js";
import { closeModal, escapeHtml, showModal, state, toast } from "../state.js";

function splitCsvInts(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => parseInt(s.trim(), 10))
    .filter((n) => Number.isFinite(n) && n > 0);
}

function splitCsvStrings(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function optionalStr(val) {
  const s = String(val ?? "").trim();
  return s ? s : null;
}

function optionalInt(val) {
  const s = String(val ?? "").trim();
  if (!s) return null;
  const n = parseInt(s, 10);
  return Number.isFinite(n) ? n : null;
}

export async function mountConfigView(container, { navigateTo }) {
  let cfg = state.config;
  let profiles = state.profiles;
  let scripts = state.scripts;
  let catalog = state.vpnCatalog;

  try {
    const [freshCfg, freshProfiles, freshScripts, freshCatalog] = await Promise.all([
      api.getConfig(),
      api.listProfiles().catch(() => []),
      api.listScripts().catch(() => []),
      api.getVpnCatalog(false).catch(() => []),
    ]);
    cfg = freshCfg;
    state.config = freshCfg;
    state.presets = freshCfg.presets || {};
    profiles = freshProfiles;
    state.profiles = freshProfiles;
    scripts = freshScripts;
    state.scripts = freshScripts;
    catalog = freshCatalog;
    state.vpnCatalog = freshCatalog;
  } catch (err) {
    toast("Failed loading configuration", "error", err.message);
    cfg = cfg || {
      browser: {},
      stealth: {},
      proxy: {},
      rotation: {},
      automation: {},
      ui: {},
      presets: {},
    };
  }

  const b = cfg.browser || {};
  const st = cfg.stealth || {};
  const px = cfg.proxy || {};
  const rot = cfg.rotation || {};
  const auto = cfg.automation || {};
  const ui = cfg.ui || {};
  const presets = cfg.presets || {};

  const countryOptions = (catalog || [])
    .map((c) => `<option value="${escapeHtml(c.country)}">${escapeHtml(c.country)}</option>`)
    .join("");

  function renderPresetOptions() {
    const names = Object.keys(presets).sort();
    if (!names.length) return `<option value="">No presets saved</option>`;
    return [
      `<option value="">Select preset...</option>`,
      ...names.map((n) => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`),
    ].join("");
  }

  container.innerHTML = `
    <section class="as-view-header">
      <div class="as-view-title">
        <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-settings" /></svg>
        <div>
          <h1>Launcher & Configuration</h1>
          <div class="vwnr-small vwnr-muted">Configure Patchright / Camoufox engines, stealth options, PrivadoVPN routing, and rotation rules</div>
        </div>
      </div>
      <div class="as-actions">
        <button type="button" class="vwnr-btn sm" id="cfg-yaml-btn">
          <svg width="15" height="15"><use href="#vwnr-external" /></svg>
          <span>YAML Import / Export</span>
        </button>
        <button type="button" class="vwnr-btn sm" id="cfg-reset-btn">
          <svg width="15" height="15"><use href="#vwnr-refresh" /></svg>
          <span>Reset</span>
        </button>
        <button type="button" class="vwnr-btn" id="cfg-save-btn">
          <svg width="15" height="15"><use href="#vwnr-check" /></svg>
          <span>Save Config</span>
        </button>
        <button type="button" class="vwnr-btn primary" id="cfg-launch-btn">
          <svg width="15" height="15"><use href="#vwnr-play" /></svg>
          <span>Launch Session Now</span>
        </button>
      </div>
    </section>

    <section class="vwnr-panel as-stack">
      <div class="as-panel-head">
        <h2>Quick Launch & Presets</h2>
        <div class="as-row">
          <select class="vwnr-select" id="cfg-preset-select" aria-label="Configuration presets">
            ${renderPresetOptions()}
          </select>
          <button type="button" class="vwnr-btn sm" id="cfg-preset-apply">Apply</button>
          <button type="button" class="vwnr-btn sm" id="cfg-preset-save">Save As Preset</button>
          <button type="button" class="vwnr-btn sm danger" id="cfg-preset-del">Delete</button>
        </div>
      </div>

      <div class="as-form-grid">
        <label class="vwnr-field">
          <span>Target URL (optional)</span>
          <input type="url" class="vwnr-input" id="launch-target-url" placeholder="https://example.com" />
        </label>
        <label class="vwnr-field">
          <span>Browser Profile</span>
          <select class="vwnr-select" id="launch-profile-id">
            <option value="">Ephemeral (no profile)</option>
            ${profiles
              .map(
                (p) =>
                  `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)} (${escapeHtml(p.engine)})</option>`
              )
              .join("")}
          </select>
        </label>
        <label class="vwnr-field">
          <span>Attach Script Name (optional)</span>
          <select class="vwnr-select" id="launch-script-name">
            <option value="">None (interactive browser)</option>
            ${scripts
              .map((s) => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.name)}</option>`)
              .join("")}
          </select>
        </label>
        <label class="vwnr-field">
          <span>Launch Notes (optional)</span>
          <input type="text" class="vwnr-input" id="launch-notes" placeholder="Session purpose or tag" />
        </label>
      </div>
    </section>

    <form id="config-form" class="as-grid-2">
      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Browser Engine & Attach Mode</h3>
          <span class="vwnr-badge accent" id="cfg-engine-badge">${escapeHtml(b.engine || "patchright")}</span>
        </div>

        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>Engine</span>
            <select class="vwnr-select" name="browser.engine" id="cfg-browser-engine">
              <option value="patchright" ${b.engine === "patchright" ? "selected" : ""}>patchright (Chromium)</option>
              <option value="camoufox" ${b.engine === "camoufox" ? "selected" : ""}>camoufox (Firefox Stealth)</option>
              <option value="kameleo" ${b.engine === "kameleo" ? "selected" : ""}>kameleo</option>
              <option value="multilogin" ${b.engine === "multilogin" ? "selected" : ""}>multilogin</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>Channel (Patchright)</span>
            <select class="vwnr-select" name="browser.channel">
              <option value="chrome" ${b.channel === "chrome" ? "selected" : ""}>chrome</option>
              <option value="chromium" ${b.channel === "chromium" ? "selected" : ""}>chromium</option>
              <option value="msedge" ${b.channel === "msedge" ? "selected" : ""}>msedge</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>Launch Mode</span>
            <select class="vwnr-select" name="browser.launch_mode">
              <option value="direct" ${b.launch_mode === "direct" ? "selected" : ""}>direct</option>
              <option value="cdp" ${b.launch_mode === "cdp" ? "selected" : ""}>cdp (Chromium CDP)</option>
              <option value="ws" ${b.launch_mode === "ws" ? "selected" : ""}>ws (Playwright WS)</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>CDP / WS Bind Host</span>
            <select class="vwnr-select" name="browser.cdp_bind_host">
              <option value="127.0.0.1" ${b.cdp_bind_host === "127.0.0.1" ? "selected" : ""}>127.0.0.1 (Loopback)</option>
              <option value="100.71.101.21" ${b.cdp_bind_host === "100.71.101.21" ? "selected" : ""}>100.71.101.21 (Tailscale)</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>CDP / WS Port</span>
            <input type="number" class="vwnr-input vwnr-num" name="browser.cdp_port" min="1024" max="65535" value="${Number(b.cdp_port ?? 9222)}" />
          </label>
          <label class="vwnr-field">
            <span>Auto Screenshot Interval (sec)</span>
            <input type="number" step="0.5" min="0" max="3600" class="vwnr-input vwnr-num" name="browser.screenshot_interval_sec" value="${Number(b.screenshot_interval_sec ?? 0)}" />
          </label>
          <label class="vwnr-field">
            <span>Viewport Width</span>
            <input type="number" class="vwnr-input vwnr-num" name="browser.viewport_width" min="320" max="7680" value="${Number(b.viewport_width ?? 1280)}" />
          </label>
          <label class="vwnr-field">
            <span>Viewport Height</span>
            <input type="number" class="vwnr-input vwnr-num" name="browser.viewport_height" min="240" max="4320" value="${Number(b.viewport_height ?? 720)}" />
          </label>
          <label class="vwnr-field">
            <span>Locale</span>
            <input type="text" class="vwnr-input" name="browser.locale" value="${escapeHtml(b.locale || "en-US")}" />
          </label>
          <label class="vwnr-field">
            <span>Timezone (optional)</span>
            <input type="text" class="vwnr-input" name="browser.timezone" placeholder="America/Toronto" value="${escapeHtml(b.timezone || "")}" />
          </label>
          <label class="vwnr-field as-field-full">
            <span>User-Agent Override (optional)</span>
            <input type="text" class="vwnr-input vwnr-mono" name="browser.user_agent" placeholder="Leave blank for engine default" value="${escapeHtml(b.user_agent || "")}" />
          </label>
        </div>

        <div class="as-form-grid-tight">
          <div class="as-switch-row">
            <span>Headless Mode</span>
            <label class="vwnr-switch">
              <input type="checkbox" name="browser.headless" ${b.headless ? "checked" : ""} />
              <span></span>
            </label>
          </div>
          <div class="as-switch-row">
            <span>Virtual Display (Camoufox)</span>
            <label class="vwnr-switch">
              <input type="checkbox" name="browser.virtual_display" ${b.virtual_display ? "checked" : ""} />
              <span></span>
            </label>
          </div>
        </div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Stealth & Humanizer</h3>
          <span class="vwnr-badge ${st.enabled ? "success" : ""}">${st.enabled ? "stealth on" : "stealth off"}</span>
        </div>

        <div class="as-form-grid-tight">
          <div class="as-switch-row">
            <span>Stealth Evasions</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.enabled" ${st.enabled ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Humanizer Delays</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.humanizer_enabled" ${st.humanizer_enabled ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Natural Mouse Paths</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.mouse_paths_enabled" ${st.mouse_paths_enabled ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Disable WebRTC Leak</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.webrtc_disabled" ${st.webrtc_disabled ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Camoufox Humanize</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.camoufox_humanize" ${st.camoufox_humanize ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Camoufox GeoIP</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.camoufox_geoip" ${st.camoufox_geoip ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Ignore HTTPS Errors</span>
            <label class="vwnr-switch"><input type="checkbox" name="stealth.ignore_https_errors" ${st.ignore_https_errors ? "checked" : ""} /><span></span></label>
          </div>
        </div>

        <label class="vwnr-field">
          <span>Custom Init Script (JS injected before page scripts)</span>
          <textarea name="stealth.init_script" rows="6" placeholder="// Optional custom JS init script">${escapeHtml(st.init_script || "")}</textarea>
        </label>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Proxy & PrivadoVPN Routing</h3>
          <span class="vwnr-badge info">${escapeHtml(px.mode || "privado_fleet")}</span>
        </div>

        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>Proxy Mode</span>
            <select class="vwnr-select" name="proxy.mode">
              <option value="privado_fleet" ${px.mode === "privado_fleet" ? "selected" : ""}>privado_fleet (Local Docker Fleet)</option>
              <option value="tor" ${px.mode === "tor" ? "selected" : ""}>tor (SOCKS5 Pool)</option>
              <option value="static_proxy" ${px.mode === "static_proxy" ? "selected" : ""}>static_proxy</option>
              <option value="ipoasis" ${px.mode === "ipoasis" ? "selected" : ""}>ipoasis</option>
              <option value="direct" ${px.mode === "direct" ? "selected" : ""}>direct (No VPN/Proxy)</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>Preferred Worker Index (0..10)</span>
            <input type="number" class="vwnr-input vwnr-num" name="proxy.worker_index" min="0" max="50" placeholder="Auto" value="${px.worker_index ?? ""}" />
          </label>
          <label class="vwnr-field">
            <span>Preferred Country</span>
            <input type="text" class="vwnr-input" list="cfg-country-list" name="proxy.country" placeholder="Any country" value="${escapeHtml(px.country || "")}" />
            <datalist id="cfg-country-list">${countryOptions}</datalist>
          </label>
          <label class="vwnr-field">
            <span>Preferred City</span>
            <input type="text" class="vwnr-input" name="proxy.city" placeholder="Any city" value="${escapeHtml(px.city || "")}" />
          </label>
          <label class="vwnr-field as-field-full">
            <span>Static Proxy URL ${px.has_static_proxy_secret ? "(secret stored)" : ""}</span>
            <input type="text" class="vwnr-input vwnr-mono" name="proxy.static_proxy_url" placeholder="http://user:pass@host:port or socks5://..." value="${escapeHtml(px.static_proxy_url || "")}" />
          </label>
          <label class="vwnr-field">
            <span>IPOasis Country</span>
            <input type="text" class="vwnr-input" name="proxy.ipoasis_country" value="${escapeHtml(px.ipoasis_country || "US")}" />
          </label>
          <label class="vwnr-field">
            <span>IPOasis API Key ${px.has_ipoasis_key ? "(stored)" : ""}</span>
            <input type="password" class="vwnr-input vwnr-mono" name="proxy.ipoasis_api_key" autocomplete="off" value="${escapeHtml(px.ipoasis_api_key || "")}" />
          </label>
          <label class="vwnr-field">
            <span>Tor Control Host</span>
            <input type="text" class="vwnr-input vwnr-mono" name="proxy.tor_control_host" value="${escapeHtml(px.tor_control_host || "127.0.0.1")}" />
          </label>
          <label class="vwnr-field">
            <span>Tor Control Port</span>
            <input type="number" class="vwnr-input vwnr-num" name="proxy.tor_control_port" value="${Number(px.tor_control_port ?? 9051)}" />
          </label>
          <label class="vwnr-field">
            <span>Tor SOCKS Start Port</span>
            <input type="number" class="vwnr-input vwnr-num" name="proxy.tor_socks_start_port" value="${Number(px.tor_socks_start_port ?? 20000)}" />
          </label>
          <label class="vwnr-field">
            <span>Tor SOCKS Port Count</span>
            <input type="number" class="vwnr-input vwnr-num" name="proxy.tor_socks_port_count" value="${Number(px.tor_socks_port_count ?? 50)}" />
          </label>
        </div>

        <div class="as-switch-row">
          <span>Allow Direct Fallback when PrivadoVPN Fleet is unavailable (fail-closed when OFF)</span>
          <label class="vwnr-switch"><input type="checkbox" name="proxy.allow_direct_fallback" ${px.allow_direct_fallback ? "checked" : ""} /><span></span></label>
        </div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Exit Rotation Policy (6 Criteria)</h3>
          <span class="vwnr-badge ${rot.enabled ? "success" : ""}">${rot.enabled ? "policy active" : "disabled"}</span>
        </div>

        <div class="as-form-grid-tight">
          <div class="as-switch-row">
            <span>Enable Auto-Rotation</span>
            <label class="vwnr-switch"><input type="checkbox" name="rotation.enabled" ${rot.enabled ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Per-Session Selection</span>
            <label class="vwnr-switch"><input type="checkbox" name="rotation.per_session" ${rot.per_session ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>On-Error Failover</span>
            <label class="vwnr-switch"><input type="checkbox" name="rotation.on_error_failover" ${rot.on_error_failover ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Close Active Tunnels</span>
            <label class="vwnr-switch"><input type="checkbox" name="rotation.close_active_tunnels" ${rot.close_active_tunnels ? "checked" : ""} /><span></span></label>
          </div>
          <div class="as-switch-row">
            <span>Recycle Browser Context</span>
            <label class="vwnr-switch"><input type="checkbox" name="rotation.recycle_context" ${rot.recycle_context ? "checked" : ""} /><span></span></label>
          </div>
        </div>

        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>Strategy</span>
            <select class="vwnr-select" name="rotation.strategy">
              <option value="round_robin" ${rot.strategy === "round_robin" ? "selected" : ""}>round_robin</option>
              <option value="random" ${rot.strategy === "random" ? "selected" : ""}>random</option>
              <option value="country_pool" ${rot.strategy === "country_pool" ? "selected" : ""}>country_pool</option>
              <option value="vpn10_rotate" ${rot.strategy === "vpn10_rotate" ? "selected" : ""}>vpn10_rotate</option>
              <option value="least_errors" ${rot.strategy === "least_errors" ? "selected" : ""}>least_errors</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>Timed Interval (sec, 0=off)</span>
            <input type="number" class="vwnr-input vwnr-num" name="rotation.timed_interval_sec" min="0" max="86400" value="${Number(rot.timed_interval_sec ?? 0)}" />
          </label>
          <label class="vwnr-field">
            <span>Request Count Threshold (0=off)</span>
            <input type="number" class="vwnr-input vwnr-num" name="rotation.request_count_threshold" min="0" max="1000000" value="${Number(rot.request_count_threshold ?? 0)}" />
          </label>
          <label class="vwnr-field">
            <span>Bandwidth Threshold (MB, 0=off)</span>
            <input type="number" step="0.1" class="vwnr-input vwnr-num" name="rotation.bandwidth_threshold_mb" min="0" value="${Number(rot.bandwidth_threshold_mb ?? 0)}" />
          </label>
          <label class="vwnr-field">
            <span>Error Streak Threshold</span>
            <input type="number" class="vwnr-input vwnr-num" name="rotation.error_streak_threshold" min="1" max="100" value="${Number(rot.error_streak_threshold ?? 2)}" />
          </label>
          <label class="vwnr-field">
            <span>Trigger Status Codes (CSV)</span>
            <input type="text" class="vwnr-input vwnr-mono" name="rotation.error_status_codes" value="${escapeHtml((rot.error_status_codes || [403, 429]).join(", "))}" />
          </label>
          <label class="vwnr-field">
            <span>Allowed Countries (CSV)</span>
            <input type="text" class="vwnr-input" name="rotation.allowed_countries" placeholder="France, Germany, Netherlands" value="${escapeHtml((rot.allowed_countries || []).join(", "))}" />
          </label>
          <label class="vwnr-field">
            <span>Preferred City</span>
            <input type="text" class="vwnr-input" name="rotation.preferred_city" placeholder="Optional city" value="${escapeHtml(rot.preferred_city || "")}" />
          </label>
        </div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Automation & Provider Keys</h3>
          <span class="vwnr-small vwnr-muted">Secrets stay masked unless updated</span>
        </div>

        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>Max Concurrent Sessions</span>
            <input type="number" class="vwnr-input vwnr-num" name="automation.max_concurrent_sessions" min="1" max="32" value="${Number(auto.max_concurrent_sessions ?? 1)}" />
          </label>
          <label class="vwnr-field">
            <span>Max Retries</span>
            <input type="number" class="vwnr-input vwnr-num" name="automation.max_retries" min="0" max="20" value="${Number(auto.max_retries ?? 3)}" />
          </label>
          <label class="vwnr-field">
            <span>Base Delay (sec)</span>
            <input type="number" step="0.1" class="vwnr-input vwnr-num" name="automation.base_delay" min="0" value="${Number(auto.base_delay ?? 2.0)}" />
          </label>
          <label class="vwnr-field">
            <span>Max Delay (sec)</span>
            <input type="number" step="0.1" class="vwnr-input vwnr-num" name="automation.max_delay" min="0" value="${Number(auto.max_delay ?? 5.0)}" />
          </label>
          <label class="vwnr-field">
            <span>Crawl Max Depth</span>
            <input type="number" class="vwnr-input vwnr-num" name="automation.crawl_max_depth" min="1" max="10" value="${Number(auto.crawl_max_depth ?? 2)}" />
          </label>
          <label class="vwnr-field">
            <span>Crawl Max Pages</span>
            <input type="number" class="vwnr-input vwnr-num" name="automation.crawl_max_pages" min="1" max="500" value="${Number(auto.crawl_max_pages ?? 20)}" />
          </label>
          <label class="vwnr-field">
            <span>Crawl Delay (ms)</span>
            <input type="number" class="vwnr-input vwnr-num" name="automation.crawl_delay_ms" min="0" value="${Number(auto.crawl_delay_ms ?? 750)}" />
          </label>
          <label class="vwnr-field">
            <span>Kameleo API URL</span>
            <input type="url" class="vwnr-input vwnr-mono" name="automation.kameleo_api_url" value="${escapeHtml(auto.kameleo_api_url || "http://localhost:5050")}" />
          </label>
          <label class="vwnr-field">
            <span>CAPTCHA API Key ${auto.has_captcha_key ? "(stored)" : ""}</span>
            <input type="password" class="vwnr-input vwnr-mono" name="automation.captcha_api_key" autocomplete="off" value="${escapeHtml(auto.captcha_api_key || "")}" />
          </label>
          <label class="vwnr-field">
            <span>Multilogin API Key ${auto.has_multilogin_key ? "(stored)" : ""}</span>
            <input type="password" class="vwnr-input vwnr-mono" name="automation.multilogin_api_key" autocomplete="off" value="${escapeHtml(auto.multilogin_api_key || "")}" />
          </label>
          <label class="vwnr-field">
            <span>Kameleo API Token ${auto.has_kameleo_token ? "(stored)" : ""}</span>
            <input type="password" class="vwnr-input vwnr-mono" name="automation.kameleo_api_token" autocomplete="off" value="${escapeHtml(auto.kameleo_api_token || "")}" />
          </label>
        </div>

        <div class="as-switch-row">
          <span>Enable Breadth-First Crawl Mode</span>
          <label class="vwnr-switch"><input type="checkbox" name="automation.crawl_enabled" ${auto.crawl_enabled ? "checked" : ""} /><span></span></label>
        </div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>UI Server & Retention</h3>
          <span class="vwnr-badge">Tailnet-Gated</span>
        </div>

        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>UI Bind Host</span>
            <select class="vwnr-select" name="ui.bind_host">
              <option value="127.0.0.1" ${ui.bind_host === "127.0.0.1" ? "selected" : ""}>127.0.0.1 (Loopback)</option>
              <option value="100.71.101.21" ${ui.bind_host === "100.71.101.21" ? "selected" : ""}>100.71.101.21 (Tailscale)</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>UI Port</span>
            <input type="number" class="vwnr-input vwnr-num" name="ui.port" min="1024" max="65535" value="${Number(ui.port ?? 8780)}" />
          </label>
          <label class="vwnr-field">
            <span>Default Theme</span>
            <select class="vwnr-select" name="ui.theme">
              <option value="light" ${ui.theme !== "dark" ? "selected" : ""}>light (VaultNoir Light)</option>
              <option value="dark" ${ui.theme === "dark" ? "selected" : ""}>dark (VaultNoir Dark)</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>Default Accent</span>
            <select class="vwnr-select" name="ui.accent">
              <option value="red" ${ui.accent === "red" ? "selected" : ""}>red</option>
              <option value="sky" ${ui.accent === "sky" ? "selected" : ""}>sky</option>
              <option value="violet" ${ui.accent === "violet" ? "selected" : ""}>violet</option>
              <option value="pink" ${ui.accent === "pink" ? "selected" : ""}>pink</option>
              <option value="amber" ${ui.accent === "amber" ? "selected" : ""}>amber</option>
            </select>
          </label>
          <label class="vwnr-field">
            <span>Telemetry Retention (days)</span>
            <input type="number" class="vwnr-input vwnr-num" name="ui.retention_days" min="1" max="365" value="${Number(ui.retention_days ?? 14)}" />
          </label>
        </div>
      </section>
    </form>
  `;

  const form = container.querySelector("#config-form");

  function collectFormPayload() {
    const val = (name) => form.elements.namedItem(name)?.value ?? "";
    const chk = (name) => Boolean(form.elements.namedItem(name)?.checked);
    const num = (name, fallback = 0) => {
      const n = Number(val(name));
      return Number.isFinite(n) ? n : fallback;
    };

    return {
      browser: {
        engine: val("browser.engine"),
        headless: chk("browser.headless"),
        virtual_display: chk("browser.virtual_display"),
        launch_mode: val("browser.launch_mode"),
        cdp_port: Math.round(num("browser.cdp_port", 9222)),
        cdp_bind_host: val("browser.cdp_bind_host"),
        channel: val("browser.channel"),
        viewport_width: Math.round(num("browser.viewport_width", 1280)),
        viewport_height: Math.round(num("browser.viewport_height", 720)),
        locale: val("browser.locale").trim() || "en-US",
        timezone: optionalStr(val("browser.timezone")),
        user_agent: optionalStr(val("browser.user_agent")),
        screenshot_interval_sec: num("browser.screenshot_interval_sec", 0),
      },
      stealth: {
        enabled: chk("stealth.enabled"),
        humanizer_enabled: chk("stealth.humanizer_enabled"),
        mouse_paths_enabled: chk("stealth.mouse_paths_enabled"),
        webrtc_disabled: chk("stealth.webrtc_disabled"),
        camoufox_humanize: chk("stealth.camoufox_humanize"),
        camoufox_geoip: chk("stealth.camoufox_geoip"),
        ignore_https_errors: chk("stealth.ignore_https_errors"),
        init_script: optionalStr(val("stealth.init_script")),
      },
      proxy: {
        mode: val("proxy.mode"),
        worker_index: optionalInt(val("proxy.worker_index")),
        country: optionalStr(val("proxy.country")),
        city: optionalStr(val("proxy.city")),
        allow_direct_fallback: chk("proxy.allow_direct_fallback"),
        static_proxy_url: optionalStr(val("proxy.static_proxy_url")),
        ipoasis_country: val("proxy.ipoasis_country").trim() || "US",
        ipoasis_api_key: optionalStr(val("proxy.ipoasis_api_key")),
        tor_control_host: val("proxy.tor_control_host").trim() || "127.0.0.1",
        tor_control_port: Math.round(num("proxy.tor_control_port", 9051)),
        tor_socks_start_port: Math.round(num("proxy.tor_socks_start_port", 20000)),
        tor_socks_port_count: Math.round(num("proxy.tor_socks_port_count", 50)),
      },
      rotation: {
        enabled: chk("rotation.enabled"),
        per_session: chk("rotation.per_session"),
        timed_interval_sec: Math.round(num("rotation.timed_interval_sec", 0)),
        request_count_threshold: Math.round(num("rotation.request_count_threshold", 0)),
        bandwidth_threshold_mb: num("rotation.bandwidth_threshold_mb", 0),
        on_error_failover: chk("rotation.on_error_failover"),
        error_status_codes: splitCsvInts(val("rotation.error_status_codes")),
        error_streak_threshold: Math.round(num("rotation.error_streak_threshold", 2)),
        strategy: val("rotation.strategy"),
        close_active_tunnels: chk("rotation.close_active_tunnels"),
        recycle_context: chk("rotation.recycle_context"),
        allowed_countries: splitCsvStrings(val("rotation.allowed_countries")),
        preferred_city: optionalStr(val("rotation.preferred_city")),
      },
      automation: {
        max_concurrent_sessions: Math.round(num("automation.max_concurrent_sessions", 1)),
        max_retries: Math.round(num("automation.max_retries", 3)),
        base_delay: num("automation.base_delay", 2.0),
        max_delay: num("automation.max_delay", 5.0),
        crawl_enabled: chk("automation.crawl_enabled"),
        crawl_max_depth: Math.round(num("automation.crawl_max_depth", 2)),
        crawl_max_pages: Math.round(num("automation.crawl_max_pages", 20)),
        crawl_delay_ms: Math.round(num("automation.crawl_delay_ms", 750)),
        captcha_api_key: optionalStr(val("automation.captcha_api_key")),
        multilogin_api_key: optionalStr(val("automation.multilogin_api_key")),
        kameleo_api_url: val("automation.kameleo_api_url").trim() || "http://localhost:5050",
        kameleo_api_token: optionalStr(val("automation.kameleo_api_token")),
      },
      ui: {
        bind_host: val("ui.bind_host"),
        port: Math.round(num("ui.port", 8780)),
        theme: val("ui.theme"),
        accent: val("ui.accent"),
        retention_days: Math.round(num("ui.retention_days", 14)),
      },
    };
  }

  function sanitizePresetConfig(raw) {
    const clone = structuredClone(raw);
    const stripSection = (sec, secretKeys) => {
      if (!sec || typeof sec !== "object") return;
      for (const k of Object.keys(sec)) {
        if (k.startsWith("has_")) {
          delete sec[k];
        }
      }
      for (const k of secretKeys) {
        const v = sec[k];
        if (
          v === null ||
          v === undefined ||
          String(v).trim() === "" ||
          String(v).trim() === "****" ||
          String(v).includes("redacted:redacted@")
        ) {
          delete sec[k];
        }
      }
    };
    stripSection(clone.proxy, ["static_proxy_url", "ipoasis_api_key"]);
    stripSection(clone.automation, ["captcha_api_key", "multilogin_api_key", "kameleo_api_token"]);
    return clone;
  }

  async function saveConfig() {
    const payload = collectFormPayload();
    const saved = await api.updateConfig(payload);
    state.config = saved;
    state.presets = saved.presets || {};
    applyTheme(saved.ui?.theme || "light", saved.ui?.accent || "red");
    return saved;
  }

  container.querySelector("#cfg-browser-engine")?.addEventListener("change", (ev) => {
    const badge = container.querySelector("#cfg-engine-badge");
    if (badge) badge.textContent = ev.target.value;
  });

  container.querySelector("#cfg-save-btn")?.addEventListener("click", async () => {
    try {
      await saveConfig();
      toast("Configuration saved", "success");
    } catch (err) {
      toast("Failed saving configuration", "error", err.message);
    }
  });

  container.querySelector("#cfg-reset-btn")?.addEventListener("click", async () => {
    try {
      const resetCfg = await api.resetConfig();
      state.config = resetCfg;
      toast("Configuration reset to defaults", "info");
      await mountConfigView(container, { navigateTo });
    } catch (err) {
      toast("Failed resetting configuration", "error", err.message);
    }
  });

  container.querySelector("#cfg-launch-btn")?.addEventListener("click", async () => {
    const btn = container.querySelector("#cfg-launch-btn");
    btn.disabled = true;
    try {
      await saveConfig();
      const targetUrl = optionalStr(container.querySelector("#launch-target-url")?.value);
      const profileId = optionalStr(container.querySelector("#launch-profile-id")?.value);
      const scriptName = optionalStr(container.querySelector("#launch-script-name")?.value);
      const notes = optionalStr(container.querySelector("#launch-notes")?.value);

      const session = await api.launchSession({
        target_url: targetUrl,
        profile_id: profileId,
        script_name: scriptName,
        notes,
      });
      state.selectedSessionId = session.id;
      toast(`Session launched (${session.engine})`, "success", session.id);
      await navigateTo("sessions");
    } catch (err) {
      toast("Session launch failed", "error", err.message);
    } finally {
      btn.disabled = false;
    }
  });

  container.querySelector("#cfg-preset-save")?.addEventListener("click", () => {
    showModal({
      title: "Save Configuration Preset",
      bodyHtml: `
        <div class="as-stack">
          <label class="vwnr-field">
            <span>Preset Name</span>
            <input type="text" class="vwnr-input" id="modal-preset-name" placeholder="e.g. camoufox-france-headless" />
          </label>
          <div class="as-row" style="justify-content:flex-end;">
            <button type="button" class="vwnr-btn" id="modal-preset-cancel">Cancel</button>
            <button type="button" class="vwnr-btn primary" id="modal-preset-confirm">Save Preset</button>
          </div>
        </div>
      `,
      onMount: (modal) => {
        modal.querySelector("#modal-preset-cancel")?.addEventListener("click", closeModal);
        modal.querySelector("#modal-preset-confirm")?.addEventListener("click", async () => {
          const name = modal.querySelector("#modal-preset-name")?.value.trim();
          if (!name) {
            toast("Preset name is required", "error");
            return;
          }
          try {
            const res = await api.managePreset({
              action: "save",
              name,
              config: sanitizePresetConfig(collectFormPayload()),
            });
            state.config = res.config;
            state.presets = res.presets || {};
            closeModal();
            toast(`Preset '${name}' saved`, "success");
            await mountConfigView(container, { navigateTo });
          } catch (err) {
            toast("Failed saving preset", "error", err.message);
          }
        });
      },
    });
  });

  container.querySelector("#cfg-preset-apply")?.addEventListener("click", async () => {
    const name = container.querySelector("#cfg-preset-select")?.value;
    if (!name) {
      toast("Select a preset first", "info");
      return;
    }
    try {
      const res = await api.managePreset({ action: "apply", name });
      state.config = res.config;
      state.presets = res.presets || {};
      applyTheme(res.config?.ui?.theme || "light", res.config?.ui?.accent || "red");
      toast(`Applied preset '${name}'`, "success");
      await mountConfigView(container, { navigateTo });
    } catch (err) {
      toast("Failed applying preset", "error", err.message);
    }
  });

  container.querySelector("#cfg-preset-del")?.addEventListener("click", async () => {
    const name = container.querySelector("#cfg-preset-select")?.value;
    if (!name) {
      toast("Select a preset first", "info");
      return;
    }
    try {
      const res = await api.managePreset({ action: "delete", name });
      state.config = res.config;
      state.presets = res.presets || {};
      toast(`Deleted preset '${name}'`, "info");
      await mountConfigView(container, { navigateTo });
    } catch (err) {
      toast("Failed deleting preset", "error", err.message);
    }
  });

  container.querySelector("#cfg-yaml-btn")?.addEventListener("click", async () => {
    let yamlText = "";
    try {
      yamlText = await api.exportConfigYaml();
    } catch (err) {
      toast("Failed exporting YAML", "error", err.message);
      return;
    }

    showModal({
      title: "YAML Configuration Import / Export",
      wide: true,
      bodyHtml: `
        <div class="as-stack">
          <div class="vwnr-small vwnr-muted">Secrets remain masked in exported YAML. Paste edited YAML below and click Import YAML to apply.</div>
          <textarea class="as-code-editor" id="modal-yaml-text">${escapeHtml(yamlText)}</textarea>
          <div class="as-row-between">
            <a class="vwnr-btn sm" href="/api/config/export-yaml" download="automation-suite-config.yaml">Download .yaml</a>
            <div class="as-row">
              <button type="button" class="vwnr-btn" id="modal-yaml-close">Close</button>
              <button type="button" class="vwnr-btn primary" id="modal-yaml-import">Import YAML</button>
            </div>
          </div>
        </div>
      `,
      onMount: (modal) => {
        modal.querySelector("#modal-yaml-close")?.addEventListener("click", closeModal);
        modal.querySelector("#modal-yaml-import")?.addEventListener("click", async () => {
          const text = modal.querySelector("#modal-yaml-text")?.value || "";
          try {
            const imported = await api.importConfigYaml(text);
            state.config = imported;
            closeModal();
            toast("YAML configuration imported", "success");
            await mountConfigView(container, { navigateTo });
          } catch (err) {
            toast("YAML import failed", "error", err.message);
          }
        });
      },
    });
  });

  return null;
}
