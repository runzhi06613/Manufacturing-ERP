(window.shopRegister || ((_, mount) => mount()))('shop-variants', () => {
  const signal = window.shopPageSignal;
  if (signal?.aborted) return;
  function priceDisplay(container) {
    const price = container.querySelector('[data-variant-price]');
    const original = container.querySelector('[data-original-price]');
    const originalAmount = original.querySelector('[data-original-amount]');
    const discount = container.querySelector('[data-discount-label]');
    return (amount, baseAmount, label) => {
      if (price.textContent!==amount) price.textContent = amount;
      if (originalAmount.textContent!==baseAmount) originalAmount.textContent = baseAmount;
      original.hidden = !baseAmount;
      discount.hidden = !baseAmount;
      if (label && discount.textContent!==label) discount.textContent = label;
    };
  }

  function updateLimit(badge, label) {
    badge.textContent = label;
    badge.hidden = !label;
  }

  const lang = document.documentElement.lang.toLowerCase();
  const t = (zh,en,hant=zh) => lang.startsWith('en') ? en : lang==='zh-hant' ? hant : zh;
  let quantityIndex=0;
  function purchaseControls(container, form) {
    const quantity = form.elements.quantity;
    const add = form.querySelector('.shop-add-button');
    const unavailable = container.querySelector('[data-purchase-unavailable]');
    const error = form.querySelector('[data-purchase-error]');
    const label = quantity.closest('label');
    const box = document.createElement('div');
    box.className = 'shop-quantity-box';
    const heading = document.createElement('div');
    const hint = document.createElement('span');
    hint.className = 'shop-quantity-hint';
    const controls = document.createElement('div');
    controls.className = 'shop-quantity-controls';
    label.before(box);
    const retry = document.createElement('button');
    retry.type='button';
    retry.setAttribute('data-quantity-retry','');
    retry.textContent=t('重新核对','Retry','重新核對');
    retry.className='shop-quantity-retry';
    retry.hidden=true;
    retry.addEventListener('click',()=>form.dispatchEvent(new Event('cart:retry',{bubbles:true})));
    heading.append(label,hint,retry);
    box.append(heading,controls);
    quantity.id ||= 'shop-qty-'+(++quantityIndex);
    quantity.step = '1';
    label.htmlFor = quantity.id;
    hint.id = quantity.id+'-range';
    quantity.setAttribute('aria-describedby',hint.id+' '+error.id);
    function shortcut(key, text) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.setAttribute('data-quantity-'+key,'');
      btn.setAttribute('aria-controls',quantity.id);
      btn.textContent = text;
      btn.addEventListener('click',()=>{
        if (btn.disabled || quantity.disabled) return;
        if (key==='max') {
          form.dispatchEvent(new Event('cart:maximum',{bubbles:true}));
          return;
        }
        quantity.value = quantity.min;
        quantity.dispatchEvent(new Event('input',{bubbles:true}));
      });
      return btn;
    }
    const min = shortcut('min',t('最小','Min'));
    const max = shortcut('max',t('最大','Max'));
    controls.append(min,quantity,max);
    if (!('syncBounds' in form.dataset)) {
      min.hidden = max.hidden = true;
      controls.classList.add('shop-quantity-fallback');
    }

    let selected=null;
    let keepServerError=false;
    let lastMax;
    function render(adjust=false) {
      const hasSelection = selected?.available !== undefined;
      const known = form.dataset.boundId===form.elements.product.value && form.dataset.addMax!=='';
      const remaining = known ? Number(form.dataset.addMax) : null;
      const available = selected?.available===true || selected?.available==='true';
      const limit = Number(selected?.limitQuantity) || null;
      const byCase = selected?.soldByCase || selected?.case==='1';
      const high = !hasSelection ? 0 : remaining ?? (available ? limit : 0);
      const exhausted = high===0;
      const shortcuts = 'syncBounds' in form.dataset;
      min.hidden = max.hidden = !shortcuts;
      controls.classList.toggle('shop-quantity-fallback', !shortcuts);
      const inCart = form.classList.contains('cart-has-selection');
      const unit = byCase ? t(' 箱',high===1?' case':' cases') : t(' 件',high===1?' item':' items');
      unavailable.hidden = !hasSelection || !exhausted || inCart;
      quantity.disabled = exhausted;
      quantity.min = exhausted ? '0' : '1';
      if (high!=null && (limit || exhausted)) quantity.max = String(high);
      else quantity.removeAttribute('max');
      if (exhausted) quantity.value='0';
      else if (lastMax===0) quantity.value='1';
      else if (adjust && !keepServerError && high!=null && quantity.valueAsNumber>high) quantity.value=String(high);
      lastMax=high;
      min.disabled=exhausted;
      const checking = form.hasAttribute('data-checking-maximum');
      max.disabled=exhausted || !known || checking || form.hasAttribute('data-cart-writing');
      const pending = 'syncBounds' in form.dataset && !known && hasSelection && available;
      retry.hidden = !pending || !form.hasAttribute('data-bound-error');
      hint.textContent = !retry.hidden ? t('核对失败','Check failed','核對失敗') : pending || checking ? t('核对中…','Checking…','核對中…') : !hasSelection ? '' : exhausted ?
        (inCart ? t('已达上限','Limit reached','已達上限') : '') :
        known && limit ? (inCart ? t('可再加 ','Add up to ','可再加 ') : t('最多 ','Up to '))+high+unit : '';
      const valid = !exhausted && /^\d+$/.test(quantity.value) && quantity.validity.valid;
      const bad = !valid && !exhausted && (quantity.value!=='' || quantity.validity.badInput);
      if (!keepServerError) {
        error.textContent = bad ? t('请输入范围内的正整数。','Enter a whole number within the range.','請輸入範圍內的正整數。') : '';
      }
      error.hidden=!error.textContent;
      if (bad || keepServerError) quantity.setAttribute('aria-invalid','true');
      else quantity.removeAttribute('aria-invalid');
      add.disabled = pending || checking || !valid || keepServerError;
    }
    quantity.addEventListener('input',()=>{
      keepServerError=false;
      render();
    });
    quantity.addEventListener('blur',()=>{
      if (quantity.disabled || keepServerError) return;
      const high = Number(quantity.max);
      const value = quantity.valueAsNumber;
      if (!/^\d+$/.test(quantity.value) || value<1) quantity.value='1';
      else if (high>0 && value>high) quantity.value=String(high);
      render();
    });
    form.addEventListener('cart:bounds',()=>render(true));
    form.addEventListener('submit',event=>{
      if (add.disabled || !quantity.validity.valid) event.preventDefault();
    });
    return (variant,preserveError=false)=>{
      selected=variant;
      keepServerError=preserveError && Boolean(error.textContent.trim());
      render(true);
    };
  }

  // Keep the server's SKU select as the submitted value. Offer only actual
  // combinations under the preceding choices (e.g. colour, then size).
  function splitAxes(select, unavailable) {
    const axes = JSON.parse(select.dataset.axes);
    const variants = [...select.options].map(o=>({
      id:o.value, values:JSON.parse(o.dataset.values), available:o.dataset.available==='true',
    }));
    const original = select.closest('label');
    const fields = document.createElement('div');
    fields.className='shop-card-options';
    const inputs = axes.map((axis,index)=>{
      const label = document.createElement('label');
      label.className='field';
      const text = document.createElement('span');
      text.textContent=axis;
      const input = document.createElement('select');
      input.dataset.cartAxis = index;
      label.append(text,input);
      fields.append(label);
      input.onchange = () => {
        const candidates=variants.filter(v=>inputs.slice(0,index+1).every((el,i)=>v.values[i]===el.value));
        const exact=candidates.find(v=>inputs.every((el,i)=>v.values[i]===el.value));
        const choice=exact || candidates.find(v=>v.available) || candidates[0];
        if (choice) {
          select.value=choice.id;
          select.dispatchEvent(new Event('change',{bubbles:true}));
        }
      };
      return input;
    });
    function sync() {
      const current=variants.find(v=>v.id===select.value);
      if (!current) return;
      let choices=variants;
      inputs.forEach((field,i)=>{
        const values=new Map();
        for (const v of choices) values.set(v.values[i],values.get(v.values[i]) || v.available);
        field.replaceChildren(...Array.from(values,([value,ok])=>new Option(
          ok ? value : value+' · '+unavailable,value,false,value===current.values[i])));
        choices=choices.filter(v=>v.values[i]===current.values[i]);
      });
    }
    sync();
    select.addEventListener('change',sync);
    original.before(fields);
    original.hidden=true;
  }

  // Keep the active category in the horizontal strip without scrolling the page.
  const categories = document.querySelector('.shop-categories');
  const current = categories?.querySelector('[aria-current="page"]');
  if (current && categories.scrollWidth > categories.clientWidth) {
    const offset = current.getBoundingClientRect().left - categories.getBoundingClientRect().left;
    categories.scrollLeft += offset - (categories.clientWidth - current.offsetWidth) / 2;
  }
  // Price-only changes must not run quantity validation, change the selected
  // model, or rewrite history. Keep inactive options in sync for later use.
  const priceUpdates = new Map();
  document.addEventListener('cart:prices',({detail})=>{
    for (const [id,terms] of Object.entries(detail)) priceUpdates.get(id)?.(terms);
  },{signal});
  for (const card of document.querySelectorAll('[data-catalog-variant]')) {
    const form = card.querySelector('form');
    const select = form.querySelector('select[name=product]');
    const badge = card.querySelector('[data-order-limit]');
    const updatePrice = priceDisplay(card);
    const updatePurchase = purchaseControls(card, form);
    function updateCardVariant(initial = false) {
      const choice = select ? select.selectedOptions[0]?.dataset : card.dataset;
      updatePrice(choice?.price || card.dataset.basePrice, choice?.price ? choice.originalPrice : card.dataset.baseOriginalPrice, choice?.discount || card.dataset.baseDiscount);
      updateLimit(badge, choice?.price ? choice.limitLabel : card.dataset.baseLimit);
      updatePurchase(choice, initial);
      if (choice?.detail) {
        card.querySelector('.shop-product-name').href=choice.detail;
        card.querySelector('.shop-product-media').href=choice.detail;
        const image=card.querySelector('.shop-product-media img');
        if (choice.image) image.setAttribute('src',choice.image);
        else image.removeAttribute('src');
        image.hidden=!choice.image;
        card.querySelector('.shop-placeholder').hidden=!!choice.image;
      }
    }

    const product = form.elements.product;
    for (const option of select ? select.options : [product]) {
      const id = option.value;
      priceUpdates.set(id,terms=>{
        const {price, originalPrice, discount} = terms;
        if (select) {
          const data = option.dataset;
          if (data.price!==price || data.originalPrice!==originalPrice || data.discount!==discount) {
            Object.assign(data,terms);
            option.textContent = [data.cartLabel, price, originalPrice && discount,
              data.case==='1' && t('按箱下单','Order by case','按箱下單'),
              data.available==='false' && card.querySelector('[data-purchase-unavailable]').textContent,
            ].filter(Boolean).join(' · ');
          }
        } else {
          Object.assign(card.dataset,{basePrice:price,baseOriginalPrice:originalPrice,baseDiscount:discount});
        }
        if (product.value===id) updatePrice(price,originalPrice,discount);
      });
    }
    if (select?.dataset.axes) splitAxes(select,card.querySelector('[data-purchase-unavailable]').textContent);
    select?.addEventListener('change', () => updateCardVariant());
    updateCardVariant(true);
  }

  const detail = document.querySelector('[data-variant-detail]');
  const source = document.getElementById('shop-variant-data');
  if (!detail || !source) return;

  const cart = detail.querySelector('[data-variant-cart]');
  const updatePurchase = purchaseControls(detail, cart);
  updatePurchase(cart.dataset, true);

  const data = JSON.parse(source.textContent);
  const product = cart.elements.product;
  const updatePrice = priceDisplay(detail);
  for (const variant of data.variants) {
    priceUpdates.set(variant.id,terms=>{
      Object.assign(variant,terms);
      if (product.value===variant.id) updatePrice(terms.price,terms.originalPrice,terms.discount);
    });
  }
  const optionsForm = detail.querySelector('[data-variant-options]');
  if (!optionsForm) return;

  const options = [...optionsForm.querySelectorAll('[data-variant-option]')];
  const image = detail.querySelector('[data-variant-image]');
  const placeholder = detail.querySelector('[data-variant-placeholder]');
  const badge = detail.querySelector('[data-order-limit]');
  const hint = detail.querySelector('[data-variant-selection-hint]');

  // Keep selection and price synchronous. Coalesce only address-bar updates
  // so rapid changes stay within WebKit's history write budget.
  let addressTimer, nextAddressWrite = 0;
  const detailPath = location.pathname;
  const cancelAddress = () => clearTimeout(addressTimer);
  signal?.addEventListener('abort', cancelAddress, {once:true});
  if (signal) window.addEventListener('popstate', cancelAddress, {signal});
  function syncAddress(choices) {
    clearTimeout(addressTimer);
    function write() {
      if (signal?.aborted || !detail.isConnected || location.pathname !== detailPath) return;
      const url = new URL(window.location.href);
      url.searchParams.delete('variant');
      choices.forEach((value, index) => {
        const key = 'option_' + index;
        if (value) url.searchParams.set(key, value);
        else url.searchParams.delete(key);
      });
      if (url.href === window.location.href) return;
      window.history.replaceState(window.history.state, '', url);
      nextAddressWrite = performance.now() + 340;
    }
    const delay = nextAddressWrite - performance.now();
    if (delay > 0) addressTimer = setTimeout(write, delay);
    else write();
  }

  function selectVariant() {
    const choices = options.map(option => option.querySelector('input:checked')?.value || '');
    const complete = choices.every(Boolean);
    const variant = complete && data.variants.find(item => choices.every((value, index) => item.values[index] === value));

    updatePrice(variant?.price || data.basePrice, variant?.originalPrice || '', variant?.discount);
    // Show the merchant's per-order rule. Remaining stock belongs to the quantity control.
    badge.toggleAttribute('data-no-limit', Boolean(variant && !variant.limitLabel));
    updateLimit(badge, variant ? (variant.limitLabel || badge.dataset.unlimited) : '');
    hint.textContent = variant ? '' : (complete ? data.missingLabel : data.chooseLabel);
    hint.hidden = !hint.textContent;

    const imageUrl = variant ? variant.image : data.cover;
    if (imageUrl) image.setAttribute('src', imageUrl);
    else image.removeAttribute('src');
    image.hidden = !imageUrl;
    placeholder.hidden = Boolean(imageUrl);

    if (variant) cart.setAttribute('action', variant.cartUrl);
    else cart.removeAttribute('action');
    product.value = variant?.id || '';
    updatePurchase(variant ? { ...variant, limitQuantity: variant.maxOrderQuantity } : null);

    syncAddress(choices);
  }

  optionsForm.addEventListener('change', selectVariant, {signal});
  optionsForm.querySelector('[data-variant-confirm]').hidden = true;
});
