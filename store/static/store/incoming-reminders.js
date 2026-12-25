(() => {
    const reminders = document.querySelector('[data-incoming-reminders]');
    if (!reminders) return;

    const indicator = document.querySelector('[data-incoming-reminder-indicator]');
    const countLabel = indicator.querySelector('[data-incoming-reminder-count]');
    const notice = reminders.querySelector('[data-incoming-notice]');
    const noticeMessage = notice.querySelector('[data-incoming-notice-message]');
    const noticeItems = notice.querySelector('[data-incoming-notice-items]');
    const locale = document.documentElement.lang || undefined;
    const formatCount = new Intl.NumberFormat(locale);
    let formatDays;
    try {
        formatDays = new Intl.NumberFormat(locale, { style: 'unit', unit: 'day' }).format;
    } catch {
        const unit = locale?.startsWith('zh') ? '天' : ' d';
        formatDays = days => `${formatCount.format(days)}${unit}`;
    }
    let records, endpoint;
    function bindPage() {
        records = Array.from(document.querySelectorAll('[data-incoming-eta-record][data-incoming-id]'), element => {
            const eta = element.querySelector('[data-incoming-eta-time]');
            return {
                element,
                id: element.dataset.incomingId,
                times: [
                    [eta, 'expected_text'],
                    [element.querySelector('[data-incoming-eta-eastern]'), 'expected_eastern_text'],
                    [element.querySelector('[data-incoming-eta-pacific]'), 'expected_pacific_text'],
                ],
                countdown: element.querySelector('[data-incoming-countdown-text]'),
                expectedAt: Date.parse(eta.dateTime),
                received: false,
            };
        });
        endpoint = new URL(reminders.dataset.endpoint, location.origin);
        if (records.length) endpoint.searchParams.set('watch', records.map(record => record.id).join(','));
    }
    bindPage();
    const storageKey = `incoming-reminders-seen:${reminders.dataset.viewer}`;
    const notified = new Set();
    const pollInterval = 30_000;
    const noticeHistorySize = 256;
    let lastServerSample;
    let serverTime;
    let timeAnchor;
    let pollTimer;
    let polling = false;
    let resample = false;
    let shownKeys = [];
    let shownLinks = '';

    function currentTime() {
        return serverTime + performance.now() - timeAnchor;
    }

    function remainingTime(milliseconds) {
        const seconds = Math.ceil(milliseconds / 1000);
        const days = Math.floor(seconds / 86_400);
        const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
            .map(part => String(part).padStart(2, '0'))
            .join(':');
        return days ? `${formatDays(days)} ${clock}` : clock;
    }

    function updateCountdowns() {
        if (serverTime === undefined) return;
        const now = currentTime();
        for (const record of records) {
            if (!Number.isFinite(record.expectedAt)) continue;
            const left = record.expectedAt - now;
            const state = record.received ? 'received' : left <= 0 ? 'due' : 'waiting';
            let label;
            if (state === 'received') label = reminders.dataset.receivedText;
            else if (state === 'due') label = reminders.dataset.dueText;
            else label = `${reminders.dataset.remaining} ${remainingTime(left)}`;
            if (record.element.dataset.countdownState !== state) record.element.dataset.countdownState = state;
            if (record.countdown.textContent !== label) record.countdown.textContent = label;
            record.countdown.hidden = false;
        }
    }

    function updateWatched(watched) {
        for (const record of records) {
            const update = watched[record.id];
            if (!update) continue;
            const expectedAt = Date.parse(update.expected_at);
            record.received = Boolean(update.received_at);
            if (!Number.isFinite(expectedAt) || record.expectedAt === expectedAt) continue;
            record.expectedAt = expectedAt;
            for (const [time, field] of record.times) {
                if (!time || typeof update[field] !== 'string') continue;
                time.dateTime = update.expected_at;
                time.textContent = update[field];
            }
        }
        updateCountdowns();
    }

    function loadNotified() {
        try {
            const stored = JSON.parse(localStorage.getItem(storageKey));
            if (Array.isArray(stored)) stored.forEach(key => notified.add(key));
        } catch {
            // In-place deduplication is still available if storage is disabled.
        }
    }

    function saveNotified() {
        try {
            localStorage.setItem(storageKey, JSON.stringify(Array.from(notified).slice(-noticeHistorySize)));
        } catch {
            // Keep the current page's in-memory history.
        }
    }

    function dueKey(item) {
        return JSON.stringify([item.url, item.expected_at]);
    }

    function detailLink(item) {
        const url = new URL(item.url, location.origin);
        if (url.origin !== location.origin || url.protocol !== location.protocol) return null;
        const link = document.createElement('a');
        link.href = url.href;
        link.textContent = item.name;
        const line = document.createElement('li');
        line.append(link);
        return line;
    }

    function updateReminders(count, due) {
        indicator.hidden = count === 0;
        const label = formatCount.format(count);
        const badgeLabel = count > 99 ? `${formatCount.format(99)}+` : label;
        if (countLabel.textContent !== badgeLabel) countLabel.textContent = badgeLabel;
        if (!count) {
            notice.hidden = true;
            return;
        }
        if (document.hidden) return;

        loadNotified();
        const unseen = due.filter(item => !notified.has(dueKey(item)));
        if (!unseen.length && notice.hidden) return;
        const message = reminders.dataset.noticeMessage.replace('{count}', label);
        if (noticeMessage.textContent !== message) noticeMessage.textContent = message;
        const kept = due.filter(item => shownKeys.includes(dueKey(item)));
        const displayed = (unseen.length ? unseen : kept.length ? kept : due).slice(0, 3);
        const links = JSON.stringify(displayed.map(item => [dueKey(item), item.name]));
        if (shownLinks !== links) {
            noticeItems.replaceChildren(...displayed.map(detailLink).filter(Boolean));
            shownLinks = links;
            shownKeys = displayed.map(dueKey);
        }
        notice.hidden = false;
        unseen.forEach(item => notified.add(dueKey(item)));
        if (unseen.length) saveNotified();
    }

    async function refresh() {
        if (polling) return;
        polling = true;
        clearTimeout(pollTimer);
        let delay = pollInterval;
        try {
            const response = await fetch(endpoint, { cache: 'no-store', headers: { Accept: 'application/json' } });
            if (!response.ok || response.redirected) return;
            const data = await response.json();
            if (resample) return;
            const serverNow = Date.parse(data.server_now);
            if (!Number.isFinite(serverNow) || serverNow < lastServerSample) return;
            // A later response can carry an older clock reading. Keep elapsed time moving forward.
            lastServerSample = serverNow;
            serverTime = serverTime === undefined ? serverNow : Math.max(serverNow, currentTime());
            timeAnchor = performance.now();
            updateWatched(data.watched);
            updateReminders(data.due_count, data.due);
            const next = Date.parse(data.next_at);
            if (Number.isFinite(next)) delay = Math.min(pollInterval, Math.max(100, next - currentTime()));
        } catch {
            // Keep the last clock and retry without interrupting the current page.
        } finally {
            polling = false;
            pollTimer = setTimeout(refresh, resample ? 0 : delay);
            resample = false;
        }
    }

    const dismiss = notice.querySelector('[data-incoming-notice-dismiss]');
    dismiss.addEventListener('click', () => {
        const restoreFocus = document.activeElement === dismiss;
        notice.hidden = true;
        if (restoreFocus && !indicator.hidden) indicator.focus({ preventScroll: true });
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
    document.addEventListener('factory:balances', () => {
        bindPage();
        bindClock();
        if (polling) resample = true;
        else refresh();
    });
    document.addEventListener('factory:render', event => {
        const previous = endpoint.href;
        bindPage();
        bindClock();
        if (previous !== endpoint.href || event.detail.post) {
            if (polling) resample = true;
            else refresh();
        }
    });
    refresh();
})();
