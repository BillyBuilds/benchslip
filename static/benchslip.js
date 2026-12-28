document.addEventListener("submit", (event) => {
  const message = event.target.dataset.confirm;
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});

document.addEventListener("click", (event) => {
  const copySheetButton = event.target.closest("[data-copy-sheet]");
  if (copySheetButton) {
    const plainText = document.querySelector("[data-sheet-clipboard-tsv]")?.value ?? "";
    const htmlText = document.querySelector("[data-sheet-clipboard-html]")?.value ?? "";
    const status = document.querySelector("[data-sheet-copy-status]");
    const copySheet = async () => {
      try {
        if (navigator.clipboard?.write && window.ClipboardItem) {
          await navigator.clipboard.write([new ClipboardItem({
            "text/plain": new Blob([plainText], { type: "text/plain" }),
            "text/html": new Blob([htmlText], { type: "text/html" }),
          })]);
        } else {
          throw new Error("Rich clipboard is unavailable.");
        }
        copySheetButton.textContent = "Copied - paste at A1";
        if (status) status.textContent = "Sheet copied. Select A1 in Google Sheets and paste.";
      } catch (_error) {
        try {
          const fallback = document.querySelector("[data-sheet-clipboard-tsv]");
          fallback.hidden = false;
          fallback.select();
          const copied = document.execCommand("copy");
          fallback.hidden = true;
          if (!copied) throw new Error("Plain-text clipboard copy failed.");
          copySheetButton.textContent = "Copied - paste at A1";
          if (status) status.textContent = "Sheet values copied. Select A1 in Google Sheets and paste.";
        } catch (_fallbackError) {
          if (status) status.textContent = "Copy was blocked by the browser. Use Download spreadsheet instead.";
        }
      }
    };
    copySheet();
    return;
  }
  if (event.target.closest("[data-print-page]")) {
    window.print();
    return;
  }
  const row = event.target.closest("[data-row-link]");
  if (!row || event.target.closest("a, button, input, select, textarea, form, label")) {
    return;
  }
  window.location.assign(row.dataset.rowLink);
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const row = event.target.closest("[data-row-link]");
  if (!row || event.target.closest("a, button, input, select, textarea, form, label")) {
    return;
  }
  event.preventDefault();
  window.location.assign(row.dataset.rowLink);
});

const naturalCompare = new Intl.Collator(undefined, {
  numeric: true,
  sensitivity: "base",
}).compare;

function dateValue(value) {
  const text = value.trim();
  const iso = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(text);
  const us = /^(\d{1,2})\/(\d{1,2})\/(\d{2,4})$/.exec(text);
  const parts = iso
    ? [Number(iso[1]), Number(iso[2]), Number(iso[3])]
    : us
      ? [
          Number(us[3].length === 2 ? `20${us[3]}` : us[3]),
          Number(us[1]),
          Number(us[2]),
        ]
      : null;
  if (!parts) return null;
  const [year, month, day] = parts;
  const timestamp = Date.UTC(year, month - 1, day);
  const parsed = new Date(timestamp);
  return parsed.getUTCFullYear() === year
    && parsed.getUTCMonth() === month - 1
    && parsed.getUTCDate() === day
    ? timestamp
    : null;
}

function compareCellValues(left, right) {
  const leftText = left.trim();
  const rightText = right.trim();
  if (!leftText || !rightText) {
    if (!leftText && !rightText) return 0;
    return leftText ? -1 : 1;
  }
  const leftDate = dateValue(leftText);
  const rightDate = dateValue(rightText);
  if (leftDate !== null && rightDate !== null) return leftDate - rightDate;
  if (/^-?\d+(?:\.\d+)?$/.test(leftText) && /^-?\d+(?:\.\d+)?$/.test(rightText)) {
    return Number(leftText) - Number(rightText);
  }
  return naturalCompare(leftText, rightText);
}

function sortValue(cell) {
  // Parts and workflow cells contain editable values. Hidden fields include the CSRF token.
  return cell?.querySelector("select, input:not([type=hidden])")?.value ?? cell?.innerText ?? "";
}

document.querySelectorAll("table").forEach((table) => {
  const headers = Array.from(table.tHead?.rows[0]?.cells ?? []);
  headers.forEach((header, columnIndex) => {
    const label = header.textContent.trim();
    // Keep each value labelled when the narrow layout stacks the row.
    if (label && table.classList.contains("register")) {
      for (const row of table.tBodies[0].rows) row.cells[columnIndex].dataset.label = label;
    }
    if (!label || header.dataset.sortable === "false") return;

    const button = document.createElement("button");
    button.type = "button";
    button.className = "sort-button";
    button.textContent = label;
    button.setAttribute("aria-label", `Sort by ${label}`);
    header.replaceChildren(button);
    header.setAttribute("aria-sort", "none");

    button.addEventListener("click", () => {
      const ascending = header.getAttribute("aria-sort") !== "ascending";
      headers.forEach((otherHeader) => {
        if (otherHeader !== header) otherHeader.setAttribute("aria-sort", "none");
      });
      header.setAttribute("aria-sort", ascending ? "ascending" : "descending");
      const rows = Array.from(table.tBodies).flatMap((body) =>
        Array.from(body.rows),
      );
      rows.sort((leftRow, rightRow) => {
        const leftValue = sortValue(leftRow.cells[columnIndex]);
        const rightValue = sortValue(rightRow.cells[columnIndex]);
        const leftEmpty = !leftValue.trim();
        const rightEmpty = !rightValue.trim();
        if (leftEmpty || rightEmpty) {
          if (leftEmpty && rightEmpty) return 0;
          return leftEmpty ? 1 : -1;
        }
        const result = compareCellValues(leftValue, rightValue);
        return ascending ? result : -result;
      });
      const body = table.tBodies[0];
      rows.forEach((row) => body.append(row));
    });
  });
});

