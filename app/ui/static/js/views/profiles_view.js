/**
 * View 5: Browser Profiles & Cookie Scoping (G+P)
 * Profiles CRUD (409 active guard), Firefox profile import, shared pool attach/detach,
 * Bound vs Shared cookie workspace, masked-by-default value reveal, Promote/Copy, JSON Import/Export.
 */

import { api } from "../api.js";
import {
  closeModal,
  escapeHtml,
  formatTimestamp,
  showModal,
  state,
  toast,
} from "../state.js";

export async function mountProfilesView(container) {
  let profiles = [];
  let pools = [];
  let cookies = [];
  let selectedProfileId = state.selectedProfileId;
  let selectedPoolId = null;
  let cookieScopeTab = "bound"; // "bound" | "shared"
  let unmaskValues = false;
  let domainFilter = "";

  async function refreshProfilesAndPools() {
    try {
      const [profList, poolList] = await Promise.all([
        api.listProfiles(),
        api.listCookiePools(),
      ]);
      profiles = profList;
      state.profiles = profList;
      pools = poolList;
      state.cookiePools = poolList;

      if (!selectedProfileId || !profiles.some((p) => p.id === selectedProfileId)) {
        selectedProfileId = profiles[0]?.id || null;
        state.selectedProfileId = selectedProfileId;
      }
      if (!selectedPoolId || !pools.some((p) => p.id === selectedPoolId)) {
        selectedPoolId = pools[0]?.id || null;
      }
    } catch (err) {
      toast("Failed loading profiles", "error", err.message);
    }
  }

  async function refreshCookies() {
    try {
      if (cookieScopeTab === "bound") {
        if (!selectedProfileId) {
          cookies = [];
          return;
        }
        cookies = await api.listCookies({
          profileId: selectedProfileId,
          domain: domainFilter.trim() || null,
          unmask: unmaskValues,
        });
      } else {
        if (!selectedPoolId) {
          cookies = [];
          return;
        }
        cookies = await api.listCookies({
          poolId: selectedPoolId,
          domain: domainFilter.trim() || null,
          unmask: unmaskValues,
        });
      }
    } catch (err) {
      toast("Failed loading cookies", "error", err.message);
      cookies = [];
    }
  }

  function openProfileModal(mode = "create", existing = null) {
    showModal({
      title: mode === "clone" ? `Clone Profile: ${existing.name}` : "Create Browser Profile",
      bodyHtml: `
        <div class="as-stack">
          <label class="vwnr-field">
            <span>Profile Name</span>
            <input type="text" class="vwnr-input" id="modal-prof-name" placeholder="e.g. research-fr-01" value="${mode === "clone" ? escapeHtml(`${existing.name}_copy`) : ""}" />
          </label>
          ${
            mode === "create"
              ? `
            <label class="vwnr-field">
              <span>Engine</span>
              <select class="vwnr-select" id="modal-prof-engine">
                <option value="patchright">patchright (Chromium)</option>
                <option value="camoufox">camoufox (Firefox)</option>
              </select>
            </label>
            <label class="vwnr-field">
              <span>Locale</span>
              <input type="text" class="vwnr-input" id="modal-prof-locale" value="en-US" />
            </label>
            <label class="vwnr-field">
              <span>Timezone (optional)</span>
              <input type="text" class="vwnr-input" id="modal-prof-tz" placeholder="Europe/Paris" />
            </label>
            <label class="vwnr-field">
              <span>Notes (optional)</span>
              <input type="text" class="vwnr-input" id="modal-prof-notes" />
            </label>
          `
              : ""
          }
          <div class="as-row" style="justify-content:flex-end;">
            <button type="button" class="vwnr-btn" id="modal-prof-cancel">Cancel</button>
            <button type="button" class="vwnr-btn primary" id="modal-prof-submit">${mode === "clone" ? "Clone" : "Create"}</button>
          </div>
        </div>
      `,
      onMount: (modal) => {
        modal.querySelector("#modal-prof-cancel")?.addEventListener("click", closeModal);
        modal.querySelector("#modal-prof-submit")?.addEventListener("click", async () => {
          const name = modal.querySelector("#modal-prof-name")?.value.trim();
          if (!name) {
            toast("Profile name is required", "error");
            return;
          }
          try {
            let rec;
            if (mode === "clone") {
              rec = await api.cloneProfile(existing.id, name);
            } else {
              rec = await api.createProfile({
                name,
                engine: modal.querySelector("#modal-prof-engine")?.value || "patchright",
                locale: modal.querySelector("#modal-prof-locale")?.value.trim() || "en-US",
                timezone: modal.querySelector("#modal-prof-tz")?.value.trim() || null,
                notes: modal.querySelector("#modal-prof-notes")?.value.trim() || null,
              });
            }
            closeModal();
            selectedProfileId = rec.id;
            state.selectedProfileId = rec.id;
            toast(`Profile '${rec.name}' ready`, "success");
            await refreshProfilesAndPools();
            await refreshCookies();
            render();
          } catch (err) {
            toast(
              err.status === 409 ? "Profile conflict (active or duplicate)" : "Profile operation failed",
              "error",
              err.message
            );
          }
        });
      },
    });
  }

  function openFirefoxImportModal() {
    showModal({
      title: "Import Firefox Profile",
      bodyHtml: `
        <div class="as-stack">
          <div class="vwnr-small vwnr-muted">Enter a profile name from Firefox profiles.ini or a full directory path.</div>
          <label class="vwnr-field">
            <span>Firefox Profile Name or Path (blank = default)</span>
            <input type="text" class="vwnr-input vwnr-mono" id="modal-ff-source" placeholder="default-release or C:\\Users\\..." />
          </label>
          <label class="vwnr-field">
            <span>New Profile Name (optional)</span>
            <input type="text" class="vwnr-input" id="modal-ff-name" placeholder="imported-firefox" />
          </label>
          <div class="as-row" style="justify-content:flex-end;">
            <button type="button" class="vwnr-btn" id="modal-ff-cancel">Cancel</button>
            <button type="button" class="vwnr-btn primary" id="modal-ff-go">Import</button>
          </div>
        </div>
      `,
      onMount: (modal) => {
        modal.querySelector("#modal-ff-cancel")?.addEventListener("click", closeModal);
        modal.querySelector("#modal-ff-go")?.addEventListener("click", async () => {
          const source = modal.querySelector("#modal-ff-source")?.value.trim() || null;
          const name = modal.querySelector("#modal-ff-name")?.value.trim() || null;
          try {
            const rec = await api.importFirefoxProfile({ source, name });
            closeModal();
            selectedProfileId = rec.id;
            state.selectedProfileId = rec.id;
            toast(`Imported Firefox profile '${rec.name}'`, "success");
            await refreshProfilesAndPools();
            await refreshCookies();
            render();
          } catch (err) {
            toast("Firefox import failed", "error", err.message);
          }
        });
      },
    });
  }

  function openCookieModal(existing = null) {
    const isBound = cookieScopeTab === "bound";
    const targetLabel = isBound
      ? `Profile: ${profiles.find((p) => p.id === selectedProfileId)?.name || ""}`
      : `Shared Pool: ${pools.find((p) => p.id === selectedPoolId)?.name || ""}`;

    showModal({
      title: existing ? `Edit Cookie: ${existing.name}` : `Add Cookie (${targetLabel})`,
      bodyHtml: `
        <div class="as-stack">
          <div class="as-form-grid">
            <label class="vwnr-field">
              <span>Name</span>
              <input type="text" class="vwnr-input vwnr-mono" id="mc-name" value="${escapeHtml(existing?.name || "")}" />
            </label>
            <label class="vwnr-field">
              <span>Domain</span>
              <input type="text" class="vwnr-input vwnr-mono" id="mc-domain" placeholder=".example.com" value="${escapeHtml(existing?.domain || "")}" />
            </label>
            <label class="vwnr-field">
              <span>Path</span>
              <input type="text" class="vwnr-input vwnr-mono" id="mc-path" value="${escapeHtml(existing?.path || "/")}" />
            </label>
            <label class="vwnr-field">
              <span>SameSite</span>
              <select class="vwnr-select" id="mc-samesite">
                <option value="Lax" ${existing?.same_site === "Lax" || !existing?.same_site ? "selected" : ""}>Lax</option>
                <option value="Strict" ${existing?.same_site === "Strict" ? "selected" : ""}>Strict</option>
                <option value="None" ${existing?.same_site === "None" ? "selected" : ""}>None</option>
              </select>
            </label>
          </div>
          <label class="vwnr-field">
            <span>Value ${existing?.masked ? "(currently masked — enter new value to replace)" : ""}</span>
            <input type="text" class="vwnr-input vwnr-mono" id="mc-value" placeholder="${existing?.masked ? "Leave blank or **** to keep existing value" : ""}" value="${escapeHtml(existing && !existing.masked ? existing.value : "")}" />
          </label>
          <div class="as-form-grid-tight">
            <div class="as-switch-row">
              <span>HttpOnly</span>
              <label class="vwnr-switch"><input type="checkbox" id="mc-httponly" ${existing?.http_only ? "checked" : ""} /><span></span></label>
            </div>
            <div class="as-switch-row">
              <span>Secure</span>
              <label class="vwnr-switch"><input type="checkbox" id="mc-secure" ${existing?.secure ? "checked" : ""} /><span></span></label>
            </div>
          </div>
          <div class="as-row" style="justify-content:flex-end;">
            <button type="button" class="vwnr-btn" id="mc-cancel">Cancel</button>
            <button type="button" class="vwnr-btn primary" id="mc-save">Save Cookie</button>
          </div>
        </div>
      `,
      onMount: (modal) => {
        modal.querySelector("#mc-cancel")?.addEventListener("click", closeModal);
        modal.querySelector("#mc-save")?.addEventListener("click", async () => {
          const rawValue = modal.querySelector("#mc-value")?.value ?? "";
          const preserveMasked = Boolean(existing?.masked && (rawValue === "" || rawValue === "****"));
          const payload = {
            id: existing?.id || null,
            profile_id: isBound ? selectedProfileId : null,
            pool_id: isBound ? null : selectedPoolId,
            name: modal.querySelector("#mc-name")?.value.trim(),
            domain: modal.querySelector("#mc-domain")?.value.trim(),
            path: modal.querySelector("#mc-path")?.value.trim() || "/",
            value: preserveMasked ? "****" : rawValue,
            masked: preserveMasked,
            same_site: modal.querySelector("#mc-samesite")?.value || "Lax",
            http_only: Boolean(modal.querySelector("#mc-httponly")?.checked),
            secure: Boolean(modal.querySelector("#mc-secure")?.checked),
          };
          if (!payload.name || !payload.domain) {
            toast("Cookie name and domain are required", "error");
            return;
          }
          try {
            await api.upsertCookie(payload, unmaskValues);
            closeModal();
            toast("Cookie saved", "success");
            await refreshProfilesAndPools();
            await refreshCookies();
            render();
          } catch (err) {
            toast("Failed saving cookie", "error", err.message);
          }
        });
      },
    });
  }

  function openJsonImportExportModal() {
    const isBound = cookieScopeTab === "bound";
    showModal({
      title: "Import / Export Cookies JSON",
      wide: true,
      bodyHtml: `
        <div class="as-stack">
          <div class="vwnr-small vwnr-muted">Paste a Playwright cookies JSON array to import into the active ${isBound ? "profile" : "shared pool"}, or export current cookies.</div>
          <textarea class="as-code-editor" id="modal-ck-json" placeholder='[{"name":"session","value":"...","domain":".example.com","path":"/"}]'></textarea>
          <div class="as-row-between">
            <button type="button" class="vwnr-btn sm" id="modal-ck-load-export">Load Current Export</button>
            <div class="as-row">
              <button type="button" class="vwnr-btn" id="modal-ck-cancel">Close</button>
              <button type="button" class="vwnr-btn primary" id="modal-ck-import">Import JSON</button>
            </div>
          </div>
        </div>
      `,
      onMount: (modal) => {
        modal.querySelector("#modal-ck-cancel")?.addEventListener("click", closeModal);
        modal.querySelector("#modal-ck-load-export")?.addEventListener("click", async () => {
          try {
            const exported = await api.exportCookies({
              profileId: isBound ? selectedProfileId : null,
              poolId: isBound ? null : selectedPoolId,
            });
            modal.querySelector("#modal-ck-json").value = JSON.stringify(exported, null, 2);
          } catch (err) {
            toast("Export failed", "error", err.message);
          }
        });
        modal.querySelector("#modal-ck-import")?.addEventListener("click", async () => {
          try {
            const parsed = JSON.parse(modal.querySelector("#modal-ck-json")?.value || "[]");
            if (!Array.isArray(parsed)) throw new Error("Expected a JSON array of cookie objects.");
            const res = await api.importCookies({
              cookies: parsed,
              profile_id: isBound ? selectedProfileId : null,
              pool_id: isBound ? null : selectedPoolId,
            });
            closeModal();
            toast(`Imported ${res.imported} cookie(s)`, "success");
            await refreshProfilesAndPools();
            await refreshCookies();
            render();
          } catch (err) {
            toast("Import failed", "error", err.message);
          }
        });
      },
    });
  }

  function render() {
    const selectedProfile = profiles.find((p) => p.id === selectedProfileId) || null;
    const selectedPool = pools.find((p) => p.id === selectedPoolId) || null;

    container.innerHTML = `
      <section class="as-view-header">
        <div class="as-view-title">
          <svg width="20" height="20" aria-hidden="true"><use href="#vwnr-users" /></svg>
          <div>
            <h1>Browser Profiles & Cookie Scoping</h1>
            <div class="vwnr-small vwnr-muted">Manage persistent profiles on E:, import Firefox profiles, and scope cookies as Profile-Bound or Shared Pools</div>
          </div>
        </div>
        <div class="as-actions">
          <button type="button" class="vwnr-btn sm" id="prof-import-ff-btn">Import Firefox Profile</button>
          <button type="button" class="vwnr-btn primary sm" id="prof-create-btn">
            <svg width="15" height="15"><use href="#vwnr-plus" /></svg>
            <span>New Profile</span>
          </button>
        </div>
      </section>

      <div class="as-split-sidebar">
        <aside class="vwnr-panel as-stack">
          <div class="as-panel-head">
            <h2>Profiles (${profiles.length})</h2>
          </div>
          ${
            profiles.length
              ? `<div class="as-list-box">
                  ${profiles
                    .map((p) => {
                      const isSel = p.id === selectedProfileId;
                      return `
                        <button type="button" class="as-list-btn" data-select-profile="${escapeHtml(p.id)}" aria-selected="${isSel ? "true" : "false"}">
                          <div style="min-width:0;">
                            <div><strong>${escapeHtml(p.name)}</strong></div>
                            <div class="vwnr-small vwnr-muted vwnr-mono">${escapeHtml(p.engine)} · ${p.cookie_count} cookies · ${p.shared_pool_ids.length} pools</div>
                          </div>
                          ${p.is_active ? `<span class="vwnr-badge success">active</span>` : ""}
                        </button>
                      `;
                    })
                    .join("")}
                </div>`
              : `<div class="vwnr-empty"><p>No profiles yet. Create one to persist cookies and browser state.</p></div>`
          }

          ${
            selectedProfile
              ? `<div class="as-stack" style="border-top:1px solid var(--vwnr-line);padding-top:var(--vwnr-space-3);">
                  <div class="vwnr-small vwnr-muted">Dir: <span class="vwnr-mono">${escapeHtml(selectedProfile.dir_path)}</span></div>
                  <div class="vwnr-small vwnr-muted">Updated: <span class="vwnr-mono">${escapeHtml(formatTimestamp(selectedProfile.updated_at))}</span></div>
                  <div class="as-row">
                    <button type="button" class="vwnr-btn sm" id="prof-clone-btn">Clone</button>
                    <button type="button" class="vwnr-btn sm danger" id="prof-delete-btn">Delete</button>
                  </div>

                  <div class="as-stack" style="margin-top:var(--vwnr-space-2);">
                    <strong class="vwnr-small">Attached Shared Pools</strong>
                    ${
                      pools.length
                        ? pools
                            .map((pool) => {
                              const attached = selectedProfile.shared_pool_ids.includes(pool.id);
                              return `
                                <div class="as-switch-row">
                                  <span>${escapeHtml(pool.name)} (${pool.cookie_count})</span>
                                  <label class="vwnr-switch">
                                    <input type="checkbox" data-toggle-pool="${escapeHtml(pool.id)}" ${attached ? "checked" : ""} />
                                    <span></span>
                                  </label>
                                </div>
                              `;
                            })
                            .join("")
                        : `<div class="vwnr-small vwnr-muted">No shared cookie pools created yet.</div>`
                    }
                  </div>
                </div>`
              : ""
          }
        </aside>

        <section class="vwnr-panel as-stack">
          <div class="as-row-between">
            <div class="vwnr-tabs" role="tablist" style="padding:0;border-bottom:0;">
              <button type="button" class="vwnr-tab" data-cookie-tab="bound" aria-selected="${cookieScopeTab === "bound" ? "true" : "false"}">Bound to Profile</button>
              <button type="button" class="vwnr-tab" data-cookie-tab="shared" aria-selected="${cookieScopeTab === "shared" ? "true" : "false"}">Shared Cookie Pools (${pools.length})</button>
            </div>
            <div class="as-actions">
              <button type="button" class="vwnr-btn sm ${unmaskValues ? "on" : ""}" id="ck-unmask-btn">
                <svg width="14" height="14"><use href="#${unmaskValues ? "vwnr-hide" : "vwnr-eye"}" /></svg>
                <span>${unmaskValues ? "Mask Values" : "Reveal Values"}</span>
              </button>
              <button type="button" class="vwnr-btn sm" id="ck-import-export-btn">JSON Import / Export</button>
              <button type="button" class="vwnr-btn sm primary" id="ck-add-btn" ${(cookieScopeTab === "bound" && !selectedProfile) || (cookieScopeTab === "shared" && !selectedPool) ? "disabled" : ""}>Add Cookie</button>
            </div>
          </div>

          <div class="as-row-between">
            <div class="as-row">
              ${
                cookieScopeTab === "shared"
                  ? `<select class="vwnr-select" id="ck-pool-select">
                      ${
                        pools.length
                          ? pools
                              .map(
                                (pool) =>
                                  `<option value="${escapeHtml(pool.id)}" ${pool.id === selectedPoolId ? "selected" : ""}>${escapeHtml(pool.name)} (${pool.cookie_count})</option>`
                              )
                              .join("")
                          : `<option value="">No shared pools</option>`
                      }
                    </select>
                    <button type="button" class="vwnr-btn sm" id="pool-create-btn">New Pool</button>
                    ${selectedPool ? `<button type="button" class="vwnr-btn sm danger" id="pool-delete-btn">Delete Pool</button>` : ""}`
                  : `<span class="vwnr-small vwnr-muted">Showing cookies bound to <strong>${escapeHtml(selectedProfile?.name || "—")}</strong></span>`
              }
            </div>
            <input type="search" class="vwnr-input" id="ck-domain-filter" placeholder="Filter by domain..." value="${escapeHtml(domainFilter)}" style="width:220px;" />
          </div>

          ${
            cookies.length
              ? `<div class="as-table-wrap as-scroll-box">
                  <table class="vwnr-table">
                    <thead>
                      <tr>
                        <th>Name</th>
                        <th>Domain</th>
                        <th>Path</th>
                        <th>Value</th>
                        <th>Flags</th>
                        <th>Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      ${cookies
                        .map((ck) => {
                          const flags = [ck.http_only ? "HttpOnly" : "", ck.secure ? "Secure" : "", ck.same_site || ""]
                            .filter(Boolean)
                            .join(" · ");
                          return `
                            <tr>
                              <td class="vwnr-mono">${escapeHtml(ck.name)}</td>
                              <td class="vwnr-mono">${escapeHtml(ck.domain)}</td>
                              <td class="vwnr-mono">${escapeHtml(ck.path)}</td>
                              <td class="vwnr-mono">${escapeHtml(ck.value || "—")}</td>
                              <td class="vwnr-small vwnr-muted">${escapeHtml(flags)}</td>
                              <td>
                                <div class="as-row">
                                  <button type="button" class="vwnr-btn sm" data-ck-edit="${escapeHtml(ck.id)}">Edit</button>
                                  ${
                                    cookieScopeTab === "bound" && pools.length
                                      ? `<button type="button" class="vwnr-btn sm" data-ck-promote="${escapeHtml(ck.id)}">Promote</button>`
                                      : ""
                                  }
                                  ${
                                    cookieScopeTab === "shared" && profiles.length
                                      ? `<button type="button" class="vwnr-btn sm" data-ck-copy="${escapeHtml(ck.id)}">Copy to Profile</button>`
                                      : ""
                                  }
                                  <button type="button" class="vwnr-btn sm danger" data-ck-del="${escapeHtml(ck.id)}">Del</button>
                                </div>
                              </td>
                            </tr>
                          `;
                        })
                        .join("")}
                    </tbody>
                  </table>
                </div>`
              : `<div class="vwnr-empty"><p>No cookies in this scope yet.</p></div>`
          }
        </section>
      </div>
    `;

    bindEvents();
  }

  function bindEvents() {
    container.querySelector("#prof-create-btn")?.addEventListener("click", () => openProfileModal("create"));
    container.querySelector("#prof-import-ff-btn")?.addEventListener("click", openFirefoxImportModal);

    container.querySelectorAll("[data-select-profile]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        selectedProfileId = btn.getAttribute("data-select-profile");
        state.selectedProfileId = selectedProfileId;
        await refreshCookies();
        render();
      });
    });

    container.querySelector("#prof-clone-btn")?.addEventListener("click", () => {
      const p = profiles.find((x) => x.id === selectedProfileId);
      if (p) openProfileModal("clone", p);
    });

    container.querySelector("#prof-delete-btn")?.addEventListener("click", async () => {
      if (!selectedProfileId) return;
      try {
        await api.deleteProfile(selectedProfileId);
        toast("Profile deleted", "info");
        selectedProfileId = null;
        await refreshProfilesAndPools();
        await refreshCookies();
        render();
      } catch (err) {
        toast(
          err.status === 409 ? "Cannot delete active profile (409 Conflict)" : "Delete failed",
          "error",
          err.message
        );
      }
    });

    container.querySelectorAll("[data-toggle-pool]").forEach((chk) => {
      chk.addEventListener("change", async () => {
        const poolId = chk.getAttribute("data-toggle-pool");
        if (!selectedProfileId || !poolId) return;
        try {
          if (chk.checked) await api.attachSharedPool(selectedProfileId, poolId);
          else await api.detachSharedPool(selectedProfileId, poolId);
          await refreshProfilesAndPools();
          render();
          toast(chk.checked ? "Pool attached" : "Pool detached", "success");
        } catch (err) {
          toast("Failed updating pool binding", "error", err.message);
        }
      });
    });

    container.querySelectorAll("[data-cookie-tab]").forEach((tab) => {
      tab.addEventListener("click", async () => {
        cookieScopeTab = tab.getAttribute("data-cookie-tab");
        await refreshCookies();
        render();
      });
    });

    container.querySelector("#ck-pool-select")?.addEventListener("change", async (ev) => {
      selectedPoolId = ev.target.value;
      await refreshCookies();
      render();
    });

    container.querySelector("#pool-create-btn")?.addEventListener("click", () => {
      showModal({
        title: "Create Shared Cookie Pool",
        bodyHtml: `
          <div class="as-stack">
            <label class="vwnr-field">
              <span>Pool Name</span>
              <input type="text" class="vwnr-input" id="modal-pool-name" placeholder="e.g. shared-auth-cookies" />
            </label>
            <label class="vwnr-field">
              <span>Description (optional)</span>
              <input type="text" class="vwnr-input" id="modal-pool-desc" />
            </label>
            <div class="as-row" style="justify-content:flex-end;">
              <button type="button" class="vwnr-btn" id="modal-pool-cancel">Cancel</button>
              <button type="button" class="vwnr-btn primary" id="modal-pool-save">Create Pool</button>
            </div>
          </div>
        `,
        onMount: (modal) => {
          modal.querySelector("#modal-pool-cancel")?.addEventListener("click", closeModal);
          modal.querySelector("#modal-pool-save")?.addEventListener("click", async () => {
            const name = modal.querySelector("#modal-pool-name")?.value.trim();
            const description = modal.querySelector("#modal-pool-desc")?.value.trim() || null;
            if (!name) {
              toast("Pool name is required", "error");
              return;
            }
            try {
              const pool = await api.createCookiePool({ name, description });
              closeModal();
              selectedPoolId = pool.id;
              toast(`Shared pool '${pool.name}' created`, "success");
              await refreshProfilesAndPools();
              await refreshCookies();
              render();
            } catch (err) {
              toast("Failed creating pool", "error", err.message);
            }
          });
        },
      });
    });

    container.querySelector("#pool-delete-btn")?.addEventListener("click", async () => {
      if (!selectedPoolId) return;
      try {
        await api.deleteCookiePool(selectedPoolId);
        toast("Shared pool deleted", "info");
        selectedPoolId = null;
        await refreshProfilesAndPools();
        await refreshCookies();
        render();
      } catch (err) {
        toast("Failed deleting pool", "error", err.message);
      }
    });

    container.querySelector("#ck-unmask-btn")?.addEventListener("click", async () => {
      unmaskValues = !unmaskValues;
      await refreshCookies();
      render();
    });

    container.querySelector("#ck-domain-filter")?.addEventListener("input", async (ev) => {
      domainFilter = ev.target.value;
      await refreshCookies();
      render();
      const input = container.querySelector("#ck-domain-filter");
      if (input) {
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
      }
    });

    container.querySelector("#ck-add-btn")?.addEventListener("click", () => openCookieModal(null));
    container.querySelector("#ck-import-export-btn")?.addEventListener("click", openJsonImportExportModal);

    container.querySelectorAll("[data-ck-edit]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ck = cookies.find((c) => c.id === btn.getAttribute("data-ck-edit"));
        if (ck) openCookieModal(ck);
      });
    });

    container.querySelectorAll("[data-ck-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api.deleteCookie(btn.getAttribute("data-ck-del"));
          toast("Cookie deleted", "info");
          await refreshProfilesAndPools();
          await refreshCookies();
          render();
        } catch (err) {
          toast("Delete failed", "error", err.message);
        }
      });
    });

    container.querySelectorAll("[data-ck-promote]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cookieId = btn.getAttribute("data-ck-promote");
        showModal({
          title: "Promote Cookie to Shared Pool",
          bodyHtml: `
            <div class="as-stack">
              <label class="vwnr-field">
                <span>Target Shared Pool</span>
                <select class="vwnr-select" id="modal-prom-pool">
                  ${pools.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")}
                </select>
              </label>
              <div class="as-switch-row">
                <span>Remove original bound cookie</span>
                <label class="vwnr-switch"><input type="checkbox" id="modal-prom-rm" /><span></span></label>
              </div>
              <div class="as-row" style="justify-content:flex-end;">
                <button type="button" class="vwnr-btn" id="modal-prom-cancel">Cancel</button>
                <button type="button" class="vwnr-btn primary" id="modal-prom-go">Promote</button>
              </div>
            </div>
          `,
          onMount: (modal) => {
            modal.querySelector("#modal-prom-cancel")?.addEventListener("click", closeModal);
            modal.querySelector("#modal-prom-go")?.addEventListener("click", async () => {
              const poolId = modal.querySelector("#modal-prom-pool")?.value;
              const removeSource = Boolean(modal.querySelector("#modal-prom-rm")?.checked);
              try {
                await api.promoteCookie(cookieId, poolId, removeSource, unmaskValues);
                closeModal();
                toast("Cookie promoted to shared pool", "success");
                await refreshProfilesAndPools();
                await refreshCookies();
                render();
              } catch (err) {
                toast("Promote failed", "error", err.message);
              }
            });
          },
        });
      });
    });

    container.querySelectorAll("[data-ck-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cookieId = btn.getAttribute("data-ck-copy");
        showModal({
          title: "Copy Shared Cookie to Profile",
          bodyHtml: `
            <div class="as-stack">
              <label class="vwnr-field">
                <span>Target Profile</span>
                <select class="vwnr-select" id="modal-copy-prof">
                  ${profiles.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")}
                </select>
              </label>
              <div class="as-row" style="justify-content:flex-end;">
                <button type="button" class="vwnr-btn" id="modal-copy-cancel">Cancel</button>
                <button type="button" class="vwnr-btn primary" id="modal-copy-go">Copy</button>
              </div>
            </div>
          `,
          onMount: (modal) => {
            modal.querySelector("#modal-copy-cancel")?.addEventListener("click", closeModal);
            modal.querySelector("#modal-copy-go")?.addEventListener("click", async () => {
              const profileId = modal.querySelector("#modal-copy-prof")?.value;
              try {
                await api.copyCookie(cookieId, profileId, unmaskValues);
                closeModal();
                toast("Cookie copied to profile", "success");
                await refreshProfilesAndPools();
                render();
              } catch (err) {
                toast("Copy failed", "error", err.message);
              }
            });
          },
        });
      });
    });
  }

  await refreshProfilesAndPools();
  await refreshCookies();
  render();

  return null;
}
