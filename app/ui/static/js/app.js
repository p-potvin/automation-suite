/**
 * Main SPA shell, VaultNoir sprite injection, G+<key> router, WS hub wiring, and topbar status pulse.
 */

import { WsClient, api } from "./api.js";
import { emitState, formatRate, showModal, state, toast } from "./state.js";
import { mountConfigView } from "./views/config_view.js";
import { mountMetricsView } from "./views/metrics_view.js";
import { mountProfilesView } from "./views/profiles_view.js";
import { mountQaRunsView } from "./views/qa_runs_view.js";
import { mountScriptsView } from "./views/scripts_view.js";
import { mountSessionsView } from "./views/sessions_view.js";
import { mountVpnView } from "./views/vpn_view.js";

const VIEWS = {
  config: { label: "Config", mount: mountConfigView },
  sessions: { label: "Sessions", mount: mountSessionsView },
  vpn: { label: "VPN Fleet", mount: mountVpnView },
  scripts: { label: "Scripts", mount: mountScriptsView },
  "qa-runs": { label: "QA Runs", mount: mountQaRunsView },
  profiles: { label: "Profiles", mount: mountProfilesView },
  metrics: { label: "Metrics", mount: mountMetricsView },
};

const SHORTCUT_MAP = {
  c: "config",
  s: "sessions",
  v: "vpn",
  r: "scripts",
  q: "qa-runs",
  p: "profiles",
  m: "metrics",
};

let currentUnmount = null;
let navSeq = 0;
let pendingGKey = false;
let pendingGTimer = null;

async function injectSprite() {
  const host = document.getElementById("vwnr-sprite-host");
  if (!host) return;
  try {
    const res = await fetch("/static/theme/sprite.svg");
    if (res.ok) {
      host.innerHTML = await res.text();
    }
  } catch (err) {
    console.warn("Failed to load SVG sprite:", err);
  }
}

export function applyTheme(theme, accent) {
  const nextTheme = theme === "dark" ? "dark" : "light";
  const allowedAccents = new Set(["red", "sky", "violet", "pink", "amber"]);
  const nextAccent = allowedAccents.has(accent) ? accent : "red";

  state.theme = nextTheme;
  state.accent = nextAccent;
  document.documentElement.setAttribute("data-theme", nextTheme);
  document.documentElement.setAttribute("data-accent", nextAccent);

  const icon = document.getElementById("theme-toggle-icon");
  if (icon) {
    icon.setAttribute("href", nextTheme === "light" ? "#vwnr-moon" : "#vwnr-sun");
  }

  document.querySelectorAll("[data-accent-choice]").forEach((btn) => {
    const isSelected = btn.getAttribute("data-accent-choice") === nextAccent;
    btn.setAttribute("aria-pressed", isSelected ? "true" : "false");
  });
}

function updateTopbarPulse() {
  const activeCount = state.sessions.filter((s) =>
    ["starting", "running", "stopping"].includes(s.status)
  ).length;
  const healthyVpn = state.vpnStatus?.healthy_count ?? state.liveRates.healthyExits ?? 0;
  const totalVpn = state.vpnStatus?.total_count ?? 11;
  const throughput = formatRate((state.liveRates.txPerSec || 0) + (state.liveRates.rxPerSec || 0));

  const navActive = document.getElementById("nav-active-count");
  if (navActive) navActive.textContent = String(activeCount);

  const activeQaCount = state.qaRuns.filter((r) =>
    ["queued", "running", "stopping"].includes(r.status)
  ).length;
  const navQa = document.getElementById("nav-qa-count");
  if (navQa) navQa.textContent = String(activeQaCount);

  const navVpn = document.getElementById("nav-vpn-count");
  if (navVpn) navVpn.textContent = `${healthyVpn}/${totalVpn}`;

  const pulseActive = document.getElementById("pulse-active");
  if (pulseActive) pulseActive.textContent = String(activeCount);

  const pulseVpn = document.getElementById("pulse-vpn");
  if (pulseVpn) pulseVpn.textContent = `${healthyVpn}/${totalVpn}`;

  const pulseRate = document.getElementById("pulse-rate");
  if (pulseRate) pulseRate.textContent = throughput;

  const dot = document.getElementById("ws-status-dot");
  if (dot) {
    dot.className = state.wsConnected
      ? activeCount > 0
        ? "vwnr-dot success"
        : "vwnr-dot"
      : "vwnr-dot off";
  }
}

