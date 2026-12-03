// Save Transaction, Review, Backup, Inspector, and Semantic Transfer Engine
// Extracted from app.js to keep UI modules under the context ceiling and enforce
// explicit typed edits -> server candidate review -> confirmed commit.

let PENDING_SAVE_MODE = null;

function _defaultSaveMode() {
  return CURRENT_SAVE?.is_uploaded ? "copy" : "in_place";
}

function _saveSourceBasename() {
  const path = CURRENT_FILE_PATH.replace(/^Uploaded \((.*)\)$/, "$1");
  return path.split(/[\\/]/).pop() || "DATA.DAT";
}

function _suggestedCopyName() {
  const name = _saveSourceBasename().replace(/[<>:"|?*]/g, "_");
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(0, dot) + "-edited" + name.slice(dot) : name + "-edited.DAT";
}

function syncSaveButtons() {
  const btn = document.getElementById("primarySaveLabel");
  if (btn) btn.textContent = _defaultSaveMode() === "copy" ? "SAVE A COPY" : "SAVE";
  const copy = document.getElementById("secondaryCopyButton");
  if (copy) copy.hidden = _defaultSaveMode() === "copy";
}

function _readIntInput(id, fallbackVal) {
  const el = document.getElementById(id);
  if (!el) return fallbackVal;
  const raw = el.value;
  if (raw === "" || raw === null || raw === undefined) return fallbackVal;
  const parsed = parseInt(raw, 10);
  return Number.isNaN(parsed) ? fallbackVal : parsed;
}

function _syncCurrentDomInputsToWorkingCopy() {
  if (!CURRENT_SAVE) return;
  if (!CURRENT_SAVE.header) CURRENT_SAVE.header = {};
  const fnEl = document.getElementById("inputFname");
  const lnEl = document.getElementById("inputLname");
  const gnEl = document.getElementById("inputGroupName");
  const mnEl = document.getElementById("inputMoney");
  if (fnEl) CURRENT_SAVE.header.fname = fnEl.value || "";
  if (lnEl) CURRENT_SAVE.header.lname = lnEl.value || "";
  if (gnEl) CURRENT_SAVE.header.group_name = gnEl.value || "";
  if (mnEl) CURRENT_SAVE.header.money = _readIntInput("inputMoney", CURRENT_SAVE.header.money || 0);

  if (CURRENT_SAVE.party && CURRENT_SAVE.party[ACTIVE_MEMBER_INDEX]) {
    const mem = CURRENT_SAVE.party[ACTIVE_MEMBER_INDEX];
    mem.level = _readIntInput("memberLevel", mem.level ?? 1);
    mem.hp = _readIntInput("memberHP", mem.hp ?? 0);
    mem.sp = _readIntInput("memberSP", mem.sp ?? 0);

    if (typeof saveCurrentDeckToActiveTarget === "function") {
      saveCurrentDeckToActiveTarget();
    }
  }
}

function collectTypedEdits() {
  _syncCurrentDomInputsToWorkingCopy();
  const base = window.__LOAD_BASELINE || {};
  const edits = [];

  // 1. Header (only changed fields; 0 survives)
  const bHdr = base.header || {};
  const cHdr = CURRENT_SAVE.header || {};
  ["fname", "lname", "group_name", "money"].forEach((k) => {
    if (cHdr[k] !== undefined && cHdr[k] !== bHdr[k]) {
      edits.push({ category: "header", key: k, value: cHdr[k], old_value: bHdr[k] });
    }
  });

  // 2. Social Stats (only changed stats)
  const bSoc = base.social_stats || {};
  const cSoc = CURRENT_SAVE.social_stats || {};
  ["Knowledge", "Charm", "Proficiency", "Kindness", "Guts"].forEach((s) => {
    const bv = typeof bSoc[s] === "object" ? bSoc[s]?.rank : bSoc[s];
    const cv = typeof cSoc[s] === "object" ? cSoc[s]?.rank : cSoc[s];
    if (cv !== undefined && cv !== bv) {
      edits.push({ category: "social_stats", key: s, value: cv, old_value: bv });
    }
  });

  // 3. Confidants (only changed rank or romance)
  const bConf = base.confidants || {};
  const cConf = CURRENT_SAVE.confidants || {};
  Object.keys(cConf).forEach((arc) => {
    const bc = bConf[arc] || {};
    const cc = cConf[arc] || {};
    if (cc.rank !== bc.rank || cc.romance !== bc.romance) {
      const patch = {};
      if (cc.rank !== bc.rank) patch.rank = cc.rank;
      if (cc.romance !== bc.romance) patch.romance = !!cc.romance;
      edits.push({ category: "confidants", key: arc, value: patch, old_value: bc });
    }
  });

  // 4. Party (only changed slots & fields; 0 survives)
  const bParty = {};
  (base.party || []).forEach((m) => { bParty[m.slot] = m; });
  (CURRENT_SAVE.party || []).forEach((cm) => {
    const bm = bParty[cm.slot] || {};
    const mPatch = { slot: cm.slot };
    let changed = false;
    ["level", "hp", "sp"].forEach((f) => {
      if (cm[f] !== undefined && cm[f] !== bm[f]) {
        mPatch[f] = cm[f];
        changed = true;
      }
    });
    if (cm.slot !== 0 && cm.persona && bm.persona) {
      const bp = bm.persona;
      const cp = cm.persona;
      const pPatch = {};
      let pChanged = false;
      ["persona_id", "level", "trait_id", "exp"].forEach((pf) => {
        if (cp[pf] !== undefined && cp[pf] !== bp[pf]) {
          pPatch[pf] = cp[pf];
          pChanged = true;
        }
      });
      const bStats = Array.isArray(bp.stats) ? bp.stats : [bp.stats?.st, bp.stats?.ma, bp.stats?.en, bp.stats?.ag, bp.stats?.lu];
      const cStats = Array.isArray(cp.stats) ? cp.stats : [cp.stats?.st, cp.stats?.ma, cp.stats?.en, cp.stats?.ag, cp.stats?.lu];
      if (JSON.stringify(cStats) !== JSON.stringify(bStats)) {
        pPatch.stats = cStats;
        pChanged = true;
      }
      const bSkills = (bp.skills || []).map((s) => (typeof s === "object" ? s.id : s));
      const cSkills = (cp.skills || []).map((s) => (typeof s === "object" ? s.id : s));
      if (JSON.stringify(cSkills) !== JSON.stringify(bSkills)) {
        pPatch.skills = cSkills;
        pChanged = true;
      }
      if (pChanged) {
        mPatch.persona = pPatch;
        changed = true;
      }
    }
    if (changed) {
      edits.push({ category: "party", key: `slot_${cm.slot}`, value: mPatch, old_value: bm });
    }
  });

  // 4b. Joker Persona Stock (12 slots, compared slot-by-slot against baseline)
  const bStock = base.joker_stock || [];
  const cStock = CURRENT_SAVE.joker_stock || [];
  for (let k = 0; k < 12; k++) {
    const bs = bStock[k] || { slot: k, persona_id: 0, empty: true };
    const cs = cStock[k] || { slot: k, persona_id: 0, empty: true };
    const bEmpty = !!(bs.empty || !bs.persona_id || bs.persona_id === 0);
    const cEmpty = !!(cs.empty || !cs.persona_id || cs.persona_id === 0);
    if (bEmpty && cEmpty) continue;
    if (!bEmpty && cEmpty) {
      edits.push({ category: "joker_stock", key: `slot_${k}`, value: { slot: k, persona_id: 0 }, old_value: bs });
      continue;
    }
    const sPatch = { slot: k };
    let sChanged = false;
    ["persona_id", "level", "trait_id", "exp", "flags"].forEach((sf) => {
      if (cs[sf] !== undefined && cs[sf] !== bs[sf]) {
        sPatch[sf] = cs[sf];
        sChanged = true;
      }
    });
    const bSt = Array.isArray(bs.stats) ? bs.stats : [bs.stats?.st, bs.stats?.ma, bs.stats?.en, bs.stats?.ag, bs.stats?.lu];
    const cSt = Array.isArray(cs.stats) ? cs.stats : [cs.stats?.st, cs.stats?.ma, cs.stats?.en, cs.stats?.ag, cs.stats?.lu];
    if (JSON.stringify(cSt) !== JSON.stringify(bSt)) {
      sPatch.stats = cSt;
      sChanged = true;
    }
    const bSk = (bs.skills || []).map((s) => (typeof s === "object" ? s.id : s));
    const cSk = (cs.skills || []).map((s) => (typeof s === "object" ? s.id : s));
    if (JSON.stringify(cSk) !== JSON.stringify(bSk)) {
      sPatch.skills = cSk;
      sChanged = true;
    }
    if (sChanged) {
      edits.push({ category: "joker_stock", key: `slot_${k}`, value: sPatch, old_value: bs });
    }
  }

  // 5. Inventory (normalized delta only)
  const normPayload = buildInventoryPayload();
  if (Object.keys(normPayload.stacks || {}).length > 0) {
    edits.push({ category: "inventory", key: "stacks", value: normPayload.stacks });
  }
  if (Object.keys(normPayload.owned_gear || {}).length > 0) {
    edits.push({ category: "inventory", key: "owned_gear", value: normPayload.owned_gear });
  }

  // 6. Compendium
  if (UNLOCK_COMPENDIUM_PENDING) {
    edits.push({ category: "compendium", key: "unlock_compendium", value: true });
  } else if (COMPENDIUM_DATA && base.compendium) {
    const bReg = JSON.stringify((base.compendium.registered || []).slice().sort((a, b) => a - b));
    const cReg = JSON.stringify((COMPENDIUM_DATA.registered || []).slice().sort((a, b) => a - b));
    if (bReg !== cReg) {
      edits.push({ category: "compendium", key: "registered", value: COMPENDIUM_DATA.registered });
    }
  }

  return edits;
}

async function saveActiveSaveFile(mode = _defaultSaveMode()) {
  if (!CURRENT_SAVE || !CURRENT_FILE_PATH) {
    alert("No active save file loaded.");
    return;
  }
  PENDING_SAVE_MODE = mode === "copy" ? "copy" : _defaultSaveMode();

  const risks = collectAllSequenceBreakRisks();
  if (risks.length > 0) {
    const listEl = document.getElementById("safetyWarningList");
    if (listEl) {
      listEl.innerHTML = risks.map((r) => `
        <div style="background:rgba(0,0,0,0.5); border-left:3px solid #FF9F1C; padding:8px 10px; border-radius:0 4px 4px 0; font-size:11px;">
          <div style="font-weight:800; color:var(--p5-white); margin-bottom:2px;">${escapeHtml(r.arcana)}: <span style="color:#FF9F1C;">${escapeHtml(r.badge)}</span></div>
          <div style="color:#A0A0B5;">${escapeHtml(r.detail)}</div>
        </div>
      `).join("");
    }
    const modal = document.getElementById("sequenceBreakSafetyModal");
    if (modal) {
      modal.classList.add("open");
      return;
    }
  }

  await executeSavePayload(false, PENDING_SAVE_MODE);
}

async function executeSavePayload(_skipReview, modeOverride) {
  if (!CURRENT_SAVE || !CURRENT_FILE_PATH) return;
  const mode = _defaultSaveMode() === "copy" ? "copy" : modeOverride || PENDING_SAVE_MODE || _defaultSaveMode();
  const headers = { "Content-Type": "application/json" };
  if (CURRENT_SESSION_TOKEN) headers["X-Session-Token"] = CURRENT_SESSION_TOKEN;

  try {
    const edits = collectTypedEdits();
    if (edits.length === 0) {
      // No edits: in_place returns no_change; copy returns original bytes
      const res = await fetch("/api/save", {
        method: "POST",
        headers,
        body: JSON.stringify({ mode }),
      });
      const result = await res.json();
      if (result.error) {
        alert("Save Failed: " + result.error);
        setStatus("Error: " + result.error);
        return;
      }
      _handleSaveSuccessResult(result);
      return;
    }

    // 1. Stage typed edits and prepare server-validated candidate + before/after receipt
    await fetch("/api/stage", { method: "POST", headers, body: JSON.stringify({ action: "clear" }) });
    const stageRes = await fetch("/api/stage", {
      method: "POST",
      headers,
      body: JSON.stringify({ action: "stage_batch", edits }),
    });
    const stageData = await stageRes.json();
    if (!stageRes.ok || stageData.error) {
      alert("Validation Error: " + (stageData.error || "Invalid staged edits"));
      setStatus("Error: " + (stageData.error || "Invalid staged edits"));
      return;
    }

    const prepRes = await fetch("/api/stage", {
      method: "POST",
      headers,
      body: JSON.stringify({ action: "prepare" }),
    });
    const prepData = await prepRes.json();
    if (!prepRes.ok || prepData.error) {
      alert("Candidate Validation Failed: " + (prepData.error || "Candidate rejected"));
      setStatus("Error: " + (prepData.error || "Candidate rejected"));
      return;
    }

    const receiptItems = (prepData.staged_changes || []).map((ch) => ({
      category: ch.category,
      name: ch.field,
      from: ch.old_value,
      to: ch.new_value,
    }));
    showPendingChangesModal(receiptItems, () => _confirmAndCommitReviewed(prepData, mode), mode);
  } catch (err) {
    console.error("Save error:", err);
    setStatus("Failed to save changes.");
  }
}

async function _confirmAndCommitReviewed(prepData, mode) {
  const headers = { "Content-Type": "application/json" };
  if (CURRENT_SESSION_TOKEN) headers["X-Session-Token"] = CURRENT_SESSION_TOKEN;

  setStatus("Confirming reviewed candidate & re-signing save...");
  const confRes = await fetch("/api/stage", {
    method: "POST",
    headers,
    body: JSON.stringify({
      action: "confirm",
      stage_token: prepData.stage_token,
      patch_digest: prepData.patch_digest,
    }),
  });
  const confData = await confRes.json();
  if (!confRes.ok || confData.error) {
    alert("Review Confirmation Failed: " + (confData.error || "Stale review"));
    return;
  }

  const res = await fetch("/api/save", {
    method: "POST",
    headers,
    body: JSON.stringify({ stage_token: prepData.stage_token, mode }),
  });
  const result = await res.json();
  if (res.status === 409 || result.conflict) {
    showConflictModal(result.error || "Save conflict: File was modified externally or P5R is running.");
    setStatus("Save conflict detected.");
    return;
  }
  if (!res.ok || result.error) {
    alert("Save Failed: " + (result.error || "Unknown error"));
    setStatus("Error: " + (result.error || "Unknown error"));
    return;
  }
  _handleSaveSuccessResult(result);
}

function _handleSaveSuccessResult(result) {
  if (result.token) CURRENT_SESSION_TOKEN = result.token;
  updateIntegrityBadge(result.integrity);

  if (result.status === "no_change" && !result.download_data) {
    setStatus("No changes to save; file on disk untouched.");
    alert("No changes were made — the save file on disk was left untouched.");
    return;
  }

  if (result.mode === "in_place") {
    refreshBackups();
    STAGED_DIRTY.clear();
    refreshStagedBadge();
    UNLOCK_COMPENDIUM_PENDING = false;
    window.__INVENTORY_BASELINE = JSON.stringify(INVENTORY_ITEM_COUNTS);
    window.__LOAD_BASELINE = JSON.parse(JSON.stringify(CURRENT_SAVE));
    if (result.notice) renderSameSaveNotice(result.notice);
    setStatus(`Saved ${_saveSourceBasename()}. Backup: ${result.backup_path || result.backup}`);
    alert(`Saved to:\n${CURRENT_FILE_PATH}\n\nBackup:\n${result.backup_path || result.backup}`);
    return;
  }

  if (result.download_data) {
    const blob = new Blob([Uint8Array.from(atob(result.download_data), (c) => c.charCodeAt(0))], { type: "application/octet-stream" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = _suggestedCopyName();
    document.body.appendChild(a);
    a.click();
    a.remove();

    if (result.backup_zip_data) {
      setTimeout(() => {
        const zipBlob = new Blob([Uint8Array.from(atob(result.backup_zip_data), (c) => c.charCodeAt(0))], { type: "application/zip" });
        const zipLink = document.createElement("a");
        zipLink.href = URL.createObjectURL(zipBlob);
        zipLink.download = result.backup_zip_name || "DATA_backup.zip";
        document.body.appendChild(zipLink);
        zipLink.click();
        zipLink.remove();
      }, 250);
    }

    setStatus(`Export requested as ${a.download}. The original save is unchanged.`);
    alert(`Save the exported copy as ${a.download} in the download prompt. P5R will still load the original slot unless you replace it separately.`);
  }
}

// Backups (session-scoped)
async function refreshBackups() {
  try {
    const select = document.getElementById("backupSelectDropdown");
    if (!select) return;
    if (!CURRENT_SESSION_TOKEN) {
      select.innerHTML = `<option value="">-- Load a save to view backups --</option>`;
      return;
    }
    const res = await fetch("/api/backups", {
      headers: { "X-Session-Token": CURRENT_SESSION_TOKEN },
    });
    const data = await res.json();
    select.innerHTML = "";
    if (data.backups && data.backups.length > 0) {
      data.backups.forEach((b) => {
        const opt = document.createElement("option");
        opt.value = b;
        opt.textContent = ` ${b}`;
        select.appendChild(opt);
      });
    } else {
      select.innerHTML = `<option value="">-- No backups created yet --</option>`;
    }
  } catch (err) {
    console.error("Backups error:", err);
  }
}

async function restoreSelectedBackup() {
  const bname = document.getElementById("backupSelectDropdown").value;
  if (!bname) {
    alert("Select a backup first.");
    return;
  }
  if (!confirm(`Restore ${bname}? The current state will be backed up first.`)) return;
  const restorePath = CURRENT_FILE_PATH;
  const restoreToken = CURRENT_SESSION_TOKEN;

  try {
    const headers = { "Content-Type": "application/json" };
    if (CURRENT_SESSION_TOKEN) headers["X-Session-Token"] = CURRENT_SESSION_TOKEN;
    const res = await fetch("/api/restore", {
      method: "POST",
      headers,
      body: JSON.stringify({ backup_name: bname }),
    });
    const data = await res.json();
    if (res.status === 409 || data.conflict) {
      showConflictModal(data.error || "Restore conflict: Target save was modified externally or P5R is running.");
      return;
    }
    if (!res.ok || data.error) {
      alert("Restore Failed: " + (data.error || "Unknown error"));
      return;
    }
    if (data.integrity) updateIntegrityBadge(data.integrity);
    alert(`✔ Save restored from ${bname}! Safety backup: ${data.safety_backup}`);
    if (CURRENT_SESSION_TOKEN === restoreToken) await loadSaveFile(restorePath);
  } catch (err) {
    console.error("Restore error:", err);
    alert("Restore failed: " + err);
  }
}

function updateIntegrityBadge(integrity) {
  const pill = document.getElementById("sidebarHealthPill");
  const text = document.getElementById("sidebarHealthText");
  if (pill) pill.classList.toggle("ok", Boolean(integrity?.ok));
  if (text) text.textContent = !integrity ? "NOT CHECKED" :
    integrity.ok ? "AES + CRC VERIFIED" : "INTEGRITY MISMATCH";

  const badge = document.getElementById("integrityBadge");
  if (!badge) return;
  if (!integrity) {
    badge.style.display = "none";
    return;
  }
  badge.style.display = "inline-block";
  if (integrity.ok) {
    badge.className = "badge-valid";
    badge.textContent = "INTEGRITY: VERIFIED (CRC+AES)";
    badge.title = "File CRC32, Inner Data CRC32, and AES-256-CBC flags verified.";
  } else {
    badge.className = "badge-degraded";
    badge.textContent = "INTEGRITY: DEGRADED";
    badge.title = "One or more save container checks failed.";
  }
}

function openInspectorModal() {
  const modal = document.getElementById("inspectorModal");
  if (modal) {
    modal.classList.add("open");
    refreshInspector();
  }
}

function closeInspectorModal(e) {
  if (e && e.target !== e.currentTarget) return;
  const modal = document.getElementById("inspectorModal");
  if (modal) modal.classList.remove("open");
}

function openCompareModal() {
  const modal = document.getElementById("compareModal");
  if (modal) {
    modal.classList.add("open");
    populateCompareDropdown();
  }
}

function closeCompareModal(e) {
  if (e && e.target !== e.currentTarget) return;
  const modal = document.getElementById("compareModal");
  if (modal) modal.classList.remove("open");
}

function openStagedReviewModal() {
  const modal = document.getElementById("stagedReviewModal");
  if (modal) {
    modal.classList.add("open");
    renderStagedReviewTable();
  }
}

function closeStagedReviewModal(e) {
  if (e && e.target !== e.currentTarget) return;
  const modal = document.getElementById("stagedReviewModal");
  if (modal) modal.classList.remove("open");
}

function showConflictModal(message) {
  const msgEl = document.getElementById("conflictModalMessage");
  if (msgEl) msgEl.textContent = message;
  const modal = document.getElementById("conflictModal");
  if (modal) modal.classList.add("open");
}

function closeConflictModal(e) {
  if (e && e.target !== e.currentTarget) return;
  const modal = document.getElementById("conflictModal");
  if (modal) modal.classList.remove("open");
}

function refreshStagedBadge() {
  const badge = document.getElementById("stagedDirtyBadge");
  const discBtn = document.getElementById("discardStagedBtn");
  const count = STAGED_DIRTY.size + (UNLOCK_COMPENDIUM_PENDING ? 1 : 0);
  if (badge) {
    if (count > 0) {
      badge.style.display = "inline-block";
      badge.textContent = `● ${count} STAGED (REVIEW)`;
    } else {
      badge.style.display = "none";
    }
  }
  if (discBtn) {
    discBtn.style.display = count > 0 ? "inline-flex" : "none";
  }
}

function discardStagedChanges() {
  if (!confirm("Discard all pending edits and reload from the on-disk save baseline?")) return;
  STAGED_DIRTY.clear();
  UNLOCK_COMPENDIUM_PENDING = false;
  refreshStagedBadge();
  if (CURRENT_FILE_PATH) loadSaveFile();
}

function toggleReducedMotion() {
  document.body.classList.toggle("reduced-motion");
  const isReduced = document.body.classList.contains("reduced-motion");
  try {
    localStorage.setItem("coh_reduced_motion", isReduced ? "1" : "0");
  } catch (e) {}
  setStatus(isReduced ? "Reduced Motion enabled." : "Persona 5 animations restored.");
}

(function initA11y() {
  try {
    if (localStorage.getItem("coh_reduced_motion") === "1") {
      document.body.classList.add("reduced-motion");
    }
  } catch (e) {}
})();

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    document.querySelectorAll(".p5-modal-backdrop.open").forEach((m) => m.classList.remove("open"));
    return;
  }
  if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT" || e.target.tagName === "TEXTAREA") return;
  const stageMap = {
    "1": "daily_life",
    "2": "velvet_room",
    "3": "confidants",
    "4": "inventory",
    "5": "compendium",
    "6": "god_presets",
    "7": "rescue_vault",
  };
  if (stageMap[e.key] && typeof switchStage === "function") {
    switchStage(stageMap[e.key]);
  }
});

async function refreshInspector() {
  const container = document.getElementById("inspectorContent");
  if (!container) return;
  container.innerHTML = `<div style="text-align:center; padding:30px; color:#888;">Scanning binary save structure...</div>`;

  try {
    const headers = {};
    if (CURRENT_SESSION_TOKEN) headers["X-Session-Token"] = CURRENT_SESSION_TOKEN;
    const res = await fetch("/api/inspect", { headers });
    const insp = await res.json();
    if (!res.ok || insp.error) {
      container.innerHTML = `<div class="audit-card" style="border-left-color:#FF5E5B;">
        <strong style="color:#FF5E5B;">INSPECTOR NOTICE:</strong> ${escapeHtml(insp.error || "Unauthorized")}
      </div>`;
      return;
    }

    const isClean = (insp.integrity_grade === "CLEAN" || insp.status === "valid");
    const statusBadge = isClean
      ? `<span class="badge-valid">INTEGRITY: GRADE A (CLEAN &amp; VERIFIED)</span>`
      : `<span class="badge-degraded">INTEGRITY: DEGRADED</span>`;

    const procAlert = insp.process_status?.p5r_running
      ? `<div class="audit-card" style="border-left-color:#FF5E5B; margin-bottom:12px;">
          <strong style="color:#FF5E5B;">⚠️ P5R.exe IS CURRENTLY RUNNING!</strong> Close the game before writing changes.
         </div>`
      : `<div class="audit-card" style="border-left-color:var(--p5-green); margin-bottom:12px;">
          <strong style="color:var(--p5-yellow);">✔ GAME PROCESS CLOSED:</strong> Environment is safe for atomic disk replacement.
         </div>`;

    const containerInfo = insp.container || {};
    const quick = insp.quick_info || {};
    const mirror = insp.compendium_mirror || {};
    const prog = insp.progression || {};

    container.innerHTML = `
      ${procAlert}
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        ${statusBadge}
        <span style="font-size:12px; font-family:monospace; color:#888;">${escapeHtml(insp.file_path || "Active Session")}</span>
      </div>

      <div class="grid-2" style="gap:14px; margin-bottom:14px;">
        <div class="audit-card">
          <div style="font-family:var(--font-p5); font-size:16px; color:var(--p5-yellow); margin-bottom:6px;">FILE &amp; CONTAINER</div>
          <div style="font-size:12px; line-height:1.6; color:#DDD;">
            <strong>Size:</strong> ${(insp.file_size || 0).toLocaleString()} bytes<br>
            <strong>Protagonist:</strong> ${escapeHtml(quick.protagonist_name || "—")}<br>
            <strong>Group Name:</strong> ${escapeHtml(quick.group_name || "—")}<br>
            <strong>Date / Calendar:</strong> ${escapeHtml(quick.day || "—")}<br>
            <strong>Current Yen:</strong> ¥${(quick.money || 0).toLocaleString()}
          </div>
        </div>

        <div class="audit-card">
          <div style="font-family:var(--font-p5); font-size:16px; color:var(--p5-yellow); margin-bottom:6px;">CRYPTOGRAPHIC CHECKSUMS</div>
          <div style="font-size:12px; line-height:1.6; color:#DDD;">
            <strong>Header CRC32:</strong> ${containerInfo.file_crc_ok ? '<span style="color:var(--p5-yellow);">MATCH ✔</span>' : '<span style="color:#FF5E5B;">MISMATCH ✘</span>'} (${containerInfo.file_crc || "0x0"})<br>
            <strong>Payload CRC32:</strong> ${containerInfo.data_crc_ok ? '<span style="color:var(--p5-yellow);">MATCH ✔</span>' : '<span style="color:#FF5E5B;">MISMATCH ✘</span>'} (${containerInfo.data_crc || "0x0"})<br>
            <strong>Compendium Mask:</strong> ${mirror.in_sync ? '<span style="color:var(--p5-yellow);">MIRROR IN SYNC ✔</span>' : '<span style="color:#FF5E5B;">DIVERGENCE ✘</span>'}<br>
            <strong>Registered Personas:</strong> ${mirror.primary_registered_count || 0} / 224 live bits<br>
            <strong>Stock Personas:</strong> ${prog.personas_in_stock || 0} active slots
          </div>
        </div>
      </div>
    `;
  } catch (err) {
    container.innerHTML = `<div style="color:#FF5E5B; padding:20px;">Failed to fetch inspection report: ${escapeHtml(err)}</div>`;
  }
}

let COMPARE_TARGET_PATH = null;
let compareGeneration = 0;
let compareFile = null;

function resetCompareResult() {
  compareGeneration += 1;
  COMPARE_TARGET_PATH = null;
  const transfer = document.getElementById("transferControls");
  if (transfer) transfer.style.display = "none";
}

function selectCompareTarget() {
  compareFile = null;
  resetCompareResult();
  const content = document.getElementById("compareContent");
  if (content) content.textContent = "Press Compare to see differences.";
}

function onCompareFileSelected(event) {
  const selected = event.target.files?.[0];
  if (!selected) return;
  event.target.value = "";
  const target = document.getElementById("compareTargetSelect");
  if (target) target.value = "";
  resetCompareResult();
  const content = document.getElementById("compareContent");
  compareFile = selected.size <= 5 * 1024 * 1024 ? selected : null;
  if (content) content.textContent = compareFile
    ? `Selected ${compareFile.name}. Press Compare to see differences.`
    : "That file exceeds the 5 MB save limit.";
}

async function populateCompareDropdown() {
  selectCompareTarget();
  const select = document.getElementById("compareTargetSelect");
  if (!select) return;
  try {
    const res = await fetch("/api/discovery");
    const data = await res.json();
    select.innerHTML = `<option value="">-- Select comparison target save --</option>`;
    (data.saves || []).forEach((s) => {
      if (s !== CURRENT_FILE_PATH) {
        const opt = document.createElement("option");
        opt.value = s;
        opt.textContent = s;
        select.appendChild(opt);
      }
    });
  } catch (e) {}
}

async function runSaveComparison() {
  const select = document.getElementById("compareTargetSelect");
  const targetPath = select ? select.value : "";
  const container = document.getElementById("compareContent");
  const pickedFile = compareFile;
  resetCompareResult();
  const generation = compareGeneration;
  const token = CURRENT_SESSION_TOKEN;
  if ((!targetPath && !pickedFile) || !container || !token) {
    alert("Load a save and select a target to compare against.");
    return;
  }
  container.innerHTML = `<div style="text-align:center; padding:30px; color:#888;">Comparing binary payloads...</div>`;

  try {
    const headers = { "Content-Type": "application/json" };
    headers["X-Session-Token"] = token;
    let requestBody = { target_path: targetPath };
    if (pickedFile) {
      const encoded = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
        reader.onerror = reject;
        reader.readAsDataURL(pickedFile);
      });
      requestBody = { target_name: pickedFile.name, target_data: encoded };
    }
    if (generation !== compareGeneration || token !== CURRENT_SESSION_TOKEN) return;
    const res = await fetch("/api/compare", {
      method: "POST",
      headers,
      body: JSON.stringify(requestBody),
    });
    const cmp = await res.json();
    if (generation !== compareGeneration || token !== CURRENT_SESSION_TOKEN) return;
    if (!res.ok || cmp.error) {
      container.innerHTML = `<div class="audit-card" style="border-left-color:#FF5E5B;">${escapeHtml(cmp.error || "Comparison failed")}</div>`;
      return;
    }

    const meta = cmp.metadata_diff || {};
    const moneyDiff = meta.money;
    const money = value => "JPY " + Number(value).toLocaleString();
    const compDiff = cmp.compendium_diff || { count_a: 0, count_b: 0, only_in_b: [] };
    const invDiff = cmp.inventory_diff || {};

    let diffRows = "";
    diffRows += `<tr>
      <td>Yen Balance</td>
      <td class="delta-old">¥${moneyDiff ? money(moneyDiff.a) : "Unchanged"}</td>
      <td class="delta-new">¥${moneyDiff ? money(moneyDiff.b) : "Unchanged"}</td>
    </tr>`;
    diffRows += `<tr>
      <td>Compendium Registered</td>
      <td class="delta-old">${compDiff.count_a || 0}</td>
      <td class="delta-new">${compDiff.count_b || 0} (+${(compDiff.only_in_b || []).length} in target)</td>
    </tr>`;
    diffRows += `<tr>
      <td>Inventory Delta</td>
      <td class="delta-old">—</td>
      <td class="delta-new">${Object.keys(invDiff).length} items differ</td>
    </tr>`;

    container.innerHTML = `
      <div class="audit-card" style="margin-bottom:14px;">
        <div style="font-size:12px; color:#AAA; margin-bottom:6px;">
          <strong>Active Baseline:</strong> ${escapeHtml(cmp.labels?.a || "Current")} vs <strong>Donor Target:</strong> ${escapeHtml(cmp.labels?.b || "Target")}
        </div>
        <table class="p5-table">
          <thead><tr><th>CATEGORY</th><th>ACTIVE SAVE</th><th>TARGET SAVE</th></tr></thead>
          <tbody>${diffRows}</tbody>
        </table>
      </div>
      ${pickedFile ? "<p>Browse compares a copy for inspection only. Choose a listed disk slot to use Transfer.</p>" : ""}
    `;
    const transfer = document.getElementById("transferControls");
    if (!pickedFile) {
      COMPARE_TARGET_PATH = targetPath;
      if (transfer) transfer.style.display = "flex";
    }
  } catch (err) {
    if (generation === compareGeneration && token === CURRENT_SESSION_TOKEN) {
      container.textContent = `Comparison failed: ${err}`;
    }
  }
}

