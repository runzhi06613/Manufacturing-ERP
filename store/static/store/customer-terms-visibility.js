(window.factoryRegister || ((_, mount) => mount()))('customer-terms-visibility', () => {
  function init() {

    for (const form of document.querySelectorAll('[data-terms-confirm]')) {
        form.addEventListener('submit', event => {
            if (!window.confirm(form.dataset.termsConfirm)) event.preventDefault();
        });
    }

    const form = document.getElementById('customer-terms-hide-products');
    if (!form) return;

    const checkboxes = [...document.querySelectorAll('[data-terms-group]')];
    const onPage = new Set(checkboxes.map(checkbox => checkbox.value));
    const selectPage = form.querySelector('[data-terms-select-page]');
    const clear = form.querySelector('[data-terms-clear]');
    const count = form.querySelector('[data-terms-selection-count]');
    const offPageStatus = form.querySelector('[data-terms-off-page]');
    const offPageCount = form.querySelector('[data-terms-off-page-count]');
    const extraFields = form.querySelector('[data-terms-extra-fields]');
    const submitButtons = form.querySelectorAll('button[type=submit]');
    const storageKey = `factory-hidden-product-picker:${form.dataset.termsViewer}:${form.dataset.termsCustomer}`;
    const format = new Intl.NumberFormat(document.documentElement.lang || undefined);

    function load() {
        try {
            const ids = JSON.parse(sessionStorage.getItem(storageKey));
            if (Array.isArray(ids)) return new Set(ids.filter(id => typeof id === 'string' && /^[1-9][0-9]{0,18}$/.test(id)));
        } catch {
            // The checkboxes work on the current page when browser storage is unavailable.
        }
        return new Set();
    }

    function withoutResetMarker(address) {
        const url = new URL(address);
        url.searchParams.delete('visibility_done');
        return url;
    }

    let selected = form.hasAttribute('data-terms-reset') ? new Set() : load();

    function update() {
        for (const checkbox of checkboxes) checkbox.checked = selected.has(checkbox.value);

        const offPage = [...selected].filter(id => !onPage.has(id));
        const checkedOnPage = selected.size - offPage.length;
        selectPage.disabled = onPage.size === 0;
        selectPage.checked = onPage.size > 0 && checkedOnPage === onPage.size;
        selectPage.indeterminate = checkedOnPage > 0 && checkedOnPage < onPage.size;
        clear.disabled = selected.size === 0;
        for (const button of submitButtons) button.disabled = clear.disabled;
        count.textContent = format.format(selected.size);
        offPageStatus.hidden = offPage.length === 0;
        offPageCount.textContent = format.format(offPage.length);

        extraFields.replaceChildren(...offPage.map(id => {
            const field = document.createElement('input');
            field.type = 'hidden';
            field.name = 'groups';
            field.value = id;
            return field;
        }));

        try {
            sessionStorage.setItem(storageKey, JSON.stringify([...selected]));
        } catch {
            // The current page keeps its selection in memory.
        }
    }

    for (const checkbox of checkboxes) {
        checkbox.addEventListener('change', () => {
            if (checkbox.checked) selected.add(checkbox.value);
            else selected.delete(checkbox.value);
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
    });

    if (form.hasAttribute('data-terms-reset')) {
        history.replaceState(history.state, '', withoutResetMarker(location.href));
        for (const link of document.querySelectorAll('.factory-pagination a')) link.href = withoutResetMarker(link.href);
    }

    form.querySelector('[data-terms-selection]').hidden = false;
    update();

    window.addEventListener('pageshow', event => {
        if (event.persisted) {
            selected = load();
            update();
        }
    }, {once:true,signal:window.factoryPageSignal});
  }
  document.addEventListener("customer:render", init, {signal:window.factoryPageSignal});
  init();
});
