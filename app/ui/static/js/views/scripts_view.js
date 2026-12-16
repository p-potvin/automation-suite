/**
 * View 4: Playwright Scripts & Codegen Recorder (G+R)
 * scripts/*.py library + built-in main.py viewer, code editor, Run Script harness,
 * and Codegen Recorder subprocess launcher with live output & auto-refresh on exit.
 */

import { api } from "../api.js";
import { closeModal, escapeHtml, formatBytes, formatTimestamp, showModal, state, subscribe, toast } from "../state.js";

const DEFAULT_NEW_SCRIPT = `async def run(playwright):
    browser = await playwright.chromium.launch()
    context = await browser.new_context()
    page = await context.new_page()
    await page.goto("https://example.com")
    print("Title:", await page.title())
    await context.close()
    await browser.close()
`;

export async function mountScriptsView(container) {
  let scripts = [];
  let profiles = [];
  let pools = [];
  let workers = [];
  let selectedScript = null;
  let editorName = "";
  let editorContent = "";
  let runOutput = null;
  let codegenStatus = state.codegenStatus || { running: false };

  async function refreshLibrary(selectName = null) {
    try {
      const [scriptList, profileList, poolList, cgStatus, vpnStatus] = await Promise.all([
        api.listScripts(),
        api.listProfiles().catch(() => []),
        api.listCookiePools().catch(() => []),
        api.getCodegenStatus().catch(() => ({ running: false })),
        api.getVpnStatus(false).catch(() => null),
      ]);
      scripts = scriptList;
      state.scripts = scriptList;
      profiles = profileList;
      state.profiles = profileList;
      pools = poolList;
      state.cookiePools = poolList;
      codegenStatus = cgStatus;
      state.codegenStatus = cgStatus;
      workers = vpnStatus?.workers || [];

      const targetName = selectName || state.selectedScriptName || scripts[0]?.name;
      if (targetName) {
        await loadScriptContent(targetName);
      }
    } catch (err) {
      toast("Failed loading scripts workspace", "error", err.message);
    }
  }

  async function loadScriptContent(name) {
    try {
      const rec = await api.getScript(name);
      selectedScript = rec;
      state.selectedScriptName = rec.name;
      editorName = rec.name;
      editorContent = rec.content || "";
    } catch (err) {
      toast(`Failed loading ${name}`, "error", err.message);
    }
  }

  function render() {
    const isBuiltin = Boolean(selectedScript?.is_builtin);
    const cgRunning = Boolean(codegenStatus?.running);

    container.innerHTML = `
      <section class="as-view-header">
        <div class="as-view-title">
          <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-lyrics" /></svg>
          <div>
            <h1>Playwright Scripts & Codegen</h1>
            <div class="vwnr-small vwnr-muted">Edit and run async/sync Playwright scripts through configured stealth & VPN exits, or record new flows via codegen</div>
          </div>
        </div>
        <div class="as-actions">
          <button type="button" class="vwnr-btn sm" id="scr-new-btn">
            <svg width="15" height="15"><use href="#vwnr-plus" /></svg>
            <span>New Script</span>
          </button>
          <button type="button" class="vwnr-btn sm" id="scr-refresh-btn">
            <svg width="15" height="15"><use href="#vwnr-refresh" /></svg>
            <span>Refresh</span>
          </button>
        </div>
      </section>

      <div class="as-split-sidebar">
        <aside class="vwnr-panel as-stack">
          <div class="as-panel-head">
            <h2>Library (${scripts.length})</h2>
          </div>
          <div class="as-list-box">
            ${scripts
              .map((s) => {
                const isSel = s.name === selectedScript?.name;
                return `
                  <button type="button" class="as-list-btn" data-script-name="${escapeHtml(s.name)}" aria-selected="${isSel ? "true" : "false"}">
                    <div style="min-width:0;">
                      <div class="vwnr-mono">${escapeHtml(s.name)}</div>
                      <div class="vwnr-small vwnr-muted">${escapeHtml(s.mode)} · ${formatBytes(s.size_bytes)} · ${escapeHtml(formatTimestamp(s.updated_at))}</div>
                    </div>
                    ${s.is_builtin ? `<span class="vwnr-badge accent">built-in</span>` : ""}
                  </button>
                `;
              })
              .join("")}
          </div>
        </aside>

        <div class="as-stack">
          <section class="vwnr-panel as-stack">
            <div class="as-panel-head">
              <div class="as-row">
                <input type="text" class="vwnr-input vwnr-mono" id="scr-name-input" value="${escapeHtml(editorName)}" ${isBuiltin ? "readonly" : ""} placeholder="my_script.py" style="width:240px;" />
                ${selectedScript ? `<span class="vwnr-badge info">${escapeHtml(selectedScript.mode)}</span>` : ""}
                ${isBuiltin ? `<span class="vwnr-badge warning">read-only built-in</span>` : ""}
              </div>
              <div class="as-actions">
                <button type="button" class="vwnr-btn sm" id="scr-save-btn" ${isBuiltin ? "disabled" : ""}>Save Script</button>
                <button type="button" class="vwnr-btn sm danger" id="scr-delete-btn" ${!selectedScript || isBuiltin ? "disabled" : ""}>Delete</button>
              </div>
            </div>

            <textarea class="as-code-editor" id="scr-code-editor" ${isBuiltin ? "readonly" : ""}>${escapeHtml(editorContent)}</textarea>

            <div class="as-form-grid">
              <label class="vwnr-field">
                <span>Target URL Override (optional)</span>
                <input type="url" class="vwnr-input" id="scr-run-url" placeholder="https://example.com" />
              </label>
              <label class="vwnr-field">
                <span>Profile (cookies + user_data_dir)</span>
                <select class="vwnr-select" id="scr-run-profile">
                  <option value="">None (ephemeral)</option>
                  ${profiles.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")}
                </select>
              </label>
              <div class="vwnr-field" style="align-self:end;">
                <button type="button" class="vwnr-btn primary" id="scr-run-btn" ${!selectedScript ? "disabled" : ""}>
                  <svg width="15" height="15"><use href="#vwnr-play" /></svg>
                  <span>Run Script</span>
                </button>
              </div>
            </div>

            ${
              runOutput
                ? `<div class="as-stack">
                    <div class="as-row-between">
                      <strong>Last Run Output</strong>
                      <span class="vwnr-small vwnr-muted vwnr-mono">
                        status=${escapeHtml(runOutput.status)} · mode=${escapeHtml(runOutput.mode)} · ${runOutput.duration_ms ?? 0} ms
                        ${runOutput.session_id ? ` · session=${escapeHtml(runOutput.session_id)}` : ""}
                      </span>
                    </div>
                    <pre class="as-terminal">${escapeHtml(runOutput.output || runOutput.error || "(no stdout)")}</pre>
                  </div>`
                : ""
            }
          </section>

          <section class="vwnr-panel as-stack">
            <div class="as-panel-head">
              <h3>Launch Codegen Recorder</h3>
              <span class="vwnr-badge ${cgRunning ? "success" : ""}">${cgRunning ? `recording (${escapeHtml(codegenStatus.output_name || "")})` : "idle"}</span>
            </div>

            <div class="as-form-grid">
              <label class="vwnr-field">
                <span>Target URL</span>
                <input type="url" class="vwnr-input" id="cg-url" value="${escapeHtml(codegenStatus?.target_url || "https://example.com")}" />
              </label>
              <label class="vwnr-field">
                <span>Recorder Engine</span>
                <select class="vwnr-select" id="cg-engine">
                  <option value="patchright">patchright (Chromium)</option>
                  <option value="camoufox">camoufox (Firefox)</option>
                  <option value="firefox">firefox (Playwright)</option>
                </select>
              </label>
              <label class="vwnr-field">
                <span>Output Script Name (optional)</span>
                <input type="text" class="vwnr-input vwnr-mono" id="cg-output-name" placeholder="recorded_flow.py" />
              </label>
              <label class="vwnr-field">
                <span>Profile (seed/import cookies)</span>
                <select class="vwnr-select" id="cg-profile">
                  <option value="">None</option>
                  ${profiles.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")}
                </select>
              </label>
              <label class="vwnr-field">
                <span>Shared Pool (optional)</span>
                <select class="vwnr-select" id="cg-pool">
                  <option value="">None</option>
                  ${pools.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")}
                </select>
              </label>
              <label class="vwnr-field">
                <span>VPN Worker (optional)</span>
                <select class="vwnr-select" id="cg-worker">
                  <option value="">Auto healthy worker</option>
                  ${workers
                    .map(
                      (w) =>
                        `<option value="${w.worker_index}">#${w.worker_index} ${escapeHtml(w.configured_country || "")} (${w.healthy ? "healthy" : w.container_state})</option>`
                    )
                    .join("")}
                </select>
              </label>
              <label class="vwnr-field">
                <span>Country Filter (optional)</span>
                <input type="text" class="vwnr-input" id="cg-country" placeholder="France" />
              </label>
              <label class="vwnr-field">
                <span>City Filter (optional)</span>
                <input type="text" class="vwnr-input" id="cg-city" placeholder="Paris" />
              </label>
            </div>

            <div class="as-form-grid-tight">
              <div class="as-switch-row">
                <span>Route Codegen via VPN / Proxy</span>
                <label class="vwnr-switch"><input type="checkbox" id="cg-use-vpn" checked /><span></span></label>
              </div>
              <div class="as-switch-row">
                <span>Import Cookies on Exit (auto-deletes temp file)</span>
                <label class="vwnr-switch"><input type="checkbox" id="cg-import-cookies" checked /><span></span></label>
              </div>
            </div>

            <div class="as-row">
              <button type="button" class="vwnr-btn primary" id="cg-start-btn" ${cgRunning ? "disabled" : ""}>
                <svg width="15" height="15"><use href="#vwnr-rec" /></svg>
                <span>Start Codegen</span>
              </button>
              <button type="button" class="vwnr-btn danger" id="cg-stop-btn" ${!cgRunning ? "disabled" : ""}>Stop Codegen</button>
              ${
                codegenStatus?.proxy_redacted
                  ? `<span class="vwnr-small vwnr-muted vwnr-mono">Proxy: ${escapeHtml(codegenStatus.proxy_redacted)}</span>`
                  : ""
              }
            </div>

            <pre class="as-terminal" id="cg-log-box">${escapeHtml(
              state.codegenLogs.length
                ? state.codegenLogs.join("\n")
                : "Codegen stdout/stderr will stream here when recording..."
            )}</pre>
          </section>
        </div>
      </div>
    `;

    bindEvents();
  }

  function bindEvents() {
    container.querySelector("#scr-refresh-btn")?.addEventListener("click", async () => {
      await refreshLibrary(selectedScript?.name);
      render();
    });

    container.querySelectorAll("[data-script-name]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await loadScriptContent(btn.getAttribute("data-script-name"));
        render();
      });
    });

    container.querySelector("#scr-new-btn")?.addEventListener("click", () => {
      showModal({
        title: "Create New Script",
        bodyHtml: `
          <div class="as-stack">
            <label class="vwnr-field">
              <span>Filename (.py)</span>
              <input type="text" class="vwnr-input vwnr-mono" id="modal-scr-name" placeholder="new_flow.py" />
            </label>
            <div class="as-row" style="justify-content:flex-end;">
              <button type="button" class="vwnr-btn" id="modal-scr-cancel">Cancel</button>
              <button type="button" class="vwnr-btn primary" id="modal-scr-create">Create</button>
            </div>
          </div>
        `,
        onMount: (modal) => {
          modal.querySelector("#modal-scr-cancel")?.addEventListener("click", closeModal);
          modal.querySelector("#modal-scr-create")?.addEventListener("click", async () => {
            const raw = modal.querySelector("#modal-scr-name")?.value.trim();
            if (!raw) {
              toast("Script name is required", "error");
              return;
            }
            const name = raw.endsWith(".py") ? raw : `${raw}.py`;
            try {
              const saved = await api.saveScript({ name, content: DEFAULT_NEW_SCRIPT });
              closeModal();
              toast(`Created ${saved.name}`, "success");
              await refreshLibrary(saved.name);
              render();
            } catch (err) {
              toast("Failed creating script", "error", err.message);
            }
          });
        },
      });
    });

    container.querySelector("#scr-save-btn")?.addEventListener("click", async () => {
      const name = container.querySelector("#scr-name-input")?.value.trim();
      const content = container.querySelector("#scr-code-editor")?.value ?? "";
      if (!name) {
        toast("Script filename is required", "error");
        return;
      }
      try {
        const saved = await api.saveScript({ name, content });
        toast(`Saved ${saved.name}`, "success");
        await refreshLibrary(saved.name);
        render();
      } catch (err) {
        toast("Failed saving script", "error", err.message);
      }
    });

    container.querySelector("#scr-delete-btn")?.addEventListener("click", async () => {
      if (!selectedScript) return;
      try {
        await api.deleteScript(selectedScript.name);
        toast(`Deleted ${selectedScript.name}`, "info");
        selectedScript = null;
        state.selectedScriptName = null;
        await refreshLibrary(null);
        render();
      } catch (err) {
        toast("Failed deleting script", "error", err.message);
      }
    });

    container.querySelector("#scr-run-btn")?.addEventListener("click", async () => {
      if (!selectedScript) return;
      const btn = container.querySelector("#scr-run-btn");
      btn.disabled = true;
      try {
        const targetUrl = container.querySelector("#scr-run-url")?.value.trim() || null;
        const profileId = container.querySelector("#scr-run-profile")?.value || null;
        const res = await api.runScript({
          script_name: selectedScript.name,
          target_url: targetUrl,
          profile_id: profileId,
        });
        runOutput = res;
        toast(`Script ${selectedScript.name} finished`, "success");
        render();
      } catch (err) {
        runOutput = { status: "error", mode: selectedScript.mode, error: err.message, output: err.message };
        toast("Script execution failed", "error", err.message);
        render();
      } finally {
        btn.disabled = false;
      }
    });

    container.querySelector("#cg-start-btn")?.addEventListener("click", async () => {
      const workerVal = container.querySelector("#cg-worker")?.value;
      const payload = {
        target_url: container.querySelector("#cg-url")?.value.trim() || "https://example.com",
        engine: container.querySelector("#cg-engine")?.value || "patchright",
        output_name: container.querySelector("#cg-output-name")?.value.trim() || null,
        profile_id: container.querySelector("#cg-profile")?.value || null,
        pool_id: container.querySelector("#cg-pool")?.value || null,
        use_vpn: Boolean(container.querySelector("#cg-use-vpn")?.checked),
        worker_index: workerVal !== "" ? Number(workerVal) : null,
        country: container.querySelector("#cg-country")?.value.trim() || null,
        city: container.querySelector("#cg-city")?.value.trim() || null,
        import_cookies_on_exit: Boolean(container.querySelector("#cg-import-cookies")?.checked),
      };
      try {
        state.codegenLogs = [];
        codegenStatus = await api.startCodegen(payload);
        state.codegenStatus = codegenStatus;
        toast("Codegen recorder started", "success", codegenStatus.output_name || "");
        render();
      } catch (err) {
        toast("Failed starting codegen", "error", err.message);
      }
    });

    container.querySelector("#cg-stop-btn")?.addEventListener("click", async () => {
      try {
        codegenStatus = await api.stopCodegen();
        state.codegenStatus = codegenStatus;
        await refreshLibrary(codegenStatus.output_name || selectedScript?.name);
        render();
      } catch (err) {
        toast("Failed stopping codegen", "error", err.message);
      }
    });
  }

  const unsub = subscribe((eventName, payload) => {
    if (eventName !== "ws" || !payload) return;
    if (payload.topic === "codegen") {
      if (payload.type === "codegen.output") {
        const logBox = container.querySelector("#cg-log-box");
        if (logBox) {
          logBox.textContent = state.codegenLogs.join("\n");
          logBox.scrollTop = logBox.scrollHeight;
        }
      } else if (payload.type === "codegen.finished") {
        codegenStatus = payload.data || { running: false };
        refreshLibrary(codegenStatus.output_name || selectedScript?.name).then(render);
      }
    }
  });

  await refreshLibrary();
  render();

  return () => {
    unsub();
  };
}
