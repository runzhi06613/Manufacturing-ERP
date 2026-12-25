from datetime import timedelta
from math import ceil

from django.core.paginator import Paginator
from django.db.models import Count, F, Max, Min, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import factory_required
from .models import Order, OrderEvent
from .reminder_watch import watched_ids


SETTLEMENT_WINDOW = timedelta(days=15)


def with_shipped_at(orders):
    shipment = OrderEvent.objects.filter(
        order_id=OuterRef("pk"), kind=OrderEvent.Kind.TRANSIT,
    ).order_by("-pk").values("created_at")
    return orders.annotate(shipped_at=Subquery(shipment[:1]))


def unsettled_orders():
    return with_shipped_at(Order.objects.filter(status=Order.Status.TRANSIT))


def overdue_count(now):
    return unsettled_orders().filter(shipped_at__lte=now - SETTLEMENT_WINDOW).count()


def order_settlement(shipped_at, now):
    if shipped_at is None:
        return {"state": "unknown"}

    deadline = shipped_at + SETTLEMENT_WINDOW
    if deadline <= now:
        return {"state": "due", "deadline": deadline}

    seconds = ceil((deadline - now).total_seconds())
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    clock = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    remaining = _("%(days)s 天 %(clock)s") % {"days": days, "clock": clock} if days else clock
    return {"state": "waiting", "deadline": deadline, "remaining": remaining}


@factory_required
@require_GET
def board(request):
    now = timezone.now()
    cutoff = now - SETTLEMENT_WINDOW
    orders = unsettled_orders().select_related("customer")
    due_only = request.GET.get("due") == "1"
    if due_only:
        orders = orders.filter(shipped_at__lte=cutoff)
    orders = orders.order_by(F("shipped_at").asc(nulls_last=True), "pk")
    page = Paginator(orders, 24).get_page(request.GET.get("page"))
    for order in page:
        order.settlement = order_settlement(order.shipped_at, now)
    return render(request, "factory/settlements.html", {
        "page": page, "due_only": due_only,
    })


@factory_required
@require_GET
@never_cache
def reminders(request):
    now = timezone.now()
    cutoff = now - SETTLEMENT_WINDOW
    counts = unsettled_orders().aggregate(
        due=Count("pk", filter=Q(shipped_at__lte=cutoff)),
        latest_due_shipment=Max("shipped_at", filter=Q(shipped_at__lte=cutoff)),
        next_shipment=Min("shipped_at", filter=Q(shipped_at__gt=cutoff)),
    )
    next_shipment = counts["next_shipment"]
    latest_due = counts["latest_due_shipment"]
    watched = Order.objects.filter(pk__in=watched_ids(request.GET.get("watch", ""))).values_list("pk", "status")
    return JsonResponse({
        "watched": {str(pk): {"active": status == Order.Status.TRANSIT} for pk, status in watched},
        "due_count": counts["due"],
        "server_now": now.isoformat(),
        "latest_due_at": (latest_due + SETTLEMENT_WINDOW).isoformat() if latest_due else None,
        "next_at": (next_shipment + SETTLEMENT_WINDOW).isoformat() if next_shipment else None,
    })
