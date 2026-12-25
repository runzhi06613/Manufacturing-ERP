from datetime import timedelta

from django.core.paginator import Paginator
from django.db.models import F, Q, Sum
from django.db.models.functions import TruncDate
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import factory_required
from .catalog_codes import asin_match, catalog_asin
from .models import StockMovement
from .report_dates import BEIJING, MAX_REPORT_DAYS, REPORT_PERIODS, ReportDateRangeForm, date_window, report_window
from .xlsx_exports import xlsx_download


STOCK_REPORT_SORTS = {
    "product": _("商品名称"),
    "receipt": _("入库数量"),
    "outbound": _("出库数量"),
    "issue": _("手工出库"),
    "shipment": _("订单出库"),
}

STOCK_REPORT_PERIODS = {key: REPORT_PERIODS[key][0] for key in ("today", "yesterday", "7d", "30d")}
STOCK_REPORT_PERIODS["year"] = _("近一年")

_DAILY_EXPORT_COLUMNS = ((_("日期"), 16), (_("发货数量"), 18), (_("入库数量"), 18))
SHIPMENT_MOVEMENT_KINDS = (StockMovement.Kind.SHIPMENT, StockMovement.Kind.UNSHIP)
_DETAIL_EXPORT_COLUMNS = (
    (_("时间（北京时间）"), 27), (_("商品"), 28), (_("商品规格"), 24), ("SKU", 22), ("ASIN", 17),
    (_("操作"), 18), (_("变动数量"), 18), (_("变动后库存"), 18), (_("经办人"), 22),
    (_("订单号"), 18), (_("入库记录编号"), 20), (_("备注"), 50),
)


def _receipt_and_shipment_totals():
    kind = StockMovement.Kind
    return {
        "receipt": Sum("quantity_delta", filter=Q(kind=kind.RECEIPT), default=0),
        "shipment": Sum(-F("quantity_delta"), filter=Q(kind__in=SHIPMENT_MOVEMENT_KINDS), default=0),
    }


def _movement_totals():
    kind = StockMovement.Kind
    quantity = F("quantity_delta")
    return {
        **_receipt_and_shipment_totals(),
        "outbound": Sum(-quantity, filter=Q(kind__in=(kind.ISSUE, *SHIPMENT_MOVEMENT_KINDS)), default=0),
        "issue": Sum(-quantity, filter=Q(kind=kind.ISSUE), default=0),
        "count_delta": Sum(quantity, filter=Q(kind=kind.COUNT), default=0),
    }


def _movements_in_window(start, end, q):
    movements = StockMovement.objects.filter(created_at__gte=start, created_at__lt=end)
    if q:
        movements = movements.filter(
            Q(product__group__name__icontains=q) | Q(product__name__icontains=q)
            | Q(product__sku__icontains=q) | asin_match(q, prefix="product__")
        )
    return movements


def _receipt_and_shipment_rows(movements):
    return movements.filter(kind__in=(StockMovement.Kind.RECEIPT, *SHIPMENT_MOVEMENT_KINDS))


def _daily_rows(movements, start, end):
    daily_totals = (
        _receipt_and_shipment_rows(movements).annotate(day=TruncDate("created_at", tzinfo=BEIJING))
        .values("day").annotate(**_receipt_and_shipment_totals()).order_by().values_list("day", "receipt", "shipment")
    )
    totals_by_date = {day: (receipt, shipment) for day, receipt, shipment in daily_totals}
    rows = []
    for offset in range(1, (end.date() - start.date()).days + 1):
        day = end.date() - timedelta(days=offset)
        receipt, shipment = totals_by_date.get(day, (0, 0))
        rows.append({"date": day, "receipt": receipt, "shipment": shipment})
    return rows


def _stock_detail_rows(movements):
    entries = _receipt_and_shipment_rows(movements).select_related("product__group", "actor", "order")
    for move in entries.iterator(chunk_size=1000):
        yield (
            timezone.localtime(move.created_at, BEIJING).replace(tzinfo=None, microsecond=0),
            move.product.name, move.product.variant_label, move.product.sku, move.product.asin,
            move.get_kind_display(), move.quantity_delta, move.balance_after, move.actor.get_username(),
            move.order.number if move.order_id else None, move.incoming_stock_id, move.note,
        )


