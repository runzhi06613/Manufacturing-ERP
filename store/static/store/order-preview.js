// Read-only preview. The locked server transaction always reprices the form.
// Prices are in cents, rates and pounds in thousandths, all half-up.
(window.factoryRegister || ((_, mount) => mount()))('order-preview', () => {
  const summary = document.querySelector('[data-order-preview]');
  if (!summary) return;
  const form = summary.closest('form');
  const {symbol, pending, rate, discount, legacy} = summary.dataset;
  const signal = window.factoryPageSignal;
  const sum = values => values.reduce((a, b) => a + b, 0n);
  const tokens = text => text.split(/[\s,，、]+/).filter(Boolean);
  const rounded = (value, divisor) => divisor ? (value + divisor / 2n) / divisor : 0n;
  const amount = value => value == null ? pending :
    symbol + (value / 100n).toLocaleString('en-US') + '.' + String(value % 100n).padStart(2, '0');
  const pounds = value => String(value / 1000n) + (value % 1000n ?
    '.' + String(value % 1000n).padStart(3, '0').replace(/0+$/, '') : '');
  function scaled(text, places) {
    if (!/^(?:\d{1,22}(?:\.\d{0,3})?|\.\d{1,3})$/.test(text)) return null;
    const [whole, fraction = ''] = text.split('.');
    return fraction.length > places ? null : BigInt(whole + fraction.padEnd(places, '0'));
  }
  const quantity = input => /^\d{1,9}$/.test(input.value) ? BigInt(input.value) : null;

  // Mirror order_tax.calculate_tax: allocate by group then product id, carrying
  // the remainder to the next row so the allocated cents sum to the discount.
  function allocate(discount, amounts) {
    let left = sum(amounts);
    return amounts.map(gross => {
      const share = rounded(gross * discount, left);
      discount -= share;
      left -= gross;
      return share;
    });
  }
  function salesTax(lines, adjustment) {
    if (lines.some(line => line.taxRate == null && line.count)) return null;
    const groups = ['0', '1'].map(key => lines.filter(line => line.taxable === key)
      .sort((a, b) => a.product < b.product ? -1 : 1));
    const groupDiscounts = allocate(adjustment, groups.map(group => sum(group.map(line => line.gross))));
    return sum(groups.map((group, index) => {
      const shares = allocate(groupDiscounts[index], group.map(line => line.gross));
      return sum(group.map((line, i) => rounded((line.gross - shares[i]) * (line.taxRate ?? 0n), 100000n)));
    }));
  }

  function readLine(panel) {
    const row = panel.closest('fieldset');
    const field = key => row.querySelector('[name$="-' + key + '"]');
    const sku = (field('sku')?.value ?? panel.dataset.sku).trim().toUpperCase();
    const info = sku === panel.dataset.sku.toUpperCase() ? panel.dataset : row.orderQuote;
    const units = field('shipped') || field('quantity');
    const price = field('price') || field('unit_price');
    const raw = tokens((field('weights') || field('case_weights'))?.value || '');
    panel.hidden = field('DELETE')?.checked || (!sku && !panel.dataset.sku && !units.value && !price.value && !raw.length);
    if (panel.hidden) return;
    const shipped = quantity(units);
    const count = field('received') ? quantity(field('received')) : shipped;
    const returned = field('returned') ? quantity(field('returned')) : 0n;
    const known = info?.product && sku === info.sku.toUpperCase();
    const unit = scaled(price.value || (!price.required && !price.validity.badInput && known ? info.price : ''), 2);
    const result = {count, unit};
    if (!known || !shipped || count == null || returned == null || count + returned > shipped || unit == null) return result;
    result.product = BigInt(info.product);
    result.taxable = info.taxable;
    result.taxRate = info.taxable === '0' ? 0n : (info.taxable === '1' ? scaled(info.taxRate, 3) : null);
    const start = panel.dataset;
    result.unchanged = info === start && unit === scaled(start.price, 2) &&
      shipped === scaled(start.startUnits, 0) && count === scaled(start.startReceived || start.startUnits, 0);
    if (info.weighted !== '1') {
      if (raw.length) return result;
      result.shippedGross = unit * shipped;
      result.gross = unit * count;
      return result;
    }

    const casePrice = weight => rounded(unit * weight, 1000n);
    if (!raw.length && !field('weights')) {
      const weight = scaled(info.weight, 3);
      if (!weight) return result;
      result.weight = count * weight;
      result.gross = result.shippedGross = count * casePrice(weight);
      return result;
    }
    if (BigInt(raw.length) !== shipped) return result;
    const weights = raw.map(value => scaled(value, 3));
    if (weights.some(weight => !weight || weight > 9999999999n)) return result;
    const boxes = tokens(field('boxes')?.value || '');
    let accepted = weights;
    if (boxes.length || count !== shipped) {
      if (BigInt(boxes.length) !== count || boxes.some(n => !/^\d{1,9}$/.test(n))) return result;
      const indices = new Set(boxes.map(Number));
      if (indices.size !== boxes.length) return result;
      accepted = [...indices].map(n => weights[n - 1]);
      if (accepted.some(w => !w)) return result;
    }
    if (result.unchanged) {
      const original = tokens(start.startWeights).map(w => scaled(w, 3));
      const selected = boxes.length ? boxes.map(Number).sort((a,b) => a-b) :
        (field('boxes') && count ? weights.map((_, i) => i + 1) : []);
      result.unchanged = original.join() === weights.join() &&
        tokens(start.startBoxes).map(Number).join() === selected.join();
    }
    result.weight = sum(accepted);
    result.shippedGross = sum(weights.map(casePrice));
    result.gross = sum(accepted.map(casePrice));
    return result;
  }

  function render() {
    const lines = [];
    for (const panel of form.querySelectorAll('[data-line-preview]')) {
      const line = readLine(panel);
      if (!line) continue;
      lines.push(line);
      panel.querySelector('[data-count]').textContent = line.count ?? pending;
      panel.querySelector('[data-price-output]').textContent = amount(line.unit);
      panel.querySelector('[data-line-total]').textContent = amount(line.gross);
      const weight = panel.querySelector('[data-pounds]');
      weight.hidden = line.weight == null;
      if (!weight.hidden) weight.querySelector('strong').textContent = pounds(line.weight);
    }
    const count = lines.every(l => l.count != null) ? sum(lines.map(l => l.count)) : null;
    const unique = new Set(lines.map(l => l.product)).size === lines.length;
    let gross, tax, due, paid, adjustment;
    if (count && unique && lines.every(line => line.gross != null)) {
      gross = sum(lines.map(line => line.gross));
      const shipped = sum(lines.map(line => line.shippedGross)) + sum(tokens(legacy).map(text => scaled(text, 2)));
      const original = scaled(discount, 2);
      if (original != null && original <= shipped) {
        // A note or stock-only correction retains split shipment rounding.
        const preserve = lines.length === Number(summary.dataset.preserve) && lines.every(l => l.unchanged);
        adjustment = preserve ? scaled(summary.dataset.originalDiscount, 2) : rounded(original * gross, shipped);
        tax = preserve ? scaled(summary.dataset.originalTax, 2) : salesTax(lines, adjustment);
        if (tax != null) {
          due = gross - adjustment + tax;
          const multiplier = scaled(rate, 3);
          if (multiplier != null) paid = rounded(due * multiplier, 10000n);
        }
      }
    }
    summary.querySelector('[data-total-count]').textContent = count ?? pending;
    summary.querySelector('[data-merchandise]').textContent = amount(gross);
    summary.querySelector('[data-tax]').textContent = amount(tax);
    summary.querySelector('[data-due]').textContent = amount(due);
    const reduction = summary.querySelector('[data-adjustment]');
    reduction.hidden = !adjustment;
    if (adjustment) reduction.querySelector('strong').textContent = amount(adjustment);
    const preview = summary.querySelector('[data-paid-preview]');
    if (preview) preview.textContent = amount(paid);
    summary.hidden = false;
  }
  form.addEventListener('order-quote', render, {signal});
  form.addEventListener('input', event => {
    if (!event.target.closest('fieldset')?.querySelector('[data-line-preview]')) return;
    if (form.elements.acknowledged) form.elements.acknowledged.checked = false;
    render();
  }, {signal});
  render();
});
