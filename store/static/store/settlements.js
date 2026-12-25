(() => {
    const notice = document.querySelector('[data-settlement-notice]');
    if (!notice) return;

    const dismiss = notice.querySelector('[data-settlement-dismiss]');
    let records, endpoint, orderAction, orderPanel, dashboardDue, countLabels, badges;
    function bindPage() {
        records = Array.from(document.querySelectorAll('[data-settlement-time]'), element => ({
            element,
            id: element.dataset.settlementId,
            active: true,
            deadline: Date.parse(element.querySelector('time').dateTime),
            count: element.querySelector('[data-settlement-countdown]'),
            dayPattern: element.dataset.dayPattern,
            dueText: element.dataset.dueText,
        }));
        orderAction = document.querySelector('[data-settlement-action]');
        orderPanel = orderAction?.closest('.settlement-order');
        endpoint = new URL(notice.dataset.endpoint, location.origin);
        const watchedIds = records.map(record => record.id).filter(Boolean);
        if (watchedIds.length) endpoint.searchParams.set('watch', watchedIds.join(','));
        dashboardDue = document.querySelector('[data-settlement-due]');
        countLabels = document.querySelectorAll('[data-settlement-count]');
        badges = Array.from(document.querySelectorAll('[data-settlement-badge]'), badge => ({
            badge,
            value: badge.querySelector('[data-settlement-badge-value]'),
        }));
    }
    bindPage();
    const storageKey = `settlement-notice-dismissed:${notice.dataset.viewer}`;
    const number = new Intl.NumberFormat(document.documentElement.lang || undefined);
    const pollInterval = 30_000;
    let lastServerSample;
    let serverTime;
    let timeAnchor;
    let pollTimer;
    let polling = false;
    let resample = false;
    let dismissedThrough = 0;

    function currentTime() {
        return serverTime + performance.now() - timeAnchor;
    }

    function dismissalTime() {
        try {
            return Math.max(dismissedThrough, Number(localStorage.getItem(storageKey)) || 0);
        } catch {
            return dismissedThrough;
        }
    }

    function updateNotices(due, latestDue) {
        const label = number.format(due);
        const badgeLabel = due > 99 ? `${number.format(99)}+` : label;
        for (const { badge, value } of badges) {
            if (value.textContent !== badgeLabel) value.textContent = badgeLabel;
            badge.hidden = due === 0;
        }
        for (const count of countLabels) {
            if (count.textContent !== label) count.textContent = label;
        }
        const dismissedAt = dismissalTime();
        notice.hidden = due === 0 || (dismissedAt > 0 && latestDue <= dismissedAt);
        if (dashboardDue) dashboardDue.hidden = due === 0;
    }

    function updateCountdowns() {
        if (serverTime === undefined) return;
        const now = currentTime();
        for (const record of records) {
            if (!record.active || !Number.isFinite(record.deadline)) continue;
            const remaining = Math.ceil((record.deadline - now) / 1000);
            const due = remaining <= 0;
            const days = Math.floor(remaining / 86_400);
            let label = record.dueText;
            if (!due) {
                const clock = [Math.floor(remaining / 3600) % 24, Math.floor(remaining / 60) % 60, remaining % 60]
                    .map(part => String(part).padStart(2, '0')).join(':');
                label = days ? record.dayPattern.replace('%(days)s', number.format(days)).replace('%(clock)s', clock) : clock;
            }
            if (record.count.textContent.trim() !== label) record.count.textContent = label;
            record.count.classList.toggle('is-due', due);
            if (orderAction) orderAction.hidden = !due;
        }
    }

    async function refresh() {
        if (polling || document.hidden) return;
        polling = true;
        clearTimeout(pollTimer);
        let delay = pollInterval;
        try {
            const response = await fetch(endpoint, { cache: 'no-store', headers: { Accept: 'application/json' } });
            if (!response.ok || response.redirected) return;
            const data = await response.json();
            if (resample) return;
            const now = Date.parse(data.server_now);
            if (!Number.isFinite(now) || now < lastServerSample) return;
            lastServerSample = now;
            serverTime = serverTime === undefined ? now : Math.max(now, currentTime());
            timeAnchor = performance.now();
            for (const record of records) {
                if (data.watched?.[record.id]?.active !== false) continue;
                record.active = false;
                record.element.hidden = true;
                record.count.classList.remove('is-due');
                if (orderAction) orderAction.hidden = true;
                if (orderPanel) orderPanel.hidden = true;
            }
            updateCountdowns();

            updateNotices(data.due_count, Date.parse(data.latest_due_at));

            const next = Date.parse(data.next_at);
            if (Number.isFinite(next)) delay = Math.min(pollInterval, Math.max(100, next - currentTime()));
        } catch {
            // Keep the last confirmed duration and retry when the connection recovers.
        } finally {
            polling = false;
            pollTimer = setTimeout(refresh, resample ? 0 : delay);
            resample = false;
        }
    }

    let countdown;
    function bindClock() {
        clearInterval(countdown);
        if (!records.length) return;
        updateCountdowns();
        countdown = setInterval(() => {
            if (!document.hidden) updateCountdowns();
        }, 1000);
    }
    bindClock();
    document.addEventListener('factory:render', event => {
        const previous = endpoint.href;
        bindPage();
        bindClock();
        if (previous !== endpoint.href || event.detail.post) {
            if (polling) resample = true;
            else refresh();
        }
    });
    dismiss.addEventListener('click', () => {
        dismissedThrough = serverTime === undefined ? Date.now() : currentTime();
        try {
            localStorage.setItem(storageKey, String(dismissedThrough));
        } catch {
            // The current page can still dismiss the banner without storage.
        }
        notice.hidden = true;
        if (document.activeElement === dismiss) {
            document.querySelector('[data-settlement-nav]')?.focus({ preventScroll: true });
        }
    });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) {
            updateCountdowns();
            refresh();
        }
    });
    window.addEventListener('pageshow', event => {
        if (event.persisted) refresh();
    });
    refresh();
})();
