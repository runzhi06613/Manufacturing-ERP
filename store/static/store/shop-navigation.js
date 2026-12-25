// Keep the shop shell alive. Only same-origin, explicitly supported GET views
// participate. Never cache customer HTML, replay a write or prefetch a receipt.
(() => {
  'use strict';
  const boot = document.currentScript;
  const nav = document.querySelector('.workspace-nav');
  const main = () => document.getElementById('main-content');
  if (!boot?.dataset.shopViewer || !nav || !main() || !window.fetch ||
      !window.AbortController || !window.SubmitEvent || !('submitter' in SubmitEvent.prototype)
      || !('inert' in HTMLElement.prototype)) return;

  const path = /^\/shop\/(?:products\/\d+\/|cart\/(?:batch\/)?|orders\/(?:(?:summary|\d+)\/)?|statement\/|assistant\/|settings\/(?:features\/)?|feedback\/(?:(?:new|\d+)\/)?)?$/;
  const receiptPath = /^\/shop\/orders\/\d+\/confirmed\/$/;
  const eligible = url => url.origin === location.origin && (path.test(url.pathname) || receiptPath.test(url.pathname))
    && !['export','format','print','download'].some(key=>url.searchParams.has(key));
  // A POST result cannot be reconstructed safely by the history handler.
  if (!eligible(new URL(location.href)) || boot.dataset.shopMethod!=='GET') return;

  let lifetime = new AbortController();
  window.shopPageSignal = lifetime.signal;
  const mounts = new Map(), loaded = new Map();
  window.shopRegister = (name, mount) => {
    mounts.set(name, {src:document.currentScript.src, mount});
    if (!document.currentScript.hasAttribute('data-shop-lazy')) mount();
  };

  const language = document.documentElement.lang;
  const msg = (cn, en, tw) => language.startsWith('en') ? en : language.toLowerCase()==='zh-hant' ? tw : cn;
  const notice = document.createElement('div');
  notice.className = 'shop-navigation-notice';
  notice.setAttribute('role','status');
  document.body.append(notice);
  let dismiss;
  function tell(text) {
    clearTimeout(dismiss);
    notice.textContent = text;
    if (text) dismiss = setTimeout(() => { notice.textContent = ''; }, 4500);
  }
  const loadError = msg('加载失败，已保留当前页面，请重试。','Could not load this view. Please try again.','載入失敗，已保留目前頁面，請重試。');
  const allowed = new Set(['cart-drawer','shop-variants','shop','shop-order-updates','dashboard-help',
                            'order-export-print','scanner/dialog']);
  function asset(node, attribute, ext) {
    const url = new URL(node.getAttribute(attribute), location.href);
    const match = /^\/static\/store\/((?:scanner\/)?[a-z-]+)(?:\.[\da-f]{12})?\.(js|css)$/.exec(url.pathname);
    if (url.origin !== location.origin || url.search || url.hash || !match || match[2] !== ext) {
      throw Error('Unexpected shop asset');
    }
    return [match[1],url.href];
  }

  // Load styles without applying them to the current screen. A cancelled visit
  // can finish loading code but cannot mount its controls on another screen.
  function load(node, url) {
    if (loaded.has(url)) return loaded.get(url);
    const promise = new Promise((resolve,reject) => {
      const timer = setTimeout(fail, 15000);
      function fail() {
        clearTimeout(timer);
        node.remove();
        loaded.delete(url);
        reject(Error('Asset unavailable'));
      }
      node.onload = () => { clearTimeout(timer); resolve(node); };
      node.onerror = fail;
      document.head.append(node);
    });
    loaded.set(url,promise);
    return promise;
  }
  const styles = new Map([...document.head.querySelectorAll('link[rel=stylesheet]')]
    .filter(link => link.href.startsWith(location.origin+'/static/store/')).map(link => [link.href,link]));
  async function prepare(doc) {
    const wanted = new Set(), scripts = [], jobs = [];
    for (const link of doc.head.querySelectorAll('link[rel=stylesheet]')) {
      const [,url] = asset(link,'href','css');
      wanted.add(url);
      if (styles.has(url)) continue;
      const el = document.createElement('link');
      el.rel = 'stylesheet';
      el.href = url;
      el.media = 'not all';
      jobs.push(load(el,url).then(node => styles.set(url,node)));
    }
    for (const script of doc.querySelectorAll('script[src]')) {
      const [name,url] = asset(script,'src','js');
      if (name==='shop-navigation' || name==='support-inbox') continue;
      if (!allowed.has(name)) throw Error('Unexpected shop script');
      const module = name==='scanner/dialog';
      if (!module) scripts.push([name,url]);
      if (mounts.get(name)?.src===url || (module && [...document.scripts].some(s=>s.src===url))) continue;
      const el = document.createElement('script');
      if (module) el.type = 'module';
      el.setAttribute('data-shop-lazy','');
      el.src = url;
      jobs.push(load(el,url));
    }
    await Promise.all(jobs);
    for (const [name,url] of scripts) if (mounts.get(name)?.src!==url) throw Error('Missing shop control');
    return () => {
      for (const [url,style] of styles) {
        const media = wanted.has(url) ? 'all' : 'not all';
        if ((style.media || 'all')!==media) style.media = media;
      }
      for (const [name] of scripts) mounts.get(name).mount();
      document.dispatchEvent(new Event('shop:render'));
    };
  }

  let active = null;
  let sequence = 0;
  let entry = 0;
  let shown = location.href;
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
  // The drawer has already fetched an authenticated GET receipt. Assign its own
  // history entry so Back/Forward only revisit read-only GETs, never checkout.
  window.shopPushReceipt = (url, y) => {
    const target = new URL(url, location.href);
    if (!eligible(target) || !receiptPath.test(target.pathname)) return false;
    cancel();
    positions.set(entry,y);
    history.pushState({shopEntry:++sequence},'',target.href);
    writes.push(performance.now());
    entry = sequence;
    shown = location.href;
    return true;
  };
  // Older drawers still manage their own receipt navigation.
  const unmanagedReceipt = () => !!document.querySelector('[data-receipt]') && !receiptPath.test(new URL(shown).pathname);
  history.replaceState({...history.state,shopEntry:entry},'');
  history.scrollRestoration = 'manual';
  const current = job => job===active;
  function cancel() {
    if (!active) return;
    active.controller.abort();
    active.source?.classList.remove('shop-pending');
    active = null;
    main().removeAttribute('aria-busy');
    document.documentElement.classList.remove('shop-loading');
  }
  function restoreScroll(url, pop, preserve, y) {
    const anchor = url.hash && document.getElementById(url.hash.slice(1));
    if (pop) window.scrollTo(0,positions.get(entry) || 0);
    else if (anchor) anchor.scrollIntoView();
    else window.scrollTo(0,preserve ? y : 0);
  }
  function syncHeader(doc) {
    const nextNav = doc.querySelector('.workspace-nav');
    const links = [...nav.querySelectorAll('a')];
    const next = [...nextNav.querySelectorAll('a')];
    if (links.length===next.length && links.every((a,i)=>a.getAttribute('href')===next[i].getAttribute('href'))) {
      links.forEach((a,i)=>{
        if (next[i].hasAttribute('aria-current')) a.setAttribute('aria-current','page');
        else a.removeAttribute('aria-current');
      });
    } else nav.replaceChildren(...nextNav.childNodes);
    const actions = document.querySelector('.header-actions');
    actions.replaceChildren(...doc.querySelector('.header-actions').childNodes);
    const focus = nav.querySelector('[aria-current]');
    if (focus) {
      const box = nav.getBoundingClientRect(), activeBox = focus.getBoundingClientRect();
      nav.scrollLeft += Math.max(0,activeBox.right-box.right) + Math.min(0,activeBox.left-box.left);
    }
  }

  // Defer switching away while the cart has outstanding writes. Never discard
  // checkout or apply a response that predates the last cart mutation.
  async function visit(url, source, pop = false) {
    if (!pop && active?.url===url.href) return;
    cancel();
    tell('');
    const controller = new AbortController();
    const job = {controller,source,url:url.href};
    active = job;
    source?.classList.add('shop-pending');
    document.documentElement.classList.add('shop-loading');
    const old = main();
    old.setAttribute('aria-busy','true');
    const deadline = setTimeout(()=>controller.abort(),20000);
    let committed = false;
    try {
      if (window.shopCartBusy?.()) {
        if (document.querySelector('dialog[open], [data-review-content]:not([hidden])')) {
          if (pop) history.pushState({shopEntry:entry},'',shown);
          tell(msg('请先返回购物车编辑。','Return to your cart first.','請先返回購物車編輯。'));
          return;
        }
        while (window.shopCartBusy?.() && !controller.signal.aborted) {
          await new Promise(resolve => setTimeout(resolve,50));
        }
      }
      if (!current(job)) return;
      const res = await fetch(url, {signal:controller.signal,cache:'no-store',mode:'same-origin',
        headers:{Accept:'text/html'}});
      if (!current(job)) return;
      if (res.redirected || [401,403,404].includes(res.status)) {
        location.replace(url.href);
        return;
      }
      if (!res.ok || !res.headers.get('Content-Type')?.includes('text/html')) throw Error('Failed shop GET');
      const doc = new DOMParser().parseFromString(await res.text(),'text/html');
      if (!current(job)) return;
      const incoming = doc.querySelector('script[data-shop-viewer]');
      const content = doc.querySelector('main#main-content');
      if (!incoming || incoming.dataset.shopViewer!==boot.dataset.shopViewer ||
          incoming.getAttribute('src')!==boot.getAttribute('src') || doc.documentElement.lang!==language ||
          !content || !doc.querySelector('.workspace-nav') || !doc.querySelector('.header-actions')) {
        // A different authenticated customer, release or language requires its own document.
        location.replace(url.href);
        return;
      }
      const mount = await prepare(doc);
      if (!pop && location.href !== url.href) await historyBudget();
      if (!current(job)) return;
      if (controller.signal.aborted || window.shopCartBusy?.() || unmanagedReceipt()) throw Error('Visit invalidated');

      const y = window.scrollY;
      positions.set(entry,y);
      if (positions.size>150) positions.delete(positions.keys().next().value);
      const keep = old.querySelector('.shop-purchase-filters') && content.querySelector('.shop-purchase-filters');
      if (pop) entry = history.state.shopEntry;
      else if (location.href!==url.href) {
        history.pushState({shopEntry:++sequence},'',url.href);
        writes.push(performance.now());
        entry = sequence;
      }
      shown = location.href;
      committed = true;
      lifetime.abort();
      lifetime = new AbortController();
      window.shopPageSignal = lifetime.signal;
      document.getElementById('quick-cart')?.remove();
      const drawer = doc.getElementById('quick-cart');
      syncHeader(doc);
      document.title = doc.title;
      old.replaceWith(content);
      if (drawer) content.after(drawer);
      mount();
      if (url.hash || !nav.contains(document.activeElement)) {
        const focus = (url.hash && document.getElementById(url.hash.slice(1))) ||
          (keep && content.querySelector('.shop-purchase-filter-head [aria-current]')) || content;
        if (!focus.hasAttribute('tabindex') && !focus.matches('a,button,input')) focus.tabIndex=-1;
        focus.focus({preventScroll:true});
      }
      restoreScroll(url,pop,keep,y);
    } catch {
      if (!current(job)) return;
      if (committed) location.replace(url.href);
      else {
        if (pop) history.replaceState({shopEntry:entry},'',shown);
        tell(loadError);
      }
    } finally {
      clearTimeout(deadline);
      if (current(job)) cancel();
    }
  }

  document.addEventListener('click',event=>{
    if (event.defaultPrevented || event.button!==0 || event.metaKey || event.altKey || event.shiftKey || event.ctrlKey) return;
    const link = event.target.closest('a[href]');
    if (!(link instanceof HTMLAnchorElement) || link.hasAttribute('download') || (link.target && link.target!=='_self') || unmanagedReceipt()) return;
    const url = new URL(link.href);
    if (!eligible(url)) { cancel(); return; }
    if (url.hash && url.pathname===location.pathname && url.search===location.search) return;
    event.preventDefault();
    visit(url,link);
  });
  document.addEventListener('submit',event=>{
    const form = event.target, button = event.submitter;
    if (event.defaultPrevented || unmanagedReceipt()) return;
    if (form.method!=='get' || !form.matches('.shop-purchase-date-form,.shop-search,.account-statement-filters,.assistant-history-filter')
        || form.target || button?.name==='export' || button?.hasAttribute('formaction')) {
      cancel();
      return;
    }
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form));
    if (button?.name) url.searchParams.append(button.name,button.value);
    if (!eligible(url)) return;
    event.preventDefault();
    visit(url,button||form);
  });
  window.addEventListener('popstate',event=>{
    if (event.state?.receipt || unmanagedReceipt()) return;
    const url = new URL(location.href);
    if (event.state?.shopEntry===entry && url.pathname+url.search===new URL(shown).pathname+new URL(shown).search) {
      cancel();
      return;
    }
    if (eligible(url) && Number.isInteger(event.state?.shopEntry)) visit(url,null,true);
    else if (!url.hash) location.replace(url.href);
  });
  window.addEventListener('pagehide',cancel);
})();
