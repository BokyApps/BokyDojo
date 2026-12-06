"use strict";

import { createSyncManager } from "./attendance-sync.js";
import { store } from "./attendance-queue.js";

function csrfToken(form) {
  return form.querySelector("[name=csrfmiddlewaretoken]").value;
}

/* The sync banner's class attribute is replaced wholesale on every state
 * change, so its styling lives here as well as in the template. Keep the base
 * in step with #sync-status in templates/attendance/roster.html.
 *
 * The tone strings are written out literally at each call site rather than
 * assembled from parts — Tailwind's content scanner only sees whole class names
 * in the source, so `"border-" + colour` would be purged from the build. */
function stateClass(tone) {
  return "mb-3 border-l-2 px-3 py-2 text-sm " + tone;
}

function showNotice(statusEl, resolveButton, text, tone, showResolve = false) {
  statusEl.textContent = text;
  statusEl.className = stateClass(tone);
  resolveButton.hidden = !showResolve;
}

document.addEventListener("DOMContentLoaded", async function () {
  const form = document.getElementById("roster-form");
  if (!form) return;
  const status = document.getElementById("sync-status");
  const resolveButton = document.getElementById("sync-resolve");
  const markedCounter = document.getElementById("roster-marked-count");

  const msgSynced = form.dataset.msgSynced || "All attendance saved";
  const msgSaving = form.dataset.msgSaving || "Saving…";
  const msgPending = form.dataset.msgPending || "{n} waiting to save when online";
  const msgOffline = form.dataset.msgOffline || "Offline — marks are saved on this device";
  const msgConflicts = form.dataset.msgConflicts || "{n} conflict(s) — reload to review";
  const msgRestored = form.dataset.msgRestored || "Restored unsaved marks from this device";

  const draftKey =
    "bokydojo-roster-draft:" + (form.dataset.syncOwner || "") + ":" + (form.dataset.syncUrl || "");

  function loadDraft() {
    try {
      const raw = sessionStorage.getItem(draftKey);
      return raw ? JSON.parse(raw) : {};
    } catch (_error) {
      return {};
    }
  }

  function saveDraft(draft) {
    try {
      if (Object.keys(draft).length === 0) {
        sessionStorage.removeItem(draftKey);
      } else {
        sessionStorage.setItem(draftKey, JSON.stringify(draft));
      }
    } catch (_error) {
      // Ignore storage quota errors in constrained webviews.
    }
  }

  function updateMarkedCount() {
    if (!markedCounter) return;
    const total = markedCounter.dataset.total || "0";
    const marked = form.querySelectorAll("input[type=radio]:checked").length;
    const template = markedCounter.dataset.labelTemplate || "{marked} of {total} marked";
    markedCounter.textContent = template.replace("{marked}", String(marked)).replace("{total}", total);
  }

  function currentDraftFromDom() {
    const draft = {};
    const seen = new Set();
    form.querySelectorAll("input[type=radio][data-student-id]").forEach(function (radio) {
      const studentId = radio.dataset.studentId;
      if (seen.has(studentId)) return;
      seen.add(studentId);
      const checked = form.querySelector(
        'input[type=radio][data-student-id="' + studentId + '"]:checked',
      );
      const saved = radio.dataset.savedStatus || "";
      if (checked && checked.value !== saved) {
        draft[studentId] = checked.value;
      }
    });
    return draft;
  }

  function persistDraftFromDom() {
    saveDraft(currentDraftFromDom());
  }

  function showState({ pending, conflicts }) {
    if (conflicts) {
      showNotice(
        status,
        resolveButton,
        msgConflicts.replace("{n}", String(conflicts)),
        "border-red-700 bg-red-50 text-red-900",
        true,
      );
    } else if (pending) {
      showNotice(
        status,
        resolveButton,
        msgPending.replace("{n}", String(pending)),
        "border-amber-500 bg-amber-50 text-amber-900",
        false,
      );
    } else {
      showNotice(
        status,
        resolveButton,
        navigator.onLine ? msgSynced : msgOffline,
        "border-green-700 bg-green-50 text-green-900",
        false,
      );
    }
  }

  function applyFlushedResults(response) {
    const results = Array.isArray(response && response.results) ? response.results : [];
    const draft = loadDraft();
    for (const entry of results) {
      if (!entry || !entry.student_id || entry.state === "conflict") continue;
      if (typeof entry.version === "string") {
        form
          .querySelectorAll('input[type=radio][data-student-id="' + entry.student_id + '"]')
          .forEach(function (radio) {
            radio.dataset.baseVersion = entry.version;
            if (entry.status) {
              radio.dataset.savedStatus = entry.status === "visiting" ? "present" : entry.status;
            }
          });
      }
      delete draft[entry.student_id];
    }
    saveDraft(draft);
    updateMarkedCount();
  }

  const manager = createSyncManager({
    store,
    scope: form.dataset.syncOwner,
    onState: showState,
    onFlushed(_item, response) {
      applyFlushedResults(response);
    },
    async transport(payload) {
      if (!payload.endpoint.startsWith("/api/attendance/sessions/")) {
        throw new Error("Invalid sync endpoint");
      }
      const response = await fetch(payload.endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken(form),
        },
        body: JSON.stringify({ marks: payload.marks }),
      });
      if (!response.ok) throw new Error("Sync failed (" + response.status + ")");
      return response.json();
    },
  });

  function collectMarks({ onlyDirty }) {
    const marks = [];
    form.querySelectorAll("input[type=radio]:checked").forEach(function (radio) {
      if (onlyDirty && radio.value === (radio.dataset.savedStatus || "")) return;
      marks.push({
        student_id: radio.dataset.studentId,
        status: radio.value,
        client_generated_id: crypto.randomUUID(),
        base_version: radio.dataset.baseVersion || "",
      });
    });
    return marks;
  }

  let autoSaveTimer = null;
  async function syncCheckedMarks({ onlyDirty }) {
    const marks = collectMarks({ onlyDirty });
    if (!marks.length) return;
    if (navigator.onLine) {
      showNotice(
        status,
        resolveButton,
        msgSaving,
        "border-gray-300 bg-gray-100 text-gray-700",
        false,
      );
    }
    await manager.enqueue({ endpoint: form.dataset.syncUrl, marks });
    if (navigator.onLine) {
      await manager.flush();
    }
  }

  function scheduleAutoSave() {
    if (autoSaveTimer) clearTimeout(autoSaveTimer);
    autoSaveTimer = setTimeout(() => {
      autoSaveTimer = null;
      syncCheckedMarks({ onlyDirty: true });
    }, 650);
  }

  resolveButton.addEventListener("click", async function () {
    await manager.discardConflicts();
    saveDraft({});
    window.location.reload();
  });

  form.querySelectorAll("[data-mark-all-status]").forEach(function (button) {
    button.addEventListener("click", function () {
      const requested = button.dataset.markAllStatus;
      form.querySelectorAll("input[type=radio]").forEach(function (radio) {
        if (radio.disabled) return;
        radio.checked = requested !== "" && radio.value === requested;
      });
      updateMarkedCount();
      persistDraftFromDom();
      if (requested !== "") {
        scheduleAutoSave();
      }
    });
  });

  form.addEventListener("change", function (event) {
    if (event.target && event.target.matches("input[type=radio]")) {
      updateMarkedCount();
      persistDraftFromDom();
      scheduleAutoSave();
    }
  });

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (autoSaveTimer) {
      clearTimeout(autoSaveTimer);
      autoSaveTimer = null;
    }
    let marks = collectMarks({ onlyDirty: true });
    if (!marks.length) marks = collectMarks({ onlyDirty: false });
    if (!marks.length) return;
    await manager.enqueue({ endpoint: form.dataset.syncUrl, marks });
    if (navigator.onLine) {
      await manager.flush();
    }
  });

  const restoredDraft = loadDraft();
  let restoredAny = false;
  for (const [studentId, value] of Object.entries(restoredDraft)) {
    const target = form.querySelector(
      'input[type=radio][data-student-id="' + studentId + '"][value="' + value + '"]',
    );
    if (target && !target.disabled && !target.checked) {
      target.checked = true;
      restoredAny = true;
    }
  }
  updateMarkedCount();

  window.addEventListener("online", () => manager.flush());
  await manager.state();
  if (restoredAny) {
    showNotice(status, resolveButton, msgRestored, "border-amber-500 bg-amber-50 text-amber-900");
  }
  if (navigator.onLine) await manager.flush();
});