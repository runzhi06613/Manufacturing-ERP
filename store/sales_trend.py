from datetime import datetime, time, timedelta
from decimal import Decimal
from itertools import batched

from django import forms
from django.db.models import Exists, F, Q, Sum, Value
from django.db.models.functions import Coalesce, NullIf, TruncDate
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import factory_required
from .catalog_codes import asin_match
from .models import Order, OrderLine, Product, ProductGroup
from .report_dates import BEIJING, MAX_REPORT_DAYS, ReportDateRangeForm
from .sales_export import sales_download


PERIODS = (7, 14, 30, 90, MAX_REPORT_DAYS)
DEFAULT_PERIOD = 30


def sales_search_identifier(query, lines=None):
    if not query:
        return ""
    if ProductGroup.objects.filter(asin__iexact=query).exists():
        return "asin"
    if Product.objects.filter(sku__iexact=query).exists() or (
            lines is not None and lines.filter(sku__iexact=query).exists()):
        return "sku"
    if Product.objects.filter(legacy_asin__iexact=query).exists() or (
            lines is not None and lines.filter(asin__iexact=query).exists()):
        return "asin"
    return ""


def sales_line_match(query, identifier=""):
    if identifier == "sku":
        return Q(sku__iexact=query)
    if identifier == "asin":
        current_group = ProductGroup.objects.filter(asin__iexact=query)
        historic_match = Q(asin__iexact=query) | Q(product__legacy_asin__iexact=query)
        return Q(product__group__asin__iexact=query) | (~Q(Exists(current_group)) & historic_match)
    return (
        Q(sku__icontains=query) | Q(asin__icontains=query) | Q(name__icontains=query)
        | Q(product__group__name__icontains=query) | Q(variant_label__icontains=query)
        | asin_match(query, prefix="product__")
    )


def with_sales_asin(lines):
    return lines.annotate(sales_asin=Coalesce(NullIf(F("product__group__asin"), Value("")), F("asin")))


def daily_sales(group_id, product_id=None, *, days, today=None):
    lines = OrderLine.objects.filter(product__group_id=group_id)
    if product_id is not None:
        lines = lines.filter(product_id=product_id)
    return _daily_sales(lines, days=days, today=today)


def _daily_units(lines, start, end, *group_by):
    lines = lines.filter(
        order__status=Order.Status.CLOSED,
        order__closed_at__gte=datetime.combine(start, time.min, BEIJING),
        order__closed_at__lt=datetime.combine(end, time.min, BEIJING),
    )
    return (
        lines.annotate(day=TruncDate("order__closed_at", tzinfo=BEIJING))
        .values(*group_by, "day").annotate(units=Sum("quantity"))
        .order_by().values_list(*group_by, "day", "units")
    )


def _daily_series(dates, totals):
    return [{"date": day.isoformat(), "units": int(totals.get(day, 0))} for day in dates]


def _series_totals(codes, start, end, group_by, query, identifier):
    match = Q()
    for sku, asin in codes:
        match |= Q(sku=sku, sales_asin=asin)
    lines = with_sales_asin(OrderLine.objects.all()).filter(match)
    if query:
        lines = lines.filter(sales_line_match(query, identifier))

    totals = {}
    for *code, day, units in _daily_units(lines, start, end + timedelta(days=1), *group_by):
        totals.setdefault(tuple(code), {})[day] = units
    return totals


def sales_row_series(codes, start, end, *, query="", identifier=""):
    if not codes:
        return []
    totals = _series_totals(codes, start, end, ("sku", "sales_asin"), query, identifier)
    dates = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    return [_daily_series(dates, totals.get(code, {})) for code in codes]


def compare_sku_series(codes, skus, start, end, *, query="", identifier=""):
    if not codes:
        return []
    totals = _series_totals(codes, start, end, ("sku",), query, identifier)
    dates = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    return [{"sku": sku, "points": _daily_series(dates, totals.get((sku,), {}))} for sku in sorted(skus)]


