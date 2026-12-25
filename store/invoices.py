from decimal import Decimal

from django.conf import settings
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import customer_required, finance_required
from .models import Order
from .settlements import SETTLEMENT_WINDOW, with_shipped_at


def _invoice(request, pk, *, own_account):
    orders = with_shipped_at(Order.objects.filter(status__in=(Order.Status.TRANSIT, Order.Status.CLOSED))).filter(
        shipped_at__isnull=False,
    ).select_related("customer", "delivery_receipt").prefetch_related("lines")
    if own_account:
        orders = orders.filter(customer=request.user)
    order = get_object_or_404(orders, pk=pk)
    billing = getattr(order.customer, "customerbillingprofile", None)
    lines = [{
        "line": line, "counts": line.cases_and_loose_units,
        "total_weight": sum((Decimal(weight) for weight in line.case_weights), Decimal("0.000")) if line.case_weights else None,
    } for line in order.lines.all()]
    return render(request, "store/invoice.html", {
        "order": order, "lines": lines, "billing": billing, "remit_to": settings.ERP_STATEMENT_REMIT_TO,
        "delivery_receipt": getattr(order, "delivery_receipt", None),
        "due": order.shipped_at + SETTLEMENT_WINDOW,
        "cases": sum(row["counts"][0] for row in lines), "loose": sum(row["counts"][1] for row in lines),
        "weighed_lbs": sum((row["total_weight"] or Decimal("0.000") for row in lines), Decimal("0.000")),
        "back_route": "shop:order_detail" if own_account else "finance:order_detail",
        "show_product_codes": not own_account, "amount_heading_columns": 5 if not own_account else 4,
    })


@customer_required
@require_GET
@never_cache
def customer_invoice(request, pk):
    return _invoice(request, pk, own_account=True)


@finance_required
@require_GET
@never_cache
def finance_invoice(request, pk):
    return _invoice(request, pk, own_account=False)
