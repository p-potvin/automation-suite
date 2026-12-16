/**
 * View 6: Metrics & KPIs Over Time (G+M)
 * Time window selector, auto-refresh, JSON/CSV exports, KPI summary cards,
 * 4 VaultNoir Canvas time-series charts, and filterable Rotation History table.
 */

import { api } from "../api.js";
import { drawLineChart, unregisterChartsIn } from "../charts.js";
import {
  escapeHtml,
  formatBytes,
  formatRate,
  formatTimestamp,
  state,
  subscribe,
  toast,
} from "../state.js";

const WINDOWS = ["5m", "15m", "1h", "6h", "24h", "7d"];

export async function mountMetricsView(container) {
  let windowName = state.metricsWindow || "15m";
  let autoRefresh = true;
  let summary = null;
  let samples = [];
  let rotations = [];
  let rotationFilter = "";
  let refreshTimer = null;

  async function loadData() {
    try {
      const [sumRes, tsRes, rotRes] = await Promise.all([
        api.getMetricsSummary(windowName),
        api.getMetricsTimeseries(windowName),
        api.getMetricsRotations(150),
      ]);
      summary = sumRes;
      samples = Array.isArray(tsRes) ? tsRes : [];
      rotations = Array.isArray(rotRes) ? rotRes : [];
      state.metricsSummary = summary;
      state.metricsSamples = samples;
    } catch (err) {
      toast("Failed loading metrics", "error", err.message);
    }
  }

  function drawAllCharts() {
    const c1 = container.querySelector("#chart-throughput");
    const c2 = container.querySelector("#chart-requests");
    const c3 = container.querySelector("#chart-latency");
    const c4 = container.querySelector("#chart-health");

    drawLineChart(c1, {
      samples,
      formatY: (v) => formatRate(v),
      series: [
        { tokenKey: "cat1", accessor: (s) => s.bytes_per_sec_rx || 0, fill: true },
        { tokenKey: "cat2", accessor: (s) => s.bytes_per_sec_tx || 0, fill: false },
      ],
    });

    drawLineChart(c2, {
      samples,
      formatY: (v) => String(Math.round(v)),
      series: [
        { tokenKey: "cat2", accessor: (s) => s.requests_delta || 0, fill: true },
        { tokenKey: "cat5", accessor: (s) => s.blocks_delta || 0, fill: false },
        { tokenKey: "cat1", accessor: (s) => s.errors_delta || 0, fill: false },
      ],
    });

    drawLineChart(c3, {
      samples,
      formatY: (v) => `${Math.round(v)} ms`,
      series: [
        { tokenKey: "cat3", accessor: (s) => s.avg_latency_ms || 0, fill: true },
        { tokenKey: "cat4", accessor: (s) => s.p95_latency_ms || 0, fill: false },
      ],
    });

    drawLineChart(c4, {
      samples,
      formatY: (v) => String(Math.round(v)),
      series: [
        { tokenKey: "cat2", accessor: (s) => s.healthy_exits || 0, fill: true },
        { tokenKey: "cat1", accessor: (s) => s.active_sessions || 0, fill: false },
      ],
    });
  }

  function renderRotationsTable() {
    const q = rotationFilter.trim().toLowerCase();
    const filtered = rotations.filter((r) => {
      if (!q) return true;
      return `${r.trigger} ${r.country || ""} ${r.city || ""} ${r.from_ip || ""} ${r.to_ip || ""} ${r.session_id || ""}`
        .toLowerCase()
        .includes(q);
    });

    if (!filtered.length) {
      return `<div class="vwnr-empty"><p>No rotation events match the current filter.</p></div>`;
    }

    return `
      <div class="as-table-wrap as-scroll-box">
        <table class="vwnr-table">
          <thead>
            <tr>
              <th>Timestamp</th>
              <th>Trigger</th>
              <th>Session</th>
              <th>Worker</th>
              <th>From IP</th>
              <th>To IP</th>
              <th>Location</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            ${filtered
              .map(
                (r) => `
                  <tr>
                    <td class="vwnr-mono">${escapeHtml(formatTimestamp(r.ts))}</td>
                    <td><span class="vwnr-badge">${escapeHtml(r.trigger)}</span></td>
                    <td class="vwnr-mono">${escapeHtml(r.session_id || "—")}</td>
                    <td class="vwnr-mono">${r.from_worker ?? "—"} → ${r.to_worker ?? "—"}</td>
                    <td class="vwnr-mono">${escapeHtml(r.from_ip || "—")}</td>
                    <td class="vwnr-mono">${escapeHtml(r.to_ip || "—")}</td>
                    <td>${escapeHtml([r.country, r.city].filter(Boolean).join(" / ") || "—")}</td>
                    <td><span class="vwnr-badge ${r.success ? "success" : "danger"}">${r.success ? "ok" : escapeHtml(r.error || "failed")}</span></td>
                  </tr>
                `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  function render() {
    unregisterChartsIn(container);
    const s = summary || {
      bytes_per_sec_tx: 0,
      bytes_per_sec_rx: 0,
      bytes_tx_total: 0,
      bytes_rx_total: 0,
      requests_total: 0,
      errors_total: 0,
      blocks_total: 0,
      error_rate: 0,
      avg_latency_ms: 0,
      p95_latency_ms: 0,
      active_sessions: 0,
      healthy_exits: 0,
      rotations_total: 0,
    };

    const errPct = `${((Number(s.error_rate || 0)) * 100).toFixed(1)}%`;

    container.innerHTML = `
      <section class="as-view-header">
        <div class="as-view-title">
          <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-chart" /></svg>
          <div>
            <h1>Operational Metrics & KPIs</h1>
            <div class="vwnr-small vwnr-muted">Bandwidth throughput, cumulative totals, latency percentiles, fleet health, and exit rotation audit</div>
          </div>
        </div>
        <div class="as-actions">
          <div class="vwnr-seg" role="group" aria-label="Time window">
            ${WINDOWS.map(
              (w) =>
                `<button type="button" class="vwnr-chip ${w === windowName ? "on" : ""}" data-win="${w}">${w}</button>`
            ).join("")}
          </div>
          <button type="button" class="vwnr-btn sm ${autoRefresh ? "on" : ""}" id="met-auto-btn">Auto-Refresh: ${autoRefresh ? "ON" : "OFF"}</button>
          <a class="vwnr-btn sm" href="${api.metricsExportUrl(windowName, "json")}" download>Export JSON</a>
          <a class="vwnr-btn sm" href="${api.metricsExportUrl(windowName, "csv")}" download>Export CSV</a>
        </div>
      </section>

      <dl class="as-kpi-grid">
        <div class="as-kpi-card">
          <dt>Download Speed (RX)</dt>
          <dd>${escapeHtml(formatRate(s.bytes_per_sec_rx))}</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Upload Speed (TX)</dt>
          <dd>${escapeHtml(formatRate(s.bytes_per_sec_tx))}</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Total RX / TX</dt>
          <dd>${escapeHtml(formatBytes(s.bytes_rx_total))} / ${escapeHtml(formatBytes(s.bytes_tx_total))}</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Requests / Errors</dt>
          <dd>${Number(s.requests_total || 0)} / ${Number(s.errors_total || 0)} (${errPct})</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Blocks (403/429)</dt>
          <dd>${Number(s.blocks_total || 0)}</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Avg / P95 Latency</dt>
          <dd>${Math.round(s.avg_latency_ms || 0)} / ${Math.round(s.p95_latency_ms || 0)} ms</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Active Sessions</dt>
          <dd>${Number(s.active_sessions || 0)}</dd>
        </div>
        <div class="as-kpi-card">
          <dt>Healthy Exits / Rotations</dt>
          <dd>${Number(s.healthy_exits || 0)} / ${Number(s.rotations_total || 0)}</dd>
        </div>
      </dl>

      <div class="as-grid-2">
        <section class="as-chart-card">
          <div class="as-row-between">
            <h3>Bandwidth Throughput</h3>
            <div class="as-chart-legend">
              <span class="as-legend-item"><span class="as-legend-dot cat-1"></span>RX/s</span>
              <span class="as-legend-item"><span class="as-legend-dot cat-2"></span>TX/s</span>
            </div>
          </div>
          <div class="as-canvas-wrap"><canvas id="chart-throughput"></canvas></div>
        </section>

        <section class="as-chart-card">
          <div class="as-row-between">
            <h3>Requests, Blocks & Errors</h3>
            <div class="as-chart-legend">
              <span class="as-legend-item"><span class="as-legend-dot cat-2"></span>Requests</span>
              <span class="as-legend-item"><span class="as-legend-dot cat5 cat-5"></span>Blocks</span>
              <span class="as-legend-item"><span class="as-legend-dot cat-1"></span>Errors</span>
            </div>
          </div>
          <div class="as-canvas-wrap"><canvas id="chart-requests"></canvas></div>
        </section>

        <section class="as-chart-card">
          <div class="as-row-between">
            <h3>Response Latency (ms)</h3>
            <div class="as-chart-legend">
              <span class="as-legend-item"><span class="as-legend-dot cat-3"></span>Avg ms</span>
              <span class="as-legend-item"><span class="as-legend-dot cat-4"></span>P95 ms</span>
            </div>
          </div>
          <div class="as-canvas-wrap"><canvas id="chart-latency"></canvas></div>
        </section>

        <section class="as-chart-card">
          <div class="as-row-between">
            <h3>Sessions & Healthy VPN Exits</h3>
            <div class="as-chart-legend">
              <span class="as-legend-item"><span class="as-legend-dot cat-2"></span>Healthy Exits</span>
              <span class="as-legend-item"><span class="as-legend-dot cat-1"></span>Active Sessions</span>
            </div>
          </div>
          <div class="as-canvas-wrap"><canvas id="chart-health"></canvas></div>
        </section>
      </div>

      <section class="vwnr-panel as-stack">
        <div class="as-panel-head">
          <h3>Rotation Audit History (${rotations.length})</h3>
          <input type="search" class="vwnr-input" id="met-rot-filter" placeholder="Filter by trigger, country, IP..." value="${escapeHtml(rotationFilter)}" style="width:260px;" />
        </div>
        <div id="met-rot-wrap">${renderRotationsTable()}</div>
      </section>
    `;

    drawAllCharts();
    bindEvents();
  }

  function bindEvents() {
    container.querySelectorAll("[data-win]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        windowName = btn.getAttribute("data-win");
        state.metricsWindow = windowName;
        await loadData();
        render();
      });
    });

    container.querySelector("#met-auto-btn")?.addEventListener("click", () => {
      autoRefresh = !autoRefresh;
      render();
    });

    container.querySelector("#met-rot-filter")?.addEventListener("input", (ev) => {
      rotationFilter = ev.target.value;
      const wrap = container.querySelector("#met-rot-wrap");
      if (wrap) wrap.innerHTML = renderRotationsTable();
    });
  }

  const unsub = subscribe((eventName, payload) => {
    if (!autoRefresh || eventName !== "ws" || !payload) return;
    if (payload.topic === "metrics" && payload.type === "metrics.tick" && payload.data) {
      samples.push(payload.data);
      if (samples.length > 600) samples.shift();
      drawAllCharts();
    } else if (payload.topic === "vpn" && payload.type === "vpn.rotated") {
      loadData().then(render);
    }
  });

  refreshTimer = setInterval(async () => {
    if (!autoRefresh) return;
    await loadData();
    render();
  }, 5000);

  await loadData();
  render();

  return () => {
    unsub();
    if (refreshTimer) clearInterval(refreshTimer);
    unregisterChartsIn(container);
  };
}
