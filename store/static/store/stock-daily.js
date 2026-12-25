(window.factoryRegister || ((_, mount) => mount()))('stock-daily', () => {
const stockDateFilter = document.querySelector("[data-stock-date-filter]");

stockDateFilter?.addEventListener("formdata", ({formData}) => {
    const preset = formData.get("preset");
    if (preset === null) return;

    formData.set("period", preset);
    formData.delete("preset");
    formData.delete("start_date");
    formData.delete("end_date");
});

const stockDailyBoard = document.querySelector("[data-stock-daily]");

if (stockDailyBoard) {
    async function loadDay(row, href, focusResult = false) {
        const mount = row.querySelector("[data-stock-day-mount]");
        if (mount.hasAttribute("aria-busy")) return;

        const endpoint = new URL(row.dataset.stockDayUrl, location.href);
        const target = new URL(href, location.href);
        if (target.origin !== location.origin || target.pathname !== endpoint.pathname) return;

        const status = row.querySelector("[data-stock-day-status]");
        const fallback = row.querySelector("[data-stock-day-fallback]");
        const retry = row.querySelector("[data-stock-day-retry]");

        target.searchParams.set("fragment", "1");
        fallback.hidden = true;
        retry.hidden = true;
        mount.setAttribute("aria-busy", "true");
        status.textContent = stockDailyBoard.dataset.loading;

        try {
            const response = await fetch(target, {cache: "no-store", signal: window.factoryPageSignal});
            if (!response.ok || response.redirected) throw new Error("Unable to load stock detail.");

            const template = new DOMParser().parseFromString(await response.text(), "text/html");
            const fragment = template.querySelector("[data-stock-day-detail]");
            if (!fragment) throw new Error("Missing stock detail.");

            mount.replaceChildren(fragment);
            status.textContent = "";
            delete retry.dataset.stockDayRetryUrl;
            if (focusResult && row.open) {
                fragment.querySelector(".stock-day-detail-title")?.focus();
            }
        } catch {
            if (!row.isConnected) return;
            status.textContent = stockDailyBoard.dataset.error;
            retry.dataset.stockDayRetryUrl = href;
            retry.hidden = false;
            fallback.href = href;
            fallback.hidden = false;
            if (focusResult && row.open) retry.focus();
        } finally {
            mount.removeAttribute("aria-busy");
        }
    }

    stockDailyBoard.addEventListener("toggle", ({target: row}) => {
        if (!row.matches("[data-stock-day]") || !row.open) return;
        if (row.querySelector("[data-stock-day-detail]")) return;

        const retry = row.querySelector("[data-stock-day-retry]");
        loadDay(row, retry.dataset.stockDayRetryUrl || row.dataset.stockDayUrl);
    }, true);

    stockDailyBoard.addEventListener("click", (event) => {
        const control = event.target.closest("[data-stock-day-page], [data-stock-day-retry]");
        if (!control || event.defaultPrevented) return;
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;

        event.preventDefault();
        const row = control.closest("[data-stock-day]");
        loadDay(row, control.dataset.stockDayRetryUrl || control.href, true);
    });
}

});
