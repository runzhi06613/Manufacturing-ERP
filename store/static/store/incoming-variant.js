(window.factoryRegister || ((_, mount) => mount()))('incoming-variant', () => {
const registrationForm = document.querySelector('[data-incoming-registration]');
const variantDialog = document.querySelector('#incoming-variant-dialog');
const variantContent = document.querySelector('[data-incoming-variant-content]');
const variantClose = variantDialog?.querySelector('form[method="dialog"] button');
const productSelector = '[data-incoming-product]';
const modeSelector = 'input[name="sku_mode"], input[name$="-sku_mode"]';

function activeIncomingLines() {
    return [...registrationForm.querySelectorAll('[data-incoming-sku-line]:not([hidden])')];
}

function vacantIncomingLines() {
    return activeIncomingLines().filter(line => !line.querySelector(productSelector).value
        && !line.querySelector('input[name$="quantity"]').value
        && !line.querySelector('input[name$="-name"]')?.value.trim()
        && !line.querySelector('input[type="file"]')?.files.length);
}

function initIncomingLines() {
    const rows = registrationForm.querySelector('#incoming-sku-lines');
    const template = registrationForm.querySelector('#incoming-sku-line-template');
    const total = registrationForm.elements.namedItem('lines-TOTAL_FORMS');
    const maxExtra = Number(registrationForm.elements.namedItem('lines-MAX_NUM_FORMS')?.value);
    const add = registrationForm.querySelector('[data-add-incoming-line]');
    if (!rows || !template || !total || !maxExtra || !add) return;

    function refresh() {
        const lines = activeIncomingLines();
        lines.forEach((line, index) => {
            const heading = line.querySelector('[data-incoming-line-title]');
            if (heading) heading.textContent = `${registrationForm.dataset.incomingVariantTitle} ${index + 1}`;
            const remove = line.querySelector('[data-remove-incoming-line]');
            if (remove) remove.hidden = false;
        });
        add.disabled = lines.length >= maxExtra + 1;
    }

    function append() {
        const removed = rows.querySelector('[data-incoming-sku-line][hidden]');
        if (!removed && Number(total.value) >= maxExtra) return null;
        const index = removed ? removed.querySelector('[name$="-DELETE"]').name.split('-')[1] : total.value;
        const fragment = template.content.cloneNode(true);
        const line = fragment.querySelector('[data-incoming-sku-line]');
        for (const field of line.querySelectorAll('[name], [id], [for], [aria-describedby]')) {
            for (const attribute of ['name', 'id', 'for', 'aria-describedby']) {
                const value = field.getAttribute(attribute);
                if (value?.includes('__prefix__')) field.setAttribute(attribute, value.replaceAll('__prefix__', index));
            }
        }
        if (removed) {
            removed.replaceWith(line);
            rows.append(line);
        } else {
            rows.append(line);
            total.value = Number(total.value) + 1;
        }
        refresh();
        return line;
    }

    add.hidden = false;
    refresh();
    add.addEventListener('click', () => append()?.querySelector(productSelector).focus());
    rows.addEventListener('click', event => {
        const remove = event.target.closest('[data-remove-incoming-line]');
        if (!remove) return;
        const line = remove.closest('[data-incoming-sku-line]');
        const deletion = line.querySelector('[name$="-DELETE"]');
        for (const field of line.querySelectorAll('input, select, textarea')) field.disabled = field !== deletion;
        deletion.checked = true;
        line.hidden = true;
        refresh();
        add.focus();
    });

    registrationForm.addEventListener('change', event => {
        if (event.target.matches(productSelector)) event.target.closest('[data-incoming-sku-line]').querySelector(modeSelector).value = 'existing';
    });

    registrationForm.addEventListener('submit', event => {
        const unresolved = Array.from(registrationForm.querySelectorAll('[data-incoming-sku-line]:not([hidden])'))
            .find(line => line.querySelector(modeSelector).value === 'new' && !line.querySelector(productSelector).value);
        if (!unresolved) return;
        event.preventDefault();
        unresolved.querySelector('[data-incoming-variant-link]').focus();
    });
    return {
        append,
        templateSelect: template.content.querySelector(productSelector),
        capacity: () => maxExtra + 1 - activeIncomingLines().length + vacantIncomingLines().length,
    };
}

const incomingLines = registrationForm ? initIncomingLines() : null;

function filterProductChoices(field) {
    const picker = field.form;
    if (!picker?.hasAttribute('data-incoming-variant-picker')) return;
    const choices = picker.querySelector('[data-incoming-variant-choices]');
    const results = choices.querySelector('[data-incoming-variant-results]');
    const empty = choices.querySelector('[data-incoming-variant-empty]');
    const matches = field.value.trim().normalize('NFKC').toLocaleLowerCase();
    const changed = field.value.trim() !== field.defaultValue.trim();
    const nextStep = variantContent.querySelector('[data-incoming-variant-next-step]');
    const continueAction = picker.querySelector('[data-incoming-variant-continue]');
    if (nextStep) nextStep.hidden = changed;
    if (continueAction) continueAction.hidden = !changed;
    choices.hidden = picker.hasAttribute('data-incoming-variant-resolved') && !changed;
    if (choices.hidden) return;

    let hasMatches = false;
    for (const link of results.querySelectorAll('[data-incoming-variant-choice]')) {
        const visible = link.textContent.trim().normalize('NFKC').toLocaleLowerCase().includes(matches);
        link.parentElement.hidden = !visible;
        hasMatches ||= visible;
    }
    results.hidden = !hasMatches;
    empty.hidden = hasMatches;
}

if (variantContent) {
    const nameField = variantContent.querySelector('.incoming-variant-search input[name="product_name"]');
    if (nameField) filterProductChoices(nameField);
    variantContent.addEventListener('input', event => {
        if (event.target.name === 'product_name') filterProductChoices(event.target);
    });
    variantContent.addEventListener('keydown', event => {
        if (event.isComposing || !['ArrowDown', 'ArrowUp'].includes(event.key)) return;
        const field = variantContent.querySelector('.incoming-variant-search input[name="product_name"]');
        const currentLink = event.target.closest('[data-incoming-variant-choice]');
        if (event.target !== field && !currentLink) return;
        const options = Array.from(variantContent.querySelectorAll(
            '[data-incoming-variant-choices]:not([hidden]) li:not([hidden]) [data-incoming-variant-choice]'
        ));
        if (!options.length) return;
        event.preventDefault();
        if (currentLink) {
            const next = options.indexOf(currentLink) + (event.key === 'ArrowDown' ? 1 : -1);
            (options[next] ?? field).focus();
        } else {
            (event.key === 'ArrowDown' ? options[0] : options.at(-1)).focus();
        }
    });
}

if (registrationForm && variantDialog?.showModal && variantContent && variantClose) {
    let currentLink;
    let batchLimit;
    const status = registrationForm.querySelector('[data-incoming-variant-message]');

    function selectCreatedVariants(variants, targetLine) {
        const selects = [...registrationForm.querySelectorAll(productSelector)];
        if (incomingLines?.templateSelect) selects.push(incomingLines.templateSelect);
        for (const select of selects) {
            for (const { id, label } of variants) {
                if (!Array.from(select.options).some(option => option.value === id)) select.add(new Option(label, id));
            }
        }
        const vacant = targetLine ? [targetLine] : vacantIncomingLines();
        for (const { id } of variants) {
            const line = vacant.shift() || incomingLines?.append();
            if (!line) break;
            line.querySelector(productSelector).value = id;
            line.querySelector(modeSelector).value = 'new';
        }
        if (status && !targetLine) status.textContent = status.dataset.added;
    }

    async function loadVariantForm(url, options) {
        variantDialog.setAttribute('aria-busy', 'true');
        variantClose.disabled = true;
        try {
            url.searchParams.set('fragment', '1');
            if (batchLimit) url.searchParams.set('limit', batchLimit);
            const response = await fetch(url, options);
            if (!response.ok || response.redirected) throw new Error('Variant request failed');
            if (response.headers.get('Content-Type')?.includes('application/json')) {
                const result = await response.json();
                selectCreatedVariants(result.variants || [result], currentLink.closest('[data-incoming-sku-line]'));
                variantDialog.close();
                currentLink.focus();
            } else {
                variantContent.innerHTML = await response.text();
                const nameField = variantContent.querySelector('.incoming-variant-search input[name="product_name"]');
                if (nameField) filterProductChoices(nameField);
                variantContent.dispatchEvent(new Event('factory:variants-loaded', { bubbles: true }));
            }
        } catch {
            const message = document.createElement('p');
            message.setAttribute('role', 'alert');
            message.textContent = variantContent.dataset.loadError;
            const fallback = currentLink.cloneNode(true);
            fallback.removeAttribute('data-incoming-variant-link');
            fallback.removeAttribute('data-incoming-variant-batch-link');
            variantContent.replaceChildren(message, fallback);
        } finally {
            variantClose.disabled = false;
            variantDialog.removeAttribute('aria-busy');
            if (variantDialog.open) {
                const nextField = variantContent.querySelector('form[method="post"] [aria-invalid="true"]')
                    ?? variantContent.querySelector('form[method="post"] input:not([type="hidden"]), select[name="group"]')
                    ?? variantContent.querySelector('input[name="product_name"]');
                nextField?.focus();
            }
        }
    }

    variantDialog.addEventListener('cancel', event => {
        if (variantDialog.hasAttribute('aria-busy')) event.preventDefault();
    });

    variantContent.addEventListener('click', event => {
        const choice = event.target.closest('[data-incoming-variant-choice]');
        if (!choice || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (!variantDialog.hasAttribute('aria-busy')) loadVariantForm(new URL(choice.href));
    });

    registrationForm.addEventListener('click', event => {
        const link = event.target.closest('[data-incoming-variant-link], [data-incoming-variant-batch-link]');
        if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        const batch = link.hasAttribute('data-incoming-variant-batch-link');
        batchLimit = batch ? incomingLines?.capacity() : null;
        if (batch && !batchLimit) {
            if (status) status.textContent = status.dataset.limit;
            return;
        }
        currentLink = link;
        const title = variantDialog.querySelector('h2');
        title.textContent = link.dataset.incomingBatchTitle || link.textContent.trim();
        variantDialog.classList.toggle('incoming-variant-dialog-wide', batch);
        variantContent.replaceChildren();
        variantDialog.showModal();
        const url = new URL(link.href);
        const name = registrationForm.elements.namedItem('name').value.trim();
        if (batch && name) url.searchParams.set('product_name', name);
        loadVariantForm(url);
    });

    variantDialog.addEventListener('submit', event => {
        const form = event.target;
        if (form.method === 'dialog') return;
        event.preventDefault();
        if (variantDialog.hasAttribute('aria-busy')) return;
        const url = new URL(form.action);
        const values = new FormData(form);
        if (form.method === 'post') {
            loadVariantForm(url, { method: 'POST', body: values });
        } else {
            url.search = new URLSearchParams(values);
            loadVariantForm(url);
        }
    });
}

});