async function executeSemanticTransfer() {
  if (!COMPARE_TARGET_PATH) {
    alert("No comparison target save active.");
    return;
  }
  const opts = {
    money: !!document.getElementById("transferMoneyCheck")?.checked,
    social_stats: !!document.getElementById("transferStatsCheck")?.checked,
    compendium: !!document.getElementById("transferCompendiumCheck")?.checked,
    inventory: !!document.getElementById("transferInventoryCheck")?.checked,
  };
  if (!opts.money && !opts.social_stats && !opts.compendium && !opts.inventory) {
    alert("Please check at least one module to transfer.");
    return;
  }

  try {
    const headers = { "Content-Type": "application/json" };
    if (CURRENT_SESSION_TOKEN) headers["X-Session-Token"] = CURRENT_SESSION_TOKEN;

    const previewRes = await fetch("/api/transfer", {
      method: "POST",
      headers,
      body: JSON.stringify({
        action: "preview",
        source_path: COMPARE_TARGET_PATH,
        transfer_options: opts,
      }),
    });
    const previewData = await previewRes.json();
    if (!previewRes.ok || previewData.error || !previewData.transfer_enabled) {
      alert("Transfer unavailable: " + (previewData.error || "Transfer failed candidate validation."));
      return;
    }

    const lines = (previewData.preview_diff || []).map((d) => `${d.category}.${d.field}: ${JSON.stringify(d.old_value)} -> ${JSON.stringify(d.new_value)}`);
    let confirmMsg = "CONFIRM DATA TRANSFER:\n";
    if (previewData.warnings?.length) confirmMsg += "WARNINGS:\n- " + previewData.warnings.join("\n- ") + "\n\n";
    if (previewData.refused_changes?.length) confirmMsg += "EXCLUDED:\n- " + previewData.refused_changes.slice(0, 5).map((r) => r.reason).join("\n- ") + "\n\n";
    confirmMsg += lines.join("\n") + "\n\nProceed?";
    if (!confirm(confirmMsg)) return;

    const commitRes = await fetch("/api/transfer", {
      method: "POST",
      headers,
      body: JSON.stringify({
        action: "confirm",
        source_path: COMPARE_TARGET_PATH,
        transfer_token: previewData.transfer_token,
      }),
    });
    const commitData = await commitRes.json();
    if (!commitRes.ok || commitData.error) {
      alert("Transfer rejected: " + (commitData.error || "Unknown error"));
      return;
    }

    const resObj = commitData.result || {};
    if (resObj.download_data && !resObj.destination_written_to_disk) {
      _handleSaveSuccessResult(resObj);
    } else {
      alert("Transfer successful! Changes committed to disk.");
      closeCompareModal();
      if (CURRENT_FILE_PATH) loadSaveFile();
    }
  } catch (err) {
    alert("Transfer error (no retry issued): " + err);
  }
}

