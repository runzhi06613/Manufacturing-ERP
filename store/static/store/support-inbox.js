(() => {
  const endpoint = document.body.dataset.supportEndpoint;
  if (!endpoint || !document.querySelector("[data-support-channel]")) return;
  const format = new Intl.NumberFormat(document.documentElement.lang);
  let pending = false;

  async function refresh() {
    if (document.hidden || pending) return;
    const badges = document.querySelectorAll("[data-support-channel]");
    pending = true;
    try {
      const response = await fetch(endpoint, {cache: "no-store", headers: {Accept: "application/json"}});
      if (!response.ok || response.redirected) return;
      const counts = await response.json();
      for (const badge of badges) {
        if (!badge.isConnected) continue;
        const count = counts[badge.dataset.supportChannel];
        if (!Number.isSafeInteger(count) || count < 0) continue;
        const text = format.format(count);
        const display = badge.querySelector("[data-support-count]");
        if (display.textContent !== text) display.textContent = text;
        badge.hidden = count === 0;
      }
    } catch {
      // Retain the last known counts through transient network failures.
    } finally {
      pending = false;
    }
  }

  setInterval(refresh, 5000);
  document.addEventListener("visibilitychange", refresh);
  // The initial customer page already includes the server's current counts.
  window.addEventListener("pageshow", event => {
    if (event.persisted || !document.querySelector('script[data-shop-viewer]')) refresh();
  });
})();