export async function navigateTo(viewName) {
  const seq = ++navSeq;
  const key = VIEWS[viewName] ? viewName : "config";
  if (window.location.hash !== `#${key}`) {
    window.history.replaceState(null, "", `#${key}`);
  }
  state.currentView = key;

  document.querySelectorAll(".vwnr-nav a[data-view]").forEach((link) => {
    if (link.getAttribute("data-view") === key) {
      link.setAttribute("aria-current", "page");
      link.classList.add("on");
    } else {
      link.removeAttribute("aria-current");
      link.classList.remove("on");
    }
  });

  if (typeof currentUnmount === "function") {
    try {
      currentUnmount();
    } catch {
      // ignore cleanup error
    }
    currentUnmount = null;
  }

  const main = document.getElementById("app-main");
  if (!main) return;
  main.innerHTML = "";

  const stage = document.createElement("div");
  stage.style.display = "contents";
  let unmount = null;
  try {
    unmount = await VIEWS[key].mount(stage, { navigateTo });
  } catch (err) {
    if (seq === navSeq) {
      throw err;
    }
    return;
  }

  if (seq !== navSeq) {
    if (typeof unmount === "function") {
      try {
        unmount();
      } catch {
        // ignore stale unmount error
      }
    }
    stage.innerHTML = "";
    return;
  }

  main.replaceChildren(stage);
  currentUnmount = typeof unmount === "function" ? unmount : null;
}

function showKeyboardShortcutsModal() {
  showModal({
    title: "Keyboard Shortcuts",
    bodyHtml: `
      <div class="vwnr-keysheet">
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">C</kbd></span><span>Go to Config & Launcher</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">S</kbd></span><span>Go to Sessions & Capture</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">V</kbd></span><span>Go to PrivadoVPN Fleet</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">R</kbd></span><span>Go to Scripts & Codegen</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">Q</kbd></span><span>Go to QA Automation Runs</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">P</kbd></span><span>Go to Profiles & Cookies</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">G</kbd><kbd class="vwnr-kbd">M</kbd></span><span>Go to Metrics & KPIs</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">?</kbd></span><span>Open this shortcuts reference</span>
        <span class="vwnr-keys"><kbd class="vwnr-kbd">Esc</kbd></span><span>Close open modal / lightbox</span>
      </div>
    `,
  });
}

function bindGlobalShortcuts() {
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      const modalRoot = document.getElementById("app-modal-root");
      if (modalRoot && modalRoot.innerHTML.trim()) {
        modalRoot.innerHTML = "";
        return;
      }
    }

    const tag = (ev.target?.tagName || "").toLowerCase();
    const isEditable =
      tag === "input" ||
      tag === "textarea" ||
      tag === "select" ||
      ev.target?.isContentEditable;
    if (isEditable || ev.ctrlKey || ev.metaKey || ev.altKey) {
      return;
    }

    const lower = ev.key.toLowerCase();
    if (ev.key === "?") {
      ev.preventDefault();
      showKeyboardShortcutsModal();
      return;
    }

    if (pendingGKey) {
      pendingGKey = false;
      clearTimeout(pendingGTimer);
      const targetView = SHORTCUT_MAP[lower];
      if (targetView) {
        ev.preventDefault();
        navigateTo(targetView);
      }
      return;
    }

    if (lower === "g") {
      pendingGKey = true;
      clearTimeout(pendingGTimer);
      pendingGTimer = setTimeout(() => {
        pendingGKey = false;
      }, 900);
    }
  });
}

