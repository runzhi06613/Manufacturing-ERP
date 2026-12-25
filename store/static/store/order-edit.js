(window.factoryRegister || ((_, mount) => mount()))('order-edit', () => {
  const form = document.querySelector('[data-order-edit]');
  if (!form) return;
  const add = form.querySelector('[data-add-line]');
  const total = form.elements['lines-TOTAL_FORMS'];
  const rows = form.querySelector('[data-order-lines]');
  const template = form.querySelector('[data-order-empty-line]');
  const preview = form.querySelector('[data-order-preview]');
  const lookups = new WeakMap();
  function lookup(input) {
    const label = input.closest('fieldset').querySelector('[data-product-name]');
    const sku = input.value.trim();
    clearTimeout(lookups.get(input));
    label.textContent = '';
    const row = input.closest('fieldset');
    row.orderQuote = null;
    if (!sku) return;
    const timer = setTimeout(async () => {
      if (!input.isConnected || input.value.trim() !== sku) return;
      try {
        const url = new URL(form.dataset.skuUrl, location.origin);
        url.searchParams.set('sku', sku);
        if (preview) {
          url.searchParams.set('order', preview.dataset.order);
          url.searchParams.set('revision', form.elements.revision.value);
        }
        const response = await fetch(url, {signal:window.factoryPageSignal});
        if (!response.ok) return;
        const info = await response.json();
        if (input.isConnected && input.value.trim() === sku && lookups.get(input) === timer) {
          label.textContent = info.label;
          row.orderQuote = info.quote;
          form.dispatchEvent(new Event('order-quote'));
        }
      } catch {}
    }, 220);
    lookups.set(input, timer);
  }
  rows.addEventListener('input',event=>{
    if (event.target.matches('input[name$="-sku"]')) lookup(event.target);
  },{signal:window.factoryPageSignal});
  if (form.querySelector('.errorlist')) rows.querySelectorAll('input[name$="-sku"]').forEach(input => {
    // A validation error on one row must not request every original SKU again.
    const initial = input.closest('fieldset').querySelector('[data-line-preview]')?.dataset.sku;
    if (!initial || initial.toUpperCase() !== input.value.trim().toUpperCase()) lookup(input);
  });
  const maximum = Number(form.dataset.maxLines);
  if (!add || !total || !rows || !template || !Number.isInteger(maximum)) return;
  function refresh() {
    add.hidden = Number(total.value) >= maximum;
  }
  add.addEventListener('click', () => {
    const index = Number(total.value);
    if (index >= maximum) return;
    rows.insertAdjacentHTML('beforeend', template.innerHTML.replaceAll('__prefix__', String(index)));
    total.value = String(index + 1);
    rows.lastElementChild.querySelector('input')?.focus();
    refresh();
  }, {signal: window.factoryPageSignal});
  refresh();
});
