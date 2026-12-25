from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django.db.models import F, Prefetch, Q

from .models import Currency, Order, OrderDeliveryReceipt, OrderLine
from .settlements import SETTLEMENT_WINDOW, unsettled_orders, with_shipped_at


def statement_currency(data):
    # Bookmarks and saved forms may still send the former currency field.
    if data.get("currency") not in (None, "", Currency.USD):
        raise ValidationError(_("仅支持美元（USD）。"))
    return Currency.USD


def receivables(now, *, due_only=False, currency=Currency.USD):
    rows = unsettled_orders()
    if due_only:
        rows = rows.filter(shipped_at__lte=now - SETTLEMENT_WINDOW)
    if currency:
        rows = rows.filter(currency=currency)
    return rows.order_by(F("shipped_at").asc(nulls_last=True), "pk")


def closed_orders(start, end, *, currency=Currency.USD):
    rows = Order.objects.filter(status=Order.Status.CLOSED, closed_at__gte=start, closed_at__lt=end)
    if currency:
        rows = rows.filter(currency=currency)
    return rows.order_by("-closed_at", "-pk")


def detail_orders(*, include_delivery_cancelled=False):
    scope = Q(status__in=(Order.Status.CLOSED, Order.Status.TRANSIT))
    if include_delivery_cancelled:
        scope |= Q(status=Order.Status.CANCELLED, delivery_receipt__outcome=OrderDeliveryReceipt.Outcome.CANCELLED)
    return with_shipped_at(Order.objects.filter(scope)).prefetch_related(
        Prefetch("lines", queryset=OrderLine.objects.select_related("product__group__category")),
    )
