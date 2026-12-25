(window.factoryRegister || ((_, mount) => mount()))('order-payment', () => {
  const form = document.querySelector('[data-payment-review]');
  if (!form) return;
  const {rate, due, acknowledge} = form.elements;
  const paidAmount = form.querySelector('[data-paid]');
  const paidTax = form.querySelector('[data-paid-tax]');
  const paidBase = form.querySelector('[data-paid-base]');
  const parts = JSON.parse(form.querySelector('#payment-parts').textContent)
    .map(([gross, tax]) => [BigInt(gross), BigInt(tax)]);
  const display = n => form.dataset.symbol + (n / 100n).toLocaleString('en-US') + '.' + String(n % 100n).padStart(2,'0');
  const rounded = (n, d) => d ? (n + d / 2n) / d : 0n;
  function scaled(text, places) {
    if (!/^(?:\d{1,22}(?:\.\d{0,3})?|\.\d{1,3})$/.test(text)) return null;
    const [whole, fraction=''] = text.split('.');
    if (fraction.length > places) return null;
    return BigInt(whole + fraction.padEnd(places, '0'));
  }
  function render() {
    const multiplier = scaled(rate.value, 3), total = scaled(due.value, 2);
    if (multiplier === null || total === null || multiplier > 10000n ||
        parts.reduce((sum, [gross]) => sum + gross, 0n) !== total) {
      paidAmount.textContent = paidTax.textContent = paidBase.textContent = '—';
      return;
    }
    // Allocate from the remaining amount, in the server's SKU order, so the last cent agrees.
    const paid = rounded(total * multiplier, 10000n);
    let remaining = total, left = paid, taxTotal = 0n;
    for (const [gross, tax] of parts) {
      const share = rounded(left * gross, remaining);
      taxTotal += rounded(share * tax, gross);
      remaining -= gross;
      left -= share;
    }
    paidAmount.textContent = display(paid);
    paidTax.textContent = display(taxTotal);
    paidBase.textContent = display(paid - taxTotal);
  }
  rate.addEventListener('input', () => {acknowledge.checked = false; render();}, {signal:window.factoryPageSignal});
  render();
});
