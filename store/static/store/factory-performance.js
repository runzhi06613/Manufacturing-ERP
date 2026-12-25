// No URLs, user or business identifiers in samples. This optional observer never
// blocks navigation or retries a failed report. A page keeps at most 24 timings.
(() => {
  'use strict';
  const endpoint = document.currentScript?.dataset.performanceEndpoint;
  const layout = document.querySelector('.factory-layout[data-factory-viewer]');
  if (!layout || !endpoint || !window.fetch || !window.performance ||
      navigator.globalPrivacyControl || navigator.doNotTrack === '1') return;
  function area() {
    const screen = layout.dataset.screen;
    if (/^(product|group_stock|inventory|category)/.test(screen)) return 'products';
    if (/^(order|audit_log|picking)/.test(screen)) return 'orders';
    if (/^customer/.test(screen)) return 'customers';
    return 'other';
  }
  const first = area();
  const queue = [];
  let timer;
  let pending = false;
  let lastSent = -Infinity;
  function flush() {
    clearTimeout(timer);
    timer = null;
    if (!queue.length || pending) return;
    const csrf = document.querySelector('.site-header input[name=csrfmiddlewaretoken]')?.value;
    if (!csrf) return;
    pending = true;
    lastSent = performance.now();
    const body = JSON.stringify({samples:queue.splice(0,24)});
    fetch(endpoint, {
      method:'POST', mode:'same-origin', credentials:'same-origin', cache:'no-store',
      keepalive:true, redirect:'error', referrerPolicy:'origin',
      headers:{'Content-Type':'application/json','X-CSRFToken':csrf}, body
    }).catch(() => {}).finally(() => {
      pending = false;
      if (queue.length && !timer) timer = setTimeout(flush,15000);
    });
  }
  function add(metric, ms, screen = area()) {
    if (!Number.isFinite(ms) || ms < 0 || ms > 120000 || document.hidden) return;
    const c = navigator.connection;
    const network = !c?.effectiveType ? 'unknown' :
      /2g|3g/.test(c.effectiveType) || c.rtt >= 450 ? 'slow' : 'normal';
    const device = matchMedia('(max-width: 767px)').matches ? 'mobile' : 'desktop';
    if (queue.length >= 24) {
      // Make room during bursts without displacing one-off page or save timings.
      const index = queue.findIndex(sample => ['switch','interaction','render'].includes(sample[1]));
      if (index < 0) return;
      queue.splice(index,1);
    }
    queue.push([screen,metric,device,network,Math.round(ms)]);
    if (!timer) timer = setTimeout(flush,15000);
    if (queue.length === 24 && !pending) {
      const remaining = 5000 - (performance.now()-lastSent);
      if (remaining <= 0) flush();
      else {
        clearTimeout(timer);
        timer = setTimeout(flush,remaining);
      }
    }
  }
  window.addEventListener('load', () => setTimeout(() => {
    const nav = performance.getEntriesByType?.('navigation')[0];
    if (!nav || nav.type === 'back_forward') return;
    if (nav.responseStart > 0) add('ttfb',nav.responseStart,first);
    if (nav.loadEventEnd > 0) add('load',nav.loadEventEnd,first);
  },0), {once:true});
  document.addEventListener('factory:timing', ({detail}) => {
    if (!detail) return;
    add(detail.post ? 'save' : 'switch', detail.duration);
    if (detail.render != null) add('render',detail.render);
  });
  function observe(type, callback, options = {}) {
    if (!window.PerformanceObserver?.supportedEntryTypes?.includes(type)) return;
    try {
      const observer = new PerformanceObserver(list => callback(list.getEntries()));
      observer.observe({type, buffered:true, ...options});
      return observer;
    } catch { /* Unsupported optional metric. */ }
  }
  let lcpTime;
  const lcp = observe('largest-contentful-paint', entries => { lcpTime = entries.at(-1)?.startTime; });
  function finishPaint() {
    if (!lcp) return;
    const value = lcp.takeRecords().at(-1)?.startTime ?? lcpTime;
    lcpTime = null;
    lcp.disconnect();
    if (value) add('lcp',value,first);
  }
  for (const type of ['pointerdown','keydown','scroll']) {
    window.addEventListener(type,finishPaint,{capture:true,passive:true,once:true});
  }
  // Event Timing rounds durations. These samples are not an INP score.
  observe('event', entries => {
    for (const e of entries) if (e.name === 'click' || e.name === 'keydown') add('interaction',e.duration);
  }, {durationThreshold:16});
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) flush();
  });
  window.addEventListener('pagehide',flush);
})();

