(window.factoryRegister || ((_, mount) => mount()))('order-actions', () => {
    const split = document.getElementById('order-split');
    if (!split) return;
    document.querySelector('[data-open-order-split]')?.addEventListener('click', () => {
        split.open = true;
        split.querySelector('summary').focus({ preventScroll: true });
    }, { signal: window.factoryPageSignal });
});