function handleWsEnvelope(envelope) {
  if (!envelope || !envelope.topic) return;

  if (envelope.topic === "metrics" && envelope.type === "metrics.tick") {
    const d = envelope.data || {};
    state.liveRates = {
      txPerSec: Number(d.bytes_per_sec_tx || 0),
      rxPerSec: Number(d.bytes_per_sec_rx || 0),
      activeSessions: Number(d.active_sessions || 0),
      healthyExits: Number(d.healthy_exits || 0),
    };
    updateTopbarPulse();
  } else if (envelope.topic === "session") {
    if (envelope.type === "session.started" || envelope.type === "session.stopped" || envelope.type === "session.updated") {
      const s = envelope.data;
      if (s && s.id) {
        const idx = state.sessions.findIndex((item) => item.id === s.id);
        if (idx >= 0) state.sessions[idx] = s;
        else state.sessions.unshift(s);
        updateTopbarPulse();
      }
    }
  } else if (envelope.topic === "vpn" && envelope.type === "vpn.rotated") {
    const rec = envelope.data;
    if (rec && rec.id) {
      state.vpnRotations.unshift(rec);
      if (state.vpnRotations.length > 200) state.vpnRotations.length = 200;
      toast(
        rec.success ? `VPN rotated to ${rec.country || "exit"} (${rec.to_ip || "?"})` : "VPN rotation failed",
        rec.success ? "success" : "error",
        rec.error || ""
      );
    }
  } else if (envelope.topic === "codegen" && envelope.type === "codegen.output") {
    const line = envelope.data?.line;
    if (line) {
      state.codegenLogs.push(`[${envelope.data.stream || "out"}] ${line}`);
      if (state.codegenLogs.length > 500) state.codegenLogs.shift();
    }
  } else if (envelope.topic === "codegen" && envelope.type === "codegen.finished") {
    state.codegenStatus = envelope.data || state.codegenStatus;
    toast("Codegen recorder finished", "info", state.codegenStatus?.output_name || "");
  } else if (envelope.topic === "qa_run") {
    const d = envelope.data || {};
    const rid = d.run_id || d.id;
    if (envelope.type === "qa_run.log" && rid) {
      if (!Array.isArray(state.qaLogs[rid])) state.qaLogs[rid] = [];
      state.qaLogs[rid].push(d);
      if (state.qaLogs[rid].length > 500) state.qaLogs[rid].shift();
    } else if (rid && d.kind) {
      const idx = state.qaRuns.findIndex((item) => item.id === rid);
      if (idx >= 0) state.qaRuns[idx] = d;
      else state.qaRuns.unshift(d);
      updateTopbarPulse();
      if (envelope.type === "qa_run.completed") {
        toast(`QA Run ${d.status}: ${d.label || rid}`, d.status === "completed" ? "success" : "info");
      } else if (envelope.type === "qa_run.failed") {
        toast(`QA Run failed: ${d.label || rid}`, "error", d.error_message || "");
      }
    }
  }

  emitState("ws", envelope);
}

async function bootstrap() {
  await injectSprite();
  applyTheme("light", "red");

  // Bind topbar controls
  document.querySelectorAll(".vwnr-nav a[data-view]").forEach((link) => {
    link.addEventListener("click", (ev) => {
      ev.preventDefault();
      navigateTo(link.getAttribute("data-view"));
    });
  });

  document.querySelectorAll("[data-accent-choice]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const accent = btn.getAttribute("data-accent-choice");
      applyTheme(state.theme, accent);
      if (state.config?.ui) {
        try {
          state.config = await api.updateConfig({ ui: { ...state.config.ui, accent } });
        } catch {
          // non-fatal
        }
      }
    });
  });

  document.getElementById("theme-toggle-btn")?.addEventListener("click", async () => {
    const nextTheme = state.theme === "light" ? "dark" : "light";
    applyTheme(nextTheme, state.accent);
    if (state.config?.ui) {
      try {
        state.config = await api.updateConfig({ ui: { ...state.config.ui, theme: nextTheme } });
      } catch {
        // non-fatal
      }
    }
  });

  document.getElementById("keys-help-btn")?.addEventListener("click", showKeyboardShortcutsModal);
  bindGlobalShortcuts();

  // Initial state hydration
  try {
    const [cfg, sessions, vpnStatus] = await Promise.all([
      api.getConfig().catch(() => null),
      api.listSessions(100).catch(() => []),
      api.getVpnStatus(false).catch(() => null),
    ]);
    if (cfg) {
      state.config = cfg;
      state.presets = cfg.presets || {};
      applyTheme(cfg.ui?.theme || "light", cfg.ui?.accent || "red");
    }
    state.sessions = Array.isArray(sessions) ? sessions : [];
    state.vpnStatus = vpnStatus;
    updateTopbarPulse();
  } catch (err) {
    console.warn("Initial hydration warning:", err);
  }

  // Start WebSocket client
  const wsClient = new WsClient(handleWsEnvelope, (connected) => {
    state.wsConnected = connected;
    updateTopbarPulse();
  });
  wsClient.connect();

  // Periodic lightweight pulse sync
  setInterval(async () => {
    try {
      const [sessions, vpnStatus] = await Promise.all([
        api.listSessions(50).catch(() => null),
        api.getVpnStatus(false).catch(() => null),
      ]);
      if (Array.isArray(sessions)) state.sessions = sessions;
      if (vpnStatus) state.vpnStatus = vpnStatus;
      updateTopbarPulse();
      emitState("poll");
    } catch {
      // ignore poll failure
    }
  }, 8000);

  // Route initial view from URL hash
  const hashView = window.location.hash.replace(/^#/, "");
  await navigateTo(VIEWS[hashView] ? hashView : "config");
}

window.addEventListener("hashchange", () => {
  const hashView = window.location.hash.replace(/^#/, "");
  if (VIEWS[hashView] && hashView !== state.currentView) {
    navigateTo(hashView);
  }
});

bootstrap();
