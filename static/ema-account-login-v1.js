/* Progressive enhancement for visible password entry; nothing stored or transmitted. */
(() => {
  "use strict";
  document.querySelectorAll("[data-ema-password-toggle]").forEach(button => {
    const field = document.getElementById(button.getAttribute("aria-controls"));
    if (!field) return;
    button.addEventListener("click", () => {
      const shown = field.type === "password";
      field.type = shown ? "text" : "password";
      button.setAttribute("aria-pressed", String(shown));
      button.setAttribute("aria-label", shown ? "Skrýt heslo" : "Zobrazit heslo");
      button.title = shown ? "Skrýt heslo" : "Zobrazit heslo";
      field.focus({preventScroll: true});
    });
  });
})();
