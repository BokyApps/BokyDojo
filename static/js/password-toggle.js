// External password visibility toggle — CSP-safe (no inline handlers).

function bindPasswordToggles() {
  for (const button of document.querySelectorAll("button[data-password-toggle]")) {
    const targetId = button.dataset.passwordToggle;
    if (!targetId) continue;
    const input = document.getElementById(targetId);
    if (!input) continue;

    button.addEventListener("click", () => {
      const reveal = input.type === "password";
      input.type = reveal ? "text" : "password";
      button.setAttribute("aria-pressed", reveal ? "true" : "false");
      const nextLabel = reveal ? button.dataset.labelHide : button.dataset.labelShow;
      if (nextLabel) {
        button.textContent = nextLabel;
      }
    });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", bindPasswordToggles);
} else {
  bindPasswordToggles();
}
