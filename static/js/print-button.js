"use strict";

(function () {
  document.querySelectorAll("[data-print-button]").forEach((btn) => {
    btn.addEventListener("click", () => window.print());
  });
})();
