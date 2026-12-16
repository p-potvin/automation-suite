/**
 * Typed REST and WebSocket client for the automation-suite operational API.
 */

export class ApiError extends Error {
  constructor(status, message, detail = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function requestJson(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  let body = options.body;
  if (body !== undefined && body !== null && typeof body === "object" && !(body instanceof FormData)) {
    headers["Content-Type"] = headers["Content-Type"] || "application/json";
    body = JSON.stringify(body);
  }

  const res = await fetch(url, { ...options, headers, body });
  const contentType = (res.headers.get("content-type") || "").toLowerCase();

  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    let detail = null;
    try {
      if (contentType.includes("application/json")) {
        const payload = await res.json();
        detail = payload.detail ?? payload;
        if (typeof payload.detail === "string") {
          message = payload.detail;
        } else if (payload.detail && typeof payload.detail === "object") {
          message = JSON.stringify(payload.detail);
        }
      } else {
        const text = await res.text();
        if (text) message = text;
      }
    } catch {
      // ignore parse failure
    }
    throw new ApiError(res.status, message, detail);
  }

  if (res.status === 204) return null;
  if (contentType.includes("application/json")) {
    return res.json();
  }
  return res.text();
}

export const api = {
  // Health
  health: () => requestJson("/api/health"),

  // Config
  getConfig: () => requestJson("/api/config"),
  updateConfig: (payload) => requestJson("/api/config", { method: "PUT", body: payload }),
  listPresets: () => requestJson("/api/config/presets"),
  managePreset: (payload) => requestJson("/api/config/presets", { method: "POST", body: payload }),
  resetConfig: () => requestJson("/api/config/reset", { method: "POST" }),
  exportConfigYaml: () => requestJson("/api/config/export-yaml"),
  importConfigYaml: (yamlText) =>
    requestJson("/api/config/import-yaml", {
      method: "POST",
      headers: { "Content-Type": "application/x-yaml" },
      body: yamlText,
    }),

  // Sessions & Capture
  listSessions: (limit = 100) => requestJson(`/api/sessions?limit=${encodeURIComponent(limit)}`),
  launchSession: (payload = {}) =>
    requestJson("/api/sessions/launch", { method: "POST", body: payload }),
  getSession: (id) => requestJson(`/api/sessions/${encodeURIComponent(id)}`),
  stopSession: (id) => requestJson(`/api/sessions/${encodeURIComponent(id)}/stop`, { method: "POST" }),
  rotateSession: (id, payload = {}) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/rotate`, { method: "POST", body: payload }),
  takeScreenshot: (id, fullPage = false) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/screenshot`, {
      method: "POST",
      body: { full_page: Boolean(fullPage) },
    }),
  getSessionConsole: (id, limit = 500) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/console?limit=${encodeURIComponent(limit)}`),
  getSessionNetwork: (id, limit = 500) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/network?limit=${encodeURIComponent(limit)}`),
  getSessionEvents: (id, limit = 500) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/events?limit=${encodeURIComponent(limit)}`),
  getSessionScreenshots: (id) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/screenshots`),
  getSessionDownloads: (id) =>
    requestJson(`/api/sessions/${encodeURIComponent(id)}/downloads`),
  artifactUrl: (sessionId, kind, filename) =>
    `/api/artifacts/file?session_id=${encodeURIComponent(sessionId)}&kind=${encodeURIComponent(kind)}&filename=${encodeURIComponent(filename)}`,

  // VPN Fleet & Rotation
  getVpnStatus: (probe = false) => requestJson(`/api/vpn/status?probe=${probe ? "true" : "false"}`),
  getVpnCatalog: (refresh = false) => requestJson(`/api/vpn/catalog?refresh=${refresh ? "true" : "false"}`),
  startVpnFleet: (payload = {}) => requestJson("/api/vpn/start", { method: "POST", body: payload }),
  stopVpnFleet: () => requestJson("/api/vpn/stop", { method: "POST" }),
  repairVpnFleet: () => requestJson("/api/vpn/repair", { method: "POST" }),
  probeVpnWorkers: (workerIndex = null) =>
    requestJson("/api/vpn/probe", {
      method: "POST",
      body: workerIndex !== null && workerIndex !== undefined ? { worker_index: Number(workerIndex) } : {},
    }),
  rotateVpnExit: (payload = {}, asyncMode = false) =>
    requestJson(`/api/vpn/rotate?async=${asyncMode ? "true" : "false"}`, {
      method: "POST",
      body: payload,
    }),
  updateRotatorConfig: (payload) =>
    requestJson("/api/vpn/rotator-config", { method: "PUT", body: payload }),
  updateRotationPolicy: (policy) =>
    requestJson("/api/vpn/policies", { method: "PUT", body: policy }),
  getVpnRotations: (limit = 100) => requestJson(`/api/vpn/rotations?limit=${encodeURIComponent(limit)}`),
  getVpnJobStatus: (jobId) => requestJson(`/api/vpn/jobs/${encodeURIComponent(jobId)}`),

  // Scripts & Codegen
  listScripts: () => requestJson("/api/scripts"),
  getScript: (name) => requestJson(`/api/scripts/${encodeURIComponent(name)}`),
  saveScript: (payload) => requestJson("/api/scripts", { method: "PUT", body: payload }),
  deleteScript: (name) => requestJson(`/api/scripts/${encodeURIComponent(name)}`, { method: "DELETE" }),
  runScript: (payload) => requestJson("/api/scripts/run", { method: "POST", body: payload }),
  getCodegenStatus: () => requestJson("/api/codegen/status"),
  startCodegen: (payload) => requestJson("/api/codegen/start", { method: "POST", body: payload }),
  stopCodegen: () => requestJson("/api/codegen/stop", { method: "POST" }),

  // QA Automation Runs
  listQaPresets: () => requestJson("/api/qa-runs/presets"),
  getQaTargets: () => requestJson("/api/qa-runs/targets"),
  updateQaTargets: (payload) => requestJson("/api/qa-runs/targets", { method: "PUT", body: payload }),
  listQaRuns: (limit = 50) => requestJson(`/api/qa-runs?limit=${encodeURIComponent(limit)}`),
  startQaRun: (payload) => requestJson("/api/qa-runs/start", { method: "POST", body: payload }),
  getQaRun: (runId) => requestJson(`/api/qa-runs/${encodeURIComponent(runId)}`),
  stopQaRun: (runId) => requestJson(`/api/qa-runs/${encodeURIComponent(runId)}/stop`, { method: "POST" }),
  deleteQaRun: (runId) => requestJson(`/api/qa-runs/${encodeURIComponent(runId)}`, { method: "DELETE" }),
  getQaRunLogs: (runId, limit = 500) =>
    requestJson(`/api/qa-runs/${encodeURIComponent(runId)}/logs?limit=${encodeURIComponent(limit)}`),
  listQaRunArtifacts: (runId) =>
    requestJson(`/api/qa-runs/${encodeURIComponent(runId)}/artifacts`),
  qaRunArtifactUrl: (runId, relPath) =>
    `/api/qa-runs/${encodeURIComponent(runId)}/artifacts/${relPath.split("/").map(encodeURIComponent).join("/")}`,

  // Profiles & Cookies
  listProfiles: () => requestJson("/api/profiles"),
  createProfile: (payload) => requestJson("/api/profiles", { method: "POST", body: payload }),
  updateProfile: (id, payload) =>
    requestJson(`/api/profiles/${encodeURIComponent(id)}`, { method: "PATCH", body: payload }),
  cloneProfile: (id, name) =>
    requestJson(`/api/profiles/${encodeURIComponent(id)}/clone`, { method: "POST", body: { name } }),
  deleteProfile: (id) =>
    requestJson(`/api/profiles/${encodeURIComponent(id)}`, { method: "DELETE" }),
  importFirefoxProfile: (payload) =>
    requestJson("/api/profiles/import-firefox", { method: "POST", body: payload }),
  attachSharedPool: (profileId, poolId) =>
    requestJson(`/api/profiles/${encodeURIComponent(profileId)}/pools/${encodeURIComponent(poolId)}`, {
      method: "POST",
    }),
  detachSharedPool: (profileId, poolId) =>
    requestJson(`/api/profiles/${encodeURIComponent(profileId)}/pools/${encodeURIComponent(poolId)}`, {
      method: "DELETE",
    }),
  listCookies: ({ profileId = null, poolId = null, domain = null, unmask = false } = {}) => {
    const params = new URLSearchParams();
    if (profileId) params.set("profile_id", profileId);
    if (poolId) params.set("pool_id", poolId);
    if (domain) params.set("domain", domain);
    params.set("unmask", unmask ? "true" : "false");
    return requestJson(`/api/cookies?${params.toString()}`);
  },
  upsertCookie: (payload, unmask = false) =>
    requestJson(`/api/cookies?unmask=${unmask ? "true" : "false"}`, { method: "PUT", body: payload }),
  deleteCookie: (cookieId) =>
    requestJson(`/api/cookies/${encodeURIComponent(cookieId)}`, { method: "DELETE" }),
  promoteCookie: (cookieId, poolId, removeSource = false, unmask = false) =>
    requestJson(`/api/cookies/${encodeURIComponent(cookieId)}/promote?unmask=${unmask ? "true" : "false"}`, {
      method: "POST",
      body: { pool_id: poolId, remove_source: removeSource },
    }),
  copyCookie: (cookieId, profileId, unmask = false) =>
    requestJson(`/api/cookies/${encodeURIComponent(cookieId)}/copy?unmask=${unmask ? "true" : "false"}`, {
      method: "POST",
      body: { profile_id: profileId },
    }),
  importCookies: (payload) => requestJson("/api/cookies/import", { method: "POST", body: payload }),
  exportCookies: ({ profileId = null, poolId = null } = {}) => {
    const params = new URLSearchParams();
    if (profileId) params.set("profile_id", profileId);
    if (poolId) params.set("pool_id", poolId);
    return requestJson(`/api/cookies/export?${params.toString()}`);
  },
  listCookiePools: () => requestJson("/api/cookie-pools"),
  createCookiePool: (payload) => requestJson("/api/cookie-pools", { method: "POST", body: payload }),
  deleteCookiePool: (poolId) =>
    requestJson(`/api/cookie-pools/${encodeURIComponent(poolId)}`, { method: "DELETE" }),

  // Metrics
  getMetricsSummary: (window = "15m") =>
    requestJson(`/api/metrics/summary?window=${encodeURIComponent(window)}`),
  getMetricsTimeseries: (window = "15m") =>
    requestJson(`/api/metrics/timeseries?window=${encodeURIComponent(window)}`),
  getMetricsRotations: (limit = 100) =>
    requestJson(`/api/metrics/rotations?limit=${encodeURIComponent(limit)}`),
  metricsExportUrl: (window = "15m", format = "json") =>
    `/api/metrics/export?window=${encodeURIComponent(window)}&format=${encodeURIComponent(format)}`,
};