def export_daily_sales(rows, start, end, *, query="", identifier=""):
    rows = list(rows)
    dates = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]

    def records():
        # Bound memory for long ranges. A single IN lookup replaces 100 OR clauses per batch.
        for batch in batched(rows, 1000):
            lines = with_sales_asin(OrderLine.objects.filter(sku__in={row["sku"] for row in batch}))
            if query:
                lines = lines.filter(sales_line_match(query, identifier))
            daily = _daily_units(lines, start, end + timedelta(days=1), "sku", "sales_asin")
            totals = {}
            for sku, asin, day, units in daily.iterator():
                totals.setdefault((sku, asin), {})[day] = units
            for row in batch:
                yield row, totals.get((row["sku"], row["asin"]), {})

    return sales_download(dates, len(rows), records())


def _daily_sales(lines, *, days, today=None):
    if type(days) is not int or not 1 <= days <= MAX_REPORT_DAYS:
        raise ValueError(f"Sales period must be between 1 and {MAX_REPORT_DAYS} days.")

    today = today or timezone.localdate(timezone=BEIJING)
    start = today - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)
    end = today + timedelta(days=1)
    dated_totals = dict(_daily_units(lines, previous_start, end))
    series = _daily_series((start + timedelta(days=offset) for offset in range(days)), dated_totals)

    total = sum(row["units"] for row in series)
    return {
        "start_date": start.isoformat(),
        "end_date": today.isoformat(),
        "time_zone": BEIJING.key,
        "days": days,
        "total_units": total,
        "average_daily_units": f"{Decimal(total) / days:.2f}",
        "previous_total_units": sum(int(units) for day, units in dated_totals.items() if day < start),
        "rows": series,
    }


class SkuSalesTrendFilter(forms.Form):
    sku = forms.CharField(max_length=64, strip=False)
    asin = forms.CharField(max_length=10, strip=False, required=False)
    days = forms.IntegerField(min_value=1, max_value=MAX_REPORT_DAYS)
    end = forms.DateField(input_formats=("%Y-%m-%d",))
    q = forms.CharField(max_length=120, required=False)


@factory_required
@require_GET
@never_cache
def sku_sales_trend(request):
    filters = SkuSalesTrendFilter(request.GET)
    if not filters.is_valid():
        return JsonResponse({"error": "invalid_filters"}, status=400)

    end = filters.cleaned_data["end"]
    days = filters.cleaned_data["days"]
    # Beijing midnight on the first representable date falls before UTC year one.
    if end > timezone.localdate(timezone=BEIJING) or end.toordinal() <= 2 * days:
        return JsonResponse({"error": "invalid_filters"}, status=400)

    sku, asin = filters.cleaned_data["sku"], filters.cleaned_data["asin"]
    lines = with_sales_asin(OrderLine.objects.filter(sku=sku)).filter(Q(sales_asin=asin) | Q(asin=asin))
    if query := filters.cleaned_data["q"]:
        identifier = sales_search_identifier(query, lines)
        lines = lines.filter(sales_line_match(query, identifier))
    return JsonResponse(_daily_sales(lines, days=days, today=end))


@factory_required
@require_GET
def product_group_sales(request, pk):
    group = get_object_or_404(ProductGroup, pk=pk)
    variants = list(group.variants.select_related("group").order_by("sku", "pk"))
    variant_key = request.GET.get("variant", "")
    variant = next((item for item in variants if str(item.pk) == variant_key), None)
    if variant_key and variant is None:
        raise Http404

    period_key = request.GET.get("days", "")
    days = int(period_key) if period_key.isascii() and period_key.isdecimal() and len(period_key) <= 3 else 0
    if not 1 <= days <= MAX_REPORT_DAYS:
        days = DEFAULT_PERIOD
    preset = request.GET.get("use_days") == "1"
    date_form = ReportDateRangeForm({} if preset else request.GET)
    sales = None
    if date_form.is_valid():
        if window := date_form.window:
            start, end = window
            sales = daily_sales(group.pk, variant.pk if variant else None, days=(end.date() - start.date()).days,
                                today=end.date() - timedelta(days=1))
        else:
            sales = daily_sales(group.pk, variant.pk if variant else None, days=days)
    return render(request, "factory/product_group_sales.html", {
        "group": group, "variants": variants, "variant": variant,
        "periods": PERIODS, "sales": sales, "days": days, "date_form": date_form,
        "available": variant.available_stock if variant else sum({item.stock_owner.pk: item.available_stock for item in variants}.values()),
    })
