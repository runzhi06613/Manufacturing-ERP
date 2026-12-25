from datetime import datetime, time, timedelta

from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Order, OrderEvent
from .report_dates import BEIJING


ORDER_HISTORY_DAYS = 365


def awaiting_reshipment():
    reversal = OrderEvent.objects.filter(order_id=OuterRef("pk"), kind=OrderEvent.Kind.UNSHIP)
    return Q(status=Order.Status.PENDING) & Q(Exists(reversal))


def with_cancelled_at(orders):
    cancellation = OrderEvent.objects.filter(
        order_id=OuterRef("pk"), kind=OrderEvent.Kind.CANCELLED,
    ).order_by().values("created_at")
    return orders.annotate(cancelled_at=Subquery(cancellation[:1]))


def order_history_cutoff():
    first_day = timezone.localdate(timezone=BEIJING) - timedelta(days=ORDER_HISTORY_DAYS - 1)
    return datetime.combine(first_day, time.min, BEIJING)


def visible_order_history(orders, *, archived=False):
    cutoff = order_history_cutoff()
    orders = with_cancelled_at(orders).alias(history_cancelled_at=Coalesce("cancelled_at", "created_at"))
    older_terminal_orders = (
        Q(status=Order.Status.CLOSED, closed_at__lt=cutoff)
        | Q(status=Order.Status.CANCELLED, history_cancelled_at__lt=cutoff)
    )
    return orders.filter(older_terminal_orders) if archived else orders.exclude(older_terminal_orders)


def is_archived_order(order):
    if order.status == Order.Status.CLOSED:
        return order.closed_at < order_history_cutoff()
    if order.status == Order.Status.CANCELLED:
        return (order.cancelled_at or order.created_at) < order_history_cutoff()
    return False
