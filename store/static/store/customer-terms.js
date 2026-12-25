(window.factoryRegister || ((_, mount) => mount()))('customer-terms', () => {
  function init() {

    const percentScale = 10_000n;
    const maximumPrice = 999_999_999_999n;
    const formatDecimal = new Intl.NumberFormat(document.documentElement.lang || undefined, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });

    function cents(value, empty = null) {
        if (value === '') return empty;
        const match = value.match(/^(-?)(?:(\d+)(?:\.(\d{0,2}))?|\.(\d{1,2}))$/);
        if (!match) return null;
        const amount = BigInt(match[2] || '0') * 100n + BigInt((match[3] || match[4] || '').padEnd(2, '0'));
        return match[1] === '-' ? -amount : amount;
    }

    // One thousandth of a tenth equals one basis point. Keep preview rounding
    // identical to the server, even for zero and three decimal places.
    function paidRate(value) {
        if (value === '') return percentScale;
        const match = value.match(/^(?:(\d+)(?:\.(\d{0,3}))?|\.(\d{1,3}))$/);
        if (!match) return null;
        const scaled = BigInt(match[1] || '0') * 1000n + BigInt((match[2] || match[3] || '').padEnd(3,'0'));
        return scaled <= percentScale ? scaled : null;
    }

    function formulaPrice(base, adjustment, rate) {
        const subtotal = base + adjustment;
        if (subtotal < 0n || subtotal > maximumPrice) return null;
        return (subtotal * rate + percentScale / 2n) / percentScale;
    }

    for (const form of document.querySelectorAll('[data-terms-form]')) {
        const { pricing_mode: mode, price, adjustment, rate } = form.elements;
        const formulaFields = form.querySelector('[data-terms-formula]');
        const fixedFields = form.querySelector('[data-terms-fixed]');
        const output = form.querySelector('[data-terms-result]');
        const margin = form.querySelector('[data-terms-margin]');
        const warning = form.querySelector('[data-terms-warning]');
        const base = cents(form.dataset.termsBase);
        const fallback = cents(form.dataset.termsDefault || form.dataset.termsBase);
        const cost = cents(form.dataset.termsCost || '');

        function money(amount) {
            return amount === null
                ? '—'
                : (amount < 0n ? '−' : '') + form.dataset.termsSymbol
                    + formatDecimal.format(Number(amount < 0n ? -amount : amount) / 100);
        }

        function update() {
            const formula = mode.value === 'formula';
            formulaFields.hidden = !formula;
            fixedFields.hidden = formula;
            price.disabled = formula;
            adjustment.disabled = rate.disabled = !formula;

            let customerPrice = price.validity.badInput ? null : cents(price.value, fallback);
            if (formula) {
                const delta = adjustment.validity.badInput ? null : cents(adjustment.value, 0n);
                const multiplier = rate.validity.badInput ? null : paidRate(rate.value);
                if (delta === null || multiplier === null) {
                    customerPrice = null;
                } else if (!delta && rate.value === '') {
                    customerPrice = fallback;
                } else {
                    customerPrice = formulaPrice(base, delta, multiplier);
                }
            }
            if (customerPrice !== null && (customerPrice < 0n || customerPrice > maximumPrice)) customerPrice = null;
            const difference = customerPrice !== null && cost !== null ? customerPrice - cost : null;
            output.textContent = money(customerPrice);
            margin.textContent = money(difference);
            warning.hidden = difference === null || difference >= 0n;
        }

        form.addEventListener('input', update);
        form.addEventListener('change', update);
        update();
    }
  }
  document.addEventListener("customer:render", init, {signal:window.factoryPageSignal});
  init();
});
