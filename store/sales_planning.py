from calendar import monthrange
from datetime import timedelta

from django.db.models import Sum
from django.utils import timezone

from .models import IncomingStock, Order, OrderLine, Product
from .report_dates import BEIJING, date_window
from .sales_trend import with_sales_asin


LOOKBACK_DAYS = 30
MAX_COMPARE_SKUS = 6


def forecast_window(today):
    start = today.replace(day=monthrange(today.year, today.month)[1]) + timedelta(days=1)
    end = start.replace(day=monthrange(start.year, start.month)[1])
    return start, end


def _round_up_units(units, days):
    return (units * days + LOOKBACK_DAYS - 1) // LOOKBACK_DAYS


def sku_forecasts(codes, *, now=None):
    now = now or timezone.now()
    today = timezone.localtime(now, BEIJING).date()
    next_start, next_end = forecast_window(today)
    history_start = today - timedelta(days=LOOKBACK_DAYS)
    history_end = today - timedelta(days=1)
    history_bounds = date_window(history_start, history_end)
    _, inbound_end = date_window(today, next_end)
    next_days = (next_end - next_start).days + 1
    remaining_days = (next_start - today).days

    products = {
        (product.sku, product.asin): product
        for product in Product.objects.filter(sku__in={sku for sku, _ in codes}).select_related("group")
    }
    product_ids = [product.pk for code, product in products.items() if code in codes]
    sales = {
        (row["sku"], row["sales_asin"]): row["units"]
        for row in with_sales_asin(OrderLine.objects.filter(
            product_id__in=product_ids, order__status=Order.Status.CLOSED,
            order__closed_at__gte=history_bounds[0], order__closed_at__lt=history_bounds[1],
        )).values("sku", "sales_asin").annotate(units=Sum("quantity"))
    }
    incoming = {
        row["product_id"]: row["units"]
        for row in IncomingStock.objects.filter(
            product_id__in=product_ids, received_at__isnull=True,
            expected_at__gte=now, expected_at__lt=inbound_end,
        ).values("product_id").annotate(units=Sum("quantity"))
    }

    forecasts = {}
    for code in codes:
        product = products.get(code)
        if product is None:
            continue
        sold = sales.get(code, 0)
        expected = _round_up_units(sold, next_days)
        remaining = _round_up_units(sold, remaining_days)
        available = product.available_stock
        inbound = incoming.get(product.pk, 0)
        forecasts[code] = {
            "baseline_units": sold, "expected_units": expected, "remaining_units": remaining,
            "available_units": available, "inbound_units": inbound,
            "restock_units": max(0, expected + remaining - available - inbound),
        }
    return {"history_start": history_start, "history_end": history_end, "month_start": next_start,
            "month_end": next_end, "by_variant": forecasts}
