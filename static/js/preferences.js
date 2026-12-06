"use strict";

(function () {
  const SIZES = ["normal", "large", "xlarge"];
  const COOKIE_NAME = "bokydojo_text_size";
  const LABELS = {
    normal: "Aa",
    large: "Aa+",
    xlarge: "Aa++",
  };

  function currentSize() {
    const raw = document.documentElement.dataset.textSize || "normal";
    return SIZES.includes(raw) ? raw : "normal";
  }

  function applySize(size) {
    document.documentElement.dataset.textSize = size;
    document.cookie = `${COOKIE_NAME}=${size}; Path=/; Max-Age=31536000; SameSite=Lax`;
    document.querySelectorAll("[data-text-size-label]").forEach((el) => {
      el.textContent = LABELS[size] || "Aa";
    });
    document.querySelectorAll("[data-text-size-toggle]").forEach((btn) => {
      btn.setAttribute("aria-pressed", size !== "normal" ? "true" : "false");
    });
  }

  applySize(currentSize());

  document.addEventListener("click", (event) => {
    const sizeBtn = event.target.closest("[data-text-size-toggle]");
    if (sizeBtn) {
      const idx = SIZES.indexOf(currentSize());
      const next = SIZES[(idx + 1) % SIZES.length];
      applySize(next);
      return;
    }

    const openTrigger = event.target.closest("[data-dialog-open]");
    if (openTrigger) {
      const targetId = openTrigger.getAttribute("data-dialog-open");
      const dialog = targetId ? document.getElementById(targetId) : null;
      if (dialog && typeof dialog.showModal === "function") {
        dialog.showModal();
      }
      return;
    }

    const closeTrigger = event.target.closest("[data-dialog-close]");
    if (closeTrigger) {
      const dialog = closeTrigger.closest("dialog");
      if (dialog && typeof dialog.close === "function") {
        dialog.close();
      }
    }
  });

  // Backdrop click fallback for browsers without native closedby="any" support.
  document.querySelectorAll("dialog[closedby='any']").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        dialog.close();
      }
    });
  });
})();
