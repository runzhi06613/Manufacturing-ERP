(window.factoryRegister || ((_, mount) => mount()))('customer-partials', () => {
  const main = document.querySelector('#main-content');
  if (!main || !main.querySelector('[data-customer-edit]') || !window.fetch) return;
  const en = document.documentElement.lang.startsWith('en');
  let saving = false;
  function init() {
    const policy = main.querySelector('#account-schedule select[name=policy]');
    if (policy) {
      const update = () => {
        for (const name of ['zone','opens','cutoff']) {
          const control = policy.form.elements.namedItem(name);
          control.disabled = policy.value !== 'custom';
          control.closest('.field').hidden = control.disabled;
        }
      };
      policy.addEventListener('input', update);
      policy.addEventListener('change', update);
      update();
    }
    const select = main.querySelector('.offer-editor select[name=customer]');
    if (select) {
      const output = select.form.querySelector('.offer-selected');
      const update = () => {
        output.hidden = !select.value;
        output.textContent = select.value ? select.selectedOptions[0].textContent : '';
      };
      select.addEventListener('change',update);
      update();
    }
    for (const box of main.querySelectorAll('[data-picker]')) {
      const items = [...box.querySelectorAll('[name=category]')];
      const search = box.querySelector('[type=search]');
      const all = box.querySelector('[data-all]');
      const submit = box.closest('form').querySelector('button[type=submit]');
      const shown = () => items.filter(item => !item.parentElement.hidden);
      function update() {
        const count = items.filter(item => item.checked).length;
        box.querySelector('output').textContent = count;
        submit.disabled = count === 0;
        const list = shown();
        all.disabled = !list.length;
        all.checked = list.length > 0 && list.every(item => item.checked);
        all.indeterminate = !all.checked && list.some(item => item.checked);
        box.querySelector('p').hidden = !!list.length;
      }
      search.addEventListener('input', () => {
        const q = search.value.trim().toLowerCase();
        for (const item of items) item.parentElement.hidden = !item.parentElement.textContent.toLowerCase().includes(q);
        update();
      });
      search.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
      all.addEventListener('change', () => { for (const item of shown()) item.checked = all.checked; });
      box.querySelector('[data-reset]').onclick = () => { for (const item of items) item.checked = false; update(); };
      box.addEventListener('change', update);
      box.querySelector('[data-picker-tools]').hidden = false;
      update();
    }
  }
  init();
  const toast = document.createElement('div');
  toast.role = 'status';
  toast.className = 'customer-saved';
  document.body.append(toast);
  let timer;
  const lifetime = window.factoryPageSignal;
  lifetime?.addEventListener('abort', () => {
    clearTimeout(timer);
    toast.remove();
  }, {once:true});
  function notify(text, failed) {
    toast.textContent = text;
    toast.classList.toggle('failed', failed);
    clearTimeout(timer);
    timer = setTimeout(() => toast.textContent = '', failed ? 8000 : 3500);
  }
  main.addEventListener('input', event => {
    const form = event.target.form;
    if (form?.method === 'post' && !event.target.closest('[data-picker-tools]')) form.dataset.dirty = '1';
  });
  function draftForms() {
    return [...main.querySelectorAll('form')].filter(f => f.matches('[data-terms-form],.factory-edit-form .stack,[id=customer-terms-lock-category],.category-unlock form'));
  }
  function identity(f) {
    return f.closest('article')?.id || f.elements.bulk_action?.value || f.action;
  }
  // Keep the original form and unsaved drafts intact until the signed review succeeds.
  function confirmAccount(review) {
    return new Promise(resolve => {
      const dialog = document.createElement('dialog');
      dialog.className = 'account-review-dialog';
      dialog.setAttribute('aria-labelledby','review-title');
      const form = review.querySelector('form');
      const login = form.elements.verify_login;
      const expected = review.querySelector('[data-login]').textContent;
      const error = form.querySelector('[role=alert]');
      let confirmed = null;
      review.querySelector('[data-review-cancel]').onclick = event => {
        event.preventDefault();
        dialog.close();
      };
      login.oninput = () => {
        error.hidden = true;
        login.removeAttribute('aria-invalid');
      };
      form.onsubmit = event => {
        event.preventDefault();
        if (login.value !== expected) {
          error.hidden = false;
          login.setAttribute('aria-invalid','true');
          login.focus();
          return;
        }
        confirmed = new FormData(form);
        dialog.close();
      };
      dialog.onclose = () => { dialog.remove(); resolve(confirmed); };
      dialog.append(review);
      document.body.append(dialog);
      dialog.showModal();
      login.focus();
    });
  }
  main.addEventListener('submit', async event => {
    if (typeof HTMLDialogElement === 'undefined') return;
    const form = event.target;
    if (event.defaultPrevented || form.method !== 'post') return;
    event.preventDefault();
    if (saving) return;
    const data = new FormData(form);
    const btn = event.submitter;
    if (btn?.name) data.append(btn.name,btn.value);
    if (form.querySelector('[data-picker]') && !data.has('category')) return;
    if (document.querySelector('[data-factory-writing]')) return;
    saving = true;
    let started = performance.now();
    document.dispatchEvent(new Event('factory:saving'));
    form.dataset.dirty = '';
    form.setAttribute('aria-busy','true');
    const controls = [...form.querySelectorAll('input:not(:disabled),button:not(:disabled),select:not(:disabled),textarea:not(:disabled)')];
    controls.forEach(e => e.disabled = true);
    const anchor = form.closest('article,.factory-edit-form,#terms-category-visibility');
    const fail = en ? 'Unable to confirm changes. Check the connection and try again.' : '无法确认保存结果，请检查网络后重试。';
    try {
      async function send(body) {
        const res = await fetch(form.getAttribute('action') || location.href,{method:'POST',body,cache:'no-store',mode:'same-origin',signal:AbortSignal.timeout(25000)});
        if (!main.isConnected) throw Error();
        const page = new DOMParser().parseFromString(await res.text(),'text/html');
        if (page.querySelector('[data-factory-viewer]')?.dataset.factoryViewer !== document.querySelector('[data-factory-viewer]')?.dataset.factoryViewer) throw Error();
        return {res,page};
      }
      let {res,page} = await send(data);
      const review = page.querySelector('[data-access-review]');
      if (res.ok && review) {
        const verified = await confirmAccount(review);
        if (!verified) {
          form.dataset.dirty = '1';
          return;
        }
        started = performance.now();
        ({res,page} = await send(verified));
      }
      const content = page.querySelector('#main-content');
      if (!content?.querySelector('[data-customer-edit]') || content.querySelector('[data-customer-edit]').dataset.customerEdit !== main.querySelector('[data-customer-edit]').dataset.customerEdit) throw Error();
      const error = content.querySelector('.messages .error,.messages .danger,[role=alert]:not([hidden]),.errorlist');
      if (!res.ok || error) {
        form.dataset.dirty = '1';
        notify(error?.textContent.trim() || fail,true);
        return;
      }
      document.dispatchEvent(new CustomEvent('factory:timing',{
        detail:{post:true,duration:performance.now()-started}
      }));
      // The signed access-review screens below can change the whole set of
      // rows. The account page only needs the affected fields and status.
      if (form.matches('[data-customer-billing],[data-customer-status]')) {
        const updates = ['.factory-page-head p bdi','.factory-page-head .badge','[data-customer-status] button']
          .map(selector => [main.querySelector(selector),content.querySelector(selector)]);
        const billing = form.hasAttribute('data-customer-billing');
        const fields = billing ? ['display_name','billing_address'].map(name =>
          [form.elements.namedItem(name),content.querySelector('[data-customer-billing]')?.elements.namedItem(name)]) : [];
        if ([...updates,...fields].some(([old,fresh]) => !old || !fresh)) throw Error();
        for (const [old,fresh] of updates) {
          old.textContent = fresh.textContent;
          old.className = fresh.className;
          if (old.tagName === 'BUTTON') old.value = fresh.value;
        }
        for (const [old,fresh] of fields) old.defaultValue = old.value = fresh.value;
        main.querySelector('.messages')?.remove();
        notify(content.querySelector('.messages')?.textContent.trim() || (en?'Saved':'已保存'),false);
        return;
      }
      const drafts = draftForms().filter(f=>f!==form && f.dataset.dirty);
      const y = anchor?.getBoundingClientRect().top;
      // Keep edits outside this submission even when a filter removes a row.
      for (const draft of drafts) {
        const node = draft.closest('article');
        if (node && !content.querySelector('#'+node.id)) content.append(node.cloneNode(true));
      }
      main.replaceChildren(...content.childNodes);
      document.title = page.title;
      const msg = main.querySelector('.messages');
      notify(msg?.textContent.trim() || (en?'Saved':'已保存'),false);
      msg?.remove();
      init();
      document.dispatchEvent(new Event('customer:render'));
      for (const draft of drafts) {
        const target = draftForms().find(t => identity(t) === identity(draft));
        if (!target) continue;
        for (const field of draft.elements) {
          if (!field.name || ['hidden','submit','button'].includes(field.type)) continue;
          const item = [...target.elements].find(t => t.name === field.name && (!['checkbox','radio'].includes(t.type) || t.value===field.value));
          if (!item) continue;
          if (['checkbox','radio'].includes(field.type)) item.checked = field.checked;
          else item.value = field.value;
          item.dispatchEvent(new Event('input',{bubbles:true}));
        }
        target.querySelector('[data-picker]')?.dispatchEvent(new Event('change'));
      }
      const next = anchor?.id ? document.getElementById(anchor.id) : main.querySelector('.factory-edit-form');
      if (next && y !== undefined) window.scrollBy(0,next.getBoundingClientRect().top-y);
    } catch {
      form.dataset.dirty = '1';
      if (main.isConnected) notify(fail,true);
    } finally {
      controls.forEach(e => e.disabled = false);
      if (btn?.isConnected) btn.focus({preventScroll:true});
      form.removeAttribute('aria-busy');
      saving = false;
    }
  });
});
