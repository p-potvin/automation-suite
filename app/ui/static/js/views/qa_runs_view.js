/**
 * View: QA Automation Runs (G+Q)
 * 5 native Python QA presets (Full QA Crawl, Short-Link Funnel, Own-Domain Stealth,
 * Search Visibility Report, Firefox/Camoufox Profile Crawl), continuous loop controls,
 * local off-repo target config editor, live logs, and artifact/report inspector.
 */

import { api } from "../api.js";
import { escapeHtml, formatBytes, formatTimestamp, state, subscribe, toast } from "../state.js";

function statusTone(status) {
  if (status === "completed") return "success";
  if (status === "running" || status === "queued") return "info";
  if (status === "challenge_detected" || status === "stopping") return "warning";
  if (status === "failed") return "danger";
  return "";
}

export async function mountQaRunsView(container, { navigateTo }) {
  let presets = [];
  let targets = null;
  let runs = [];
  let profiles = [];
  let selectedPresetKind = "full_qa_crawl";
  let selectedRunId = state.selectedQaRunId || null;
  let selectedRunLogs = [];
  let selectedRunArtifacts = [];
  let reportPreviewText = "";
  let showTargetsPanel = false;
  let destroyed = false;

  async function refreshAll() {
    try {
      const [presetList, targetsCfg, runList, profileList] = await Promise.all([
        api.listQaPresets(),
        api.getQaTargets(),
        api.listQaRuns(50),
        api.listProfiles().catch(() => []),
      ]);
      if (destroyed) return;
      presets = presetList || [];
      state.qaPresets = presets;
      targets = targetsCfg;
      state.qaTargets = targetsCfg;
      runs = runList || [];
      state.qaRuns = runs;
      profiles = profileList || [];
      state.profiles = profiles;

      if (!presets.some((p) => p.kind === selectedPresetKind) && presets.length > 0) {
        selectedPresetKind = presets[0].kind;
      }
      if (!selectedRunId || !runs.some((r) => r.id === selectedRunId)) {
        selectedRunId = runs[0]?.id || null;
        state.selectedQaRunId = selectedRunId;
      }
      if (selectedRunId) {
        await loadRunDetails(selectedRunId);
      }
    } catch (err) {
      toast("Failed loading QA Runs workspace", "error", err.message);
    }
  }

  async function loadRunDetails(runId) {
    if (!runId) return;
    try {
      const [logs, artifacts] = await Promise.all([
        api.getQaRunLogs(runId, 400).catch(() => []),
        api.listQaRunArtifacts(runId).catch(() => []),
      ]);
      if (destroyed) return;
      selectedRunLogs = logs;
      state.qaLogs[runId] = logs;
      selectedRunArtifacts = artifacts;
      reportPreviewText = "";

      const mdArt = artifacts.find((a) => a.name.endsWith("report.md"));
      if (mdArt) {
        try {
          const res = await fetch(api.qaRunArtifactUrl(runId, mdArt.name));
          if (res.ok) {
            reportPreviewText = await res.text();
          }
        } catch {
          // ignore preview error
        }
      }
    } catch {
      // ignore
    }
  }

  function renderPresetParams(preset) {
    if (!preset) return "";
    return (preset.param_schema || [])
      .map((field) => {
        const key = field.key;
        const val = preset.default_params?.[key];
        if (field.type === "boolean") {
          return `
            <label class="vwnr-field">
              <span>${escapeHtml(field.label)}</span>
              <div class="as-row" style="padding-top:6px;">
                <label class="vwnr-switch">
                  <input type="checkbox" data-qa-param="${escapeHtml(key)}" ${val ? "checked" : ""} />
                  <span class="vwnr-switch-track"></span>
                </label>
                <span class="vwnr-small vwnr-muted">${val ? "Enabled" : "Disabled"}</span>
              </div>
            </label>
          `;
        }
        const inputType = field.type === "number" ? "number" : "text";
        return `
          <label class="vwnr-field">
            <span>${escapeHtml(field.label)}</span>
            <input
              type="${inputType}"
              class="vwnr-input"
              data-qa-param="${escapeHtml(key)}"
              value="${escapeHtml(val ?? "")}"
              ${field.min !== undefined ? `min="${field.min}"` : ""}
              ${field.max !== undefined ? `max="${field.max}"` : ""}
              ${field.step !== undefined ? `step="${field.step}"` : ""}
            />
          </label>
        `;
      })
      .join("");
  }

  function renderTargetsEditor() {
    if (!showTargetsPanel || !targets) return "";
    const siteCodesLines = Object.entries(targets.site_codes || {})
      .map(([k, v]) => `${k}=${v}`)
      .join("\n");
    return `
      <section class="vwnr-panel as-stack" id="qa-targets-panel">
        <div class="as-panel-head">
          <div>
            <h2>Local Target Configuration (Off-Repo)</h2>
            <div class="vwnr-small vwnr-muted">Stored locally in <code>qa_targets.json</code> under your data directory — never committed to git.</div>
          </div>
          <button type="button" class="vwnr-btn primary sm" id="qa-targets-save-btn">Save Targets</button>
        </div>
        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>Site Codes (code=https://url, one per line)</span>
            <textarea class="vwnr-textarea vwnr-mono" id="qa-tgt-codes" rows="4">${escapeHtml(siteCodesLines)}</textarea>
          </label>
          <label class="vwnr-field">
            <span>Own Domains (one URL per line)</span>
            <textarea class="vwnr-textarea vwnr-mono" id="qa-tgt-own" rows="4">${escapeHtml((targets.own_domains || []).join("\n"))}</textarea>
          </label>
          <label class="vwnr-field">
            <span>Target Hostnames for SERP (one per line)</span>
            <textarea class="vwnr-textarea vwnr-mono" id="qa-tgt-hosts" rows="4">${escapeHtml((targets.target_hostnames || []).join("\n"))}</textarea>
          </label>
          <label class="vwnr-field">
            <span>Default Search Keywords (one per line)</span>
            <textarea class="vwnr-textarea vwnr-mono" id="qa-tgt-keywords" rows="4">${escapeHtml((targets.default_keywords || []).join("\n"))}</textarea>
          </label>
          <label class="vwnr-field">
            <span>Short-Link CSS Selector</span>
            <input type="text" class="vwnr-input vwnr-mono" id="qa-tgt-sl-sel" value="${escapeHtml(targets.shortlink_selector || "")}" />
          </label>
          <label class="vwnr-field">
            <span>Short-Link Accessible Name (optional)</span>
            <input type="text" class="vwnr-input" id="qa-tgt-sl-name" value="${escapeHtml(targets.shortlink_link_name || "")}" />
          </label>
          <label class="vwnr-field">
            <span>Short-Link Expected Return Domains (comma-sep)</span>
            <input type="text" class="vwnr-input vwnr-mono" id="qa-tgt-sl-doms" value="${escapeHtml((targets.shortlink_expected_domains || []).join(", "))}" />
          </label>
          <label class="vwnr-field">
            <span>Cookie Overlay / Accept Selectors</span>
            <input type="text" class="vwnr-input vwnr-mono" id="qa-tgt-cookie-sel" value="${escapeHtml(`${targets.cookie_overlay_selector || "#ch2-dialog"} | ${targets.cookie_overlay_accept_selector || "button.ch2-allow-all-btn"}`)}" />
          </label>
        </div>
      </section>
    `;
  }

  function render() {
    const activePreset = presets.find((p) => p.kind === selectedPresetKind) || presets[0];
    const selectedRun = runs.find((r) => r.id === selectedRunId) || null;
    const isRunning = selectedRun && ["queued", "running", "stopping"].includes(selectedRun.status);

    container.innerHTML = `
      <section class="as-view-header">
        <div class="as-view-title">
          <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-spark" /></svg>
          <div>
            <h1>QA Automation Runs</h1>
            <div class="vwnr-small vwnr-muted">Native Python Patchright & Camoufox runners integrated with PrivadoVPN exits, profiles, and live telemetry</div>
          </div>
        </div>
        <div class="as-actions">
          <button type="button" class="vwnr-btn sm" id="qa-toggle-targets-btn">
            <svg width="15" height="15"><use href="#vwnr-settings" /></svg>
            <span>${showTargetsPanel ? "Hide Targets Config" : "Local Targets Config"}</span>
          </button>
          <button type="button" class="vwnr-btn sm" id="qa-refresh-btn">
            <svg width="15" height="15"><use href="#vwnr-refresh" /></svg>
            <span>Refresh</span>
          </button>
        </div>
      </section>

      ${renderTargetsEditor()}

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h2>Select QA Run Preset</h2>
          <span class="vwnr-small vwnr-muted">${presets.length} ported flows</span>
        </div>
        <div class="as-preset-grid">
          ${presets
            .map((p) => {
              const pressed = p.kind === activePreset?.kind;
              return `
                <button type="button" class="as-preset-card" data-qa-preset="${escapeHtml(p.kind)}" aria-pressed="${pressed ? "true" : "false"}">
                  <div class="as-row-between">
                    <strong>${escapeHtml(p.title)}</strong>
                    <span class="vwnr-badge info">${escapeHtml(p.default_engine)}</span>
                  </div>
                  <div class="vwnr-small vwnr-muted">${escapeHtml(p.description)}</div>
                </button>
              `;
            })
            .join("")}
        </div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Launch: ${escapeHtml(activePreset?.title || selectedPresetKind)}</h3>
          <button type="button" class="vwnr-btn primary" id="qa-start-btn" ${!activePreset ? "disabled" : ""}>
            <svg width="15" height="15"><use href="#vwnr-play" /></svg>
            <span>Start QA Run</span>
          </button>
        </div>

        <div class="as-form-grid">
          <label class="vwnr-field">
            <span>Browser Engine</span>
            <select class="vwnr-select" id="qa-launch-engine">
              <option value="patchright" ${activePreset?.default_engine === "patchright" ? "selected" : ""}>Patchright (Chromium)</option>
              <option value="camoufox" ${activePreset?.default_engine === "camoufox" ? "selected" : ""}>Camoufox (Firefox Stealth)</option>
            </select>
          </label>

          <label class="vwnr-field">
            <span>Headless Mode</span>
            <div class="as-row" style="padding-top:6px;">
              <label class="vwnr-switch">
                <input type="checkbox" id="qa-launch-headless" ${activePreset?.default_headless ? "checked" : ""} />
                <span class="vwnr-switch-track"></span>
              </label>
              <span class="vwnr-small vwnr-muted">Headless</span>
            </div>
          </label>

          <label class="vwnr-field">
            <span>Proxy / VPN Mode</span>
            <select class="vwnr-select" id="qa-launch-proxy">
              <option value="">Use Global Config</option>
              <option value="privado_fleet">PrivadoVPN Fleet</option>
              <option value="tor">Tor SOCKS</option>
              <option value="direct">Direct (No Proxy)</option>
              <option value="static_proxy">Static Proxy</option>
            </select>
          </label>

          <label class="vwnr-field">
            <span>Profile Override (optional)</span>
            <select class="vwnr-select" id="qa-launch-profile">
              <option value="">Auto / Ephemeral</option>
              ${profiles.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)} (${escapeHtml(p.engine)})</option>`).join("")}
            </select>
          </label>

          <label class="vwnr-field">
            <span>VPN Worker Index (optional)</span>
            <input type="number" class="vwnr-input" id="qa-launch-worker" min="0" max="50" placeholder="auto" />
          </label>

          <label class="vwnr-field">
            <span>Continuous Loop</span>
            <div class="as-row" style="padding-top:6px;">
              <label class="vwnr-switch">
                <input type="checkbox" id="qa-launch-loop" />
                <span class="vwnr-switch-track"></span>
              </label>
              <span class="vwnr-small vwnr-muted">Repeat on interval</span>
            </div>
          </label>

          <label class="vwnr-field">
            <span>Loop Interval (sec)</span>
            <input type="number" class="vwnr-input" id="qa-launch-interval" value="900" min="5" max="86400" />
          </label>

          <label class="vwnr-field">
            <span>Max Cycles (0 = unlimited)</span>
            <input type="number" class="vwnr-input" id="qa-launch-max-cycles" value="0" min="0" max="10000" />
          </label>

          <label class="vwnr-field">
            <span>Rotate VPN Each Cycle</span>
            <div class="as-row" style="padding-top:6px;">
              <label class="vwnr-switch">
                <input type="checkbox" id="qa-launch-rotate-cycle" />
                <span class="vwnr-switch-track"></span>
              </label>
              <span class="vwnr-small vwnr-muted">Rotate exit before cycle</span>
            </div>
          </label>
        </div>

        <div class="as-form-grid" id="qa-preset-params-grid">
          ${renderPresetParams(activePreset)}
        </div>
      </section>

      <div class="as-split-sidebar">
        <aside class="vwnr-panel as-stack">
          <div class="as-panel-head">
            <h2>Runs (${runs.length})</h2>
          </div>
          ${
            runs.length === 0
              ? `<div class="vwnr-empty">No QA runs yet. Pick a preset above and click Start QA Run.</div>`
              : `<div class="as-list-box">
                  ${runs
                    .map((r) => {
                      const isSel = r.id === selectedRunId;
                      return `
                        <button type="button" class="as-list-btn" data-qa-run-id="${escapeHtml(r.id)}" aria-selected="${isSel ? "true" : "false"}">
                          <div style="min-width:0;">
                            <div class="as-row">
                              <strong style="truncate">${escapeHtml(r.label)}</strong>
                              <span class="vwnr-badge ${statusTone(r.status)}">${escapeHtml(r.status)}</span>
                            </div>
                            <div class="vwnr-small vwnr-muted vwnr-mono">
                              ${escapeHtml(r.engine)} · c${r.cycle_count}${r.loop_enabled ? " (loop)" : ""} · ${escapeHtml(formatTimestamp(r.started_at))}
                            </div>
                          </div>
                        </button>
                      `;
                    })
                    .join("")}
                </div>`
          }
        </aside>

        <div class="vwnr-panel as-stack">
          ${
            selectedRun
              ? `
                <div class="as-panel-head">
                  <div>
                    <div class="as-row">
                      <h3>${escapeHtml(selectedRun.label)}</h3>
                      <span class="vwnr-badge ${statusTone(selectedRun.status)}">${escapeHtml(selectedRun.status)}</span>
                      <span class="vwnr-badge">${escapeHtml(selectedRun.engine)}</span>
                      <span class="vwnr-badge">${selectedRun.headless ? "headless" : "headful"}</span>
                    </div>
                    <div class="vwnr-small vwnr-muted vwnr-mono">
                      id=${escapeHtml(selectedRun.id)} · cycles=${selectedRun.cycle_count} · proxy=${escapeHtml(selectedRun.proxy_mode)}
                    </div>
                  </div>
                  <div class="as-actions">
                    ${
                      isRunning
                        ? `<button type="button" class="vwnr-btn sm danger" id="qa-stop-run-btn">Stop Run</button>`
                        : `<button type="button" class="vwnr-btn sm danger" id="qa-delete-run-btn">Delete</button>`
                    }
                  </div>
                </div>

                ${
                  selectedRun.error_message
                    ? `<div class="vwnr-badge danger">${escapeHtml(selectedRun.error_message)}</div>`
                    : ""
                }

                ${
                  (selectedRun.session_ids || []).length > 0
                    ? `<div class="as-stack">
                        <strong class="vwnr-small">Linked Browser Sessions</strong>
                        <div class="as-actions">
                          ${selectedRun.session_ids
                            .map(
                              (sid) =>
                                `<button type="button" class="vwnr-btn sm" data-goto-session="${escapeHtml(sid)}">${escapeHtml(sid)}</button>`
                            )
                            .join("")}
                        </div>
                      </div>`
                    : ""
                }

                <div class="as-stack">
                  <strong class="vwnr-small">Run Summary</strong>
                  <pre class="as-terminal" style="max-height:180px;">${escapeHtml(JSON.stringify(selectedRun.summary || {}, null, 2))}</pre>
                </div>

                ${
                  reportPreviewText
                    ? `<div class="as-stack">
                        <strong class="vwnr-small">Markdown Report Preview</strong>
                        <pre class="as-terminal" style="max-height:200px;">${escapeHtml(reportPreviewText)}</pre>
                      </div>`
                    : ""
                }

                <div class="as-stack">
                  <strong class="vwnr-small">Live Logs (${selectedRunLogs.length})</strong>
                  <pre class="as-terminal" id="qa-logs-terminal" style="max-height:220px;">${escapeHtml(
                    selectedRunLogs
                      .map((l) => `[${formatTimestamp(l.ts)}] [${l.level}] [c${l.cycle}] ${l.message}`)
                      .join("\n") || "(no logs yet)"
                  )}</pre>
                </div>

                <div class="as-stack">
                  <strong class="vwnr-small">Artifacts (${selectedRunArtifacts.length})</strong>
                  <div class="as-actions">
                    ${
                      selectedRunArtifacts.length === 0
                        ? `<span class="vwnr-small vwnr-muted">No artifacts written yet.</span>`
                        : selectedRunArtifacts
                            .map(
                              (a) =>
                                `<a class="vwnr-btn sm" href="${escapeHtml(api.qaRunArtifactUrl(selectedRun.id, a.name))}" target="_blank" rel="noopener">${escapeHtml(a.name)} (${formatBytes(a.size_bytes)})</a>`
                            )
                            .join("")
                    }
                  </div>
                </div>
              `
              : `<div class="vwnr-empty">Select a QA run on the left to inspect logs, summary, and artifacts.</div>`
          }
        </div>
      </div>
    `;

    bindEvents();
  }

  function bindEvents() {
    container.querySelector("#qa-refresh-btn")?.addEventListener("click", async () => {
      await refreshAll();
      render();
    });

    container.querySelector("#qa-toggle-targets-btn")?.addEventListener("click", () => {
      showTargetsPanel = !showTargetsPanel;
      render();
    });

    container.querySelector("#qa-targets-save-btn")?.addEventListener("click", async () => {
      try {
        const codesRaw = container.querySelector("#qa-tgt-codes")?.value || "";
        const siteCodes = {};
        for (const line of codesRaw.split(/\r?\n/)) {
          const trimmed = line.trim();
          if (!trimmed || !trimmed.includes("=")) continue;
          const idx = trimmed.indexOf("=");
          const k = trimmed.slice(0, idx).trim();
          const v = trimmed.slice(idx + 1).trim();
          if (k && v) siteCodes[k] = v;
        }
        const splitLines = (id) =>
          (container.querySelector(id)?.value || "")
            .split(/\r?\n/)
            .map((s) => s.trim())
            .filter(Boolean);

        const cookieCombo = (container.querySelector("#qa-tgt-cookie-sel")?.value || "").split("|");
        const nextPayload = {
          ...(targets || {}),
          site_codes: siteCodes,
          own_domains: splitLines("#qa-tgt-own"),
          target_hostnames: splitLines("#qa-tgt-hosts"),
          default_keywords: splitLines("#qa-tgt-keywords"),
          shortlink_selector: (container.querySelector("#qa-tgt-sl-sel")?.value || "a[data-short-link]").trim(),
          shortlink_link_name: (container.querySelector("#qa-tgt-sl-name")?.value || "").trim(),
          shortlink_expected_domains: (container.querySelector("#qa-tgt-sl-doms")?.value || "")
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
          cookie_overlay_selector: (cookieCombo[0] || "#ch2-dialog").trim(),
          cookie_overlay_accept_selector: (cookieCombo[1] || "button.ch2-allow-all-btn").trim(),
        };
        targets = await api.updateQaTargets(nextPayload);
        state.qaTargets = targets;
        toast("Local QA targets saved", "success");
        render();
      } catch (err) {
        toast("Failed saving QA targets", "error", err.message);
      }
    });

    container.querySelectorAll("[data-qa-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedPresetKind = btn.getAttribute("data-qa-preset");
        render();
      });
    });

    container.querySelector("#qa-start-btn")?.addEventListener("click", async () => {
      const preset = presets.find((p) => p.kind === selectedPresetKind);
      if (!preset) return;
      const params = {};
      container.querySelectorAll("[data-qa-param]").forEach((el) => {
        const key = el.getAttribute("data-qa-param");
        if (!key) return;
        if (el.type === "checkbox") {
          params[key] = Boolean(el.checked);
        } else if (el.type === "number") {
          if (el.value !== "") params[key] = Number(el.value);
        } else {
          params[key] = el.value;
        }
      });

      const workerRaw = container.querySelector("#qa-launch-worker")?.value;
      const proxyVal = container.querySelector("#qa-launch-proxy")?.value || null;
      const profileVal = container.querySelector("#qa-launch-profile")?.value || null;
      const payload = {
        kind: preset.kind,
        engine: container.querySelector("#qa-launch-engine")?.value || preset.default_engine,
        headless: Boolean(container.querySelector("#qa-launch-headless")?.checked),
        proxy_mode: proxyVal || null,
        profile_id: profileVal || null,
        worker_index: workerRaw !== "" && workerRaw !== undefined ? Number(workerRaw) : null,
        loop_enabled: Boolean(container.querySelector("#qa-launch-loop")?.checked),
        loop_interval_sec: Number(container.querySelector("#qa-launch-interval")?.value || 900),
        loop_max_cycles: Number(container.querySelector("#qa-launch-max-cycles")?.value || 0),
        rotate_vpn_each_cycle: Boolean(container.querySelector("#qa-launch-rotate-cycle")?.checked),
        params,
      };

      try {
        const created = await api.startQaRun(payload);
        selectedRunId = created.id;
        state.selectedQaRunId = created.id;
        toast("QA run started", "success", created.label);
        await refreshAll();
        render();
      } catch (err) {
        toast("Failed starting QA run", "error", err.message);
      }
    });

    container.querySelectorAll("[data-qa-run-id]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        selectedRunId = btn.getAttribute("data-qa-run-id");
        state.selectedQaRunId = selectedRunId;
        await loadRunDetails(selectedRunId);
        render();
      });
    });

    container.querySelector("#qa-stop-run-btn")?.addEventListener("click", async () => {
      if (!selectedRunId) return;
      try {
        await api.stopQaRun(selectedRunId);
        toast("Stopping QA run...", "info", selectedRunId);
        await refreshAll();
        render();
      } catch (err) {
        toast("Failed stopping QA run", "error", err.message);
      }
    });

    container.querySelector("#qa-delete-run-btn")?.addEventListener("click", async () => {
      if (!selectedRunId) return;
      try {
        await api.deleteQaRun(selectedRunId);
        toast("QA run deleted", "info", selectedRunId);
        selectedRunId = null;
        state.selectedQaRunId = null;
        await refreshAll();
        render();
      } catch (err) {
        toast("Failed deleting QA run", "error", err.message);
      }
    });

    container.querySelectorAll("[data-goto-session]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedSessionId = btn.getAttribute("data-goto-session");
        navigateTo("sessions");
      });
    });
  }

  await refreshAll();
  render();

  const unsub = subscribe((evName, payload) => {
    if (destroyed) return;
    if (evName === "ws" && payload?.topic === "qa_run") {
      runs = state.qaRuns;
      if (selectedRunId && payload.data?.run_id === selectedRunId) {
        selectedRunLogs = state.qaLogs[selectedRunId] || selectedRunLogs;
      }
      render();
    } else if (evName === "poll") {
      const hasActive = runs.some((r) => ["queued", "running", "stopping"].includes(r.status));
      if (hasActive) {
        refreshAll().then(() => {
          if (!destroyed) render();
        });
      }
    }
  });

  return () => {
    destroyed = true;
    unsub();
  };
}
