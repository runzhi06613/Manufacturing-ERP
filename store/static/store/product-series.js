(window.factoryRegister || ((_, mount) => mount()))('product-series', () => {
  const preview = document.querySelector('[data-series-preview]');
  const signal = window.factoryPageSignal;
  if (!preview || signal?.aborted || preview.seriesPreviewReady) return;
  preview.seriesPreviewReady = true;
  const form = preview.closest('form');
  const values = [...form.querySelectorAll('[data-series-value] input')];
  const chips = preview.querySelector('[data-preview-values]');
  function paint() {
    const option = form.querySelector('input[name=axis]:checked');
    if (!option) return;
    const axis = option.closest('label').textContent.trim();
    form.querySelectorAll('[data-series-axis]').forEach(el => el.textContent = axis);
    values.forEach(field => field.placeholder = preview.dataset[option.value]);
    const title = form.elements.namedItem('title').value.trim();
    const labels = values.map(input => input.value.trim()).filter(Boolean);
    preview.hidden = !title || !labels.length;
    preview.querySelector('[data-preview-title]').textContent = title;
    chips.replaceChildren(...labels.map(label => {
      const chip = document.createElement('span');
      chip.textContent = label;
      return chip;
    }));
  }
  form.addEventListener('input', paint, {signal});
  paint();
});
