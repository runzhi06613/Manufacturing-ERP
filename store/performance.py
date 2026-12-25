"""A bounded, process-local window of anonymous factory UI timings."""
import json
from collections import defaultdict, deque
from threading import Lock
from time import monotonic

from django.http import HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .access import admin_required, factory_required

SCREENS = {
    "products": _("商品与库存"), "orders": _("订单与日志"),
    "customers": _("客户账号"), "other": _("其他页面"),
}
METRICS = {
    "load": _("页面加载"), "ttfb": _("首字节等待"), "lcp": _("最大内容绘制"),
    "switch": _("页面切换"), "render": _("页面渲染"), "save": _("保存"),
    "interaction": _("交互响应"),
}
DEVICES = {"mobile": _("移动端"), "desktop": _("电脑端")}
NETWORKS = {"slow": _("较慢"), "normal": _("正常"), "unknown": _("未知")}
MAX_BODY = 4096
MAX_AGE = 24 * 60 * 60


class TimingWindow:
    def __init__(self):
        self._queue = deque(maxlen=2000)
        self._lock = Lock()

    def _expire(self, now):
        while self._queue and self._queue[0][0] <= now - MAX_AGE:
            self._queue.popleft()

    def add(self, samples):
        # Take the clock reading under the lock to preserve arrival order.
        with self._lock:
            now = monotonic()
            self._expire(now)
            self._queue.extend((now, tuple(sample)) for sample in samples)

    def snapshot(self):
        with self._lock:
            self._expire(monotonic())
            return [sample for _, sample in self._queue]


_window = TimingWindow()


def _envelope(pairs):
    # JSON's default decoder silently accepts duplicate keys.
    if len(pairs) != 1 or pairs[0][0] != "samples":
        raise ValueError
    return dict(pairs)


def _valid(sample):
    if not isinstance(sample, list) or len(sample) != 5:
        return False
    ms = sample[4]
    return (
        type(ms) is int and 0 <= ms <= 120_000
        and all(isinstance(key, str) and key in choices
                for key, choices in zip(sample, (SCREENS, METRICS, DEVICES, NETWORKS)))
    )


@factory_required
@require_POST
def collect(request):
    if request.content_type != "application/json":
        return HttpResponse(status=415)
    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > MAX_BODY:
            return HttpResponse(status=413)
        body = request.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            return HttpResponse(status=413)
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_envelope)
    except (ValueError, RecursionError):
        return HttpResponse(status=400)
    samples = payload.get("samples") if isinstance(payload, dict) else None
    if not isinstance(samples, list) or not 1 <= len(samples) <= 24 or not all(map(_valid, samples)):
        return HttpResponse(status=400)
    _window.add(samples)
    return HttpResponse(status=204)


def _stats(values):
    # Nearest rank, so reported values are observed timings even for tiny buckets.
    values.sort()
    n = len(values)
    return {"count": n, "p75": values[(75 * n - 1) // 100], "p95": values[(95 * n - 1) // 100]}


@admin_required
@require_GET
@never_cache
def report(request):
    filters = []
    for key, label, options in (
        ("screen", _("板块"), SCREENS), ("device", _("设备"), DEVICES), ("network", _("网络"), NETWORKS),
    ):
        value = request.GET.get(key)
        filters.append((key, label, options, value if value in options else ""))
    screen_filter, device_filter, network_filter = (entry[3] for entry in filters)

    by_metric = defaultdict(list)
    groups = defaultdict(list)
    for screen, metric, device, network, ms in _window.snapshot():
        if ((screen_filter and screen_filter != screen) or (device_filter and device_filter != device)
                or (network_filter and network_filter != network)):
            continue
        by_metric[metric].append(ms)
        groups[metric, screen, device, network].append(ms)
    overview = [(label, _stats(by_metric[key])) for key, label in METRICS.items() if key in by_metric]
    rows = [
        (METRICS[metric], SCREENS[screen], DEVICES[device], NETWORKS[network], _stats(values))
        for (metric, screen, device, network), values in sorted(groups.items())
    ]
    return render(request, "factory/performance.html", {
        "settings_active": True, "filters": filters, "overview": overview, "rows": rows,
        "sample_count": sum(stats["count"] for _, stats in overview),
    })