@factory_required
@require_GET
def order_stock_report(request):
    q = request.GET.get("q", "").strip()[:160]
    preset = request.GET.get("preset", "")
    selecting_preset = preset in STOCK_REPORT_PERIODS
    period = preset if selecting_preset else request.GET.get("period", "").strip()[:12]
    if period == "all":
        period = "year"
    if period not in STOCK_REPORT_PERIODS:
        period = "today"
    sort = request.GET.get("sort", "product")
    if sort not in STOCK_REPORT_SORTS:
        sort = "product"

    today = timezone.localdate(timezone=BEIJING)
    date_form = ReportDateRangeForm(None if selecting_preset else request.GET, today=today)
    if window := date_form.window:
        period = "custom"
        start, end = window
    elif period == "year":
        start, end = date_window(today - timedelta(days=MAX_REPORT_DAYS - 1), today)
    else:
        start, end = report_window(period)

    movements = _movements_in_window(start, end, q)
    totals = movements.aggregate(**_movement_totals())
    ordering = ["name", "sku", "product_id"]
    if sort != "product":
        ordering.insert(0, f"-{sort}")
    rows = movements.values(
        "product_id",
        name=F("product__group__name"),
        sku=F("product__sku"),
        asin=catalog_asin("product__"),
        option_names=F("product__group__option_names"),
        option_values=F("product__option_values"),
    ).annotate(**_movement_totals()).order_by(*ordering)
    page = Paginator(rows, 24).get_page(request.GET.get("page"))
    page.object_list = list(page.object_list)
    for row in page.object_list:
        row["variant_label"] = " · ".join(
            f"{name}: {value}" for name, value in zip(row.pop("option_names"), row.pop("option_values"))
        )

    export_urls = {}
    if not date_form.errors:
        export_query = {"start_date": start.date(), "end_date": end.date() - timedelta(days=1), "q": q}
        export_urls = {
            "stock_daily_export_url": reverse("factory:order_stock_export", query={**export_query, "kind": "daily"}),
            "stock_detail_export_url": reverse("factory:order_stock_export", query={**export_query, "kind": "details"}),
        }
    return render(request, "factory/stock_report.html", {
        "q": q, "period": period, "periods": STOCK_REPORT_PERIODS.items(),
        "sort": sort, "sorts": STOCK_REPORT_SORTS.items(),
        "page": page, "totals": totals,
        "date_form": date_form, "daily_rows": _daily_rows(movements, start, end), "report_window": (start, end),
        **export_urls,
    })


@factory_required
@require_GET
@never_cache
def order_stock_day(request):
    day_input = request.GET.get("date", "")
    date_form = ReportDateRangeForm({"start_date": day_input, "end_date": day_input})
    window = date_form.window
    if window is None or window[0].date().isoformat() != day_input:
        raise Http404
    start, end = window
    q = request.GET.get("q", "").strip()[:160]
    movements = _receipt_and_shipment_rows(_movements_in_window(start, end, q))
    entries = movements.select_related("product", "actor", "order", "incoming_stock")
    page = Paginator(entries, 24).get_page(request.GET.get("page"))
    template = "factory/stock_day_detail.html" if request.GET.get("fragment") == "1" else "factory/stock_day_page.html"
    return render(request, template, {
        "day": start.date(), "page": page, "q": q,
    })


@factory_required
@require_GET
@never_cache
def order_stock_export(request):
    kind = request.GET.get("kind")
    window = ReportDateRangeForm(request.GET).window
    if kind not in {"daily", "details"} or window is None:
        raise Http404

    start, end = window
    movements = _movements_in_window(start, end, request.GET.get("q", "").strip()[:160])
    if kind == "daily":
        columns = _DAILY_EXPORT_COLUMNS
        rows = ((row["date"], row["shipment"], row["receipt"]) for row in _daily_rows(movements, start, end))
    else:
        columns = _DETAIL_EXPORT_COLUMNS
        rows = _stock_detail_rows(movements)
    filename = f"stock-{kind}-{start.date()}_{end.date() - timedelta(days=1)}.xlsx"
    return xlsx_download([(str(label), width) for label, width in columns], rows, filename=filename,
                         sheet_title=_("库存流水") if kind == "details" else _("每日出入库"))
