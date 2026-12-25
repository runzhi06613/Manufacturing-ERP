(window.factoryRegister || ((_, mount) => mount()))('statement-mail', () => {
  const search = document.querySelector('#mail-search');
  const choices = document.querySelectorAll('[data-mail-option]');
  search?.addEventListener('input', () => {
    const query = search.value.trim().toLowerCase();
    for (const choice of choices) choice.style.display = choice.textContent.toLowerCase().includes(query) ? 'block' : 'none';
  });
  const form = document.querySelector('[data-mail-batch]');
  if (!form || !window.fetch) return;
  const button = form.querySelector('[data-send-statements]');
  const sender = document.getElementById('personal-sender');
  const auth = document.getElementById('personal-auth');
  form.addEventListener('submit', event => event.preventDefault());
  async function deliver(article, draft) {
    const output = article.querySelector('output');
    const previous = output.textContent;
    const body = new FormData();
    body.set('csrfmiddlewaretoken', form.elements.csrfmiddlewaretoken.value);
    body.set('ticket', article.querySelector('[data-mail-ticket]').value);
    body.set('confirm', '1');
    article.querySelectorAll('[data-invoice]:checked').forEach(input => body.append('invoice', input.value));
    if (article.querySelector('[data-pdf-only]:checked')) body.set('pdf_only', '1');
    if (draft) {
      body.set('draft', '1');
    } else {
      if (sender && auth) {
        body.set('sender', sender.value);
        body.set('app_password', auth.value);
      }
      output.textContent = form.dataset.progress;
    }
    try {
      const result = await fetch(form.action, {method:'POST', body, mode:'same-origin', redirect:'error',
        cache:'no-store', signal:AbortSignal.timeout(30000)});
      if (draft && result.ok && result.headers.get('Content-Type')?.startsWith('message/rfc822')) {
        const link = document.createElement('a');
        link.href = URL.createObjectURL(await result.blob());
        link.download = result.headers.get('Content-Disposition')?.match(/statement-[-0-9]+\.eml/)?.[0] || 'statement.eml';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 30000);
        output.textContent = previous;
        return true;
      }
      const data = await result.json();
      output.textContent = data.message || form.dataset.unknown;
      return result.ok;
    } catch {
      output.textContent = draft ? previous : form.dataset.unknown;
      return false;
    }
  }
  for (const draft of form.querySelectorAll('[data-draft]')) {
    draft.disabled = false;
    draft.addEventListener('click', async () => {
      draft.disabled = true;
      try { await deliver(draft.closest('[data-recipient]'), true); }
      finally { draft.disabled = false; }
    });
  }
  if (!button) return;
  function ready() {
    button.disabled = form.hasAttribute('data-started') || !!sender && (!sender.validity.valid || !sender.value || !auth.value.trim());
  }
  sender?.addEventListener('input', ready);
  auth?.addEventListener('input', ready);
  ready();
  button.addEventListener('click', async () => {
    button.disabled = true;
    form.setAttribute('data-started', '');
    document.dispatchEvent(new Event('factory:saving'));
    form.setAttribute('aria-busy', 'true');
    const controls = [...form.querySelectorAll('input[type=checkbox], [data-draft]'), sender, auth].filter(Boolean);
    controls.forEach(input => { input.disabled = true; });
    try {
      for (const ticket of form.querySelectorAll('[name=ticket]')) {
        if (!form.isConnected || !await deliver(ticket.closest('[data-recipient]'), false)) break;
      }
    } finally {
      if (auth) auth.value = '';
      controls.forEach(input => { input.disabled = false; });
      form.removeAttribute('aria-busy');
    }
  }, {once:true});
});
