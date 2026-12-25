from django.db.models import BigIntegerField, Count, F, Prefetch, Q, Sum, Value
from django.db.models.functions import Greatest
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from .access import factory_required
from .inventory_alerts import STOCK_ALERT_FILTERS
from .models import IncomingStock, Order, OrderLine, Product, StockMovement


@factory_required
@require_GET
def workbench(request):
    now = timezone.now()
    incoming = IncomingStock.objects.filter(received_at__isnull=True)
    incoming_totals = incoming.aggregate(total=Count("pk"), due=Count("pk", filter=Q(expected_at__lte=now)))
    arrival_queue = incoming.select_related("product__group").order_by("expected_at", "pk")[:4]

    stock = Product.objects.filter(group__deleted_at__isnull=True, stock_source_id__isnull=True).annotate(balance=F("stock") - F("reserved"))
    quantities = {"on_hand": "stock", "reserved": "reserved",
                  "available": Greatest(F("balance"), Value(0), output_field=BigIntegerField())}
    totals = stock.aggregate(
        **{f"piece_{name}": Sum(field, filter=Q(sold_by_case=False), default=0) for name, field in quantities.items()},
        **{f"case_{name}": Sum(field, filter=Q(sold_by_case=True), default=0) for name, field in quantities.items()},
        out=Count("pk", filter=STOCK_ALERT_FILTERS["out"]), low=Count("pk", filter=STOCK_ALERT_FILTERS["low"]),
    )
    stock_cases = {name: totals[f"case_{name}"] for name in quantities}
    stock_totals = {name: totals[f"piece_{name}"] for name in quantities}
    stock_totals.update(out=totals["out"], low=totals["low"])
    restock_queue = stock.filter(STOCK_ALERT_FILTERS["out"] | STOCK_ALERT_FILTERS["low"]).select_related(
        "group",
    ).order_by("balance", "group__name", "sku", "pk")[:4]

    pending = Order.Status.PENDING
    dispatched = Order.Status.DISPATCHED
    transit = Order.Status.TRANSIT
    orders = Order.objects.filter(status__in=(pending, dispatched, transit))
    outbound_totals = orders.aggregate(
        pending=Count("pk", filter=Q(status=pending)),
        dispatched=Count("pk", filter=Q(status=dispatched)),
        shipped=Count("pk", filter=Q(status=transit)),
    )
    shipping_queue = orders.filter(status__in=(pending, dispatched)).select_related("customer").prefetch_related(
        Prefetch("lines", queryset=OrderLine.objects.only("order_id", "quantity", "sold_by_case", "units_per_case")),
    ).order_by("created_at", "pk")[:4]
    for order in shipping_queue:
        # Use the order's saved pack sizes and exactly the same conversion as the picking sheet.
        order.cases = order.loose = 0
        for line in order.lines.all():
            cases, loose = line.cases_and_loose_units
            order.cases += cases
            order.loose += loose
    movements = StockMovement.objects.select_related("product", "actor", "order")[:6]

    return render(request, "factory/warehouse_workbench.html", {
        "incoming_totals": incoming_totals, "arrival_queue": arrival_queue, "arrival_now": now,
        "stock_totals": stock_totals, "stock_cases": stock_cases, "restock_queue": restock_queue,
        "outbound_totals": outbound_totals, "shipping_queue": shipping_queue,
        "recent_movements": movements,
    })
