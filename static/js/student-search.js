"use strict";

(function () {
  const searchInput = document.getElementById("student-quick-search");
  const listContainer = document.getElementById("student-list-cards");
  const instantBox = document.getElementById("student-instant-results");
  const instantList = document.getElementById("student-instant-list");
  const bulkToggle = document.querySelector("[data-bulk-toggle]");
  const bulkItems = () => document.querySelectorAll(".bulk-select-item");
  const bulkPanel = document.querySelector("[data-bulk-panel]");

  function setBulkVisible(visible) {
    bulkItems().forEach((el) => el.classList.toggle("hidden", !visible));
    if (bulkPanel) {
      bulkPanel.classList.toggle("hidden", !visible);
    }
    if (bulkToggle) {
      bulkToggle.setAttribute("aria-expanded", visible ? "true" : "false");
    }
  }

  if (bulkToggle) {
    const anyChecked = Array.from(document.querySelectorAll('input[name="student_ids"]')).some(
      (box) => box.checked
    );
    setBulkVisible(anyChecked);
    bulkToggle.addEventListener("click", () => {
      const currentlyHidden =
        bulkPanel ? bulkPanel.classList.contains("hidden") : bulkToggle.getAttribute("aria-expanded") !== "true";
      setBulkVisible(currentlyHidden);
    });
  }

  // Saved segment deletion confirmation dialog (strict-CSP, no inline handlers)
  const deleteDialog = document.getElementById("segment-delete-dialog");
  const deleteNameEl = document.getElementById("segment-delete-name");
  const deleteForm = document.getElementById("segment-delete-confirm-form");
  const deleteCancelBtn = document.getElementById("segment-delete-cancel");

  document.querySelectorAll("[data-segment-delete-form]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!deleteDialog || typeof deleteDialog.showModal !== "function" || !deleteForm) {
        return;
      }
      event.preventDefault();
      deleteForm.action = form.action;
      if (deleteNameEl) {
        deleteNameEl.textContent = form.dataset.segmentName || "";
      }
      deleteDialog.showModal();
    });
  });

  if (deleteCancelBtn && deleteDialog) {
    deleteCancelBtn.addEventListener("click", () => deleteDialog.close());
  }

  // Instant student directory search
  if (!searchInput || !listContainer) {
    return;
  }

  let indexPromise = null;
  let cachedIndex = null;
  const indexUrl = searchInput.dataset.indexUrl || "";
  const cards = Array.from(listContainer.querySelectorAll("[data-student-card]"));
  const paginated = listContainer.dataset.paginated === "true";

  function loadIndex() {
    if (cachedIndex) {
      return Promise.resolve(cachedIndex);
    }
    if (!indexUrl || typeof window.fetch !== "function") {
      return Promise.resolve([]);
    }
    if (!indexPromise) {
      indexPromise = fetch(indexUrl, { credentials: "same-origin" })
        .then((res) => (res.ok ? res.json() : { students: [] }))
        .then((data) => {
          cachedIndex = Array.isArray(data.students) ? data.students : [];
          return cachedIndex;
        })
        .catch(() => []);
    }
    return indexPromise;
  }

  function renderInstantMatches(matches) {
    if (!instantBox || !instantList) {
      return;
    }
    while (instantList.firstChild) {
      instantList.removeChild(instantList.firstChild);
    }
    if (!matches.length) {
      instantBox.classList.add("hidden");
      return;
    }
    matches.slice(0, 12).forEach((item) => {
      const link = document.createElement("a");
      link.href = item.url;
      link.className =
        "flex items-center justify-between gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3 hover:border-gray-900";

      const left = document.createElement("span");
      left.className = "font-medium text-gray-900";
      left.textContent = item.name || "";

      const right = document.createElement("span");
      right.className = "text-sm text-gray-600";
      right.textContent = [item.dojo_name, item.status].filter(Boolean).join(" · ");

      link.appendChild(left);
      link.appendChild(right);
      instantList.appendChild(link);
    });
    instantBox.classList.remove("hidden");
  }

  async function applyQuickFilter() {
    const query = searchInput.value.trim().toLowerCase();
    if (!query) {
      cards.forEach((card) => card.classList.remove("hidden"));
      if (instantBox) {
        instantBox.classList.add("hidden");
      }
      return;
    }

    let visibleCount = 0;
    cards.forEach((card) => {
      const hay = (card.dataset.searchText || "").toLowerCase();
      const matched = hay.includes(query);
      card.classList.toggle("hidden", !matched);
      if (matched) {
        visibleCount += 1;
      }
    });

    if (paginated || visibleCount === 0) {
      const students = await loadIndex();
      const matches = students.filter((s) => {
        const hay = [s.name, s.given_name, s.family_name, s.email, s.phone, s.dojo_name]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        return hay.includes(query);
      });
      renderInstantMatches(matches);
    } else if (instantBox) {
      instantBox.classList.add("hidden");
    }
  }

  let debounceTimer = null;
  searchInput.addEventListener("input", () => {
    window.clearTimeout(debounceTimer);
    debounceTimer = window.setTimeout(applyQuickFilter, 120);
  });
})();
