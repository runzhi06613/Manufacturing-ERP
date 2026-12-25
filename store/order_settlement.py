"""Warehouse-only amount review. Never change fulfillment or book money just by saving a proposal."""
from decimal import Decimal, localcontext, ROUND_HALF_UP

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required, is_factory
from .audit import record, snapshot
from .models import Order, OrderLine
from .order_tax import CENT, ZERO, _allocate
from .services import FULFILLMENT_CLOSE_WINDOW, transition_order


FIELDS = ("settlement_rate", "settlement_payable", "settlement_paid", "settlement_revision")
AUDIT = (*FIELDS, "total", "tax_amount", "discount_amount", "warehouse_revision", "status")


def can_adjust(order):
    if order.status in (Order.Status.PENDING, Order.Status.DISPATCHED):
        return True
    if order.status != Order.Status.TRANSIT or order.fulfillment_closed_at:
        return False
    deadline = order.fulfillment_close_due_at
    if not deadline:
        shipped = order.events.filter(kind="transit").order_by("-pk").first()
        if not shipped:
            return False
        deadline = shipped.created_at + FULFILLMENT_CLOSE_WINDOW
    return timezone.now() < deadline


class PaymentForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    state = forms.CharField(widget=forms.HiddenInput)
    due = forms.DecimalField(decimal_places=2, max_digits=24, widget=forms.HiddenInput)
    rate = forms.DecimalField(label=_("折扣（折）"), min_value=0, max_value=10, decimal_places=3, max_digits=5,
                              help_text=_("8.5 折收取原价的 85%，10 折为原价，0 折为全免。"),
                              widget=forms.NumberInput(attrs={"inputmode": "decimal", "step": "0.001"}))
    acknowledge = forms.BooleanField(label=_("已核对实收金额，结单时差额全部作为折扣，不再挂账。"))


@transaction.atomic
def save_payment(actor, pk, *, revision, state, due, rate, close=False):
    if not is_factory(actor):
        raise PermissionDenied
    order = get_object_or_404(Order.objects.select_for_update(), pk=pk)
    if not can_adjust(order) or order.warehouse_revision != revision or state != order.status or due != order.total:
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))
    rate = PaymentForm.base_fields["rate"].clean(rate)
    if close and order.status != Order.Status.TRANSIT:
        raise ValidationError(_("发货后才可确认收款并结单。"))
    before = snapshot(order, AUDIT)
    order.warehouse_revision += 1
    order.settlement_rate = rate
    order.update_payment_preview(reviewed=True)
    order.save(update_fields=(*FIELDS, "warehouse_revision"))
    record(actor, "update", order, before, snapshot(order, AUDIT))
    if close:
        return transition_order(actor, pk, "close", revision=order.warehouse_revision)
    return order


def _payment_parts(order, lines):
    """The interactive preview uses the same cent balances as this locked posting."""
    with localcontext() as ctx:
        ctx.prec = 60
        base = [line.subtotal for line in lines]
        shares = [line.discount_share for line in lines]
        if None in shares:
            shares = list(_allocate(order.discount_amount, base))
        taxes = [line.tax_amount or ZERO for line in lines]
        gross = [amount - discount + tax for amount, discount, tax in zip(base, shares, taxes)]
        if (not lines or sum(gross) != order.total or sum(taxes) != order.tax_amount
                or sum(shares) != order.discount_amount or any(b < a for a, b in zip(taxes, gross))):
            raise ValidationError(_("原发货金额与商品明细不符，请核对后再办理。"))
        return base, gross, taxes


def finalize_payment(actor, order):
    """Called once, under the same order lock as closing. Use the original tax and price snapshots."""
    if order.settlement_paid is None:
        return
    if not order.active_settlement:
        raise ValidationError(_("订单已变更，请核对重算后的实收金额再结单。"))
    if not ZERO <= order.settlement_paid <= order.total:
        raise ValidationError(_("实际收款须在零与应付款之间。"))
    if not order.settlement_discount:
        return
    before = snapshot(order, AUDIT)
    lines = list(OrderLine.objects.select_for_update().filter(order=order).order_by("product_id"))
    with localcontext() as ctx:
        ctx.prec = 60
        base, gross, taxes = _payment_parts(order, lines)
        # Allocate the gross payment in cents and retain the tax proportion of each line.
        for line, amount, tax, paid in zip(lines, gross, taxes, _allocate(order.settlement_paid, gross)):
            line.tax_amount = (paid * tax / amount).quantize(CENT, rounding=ROUND_HALF_UP) if amount else ZERO
            line.discount_share = line.subtotal - (paid - line.tax_amount)
        order.tax_amount = sum(line.tax_amount for line in lines)
        order.discount_amount = sum(line.discount_share for line in lines)
        order.total = order.settlement_paid
        if sum(base) - order.discount_amount + order.tax_amount != order.total:
            raise ValidationError(_("原发货金额与商品明细不符，请核对后再办理。"))
    OrderLine.objects.bulk_update(lines, ("tax_amount", "discount_share"))
    order.save(update_fields=("total", "tax_amount", "discount_amount"))
    record(actor, "update", order, before, snapshot(order, AUDIT))


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def payment(request, pk):
    order = get_object_or_404(Order.objects.select_related("customer"), pk=pk)
    if not can_adjust(order):
        messages.error(request, _("订单已关闭或取消，不能修改折扣。"))
        return redirect("factory:order_detail", pk=pk)
    form = PaymentForm(request.POST if request.method == "POST" else None, initial={
        "revision": order.warehouse_revision, "state": order.status, "due": order.total,
        "rate": format(order.settlement_rate.normalize(), "f") if order.proposed_rate is not None else None,
    })
    if form.is_valid():
        try:
            data = form.cleaned_data.copy()
            data.pop("acknowledge")
            close = request.POST.get("action") == "close"
            save_payment(request.user, pk, close=close, **data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, _("已按实收结清。") if close else _("已保存折扣，确认结单时按实收结清。"))
            return redirect("factory:order_detail", pk=pk)
    parts = []
    try:
        _base, gross, taxes = _payment_parts(order, list(order.lines.order_by("product_id")))
        parts = [[str(int(amount * 100)), str(int(tax * 100))] for amount, tax in zip(gross, taxes)]
    except ValidationError as error:
        # The page may have been opened concurrently with a change. Do not post stale line amounts.
        messages.error(request, error.messages[0])
        return redirect("factory:order_detail", pk=pk)
    return render(request, "factory/order_payment.html", {"order": order, "form": form, "payment_parts": parts})
