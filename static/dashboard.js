// Dashboard: drag cards between stages, stage menus, Board/List
// switch (remembered on this PC) and the to-do list editor.
(() => {
  const board = document.querySelector("[data-board]");
  const listView = document.querySelector("[data-list-view]");
  const status = document.querySelector("[data-board-status]");

  function say(message, isError = false) {
    if (!status) return;
    status.textContent = message;
    status.classList.toggle("is-error", isError);
  }

  // --- Board / List switch ---------------------------------------------------
  const viewButtons = document.querySelectorAll("[data-view]");
  function setView(view) {
    if (!board || !listView) return;
    const showList = view === "list";
    board.hidden = showList;
    listView.hidden = !showList;
    document.querySelector("[data-board-help]").hidden = showList;
    viewButtons.forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.view === view));
    });
    try { localStorage.setItem("benchslip-dashboard-view", view); } catch (_error) { /* storage blocked */ }
  }
  viewButtons.forEach((button) => button.addEventListener("click", () => setView(button.dataset.view)));
  let savedView = "board";
  try { savedView = localStorage.getItem("benchslip-dashboard-view") || "board"; } catch (_error) { /* default */ }
  setView(savedView);

  // --- Moving cards between stages -------------------------------------------
  const filter = document.querySelector("[data-queue-filter]");
  const rows = new Map([...listView.querySelectorAll("[data-list-id]")].map(row => [row.dataset.listId, row]));

  // Derive the filter and counters from the same cards after moves and rollbacks.
  function refreshCounts() {
    let attention = 0;
    let matches = 0;
    board.querySelectorAll("[data-state]").forEach((column) => {
      const state = column.id.slice(4);
      const cards = column.querySelectorAll("[data-card]");
      let shown = 0;
      for (const card of cards) {
        const overdue = card.classList.contains("is-overdue");
        const needsAction = overdue || state === "approval" || state === "order";
        if (needsAction) attention++;
        const visible = {
          all: true,
          attention: needsAction,
          overdue,
          parts: state === "parts" || state === "order",
          ready: state === "ready",
        }[filter.value];
        card.hidden = !visible;
        const row = rows.get(card.dataset.id);
        if (row) row.hidden = !visible;
        if (visible) shown++;
      }
      matches += shown;
      column.querySelector("[data-count]").textContent = shown;
    });
    document.querySelector("[data-queue-empty]").hidden = matches > 0;
    const total = rows.size;
    document.querySelector(".dial-alert")?.setAttribute("stroke-dasharray", attention + " " + total);
    document.querySelector('[data-tile-count="attention"]').textContent = attention;
    document.querySelectorAll("[data-tile-count]").forEach((tile) => {
      const states = tile.dataset.tileCount;
      if (states === "all" || states === "attention") return;
      tile.textContent = states.split("|").reduce((count, state) => {
        return count + board.querySelectorAll(`[data-state="${CSS.escape(state)}"] [data-card]`).length;
      }, 0);
    });
  }
  filter.addEventListener("change", refreshCounts);
  document.querySelectorAll("[data-filter]").forEach((link) => {
    link.addEventListener("click", () => {
      filter.value = link.dataset.filter;
      refreshCounts();
    });
  });
  refreshCounts();

  async function moveCard(card, column) {
    const fromColumn = card.closest("[data-state]");
    if (card.ariaBusy === "true" || !column || !fromColumn || column === fromColumn || !card.dataset.statusUrl) return;
    card.ariaBusy = "true";
    const origin = card.parentElement;
    const placeBefore = card.nextElementSibling;
    const keyboardMove = !dragged;
    const select = card.querySelector("[data-stage-select]");
    const cards = column.querySelector(".ldash-cards");
    cards.insertBefore(card, cards.querySelector(".ldash-empty"));
    select.value = column.dataset.state;
    select.disabled = true;
    const listSelect = rows.get(card.dataset.id)?.querySelector("select");
    if (listSelect) listSelect.disabled = true;
    refreshCounts();
    const body = new FormData();
    body.append("csrf_token", board.dataset.csrf);
    body.append("repair_status", column.dataset.state);
    try {
      const response = await fetch(card.dataset.statusUrl, {
        method: "POST",
        body,
        credentials: "same-origin",
        headers: { "X-Requested-With": "fetch" },
      });
      if (response.status !== 204) throw new Error(`HTTP ${response.status}`);
      if (listSelect) listSelect.value = column.dataset.state;
      say(`#${card.dataset.id} moved to ${column.dataset.label}.`);
      card.classList.add("just-moved");
      window.setTimeout(() => card.classList.remove("just-moved"), 1200);
    } catch (_error) {
      const next = placeBefore?.parentElement === origin ? placeBefore : origin.querySelector(".ldash-empty");
      origin.insertBefore(card, next);
      if (select) select.value = fromColumn.dataset.state;
      refreshCounts();
      say(`Couldn't move #${card.dataset.id}. Refresh the page (F5) and try again.`, true);
    } finally {
      card.ariaBusy = "false";
      select.disabled = false;
      if (listSelect) listSelect.disabled = false;
      if (keyboardMove && !board.hidden && document.activeElement === document.body) {
        (card.hidden ? filter : select).focus();
      }
    }
  }

  let dragged = null;
  if (board) {
    const clearTargets = () => board.querySelectorAll(".is-drop-target")
      .forEach((column) => column.classList.remove("is-drop-target"));

    board.addEventListener("dragstart", (event) => {
      const card = event.target.closest("[data-card][draggable='true']");
      if (!card || card.ariaBusy === "true") { event.preventDefault(); return; }
      dragged = card;
      card.classList.add("is-dragging");
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", card.dataset.id);
    });
    board.addEventListener("dragend", () => {
      dragged?.classList.remove("is-dragging");
      dragged = null;
      clearTargets();
    });
    board.addEventListener("dragover", (event) => {
      const column = event.target.closest("[data-state]");
      if (!column || !dragged) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      if (!column.classList.contains("is-drop-target")) {
        clearTargets();
        column.classList.add("is-drop-target");
      }
    });
    board.addEventListener("dragleave", (event) => {
      const column = event.target.closest("[data-state]");
      if (column && !column.contains(event.relatedTarget)) column.classList.remove("is-drop-target");
    });
    board.addEventListener("drop", (event) => {
      const column = event.target.closest("[data-state]");
      if (!column || !dragged) return;
      event.preventDefault();
      clearTargets();
      moveCard(dragged, column);
    });
    board.addEventListener("change", (event) => {
      const select = event.target.closest("[data-stage-select]");
      if (!select) return;
      const column = board.querySelector(`[data-state="${CSS.escape(select.value)}"]`);
      moveCard(select.closest("[data-card]"), column);
    });
  }

  // --- To-do list editor -----------------------------------------------------
  const todoView = document.querySelector("[data-todo-view]");
  const todoEditor = document.querySelector("[data-todo-editor]");
  const todoEditButton = document.querySelector("[data-todo-edit]");
  todoEditButton?.addEventListener("click", () => {
    todoView.hidden = true;
    todoEditor.hidden = false;
    todoEditButton.hidden = true;
    todoEditor.querySelector("textarea").focus();
  });
  document.querySelector("[data-todo-cancel]")?.addEventListener("click", () => {
    todoEditor.reset();
    todoEditor.hidden = true;
    todoView.hidden = false;
    todoEditButton.hidden = false;
  });
})();
