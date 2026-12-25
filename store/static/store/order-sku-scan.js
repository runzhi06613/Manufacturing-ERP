(window.factoryRegister || ((_, mount) => mount()))('order-sku-scan', () => {
    const lifetime = { signal: window.factoryPageSignal };
    // WebKit can fetch even hidden lazy images while parsing a workspace response.
    for (const image of document.querySelectorAll("img[data-order-photo-src]")) {
        const preview = image.closest("[popover]");
        const fallback = preview?.querySelector("[data-order-photo-error]");
        if (!fallback) continue;
        preview.addEventListener("beforetoggle", event => {
            if (event.newState === "open" && !image.hasAttribute("src")) {
                fallback.hidden = true;
                image.hidden = false;
                image.src = image.dataset.orderPhotoSrc;
            }
        }, lifetime);
        image.addEventListener("error", () => {
            image.hidden = true;
            fallback.hidden = false;
            image.removeAttribute("src");
        }, lifetime);
    }

    const form = document.querySelector("[data-order-sku-scan]");
    if (!form) return;

    const input = form.querySelector("#order-line-sku");
    const result = form.querySelector("[data-order-sku-result]");
    const rows = document.querySelectorAll("[data-order-line-sku]");
    if (!input || !result) return;

    function clearMatches() {
        for (const row of rows) row.removeAttribute("data-sku-match");
        result.textContent = "";
    }

    function locate() {
        clearMatches();
        const sku = input.value.trim().toUpperCase();
        if (!sku) return;

        const matches = Array.from(rows).filter(row => row.dataset.orderLineSku.toUpperCase() === sku);
        for (const row of matches) row.setAttribute("data-sku-match", "");
        result.textContent = matches.length ? form.dataset.found : form.dataset.missing;
        matches[0]?.focus();
    }

    input.addEventListener("input", clearMatches, lifetime);
    input.addEventListener("erp:qr-filled", locate, lifetime);
    form.addEventListener("submit", event => {
        event.preventDefault();
        locate();
    }, lifetime);
    form.hidden = false;
});