function setupPartsEditor() {
  const partsBody = document.querySelector("[data-parts-body]");
  const partTemplate = document.querySelector("#part-row-template");
  const partsTotal = document.querySelector("[data-parts-total]");

  if (partsBody && partsTotal) {
    const currency = new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: "USD",
    });
    const updatePartsTotal = () => {
      let cost = 0;
      let price = 0;
      partsBody.querySelectorAll("tr").forEach((row) => {
        // Match _parse_repair_parts: unused rows are skipped, blank quantity means one.
        const field = (name) => row.querySelector(`[name="part_${name}"]`).value.trim();
        if (!field("part_number") && !field("part_name")) return;
        const quantity = Number(field("quantity") || "1");
        cost += quantity * (Number(field("our_cost")) || 0);
        price += quantity * (Number(field("list_price")) || 0);
      });
      partsTotal.textContent =
        `Total our cost: ${currency.format(cost)} · Total list price: ${currency.format(price)}`;
    };

    document.addEventListener("click", (event) => {
      if (event.target.closest("[data-add-part]")) {
        const row = partTemplate.content.firstElementChild.cloneNode(true);
        partsBody.append(row);
        row.querySelector('[name="part_part_number"]').focus();
        updatePartsTotal();
        return;
      }
      if (event.target.closest("[data-remove-part]")) {
        event.target.closest("tr").remove();
        updatePartsTotal();
      }
    });
    partsBody.addEventListener("input", updatePartsTotal);
    updatePartsTotal();
  }
}
setupPartsEditor();

const themes = document.querySelectorAll("[data-theme-select]");
themes.forEach((select) => {
  select.value = document.documentElement.dataset.theme || "rtx";
  select.addEventListener("change", () => {
    document.documentElement.dataset.theme = select.value;
    themes.forEach((other) => { other.value = select.value; });
    try { localStorage.setItem("benchslip-theme", select.value); } catch { /* Storage is optional. */ }
  });
});

const today = document.querySelector("[data-today]");
if (today) {
  today.textContent = new Date().toLocaleDateString("en-US", {
    weekday: "short", month: "short", day: "numeric", year: "numeric"
  });
}

const menu = document.querySelector("#mobile-menu");
document.querySelectorAll("[data-mobile-menu-toggle]").forEach((button) => {
  button.addEventListener("click", () => menu.showModal());
});
menu?.addEventListener("click", (event) => {
  if (event.target.closest("a, [data-mobile-menu-close]")) menu.close();
});
matchMedia("(min-width: 961px)").addEventListener("change", () => menu?.close());
document.querySelectorAll("dialog").forEach((dialog) => {
  dialog.addEventListener("click", (event) => {
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
  });
});

function setupSearch(dialog) {
  const input = dialog.querySelector("input");
  const results = dialog.querySelector(".finder-results");
  const status = dialog.querySelector(".finder-status");
  let pending, timer;

  function select(link) {
    results.querySelector(".selected")?.classList.remove("selected");
    link?.classList.add("selected");
    link?.scrollIntoView({ block: "nearest" });
  }

  async function find() {
    const query = input.value.trim();
    const url = new URL(dialog.dataset.searchUrl, location.origin);
    url.searchParams.set("q", query);
    const controller = new AbortController();
    pending = controller;
    try {
      const response = await fetch(url, { signal: controller.signal, cache: "no-store" });
      if (response.redirected) {
        status.textContent = "Your session ended. Refresh the page to sign in again.";
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (controller.signal.aborted) return;
      for (const item of data.results) {
        const link = document.createElement("a");
        link.href = item.url;
        const kind = document.createElement("span");
        const title = document.createElement("strong");
        const detail = document.createElement("small");
        kind.textContent = item.kind;
        title.textContent = item.title;
        detail.textContent = item.detail;
        link.append(kind, title, detail);
        link.addEventListener("click", () => dialog.close());
        link.addEventListener("focus", () => select(link));
        results.append(link);
      }
      const count = results.childElementCount;
      status.textContent = !query ? "Quick links" : count ? count + (count === 1 ? " match" : " matches")
        : "No matches. Try a shorter name or a repair number.";
      select(results.firstElementChild);
    } catch (error) {
      if (!controller.signal.aborted) status.textContent = "Search is unavailable. Check your connection and try again.";
    }
  }

  function resetSearch() {
    pending?.abort();
    clearTimeout(timer);
    results.replaceChildren();
    status.textContent = "Searching…";
  }
  function open() {
    menu?.close();
    if (!dialog.open) {
      input.value = "";
      dialog.showModal();
      resetSearch();
      find();
    }
    input.focus();
    input.select();
  }
  document.querySelector("[data-search-open]").addEventListener("click", open);
  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      open();
    }
  });
  input.addEventListener("input", () => {
    resetSearch();
    timer = setTimeout(find, 120);
  });
  dialog.addEventListener("close", resetSearch);
  dialog.querySelector("[data-search-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("keydown", (event) => {
    const active = results.querySelector(".selected");
    if (event.key === "Escape") {
      event.preventDefault();
      dialog.close();
    } else if (event.key === "Enter" && event.target === input) {
      active?.click();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const next = event.key === "ArrowDown" ? active?.nextElementSibling || results.firstElementChild
        : active?.previousElementSibling || results.lastElementChild;
      next?.focus();
    } else if (event.target !== input && event.key.length === 1 && !event.ctrlKey && !event.metaKey) {
      input.focus();
    }
  });
}
const finder = document.querySelector(".finder");
if (finder) setupSearch(finder);
