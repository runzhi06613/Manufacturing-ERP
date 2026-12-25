(window.factoryRegister || ((_, mount) => mount()))('product-batch', () => {
    const signal = window.factoryPageSignal;
    const form = document.getElementById('inventory-batch-form');
    if (!form || signal?.aborted || form.inventoryBatchReady) return;
    form.inventoryBatchReady = true;

    const main = form.closest('main') || document;
    const products = [...main.querySelectorAll('[data-batch-product]')].filter(box => box.form === form);
    const onPage = new Set(products.map(product => product.value));
    const selectPage = form.querySelector('[data-batch-page]');
    const clear = form.querySelector('[data-batch-clear]');
    const count = form.querySelector('[data-batch-count]');
    const extra = form.querySelector('[data-batch-extra]');
    const extraCount = form.querySelector('[data-batch-extra-count]');
    const otherProducts = form.querySelector('[data-batch-other-products]');
    const actions = form.querySelectorAll('button[name="action"]');
    const format = new Intl.NumberFormat(document.documentElement.lang || undefined);
    const scope = JSON.stringify([form.dataset.viewer, form.dataset.query, form.dataset.category, form.dataset.listing]);
    const storageKey = 'factory-inventory-batch';
    let selected = new Set();

    function load() {
        try {
            const saved = JSON.parse(sessionStorage.getItem(storageKey));
            if (saved?.scope === scope && Array.isArray(saved.ids)) {
                return new Set(saved.ids.filter(id => typeof id === 'string' && /^[1-9][0-9]{0,18}$/.test(id)));
            }
        } catch {
            // The current page's checkboxes still work when session storage is unavailable.
        }
        return new Set();
    }

    function update() {
        for (const product of products) product.checked = selected.has(product.value);
        const offPage = [...selected].filter(id => !onPage.has(id));
        const pageCount = selected.size - offPage.length;
        selectPage.checked = products.length > 0 && pageCount === products.length;
        selectPage.indeterminate = pageCount > 0 && pageCount < products.length;
        selectPage.disabled = products.length === 0;
        clear.disabled = selected.size === 0;
        for (const action of actions) action.disabled = selected.size < (action.value === 'merge' ? 2 : 1);
        count.textContent = format.format(selected.size);
        extraCount.textContent = format.format(offPage.length);
        extra.hidden = offPage.length === 0;

        otherProducts.replaceChildren(...offPage.map(id => {
            const field = document.createElement('input');
            field.type = 'hidden';
            field.name = 'selected';
            field.value = id;
            return field;
        }));
        try {
            sessionStorage.setItem(storageKey, JSON.stringify({ scope, ids: [...selected] }));
        } catch {
            // Keep the selection in the current page.
        }
    }

    for (const product of products) {
        product.addEventListener('change', () => {
            if (product.checked) selected.add(product.value);
            else selected.delete(product.value);
            update();
        });
    }
    selectPage.addEventListener('change', () => {
        for (const id of onPage) {
            if (selectPage.checked) selected.add(id);
            else selected.delete(id);
        }
        update();
    });
    clear.addEventListener('click', () => {
        selected.clear();
        update();
        selectPage.focus();
    });

    const sourceValue = form.elements.namedItem('return_to').value;
    const source = new URL(sourceValue, location.href);
    if (form.hasAttribute('data-batch-reset')) {
        source.searchParams.delete('batch_done');
        const url = new URL(location.href);
        if (url.pathname === source.pathname && url.searchParams.has('batch_done')) {
            url.searchParams.delete('batch_done');
            history.replaceState(history.state, '', url);
        }
        // Consume the reset once. No link back from this list should replay it.
        for (const field of main.querySelectorAll('input[name=return_to]')) {
            if (field.value === sourceValue) field.value = source.pathname + source.search;
        }
        for (const link of main.querySelectorAll('a[href*="batch_done"]')) {
            const next = new URL(link.href);
            next.searchParams.delete('batch_done');
            if (next.searchParams.has('return_to')) next.searchParams.set('return_to', source.pathname + source.search);
            link.href = next.href;
        }
    } else {
        selected = load();
    }
    form.querySelector('[data-batch-selection]').hidden = false;
    update();

    for (const link of main.querySelectorAll('[data-inventory-editor]')) {
        const target = new URL(link.href);
        const back = new URL(source);
        const group = link.dataset.inventoryEditor;
        if (group) {
            back.searchParams.set('open', group);
            back.hash = 'inventory-group-' + group;
        }
        target.searchParams.set('return_to', back.pathname + back.search + back.hash);
        link.href = target.href;
    }

    window.addEventListener('pageshow', event => {
        if (event.persisted && form.isConnected) {
            selected = load();
            update();
        }
    }, {signal});
});
