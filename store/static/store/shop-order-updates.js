(window.shopRegister || ((_, mount) => mount()))('shop-order-updates', () => {
  const signal = window.shopPageSignal;
  const frame = document.querySelector("[data-order-update-url]");
  const content = frame?.querySelector("[data-order-content]");
  const issue = document.querySelector("[data-order-update-issue]");
  const announcement = document.querySelector("[data-order-update-announcement]");
  if (!content || !issue || !announcement) return;

  let pending = false;

  function showIssue(hasIssue) {
    if (issue.hidden === !hasIssue) return;
    issue.hidden = !hasIssue;
    if (!hasIssue) issue.open = false;
    announcement.textContent = hasIssue ? announcement.dataset.problem : "";
  }

  function applyContent(updated) {
    if (content.innerHTML === updated.innerHTML) return;
    const focused = content.contains(document.activeElement) ? document.activeElement : null;
    const focusedLink = focused?.getAttribute("href");
    content.replaceChildren(...updated.childNodes);
    if (focused) {
      const replacement = Array.from(content.querySelectorAll("a[href]")).find(
        link => link.getAttribute("href") === focusedLink,
      );
      (replacement ?? content).focus({preventScroll: true});
    }
    announcement.textContent = announcement.dataset.updated;
  }

  async function refresh() {
    if (signal?.aborted || document.hidden || pending) return;
    pending = true;
    const controller = new AbortController();
    const stop = () => controller.abort();
    signal?.addEventListener("abort", stop, {once:true});
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch(frame.dataset.orderUpdateUrl, {
        cache: "no-store", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw new Error("Order update request failed");
      const markup = new DOMParser().parseFromString(await response.text(), "text/html");
      const updated = markup.querySelector("[data-order-content]");
      if (!updated) throw new Error("Order update content missing");
      if (signal?.aborted) return;
      showIssue(false);
      applyContent(updated);
    } catch {
      if (!signal?.aborted) showIssue(true);
    } finally {
      signal?.removeEventListener("abort", stop);
      clearTimeout(timeout);
      pending = false;
    }
  }

  const timer = setInterval(refresh, 5000);
  signal?.addEventListener("abort", () => clearInterval(timer), {once:true});
  document.addEventListener("visibilitychange", refresh, {signal});
  window.addEventListener("pageshow", event => { if (event.persisted) refresh(); }, {signal});
  window.addEventListener("online", refresh, {signal});
  window.addEventListener("offline", () => showIssue(true), {signal});
});
