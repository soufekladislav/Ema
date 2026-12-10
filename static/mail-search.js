(() => {
  "use strict";
  const root = document.getElementById("ema-mail-search");
  if (!root) return;
  const input = root.querySelector("input"), panel = root.querySelector(".ema-mail-search-results");
  const status = root.querySelector(".ema-mail-search-status"), items = root.querySelector(".ema-mail-search-items");
  let timer, controller, revision = 0;
  function cancel() { clearTimeout(timer); controller?.abort(); revision++; }
  function show(visible) { panel.hidden = !visible; input.setAttribute("aria-expanded", String(visible)); }
  function schedule() {
    cancel(); items.replaceChildren();
    const q = input.value.trim();
    if (q.length < 2) { show(false); return; }
    show(true); status.textContent = "Hledám v načtené poště…";
    const version = revision;
    timer = setTimeout(async () => {
      controller = new AbortController();
      try {
        const response = await fetch(root.dataset.url, {
          method: "POST", credentials: "same-origin", cache: "no-store",
          headers: {"Content-Type": "application/json", "X-CSRF-Token": root.dataset.csrf},
          body: JSON.stringify({q, box: root.dataset.box ? Number(root.dataset.box) : null}),
          signal: controller.signal
        });
        if (!response.ok) throw Error("search failed");
        const data = await response.json();
        if (version !== revision) return;
        status.textContent = data.results.length ?
          (data.has_more ? "Prvních 30 zpráv – upřesni hledání." : data.results.length + " nalezených zpráv") :
          "V načtené poště nebyla nalezena žádná zpráva.";
        for (const result of data.results) {
          const link = document.createElement("a");
          link.href = result.url;
          for (const [tag, value] of [["strong", result.sender], ["span", result.subject], ["small", [result.mailbox, result.folder, result.date].filter(Boolean).join(" · ")]]) {
            const node = document.createElement(tag); node.textContent = value; link.append(node);
          }
          items.append(link);
        }
      } catch (error) {
        if (version === revision && error.name !== "AbortError") status.textContent = "Vyhledávání se nezdařilo. Zkus to znovu.";
      }
    }, 250);
  }
  input.addEventListener("input", schedule);
  input.addEventListener("focus", () => { if (panel.hidden && input.value.trim().length >= 2) schedule(); });
  root.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); cancel(); show(false); input.focus(); }
    if (event.key === "ArrowDown" && event.target === input && !panel.hidden) {
      const first = items.querySelector("a"); if (first) { event.preventDefault(); first.focus(); }
    }
  });
  document.addEventListener("pointerdown", event => { if (!root.contains(event.target)) { cancel(); show(false); } });
})();
