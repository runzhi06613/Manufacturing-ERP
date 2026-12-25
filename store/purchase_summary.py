from datetime import timedelta
from decimal import Decimal
from itertools import chain

from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import customer_required
from .models import Currency, Order, OrderLine
from .order_exports import usd_column
from .report_dates import BEIJING, REPORT_PERIODS, ReportDateRangeForm, date_window
from .xlsx_exports import xlsx_workbook_download


_PURCHASE_PERIODS = ("7d", "30d")


def _summarize_purchases(lines):
    zero_amount = Decimal("0.00")
    total_quantity = 0
    total_amount = zero_amount
    products = {}
    for group_id, product_id, name, sku, asin, variant_label, quantity, unit_price, weighed_subtotal in lines.iterator():
        # The newest completed line supplies the labels; stable IDs keep earlier purchases grouped.
        product = products.setdefault(group_id, {
            "name": name, "quantity": 0, "amount": zero_amount, "variants": {},
        })
        variant = product["variants"].setdefault(product_id, {
            "sku": sku, "asin": asin, "variant_label": variant_label, "quantity": 0, "amount": zero_amount,
        })
        amount = weighed_subtotal if weighed_subtotal is not None else unit_price * quantity
        variant["quantity"] += quantity
        variant["amount"] += amount
        product["quantity"] += quantity
        product["amount"] += amount
        total_quantity += quantity
        total_amount += amount

    rows = sorted(products.values(), key=lambda product: product["name"].casefold())
    for product in rows:
        product["variants"] = sorted(product["variants"].values(), key=lambda variant: variant["sku"])
    return rows, total_quantity, total_amount


def _export_purchases(products, total_quantity, total_amount, start, end):
    quantity_and_amount = ((_("购买数量"), 18), usd_column(_("金额合计")))
    product_columns = ((_("商品"), 28), *quantity_and_amount)
    variant_columns = (
        (_("商品"), 28), (_("商品规格"), 26), *quantity_and_amount,
    )
    product_rows = ((product["name"], product["quantity"], product["amount"]) for product in products)
    variant_rows = (
        (product["name"], variant["variant_label"] or _("单规格"),
         variant["quantity"], variant["amount"])
        for product in products for variant in product["variants"]
    )
    sheets = (
        (_("按商品汇总"), product_columns, chain(product_rows, ((_("合计"), total_quantity, total_amount),))),
        (_("规格明细"), variant_columns, variant_rows),
    )
    return xlsx_workbook_download(sheets, filename=f"purchase-summary-{start}_{end}.xlsx")


@customer_required
@require_GET
@never_cache
def purchase_summary(request):
    selected_period = request.GET.get("period")
    if selected_period not in _PURCHASE_PERIODS:
        selected_period = "all"

    today = timezone.localdate(timezone=BEIJING)
    date_form = ReportDateRangeForm(request.GET, today=today)
    window = date_form.window
    if window or date_form.errors:
        selected_period = "custom"
    elif selected_period in _PURCHASE_PERIODS:
        start_offset, end_offset = REPORT_PERIODS[selected_period][1]
        start = today + timedelta(days=start_offset)
        end = today + timedelta(days=end_offset - 1)
        window = date_window(start, end)
        date_form = ReportDateRangeForm(initial={"start_date": start, "end_date": end}, today=today)

    export = request.GET.get("export") == "xlsx"
    if export and window is None and not date_form.errors:
        date_form.add_error(None, _("请选择开始日期和结束日期。"))

    lines = OrderLine.objects.filter(order__customer=request.user, order__status=Order.Status.CLOSED)
    report_start = report_end = None
    if window:
        start, end = window
        lines = lines.filter(order__closed_at__gte=start, order__closed_at__lt=end)
        report_start = start.date()
        report_end = end.date() - timedelta(days=1)
    if date_form.errors:
        lines = lines.none()

    lines = lines.order_by("-order__closed_at", "-order_id", "-pk").values_list(
        "product__group_id", "product_id", "name", "sku", "asin", "variant_label", "quantity", "unit_price", "weighed_subtotal",
    )
    rows, total_quantity, total_amount = _summarize_purchases(lines)
    if export and window:
        return _export_purchases(rows, total_quantity, total_amount, report_start, report_end)

    return render(request, "shop/purchase_summary.html", {
        "products": rows,
        "total_quantity": total_quantity,
        "total_amount": total_amount,
        "total_amounts": {Currency.USD: total_amount},
        "date_form": date_form,
        "selected_period": selected_period,
        "report_start": report_start,
        "report_end": report_end,
    })
