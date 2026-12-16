/**
 * View 2: Sessions & Capture Inspector (G+S)
 * Active & historical sessions table, copyable CDP/WS endpoints, Stop/Rotate/Screenshot actions,
 * and 4 inspector tabs: Console & Errors, Screenshots Gallery, Downloads, Network & Browser Events.
 */

import { api } from "../api.js";
import {
  closeModal,
  copyToClipboard,
  escapeHtml,
  formatBytes,
  formatTimestamp,
  showModal,
  state,
  subscribe,
  toast,
} from "../state.js";

function statusBadgeClass(status) {
  if (status === "running") return "success";
  if (status === "starting" || status === "stopping") return "info";
  if (status === "error" || status === "interrupted") return "danger";
  return "";
}

export async function mountSessionsView(container) {
  let activeTab = "console";
  let consoleFilterText = "";
  let consoleFilterLevel = "all";
  let eventFilterKind = "all";
  let eventFilterText = "";

  let sessions = [];
  let selectedId = state.selectedSessionId;
  let consoleEntries = [];
  let screenshots = [];
  let downloads = [];
  let networkEvents = [];
  let browserEvents = [];

  async function refreshSessions() {
    try {
      sessions = await api.listSessions(100);
      state.sessions = sessions;
      if (!selectedId || !sessions.some((s) => s.id === selectedId)) {
        selectedId = sessions[0]?.id || null;
        state.selectedSessionId = selectedId;
      }
    } catch (err) {
      toast("Failed loading sessions", "error", err.message);
    }
  }

  async function refreshInspector() {
    if (!selectedId) {
      consoleEntries = [];
      screenshots = [];
      downloads = [];
      networkEvents = [];
      browserEvents = [];
      return;
    }
    try {
      const [c, s, d, ev] = await Promise.all([
        api.getSessionConsole(selectedId, 500).catch(() => []),
        api.getSessionScreenshots(selectedId).catch(() => []),
        api.getSessionDownloads(selectedId).catch(() => []),
        api.getSessionEvents(selectedId, 400).catch(() => ({ browser_events: [], network_events: [] })),
      ]);
      consoleEntries = Array.isArray(c) ? c : [];
      screenshots = Array.isArray(s) ? s : [];
      downloads = Array.isArray(d) ? d : [];
      browserEvents = Array.isArray(ev?.browser_events) ? ev.browser_events : [];
      networkEvents = Array.isArray(ev?.network_events) ? ev.network_events : [];
    } catch (err) {
      toast("Failed loading capture data", "error", err.message);
    }
  }

  function renderInspectorBody() {
    const selected = sessions.find((s) => s.id === selectedId);
    if (!selected) {
      return `
        <div class="vwnr-empty">
          <svg width="28" height="28"><use href="#vwnr-tv" /></svg>
          <p>No session selected. Launch a new browser session from Config or the quick launcher above.</p>
        </div>
      `;
    }

    if (activeTab === "console") {
      const filtered = consoleEntries.filter((entry) => {
        if (consoleFilterLevel !== "all" && entry.level !== consoleFilterLevel) return false;
        if (consoleFilterText) {
          const needle = consoleFilterText.toLowerCase();
          const hay = `${entry.text || ""} ${entry.url || ""}`.toLowerCase();
          if (!hay.includes(needle)) return false;
        }
        return true;
      });

      return `
        <div class="as-row-between" style="margin-bottom:var(--vwnr-space-3);">
          <div class="as-row">
            <select class="vwnr-select" id="sess-console-level" aria-label="Filter console level">
              <option value="all" ${consoleFilterLevel === "all" ? "selected" : ""}>All levels</option>
              <option value="log" ${consoleFilterLevel === "log" ? "selected" : ""}>log</option>
              <option value="info" ${consoleFilterLevel === "info" ? "selected" : ""}>info</option>
              <option value="warn" ${consoleFilterLevel === "warn" ? "selected" : ""}>warn</option>
              <option value="warning" ${consoleFilterLevel === "warning" ? "selected" : ""}>warning</option>
              <option value="error" ${consoleFilterLevel === "error" ? "selected" : ""}>error</option>
              <option value="pageerror" ${consoleFilterLevel === "pageerror" ? "selected" : ""}>pageerror</option>
            </select>
            <input type="search" class="vwnr-input" id="sess-console-search" placeholder="Filter console output..." value="${escapeHtml(consoleFilterText)}" />
          </div>
          <span class="vwnr-small vwnr-muted vwnr-num">${filtered.length} entries</span>
        </div>

        ${
          filtered.length
            ? `<div class="as-console-list">
                ${filtered
                  .slice(-400)
                  .map((e) => {
                    const cls =
                      e.level === "error" || e.level === "pageerror"
                        ? "is-error"
                        : e.level === "warn" || e.level === "warning"
                          ? "is-warn"
                          : "";
                    return `
                      <div class="as-console-entry ${cls}">
                        <span class="vwnr-muted">${escapeHtml(formatTimestamp(e.ts))}</span>
                        <span class="vwnr-badge ${cls === "is-error" ? "danger" : cls === "is-warn" ? "warning" : ""}">${escapeHtml(e.level)}</span>
                        <span class="as-console-text">${escapeHtml(e.text)}${e.url ? ` <span class="vwnr-muted">(${escapeHtml(e.url)})</span>` : ""}</span>
                      </div>
                    `;
                  })
                  .join("")}
              </div>`
            : `<div class="vwnr-empty"><p>No console output captured for this filter.</p></div>`
        }
      `;
    }

    if (activeTab === "screenshots") {
      return `
        <div class="as-row-between" style="margin-bottom:var(--vwnr-space-3);">
          <span class="vwnr-small vwnr-muted">${screenshots.length} screenshot(s) captured</span>
          ${
            selected.status === "running"
              ? `<div class="as-row">
                  <button type="button" class="vwnr-btn sm" id="sess-shot-viewport">Capture Viewport</button>
                  <button type="button" class="vwnr-btn sm primary" id="sess-shot-full">Capture Full Page</button>
                </div>`
              : ""
          }
        </div>
        ${
          screenshots.length
            ? `<div class="as-shot-grid">
                ${screenshots
                  .slice()
                  .reverse()
                  .map((shot) => {
                    const src = shot.url_path || api.artifactUrl(selected.id, "screenshots", shot.filename);
                    return `
                      <div class="as-shot-card" data-lightbox-src="${escapeHtml(src)}" data-lightbox-title="${escapeHtml(shot.filename)}">
                        <img src="${escapeHtml(src)}" alt="${escapeHtml(shot.filename)}" loading="lazy" />
                        <div class="as-shot-meta">
                          <div class="vwnr-mono">${escapeHtml(shot.filename)}</div>
                          <div class="vwnr-muted">${escapeHtml(formatTimestamp(shot.ts))} · ${escapeHtml(shot.reason)} · ${formatBytes(shot.size_bytes)}</div>
                        </div>
                      </div>
                    `;
                  })
                  .join("")}
              </div>`
            : `<div class="vwnr-empty"><p>No screenshots captured yet.</p></div>`
        }
      `;
    }

    if (activeTab === "downloads") {
      return downloads.length
        ? `<div class="as-table-wrap">
            <table class="vwnr-table">
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Filename</th>
                  <th>Status</th>
                  <th class="vwnr-num">Size</th>
                  <th>SHA-256</th>
                  <th>Artifact</th>
                </tr>
              </thead>
              <tbody>
                ${downloads
                  .map((dl) => {
                    const href = dl.url_path || api.artifactUrl(selected.id, "downloads", dl.saved_filename);
                    return `
                      <tr>
                        <td class="vwnr-mono">${escapeHtml(formatTimestamp(dl.ts))}</td>
                        <td class="vwnr-mono" title="${escapeHtml(dl.suggested_filename)}">${escapeHtml(dl.saved_filename)}</td>
                        <td><span class="vwnr-badge ${dl.status === "completed" ? "success" : dl.status === "failed" ? "danger" : "info"}">${escapeHtml(dl.status)}</span></td>
                        <td class="vwnr-num">${formatBytes(dl.size_bytes)}</td>
                        <td class="vwnr-mono" title="${escapeHtml(dl.sha256 || "")}">${escapeHtml((dl.sha256 || "—").slice(0, 16))}</td>
                        <td>${
                          dl.status === "completed"
                            ? `<a class="vwnr-link" href="${escapeHtml(href)}" download="${escapeHtml(dl.saved_filename)}">Download</a>`
                            : `<span class="vwnr-muted">${escapeHtml(dl.error || "unavailable")}</span>`
                        }</td>
                      </tr>
                    `;
                  })
                  .join("")}
              </tbody>
            </table>
          </div>`
        : `<div class="vwnr-empty"><p>No downloads recorded for this session.</p></div>`;
    }

    // Network & Browser Events
    const combined = [
      ...networkEvents.map((n) => ({
        ts: n.ts,
        kind: "network",
        tag: `${n.event_type} ${n.method || ""}`.trim(),
        status: n.status ?? (n.failure_text ? "ERR" : "—"),
        latency: n.latency_ms != null ? `${n.latency_ms} ms` : "—",
        detail: n.url || n.failure_text || "",
      })),
      ...browserEvents.map((b) => ({
        ts: b.ts,
        kind: "browser",
        tag: b.event_type,
        status: "event",
        latency: "—",
        detail: b.page_url || b.title || JSON.stringify(b.details || {}),
      })),
    ]
      .sort((a, b) => (b.ts || 0) - (a.ts || 0))
      .filter((item) => {
        if (eventFilterKind !== "all" && item.kind !== eventFilterKind) return false;
        if (eventFilterText) {
          const needle = eventFilterText.toLowerCase();
          return `${item.tag} ${item.detail} ${item.status}`.toLowerCase().includes(needle);
        }
        return true;
      });

    return `
      <div class="as-row-between" style="margin-bottom:var(--vwnr-space-3);">
        <div class="as-row">
          <select class="vwnr-select" id="sess-event-kind">
            <option value="all" ${eventFilterKind === "all" ? "selected" : ""}>All Events (Network + Browser)</option>
            <option value="network" ${eventFilterKind === "network" ? "selected" : ""}>Network Only</option>
            <option value="browser" ${eventFilterKind === "browser" ? "selected" : ""}>Browser Lifecycle Only</option>
          </select>
          <input type="search" class="vwnr-input" id="sess-event-search" placeholder="Filter URL or event..." value="${escapeHtml(eventFilterText)}" />
        </div>
        <span class="vwnr-small vwnr-muted vwnr-num">${combined.length} events</span>
      </div>

      ${
        combined.length
          ? `<div class="as-table-wrap as-scroll-box">
              <table class="vwnr-table">
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Kind</th>
                    <th>Event</th>
                    <th>Status</th>
                    <th class="vwnr-num">Latency</th>
                    <th>URL / Details</th>
                  </tr>
                </thead>
                <tbody>
                  ${combined
                    .slice(0, 250)
                    .map(
                      (ev) => `
                        <tr>
                          <td class="vwnr-mono">${escapeHtml(formatTimestamp(ev.ts))}</td>
                          <td><span class="vwnr-badge ${ev.kind === "network" ? "info" : ""}">${escapeHtml(ev.kind)}</span></td>
                          <td class="vwnr-mono">${escapeHtml(ev.tag)}</td>
                          <td class="vwnr-mono">${escapeHtml(String(ev.status))}</td>
                          <td class="vwnr-num">${escapeHtml(ev.latency)}</td>
                          <td class="vwnr-mono" title="${escapeHtml(ev.detail)}">${escapeHtml(ev.detail)}</td>
                        </tr>
                      `
                    )
                    .join("")}
                </tbody>
              </table>
            </div>`
          : `<div class="vwnr-empty"><p>No network or browser events recorded yet.</p></div>`
      }
    `;
  }

  function render() {
    const selected = sessions.find((s) => s.id === selectedId) || null;
    const endpoint = selected?.cdp_endpoint || selected?.ws_endpoint || null;

    container.innerHTML = `
      <section class="as-view-header">
        <div class="as-view-title">
          <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-tv" /></svg>
          <div>
            <h1>Sessions & Live Capture</h1>
            <div class="vwnr-small vwnr-muted">Inspect headless & headful console output, screenshots, downloads, and network/lifecycle events</div>
          </div>
        </div>
        <div class="as-actions">
          <input type="url" class="vwnr-input" id="sess-quick-url" placeholder="https://example.com" style="width:240px;" />
          <button type="button" class="vwnr-btn primary" id="sess-quick-launch">
            <svg width="15" height="15"><use href="#vwnr-play" /></svg>
            <span>Quick Launch</span>
          </button>
          <button type="button" class="vwnr-btn sm" id="sess-refresh-btn">
            <svg width="15" height="15"><use href="#vwnr-refresh" /></svg>
            <span>Refresh</span>
          </button>
        </div>
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h2>Browser Sessions (${sessions.length})</h2>
          <span class="vwnr-small vwnr-muted">Click a row to inspect captured artifacts</span>
        </div>

        ${
          sessions.length
            ? `<div class="as-table-wrap as-scroll-box">
                <table class="vwnr-table">
                  <thead>
                    <tr>
                      <th>Session ID</th>
                      <th>Status</th>
                      <th>Engine / Mode</th>
                      <th>VPN Exit</th>
                      <th>Endpoint</th>
                      <th class="vwnr-num">TX / RX</th>
                      <th class="vwnr-num">Reqs / Errs</th>
                      <th>Started</th>
                      <th>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${sessions
                      .map((s) => {
                        const ep = s.cdp_endpoint || s.ws_endpoint || "";
                        const isSel = s.id === selectedId;
                        const isRunning = s.status === "running" || s.status === "starting";
                        return `
                          <tr data-session-row="${escapeHtml(s.id)}" aria-selected="${isSel ? "true" : "false"}" style="cursor:pointer;">
                            <td class="vwnr-mono">${escapeHtml(s.id)}</td>
                            <td><span class="vwnr-badge ${statusBadgeClass(s.status)}">${escapeHtml(s.status)}</span></td>
                            <td class="vwnr-mono">${escapeHtml(s.engine)} · ${s.headless ? "headless" : "headful"} · ${escapeHtml(s.launch_mode)}</td>
                            <td class="vwnr-mono">${
                              s.vpn_worker_index !== null && s.vpn_worker_index !== undefined
                                ? `#${s.vpn_worker_index} ${escapeHtml(s.egress_country || "")} ${escapeHtml(s.egress_ip || "")}`
                                : escapeHtml(s.proxy_redacted || "direct")
                            }</td>
                            <td>${
                              ep
                                ? `<button type="button" class="as-endpoint-pill" data-copy-ep="${escapeHtml(ep)}" title="Copy ${escapeHtml(ep)}">${escapeHtml(ep)}</button>`
                                : `<span class="vwnr-muted">—</span>`
                            }</td>
                            <td class="vwnr-num">${formatBytes(s.bytes_tx)} / ${formatBytes(s.bytes_rx)}</td>
                            <td class="vwnr-num">${s.requests_count} / ${s.errors_count}</td>
                            <td class="vwnr-mono">${escapeHtml(formatTimestamp(s.started_at))}</td>
                            <td>
                              <div class="as-row">
                                ${
                                  isRunning
                                    ? `<button type="button" class="vwnr-btn sm" data-sess-shot="${escapeHtml(s.id)}">Shot</button>
                                       <button type="button" class="vwnr-btn sm" data-sess-rotate="${escapeHtml(s.id)}">Rotate</button>
                                       <button type="button" class="vwnr-btn sm danger" data-sess-stop="${escapeHtml(s.id)}">Stop</button>`
                                    : `<span class="vwnr-small vwnr-muted">Ended</span>`
                                }
                              </div>
                            </td>
                          </tr>
                        `;
                      })
                      .join("")}
                  </tbody>
                </table>
              </div>`
            : `<div class="vwnr-empty"><p>No browser sessions yet. Use Quick Launch above or Launch Session Now in Config.</p></div>`
        }
      </section>

      <section class="vwnr-panel as-stack">
        <div class="as-row-between">
          <div>
            <h3>Session Inspector ${selected ? `— <span class="vwnr-mono">${escapeHtml(selected.id)}</span>` : ""}</h3>
            ${
              selected
                ? `<div class="vwnr-small vwnr-muted">
                    Profile: <span class="vwnr-mono">${escapeHtml(selected.profile_id || "ephemeral")}</span>
                    · Rotations: <span class="vwnr-num">${selected.rotations_count}</span>
                    · Screenshots: <span class="vwnr-num">${selected.screenshots_count}</span>
                    · Downloads: <span class="vwnr-num">${selected.downloads_count}</span>
                    ${endpoint ? ` · <button type="button" class="vwnr-link" id="sess-copy-selected-ep">Copy ${escapeHtml(selected.endpoint_label || "Endpoint")}</button>` : ""}
                  </div>`
                : ""
            }
          </div>
          ${
            selected && selected.status === "running"
              ? `<div class="as-actions">
                  <button type="button" class="vwnr-btn sm" id="insp-rotate-btn">Rotate Exit</button>
                  <button type="button" class="vwnr-btn sm" id="insp-shot-btn">Take Screenshot</button>
                  <button type="button" class="vwnr-btn sm danger" id="insp-stop-btn">Stop Session</button>
                </div>`
              : ""
          }
        </div>

        <div class="vwnr-tabs" role="tablist">
          <button type="button" class="vwnr-tab" role="tab" data-insp-tab="console" aria-selected="${activeTab === "console" ? "true" : "false"}">Console & Errors (${consoleEntries.length})</button>
          <button type="button" class="vwnr-tab" role="tab" data-insp-tab="screenshots" aria-selected="${activeTab === "screenshots" ? "true" : "false"}">Screenshots (${screenshots.length})</button>
          <button type="button" class="vwnr-tab" role="tab" data-insp-tab="downloads" aria-selected="${activeTab === "downloads" ? "true" : "false"}">Downloads (${downloads.length})</button>
          <button type="button" class="vwnr-tab" role="tab" data-insp-tab="events" aria-selected="${activeTab === "events" ? "true" : "false"}">Network & Browser Events (${networkEvents.length + browserEvents.length})</button>
        </div>

        <div id="sess-inspector-body">
          ${renderInspectorBody()}
        </div>
      </section>
    `;

    bindEvents();
  }

  function bindEvents() {
    container.querySelector("#sess-refresh-btn")?.addEventListener("click", async () => {
      await refreshSessions();
      await refreshInspector();
      render();
    });

    container.querySelector("#sess-quick-launch")?.addEventListener("click", async () => {
      const urlVal = container.querySelector("#sess-quick-url")?.value.trim() || null;
      try {
        const created = await api.launchSession({ target_url: urlVal });
        selectedId = created.id;
        state.selectedSessionId = created.id;
        toast(`Session ${created.id} launched`, "success");
        await refreshSessions();
        await refreshInspector();
        render();
      } catch (err) {
        toast("Quick launch failed", "error", err.message);
      }
    });

    container.querySelectorAll("[data-session-row]").forEach((row) => {
      row.addEventListener("click", async (ev) => {
        if (ev.target.closest("button, a")) return;
        selectedId = row.getAttribute("data-session-row");
        state.selectedSessionId = selectedId;
        await refreshInspector();
        render();
      });
    });

    container.querySelectorAll("[data-copy-ep]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        copyToClipboard(btn.getAttribute("data-copy-ep"), "Endpoint copied");
      });
    });

    container.querySelector("#sess-copy-selected-ep")?.addEventListener("click", () => {
      const selected = sessions.find((s) => s.id === selectedId);
      const ep = selected?.cdp_endpoint || selected?.ws_endpoint;
      if (ep) copyToClipboard(ep, "Endpoint copied");
    });

    const handleStop = async (sid) => {
      try {
        await api.stopSession(sid);
        toast(`Session ${sid} stopped`, "info");
        await refreshSessions();
        await refreshInspector();
        render();
      } catch (err) {
        toast("Failed stopping session", "error", err.message);
      }
    };

    const handleShot = async (sid, fullPage = false) => {
      try {
        const shot = await api.takeScreenshot(sid, fullPage);
        toast("Screenshot captured", "success", shot.filename);
        await refreshInspector();
        render();
      } catch (err) {
        toast("Screenshot failed", "error", err.message);
      }
    };

    const handleRotate = (sid) => {
      showModal({
        title: `Rotate Exit for ${sid}`,
        bodyHtml: `
          <div class="as-stack">
            <label class="vwnr-field">
              <span>Target Country (optional)</span>
              <input type="text" class="vwnr-input" id="modal-rot-country" placeholder="Leave blank for policy auto-pick" />
            </label>
            <label class="vwnr-field">
              <span>Target City (optional)</span>
              <input type="text" class="vwnr-input" id="modal-rot-city" placeholder="Optional city" />
            </label>
            <div class="as-row" style="justify-content:flex-end;">
              <button type="button" class="vwnr-btn" id="modal-rot-cancel">Cancel</button>
              <button type="button" class="vwnr-btn primary" id="modal-rot-go">Rotate Now</button>
            </div>
          </div>
        `,
        onMount: (modal) => {
          modal.querySelector("#modal-rot-cancel")?.addEventListener("click", closeModal);
          modal.querySelector("#modal-rot-go")?.addEventListener("click", async () => {
            const country = modal.querySelector("#modal-rot-country")?.value.trim() || null;
            const city = modal.querySelector("#modal-rot-city")?.value.trim() || null;
            try {
              const rec = await api.rotateSession(sid, { country, city });
              closeModal();
              toast(
                rec.success ? `Rotated to worker #${rec.to_worker}` : "Rotation failed",
                rec.success ? "success" : "error",
                rec.to_ip || rec.error || ""
              );
              await refreshSessions();
              render();
            } catch (err) {
              toast("Exit rotation failed", "error", err.message);
            }
          });
        },
      });
    };

    container.querySelectorAll("[data-sess-stop]").forEach((b) =>
      b.addEventListener("click", () => handleStop(b.getAttribute("data-sess-stop")))
    );
    container.querySelectorAll("[data-sess-shot]").forEach((b) =>
      b.addEventListener("click", () => handleShot(b.getAttribute("data-sess-shot"), false))
    );
    container.querySelectorAll("[data-sess-rotate]").forEach((b) =>
      b.addEventListener("click", () => handleRotate(b.getAttribute("data-sess-rotate")))
    );

    container.querySelector("#insp-stop-btn")?.addEventListener("click", () => selectedId && handleStop(selectedId));
    container.querySelector("#insp-shot-btn")?.addEventListener("click", () => selectedId && handleShot(selectedId, false));
    container.querySelector("#insp-rotate-btn")?.addEventListener("click", () => selectedId && handleRotate(selectedId));

    container.querySelectorAll("[data-insp-tab]").forEach((tabBtn) => {
      tabBtn.addEventListener("click", () => {
        activeTab = tabBtn.getAttribute("data-insp-tab");
        render();
      });
    });

    container.querySelector("#sess-shot-viewport")?.addEventListener("click", () => selectedId && handleShot(selectedId, false));
    container.querySelector("#sess-shot-full")?.addEventListener("click", () => selectedId && handleShot(selectedId, true));

    container.querySelector("#sess-console-level")?.addEventListener("change", (ev) => {
      consoleFilterLevel = ev.target.value;
      const body = container.querySelector("#sess-inspector-body");
      if (body) body.innerHTML = renderInspectorBody();
      bindInspectorFilters();
    });

    bindInspectorFilters();
  }

  function bindInspectorFilters() {
    container.querySelector("#sess-console-search")?.addEventListener("input", (ev) => {
      consoleFilterText = ev.target.value;
      const body = container.querySelector("#sess-inspector-body");
      if (body) {
        body.innerHTML = renderInspectorBody();
        const input = container.querySelector("#sess-console-search");
        if (input) {
          input.focus();
          input.setSelectionRange(input.value.length, input.value.length);
        }
        bindInspectorFilters();
      }
    });

    container.querySelector("#sess-event-kind")?.addEventListener("change", (ev) => {
      eventFilterKind = ev.target.value;
      const body = container.querySelector("#sess-inspector-body");
      if (body) {
        body.innerHTML = renderInspectorBody();
        bindInspectorFilters();
      }
    });

    container.querySelector("#sess-event-search")?.addEventListener("input", (ev) => {
      eventFilterText = ev.target.value;
      const body = container.querySelector("#sess-inspector-body");
      if (body) {
        body.innerHTML = renderInspectorBody();
        const input = container.querySelector("#sess-event-search");
        if (input) {
          input.focus();
          input.setSelectionRange(input.value.length, input.value.length);
        }
        bindInspectorFilters();
      }
    });

    container.querySelectorAll("[data-lightbox-src]").forEach((card) => {
      card.addEventListener("click", () => {
        const src = card.getAttribute("data-lightbox-src");
        const title = card.getAttribute("data-lightbox-title") || "Screenshot";
        showModal({
          title,
          wide: true,
          bodyHtml: `<img class="as-lightbox-img" src="${escapeHtml(src)}" alt="${escapeHtml(title)}" />`,
        });
      });
    });
  }

  const unsub = subscribe((eventName, payload) => {
    if (eventName !== "ws" || !payload) return;
    if (payload.topic === "session") {
      refreshSessions().then(render);
      return;
    }
    if (!selectedId || payload.session_id !== selectedId) return;
    if (payload.topic === "capture.console") {
      consoleEntries.push(payload.data);
      if (activeTab === "console") render();
    } else if (payload.topic === "capture.screenshot") {
      screenshots.push(payload.data);
      if (activeTab === "screenshots") render();
    } else if (payload.topic === "capture.download") {
      downloads.push(payload.data);
      if (activeTab === "downloads") render();
    } else if (payload.topic === "capture.network") {
      networkEvents.push(payload.data);
      if (activeTab === "events") render();
    }
  });

  await refreshSessions();
  await refreshInspector();
  render();

  return () => {
    unsub();
  };
}
