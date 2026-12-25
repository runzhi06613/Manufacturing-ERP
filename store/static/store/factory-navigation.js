(() => {
    const navigation = document.querySelector('[data-factory-navigation]');
    const sidebar = navigation?.closest('.factory-sidebar');
    const header = document.querySelector('.site-header .header-inner');
    const drawer = sidebar?.querySelector('.factory-nav-drawer');
    const toggle = sidebar?.querySelector('[data-sidebar-toggle]');
    // Leave native details available if enhanced navigation cannot start.
    if (!toggle || !header || !drawer?.showModal) return;

    const desktop = matchMedia('(min-width: 68rem)');
    const preference = 'factory.sidebar.' + sidebar.parentElement.dataset.factoryViewer;
    let expanded = true;
    try { expanded = sessionStorage.getItem(preference) !== 'closed'; } catch { /* tab only */ }

    header.prepend(toggle);
    toggle.hidden = false;
    navigation.querySelector('summary').hidden = true;
    sidebar.classList.add('factory-sidebar-ready');

    function revealCurrent() {
        const current = navigation.querySelector('[aria-current="page"]');
        if (!current || !navigation.open || (!desktop.matches && !drawer.open)) return;
        // Scroll the list alone, even if the work area is far down the page.
        const list = navigation.querySelector('nav');
        const { top, bottom } = list.getBoundingClientRect();
        const item = current.getBoundingClientRect();
        if (item.top < top) list.scrollTop += item.top - top - 8;
        else if (item.bottom > bottom) list.scrollTop += item.bottom - bottom + 8;
    }

    function syncState() {
        const visible = desktop.matches ? expanded : drawer.open;
        navigation.open = visible;
        sidebar.hidden = desktop.matches && !visible;
        toggle.setAttribute('aria-expanded', String(visible));
        if (visible) revealCurrent();
    }

    function setMode() {
        const hadFocus = sidebar.contains(document.activeElement);
        if (drawer.open) drawer.close();
        // Move the original links so permission checks, listeners and badges stay intact.
        (desktop.matches ? sidebar : drawer).append(navigation);
        if (desktop.matches) toggle.removeAttribute('aria-haspopup');
        else toggle.setAttribute('aria-haspopup', 'dialog');
        syncState();
        if (hadFocus) toggle.focus({preventScroll: true});
    }

    function dismiss() {
        if (!drawer.open) return;
        drawer.close();
        syncState();
        toggle.focus({preventScroll: true});
    }

    toggle.addEventListener('click', () => {
        if (desktop.matches) {
            expanded = !expanded;
            try { sessionStorage.setItem(preference, expanded ? 'open' : 'closed'); } catch { /* tab only */ }
        } else {
            if (drawer.open) return dismiss();
            drawer.showModal();
        }
        syncState();
    });
    drawer.querySelector('[data-sidebar-close]').addEventListener('click', dismiss);
    drawer.addEventListener('cancel', event => {
        event.preventDefault();
        dismiss();
    });
    drawer.addEventListener('click', event => {
        if (event.target !== drawer) return;
        const bounds = drawer.getBoundingClientRect();
        if (event.clientX < bounds.left || event.clientX >= bounds.right) dismiss();
    });
    navigation.addEventListener('click', event => {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        if (event.target.closest('a[href]:not([target]):not([download])')) dismiss();
    });
    document.addEventListener('factory:render', event => {
        if (event.detail?.live) return;
        dismiss();
        revealCurrent();
    });
    desktop.addEventListener('change', setMode);
    setMode();

    document.querySelector('[data-settlement-dismiss]')?.addEventListener('click', () => {
        if (!navigation.open && document.activeElement === document.body) toggle.focus({preventScroll: true});
    });
})();
