(window.shopRegister || ((_, mount) => mount()))('shop', () => {
  const form = document.getElementById("shop-checkout");
  const signal = window.shopPageSignal;
  if (!form || signal?.aborted) return;

  const choices = Array.from(document.querySelectorAll('input[form="shop-checkout"][data-subtotal]'));
  const amount = document.querySelector("[data-checkout-amount]");
  const currencyError = document.querySelector("[data-checkout-currency-error]");
  const unsaved = document.querySelector("[data-checkout-unsaved]");
  const quantities = Array.from(document.querySelectorAll(".shop-quantity-edit input[name=quantity]"));
  const submit = form.querySelector("[type=submit]");
  const format = new Intl.NumberFormat(document.documentElement.lang || "zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  function updateSummary() {
    const selected = choices.filter((choice) => choice.checked && !choice.disabled);
    currencyError.hidden = selected.every((choice) => choice.dataset.currency === "USD");
    unsaved.hidden = quantities.every((input) => input.value === input.defaultValue);
    submit.disabled = !selected.length || !currencyError.hidden || !unsaved.hidden;
    if (submit.disabled) {
      amount.textContent = "—";
      return;
    }
    const cents = selected.reduce((sum, choice) => sum + BigInt(choice.dataset.subtotal), 0n);
    const fraction = (cents % 100n).toString().padStart(2, "0");
    amount.textContent = selected[0].dataset.symbol + format.formatToParts(cents / 100n)
      .map((part) => part.type === "fraction" ? fraction : part.value).join("");
  }

  choices.forEach((choice) => choice.addEventListener("change", updateSummary, {signal}));
  quantities.forEach((input) => input.addEventListener("input", updateSummary, {signal}));
  form.addEventListener("submit", () => { submit.disabled = true; }, {signal});
  window.addEventListener("pageshow", updateSummary, {signal});
  updateSummary();
});
