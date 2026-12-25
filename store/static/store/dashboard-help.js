(window.factoryRegister || window.shopRegister || ((_, mount) => mount()))('dashboard-help', () => {
    const signal = window.factoryPageSignal || window.shopPageSignal;
    const helps = document.querySelectorAll('[data-dashboard-help]');
    if (signal?.aborted || !helps.length || helps[0].hasAttribute('data-help-ready')) return;
    helps[0].setAttribute('data-help-ready', '');

    const edge = 12;
    const gap = 8;
    let active = null;
    let pinned = false;
    let closeTimer;
    let positionFrame;

    function closeHelp() {
        clearTimeout(closeTimer);
        if (positionFrame != null) cancelAnimationFrame(positionFrame);
        positionFrame = null;
        if (active) {
            active.open = false;
            active.classList.remove('dashboard-help-positioned');
        }
        active = null;
        pinned = false;
    }

    function positionHelp() {
        if (!active) return;
        const viewport = window.visualViewport;
        const viewportLeft = viewport?.offsetLeft ?? 0;
        const viewportTop = viewport?.offsetTop ?? 0;
        const viewportWidth = viewport?.width ?? document.documentElement.clientWidth;
        const viewportHeight = viewport?.height ?? document.documentElement.clientHeight;
        const viewportRight = viewportLeft + viewportWidth;
        const viewportBottom = viewportTop + viewportHeight;
        const trigger = active.querySelector('summary').getBoundingClientRect();
        if (trigger.bottom <= viewportTop || trigger.top >= viewportBottom
                || trigger.right <= viewportLeft || trigger.left >= viewportRight) {
            closeHelp();
            return;
        }

        active.style.setProperty('--help-available-width', `${Math.max(0, viewportWidth - edge * 2)}px`);
        active.style.setProperty('--help-available-height', `${Math.max(0, viewportHeight - edge * 2)}px`);
        const { width, height } = active.querySelector('.dashboard-help-copy').getBoundingClientRect();
        const left = Math.min(viewportRight - edge - width, trigger.left + (trigger.width - width) / 2);
        const below = trigger.bottom + gap;
        const above = trigger.top - gap - height;
        const top = below + height > viewportBottom - edge && trigger.top - viewportTop > viewportBottom - trigger.bottom
            ? above : below;
        active.style.setProperty('--help-left', `${Math.max(viewportLeft + edge, left)}px`);
        active.style.setProperty('--help-top', `${Math.max(viewportTop + edge, Math.min(viewportBottom - edge - height, top))}px`);
    }

    function queuePosition() {
        if (!active || positionFrame) return;
        positionFrame = requestAnimationFrame(() => {
            positionFrame = null;
            positionHelp();
        });
    }

    function openHelp(help, keepOpen) {
        if (active !== help) closeHelp();
        clearTimeout(closeTimer);
        active = help;
        pinned = keepOpen;
        help.classList.add('dashboard-help-positioned');
        help.open = true;
        positionHelp();
    }

    for (const help of helps) {
        const trigger = help.querySelector('summary');
        help.addEventListener('pointerenter', event => {
            if (event.pointerType !== 'mouse') return;
            clearTimeout(closeTimer);
            if (active !== help) openHelp(help, false);
        }, { signal });
        help.addEventListener('pointerleave', event => {
            if (event.pointerType === 'mouse' && active === help && !pinned) {
                closeTimer = setTimeout(closeHelp, 160);
            }
        }, { signal });
        trigger.addEventListener('click', event => {
            event.preventDefault();
            if (active === help && pinned) {
                closeHelp();
            } else {
                openHelp(help, true);
            }
        }, { signal });
    }

    document.addEventListener('pointerdown', event => {
        if (active && !active.contains(event.target)) closeHelp();
    }, { signal });
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !active) return;
        if (active.contains(document.activeElement)) active.querySelector('summary').focus({ preventScroll: true });
        closeHelp();
    }, { signal });
    window.addEventListener('resize', queuePosition, { passive: true, signal });
    window.addEventListener('scroll', queuePosition, { passive: true, capture: true, signal });
    window.visualViewport?.addEventListener('resize', queuePosition, { passive: true, signal });
    window.visualViewport?.addEventListener('scroll', queuePosition, { passive: true, signal });
    signal?.addEventListener('abort', () => {
        closeHelp();
        helps[0].removeAttribute('data-help-ready');
    }, { once: true });
});