export class WsClient {
  constructor(onEnvelope, onStatusChange) {
    this.onEnvelope = onEnvelope;
    this.onStatusChange = onStatusChange;
    this.ws = null;
    this.closed = false;
    this.reconnectTimer = null;
    this.pingTimer = null;
  }

  connect() {
    if (this.closed) return;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/ws`;
    try {
      this.ws = new WebSocket(url);
    } catch {
      this._scheduleReconnect();
      return;
    }

    this.ws.addEventListener("open", () => {
      this.onStatusChange?.(true);
      if (this.pingTimer) clearInterval(this.pingTimer);
      this.pingTimer = setInterval(() => {
        if (this.ws && this.ws.readyState === WebSocket.OPEN) {
          this.ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 20000);
    });

    this.ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg && msg.type !== "pong") {
          this.onEnvelope?.(msg);
        }
      } catch {
        // ignore non-json frames
      }
    });

    this.ws.addEventListener("close", () => {
      this.onStatusChange?.(false);
      if (this.pingTimer) {
        clearInterval(this.pingTimer);
        this.pingTimer = null;
      }
      this._scheduleReconnect();
    });

    this.ws.addEventListener("error", () => {
      this.onStatusChange?.(false);
    });
  }

  _scheduleReconnect() {
    if (this.closed || this.reconnectTimer) return;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, 2500);
  }

  close() {
    this.closed = true;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.pingTimer) clearInterval(this.pingTimer);
    try {
      this.ws?.close();
    } catch {
      // ignore
    }
  }
}
