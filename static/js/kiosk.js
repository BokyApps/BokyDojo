"use strict";

/* Check-in grid — TODO 1.7, decision D1.
 *
 * A tap marks one student and turns the tile green. There is no submit button:
 * the queue moves at the speed of the line, and an instructor holding the phone
 * is not going to remember to press Save at the end.
 *
 * ⚠ Marks go through the same offline queue as the roster (1.6.2) and the same
 * sync endpoint, so a tap in a hall with no wifi is queued rather than lost. The
 * tile turns green immediately either way — optimistic, because the student is
 * standing there and the truthful answer to "am I checked in" is yes, somebody
 * recorded it. The status line says whether it has reached the server yet. */

import { createSyncManager } from "./attendance-sync.js";
import { store } from "./attendance-queue.js";

function csrfToken(form) {
  return form.querySelector("[name=csrfmiddlewaretoken]").value;
}

document.addEventListener("DOMContentLoaded", function () {
  const grid = document.getElementById("kiosk-grid");
  if (!grid) return;
  const status = document.getElementById("kiosk-status");
  const undoDialog = document.getElementById("kiosk-undo-dialog");
  const undoMessage = document.getElementById("kiosk-undo-message");
  const markUrl = grid.dataset.markUrl;

  const msgPending = grid.dataset.msgPending || "{n} waiting to save";
  const msgOffline = grid.dataset.msgOffline || "Offline — taps are saved";
  const msgError = grid.dataset.msgError || "Some taps were not accepted — see the instructor";
  const msgUndoPrompt = grid.dataset.msgUndoPrompt || "Undo check-in for {name}?";

  function showState({ pending }) {
    if (pending) {
      status.textContent = msgPending.replace("{n}", String(pending));
    } else {
      status.textContent = navigator.onLine ? "" : msgOffline;
    }
  }

  /* Student ids and target status the server refused outright. */
  const failed = new Map();

  function setTileVisual(tile, checkedIn, { error = false } = {}) {
    tile.dataset.checked = checkedIn ? "1" : "0";
    tile.setAttribute("aria-pressed", checkedIn ? "true" : "false");
    tile.classList.remove("border-gray-200", "border-green-700", "border-red-700");
    if (error) {
      tile.classList.add("border-red-700");
    } else if (checkedIn) {
      tile.classList.add("border-green-700");
    } else {
      tile.classList.add("border-gray-200");
    }
    const check = tile.querySelector(".kiosk-check");
    if (check) check.classList.toggle("invisible", !checkedIn);
  }

  function revert(restoreChecked, studentId) {
    const tile = grid.querySelector('[data-student-id="' + studentId + '"]');
    if (!tile) return;
    setTileVisual(tile, restoreChecked, { error: true });
  }

  function drainFailures() {
    if (!failed.size) return;
    failed.forEach(revert);
    failed.clear();
    status.textContent = msgError;
  }

  const manager = createSyncManager({
    store,
    scope: markUrl,
    onState: showState,
    async transport(payload) {
      /* Same-origin, same shape as the roster's transport. The endpoint is
       * checked rather than trusted because it comes back out of IndexedDB,
       * which page script could have written to. */
      if (!payload.endpoint.startsWith("/sessions/")) {
        throw new Error("Invalid mark endpoint");
      }
      const nextStatus = payload.status === "absent" ? "absent" : "present";
      const body = new URLSearchParams();
      body.set("student_id", payload.studentId);
      body.set("status", nextStatus);
      body.set("client_generated_id", payload.clientId);
      const response = await fetch(payload.endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": csrfToken(grid),
        },
        body,
      });
      if (response.status >= 400 && response.status < 500) {
        failed.set(payload.studentId, nextStatus === "absent");
        return { conflicts: 0 };
      }
      if (!response.ok) throw new Error("Mark failed (" + response.status + ")");
      return { conflicts: 0 };
    },
  });

  async function enqueueTap(tile, nextStatus) {
    setTileVisual(tile, nextStatus === "present");
    await manager.enqueue({
      endpoint: markUrl,
      studentId: tile.dataset.studentId,
      status: nextStatus,
      clientId: crypto.randomUUID(),
    });
    if (navigator.onLine) {
      await manager.flush();
      drainFailures();
    }
  }

  let pendingUndoTile = null;
  if (undoDialog) {
    undoDialog.addEventListener("close", async function () {
      const choice = undoDialog.returnValue;
      undoDialog.returnValue = "";
      const target = pendingUndoTile;
      pendingUndoTile = null;
      if (choice === "undo" && target) {
        await enqueueTap(target, "absent");
      }
    });
  }

  grid.addEventListener("click", async function (event) {
    const tile = event.target.closest(".kiosk-tile");
    if (!tile) return;

    if (tile.dataset.checked === "1") {
      if (!undoDialog || typeof undoDialog.showModal !== "function") return;
      pendingUndoTile = tile;
      if (undoMessage) {
        const name = tile.dataset.studentName || "";
        undoMessage.textContent = msgUndoPrompt.replace("{name}", name);
      }
      undoDialog.showModal();
      return;
    }

    await enqueueTap(tile, "present");
  });

  window.addEventListener("online", async () => {
    await manager.flush();
    drainFailures();
  });
  manager.state();
});
