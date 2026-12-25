"""Reassign an unshipped order only after a customer-specific, signed price preview."""
from decimal import Decimal
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP, factory_required, is_customer
from .audit import record
from .customer_catalog import customer_catalog
from .customer_identity import CustomerChoice
from .models import Order, OrderLine, TransferredCheckout
from .order_edits import can_edit_order
from .order_tax import calculate_tax
from .services import _lock_sales_products

User = get_user_model()
SALT = "store.pending.customer.change"
PRIVATE = ("delivery_contact", "delivery_phone", "delivery_address", "delivery_note", "warehouse_note", "finance_note")


class TransferForm(forms.Form):
    target = CustomerChoice(label=gettext_lazy("新客户"), queryset=User.objects.none())
    revision = forms.IntegerField(widget=forms.HiddenInput, min_value=0)

    def __init__(self, order, data=None):
        super().__init__(data, initial={"revision": order.warehouse_revision})
        self.fields["target"].queryset = User.objects.filter(
            groups__name=CUSTOMER_GROUP, is_active=True, is_superuser=False,
        ).exclude(groups__name__in=(FINANCE_GROUP, WAREHOUSE_GROUP)).exclude(pk=order.customer_id).order_by("username")


def _audit(order, lines):
    return {"customer": order.customer_id, "login": order.customer.username, "name": order.customer.first_name,
            "revision": order.warehouse_revision, "discount": str(order.discount_amount),
            "tax": str(order.tax_amount), "total": str(order.total),
            "prices": [[line.pk, line.sku, line.quantity, str(line.unit_price)] for line in lines]}


@transaction.atomic
def _review(request, pk, data):
    order = get_object_or_404(Order.objects.select_for_update(), pk=pk)
    if not can_edit_order(order) or order.shipment_splits.exists() or order.warehouse_revision != data["revision"]:
        raise ValidationError(_("此单已变更、拆发或出库，不能更换客户。"))
    customers = {u.pk: u for u in User.objects.select_for_update().filter(
        pk__in=(order.customer_id, data["target"].pk)).order_by("pk")}
    new = customers.get(data["target"].pk)
    if not new or not is_customer(new) or new.pk == order.customer_id:
        raise ValidationError(_("请选择其他有效客户。"))
    order.customer = customers[order.customer_id]
    lines = list(order.lines.order_by("pk"))
    ids = {line.product_id for line in lines}
    products = _lock_sales_products(ids, include_groups=True)
    prices = dict(customer_catalog(new).filter(pk__in=ids).values_list("pk", "customer_price"))
    if not lines or prices.keys() != ids:
        raise ValidationError(_("订单中有新客户不可购买的商品，请先核对商品权限。"))
    before = _audit(order, lines)
    for line in lines:
        product = products[line.product_id]
        if product.currency != order.currency or (product.max_order_quantity and line.quantity > product.max_order_quantity):
            raise ValidationError(_("商品币种或每单限购数量不符合要求。"))
        line.unit_price = prices[product.pk]
        line.warehouse_note = ""
        if line.price_per_pound:
            line.weighed_subtotal = line.weighted_amount(line.case_weights, line.quantity)
    order.customer = new
    order.discount_amount = Decimal("0.00")
    order.tax_amount = calculate_tax(lines)
    order.total = sum(line.subtotal for line in lines) + order.tax_amount
    Order._meta.get_field("total").run_validators(order.total)
    order.warehouse_revision += 1
    after = _audit(order, lines)
    payload = [pk, request.user.pk, before, after]
    if "confirm" not in request.POST:
        return {"new": new, "new_order": order, "lines": lines, "quote": signing.dumps(payload, salt=SALT)}
    try:
        reviewed = signing.loads(request.POST.get("quote", ""), salt=SALT, max_age=600)
    except signing.BadSignature:
        reviewed = None
    if reviewed != payload or (request.POST.get("login", "").strip() != new.username if "login" in request.POST else request.POST.get("confirm") != str(new.pk)):
        raise ValidationError(_("核对信息已变化、超时或账号不符，请重新预览。"))
    for key in PRIVATE:
        setattr(order, key, "")
    TransferredCheckout.objects.get_or_create(customer_id=before["customer"], token=order.checkout_token)
    order.checkout_token = uuid4()
    from .order_settlement import FIELDS
    for field in FIELDS:
        setattr(order, field, None)
    order.save(update_fields=(*PRIVATE, *FIELDS, "customer", "checkout_token", "warehouse_revision", "tax_amount", "total", "discount_amount"))
    OrderLine.objects.bulk_update(lines, ("unit_price", "warehouse_note", "weighed_subtotal", "tax_amount", "discount_share"))
    record(request.user, "update", order, before, after)
    return None


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def transfer(request, pk):
    order = get_object_or_404(Order.objects.select_related("customer"), pk=pk)
    form = TransferForm(order, request.POST if request.method == "POST" else None)
    context = {"order": order, "form": form}
    if form.is_valid():
        try:
            preview = _review(request, pk, form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if preview is None:
                messages.success(request, _("已更换客户，请核对收货信息。"))
                return redirect("factory:order_detail", pk=pk)
            context.update(preview)
    return render(request, "factory/order_transfer.html", context, status=409 if form.errors else 200)
