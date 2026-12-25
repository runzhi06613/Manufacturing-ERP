// The factory shell lives for the tab. Server-rendered screens are disposable.
// Never store HTML, permission checks, POST data or CSRF tokens in history.
(() => {
  'use strict';
  const layout = document.querySelector('.factory-layout[data-factory-viewer]');
  const nav = layout?.querySelector('[data-factory-navigation]');
  const boot = document.currentScript;
  if (!nav || !boot || !window.fetch || !window.AbortController) return;
  // Keep navigation even if the browser must use native form submission.
  const canSubmit = window.SubmitEvent && 'submitter' in SubmitEvent.prototype && 'inert' in HTMLElement.prototype;
  const test = document.createElement('form');
  test.innerHTML = '<button name="action" value="test"></button>';
  const hasButton = canSubmit && new FormData(test, test.firstChild).get('action') === 'test';

  const select = (root, selector) => [...root.querySelectorAll(selector)];
  const main = () => document.getElementById('main-content');
  const en = document.documentElement.lang.startsWith('en');
  const message = document.createElement('div');
  message.className = 'factory-update';
  message.setAttribute('role', 'status');
  message.setAttribute('aria-live', 'polite');
  document.body.append(message);
  let fade;
  function tell(text, warning = false) {
    clearTimeout(fade);
    message.classList.toggle('failed', warning);
    message.textContent = text;
    if (text) fade = setTimeout(() => { message.textContent = ''; }, warning ? 7800 : 2600);
  }
  const waitText = en ? 'Saving changes. Please wait.' : '正在保存，请稍候。';
  const unsaved = en ? 'Discard the unsaved edits and leave?' : '有尚未保存的修改，确定放弃并离开吗？';
  const saved = () => main().querySelector('form[aria-busy="true"][method="post" i]');
  let page = new AbortController();
  window.factoryPageSignal = page.signal;
  let request;
  let committing = false;
  let nextVisit;
  const nativeOnly = url => url.origin !== location.origin || !url.pathname.startsWith('/factory/')
    || url.pathname === '/factory/account/password/'
    || /\/(?:login|logout|language|download|export|image)\/$|\/(?:images|media)\//.test(url.pathname)
    || (url.searchParams.has('export') &&
        !(url.pathname === '/factory/orders/' && url.searchParams.get('export') === 'print'))
    || ['print','photo','template','format'].some(key => url.searchParams.has(key));
  const shellScripts = new Set(['factory-workspace','factory-performance','factory-navigation','factory-order-live',
    'incoming-reminders','settlements','support-inbox']);
  const viewScripts = new Set(['sales-sku-picker','dashboard-help','product-sales-trend','product-batch',
    'product-series','factory-variants','inline-category','edit-guard','stock-adjustment','stock-daily',
    'incoming-variant','receipt-draft','order-actions','order-payment','order-edit','order-preview','order-sku-scan','scanner/dialog',
    'catalog-discount','customer-terms','customer-terms-visibility','customer-partials','statement-mail','order-export-print']);
  function asset(url, ext) {
    const match = new URL(url, location.href);
    if (match.origin !== location.origin || match.search || match.hash) return null;
    const name = /^\/static\/store\/((?:scanner\/)?[a-z-]+)(?:\.[0-9a-f]{12})?\.(js|css)$/.exec(match.pathname);
    return name && name[2] === ext ? name[1] : null;
  }
  function scripts(doc) {
    const list = new Map();
    for (const node of select(doc,'script[src]')) {
      const src = new URL(node.getAttribute('src'), location.href).href;
      const name = asset(src,'js');
      if (shellScripts.has(name)) continue;
      if (!viewScripts.has(name)) throw Error('Unexpected page script');
      list.set(src, name === 'scanner/dialog');
    }
    return list;
  }
  // Share immutable assets between screens, never share a screen's data or listeners.
  // A superseded visit may finish loading code but cannot mount it on a later screen.
  const mounts = new Map();
  window.factoryRegister = (name, mount) => {
    const script = document.currentScript;
    if (asset(script.src,'js') !== name) throw Error('Unexpected script name');
    mounts.set(script.src, mount);
    if (!script.hasAttribute('data-factory-lazy')) mount();
  };
  const resources = new Map();
  const styles = new Map(select(document.head,'link[rel="stylesheet"]').map(style => [style.href,style]));
  const modules = new Set(select(document,'script[type="module"][src]').map(node => node.src));
  function load(key, create) {
    if (resources.has(key)) return resources.get(key);
    const node = create();
    const loading = new Promise((resolve,reject) => {
      const finish = failed => {
        clearTimeout(timeout);
        node.onload = node.onerror = null;
        if (failed) {
          resources.delete(key);
          node.remove();
          reject(Error('Asset unavailable'));
        } else resolve(node);
      };
      const timeout = setTimeout(() => finish(true), 16000);
      node.onload = () => finish(false);
      node.onerror = () => finish(true);
      document.head.append(node);
    });
    resources.set(key,loading);
    return loading;
  }
  function stylesheet(href) {
    if (styles.has(href)) return;
    return load(href, () => {
      const style = document.createElement('link');
      style.rel = 'stylesheet';
      style.href = href;
      style.media = 'not all';
      return style;
    }).then(node => styles.set(href,node));
  }
  function javascript(src, module) {
    if (module ? modules.has(src) : mounts.has(src)) return;
    return load(src, () => {
      const script = document.createElement('script');
      script.dataset.factoryLazy = '';
      if (module) script.type = 'module';
      script.src = src;
      return script;
    }).then(node => {
      if (module) modules.add(src);
      else if (!mounts.has(src)) {
        resources.delete(src);
        node.remove();
        throw Error('Missing initializer');
      }
    });
  }
  // Warm only same-origin static files after deliberate menu intent. GETs of
  // customer or inventory pages can consume messages and must never be speculative.
  let warmTimer;
  function warm(event) {
    const link = event.target.closest('a[data-warm-assets]');
    const c = navigator.connection;
    if (!link || (event.relatedTarget instanceof Node && link.contains(event.relatedTarget)) || c?.saveData || /2g|3g/.test(c?.effectiveType)) return;
    clearTimeout(warmTimer);
    warmTimer = setTimeout(() => {
      if (document.hidden || request || (!link.matches(':hover') && link !== document.activeElement)) return;
      for (const item of link.dataset.warmAssets.split(' ')) {
        const href = new URL(item,location.href).href;
        const name = asset(href,'js');
        if (asset(href,'css')) stylesheet(href)?.catch(() => {});
        else if (viewScripts.has(name) && name !== 'scanner/dialog') javascript(href,false)?.catch(() => {});
      }
    },100);
  }
  nav.addEventListener('pointerover',warm);
  nav.addEventListener('focusin',warm);
  async function prepare(doc) {
    const assets = scripts(doc);
    const desired = new Set();
    const loads = [];
    for (const link of select(doc.head,'link[rel="stylesheet"]')) {
      const href = new URL(link.getAttribute('href'), location.href).href;
      if (!asset(href,'css')) throw Error('Unexpected stylesheet');
      desired.add(href);
      loads.push(stylesheet(href));
    }
    for (const [src, module] of assets) loads.push(javascript(src,module));
    await Promise.all(loads);
    return () => {
      for (const [href,node] of styles) {
        const visible = desired.has(href);
        if (visible !== (node.media !== 'not all')) node.media = visible ? 'all' : 'not all';
      }
      for (const [src,module] of assets) if (!module) mounts.get(src)();
    };
  }

  // Keep the search control in the live document, including its focus, IME
  // and caret. Refresh its surrounding controls, messages and business rows.
  function around(old, fresh) {
    const parent = old.parentNode;
    const before = document.createDocumentFragment();
    while (fresh.previousSibling) before.prepend(fresh.previousSibling);
    const after = document.createDocumentFragment();
    while (fresh.nextSibling) after.append(fresh.nextSibling);
    while (old.previousSibling) old.previousSibling.remove();
    while (old.nextSibling) old.nextSibling.remove();
    parent.prepend(before);
    parent.append(after);
  }
  function updateList(initial, content) {
    const audit = layout.dataset.screen === 'audit_log';
    const selector = audit ? ':scope > form input[type="search"][name="operator"]'
      : ':scope > form.factory-filters input[type="search"][name="q"]';
    const search = initial.querySelector(selector);
    const next = content.querySelector(selector);
    const title = initial.querySelector(':scope > .page-head h1');
    const nextTitle = content.querySelector(':scope > .page-head h1');
    if (!search || !next || search.id !== next.id || !title || !nextTitle ||
        search.form?.parentNode !== initial || next.form?.parentNode !== content) return false;
    // Require a compatible field/grid shape before updating the live branch.
    const depth = audit ? 3 : 2;
    let a = search, b = next;
    for (let i = 0; i < depth; i++) {
      a = a.parentElement;
      b = b.parentElement;
      if (!a || !b || a.tagName !== b.tagName) return false;
    }
    if (a !== search.form || b !== next.form) return false;
    for (const name of ['aria-describedby','aria-invalid']) {
      if (next.hasAttribute(name)) search.setAttribute(name,next.getAttribute(name));
      else search.removeAttribute(name);
    }
    if (title.textContent !== nextTitle.textContent) title.textContent = nextTitle.textContent;
    if (search.value !== next.value) search.value = next.value;
    search.defaultValue = next.defaultValue;
    nextTitle.replaceWith(title);
    a = search;
    b = next;
    for (let i=0; i<=depth; i++) {
      around(a,b);
      a = a.parentNode;
      b = b.parentNode;
    }
    return true;
  }

  // Only change the active destination and badges. Keep the sidebar, focusable
  // controls, live counters and their listeners mounted across screen changes.
  const links = '.factory-nav-links a,.site-header .header-actions > a:not([data-new-orders]):not([data-incoming-reminder-indicator])';
  function syncChrome(doc) {
    const targets = select(doc, links);
    for (const link of select(document, links)) {
      const target = targets.find(node => node.getAttribute('href') === link.getAttribute('href'));
      if (target?.hasAttribute('aria-current')) link.setAttribute('aria-current','page');
      else link.removeAttribute('aria-current');
      if (link.matches('[href$="/account/password/"]')) link.hidden = !target;
      link.querySelector('[data-receipt-pending-count]')?.remove();
      const count = target?.querySelector('[data-receipt-pending-count]');
      if (count) link.append(count);
    }
    const password = targets.find(node => node.matches('[href$="/account/password/"]'));
    if (password && !document.querySelector('.header-actions > a[href$="/account/password/"]')) {
      document.querySelector('.header-actions .header-settings')?.after(password);
    }
    const language = document.querySelector('.language-picker');
    if (language) {
      language.open = false;
      language.querySelector('[name=next]').value = location.pathname + location.search;
    }
    const notice = document.querySelector('[data-new-orders]');
    if (notice) notice.dataset.since = doc.querySelector('[data-new-orders]').dataset.since;
    document.title = doc.title;
  }

  // Keep only transient navigation state, never a cached copy of business rows.
  const positions = new Map();
  const writes = [];
  // WebKit limits history operations in a sliding window. Pace only sustained
  // bursts. Subsequent clicks may still supersede a pending read during the wait.
  async function historyBudget() {
    const now = performance.now();
    while (writes.length && writes[0] < now - 10300) writes.shift();
    if (writes.length < 50) return;
    const delay = (10300 - (now - writes[0])) / Math.max(1, 94 - writes.length);
    const wait = writes.at(-1) + delay - now;
    if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
  }
  let current = location.href;
  let index = history.state?.factoryIndex || 0;
  const state = () => ({...history.state, factoryIndex:index});
  history.replaceState(state(), '', current);
  writes.push(performance.now());
  history.scrollRestoration = 'manual';
  function remember() {
    const expanded = select(main(),'details[open][id^="inventory-group-"]').map(node => node.id);
    const horizontal = select(main(),'.table-wrap').map(table => table.scrollLeft);
    positions.delete(index);
    positions.set(index, {x:scrollX,y:scrollY,url:current,expanded,horizontal});
    if (positions.size > 80) positions.delete(positions.keys().next().value);
  }
  function setAddress(job, dest, preview) {
    remember();
    if (job.pop) {
      if (dest.href !== location.href) history.replaceState({...state(),factoryIndex:job.index}, '', dest);
      index = job.index;
    } else if (preview || (dest.href !== current && !job.post)) {
      history.pushState({factoryIndex:index + 1}, '', dest);
      index++;
    } else if (dest.href !== location.href) {
      history.replaceState(state(), '', dest);
    }
    writes.push(performance.now());
    current = location.href;
  }
  function position(job, dest, preview) {
    const result = main();
    const previous = job.restore || positions.get(index);
    const restore = previous?.url === dest.href && (job.pop || job.restore || job.same);
    if (restore) {
      for (const id of previous.expanded) {
        const detail = document.getElementById(id);
        if (detail?.matches('.factory-inventory-group')) detail.open = true;
      }
      select(result,'.table-wrap').forEach((table,i) => { table.scrollLeft = previous.horizontal[i] || 0; });
    }
    const error = result.querySelector('.errorlist,.messages .error,.messages .danger,[aria-invalid="true"]');
    let anchor;
    if (dest.hash) {
      try { anchor = document.getElementById(decodeURIComponent(dest.hash.slice(1))); }
      catch { /* No matching anchor. */ }
    }
    const keep = job.same && !preview && !job.pop && !job.paginate;
    const active = keep && job.focus ? document.getElementById(job.focus) : null;
    if (active && result.contains(active)) {
      active.focus({preventScroll:true});
      if (job.caret && typeof active.setSelectionRange === 'function' && active.selectionStart !== null) {
        active.setSelectionRange(...job.caret);
      }
    }
    else {
      result.tabIndex = -1;
      result.focus({preventScroll:true});
    }
    if (restore && (job.pop || job.restore)) window.scrollTo(previous.x, previous.y);
    else if (error) error.scrollIntoView({block:'center'});
    else if (anchor) anchor.scrollIntoView({block:'start'});
    else if (keep) window.scrollTo(0,job.scroll);
    else if (job.paginate) (result.querySelector('.sales-results,.factory-table-panel,.factory-inventory-list,.table-wrap') || result).scrollIntoView();
    else window.scrollTo(0,0);
    const success = result.querySelector('.messages .success');
    if (success && !error && success.getBoundingClientRect().bottom < 0) tell(success.textContent.trim());
  }
  const dirty = () => !document.dispatchEvent(new Event('factory:check-edit',{cancelable:true}))
    || !!main().querySelector('form[method="post" i][data-dirty="1"]');
  function cancelRead() {
    if (request && !request.post && !committing) request.controller.abort();
  }
  function restoreAddress(job) {
    if (job.pop && location.href !== current) {
      if (index !== job.index) history.go(index - job.index);
      else history.replaceState(state(), '', current);
    }
  }
  function redirectAnchor(job, dest, content) {
    // Fetch strips URL fragments from redirects. Recover known server targets
    // from the new screen, without trusting a client-supplied return address.
    const group = dest.searchParams.get('open');
    if (dest.pathname === '/factory/products/' && /^\d+$/.test(group) && content.querySelector('#inventory-group-' + group))
      return 'inventory-group-' + group;
    if (job.url.pathname.endsWith('/delivery-receipt/') && content.querySelector('#delivery-receipt'))
      return 'delivery-receipt';
    if (dest.pathname === '/factory/assistant/') {
      if (content.querySelector('#assistant-confirmation')) return 'assistant-confirmation';
      if (job.body?.get('action') !== 'reset' && content.querySelector('#assistant-latest')) return 'assistant-latest';
      if (content.querySelector('#assistant-composer')) return 'assistant-composer';
    }
    return '';
  }
  async function navigate(job) {
    const {url, post, controller, signal} = job;
    const initial = main();
    const started = performance.now();
    const form = job.form;
    const timer = setTimeout(() => controller.abort(), post ? 120000 : 30000);
    request = job;
    layout.classList.add('factory-loading');
    initial.setAttribute('aria-busy','true');
    if (job.pop) initial.inert = true;
    if (post) {
      layout.dataset.factoryWriting = '';
      form.setAttribute('aria-busy','true');
      form.inert = true;
    }
    job.source?.classList.add('factory-pending');
    tell('');
    try {
      const response = await fetch(url, {
        method:post?'POST':'GET', body:job.body, signal, cache:'no-store',
        credentials:'same-origin', mode:'same-origin', headers:{Accept:'text/html'}
      });
      const final = new URL(response.url);
      if (signal.aborted) return;
      if (response.redirected && final.origin === location.origin && ['/factory/login/','/factory/account/password/'].includes(final.pathname)) {
        location.replace(final.href);
        return;
      }
      if ((!response.ok && ![400,409,422].includes(response.status)) ||
          !response.headers.get('content-type')?.includes('text/html') || nativeOnly(final)) throw Error('Unavailable');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (signal.aborted) return;
      const incoming = doc.querySelector('.factory-layout[data-factory-viewer]');
      const content = incoming?.querySelector('#main-content');
      if (!content || !doc.querySelector('[data-new-orders]') || !incoming.querySelector('[data-factory-navigation]')) throw Error('Not a factory page');
      if (incoming.dataset.factoryViewer !== layout.dataset.factoryViewer || doc.documentElement.lang !== document.documentElement.lang ||
          doc.querySelector('[data-factory-workspace]')?.getAttribute('src') !== boot.getAttribute('src')) {
        // A new session or build requires a new shell. Never replay a write.
        location.replace(post && !response.redirected ? '/factory/' : final.href);
        return;
      }
      const startScripts = await prepare(doc);
      await historyBudget();
      if (signal.aborted) throw Error('Cancelled');
      clearTimeout(timer);
      const renderStart = performance.now();
      job.scroll = scrollY;
      const focused = document.activeElement;
      job.focus = focused?.id;
      if (focused?.selectionStart != null) job.caret = [focused.selectionStart,focused.selectionEnd];
      const preview = post && !response.redirected && final.pathname !== new URL(current).pathname;
      const dest = preview ? new URL(current) : final;
      if (url.hash && !response.redirected && !preview) dest.hash = url.hash;
      if (response.redirected && !preview) dest.hash = redirectAnchor(job,dest,content);
      job.same = dest.pathname === new URL(current).pathname && incoming.dataset.screen === layout.dataset.screen;
      setAddress(job,dest,preview);
      committing = true;
      job.committed = true;
      page.abort();
      page = new AbortController();
      window.factoryPageSignal = page.signal;
      syncChrome(doc);
      layout.dataset.screen = incoming.dataset.screen;
      for (const script of select(content,'script:not([type="application/json"])')) script.remove();
      document.querySelector('[data-edit-leave-dialog]')?.remove();
      const dialog = doc.querySelector('[data-edit-leave-dialog]');
      if (dialog) document.body.append(dialog);
      const retained = job.same && !preview && ['products','orders','customers','audit_log'].includes(layout.dataset.screen)
        && updateList(initial,content);
      if (retained) initial.dataset.liveVersion = content.dataset.liveVersion || '';
      if (!retained) initial.replaceWith(content);
      else initial.inert = false;
      startScripts();
      document.dispatchEvent(new CustomEvent('factory:render',{detail:{post, pop:job.pop}}));
      current = location.href;
      position(job,new URL(current),preview);
      const end = performance.now();
      document.dispatchEvent(new CustomEvent('factory:timing',{
        detail:{post,duration:end-started,render:end-renderStart}
      }));
    } catch (error) {
      if (request !== job) return;
      restoreAddress(job);
      if (job.committed) {
        // A required control failed to initialise. Reopen only a safe GET.
        location.replace(current);
      } else if (post) {
        tell(en ? 'Save not confirmed. Check the record before retrying.' : '未能确认保存结果，请先核对记录，避免重复操作。',true);
      } else if (!job.cancelled) {
        tell(en ? 'Could not load the page. Please try again.' : '页面加载失败，已保留当前内容，请重试。',true);
      }
    } finally {
      clearTimeout(timer);
      job.source?.classList.remove('factory-pending');
      if (request === job) {
        committing = false;
        request = null;
        layout.classList.remove('factory-loading');
        initial.removeAttribute('aria-busy');
        if (initial.isConnected) initial.inert = false;
        if (!job.committed) document.dispatchEvent(new Event('factory:stay'));
        if (post) {
          delete layout.dataset.factoryWriting;
          form.removeAttribute('aria-busy');
          form.inert = false;
          document.dispatchEvent(new Event('factory:write-end'));
        }
        const next = nextVisit;
        nextVisit = null;
        if (next) visit(next.url,next);
      }
    }
  }
  function visit(url, options = {}) {
    if (nativeOnly(url)) return false;
    const back = () => {
      restoreAddress(options);
    };
    if (request && !request.signal.aborted && !request.post && !options.post && !options.pop && request.url.href === url.href) return true;
    if (request?.pop && !options.pop) return true;
    if (request?.post || saved()) {
      tell(waitText);
      back();
      return true;
    }
    if (committing) {
      if (!options.post) nextVisit = {...options,url};
      return true;
    }
    if (!options.post && dirty() && !window.confirm(unsaved)) {
      back();
      return true;
    }
    cancelRead();
    const controller = new AbortController();
    navigate({...options,url,controller,signal:controller.signal});
    return true;
  }
  window.factoryVisit = visit;
  // An external order transition can add/remove the scanner, shipping actions
  // and line validation. Use the regular page lifecycle, never a GET redirect.
  window.factoryApplyOrder = async (doc, signal) => {
    const old = main();
    const fresh = doc.getElementById('main-content');
    const busy = () => request || committing || signal.aborted || !old.isConnected ||
      old.querySelector('dialog[open]') || (CSS.supports('selector(:popover-open)') && old.querySelector(':popover-open')) || old.querySelector('form:focus-within') ||
      select(old,'textarea, input:not([type="hidden"])').some(input => input.value !== input.defaultValue);
    if (busy()) return false;
    const start = await prepare(doc);
    if (busy()) return false;
    for (const script of select(fresh,'script:not([type="application/json"])')) script.remove();
    const split = old.querySelector('#order-split[open]');
    if (split) fresh.querySelector('#order-split')?.setAttribute('open','');
    page.abort();
    page = new AbortController();
    window.factoryPageSignal = page.signal;
    old.replaceWith(fresh);
    start();
    document.dispatchEvent(new CustomEvent('factory:render',{detail:{live:true}}));
    return true;
  };
  // Keep the chart interaction synchronous. Only the address bar can be
  // rate-limited during long runs of rapid taps, never the visible numbers.
  let latestPeriod;
  async function periodAddress(link, url) {
    const ticket = latestPeriod = {};
    await historyBudget();
    if (latestPeriod !== ticket || !link.isConnected || current !== location.href ||
        request?.pop || committing || current === url.href) return;
    history.replaceState(state(), '', url);
    current = location.href;
    writes.push(performance.now());
    const next = document.querySelector('.language-picker [name=next]');
    if (next) next.value = location.pathname + location.search;
  }
  function switchRevenue(link, url) {
    const card = link.closest('#dashboard-revenue');
    const period = link.dataset.revenuePeriod;
    if (!card || !['7d', '30d'].includes(period) || url.origin !== location.origin ||
        url.pathname !== location.pathname || url.searchParams.get('revenue_period') !== period) return false;
    if (request?.pop || request?.post || committing) return true;
    const visible = card.querySelector('div[data-revenue-view]');
    const next = card.querySelector(`template[data-revenue-view="${period}"]`);
    if (!visible || (visible.dataset.revenueView !== period && !next?.content)) return false;
    cancelRead();
    if (next) {
      const open = visible.querySelector('details').open;
      const previous = document.createDocumentFragment();
      previous.append(...visible.childNodes);
      visible.append(next.content);
      next.content.append(previous);
      next.dataset.revenueView = visible.dataset.revenueView;
      visible.dataset.revenueView = period;
      visible.querySelector('details').open = open;
    }
    card.querySelector('.revenue-custom-label input').checked = false;
    card.querySelector('[name=revenue_period]').value = period;
    card.querySelectorAll('[aria-current]').forEach(el => el.removeAttribute('aria-current'));
    link.setAttribute('aria-current', 'true');
    // The fragment is for native navigation only. WebKit may otherwise
    // realign the chart to its anchor on a later layout pass.
    url.hash = '';
    periodAddress(link, url);
    return true;
  }
  window.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    const link = event.target.closest('a[href]');
    if (!(link instanceof HTMLAnchorElement) || link.closest('[data-factory-native]') || link.hasAttribute('download') || (link.target && link.target !== '_self')) return;
    const url = new URL(link.href);
    if (link.hasAttribute('data-revenue-period') && switchRevenue(link, url)) {
      event.preventDefault();
      return;
    }
    if (url.pathname === location.pathname && url.search === location.search && link.getAttribute('href').includes('#')) return;
    let restore;
    if (link.classList.contains('factory-back') || link.hasAttribute('data-order-back')) {
      restore = [...positions.values()].reverse().find(entry => {
        const old = new URL(entry.url);
        return old.pathname === url.pathname && (!url.search || old.search === url.search) && !url.hash;
      });
      if (restore) {
        url.search = new URL(restore.url).search;
        url.hash = new URL(restore.url).hash;
      }
    }
    if (visit(url,{source:link,restore,paginate:!!link.closest('.factory-pagination')})) event.preventDefault();
  });
  // A popstate changes location before its response. Do not let the old form
  // (including its own delegated save handler) submit against the new URL.
  document.addEventListener('submit', event => {
    if ((request?.pop || committing || request?.post) && main().contains(event.target)) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  },true);
  window.addEventListener('submit', event => {
    const form = event.target;
    const button = event.submitter;
    if (!canSubmit || event.defaultPrevented || !main().contains(form) || form.closest('[data-factory-native]')
        || button?.hasAttribute('data-factory-native') || button?.name === 'export') return;
    const target = button?.getAttribute('formtarget') ?? form.getAttribute('target');
    const method = (button?.getAttribute('formmethod') || form.getAttribute('method') || 'get').toLowerCase();
    if ((target && target !== '_self') || !['get','post'].includes(method)) return;
    const action = button?.getAttribute('formaction') ?? form.getAttribute('action');
    const url = new URL(action || location.href, location.href);
    if (nativeOnly(url)) return;
    const data = hasButton && button ? new FormData(form,button) : new FormData(form);
    if (!hasButton && button?.name) data.append(button.name,button.value);
    const post = method === 'post';
    if (!post) url.search = new URLSearchParams(data).toString();
    if (visit(url,{post,form,source:button,body:post?data:undefined})) event.preventDefault();
  });
  window.addEventListener('popstate', event => {
    if (current === location.href && index === event.state?.factoryIndex) {
      if (request?.pop) cancelRead();
      return;
    }
    if (new URL(current).pathname === location.pathname && new URL(current).search === location.search &&
        new URL(current).hash !== location.hash) {
      current = location.href;
      history.replaceState(state(),'');
      return;
    }
    visit(new URL(location.href),{pop:true,index:event.state?.factoryIndex ?? index});
  });
  document.addEventListener('factory:saving',cancelRead);
  document.addEventListener('input', event => {
    const draft = event.target.form;
    if (event.isTrusted && draft?.matches('.warehouse-count-sheet,[data-receipt-rows],[data-incoming-registration],[data-order-edit]')) {
      draft.dataset.dirty = '1';
    }
    if (request && !request.post && !committing && main().contains(event.target)) {
      request.cancelled = true;
      cancelRead();
    }
  });
})();

