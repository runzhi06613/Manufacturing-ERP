from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from itertools import groupby

from django.db.models import Prefetch, Q
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import finance_required
from .models import Order, OrderLine
from .monthly_statements import StatementForm
from .order_exports import usd_column
from .order_tax import CATEGORIES
from .report_dates import BEIJING, date_window
from .settlements import with_shipped_at
from .xlsx_exports import xlsx_workbook_download


ZERO = Decimal("0.00")


def _sales_amounts(order):
    gross = {key: ZERO for key in CATEGORIES}
    lines = list(order.lines.all())
    if all(line.discount_share is not None for line in lines):
        for line in lines:
            gross[line.taxable] += line.subtotal - line.discount_share
        return tuple(gross.values())

    # Legacy orders have no per-line discount allocation.
    for line in lines:
        gross[line.taxable] += line.subtotal

    remaining_discount = order.discount_amount
    remaining_gross = sum(gross.values())
    net = []
    with localcontext() as context:
        context.prec = 60
        # Allocate from the remaining discount so each row reconciles to the penny.
        for amount in gross.values():
            discount = (remaining_discount * amount / remaining_gross).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP,
            ) if remaining_gross else ZERO
            net.append(amount - discount)
            remaining_discount -= discount
            remaining_gross -= amount
    return tuple(net)


def _group_sales(orders, start, end):
    groups = []
    for _, grouped in groupby(orders, key=lambda order: (order.customer_id, order.currency)):
        period_orders = list(grouped)
        rows = [
            {
                "order": order, "shipped": timezone.localtime(order.shipped_at, BEIJING),
                "amounts": _sales_amounts(order), "total": order.total,
            }
            for order in period_orders if order.shipped_at and start <= order.shipped_at < end
        ]
        # Payment follows finance confirmation, independent of the shipment and fulfillment clocks.
        payments = [
            {"order": order, "paid_at": timezone.localtime(order.closed_at, BEIJING)}
            for order in period_orders if order.status == Order.Status.CLOSED and start <= order.closed_at < end
        ]
        order = period_orders[0]
        groups.append({
            "name": order.customer.first_name or order.customer.username, "customer_id": order.customer_id,
            "account": order.customer.username, "currency": order.currency, "rows": rows,
            "amounts": [sum((row["amounts"][index] for row in rows), ZERO) for index in range(len(CATEGORIES))],
            "tax": sum((row["order"].tax_amount for row in rows), ZERO),
            "payments": payments,
            "paid": sum((row["order"].total for row in payments), ZERO),
            "paid_tax": sum((row["order"].tax_amount for row in payments), ZERO),
            "total": sum((row["total"] for row in rows), ZERO),
        })
    totals = {}
    for group in groups:
        total = totals.setdefault(group["currency"], {
            "amounts": [ZERO] * len(CATEGORIES), "total": ZERO, "tax": ZERO, "paid": ZERO, "paid_tax": ZERO,
        })
        for index, amount in enumerate(group["amounts"]):
            total["amounts"][index] += amount
        for key in ("total", "tax", "paid", "paid_tax"):
            total[key] += group[key]
    return groups, totals


def _xlsx(month, groups, totals):
    balance_cols = (
        usd_column("NONTAXABLE / " + str(_("非应税金额")), 38),
        usd_column("TAXABLE / " + str(_("应税金额")), 34),
        usd_column(_("税类待确认金额"), 30),
        usd_column("TAX / " + str(_("销售税"))),
        usd_column("TOTAL / " + str(_("销售总额")), 32),
    )
    payment_cols = [usd_column(_("实收总额")), usd_column(_("实收税金"))]
    summary_cols = [(_("客户"), 30), (_("币种"), 12), *balance_cols, *payment_cols]
    detail_cols = [(_("客户"), 30), (_("币种"), 12), (_("订单号"), 18), (_("实际发货时间"), 24), *balance_cols]
    def summary_rows():
        for group in groups:
            yield (group["name"], group["currency"], *group["amounts"], group["tax"],
                   group["total"], group["paid"], group["paid_tax"])
        for currency, bucket in totals.items():
            yield (_("合计"), currency, *bucket["amounts"], bucket["tax"], bucket["total"], bucket["paid"], bucket["paid_tax"])
    details = (
        (group["name"], group["currency"], row["order"].number, row["shipped"].replace(tzinfo=None),
         *row["amounts"], row["order"].tax_amount, row["total"])
        for group in groups for row in group["rows"]
    )
    paid_cols = [(_("客户"), 30), (_("币种"), 12), (_("订单号"), 18), (_("确认收款时间"), 24), *payment_cols]
    payments = (
        (group["name"], group["currency"], row["order"].number, row["paid_at"].replace(tzinfo=None),
         row["order"].total, row["order"].tax_amount)
        for group in groups for row in group["payments"]
    )
    return xlsx_workbook_download(((_("客户销售汇总"), summary_cols, summary_rows()),
                                   (_("出货单明细"), detail_cols, details),
                                   (_("收款明细"), paid_cols, payments)),
                                  filename=f"sales-report-{month:%Y-%m}.xlsx")


@finance_required
@require_GET
@never_cache
def sales_report(request):
    today = timezone.localdate(timezone=BEIJING)
    data = request.GET.copy()
    data.setdefault("month", today.strftime("%Y-%m"))
    form = StatementForm(data, today=today)
    form.fields["month"].label = _("统计月份")
    form.fields["customer"].queryset = form.fields["customer"].queryset.model.objects.filter(
        store_orders__status__in=(Order.Status.TRANSIT, Order.Status.CLOSED),
    ).distinct().order_by("username")
    groups, totals = [], {}
    if form.is_valid():
        month = form.cleaned_data["month"]
        start, end = date_window(month, (month + timedelta(days=32)).replace(day=1) - timedelta(days=1))
        orders = with_shipped_at(Order.objects.filter(status__in=(Order.Status.TRANSIT, Order.Status.CLOSED)))
        orders = orders.filter(
            Q(shipped_at__gte=start, shipped_at__lt=end)
            | Q(status=Order.Status.CLOSED, closed_at__gte=start, closed_at__lt=end)
        )
        if customer := form.cleaned_data["customer"]:
            orders = orders.filter(customer=customer)
        orders = orders.filter(currency=form.cleaned_data["currency"])
        orders = orders.select_related("customer").prefetch_related(Prefetch(
            "lines", queryset=OrderLine.objects.only("order_id", "taxable", "discount_share", "quantity", "unit_price", "weighed_subtotal"),
        )).order_by("customer_id", "currency", "shipped_at", "pk")
        groups, totals = _group_sales(orders, start, end)
        if request.GET.get("export") == "xlsx":
            return _xlsx(month, groups, totals)
    return render(request, "finance/sales_report.html", {"form": form, "groups": groups, "totals": totals})
