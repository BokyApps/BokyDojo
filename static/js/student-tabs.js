"use strict";

(function () {
  const nav = document.getElementById("student-tab-nav");
  const panel = document.getElementById("student-tab-panel");
  if (!nav || !panel || typeof window.fetch !== "function") {
    return;
  }

  let activeController = null;
  const reducedMotion =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function setActiveLink(targetUrl) {
    const targetParams = new URL(targetUrl, window.location.origin).searchParams;
    const targetTab = targetParams.get("tab") || "attendance";
    nav.querySelectorAll("a[href]").forEach((link) => {
      const linkTab = new URL(link.href, window.location.origin).searchParams.get("tab") || "attendance";
      const active = linkTab === targetTab;
      if (active) {
        link.setAttribute("aria-current", "page");
        link.classList.remove("border-transparent", "text-gray-500", "hover:text-gray-900");
        link.classList.add("border-gray-900", "text-gray-900");
      } else {
        link.removeAttribute("aria-current");
        link.classList.remove("border-gray-900", "text-gray-900");
        link.classList.add("border-transparent", "text-gray-500", "hover:text-gray-900");
      }
    });
  }

  function swapPanel(html, url) {
    const update = () => {
      panel.innerHTML = html;
      setActiveLink(url);
    };
    if (!reducedMotion && typeof document.startViewTransition === "function") {
      document.startViewTransition(update);
    } else {
      update();
    }
  }

  async function loadTab(url, pushHistory) {
    if (activeController) {
      activeController.abort();
    }
    activeController = new AbortController();
    const requestUrl = new URL(url, window.location.origin);
    requestUrl.searchParams.set("partial", "1");

    panel.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(requestUrl.toString(), {
        headers: { "X-Requested-With": "XMLHttpRequest" },
        credentials: "same-origin",
        signal: activeController.signal,
      });
      if (!response.ok) {
        window.location.assign(url);
        return;
      }
      const html = await response.text();
      if (pushHistory) {
        window.history.pushState({ tabUrl: url }, "", url);
      }
      swapPanel(html, url);
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      window.location.assign(url);
    } finally {
      panel.removeAttribute("aria-busy");
    }
  }

  nav.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link) return;
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    ) {
      return;
    }
    event.preventDefault();
    loadTab(link.href, true);
  });

  window.addEventListener("popstate", () => {
    loadTab(window.location.href, false);
  });
})();
