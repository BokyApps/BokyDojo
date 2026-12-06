"use strict";

(function () {
  const orgName = document.getElementById("id_organization_name");
  const orgSlug = document.getElementById("id_organization_slug");
  const country = document.getElementById("id_country");
  const tzInput = document.getElementById("id_timezone");
  const currencyInput = document.getElementById("id_currency");

  function slugify(value) {
    return (value || "")
      .toLowerCase()
      .normalize("NFKD")
      .replace(/[^\w\s-]/g, "")
      .trim()
      .replace(/[-\s_]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 100);
  }

  if (orgName && orgSlug) {
    let slugTouched = orgSlug.value.trim().length > 0;
    orgSlug.addEventListener("input", () => {
      slugTouched = orgSlug.value.trim().length > 0;
    });
    orgName.addEventListener("input", () => {
      if (!slugTouched) {
        orgSlug.value = slugify(orgName.value);
      }
    });
  }

  const presets = {
    KH: ["Asia/Phnom_Penh", "USD"],
    JP: ["Asia/Tokyo", "JPY"],
    US: ["America/New_York", "USD"],
    GB: ["Europe/London", "GBP"],
    AU: ["Australia/Sydney", "AUD"],
    ZA: ["Africa/Johannesburg", "ZAR"],
    SG: ["Asia/Singapore", "SGD"],
    TH: ["Asia/Bangkok", "THB"],
    CN: ["Asia/Shanghai", "CNY"],
    FR: ["Europe/Paris", "EUR"],
    DE: ["Europe/Berlin", "EUR"],
    CA: ["America/Toronto", "CAD"],
    NZ: ["Pacific/Auckland", "NZD"],
  };

  if (country && tzInput && currencyInput) {
    let tzTouched = false;
    let currencyTouched = false;
    tzInput.addEventListener("input", () => {
      tzTouched = true;
    });
    currencyInput.addEventListener("input", () => {
      currencyTouched = true;
    });
    country.addEventListener("input", () => {
      const code = country.value.trim().toUpperCase();
      const match = presets[code];
      if (!match) return;
      if (!tzTouched) tzInput.value = match[0];
      if (!currencyTouched) currencyInput.value = match[1];
    });
  }
})();
