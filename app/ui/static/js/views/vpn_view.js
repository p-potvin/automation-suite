/**
 * View 3: PrivadoVPN Fleet & Exit Rotation (G+V)
 * Docker engine/fleet status, async Start/Stop/Repair/Probe jobs, workers 0..10 table,
 * searchable 49-country+city catalog, vpn10 rotator config & Rotate Now, policy editor, rotation log.
 */

import { api } from "../api.js";
import { escapeHtml, formatTimestamp, state, subscribe, toast } from "../state.js";

function fleetBadgeClass(fleetState) {
  if (fleetState === "running") return "success";
  if (fleetState === "partial") return "warning";
  if (fleetState === "engine_stopped" || fleetState === "fleet_stopped") return "danger";
  return "";
}

export async function mountVpnView(container) {
  let vpnStatus = state.vpnStatus;
  let catalog = state.vpnCatalog || [];
  let rotations = state.vpnRotations || [];
  let cfg = state.config;
  let activeJob = null;
  let jobPollTimer = null;

  let catalogSearch = "";
  let selectedRotatorCountry = "";
  let selectedRotatorCity = "";

  async function refreshAll(probe = false) {
    try {
      const [statusRes, catalogRes, rotRes, cfgRes] = await Promise.all([
        api.getVpnStatus(probe),
        catalog.length ? Promise.resolve(catalog) : api.getVpnCatalog(false),
        api.getVpnRotations(100),
        api.getConfig(),
      ]);
      vpnStatus = statusRes;
      state.vpnStatus = statusRes;
      catalog = catalogRes;
      state.vpnCatalog = catalogRes;
      rotations = rotRes;
      state.vpnRotations = rotRes;
      cfg = cfgRes;
      state.config = cfgRes;
      activeJob = statusRes?.active_job || activeJob;
      if (activeJob && (activeJob.status === "queued" || activeJob.status === "running")) {
        startJobPolling(activeJob.job_id);
      }
    } catch (err) {
      toast("Failed loading VPN fleet status", "error", err.message);
    }
  }

  function startJobPolling(jobId) {
    if (jobPollTimer) clearInterval(jobPollTimer);
    jobPollTimer = setInterval(async () => {
      try {
        const job = await api.getVpnJobStatus(jobId);
        activeJob = job;
        renderJobBanner();
        if (job.status === "completed" || job.status === "failed") {
          clearInterval(jobPollTimer);
          jobPollTimer = null;
          toast(
            job.status === "completed" ? `VPN job completed: ${job.action}` : `VPN job failed: ${job.action}`,
            job.status === "completed" ? "success" : "error",
            job.error || job.progress || ""
          );
          await refreshAll(false);
          render();
        }
      } catch {
        clearInterval(jobPollTimer);
        jobPollTimer = null;
      }
    }, 1500);
  }

  function renderJobBanner() {
    const el = container.querySelector("#vpn-job-banner");
    if (!el) return;
    if (!activeJob) {
      el.innerHTML = "";
      return;
    }
    const running = activeJob.status === "queued" || activeJob.status === "running";
    const cls = activeJob.status === "failed" ? "" : "info";
    el.innerHTML = `
      <div class="vwnr-alert ${cls}">
        ${running ? `<span class="vwnr-spinner"></span>` : `<svg width="18" height="18"><use href="#vwnr-info" /></svg>`}
        <div class="vwnr-alert-body">
          <div><b>Job ${escapeHtml(activeJob.action)}</b> — <span class="vwnr-mono">${escapeHtml(activeJob.status)}</span></div>
          <div class="vwnr-alert-detail">${escapeHtml(activeJob.progress || activeJob.error || "")}</div>
        </div>
      </div>
    `;
  }

  function renderCatalogGrid() {
    const q = catalogSearch.trim().toLowerCase();
    const filtered = catalog.filter((entry) => {
      if (!q) return true;
      if (entry.country.toLowerCase().includes(q)) return true;
      return (entry.cities || []).some((city) => city.toLowerCase().includes(q));
    });

    if (!filtered.length) {
      return `<div class="vwnr-empty"><p>No matching PrivadoVPN countries or cities.</p></div>`;
    }

    return `
      <div class="as-catalog-grid">
        ${filtered
          .map((entry) => {
            const cities = entry.cities || [];
            const isSelected = selectedRotatorCountry === entry.country;
            return `
              <div class="as-catalog-card">
                <div class="as-row-between">
                  <strong>${escapeHtml(entry.country)}</strong>
                  <span class="vwnr-badge">${entry.server_count || cities.length}</span>
                </div>
                <div class="vwnr-small vwnr-muted">${escapeHtml(cities.slice(0, 4).join(", ") || "Country default")}${cities.length > 4 ? ` +${cities.length - 4}` : ""}</div>
                <div class="as-row" style="margin-top:4px;">
                  <button type="button" class="vwnr-btn sm ${isSelected ? "on" : ""}" data-pick-country="${escapeHtml(entry.country)}">Select Country</button>
                  ${
                    cities.length
                      ? `<select class="vwnr-select" style="height:28px;font-size:12px;flex:1;" data-pick-city-for="${escapeHtml(entry.country)}">
                          <option value="">City...</option>
                          ${cities.map((c) => `<option value="${escapeHtml(c)}" ${isSelected && selectedRotatorCity === c ? "selected" : ""}>${escapeHtml(c)}</option>`).join("")}
                        </select>`
                      : ""
                  }
                </div>
              </div>
            `;
          })
          .join("")}
      </div>
    `;
  }

  function render() {
    const status = vpnStatus || {
      state: "unknown",
      docker_available: false,
      fleet_dir: "",
      healthy_count: 0,
      total_count: 0,
      workers: [],
      rotator_state: {},
    };
    const workers = status.workers || [];
    const rotCfg = status.rotator_state?.config || {};
    const rotCountriesStr = Array.isArray(rotCfg.countries)
      ? rotCfg.countries.join(", ")
      : String(rotCfg.countries || "");
    const policy = cfg?.rotation || {};

    container.innerHTML = `
      <section class="as-view-header">
        <div class="as-view-title">
          <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-globe" /></svg>
          <div>
            <h1>PrivadoVPN Docker Fleet</h1>
            <div class="vwnr-small vwnr-muted">
              Fleet dir: <span class="vwnr-mono">${escapeHtml(status.fleet_dir || "—")}</span>
              · Docker: <span class="vwnr-badge ${status.docker_available ? "success" : "danger"}">${status.docker_available ? "online" : "stopped"}</span>
              · State: <span class="vwnr-badge ${fleetBadgeClass(status.state)}">${escapeHtml(status.state)} (${status.healthy_count}/${status.total_count})</span>
            </div>
          </div>
        </div>
        <div class="as-actions">
          <button type="button" class="vwnr-btn primary sm" id="vpn-start-btn">Start Fleet</button>
          <button type="button" class="vwnr-btn sm" id="vpn-repair-btn">Repair Sidecars</button>
          <button type="button" class="vwnr-btn sm" id="vpn-probe-all-btn">Probe All</button>
          <button type="button" class="vwnr-btn sm danger" id="vpn-stop-btn">Stop Fleet</button>
        </div>
      </section>

      <div id="vpn-job-banner"></div>
      ${
        status.message
          ? `<div class="vwnr-alert warning"><svg width="18" height="18"><use href="#vwnr-alert" /></svg><div class="vwnr-alert-body">${escapeHtml(status.message)}</div></div>`
          : ""
      }

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h2>Workers (0..${Math.max(0, workers.length - 1)})</h2>
          <button type="button" class="vwnr-btn sm" id="vpn-refresh-btn">
            <svg width="14" height="14"><use href="#vwnr-refresh" /></svg>
            <span>Refresh Status</span>
          </button>
        </div>

        <div class="as-table-wrap">
          <table class="vwnr-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Containers</th>
                <th>Proxy Bind</th>
                <th>Configured Exit</th>
                <th>Health</th>
                <th>Probed Egress</th>
                <th class="vwnr-num">Latency</th>
                <th>Checked</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              ${workers
                .map((w) => {
                  const cfgExit = [w.configured_country, w.configured_city].filter(Boolean).join(" / ") || "Rotator Pool";
                  const egress = w.egress_ip
                    ? `${w.egress_ip}${w.egress_country ? ` (${w.egress_country}${w.egress_city ? `, ${w.egress_city}` : ""})` : ""}`
                    : "—";
                  const isPreferred = cfg?.proxy?.worker_index === w.worker_index && cfg?.proxy?.mode === "privado_fleet";
                  return `
                    <tr aria-selected="${isPreferred ? "true" : "false"}">
                      <td class="vwnr-mono">#${w.worker_index} ${w.is_rotator ? `<span class="vwnr-badge accent">vpn10</span>` : ""}</td>
                      <td class="vwnr-mono">${escapeHtml(w.vpn_container)} / ${escapeHtml(w.proxy_container)}</td>
                      <td class="vwnr-mono">${escapeHtml(w.bind_host)}:${w.proxy_port}</td>
                      <td>${escapeHtml(cfgExit)}</td>
                      <td>
                        <span class="vwnr-badge ${w.healthy ? "success" : "danger"}">${w.healthy ? "healthy" : escapeHtml(w.container_state)}</span>
                      </td>
                      <td class="vwnr-mono" title="${escapeHtml(w.last_error || egress)}">${escapeHtml(egress)}</td>
                      <td class="vwnr-num">${w.latency_ms != null ? `${w.latency_ms} ms` : "—"}</td>
                      <td class="vwnr-mono">${escapeHtml(formatTimestamp(w.last_checked_at))}</td>
                      <td>
                        <div class="as-row">
                          <button type="button" class="vwnr-btn sm" data-probe-worker="${w.worker_index}">Probe</button>
                          <button type="button" class="vwnr-btn sm ${isPreferred ? "on" : ""}" data-use-worker="${w.worker_index}" data-worker-country="${escapeHtml(w.configured_country || "")}">Use Next</button>
                        </div>
                      </td>
                    </tr>
                  `;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      </section>

      <div class="as-grid-2">
        <section class="vwnr-panel as-stack">
          <div class="as-panel-head">
            <h3>vpn10 Rotator Control & Config</h3>
            <span class="vwnr-badge info">Current: ${escapeHtml(status.rotator_state?.country || "ALL")}${status.rotator_state?.city ? ` / ${escapeHtml(status.rotator_state.city)}` : ""}</span>
          </div>

          <div class="as-form-grid">
            <label class="vwnr-field">
              <span>Rotate Country (override)</span>
              <input type="text" class="vwnr-input" id="rot-country" placeholder="Auto from rotator pool" value="${escapeHtml(selectedRotatorCountry)}" />
            </label>
            <label class="vwnr-field">
              <span>Rotate City (override)</span>
              <input type="text" class="vwnr-input" id="rot-city" placeholder="Optional city" value="${escapeHtml(selectedRotatorCity)}" />
            </label>
          </div>
          <div class="as-row">
            <button type="button" class="vwnr-btn primary" id="vpn-rotate-now-btn">
              <svg width="15" height="15"><use href="#vwnr-refresh" /></svg>
              <span>Rotate vpn10 Now</span>
            </button>
            <span class="vwnr-small vwnr-muted">Last egress IP: <span class="vwnr-mono">${escapeHtml(status.rotator_state?.egressIp || "—")}</span></span>
          </div>

          <hr style="border:0;border-top:1px solid var(--vwnr-line);width:100%;" />

          <div class="as-form-grid">
            <label class="vwnr-field">
              <span>Bind IP</span>
              <select class="vwnr-select" id="rotcfg-bind-ip">
                <option value="100.71.101.21" ${rotCfg.bind_ip === "100.71.101.21" ? "selected" : ""}>100.71.101.21 (Tailscale)</option>
                <option value="127.0.0.1" ${rotCfg.bind_ip === "127.0.0.1" ? "selected" : ""}>127.0.0.1 (Loopback)</option>
              </select>
            </label>
            <label class="vwnr-field">
              <span>Rotator Mode</span>
              <select class="vwnr-select" id="rotcfg-mode">
                <option value="all" ${rotCfg.mode !== "list" ? "selected" : ""}>all (49 countries)</option>
                <option value="list" ${rotCfg.mode === "list" ? "selected" : ""}>list (custom pool)</option>
              </select>
            </label>
            <label class="vwnr-field">
              <span>Rotator Strategy</span>
              <select class="vwnr-select" id="rotcfg-strategy">
                <option value="sequential" ${rotCfg.strategy === "sequential" ? "selected" : ""}>sequential</option>
                <option value="random" ${rotCfg.strategy === "random" ? "selected" : ""}>random</option>
                <option value="gluetun" ${rotCfg.strategy === "gluetun" ? "selected" : ""}>gluetun</option>
              </select>
            </label>
            <label class="vwnr-field">
              <span>Fleet Count</span>
              <input type="number" class="vwnr-input vwnr-num" id="rotcfg-fleet-count" min="1" max="64" value="${Number(rotCfg.fleet_count ?? 11)}" />
            </label>
            <label class="vwnr-field as-field-full">
              <span>Rotator Countries Pool (CSV)</span>
              <input type="text" class="vwnr-input" id="rotcfg-countries" value="${escapeHtml(rotCountriesStr)}" placeholder="France, Germany, Netherlands" />
            </label>
          </div>
          <div>
            <button type="button" class="vwnr-btn sm" id="vpn-save-rotcfg-btn">Save Rotator Config</button>
          </div>
        </section>

        <section class="vwnr-panel as-stack">
          <div class="as-panel-head">
            <h3>Auto-Rotation Policy</h3>
            <span class="vwnr-badge ${policy.enabled ? "success" : ""}">${policy.enabled ? "active" : "disabled"}</span>
          </div>

          <div class="as-form-grid-tight">
            <div class="as-switch-row">
              <span>Enabled</span>
              <label class="vwnr-switch"><input type="checkbox" id="pol-enabled" ${policy.enabled ? "checked" : ""} /><span></span></label>
            </div>
            <div class="as-switch-row">
              <span>Per Session</span>
              <label class="vwnr-switch"><input type="checkbox" id="pol-per-session" ${policy.per_session ? "checked" : ""} /><span></span></label>
            </div>
            <div class="as-switch-row">
              <span>On-Error Failover</span>
              <label class="vwnr-switch"><input type="checkbox" id="pol-failover" ${policy.on_error_failover ? "checked" : ""} /><span></span></label>
            </div>
            <div class="as-switch-row">
              <span>Close Active Tunnels</span>
              <label class="vwnr-switch"><input type="checkbox" id="pol-close-tunnels" ${policy.close_active_tunnels ? "checked" : ""} /><span></span></label>
            </div>
          </div>

          <div class="as-form-grid">
            <label class="vwnr-field">
              <span>Strategy</span>
              <select class="vwnr-select" id="pol-strategy">
                <option value="round_robin" ${policy.strategy === "round_robin" ? "selected" : ""}>round_robin</option>
                <option value="random" ${policy.strategy === "random" ? "selected" : ""}>random</option>
                <option value="country_pool" ${policy.strategy === "country_pool" ? "selected" : ""}>country_pool</option>
                <option value="vpn10_rotate" ${policy.strategy === "vpn10_rotate" ? "selected" : ""}>vpn10_rotate</option>
                <option value="least_errors" ${policy.strategy === "least_errors" ? "selected" : ""}>least_errors</option>
              </select>
            </label>
            <label class="vwnr-field">
              <span>Timed Interval (s)</span>
              <input type="number" class="vwnr-input vwnr-num" id="pol-timed" min="0" value="${Number(policy.timed_interval_sec ?? 0)}" />
            </label>
            <label class="vwnr-field">
              <span>Request Threshold</span>
              <input type="number" class="vwnr-input vwnr-num" id="pol-requests" min="0" value="${Number(policy.request_count_threshold ?? 0)}" />
            </label>
            <label class="vwnr-field">
              <span>Bandwidth Threshold (MB)</span>
              <input type="number" step="0.1" class="vwnr-input vwnr-num" id="pol-bandwidth" min="0" value="${Number(policy.bandwidth_threshold_mb ?? 0)}" />
            </label>
            <label class="vwnr-field">
              <span>Error Streak</span>
              <input type="number" class="vwnr-input vwnr-num" id="pol-streak" min="1" value="${Number(policy.error_streak_threshold ?? 2)}" />
            </label>
            <label class="vwnr-field">
              <span>Allowed Countries (CSV)</span>
              <input type="text" class="vwnr-input" id="pol-countries" value="${escapeHtml((policy.allowed_countries || []).join(", "))}" />
            </label>
          </div>
          <div>
            <button type="button" class="vwnr-btn sm primary" id="vpn-save-policy-btn">Update Rotation Policy</button>
          </div>
        </section>
      </div>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>PrivadoVPN Exit Catalog (${catalog.length} Countries)</h3>
          <div class="as-row">
            <input type="search" class="vwnr-input" id="vpn-catalog-search" placeholder="Search country or city..." value="${escapeHtml(catalogSearch)}" />
            <button type="button" class="vwnr-btn sm" id="vpn-catalog-refresh">Refresh from Container</button>
          </div>
        </div>
        <div id="vpn-catalog-wrap">${renderCatalogGrid()}</div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Rotation History (${rotations.length})</h3>
        </div>
        ${
          rotations.length
            ? `<div class="as-table-wrap as-scroll-box">
                <table class="vwnr-table">
                  <thead>
                    <tr>
                      <th>Time</th>
                      <th>Trigger</th>
                      <th>Session</th>
                      <th>Worker</th>
                      <th>IP Transition</th>
                      <th>Country / City</th>
                      <th>Outcome</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${rotations
                      .map(
                        (r) => `
                          <tr>
                            <td class="vwnr-mono">${escapeHtml(formatTimestamp(r.ts))}</td>
                            <td><span class="vwnr-badge">${escapeHtml(r.trigger)}</span></td>
                            <td class="vwnr-mono">${escapeHtml(r.session_id || "—")}</td>
                            <td class="vwnr-mono">${r.from_worker ?? "—"} → ${r.to_worker ?? "—"}</td>
                            <td class="vwnr-mono">${escapeHtml(r.from_ip || "—")} → ${escapeHtml(r.to_ip || "—")}</td>
                            <td>${escapeHtml([r.country, r.city].filter(Boolean).join(" / ") || "—")}</td>
                            <td><span class="vwnr-badge ${r.success ? "success" : "danger"}">${r.success ? "ok" : escapeHtml(r.error || "failed")}</span></td>
                          </tr>
                        `
                      )
                      .join("")}
                  </tbody>
                </table>
              </div>`
            : `<div class="vwnr-empty"><p>No exit rotations recorded yet.</p></div>`
        }
      </section>
    `;

    renderJobBanner();
    bindEvents();
  }

  function bindCatalogEvents() {
    container.querySelectorAll("[data-pick-country]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedRotatorCountry = btn.getAttribute("data-pick-country");
        selectedRotatorCity = "";
        const cInput = container.querySelector("#rot-country");
        const cityInput = container.querySelector("#rot-city");
        if (cInput) cInput.value = selectedRotatorCountry;
        if (cityInput) cityInput.value = "";
        toast(`Selected ${selectedRotatorCountry} for vpn10`, "info");
      });
    });

    container.querySelectorAll("[data-pick-city-for]").forEach((sel) => {
      sel.addEventListener("change", () => {
        const country = sel.getAttribute("data-pick-city-for");
        const city = sel.value;
        selectedRotatorCountry = country;
        selectedRotatorCity = city;
        const cInput = container.querySelector("#rot-country");
        const cityInput = container.querySelector("#rot-city");
        if (cInput) cInput.value = country;
        if (cityInput) cityInput.value = city;
      });
    });
  }

  function bindEvents() {
    container.querySelector("#vpn-refresh-btn")?.addEventListener("click", async () => {
      await refreshAll(false);
      render();
    });

    container.querySelector("#vpn-start-btn")?.addEventListener("click", async () => {
      try {
        const bindIp = container.querySelector("#rotcfg-bind-ip")?.value || "100.71.101.21";
        const count = Number(container.querySelector("#rotcfg-fleet-count")?.value || 11);
        const accepted = await api.startVpnFleet({ count, bind_ip: bindIp });
        activeJob = { job_id: accepted.job_id, action: "start_fleet", status: "running", progress: "Starting Docker fleet..." };
        renderJobBanner();
        startJobPolling(accepted.job_id);
      } catch (err) {
        toast("Start fleet failed", "error", err.message);
      }
    });

    container.querySelector("#vpn-stop-btn")?.addEventListener("click", async () => {
      try {
        const accepted = await api.stopVpnFleet();
        activeJob = { job_id: accepted.job_id, action: "stop_fleet", status: "running", progress: "Stopping Docker fleet..." };
        renderJobBanner();
        startJobPolling(accepted.job_id);
      } catch (err) {
        toast("Stop fleet failed", "error", err.message);
      }
    });

    container.querySelector("#vpn-repair-btn")?.addEventListener("click", async () => {
      try {
        const accepted = await api.repairVpnFleet();
        activeJob = { job_id: accepted.job_id, action: "repair_fleet", status: "running", progress: "Repairing proxy sidecars..." };
        renderJobBanner();
        startJobPolling(accepted.job_id);
      } catch (err) {
        toast("Repair fleet failed", "error", err.message);
      }
    });

    container.querySelector("#vpn-probe-all-btn")?.addEventListener("click", async () => {
      toast("Probing all fleet workers...", "info");
      try {
        await api.probeVpnWorkers(null);
        await refreshAll(false);
        render();
        toast("Fleet probe complete", "success");
      } catch (err) {
        toast("Fleet probe failed", "error", err.message);
      }
    });

    container.querySelectorAll("[data-probe-worker]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.getAttribute("data-probe-worker"));
        try {
          await api.probeVpnWorkers(idx);
          await refreshAll(false);
          render();
          toast(`Probed worker #${idx}`, "success");
        } catch (err) {
          toast(`Probe failed for #${idx}`, "error", err.message);
        }
      });
    });

    container.querySelectorAll("[data-use-worker]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.getAttribute("data-use-worker"));
        const country = btn.getAttribute("data-worker-country") || null;
        try {
          const updated = await api.updateConfig({
            proxy: { ...(cfg?.proxy || {}), mode: "privado_fleet", worker_index: idx, country },
          });
          cfg = updated;
          state.config = updated;
          render();
          toast(`Next session pinned to worker #${idx}`, "success");
        } catch (err) {
          toast("Failed selecting worker", "error", err.message);
        }
      });
    });

    container.querySelector("#vpn-rotate-now-btn")?.addEventListener("click", async () => {
      const country = container.querySelector("#rot-country")?.value.trim() || null;
      const city = container.querySelector("#rot-city")?.value.trim() || null;
      try {
        const res = await api.rotateVpnExit({ worker_index: 10, country, city }, true);
        if (res.job_id) {
          activeJob = { job_id: res.job_id, action: "rotate_vpn10", status: "running", progress: `Rotating vpn10 (${country || "auto"})...` };
          renderJobBanner();
          startJobPolling(res.job_id);
        } else {
          await refreshAll(false);
          render();
        }
      } catch (err) {
        toast("Rotate vpn10 failed", "error", err.message);
      }
    });

    container.querySelector("#vpn-save-rotcfg-btn")?.addEventListener("click", async () => {
      const countries = (container.querySelector("#rotcfg-countries")?.value || "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      try {
        await api.updateRotatorConfig({
          bind_ip: container.querySelector("#rotcfg-bind-ip")?.value,
          mode: container.querySelector("#rotcfg-mode")?.value,
          strategy: container.querySelector("#rotcfg-strategy")?.value,
          fleet_count: Number(container.querySelector("#rotcfg-fleet-count")?.value || 11),
          countries,
        });
        toast("Rotator config saved", "success");
        await refreshAll(false);
        render();
      } catch (err) {
        toast("Failed saving rotator config", "error", err.message);
      }
    });

    container.querySelector("#vpn-save-policy-btn")?.addEventListener("click", async () => {
      const allowedCountries = (container.querySelector("#pol-countries")?.value || "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const nextPolicy = {
        ...(cfg?.rotation || {}),
        enabled: Boolean(container.querySelector("#pol-enabled")?.checked),
        per_session: Boolean(container.querySelector("#pol-per-session")?.checked),
        on_error_failover: Boolean(container.querySelector("#pol-failover")?.checked),
        close_active_tunnels: Boolean(container.querySelector("#pol-close-tunnels")?.checked),
        strategy: container.querySelector("#pol-strategy")?.value || "round_robin",
        timed_interval_sec: Number(container.querySelector("#pol-timed")?.value || 0),
        request_count_threshold: Number(container.querySelector("#pol-requests")?.value || 0),
        bandwidth_threshold_mb: Number(container.querySelector("#pol-bandwidth")?.value || 0),
        error_streak_threshold: Number(container.querySelector("#pol-streak")?.value || 2),
        allowed_countries: allowedCountries,
      };
      try {
        await api.updateRotationPolicy(nextPolicy);
        toast("Rotation policy updated", "success");
        await refreshAll(false);
        render();
      } catch (err) {
        toast("Failed updating policy", "error", err.message);
      }
    });

    container.querySelector("#vpn-catalog-search")?.addEventListener("input", (ev) => {
      catalogSearch = ev.target.value;
      const wrap = container.querySelector("#vpn-catalog-wrap");
      if (wrap) {
        wrap.innerHTML = renderCatalogGrid();
        bindCatalogEvents();
      }
    });

    container.querySelector("#vpn-catalog-refresh")?.addEventListener("click", async () => {
      try {
        catalog = await api.getVpnCatalog(true);
        state.vpnCatalog = catalog;
        render();
        toast("Catalog refreshed", "success");
      } catch (err) {
        toast("Catalog refresh failed", "error", err.message);
      }
    });

    bindCatalogEvents();
  }

  const unsub = subscribe((eventName, payload) => {
    if (eventName !== "ws" || !payload || payload.topic !== "vpn") return;
    if (payload.type === "vpn.job.progress" && payload.data) {
      activeJob = payload.data;
      renderJobBanner();
    } else if (payload.type === "vpn.rotated") {
      refreshAll(false).then(render);
    }
  });

  await refreshAll(false);
  render();

  return () => {
    unsub();
    if (jobPollTimer) clearInterval(jobPollTimer);
  };
}
