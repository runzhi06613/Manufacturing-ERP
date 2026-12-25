(window.shopRegister || ((_, mount) => mount()))('cart-drawer', () => {
  'use strict';
  const root = document.getElementById('quick-cart');
  const signal = window.shopPageSignal;
  if (!root || signal?.aborted) return;
  // Per-tab checkout intent only. Products, quantities and prices always come
  // from the authenticated server.
  const customer = root.dataset.customer, draftKey = 'erp-cart-review-v1';
  function readDraft() {
    try {
      const draft = JSON.parse(sessionStorage.getItem(draftKey));
      if (draft?.customer===customer && Array.isArray(draft.ids) && typeof draft.revision==='string') return draft;
      sessionStorage.removeItem(draftKey);
    } catch {}
    return null;
  }
  function writeDraft(revision,ids) {
    try {
      if (!revision) sessionStorage.removeItem(draftKey);
      else sessionStorage.setItem(draftKey,JSON.stringify({customer,revision,ids}));
    } catch {}
  }
  const fallback = document.getElementById('cart-fallback');
  let staleForm = false;
  function fallbackDraft() {
    return {revision:fallback.dataset.revision,
      ids:Array.from(fallback.querySelectorAll('[name=selected]:checked:enabled'), field=>field.value)};
  }
  if (fallback) {
    const draft = readDraft();
    const saveForm = () => {
      const d = fallbackDraft();
      writeDraft(d.revision,d.ids);
    };
    if (fallback.hasAttribute('data-review-return')) saveForm();
    else if (draft) {
      const same = draft.revision===fallback.dataset.revision;
      staleForm = !same;
      for (const field of fallback.querySelectorAll('[name=selected]')) {
        field.checked = same && !field.disabled && draft.ids.includes(field.value);
      }
    }
    fallback.addEventListener('input',saveForm,{signal});
  }
  if (!window.fetch || !window.HTMLDialogElement || !window.crypto?.randomUUID) return;
  const dialog = root.querySelector('dialog');
  const pane = dialog.querySelector('.cart-pane');
  const $ = s => pane.querySelector(s);
  const inline = document.getElementById('cart-inline');
  const opener = root.querySelector('.cart-fab');
  const dockTotal = root.querySelector('[data-dock-total]');
  const csrf = root.querySelector('[name=csrfmiddlewaretoken]').value;
  const editor = $('[data-editor]'), lines = $('[data-lines]'), review = $('[data-review-content]');
  const next = $('[data-review-order]'), heading = $('h2');
  const title = heading.textContent;
  const lang = document.documentElement.lang;
  const t = (zh,en,hant=zh) => lang.startsWith('en') ? en : lang.toLowerCase()==='zh-hant' ? hant : zh;
  const network = t('未能确认操作，请检查网络并核对购物车。','Could not confirm the change. Check your connection and cart.','無法確認操作，請檢查網路和購物車。');
  const cart = new Map(), pending = new Map(), selected = new Set();
  let inflight, timer, ready = false, busy = false, reading, refreshNeeded = false;
  let revision = null, restore = true, watchVersion = '', cardVersion = '';
  let boundsFailed = false;
  const loading = () => !!inflight || !!pending.size;
  const cartBusy = () => loading() || busy || dialog.open || !review.hidden;
  window.shopCartBusy = cartBusy;
  let channel;
  try { channel = new BroadcastChannel('erp-cart-' + root.dataset.customer); } catch {}
  const inform = (message='',failed=false) => {
    const notice = $('[data-flash]');
    notice.classList.toggle('failed', failed);
    notice.textContent = message;
  };
  const get = (url,opts={}) => fetch(url,{mode:'same-origin',cache:'no-store',...opts,signal:opts.signal ?? AbortSignal.timeout(18000)});
  // Persist only a per-tab lookup key, never a signed quote or a deferred POST.
  const pendingKey = 'erp-checkout-pending-v1:' + customer;
  let pendingCheckout, recoveryNotice, recoveryTimer, checks = 0;
  try {
    const entry = JSON.parse(sessionStorage.getItem(pendingKey));
    if (entry && /^[a-f0-9-]{36}$/i.test(entry.key) && Date.now()-entry.at < 86400000) pendingCheckout = entry.key;
    else sessionStorage.removeItem(pendingKey);
  } catch {}
  function rememberCheckout(key) {
    clearTimeout(recoveryTimer);
    recoveryNotice?.remove();
    recoveryNotice = null;
    checks = 0;
    pendingCheckout = key;
    try {
      if (key) sessionStorage.setItem(pendingKey, JSON.stringify({key,at:Date.now()}));
      else sessionStorage.removeItem(pendingKey);
    } catch {}
  }
  function showCheckoutStatus(found) {
    clearTimeout(recoveryTimer);
    if (!recoveryNotice) {
      recoveryNotice = document.createElement('div');
      recoveryNotice.dataset.recoveredOrder = '';
      recoveryNotice.setAttribute('role','status');
      document.getElementById('main-content').prepend(recoveryNotice);
    }
    const message = document.createElement('span');
    message.textContent = found
      ? t('上次订单已提交，无需重复下单。','Your last order went through. No need to submit it again.','上次訂單已提交，無需重複下單。')
      : t('暂未查到上次提交的订单，请先核对。','No matching order found yet. Check before retrying.','暫未查到上次提交的訂單，請先核對。');
    if (found) {
      const link = document.createElement('a');
      link.href = found.url;
      link.textContent = found.order;
      message.append(' ',link);
      pendingCheckout = null;
    } else if (checks < 3) {
      recoveryTimer = setTimeout(refresh,[1800,4000,9000][checks++]);
    }
    const dismiss = document.createElement('button');
    dismiss.type='button';
    dismiss.className='text-button';
    dismiss.textContent=t('知道了','Got it','知道了');
    dismiss.onclick=()=>rememberCheckout(null);
    recoveryNotice.replaceChildren(message,dismiss);
  }
  // A proxy can time out without the browser ever going offline. Check only
  // the original confirmation key, never replay a POST or replace a live quote.
  const checkDelays = [2000,4000,8000,16000,16000];
  function scheduleReviewCheck() {
    clearTimeout(recoveryTimer);
    if (checks < checkDelays.length && !signal?.aborted && !review.hidden && pendingCheckout) {
      recoveryTimer = setTimeout(checkOpenReview,checkDelays[checks++]);
    }
  }
  function sessionChanged(submitted=false) {
    if (!review.hidden) edit();
    rememberCheckout(null);
    acceptCaps({accountChanged:true},[]);
    copySnapshot({accountChanged:true,lines:[]});
    if (submitted) inform(t('订单已提交，请用原账号查看历史订单。','Order submitted. Sign in with the original account to see the order.','訂單已提交，請用原帳號查看歷史訂單。'));
    render();
  }
  async function checkOpenReview() {
    const key = pendingCheckout;
    const form = review.querySelector('[data-checkout-token]');
    if (!key || form?.dataset.checkoutToken!==key || review.hidden || busy || reading ||
        signal?.aborted || document.hidden || !navigator.onLine) return;
    clearTimeout(recoveryTimer);
    const controller = new AbortController();
    reading = {controller,ids:new Set()};
    const timeout = setTimeout(()=>controller.abort(),6000);
    const current = () => reading?.controller===controller && !signal?.aborted &&
      !busy && !review.hidden && review.contains(form) && pendingCheckout===key;
    try {
      const res = await get(root.dataset.url,{signal:controller.signal,
        headers:{'X-Cart-Customer':customer,'X-Checkout-Token':key}});
      if (!current()) return;
      if (res.redirected || [401,403].includes(res.status)) return sessionChanged();
      const state = await res.json();
      if (!current()) return;
      if (state.accountChanged) return sessionChanged();
      if (res.ok && state.checkout?.order && state.checkout.url) {
        clearSubmitted();
        showConfirmation(state.checkout);
      }
    } catch {
      // No authoritative answer yet. Keep the same key and manual retry.
    } finally {
      clearTimeout(timeout);
      if (current()) scheduleReviewCheck();
      if (reading?.controller===controller) reading=null;
    }
  }
  function saveDraft() {
    if (!revision) return;
    if (!cart.size) writeDraft(null);
    else writeDraft(revision, [...selected].filter(id=>cart.has(id)));
  }
  function matchesChange(rows, op) {
    // A response can also contain a concurrent change from another tab.
    if (!op || !revision) return false;
    const expected = new Map([...cart].map(([id,row])=>[id,row.quantity]));
    const next = (expected.get(op.id) || 0) + op.delta;
    if (next) expected.set(op.id,next); else expected.delete(op.id);
    return expected.size===rows.length && rows.every(row=>expected.get(row.id)===row.quantity);
  }
  const clock = $('[data-cart-clock]');
  const reviewLabel = next.textContent;
  let clockTimer;
  function resetClock(deadline,serverNow) {
    clearInterval(clockTimer);
    const end = Date.parse(deadline), offset = Date.parse(serverNow)-Date.now();
    clock.hidden = !Number.isFinite(end+offset);
    next.textContent = reviewLabel;
    if (clock.hidden) return;
    function tick() {
      const seconds = Math.max(0, Math.ceil((end-Date.now()-offset)/1000));
      if (seconds===0) {
        clearInterval(clockTimer);
        clock.textContent = t('已到期，商品已保留，请重新核对。','Expired. Items kept. Review again.','已到期，商品已保留，請重新核對。');
        next.textContent = t('重新核对订单','Review again','重新核對訂單');
        return;
      }
      const parts = [Math.floor(seconds/3600),Math.floor(seconds/60)%60,seconds%60];
      clock.textContent = t('下单剩余 ','Time left ','下單剩餘 ')+parts.map(n=>String(n).padStart(2,'0')).join(':');
    }
    clockTimer = setInterval(tick,1000);
    tick();
  }
  signal?.addEventListener('abort',()=>clearInterval(clockTimer),{once:true});
  function copySnapshot({lines:rows, revision:version, accountChanged, deadline, serverNow, watch, prices}, op=null) {
    watchVersion = watch || '';
    if (prices && pageForms.length) {
      cardVersion = '';
      document.dispatchEvent(new CustomEvent('cart:prices',{detail:prices}));
    }
    resetClock(deadline,serverNow);
    const firstInline = inline && !inline.contains(pane);
    const draft = restore ? (firstInline ? fallbackDraft() : readDraft()) : null;
    const localChange = matchesChange(rows,op);
    const changed = staleForm || version && !localChange && (
      draft ? draft.revision!==version : revision && revision!==version
    );
    staleForm = false;
    if (accountChanged || changed || draft) {
      selected.clear();
      if (draft && !changed && !accountChanged) {
        for (const id of draft.ids) selected.add(id);
      }
      if (changed && rows.length) {
        inform(t('购物车已变更，请重新勾选。','Your cart changed. Select items again.','購物車已變更，請重新勾選。'),true);
      }
    } else {
      const first = rows.find(r => selected.has(r.id) && !r.reason) || rows.find(r=>!r.reason);
      for (const row of rows) {
        if (!cart.has(row.id) && !row.reason && row.currency===first?.currency) selected.add(row.id);
      }
    }
    cart.clear();
    for (const row of rows) {
      cart.set(row.id,row);
      if (row.reason) selected.delete(row.id);
    }
    for (const id of selected) if (!cart.has(id) && !pending.has(id)) selected.delete(id);
    if (firstInline) {
      inline.append(pane);
      fallback.hidden = true;
    }
    restore = false;
    revision = version;
    ready = !accountChanged;
    if (accountChanged) {
      writeDraft(null);
      inform(t('登录账号已更换，请刷新页面。','Your account changed. Refresh this page.','登入帳號已更換，請重新整理頁面。'),true);
    } else if (draft || changed || localChange) saveDraft();
  }
  function projection() {
    const result = new Map(cart);
    for (const op of [inflight,...pending.values()]) {
      if (!op) continue;
      const old = result.get(op.id) || op.temp;
      const quantity = (result.get(op.id)?.quantity || 0) + op.delta;
      if (quantity<=0) result.delete(op.id);
      else result.set(op.id,{...old,quantity,id:op.id});
    }
    return [...result.values()];
  }
  function unitCents(value) {
    const [whole,part=''] = (value || '0').split('.');
    return BigInt(whole)*100n + BigInt(part.padEnd(2,'0').slice(0,2));
  }
  function cents(row) {
    return unitCents(row.unit)*BigInt(row.quantity);
  }
  function money(n,currency) {
    if (currency!=='USD') return '—';
    return 'US$'+(n/100n).toLocaleString(lang)+'.'+String(n%100n).padStart(2,'0');
  }
  function element(tag,text,cls) {
    const node = document.createElement(tag);
    if (text!=null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  // Bind each control to an actual SKU, independent of the variant currently
  // selected for the next addition. No cart contents are embedded in the HTML.
  const pageVariants = new Map();
  const pageForms = [];
  for (const form of document.querySelectorAll('[data-quick-cart],[data-variant-cart]')) {
    const field = form.elements.quantity.closest('label');
    const product = form.elements.product;
    form.dataset.syncBounds='';
    const card = form.closest('article,[data-variant-detail]');
    const rows = element('div',null,'cart-page-rows');
    rows.hidden = true;
    field.before(rows);
    const label = field.querySelector('span');
    const group = {form,rows,label,original:label.textContent,name:card.querySelector('h1,h2').textContent.trim()};
    pageForms.push(group);
    const source = form.matches('[data-variant-cart]') && document.getElementById('shop-variant-data');
    const variants = source ? JSON.parse(source.textContent).variants :
      product.options ? Array.from(product.options).filter(o=>o.value).map(o=>({id:o.value,...o.dataset})) :
      [{id:product.value,...card.dataset}];
    for (const v of variants) {
      pageVariants.set(v.id,{
        group,label:v.cartLabel || '',multiple:variants.length>1,
        byCase:v.soldByCase || v.case==='1',limit:Number(v.limitQuantity || v.maxOrderQuantity || 0),
        available:v.available===true || v.available==='true',
      });
    }
  }
  // A bound is the allowed total for a visible SKU, not a second stock balance.
  // Fetch selected variants with the cart. On a detail page, include the
  // other visible options if they fit the live_cart.MAX_BOUND_IDS budget.
  const steppers = new Map();
  const mobileGrid = document.querySelector('[data-quick-cart]') && matchMedia('screen and (max-width:700px)');
  const caps = new Map();
  function acceptCaps(state, requested) {
    if (state.accountChanged) {
      caps.clear();
      for (const id of pageVariants.keys()) caps.set(id,{total:0,at:0});
      return;
    }
    const at = Date.now();
    if (state.bounds) {
      for (const id of requested) {
        const total = state.bounds[id];
        caps.set(id,{total:Number.isSafeInteger(total) ? total : 0,at});
      }
    }
    for (const row of state.lines) {
      if (Number.isSafeInteger(row.maxQuantity)) caps.set(row.id,{total:row.maxQuantity,at});
      else if (!row.name) caps.set(row.id,{total:0,at});
    }
  }
  function ceiling(id) {
    return caps.get(id)?.total ?? pageVariants.get(id)?.limit ?? 0;
  }
  function full(item) {
    const max = item.maxQuantity ?? caps.get(item.id)?.total;
    return !item.editable || !!item.reason || (max!=null ? item.quantity>=max :
      (ceiling(item.id)>0 && item.quantity>=ceiling(item.id)));
  }
  function newStepper(id,variant) {
    const {group,label,multiple} = variant;
    const row = element('div',null,'cart-page-line');
    row.dataset.product = id;
    const name = multiple ? group.name+' · '+label : group.name;
    row.setAttribute('role','group');
    row.setAttribute('aria-label',name);
    if (multiple) row.append(element('span',label,'cart-page-variant'));
    const bar = element('div',null,'cart-page-bar');
    const controls = element('div',null,'cart-page-controls');
    const output = element('output');
    output.setAttribute('aria-label',t('已加购数量','Quantity in cart','已加購數量')+' '+name);
    function changeButton(delta) {
      const b = element('button',delta>0?'+':'−');
      b.type = 'button';
      b.setAttribute(delta>0?'data-cart-plus':'data-cart-minus','');
      b.setAttribute('aria-label',(delta>0?t('增加','Increase'):t('减少','Decrease','減少'))+' '+name);
      b.onclick = () => {
        const item = steppers.get(id)?.item;
        if (busy || !review.hidden) return;
        if (!item) {
          // A mobile card also has a stable "+1" target at zero. It must
          // never submit a different SKU or the separate bulk input value.
          if (delta > 0 && mobileGrid?.matches && group.form.elements.product.value===id &&
              ready && caps.get(id)?.total > 0) addToCart(group.form,1,b);
          return;
        }
        hideToast();
        if (delta<0 && item.quantity===1) flights.get(id)?.cancel();
        queue(id,delta,item);
      };
      return b;
    }
    const minus = changeButton(-1), plus = changeButton(1);
    const warning = element('p',null,'cart-page-warning');
    controls.append(minus,output,plus);
    const caption = element('span');
    bar.append(caption,controls);
    row.append(bar,warning);
    group.rows.append(row);
    return {row,caption,minus,output,plus,warning};
  }
  function syncForm(group) {
    group.rows.hidden = !group.rows.childElementCount;
    const id = group.form.elements.product.value;
    const item = steppers.get(id)?.item;
    const added = !!item;
    const bound = caps.get(id);
    const {form} = group;
    const failed = !bound && boundsFailed;
    const writing = loading() || !ready;
    const changed = form.hasAttribute('data-cart-writing')!==writing ||
      form.classList.contains('cart-has-selection')!==added ||
      form.hasAttribute('data-bound-error')!==failed;
    form.toggleAttribute('data-bound-error',failed);
    form.toggleAttribute('data-cart-writing',writing);
    form.classList.toggle('cart-has-selection',added);
    // The projection includes unacknowledged clicks. Subtract them exactly once.
    const remaining = bound ? Math.max(0,bound.total-(item?.quantity || 0)) : '';
    if (changed || form.dataset.boundId!==id || form.dataset.addMax!==String(remaining)) {
      form.dataset.boundId = id;
      form.dataset.addMax = remaining;
      form.dispatchEvent(new Event('cart:bounds'));
    }
    const caption = added ? t('追加数量','Add more','追加數量') : group.original;
    if (group.label.textContent!==caption) group.label.textContent=caption;
  }
  function syncPage(items) {
    if (!pageForms.length) return;
    // Mobile shows exactly one counter, bound to the selected model even at
    // zero. Never insert placeholder items into the cart or change the quote.
    const rows = new Map(items.map(item=>[item.id,item]));
    if (mobileGrid?.matches) {
      for (const {form} of pageForms) {
        const id = form.elements.product.value;
        if (!rows.has(id)) rows.set(id,null);
      }
    }
    for (const [id,stepper] of steppers) {
      if (rows.has(id)) continue;
      stepper.row.remove();
      steppers.delete(id);
    }
    for (const [id,item] of rows) {
      const variant = pageVariants.get(id);
      if (!variant) continue;
      const {quantity=0,reason} = item || {};
      if (!steppers.has(id)) steppers.set(id,newStepper(id,variant));
      const stepper = steppers.get(id);
      stepper.item = item;
      const hidden = !!mobileGrid?.matches && variant.group.form.elements.product.value!==id;
      if (stepper.row.hidden!==hidden) stepper.row.hidden = hidden;
      stepper.row.toggleAttribute('data-cart-stepper',!!item);
      const caption = item ? t('已加购','In cart','已加購') : t('购物车','In cart','購物車');
      if (stepper.caption.textContent!==caption) stepper.caption.textContent = caption;
      const unit = (item?.case ?? variant.byCase) ? t(' 箱',' cs') : '';
      const value = item || ready ? quantity+unit : '—';
      if (stepper.output.textContent!==value) stepper.output.textContent=value;
      stepper.minus.disabled = busy || !item;
      stepper.plus.disabled = busy || (item ? full(item) : !ready || !caps.get(id)?.total);
      stepper.warning.hidden = !reason;
      stepper.warning.textContent = reason || '';
    }
    pageForms.forEach(syncForm);
  }
  if (mobileGrid) {
    mobileGrid.addEventListener('change',()=>syncPage(projection()),{signal});
    if (mobileGrid.matches) syncPage([]);
  }
  document.addEventListener('cart:retry',refresh,{signal});
  // A quantity shortcut reads only the chosen SKU, on demand. Never replace a
  // later edit, another model's input, or an outstanding cart change.
  document.addEventListener('cart:maximum',async ({target:form})=>{
    if (!ready || loading() || busy || form.hasAttribute('data-checking-maximum')) return;
    const id = form.elements.product.value;
    const field = form.elements.quantity;
    const controller = new AbortController();
    const cancel = () => controller.abort();
    const changed = () => {
      if (form.elements.product.value!==id || !ready || loading()) cancel();
    };
    const url = new URL(root.dataset.url,location.href);
    url.searchParams.set('maximum',id);
    form.setAttribute('data-checking-maximum','');
    form.dispatchEvent(new Event('cart:bounds'));
    form.addEventListener('input',cancel);
    form.addEventListener('cart:bounds',changed);
    signal?.addEventListener('abort',cancel);
    window.addEventListener('pagehide',cancel);
    let expired = false;
    const timer = setTimeout(()=>{expired=true; cancel();},7000);
    try {
      const res = await get(url,{signal:controller.signal,headers:{'X-Cart-Customer':customer}});
      if (res.redirected || [401,403,409].includes(res.status)) return sessionChanged();
      if (res.status===404) {
        showToast(t('商品已不可购买。','This item is no longer available.','商品已不可購買。'));
        refresh();
        return;
      }
      if (!res.ok) throw Error();
      const state = await res.json();
      if (controller.signal.aborted || !form.isConnected || form.elements.product.value!==id) return;
      if (!Number.isSafeInteger(state.quantity) || state.quantity<0 ||
          !Number.isSafeInteger(state.limit) || state.limit<state.quantity) throw Error();
      if (revision!==state.revision) {
        showToast(t('购物车已变更，请重新核对。','Cart changed. Check again.','購物車已變更，請重新核對。'));
        refresh();
        return;
      }
      caps.set(id,{total:state.limit,at:Date.now()});
      syncForm(pageVariants.get(id).group);
      field.value = state.quantity ? String(state.quantity) : '';
      field.dispatchEvent(new Event('input',{bubbles:true}));
      if (!state.quantity) showToast(t('当前无法再加购。','No more can be added.','目前無法再加購。'));
    } catch {
      if (!controller.signal.aborted || expired) showToast(network);
    } finally {
      clearTimeout(timer);
      form.removeEventListener('input',cancel);
      form.removeEventListener('cart:bounds',changed);
      signal?.removeEventListener('abort',cancel);
      window.removeEventListener('pagehide',cancel);
      form.removeAttribute('data-checking-maximum');
      if (form.isConnected) form.dispatchEvent(new Event('cart:bounds'));
    }
  },{signal});
  function refreshIfNeeded(form) {
    const id = form?.elements.product?.value;
    // A selection change and the following focus often need the same read.
    // Explicit refreshes (writes, broadcast, retry) must always get new data.
    if (id && !reading?.ids.has(id) && Date.now()-(caps.get(id)?.at || 0)>30000) refresh();
  }
  document.addEventListener('change',event=>{
    if (!event.target.matches('select[name=product], [data-variant-option] input')) return;
    syncPage(projection());
    refreshIfNeeded(event.target.closest('article,[data-variant-detail]')?.querySelector('[data-quick-cart],[data-variant-cart]'));
  },{signal});
  document.addEventListener('focusin',event=>{
    if (event.target.matches('[name=quantity],[data-quantity-max]')) refreshIfNeeded(event.target.form);
  },{signal});
  function render() {
    const items = projection();
    opener.querySelector('[data-count]').textContent = items.reduce((n,r)=>n+r.quantity,0);
    syncPage(items);
    if (inline || dialog.open) renderLines(items);
    const chosen = items.filter(row=>selected.has(row.id) && !row.reason);
    const staleCurrency = chosen.some(row=>row.currency!=='USD');
    $('[data-warning]').textContent = staleCurrency ? t('币种已更新，请刷新页面后重试。','Currency updated. Refresh the page and try again.','幣別已更新，請重新整理頁面後重試。') : '';
    $('[data-total]').textContent = !chosen.length || staleCurrency || chosen.some(r=>!r.unit) ? '—' :
      (chosen.some(r=>r.estimate)?t('预计 ','Est. ','預計 '):'')+money(chosen.reduce((n,r)=>n+cents(r),0n),chosen[0].currency);
    if (dockTotal) dockTotal.textContent = $('[data-total]').textContent;
    next.disabled = !ready || loading() || busy || staleCurrency || !chosen.length;
  }
  // Keep the actual +/- nodes under the user's finger across optimistic
  // changes and server replies. Removal must use the latest projected count.
  const lineViews = new Map();
  function createLine(id) {
    const line = element('div',null,'cart-line');
    const check = element('input');
    check.type = 'checkbox';
    check.dataset.focusId = id+'check';
    check.onchange = () => {
      if (check.checked) selected.add(id); else selected.delete(id);
      saveDraft();
      render();
    };
    const body = element('div');
    const image = element('img');
    image.alt = ''; image.loading = 'lazy';
    const name = element('b'), variant = element('p'), price = element('strong');
    const unit = element('p');
    unit.dataset.cartUnit = '';
    price.dataset.cartSubtotal = '';
    const reason = element('p',null,'failed');
    const tools = element('div',null,'cart-tools'), step = element('div',null,'cart-step');
    const output = element('output');
    function control(text, delta) {
      const button = element('button',text);
      button.type = 'button';
      button.dataset.focusId = id+text;
      button.onclick = () => {
        const item = lineViews.get(id)?.item;
        if (item) queue(id,delta ?? -item.quantity,item);
      };
      return button;
    }
    const minus = control('−',-1), plus = control('+',1);
    const remove = control(t('移除','Remove'));
    remove.className='text-button';
    step.append(minus,output,plus);
    tools.append(step,remove);
    body.append(image,name,variant,unit,price,reason,tools);
    line.append(check,body);
    return {line,check,image,name,variant,unit,price,reason,minus,plus,output,remove};
  }
  const empty = element('p',null,'muted');
  function renderLines(items) {
    const ids = new Set(items.map(item=>item.id));
    for (const [id,view] of lineViews) {
      if (ids.has(id)) continue;
      view.line.remove();
      lineViews.delete(id);
    }
    if (!items.length) {
      empty.textContent = ready?t('购物车是空的。','Your cart is empty.','購物車是空的。'):t('同步中…','Syncing…');
      if (!empty.parentNode) lines.append(empty);
      return;
    }
    empty.remove();
    let cursor = lines.firstElementChild;
    for (const item of items) {
      const {id,name,quantity,reason} = item;
      if (!lineViews.has(id)) lineViews.set(id,createLine(id));
      const view = lineViews.get(id);
      const old = view.item;
      view.item = item;
      view.check.checked = selected.has(id) && !reason;
      view.check.disabled = !!reason || busy;
      if (!old || old.name !== name) {
        view.name.textContent = name || t('商品不可购买','Unavailable','商品不可購買');
        view.check.setAttribute('aria-label', name || t('选择商品','Select item','選擇商品'));
        view.minus.setAttribute('aria-label', t('减少','Decrease','減少')+' '+(name||''));
        view.plus.setAttribute('aria-label', t('增加','Increase')+' '+(name||''));
        view.remove.setAttribute('aria-label', t('移除','Remove')+' '+(name||''));
      }
      if (!old || old.image !== item.image) {
        view.image.hidden = !item.image;
        if (item.image) view.image.src = item.image;
        else view.image.removeAttribute('src');
      }
      const update = (node,text) => {
        node.hidden = !text;
        if (node.textContent !== (text || '')) node.textContent = text || '';
      };
      update(view.variant,item.variant);
      update(view.reason,reason);
      update(view.unit,item.price && t('单价 ','Unit price ','單價 ')+money(unitCents(item.price),item.currency)+
        (item.estimate?t(' / 磅',' / lb'):''));
      update(view.price,item.unit && (item.estimate?t('预计小计 ','Est. subtotal ','預計小計 '):t('小计 ','Subtotal ','小計 '))+
        money(cents(item),item.currency));
      update(view.output,quantity+(item.case?t(' 箱',' cs'):''));
      view.minus.disabled = busy || quantity<=1 || !item.editable;
      view.plus.disabled = busy || full(item);
      view.remove.disabled = busy;
      if (view.line !== cursor) lines.insertBefore(view.line,cursor);
      cursor = view.line.nextElementSibling;
    }
  }
  function cancelRead() {
    reading?.controller.abort();
    reading = null;
  }
  // Compare the actual displayed quote, which may already be newer than the
  // editor (a server-side 409 returns a freshly signed review). Never replace
  // an in-flight or uncertain submission, or post anything on a timer.
  function quoteChanged(rows) {
    const current = new Map(rows.map(row=>[row.id,row]));
    return [...review.querySelectorAll('[data-review-product]')].some(({dataset:q})=>{
      const row = current.get(q.reviewProduct);
      return !row || row.reason || q.quantity!==String(row.quantity) || q.currency!==row.currency ||
        q.price!==row.price || q.weight!==row.weight || q.tax!==row.tax || q.taxable!==String(row.taxable);
    });
  }
  const watching = () => (dialog.open || inline?.isConnected) && !document.hidden && navigator.onLine;
  async function refresh(passive=false) {
    if (signal?.aborted) return;
    passive = passive===true; // also an event handler
    if (passive) {
      if (!watching() || !ready || !cart.size || reading || busy || loading() || pendingCheckout) return;
    } else if (loading() || busy || !review.hidden) {refreshNeeded = true;return;}
    cancelRead();
    refreshNeeded = false;
    const ids = new Set(pageForms.map(({form})=>form.elements.product.value).filter(Boolean));
    if (watching() || pageForms[0]?.form.hasAttribute('data-variant-cart')) {
      for (const id of pageVariants.keys()) {
        if (ids.size >= 100) break;
        ids.add(id);
      }
    }
    const controller = new AbortController();
    reading = {controller,ids};
    let timeout;
    if (boundsFailed) {
      boundsFailed = false;
      pageForms.forEach(syncForm);
    }
    try {
      const url = new URL(root.dataset.url,location.href);
      const requested = [...ids];
      if (requested.length) url.searchParams.set('bounds',requested.join(','));
      const lookup = pendingCheckout;
      if (watching() && !lookup) url.searchParams.set('watch', passive ? watchVersion : '');
      const headers = {'X-Cart-Customer':customer};
      if (lookup) headers['X-Checkout-Token']=lookup;
      const load = () => {
        clearTimeout(timeout);
        timeout = setTimeout(()=>controller.abort(),passive ? 6000 : 18000);
        return get(url,{signal:controller.signal,headers});
      };
      const res = await load().catch(async err=>{
        if (passive || controller.signal.aborted || !requested.length || err.name==='TimeoutError') throw err;
        // Safari can reject the GET as navigation starts, before pagehide.
        // Back off before the single retry so the outgoing page can cancel it.
        await new Promise(resolve=>setTimeout(resolve,220));
        if (controller.signal.aborted || document.hidden || !navigator.onLine) throw err;
        return load();
      });
      if (controller !== reading?.controller || loading() || busy || (passive && !watching())) return;
      if (res.redirected || [401,403].includes(res.status)) return sessionChanged();
      if (passive && res.status===204) return;
      const state = await res.json();
      if (controller !== reading?.controller || loading() || busy || (passive && !watching())) return;
      if (state.accountChanged) return sessionChanged();
      if (!res.ok || !Array.isArray(state.lines) || (requested.length && !state.bounds)) throw Error();
      const stale = !review.hidden && (state.revision!==revision || quoteChanged(state.lines));
      const priceChanged = state.lines.some(row=>{
        const old = cart.get(row.id);
        return old?.price && row.price && (old.price!==row.price || old.unit!==row.unit ||
          old.currency!==row.currency || old.tax!==row.tax || old.taxable!==row.taxable);
      });
      const sameCart = state.revision===revision;
      if (stale) edit();
      acceptCaps(state,requested);
      copySnapshot(state);
      if (stale && sameCart) {
        inform(t('报价已更新，请重新核对。','Quote changed. Review again.','報價已更新，請重新核對。'),true);
      } else if (sameCart && priceChanged && review.hidden) {
        inform(t('价格已更新','Prices updated','價格已更新'));
      }
      if (lookup && lookup===pendingCheckout && 'checkout' in state) showCheckoutStatus(state.checkout);
    } catch {
      if (controller !== reading?.controller || passive) return;
      boundsFailed = true;
      ready = false;
      inform(network,true);
    } finally {
      clearTimeout(timeout);
      if (controller === reading?.controller) reading = null;
    }
    render();
  }
  function queue(id,delta,temp,add=false,flight=null) {
    if (busy || !review.hidden) return;
    if (pendingCheckout) refreshNeeded=true;
    cancelRead();
    // A change invalidates the ongoing GET. Retry it after the write queue drains
    // if a different, newly selected variant was still waiting for its bound.
    if (pageForms.some(({form})=>form.elements.product.value && !caps.has(form.elements.product.value))) refreshNeeded=true;
    const existing = pending.get(id);
    const sum = (existing?.delta || 0)+delta;
    if (sum) pending.set(id,{id,delta:sum,temp,add:add||existing?.add,flight:flight||existing?.flight});
    else pending.delete(id);
    if (add) selected.add(id);
    inform(loading()?t('正在同步…','Syncing…','正在同步…'):'');
    render();
    clearTimeout(timer);
    if (loading()) timer = setTimeout(flush,110);
    else if (!ready || refreshNeeded) refresh();
  }
  async function flush() {
    if (inflight || !pending.size) return;
    const [id,op] = pending.entries().next().value;
    inflight = op;
    pending.delete(id);
    const key = crypto.randomUUID();
    const send = async () => {
      const res = await get(root.dataset.url,{method:'POST',
        headers:{'X-CSRFToken':csrf,'Idempotency-Key':key,'X-Cart-Customer':customer},
        body:new URLSearchParams({product:id,delta:String(op.delta)})});
      if (!res.ok && res.status!==409) throw Error();
      const result = await res.json();
      if (result.accountChanged) return {...result,lines:[]};
      if (!Array.isArray(result.lines) || (!res.ok && !result.error)) throw Error();
      return result;
    };
    try {
      const state = await send().catch(send);
      if (state.error) pending.delete(id);
      acceptCaps(state,[id]);
      copySnapshot(state,state.error ? null : op);
      if (state.error) reportError(op,state.error);
      else {
        channel?.postMessage('changed');
        // Another SKU can still be in the queue when the first response arrives.
        if (pending.size) inform(t('正在同步…','Syncing…','正在同步…'));
        else inform(!op.add && (dialog.open || inline) ? t('购物车已更新','Cart updated','購物車已更新') : '');
        const remaining = (cart.get(id)?.quantity || 0) + (pending.get(id)?.delta || 0);
        if (op.add && op.delta>0 && remaining>0 && !dialog.open) {
          if (op.flight && flights.get(id)===op.flight) op.flight.confirmed=true;
          else showToast();
        }
      }
    } catch {
      pending.delete(id);
      ready = false;
      refreshNeeded = true;
      reportError(op,network);
    } finally {
      inflight = null;
      render();
      if (pending.size) flush();
      else if (refreshNeeded) refresh();
    }
  }
  // Each item can land independently. Only the cart button opens the drawer.
  const flights = new Map();
  const toast = root.querySelector('[data-cart-toast]');
  let toastTimer;
  function hideToast() {
    clearTimeout(toastTimer);
    toast.hidden = true;
    toast.textContent = '';
  }
  function showToast(error='') {
    if (inline || dialog.open || root.hidden || document.hidden) return;
    // Don't let a different item's fast success obscure an unresolved error.
    if (!error && !toast.hidden && toast.classList.contains('failed')) return;
    clearTimeout(toastTimer);
    toast.classList.toggle('failed',!!error);
    toast.hidden = false;
    toast.textContent = error || t('加入购物车成功','Added to cart','加入購物車成功');
    // A second successful add extends the readable portion without flashing.
    toast.getAnimations?.().forEach(a=>{if (a.currentTime>110) a.currentTime=110});
    toastTimer = setTimeout(hideToast,error ? 4000 : 1350);
  }
  function reportError(op,message) {
    inform(message,true);
    op.flight?.cancel();
    showToast(message);
  }
  function clearFeedback() {
    hideToast();
    for (const flight of flights.values()) flight.cancel();
  }
  function flyToCart(button, id) {
    const icon = opener.querySelector('svg');
    if (!icon?.animate || root.hidden || document.hidden ||
        !window.matchMedia?.('(prefers-reduced-motion: no-preference)').matches) return;
    const from = button.getBoundingClientRect(), to = icon.getBoundingClientRect();
    if (!to.width || !from.width || from.bottom <= 0 || from.top >= innerHeight) return;
    const x = from.left + from.width / 2, y = from.top + from.height / 2;
    const dx = to.left + to.width / 2 - x, dy = to.top + to.height / 2 - y;
    const distance = Math.hypot(dx, dy);
    const duration = Math.min(540, 345 + distance * .2);
    const lift = Math.min(Math.max(0, y - 16), 68 + distance * .10, 164);
    // Uniform horizontal velocity, constant gravity, apex kept inside the viewport.
    const launch = 2 * (lift + Math.sqrt(lift * Math.max(0, lift + dy)));
    const frames = Array.from({length: 31}, (_, i) => {
      const u = i / 30;
      const height = dy * u * u - launch * u * (1 - u);
      const scale = .8 + .42 * Math.sin(Math.PI * u) - .45 * u ** 5;
      return {transform: `translate3d(${x + dx*u}px,${y + height}px,0) scale(${scale})`};
    });
    const ball = element('span', null, 'cart-flight');
    ball.setAttribute('aria-hidden', 'true');
    root.append(ball);
    try {
      const animation = ball.animate(frames, {duration, fill:'both'});
      const flight = {confirmed:false, cancel() {
        if (flights.get(id)!==flight) return;
        flights.delete(id);
        clearTimeout(flight.timeout);
        animation.cancel();
        ball.remove();
      }};
      const land = () => {
        if (flights.get(id)!==flight) return;
        flight.cancel();
        if (flight.confirmed) showToast();
        opener.animate([{transform:'scale(1)'},{transform:'scale(1.09)'},{transform:'scale(1)'}],
                       {duration:160,easing:'ease-out'});
      };
      flights.set(id,flight);
      flight.timeout = setTimeout(land,duration+180);
      animation.onfinish = land;
      return flight;
    } catch {
      ball.remove();
    }
  }
  window.addEventListener('pagehide',()=>{
    cancelRead();
    clearTimeout(recoveryTimer);
    clearFeedback();
  },{signal});
  document.addEventListener('submit', event => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches('[data-quick-cart],[data-variant-cart]')) return;
    event.preventDefault();
    const count = Number(form.elements.quantity.value);
    const button = form.querySelector('.shop-add-button');
    addToCart(form,count,button);
  },{signal});
  function addToCart(form,count,button) {
    const id = form.elements.product.value;
    if (!id || !Number.isSafeInteger(count) || count<=0 || button.disabled || flights.has(id) || busy || !review.hidden) return;
    if (caps.has(id) && (steppers.get(id)?.item?.quantity || 0)+count>ceiling(id)) return;
    const parent = form.closest('article,[data-variant-detail]');
    const variant = pageVariants.get(id);
    const temp = {name:parent.querySelector('h1,h2').textContent.trim(),editable:true,
      variant:variant?.label,case:variant?.byCase,currency:"USD",
      image:parent.querySelector('img')?.src};
    // Feedback from a previous tap must not look like confirmation of this one.
    hideToast();
    queue(id,count,temp,true,flyToCart(button,id));
  }
  function edit() {
    if (!review.hidden && pendingCheckout) {
      clearTimeout(recoveryTimer);
      cancelRead();
    }
    heading.textContent = title;
    review.hidden = true;
    review.replaceChildren();
    editor.hidden = false;
    inform();
  }
  opener.onclick = () => {
    clearFeedback();
    if (inline || !dialog.isConnected) return;
    renderLines(projection());
    if (!dialog.open) dialog.showModal();
    heading.focus({preventScroll:true});
    refresh();
  };
  $('[data-close]').onclick = () => dialog.close();
  $('[data-full-cart]').onclick = event => {
    if (loading() || busy) {
      event.preventDefault();
      inform(t('正在同步…','Syncing…','正在同步…'));
    } else {
      saveDraft();
      if (signal && !event.defaultPrevented && !event.button && !event.metaKey &&
          !event.ctrlKey && !event.shiftKey && !event.altKey && dialog.open) dialog.close();
    }
  };
  dialog.addEventListener('cancel',e=>{if(busy)e.preventDefault();},{signal});
  dialog.addEventListener('click',e=>{if(e.target===dialog && !busy)dialog.close();},{signal});
  dialog.addEventListener('close',()=>{edit();if (refreshNeeded) refresh();},{signal});
  function lock(value) {
    busy=value;
    $('[data-close]').disabled = value;
    review.querySelectorAll('button').forEach(btn=>btn.disabled=value);
    render();
  }
  async function checkout(form) {
    if (busy || loading()) return;
    const data = new FormData();
    const headers = {'X-CSRFToken':csrf};
    if (form) {
      data.append('quote',form.elements.quote.value);
      if (form.elements.repeat_order?.checked) data.append('repeat_order','1');
      headers['Idempotency-Key']=form.dataset.checkoutToken;
      headers.Accept='application/json';
      rememberCheckout(form.dataset.checkoutToken);
    } else {
      for (const line of cart.values()) if (selected.has(line.id) && !line.reason) data.append('selected',line.id);
      if (revision) data.append('cart_revision',revision);
      saveDraft();
    }
    lock(true);
    cancelRead();
    inform(t('处理中…','Processing…','處理中…'));
    try {
      const res = await get(form?.action || root.dataset.review,{method:'POST',body:data,headers});
      if (res.ok && res.headers.get('Content-Type')?.includes('application/json')) {
        const receipt = await res.json();
        if (!receipt.url || !receipt.order) throw Error();
        if (signal?.aborted) return;
        await finish(receipt);
        return;
      }
      const page = new DOMParser().parseFromString(await res.text(),'text/html');
      if (form && [400,409].includes(res.status)) rememberCheckout(null);
      if (!page.querySelector('[data-checkout-token]')) {
        const error = page.querySelector('.messages li')?.textContent;
        if (!error) throw Error();
        edit(); inform(error,true); refreshNeeded=true; return;
      }
      inform();
      editor.hidden=true;
      review.hidden=false;
      heading.textContent=page.querySelector('main h1').textContent;
      review.replaceChildren(...page.querySelectorAll('main .shop-direct-notice, main .shop-cart-layout'));
      review.scrollTop=0;
      if (quoteChanged([...cart.values()])) watchVersion='';
      heading.focus({preventScroll:true});
    } catch {
      if (form && pendingCheckout===form.dataset.checkoutToken) {
        refreshNeeded=true;
        scheduleReviewCheck();
      }
      inform(form ? t('提交结果待确认。可重试同一笔，或查看历史订单。','Result unknown. Retry this confirmation or check order history.','提交結果待確認，可重試或查看歷史訂單。') : network,true);
    } finally {
      lock(false);
      if (refreshNeeded && review.hidden) refresh();
    }
  }
  next.onclick = () => checkout(null);
  // Let normal order-detail navigation proceed once the review is closed.
  review.addEventListener('click', e=>{
    if (!e.target.closest('[data-repeat-order] a') || e.button || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
    if (busy) { e.preventDefault(); return; }
    edit();
    if (dialog.open) dialog.close();
  },{signal});
  review.addEventListener('submit', e=>{
    e.preventDefault();
    if (e.submitter?.name==='edit_quote') {edit();refresh();}
    else if (e.submitter?.name==='quote') checkout(e.target);
  },{signal});
  function clearSubmitted() {
    for (const id of selected) cart.delete(id);
    selected.clear();
    revision = null;
    writeDraft(null);
    ready=false;
    try {sessionStorage.removeItem('cart_id'); localStorage.removeItem('cart_id');} catch {}
    channel?.postMessage('changed');
    edit();
    render();
  }
  function showConfirmation(order) {
    inform();
    if (dialog.open) dialog.close();
    showCheckoutStatus(order);
    recoveryNotice.scrollIntoView({block:'nearest'});
    // A different tab may already have re-added the same SKU. Re-read the
    // current cart rather than treating the original selection as a new delta.
    refresh();
  }
  async function finish(order) {
    const url=order.url;
    clearSubmitted();
    inform(t('订单已提交。','Order submitted.','訂單已提交。'));
    try {
      const res=await get(url);
      if (signal?.aborted) return;
      // The receipt is customer-scoped. A different account gets a 404.
      if (res.redirected || [401,403,404].includes(res.status)) return sessionChanged(true);
      const page=new DOMParser().parseFromString(await res.text(),'text/html');
      if (signal?.aborted) return;
      const receipt=page.querySelector('[data-receipt]');
      if (!res.ok || !receipt) throw Error();
      if (dialog.open) dialog.close();
      const main=document.querySelector('#main-content');
      const startY=scrollY;
      const previous=document.title;
      const content=[...main.childNodes];
      const current=document.querySelector('.workspace-nav [aria-current]');
      const orders=document.querySelector('.workspace-nav [href$="/orders/"]');
      current?.removeAttribute('aria-current');orders?.setAttribute('aria-current','page');
      root.hidden=true;
      main.replaceChildren(receipt);
      const managed = window.shopPushReceipt?.(url,startY);
      if (!managed) history.pushState({receipt:true},'',url);
      document.title=page.title;window.scrollTo(0,0);receipt.focus();
      rememberCheckout(null);
      if (managed) return;
      window.addEventListener('popstate',()=>{
        document.title=previous;
        main.replaceChildren(...content);
        orders?.removeAttribute('aria-current');current?.setAttribute('aria-current','page');
        root.hidden=!!inline;
        refresh();
        window.scrollTo(0,startY);
      },{once:true,signal});
    } catch {
      // The POST succeeded. Losing the receipt GET must not navigate offline
      // or invite a second checkout. Keep the lookup key until acknowledged.
      if (!signal?.aborted) showConfirmation({...order,url:url.replace(/(\/orders\/\d+\/)confirmed\/$/,'$1')});
    }
  }
  window.addEventListener('popstate',e=>{if(e.state?.receipt)location.assign(location.href);},{signal});
  if (channel) channel.onmessage=()=>refresh();
  window.addEventListener('pageshow',e=>{
    if (e.persisted) {
      restore=true;
      ready=false;
      caps.clear();
      edit();
      render();
      refresh();
    }
  },{signal});
  const resume = () => {
    if (review.hidden) refresh();
    else if (pendingCheckout) checkOpenReview();
    else refresh(true);
  };
  window.addEventListener('online',resume,{signal});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)resume();},{signal});
  window.addEventListener('beforeunload',e=>{
    if (loading() || busy) {e.preventDefault();e.returnValue='';}
    else cancelRead();
  },{signal});
  // A visible catalog needs neither the full cart nor off-screen SKUs.
  // Run at most one request at a time. User actions always preempt probes.
  if (pageForms.length && 'IntersectionObserver' in window) {
    const visible = new Set();
    const observer = new IntersectionObserver(entries=>{
      for (const {target,isIntersecting} of entries) {
        if (isIntersecting) visible.add(target); else visible.delete(target);
      }
    });
    for (const {form} of pageForms) observer.observe(form.closest('article,[data-variant-detail]'));
    let retryAfter = 0, delay = 4000;
    const active = () => visible.size && root.isConnected && !root.hidden && !signal?.aborted &&
      !document.hidden && navigator.onLine && ready && !pendingCheckout && !cartBusy();
    const priceTimer = setInterval(async ()=>{
      if (!active() || reading || Date.now()<retryAfter) return;
      const ids = [...visible].map(card=>card.querySelector('[name=product]')?.value).filter(Boolean);
      if (!ids.length) return;
      const url = new URL(root.dataset.url, location.href);
      url.searchParams.set('visible',ids.sort().join(','));
      if (cardVersion) url.searchParams.set('watch',cardVersion);
      const controller = new AbortController();
      reading = {controller,ids:new Set()};
      const timeout = setTimeout(()=>controller.abort(),6000);
      const current = () => reading?.controller===controller && active();
      try {
        const res = await get(url,{signal:controller.signal,headers:{'X-Cart-Customer':customer}});
        if (!current()) return;
        if (res.redirected || [401,403,409].includes(res.status)) return sessionChanged();
        if (!res.ok) throw Error();
        delay = 4000;
        if (res.status===204) return;
        const {watch,prices} = await res.json();
        if (!current() || !watch || !prices) return;
        cardVersion = watch;
        document.dispatchEvent(new CustomEvent('cart:prices',{detail:prices}));
      } catch {
        if (current()) retryAfter = Date.now()+(delay=Math.min(32000,delay*2));
      } finally {
        clearTimeout(timeout);
        if (reading?.controller===controller) reading = null;
      }
    },4000);
    signal?.addEventListener('abort',()=>{
      observer.disconnect();
      clearInterval(priceTimer);
    },{once:true});
  }
  const watchTimer = setInterval(()=>refresh(true),3000);
  signal?.addEventListener('abort',()=>{
    clearInterval(watchTimer);
    cancelRead();
    clearTimeout(recoveryTimer);
    clearTimeout(timer);
    clearFeedback();
    channel?.close();
    if (window.shopCartBusy === cartBusy) delete window.shopCartBusy;
  },{once:true});
  root.hidden=!!inline;
  refresh();
});
