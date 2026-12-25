(window.factoryRegister || ((_, mount) => mount()))('inline-category', () => {
  const signal = window.factoryPageSignal;
  const categoryDialog = document.querySelector('[data-inline-category]');
  const categorySelect = document.querySelector('[data-inline-category-choice] select');

  if (!categoryDialog?.showModal || !categorySelect || signal?.aborted || categoryDialog.inlineCategoryReady) return;
  categoryDialog.inlineCategoryReady = true;
  const form = categoryDialog.querySelector('form');
  const name = form.elements.namedItem('name');
  const save = form.querySelector('[type="submit"]');
  const cancel = form.querySelector('[data-category-cancel]');
  const error = form.querySelector('[role="alert"]');
  const createOption = new Option(categoryDialog.dataset.optionLabel, '__new_category__');
  let selected = categorySelect.value;
  categorySelect.add(createOption);

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
    if (message) name.setAttribute('aria-invalid', 'true');
    else name.removeAttribute('aria-invalid');
  }

  categorySelect.addEventListener('change', () => {
    if (categorySelect.value !== createOption.value) {
      selected = categorySelect.value;
      return;
    }
    categorySelect.value = selected;
    form.reset();
    showError('');
    categoryDialog.showModal();
  });

  cancel.addEventListener('click', () => categoryDialog.close());
  categoryDialog.addEventListener('cancel', event => {
    if (save.disabled) event.preventDefault();
  });
  categoryDialog.addEventListener('close', () => {
    if (!signal?.aborted && categorySelect.isConnected && !categoryDialog.open) categorySelect.focus();
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = cancel.disabled = true;
    showError('');
    try {
      const response = await fetch(form.action, {
        method: 'POST', body: new FormData(form), headers: { Accept: 'application/json' }, signal,
      });
      if (response.redirected || !response.headers.get('Content-Type')?.includes('application/json')) {
        throw new Error();
      }
      const result = await response.json();
      if (signal?.aborted || !form.isConnected) return;
      if (!response.ok) {
        showError(result.error || categoryDialog.dataset.saveError);
        name.focus();
        return;
      }
      selected = String(result.id);
      let option = Array.from(categorySelect.options).find(candidate => candidate.value === selected);
      if (!option) {
        option = new Option(result.name, selected);
        categorySelect.add(option, createOption);
      }
      option.toggleAttribute('data-meat-category', result.is_meat === true);
      categorySelect.value = selected;
      categorySelect.dispatchEvent(new Event('change', { bubbles: true }));
      categoryDialog.close();
    } catch {
      if (signal?.aborted || !form.isConnected) return;
      showError(categoryDialog.dataset.saveError);
      name.focus();
    } finally {
      save.disabled = cancel.disabled = false;
    }
  }, {signal});
});
