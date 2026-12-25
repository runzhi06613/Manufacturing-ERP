(window.factoryRegister || ((_, mount) => mount()))('sales-sku-picker', () => {
  const signal = window.factoryPageSignal;
  const filters = document.querySelector("[data-sales-filters]");
  if (signal?.aborted || !filters || filters.hasAttribute("data-picker-ready")) return;
  filters.setAttribute("data-picker-ready", "");
  signal?.addEventListener("abort", () => filters.removeAttribute("data-picker-ready"), {once: true});
  const identifier = filters.elements.namedItem("identifier");
  filters.elements.namedItem("q").addEventListener("input", () => {
    identifier.value = "";
    identifier.disabled = true;
  }, {signal});
  const picker = filters.querySelector("[data-sku-picker]");
  if (!picker) return;

  const find = selector => filters.querySelector(selector);
  const input = find("[data-sku-query]");
  const mode = find("[data-sku-search-mode]");
  const batch = find("[data-sku-batch]");
  const batchInput = find("[data-sku-batch-input]");
  const matchButton = find("[data-sku-select-matches]");
  const clearButton = find("[data-sku-clear-selection]");
  const missing = find("[data-sku-batch-missing]");
  const status = find("[data-sku-status]");
  const list = find("#sales-sku-options");
  const previous = find("[data-picker-prev]");
  const next = find("[data-picker-next]");
  const pageLabel = find("[data-picker-page]");
  const retry = find("[data-picker-retry]");
  const exportButton = find("[data-sku-export]");
  const compare = find("[data-compare-limit]");
  const download = find("[data-download-status]");
  const progress = download.querySelector("progress");
  const exportForm = document.querySelector("#sales-export-download");
  const selected = new Set(JSON.parse(find("#sales-picker-selected").textContent));
  const batchActive = () => batch.open && Boolean(batchInput.value.trim());
  const csrf = exportForm.elements.namedItem("csrfmiddlewaretoken").value;
  const filtersAtLoad = new FormData(filters);
  filtersAtLoad.delete("export_sku");
  let choices = {count: Number(picker.dataset.count), page: 1, pages: Number(picker.dataset.pages),
                 batch_matches: [], missing: []};
  let busy = false;
  let pending = false;
  let failed = false;
  let timer, current;
  const downloads = new Map();
  function releaseDownload(url) {
    clearTimeout(downloads.get(url));
    downloads.delete(url);
    URL.revokeObjectURL(url);
  }
  signal?.addEventListener("abort", () => {
    clearTimeout(timer);
    current?.abort();
    for (const url of downloads.keys()) releaseDownload(url);
  }, {once: true});

  // A pagination link should never lose selected SKUs or put thousands of them into the URL.
  const memoryKey = "sales-page:" + picker.dataset.account;
  try {
    const prior = JSON.parse(sessionStorage.getItem(memoryKey));
    sessionStorage.removeItem(memoryKey);
    if (prior && prior.target === location.href && Date.now() - prior.time < 60000) {
      selected.clear();
      prior.skus.forEach(sku => selected.add(sku));
    }
  } catch { /* Browser storage can be unavailable. The picker still works in memory. */ }
  document.querySelectorAll(".sales-results .factory-pagination a").forEach(link => {
    link.addEventListener("click", event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      try {
        sessionStorage.setItem(memoryKey, JSON.stringify({target: link.href, time: Date.now(), skus: [...selected]}));
      } catch { /* Optional navigation state. */ }
    }, {signal});
  });
  list.querySelectorAll("input").forEach(box => { box.checked = selected.has(box.value); });

  function update() {
    const ready = !pending && !failed;
    list.setAttribute("aria-busy", String(pending));
    list.inert = !ready;
    previous.hidden = next.hidden = pageLabel.hidden = choices.pages < 2;
    previous.disabled = !ready || choices.page <= 1;
    next.disabled = !ready || choices.page >= choices.pages;
    pageLabel.textContent = choices.page + " / " + choices.pages;
    retry.hidden = !failed;
    matchButton.disabled = !ready || !batchActive() || !choices.batch_matches.length;
    clearButton.hidden = !selected.size;
    exportButton.disabled = busy || !ready || (batchActive() && !selected.size);
    missing.hidden = !ready || !batchActive() || !choices.missing.length;
    missing.textContent = missing.hidden ? "" : missing.dataset.label + " · " + choices.missing.join("、");
    const messages = [];
    if (pending) messages.push(status.dataset.pending);
    else if (failed) messages.push(status.dataset.error);
    else if (!choices.count) messages.push(status.dataset.noMatches);
    else if (batchActive() || input.value.trim()) messages.push(status.dataset.matches.replace("{count}", choices.count));
    if (selected.size) messages.push(status.dataset.selection.replace("{count}", selected.size));
    status.textContent = messages.join(" · ");
    status.hidden = !messages.length;
  }

  function option({sku, asins, image}) {
    const label = document.createElement("label");
    label.dataset.sku = sku;
    label.dataset.asin = asins.join(" ");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.name = "export_sku";
    box.value = sku;
    box.checked = selected.has(sku);
    const thumb = document.createElement(image ? "img" : "span");
    thumb.className = "sales-sku-thumbnail";
    if (image) Object.assign(thumb, {src: image, width: 38, height: 38, loading: "lazy", alt: "", decoding: "async"});
    else thumb.setAttribute("aria-hidden", "true");
    const identifiers = document.createElement("span");
    identifiers.className = "sales-sku-identifiers";
    const text = document.createElement("span");
    text.textContent = "SKU " + sku;
    const asin = document.createElement("span");
    asin.className = "sales-sku-asin";
    asin.textContent = "ASIN " + (asins.join(" / ") || "—");
    identifiers.append(text, asin);
    label.append(box, thumb, identifiers);
    return label;
  }

  async function loadPage(page) {
    const controller = new AbortController();
    current = controller;
    const data = new URLSearchParams(filtersAtLoad);
    data.set("csrfmiddlewaretoken", csrf);
    data.set("picker", "1");
    data.set("picker_mode", batchActive() ? "batch" : mode.value);
    data.set("picker_query", batchActive() ? batchInput.value : input.value);
    data.set("picker_page", page);
    try {
      const response = await fetch(exportForm.action, {method: "POST", body: data, signal: controller.signal});
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (controller.signal.aborted) return;
      choices = result;
      list.replaceChildren(...result.options.map(option));
      list.scrollTop = 0;
    } catch {
      if (controller.signal.aborted) return;
      failed = true;
    } finally {
      if (!controller.signal.aborted) {
        pending = false;
        update();
      }
    }
  }

  function requestPage(page = 1, delay = 0) {
    clearTimeout(timer);
    current?.abort();
    pending = true;
    failed = false;
    update();
    timer = setTimeout(() => loadPage(page), delay);
  }
  function useSingleSearch() {
    batch.open = false;
    requestPage(1, 250);
  }
  input.addEventListener("input", useSingleSearch, {signal});
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.isComposing) event.preventDefault();
  }, {signal});
  mode.addEventListener("change", useSingleSearch, {signal});
  batchInput.addEventListener("input", () => requestPage(1, 250), {signal});
  batch.addEventListener("toggle", () => requestPage(1, 200), {signal});
  previous.addEventListener("click", () => requestPage(choices.page - 1), {signal});
  next.addEventListener("click", () => requestPage(choices.page + 1), {signal});
  retry.addEventListener("click", () => requestPage(), {signal});
  matchButton.addEventListener("click", () => {
    choices.batch_matches.forEach(sku => selected.add(sku));
    list.querySelectorAll("input").forEach(box => { box.checked = selected.has(box.value); });
    update();
  }, {signal});
  clearButton.addEventListener("click", () => {
    selected.clear();
    list.querySelectorAll("input").forEach(box => { box.checked = false; });
    update();
  }, {signal});
  list.addEventListener("change", ({target}) => {
    if (target.checked) selected.add(target.value);
    else selected.delete(target.value);
    update();
  }, {signal});

  async function exportSales() {
    busy = true;
    update();
    download.hidden = progress.hidden = false;
    download.classList.remove("form-error");
    const note = download.querySelector("span");
    progress.removeAttribute("value");
    note.textContent = download.dataset.start;
    try {
      const data = new FormData(filters);
      data.delete("export_sku");
      data.set("export_selection", JSON.stringify([...selected]));
      data.set("csrfmiddlewaretoken", csrf);
      data.set("export", "xlsx");
      data.set("summary", "1");
      const response = await fetch(exportForm.action, {method: "POST", body: data, signal});
      const filename = response.headers.get("Content-Disposition")?.match(/sales-summary-[0-9-]+_[0-9-]+\.xlsx/)?.[0];
      if (!response.ok || !filename) throw new Error();
      note.textContent = download.dataset.transfer;
      const size = Number(response.headers.get("Content-Length"));
      let blob;
      if (response.body && size > 0) {
        const reader = response.body.getReader();
        const chunks = [];
        progress.max = size;
        progress.value = 0;
        for (;;) {
          const {done, value} = await reader.read();
          if (done) break;
          chunks.push(value);
          progress.value += value.byteLength;
        }
        blob = new Blob(chunks, {type: response.headers.get("Content-Type")});
      } else {
        blob = await response.blob();
      }
      if (signal?.aborted) return;
      if (!blob.size) throw new Error();
      const link = document.createElement("a");
      const url = URL.createObjectURL(blob);
      downloads.set(url, setTimeout(() => releaseDownload(url), 60000));
      link.href = url;
      link.download = filename;
      link.dataset.factoryNative = "";
      document.body.append(link);
      link.click();
      link.remove();
      note.textContent = download.dataset.complete;
    } catch {
      if (signal?.aborted) return;
      download.classList.add("form-error");
      note.textContent = download.dataset.failed;
    } finally {
      if (!signal?.aborted) {
        progress.hidden = true;
        busy = false;
        update();
      }
    }
  }
  filters.addEventListener("submit", event => {
    if (event.submitter === exportButton) {
      event.preventDefault();
      if (!busy && !exportButton.disabled) exportSales();
    } else if (event.submitter === compare && (selected.size < 2 || selected.size > Number(compare.dataset.compareLimit))) {
      event.preventDefault();
      status.hidden = false;
      status.textContent = compare.dataset.error;
    }
  }, {signal});
  filters.addEventListener("formdata", event => {
    event.formData.delete("export_sku");
    // Only short selections are suitable for GET links, including all supported comparisons.
    if (selected.size <= Number(compare.dataset.compareLimit)) {
      selected.forEach(sku => event.formData.append("export_sku", sku));
    }
  }, {signal});
  find("[data-sku-search]").hidden = batch.hidden = find("[data-picker-footer]").hidden = false;
  update();
});
