(window.factoryRegister || window.shopRegister || ((_, mount) => mount()))('order-export-print', () => {
  document.querySelector('[data-print-orders]')?.addEventListener('click', () => window.print());
});
