/**
 * Shared reactive state store, VaultNoir UI helpers, and human-readable formatters.
 */

const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export const state = {
  currentView: "config",
  theme: "light",
  accent: "red",
  wsConnected: false,

  config: null,
  presets: {},
  sessions: [],
  selectedSessionId: null,

  vpnStatus: null,
  vpnCatalog: [],
  vpnRotations: [],

  scripts: [],
  selectedScriptName: null,
  codegenStatus: null,
  codegenLogs: [],

  qaPresets: [],
  qaTargets: null,
  qaRuns: [],
  selectedQaRunId: null,
  qaLogs: {},

  profiles: [],
  cookiePools: [],
  selectedProfileId: null,

  metricsWindow: "15m",
  metricsSummary: null,
  metricsSamples: [],

  liveRates: {
    txPerSec: 0,
    rxPerSec: 0,
    activeSessions: 0,
    healthyExits: 0,
  },
};

const listeners = new Set();

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function emitState(eventName, payload = null) {
  for (const fn of listeners) {
    try {
      fn(eventName, payload, state);
    } catch (err) {
      console.error("State subscriber error:", err);
    }
  }
}

/**
 * Format epoch seconds (or ms) strictly as "DDD, dd MMM YYYY HH:mm" (no raw Unix epochs).
 */
export function formatTimestamp(ts) {
  if (ts === null || ts === undefined || ts === "" || Number.isNaN(Number(ts))) {
    return "—";
  }
  const num = Number(ts);
  const ms = num > 1e12 ? num : num * 1000;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "—";
  const ddd = DAYS[d.getDay()];
  const dd = String(d.getDate()).padStart(2, "0");
  const mmm = MONTHS[d.getMonth()];
  const yyyy = d.getFullYear();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${ddd}, ${dd} ${mmm} ${yyyy} ${hh}:${mm}`;
}

export function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatRate(bytesPerSec) {
  const n = Number(bytesPerSec || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B/s";
  if (n < 1024) return `${Math.round(n)} B/s`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB/s`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB/s`;
}

export function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function toast(message, kind = "info", detail = "") {
  const container = document.getElementById("app-toasts");
  if (!container) return;

  const el = document.createElement("div");
  el.className = `vwnr-toast ${kind}`;
  const iconName =
    kind === "error" ? "vwnr-alert" : kind === "success" ? "vwnr-check" : "vwnr-info";
  el.innerHTML = `
    <svg width="18" height="18" aria-hidden="true"><use href="#${iconName}" /></svg>
    <div style="flex:1;min-width:0;">
      <div>${escapeHtml(message)}</div>
      ${detail ? `<div class="vwnr-small vwnr-muted vwnr-mono">${escapeHtml(detail)}</div>` : ""}
    </div>
    <button type="button" class="vwnr-icon-btn sm" aria-label="Dismiss">
      <svg width="14" height="14"><use href="#vwnr-x" /></svg>
    </button>
  `;
  const dismissBtn = el.querySelector("button");
  dismissBtn?.addEventListener("click", () => el.remove());
  container.appendChild(el);
  setTimeout(() => {
    if (el.isConnected) el.remove();
  }, 5200);
}

export function closeModal() {
  const root = document.getElementById("app-modal-root");
  if (root) root.innerHTML = "";
}

export function showModal({ title, bodyHtml, wide = false, onMount = null }) {
  const root = document.getElementById("app-modal-root");
  if (!root) return;

  root.innerHTML = `
    <div class="vwnr-modal-scrim" role="dialog" aria-modal="true" aria-label="${escapeHtml(title)}">
      <div class="vwnr-modal ${wide ? "as-modal-wide" : ""}">
        <div class="as-panel-head">
          <h3>${escapeHtml(title)}</h3>
          <button type="button" class="vwnr-icon-btn sm" data-modal-close aria-label="Close modal">
            <svg width="16" height="16"><use href="#vwnr-x" /></svg>
          </button>
        </div>
        <div class="as-modal-body">${bodyHtml}</div>
      </div>
    </div>
  `;

  const scrim = root.querySelector(".vwnr-modal-scrim");
  scrim?.addEventListener("click", (ev) => {
    if (ev.target === scrim) closeModal();
  });
  root.querySelector("[data-modal-close]")?.addEventListener("click", closeModal);
  if (typeof onMount === "function") {
    onMount(root.querySelector(".vwnr-modal"), closeModal);
  }
}

export async function copyToClipboard(text, label = "Copied to clipboard") {
  try {
    await navigator.clipboard.writeText(String(text));
    toast(label, "success");
  } catch {
    toast("Clipboard copy unavailable", "error");
  }
}
