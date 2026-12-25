"""Two fallback discounts. Never rewrite negotiated customer prices or accepted orders."""
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from .access import admin_required
from .audit import record, snapshot
from .customer_catalog import customer_catalog
from .models import CustomerDiscount, Product, ProductGroup

BASIS = ("sku", "price", "currency", "cost_price", "price_per_pound", "sold_by_case", "discount_kind", "discount_value")
SALT = "store.discount.rate.v2"


def rate_from_percent(percent):
    """Return tenths paid from an existing percentage off, without float conversion."""
    return (Decimal(100) - Decimal(percent)) / 10


def percent_from_rate(rate):
    """Store percentage off, retaining the existing sales and checkout arithmetic."""
    return (Decimal(100) - Decimal(rate) * 10).quantize(Decimal("0.01"))


def _read_rate(post):
    if any(key in post for key in ("discount_kind", "discount_value", "percent")) or len(post.getlist("rate")) != 1:
        raise ValidationError(_("请填写折数，范围为 0 到 10，最多三位小数。"))
    try:
        rate = forms.DecimalField(min_value=0, max_value=10, max_digits=5, decimal_places=3).clean(post["rate"])
    except ValidationError:
        raise ValidationError(_("请填写折数，范围为 0 到 10，最多三位小数。")) from None
    return percent_from_rate(rate)


def _display_rate(percent):
    return format(rate_from_percent(percent), ".3f").rstrip("0").rstrip(".")


def _product_state(item):
    return ["product", item.pk, snapshot(item, BASIS)]


def _account_state(account):
    value = CustomerDiscount.objects.filter(customer=account).values_list("percent", flat=True).first()
    return ["customer", account.pk, account.username, account.first_name, str(value or 0)]


def product_discount_context(item):
    return {
        "discount_ticket": signing.dumps(_product_state(item), salt=SALT),
        "discount_rate": "" if item.discount_kind == "amount" else _display_rate(item.discount_value),
        "discount_base_cents": int(item.price * 100),
    }


def customer_discount_context(account):
    state = _account_state(account)
    return {"discount_ticket": signing.dumps(state, salt=SALT), "discount_rate": _display_rate(state[-1])}


def _check(request, state):
    try:
        if signing.loads(request.POST.get("ticket", ""), salt=SALT, max_age=3600) == state:
            return
    except signing.BadSignature:
        pass
    raise ValidationError(_("价格或账号资料已改变，请核对后重新设置折扣。"))


@admin_required
@require_POST
def product_discount(request, pk):
    try:
        with transaction.atomic():
            group_id = get_object_or_404(Product.objects.values_list("group_id", flat=True), pk=pk)
            group = get_object_or_404(ProductGroup.objects.select_for_update(), pk=group_id, deleted_at=None)
            product = get_object_or_404(group.variants.select_for_update(), pk=pk)
            _check(request, _product_state(product))
            before = snapshot(product, BASIS)
            product.discount_value = _read_rate(request.POST)
            product.discount_kind = Product.DiscountKind.PERCENT if product.discount_value else Product.DiscountKind.NONE
            final = product.discounted_price
            if product.discount_kind and product.cost_price is not None and final < product.cost_price:
                raise ValidationError(_("折后单价低于成本价，请调整折扣。"))
            product.save(update_fields=("discount_kind", "discount_value"))
            record(request.user, "update", product, before, snapshot(product, BASIS))
        messages.success(request, _("单品折扣已保存。"))
    except ValidationError as error:
        messages.error(request, error.messages[0])
    return redirect("factory:product_detail", pk=pk)


@admin_required
@require_POST
def customer_discount(request, pk):
    from .factory import _customer_accounts
    try:
        with transaction.atomic():
            account = get_object_or_404(_customer_accounts().select_for_update(of=("self",)), pk=pk)
            before = _account_state(account)
            _check(request, before)
            percentage = _read_rate(request.POST)
            if percentage:
                CustomerDiscount.objects.update_or_create(customer=account, defaults={"percent": percentage})
                at_loss = customer_catalog(account).filter(
                    cost_price__isnull=False, account_rate__isnull=True, customer_price__lt=F("cost_price"),
                ).values_list("sku", flat=True).first()
                if at_loss:
                    raise ValidationError(_("SKU %(sku)s 折后低于成本价，请先调整专属价或提高折数。"),
                                          params={"sku": at_loss})
            else:
                CustomerDiscount.objects.filter(customer=account).delete()
            record(request.user, "update", account, {"default_discount_percent": before[-1]},
                   {"default_discount_percent": str(percentage)})
        messages.success(request, _("客户默认折扣已保存。"))
    except ValidationError as error:
        messages.error(request, error.messages[0])
    return redirect("factory:customer_detail", pk=pk)
