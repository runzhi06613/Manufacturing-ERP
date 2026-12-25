(window.factoryRegister || ((_, mount) => mount()))('catalog-discount', () => {
  const options = {signal: window.factoryPageSignal};
  const decimal = new Intl.NumberFormat(document.documentElement.lang || undefined,
    {minimumFractionDigits: 2, maximumFractionDigits: 2});

  function preview(form) {
    const input = form.elements.rate;
    const target = form.querySelector('[data-rate-output]');
    if (!input.validity.valid || !Number.isFinite(input.valueAsNumber)) {
      target.textContent = '—';
      return;
    }
    // Millitenths of the list price, rounded to cents like the saved quote.
    const fraction = BigInt(Math.round(input.valueAsNumber * 1000));
    const cents = (BigInt(form.dataset.previewCents) * fraction + 5000n) / 10000n;
    target.textContent = decimal.format(Number(cents) / 100);
  }
  function init() {
    document.querySelectorAll('form[data-preview-cents]').forEach(preview);
  }
  document.addEventListener('input', event => {
    const form = event.target.closest('form[data-preview-cents]');
    if (form) preview(form);
  }, options);
  document.addEventListener('customer:render', init, options);
  init();
});