async function renderStagedReviewTable() {
  const container = document.getElementById("stagedTableContainer");
  if (!container) return;
  container.innerHTML = `<div style="text-align:center; padding:20px; color:#888;">Auditing staged modifications...</div>`;

  try {
    const edits = collectTypedEdits();
    if (edits.length === 0) {
      container.innerHTML = `<div class="audit-card" style="text-align:center; padding:25px;">
        <strong style="color:var(--p5-yellow);">NO CHANGES STAGED</strong><br>
        <span style="font-size:12px; color:#888;">Active memory matches the loaded save baseline.</span>
      </div>`;
      return;
    }

    const rowsHtml = edits.map((ch) => `<tr>
      <td style="font-weight:700; color:var(--p5-yellow);">${escapeHtml(ch.category)}</td>
      <td>${escapeHtml(ch.key)}</td>
      <td class="delta-old">${escapeHtml(JSON.stringify(ch.old_value ?? "—"))}</td>
      <td class="delta-new">${escapeHtml(JSON.stringify(ch.value))}</td>
    </tr>`).join("");

    container.innerHTML = `
      <table class="p5-table">
        <thead>
          <tr><th>CATEGORY</th><th>FIELD / ITEM</th><th>BASELINE VALUE</th><th>STAGED CANDIDATE</th></tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;
  } catch (err) {
    container.innerHTML = `<div style="color:#FF5E5B; padding:15px;">Failed to load staged changes: ${escapeHtml(err)}</div>`;
  }
}
