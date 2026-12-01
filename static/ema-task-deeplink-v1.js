/* EMA task deep links: reveal the requested existing row and its field editor. */
(() => {
  "use strict";
  const params = new URLSearchParams(location.search);
  const targetId = params.get("task");
  if (!targetId || !/^[1-9]\d*$/.test(targetId)) return;
  const row = Array.from(document.querySelectorAll("details.ema-task-compact-row"))
    .find(el => el.dataset.taskId === targetId);
  if (!row) return;
  row.open = true;
  const field = params.get("field");
  if (field && ["title","description","organization_id","project_id","due"].includes(field)) {
    const editor = Array.from(row.querySelectorAll("details[data-task-field]"))
      .find(el => el.dataset.taskField === field);
    if (editor) editor.open = true;
  }
  row.scrollIntoView({block:"center",behavior:"auto"});
})();
