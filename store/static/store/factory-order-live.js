(() => {
    const notice = document.querySelector("[data-new-orders]");
    const badge = notice?.querySelector("[data-new-order-count]");
    const issue = document.querySelector("[data-factory-order-issue]");
    const announcement = document.querySelector("[data-factory-order-announcement]");
    const liveList = "[data-factory-order-results] [data-pick-list]";
    if (!notice || !badge || !issue || !announcement) return;

    const storageKey = `factory-order-seen:${notice.dataset.viewer}`;
    const endpoint = new URL(notice.dataset.endpoint, location.origin);
    const number = new Intl.NumberFormat(document.documentElement.lang || undefined);
    const boxSelector = 'input[type="checkbox"][name="selected"][form="pick-orders"]';
    let previousList;
    let active;
    const pollMs = 1500;
    let since = Math.floor(Number(notice.dataset.since) * 1000);
    let checkedAt = since;
    let lastCount = 0;

    // Keep one filter's selection in this tab only. Always re-check IDs and revisions
    // against the new server-rendered rows, including when returning from detail.
    function bindList(page, signal) {
        const list = document.querySelector("[data-pick-list]");
        const form = document.getElementById("pick-orders");
        const changes = document.querySelector("[data-pick-changes]");
        if (!list || !form || !changes) {
            const back = document.querySelector("[data-order-back]");
            if (back && previousList?.details.has(page.pathname)) back.href = previousList.path;
            return;
        }
        const path = page.pathname + page.search;
        if (previousList?.path !== path) {
            previousList = { path, selected: new Map(), removed: new Map() };
        }
        const state = previousList;

        function remember() {
            state.selected.clear();
            for (const box of list.querySelectorAll(boxSelector + ":checked")) {
                state.selected.set(box.value, { version: box.dataset.orderVersion, number: box.dataset.orderNumber });
                state.removed.delete(box.value);
            }
            form.querySelector("[data-picked-summary]").hidden = false;
            form.querySelector("[data-picked-count]").textContent = number.format(state.selected.size);
            for (const action of form.querySelectorAll('button[type="submit"]')) {
                action.disabled = state.selected.size === 0;
            }
            changes.hidden = state.removed.size === 0;
            changes.querySelector("[data-pick-removed]").textContent = Array.from(state.removed.values()).join(", ");
        }

        function restore() {
            state.details = new Set(Array.from(list.querySelectorAll('th a[href]'), link => link.pathname));
            const next = new Map(Array.from(list.querySelectorAll(boxSelector), box => [box.value, box]));
            for (const [id, saved] of state.selected) {
                const box = next.get(id);
                if (box && box.dataset.orderVersion === saved.version) {
                    box.checked = true;
                } else {
                    if (box) box.checked = false;
                    state.removed.set(id, saved.number);
                }
            }
            remember();
            return next;
        }

        list.addEventListener("change", remember, { signal });
        changes.querySelector("button").addEventListener("click", () => {
            state.removed.clear();
            remember();
        }, { signal });
        restore();
        if (!list.matches(liveList)) return { remember }; // Archives have no live updates.

        async function update(signal) {
            const response = await fetch(page, {
                cache: "no-store", redirect: "error", signal, headers: { "X-ERP-Fragment": "orders" },
            });
            if (!response.ok) throw new Error("Order list request failed");
            const html = await response.text();
            if (signal.aborted || !list.isConnected) return;
            const updated = new DOMParser().parseFromString(html, "text/html").querySelector(liveList);
            if (!updated || updated.closest('[data-order-viewer]')?.dataset.orderViewer !== notice.dataset.viewer) {
                throw new Error("Order list content missing or session changed");
            }
            if (list.innerHTML === updated.innerHTML) return;
            const focused = list.contains(document.activeElement) ? document.activeElement : null;
            const href = focused?.getAttribute("href");
            const scrollLeft = list.querySelector(".table-wrap")?.scrollLeft;
            remember(); // Include edits made while the request was in flight.
            list.replaceChildren(...updated.childNodes);
            if (scrollLeft) list.querySelector(".table-wrap").scrollLeft = scrollLeft;
            const next = restore();
            if (focused) {
                const replacement = focused.matches(boxSelector) ? next.get(focused.value)
                    : Array.from(list.querySelectorAll("a[href]")).find(item => item.getAttribute("href") === href);
                (replacement ?? list).focus({ preventScroll: true });
            }
        }
        return { remember, update };
    }

    try {
        const saved = Number(localStorage.getItem(storageKey));
        if (saved > 0 && saved <= since) since = saved;
        else localStorage.setItem(storageKey, String(since));
    } catch {
        // The current tab can still show and acknowledge new orders.
    }

    function showIssue(failed) {
        if (issue.hidden === !failed) return;
        issue.hidden = !failed;
        if (!failed) issue.open = false;
        announcement.textContent = failed ? issue.dataset.problem : "";
    }

    // Only replace server-owned data. Forms, unsent notes, selected SKUs,
    // disclosure state, search filters and the page shell stay in this tab.
    const panels = {
        customer_carts: ['[data-live-carts]', '[data-cart-asof]'],
        customer_cart: ['[data-live-carts]', '[data-cart-asof]'],
        dashboard: ['.dashboard-tasks strong', '.factory-metric-total', '[data-live-recent]'],
        warehouse_workbench: ['.warehouse-stock-totals', '.warehouse-lanes', '.warehouse-movements'],
        incoming_list: ['section.factory-table-panel'],
        incoming_detail: ['.factory-page-head', '.factory-product-summary'],
        product_detail: ['.factory-detail-grid', 'section.factory-table-panel'],
        product_stock: ['[data-stock-balance]'],
        inventory_shortages: ['.factory-shortage-tabs', 'section.factory-table-panel'],
        inventory_report: ['.inventory-report-scope', '.inventory-report-panel'],
        receipt_drafts: ['[aria-labelledby="receipt-records-title"]'],
        order_stock_report: ['.stock-report-totals', '[data-stock-daily]', 'section[aria-labelledby="stock-report-detail"]'],
    };

    function patch(old, fresh) {
        if (!old || !fresh || old.innerHTML === fresh.innerHTML) return;
        const details = Array.from(old.querySelectorAll('details'));
        const expanded = new Set(details.filter(item => item.open)
            .map(item => item.dataset.stockDayUrl || details.indexOf(item)));
        const scrollKey = (el,i) => el.closest('[data-cart-owner]')?.dataset.cartOwner ?? i;
        const scroll = new Map(Array.from(old.querySelectorAll('.table-wrap'), (el,i) => [scrollKey(el,i), el.scrollLeft]));
        const focused = old.contains(document.activeElement) ? document.activeElement.closest('a[href]')?.href : null;
        old.replaceChildren(...fresh.childNodes);
        old.querySelectorAll('details').forEach((item, i) => {
            if (expanded.has(item.dataset.stockDayUrl || i)) item.open = true;
        });
        old.querySelectorAll('.table-wrap').forEach((el, i) => { el.scrollLeft = scroll.get(scrollKey(el,i)) || 0; });
        if (focused) Array.from(old.querySelectorAll('a[href]')).find(a => a.href === focused)?.focus({preventScroll:true});
    }

    async function syncPanels(page, signal) {
        const shell = document.querySelector('.factory-layout[data-factory-viewer]');
        const screen = shell?.dataset.screen;
        const main = document.getElementById('main-content');
        const response = await fetch(page.url, {cache:'no-store', redirect:'error', signal,
            headers:{'X-ERP-Fragment':'balances'}});
        if (!response.ok) throw Error('Could not read current balances');
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        const next = doc.querySelector('.factory-layout[data-factory-viewer]');
        const fresh = next?.querySelector('#main-content');
        if (!fresh || next.dataset.factoryViewer !== shell.dataset.factoryViewer ||
            next.dataset.screen !== screen || doc.documentElement.lang !== document.documentElement.lang ||
            doc.querySelector('[data-factory-workspace]')?.getAttribute('src') !==
            document.querySelector('[data-factory-workspace]')?.getAttribute('src')) throw Error('Factory session changed');
        if (active !== page || signal.aborted || !main?.isConnected || main.hasAttribute('aria-busy')) return false;
        if (screen === 'order_detail') {
            const header = main.querySelector('[data-live-order]');
            const current = fresh.querySelector('[data-live-order]');
            if (current && header && (header.dataset.liveOrder !== current.dataset.liveOrder || !main.querySelector('[data-order-stale]')?.hidden)) {
                if (await window.factoryApplyOrder?.(doc, signal)) return true;
                const warning = main.querySelector('[data-order-stale]');
                if (warning) warning.hidden = false;
                patch(header, current);
                main.querySelectorAll('form[method=post] button[type=submit]').forEach(item => { item.disabled = true; });
                return false;
            }
            patch(main.querySelector('.factory-timeline'), fresh.querySelector('.factory-timeline'));
            return true;
        }
        if (screen === 'product_stock') {
            const balance = main.querySelector('[data-stock-balance]');
            const snapshot = fresh.querySelector('[data-stock-balance]');
            if (balance && snapshot && (balance.textContent !== snapshot.textContent ||
                balance.dataset.stockBalance !== snapshot.dataset.stockBalance)) {
                // Never bless a count that was entered against a different balance.
                const clean = document.dispatchEvent(new Event('factory:check-edit', {cancelable:true}));
                const form = main.querySelector('[data-guarded-edit]');
                if (clean && form && !form.hasAttribute('data-edit-pending') &&
                    !form.querySelector('input:not([type="hidden"]):focus,textarea:focus')) {
                    for (const field of ['token','count_version']) {
                        form.elements[field].value = fresh.querySelector('[name="' + field + '"]').value;
                    }
                } else {
                    main.querySelector('[data-count-changed]').hidden = false;
                }
                balance.dataset.stockBalance = snapshot.dataset.stockBalance;
            }
        }
        if (screen === 'products' || screen === 'product_group_detail') {
            const updated = new Map(Array.from(fresh.querySelectorAll('[data-live-sku]'), tr => [tr.dataset.liveSku, tr]));
            for (const row of main.querySelectorAll('[data-live-sku]')) {
                const newer = updated.get(row.dataset.liveSku);
                if (newer) for (const index of [3,4,5]) patch(row.cells[index], newer.cells[index]);
            }
            return true;
        }
        if (screen === 'inventory_shortages' && Array.from(main.querySelectorAll('select[name=mode]'))
            .some(el => el.matches(':focus') || !el.selectedOptions[0]?.defaultSelected)) return false;
        if (screen === 'dashboard') {
            // A poll may have started on a different preset. Match by period
            // at response time, including the inactive charts in templates.
            const reports = new Map(Array.from(fresh.querySelectorAll('[data-revenue-view]'),
                node => [node.dataset.revenueView, node.content || node]));
            for (const node of main.querySelectorAll('[data-revenue-view]')) {
                const report = reports.get(node.dataset.revenueView);
                if (!report) throw Error('Missing revenue period');
                for (const selector of ['.revenue-charts', '.dashboard-revenue-detail']) {
                    patch((node.content || node).querySelector(selector), report.querySelector(selector));
                }
            }
        }
        for (const selector of panels[screen] || []) {
            const old = main.querySelectorAll(selector);
            const updated = fresh.querySelectorAll(selector);
            if (old.length !== updated.length) throw Error('Live regions changed');
            old.forEach((region, i) => patch(region, updated[i]));
        }
        if (['warehouse_workbench','incoming_list','incoming_detail'].includes(screen)) {
            document.dispatchEvent(new Event('factory:balances'));
        }
        return true;
    }

    async function updateNotice(page, signal) {
        const requestedSince = since;
        const url = new URL(endpoint);
        url.searchParams.set("since", requestedSince);
        if (page.version) url.searchParams.set("watch", page.carts ? "carts" : "1");
        const response = await fetch(url, { cache:"no-store", redirect:"error", signal });
        if (!response.ok) throw Error("Order notification request failed");
        const data = await response.json();
        if (!Number.isSafeInteger(data.count) || data.count < 0 || !Number.isSafeInteger(data.checked_at) ||
            (page.version && (data.viewer !== notice.dataset.viewer || !data.version))) throw Error("Invalid order notification");
        if (signal.aborted || active !== page) return;
        if (requestedSince === since) {
            checkedAt = data.checked_at;
            notice.hidden = data.count === 0;
            badge.textContent = data.count > 99 ? number.format(99) + "+" : number.format(data.count);
            if (data.count > lastCount) announcement.textContent = notice.dataset.announcement.replace("{count}", number.format(data.count));
            lastCount = data.count;
        }
        // A periodic reconciliation also covers an ETA crossing "due" without a database write.
        const expiry = page.carts?.querySelector('[data-cart-expiry]')?.dataset.cartExpiry;
        const due = expiry && data.checked_at >= Number(expiry);
        if (!page.version || (!due && page.version === data.version && performance.now() - page.lastSync < 30000)) return;
        if (page.list?.update) await page.list.update(signal);
        else if (!await syncPanels(page, signal)) return;
        if (signal.aborted || active !== page) return;
        page.version = data.version;
        page.lastSync = performance.now();
    }

    async function refresh() {
        const page = active;
        if (!page || document.hidden || page.request) return;
        const controller = new AbortController();
        page.request = controller;
        page.slow = setTimeout(() => { if (active === page) showIssue(true); }, 4500);
        page.deadline = setTimeout(() => controller.abort(), 12000);
        try {
            await updateNotice(page, controller.signal);
            if (active === page) showIssue(false);
        } catch {
            if (active === page) showIssue(true);
        } finally {
            clearTimeout(page.slow);
            clearTimeout(page.deadline);
            page.request = null;
        }
    }


    // The header survives same-document navigation. Keep its timestamp and listeners,
    // but detach all requests, controls and timers belonging to the previous page.
    function mount() {
        active?.dispose();
        const signal = window.factoryPageSignal;
        if (signal?.aborted) return;
        const controls = new AbortController();
        const detail = document.querySelector('header[data-live-order]');
        const target = detail?.dataset.liveDetail || location.href;
        const page = {
            carts: document.querySelector('[data-live-carts]'),
            list: bindList(new URL(location.href), controls.signal),
            url: new URL(target, location.origin),
            version: document.getElementById('main-content')?.dataset.liveVersion ||
                (detail || document.querySelector('[data-stock-balance]') ? 'check' : ''),
            lastSync: performance.now(),

            dispose() {
                if (active !== page) return;
                active = null;
                signal?.removeEventListener("abort", page.dispose);
                controls.abort();

                clearTimeout(page.slow);
                clearTimeout(page.deadline);
                page.request?.abort();
            },
        };
        active = page;
        signal?.addEventListener("abort", page.dispose, { once: true });
        // Never fetch the list again just because the server rendered it.
        refresh();
    }

    function acknowledge(time) {
        since = time;
        lastCount = 0;
        notice.hidden = true;
    }

    notice.addEventListener("click", () => {
        acknowledge(checkedAt);
        try {
            localStorage.setItem(storageKey, String(since));
        } catch {
            // Keep the acknowledgment in this tab when storage is unavailable.
        }
    });
    window.addEventListener("storage", event => {
        const time = Number(event.newValue);
        if (event.key === storageKey && time > since) {
            acknowledge(time);
            refresh();
        }
    });
    window.addEventListener("online", refresh);
    window.addEventListener("offline", () => showIssue(true));
    window.addEventListener("pageshow", event => {
        active?.list?.remember();
        if (event.persisted) refresh();
    });
    document.addEventListener("visibilitychange", refresh);
    document.addEventListener("factory:render", mount);
    mount();
    setInterval(refresh, pollMs);
})();
