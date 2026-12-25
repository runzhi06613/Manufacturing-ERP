from decimal import Decimal
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .access import customer_required
from .shop_series import cart_projection, cart_variant_label
from .customer_catalog import customer_catalog
from .direct_checkout import QUOTE_MAX_AGE
from .models import MAX_ORDER_LINES, CartItem, Currency, Order
from .order_tax import calculate_tax, quote_taxes, snapshot_rates
from .services import checkout, purchase_identity, recent_cart_order, snapshot_item
from .shop import cart_item_reason, cart_page, cart_revision


QUOTE_SALT = "store.cart_checkout"
PRODUCT_ID = forms.IntegerField(min_value=1, max_value=2**63 - 1)



def _read_quote(request, field="quote"):
    value = request.POST.get(field, "")
    if not value or len(value) > 250_000:
        return None
    try:
        payload = signing.loads(value, salt=QUOTE_SALT, max_age=QUOTE_MAX_AGE)
    except signing.BadSignature:
        return None
    return payload if isinstance(payload, dict) and payload.get("buyer") == request.user.pk else None


def _review_page(request, ids, note, *, token=None, notice=None, status=200, revision=None):
    items = CartItem.objects.filter(customer=request.user)
    if revision is not None:
        items = list(items)
        if revision != cart_revision(request.user, items):
            raise ValidationError(_("购物车已变更，请重新核对。"), code="cart_changed")
        cart_items = [item for item in items if item.product_id in ids]
    else:
        cart_items = list(items.filter(product_id__in=ids))
    products = cart_projection(customer_catalog(request.user)).in_bulk(ids)
    if len(cart_items) != len(ids) or any(cart_item_reason(item, products.get(item.product_id)) for item in cart_items):
        raise ValidationError(_("部分所选商品已变更，请核对购物车中的数量和可购状态。"))
    currencies = {product.currency for product in products.values()}
    if currencies != {Currency.USD}:
        raise ValidationError(_("币种已更新，请刷新页面后重试。"))
    currency = Currency.USD
    rows = []
    lines = []
    for item in cart_items:
        product = products[item.product_id]
        line = snapshot_item(product, quantity=item.quantity, price=product.customer_price)
        lines.append(line)
        rows.append({"item": item, "product": product, "variant_label": cart_variant_label(product),
                     "line": line, "subtotal": line.subtotal})
    snapshot_rates(lines)
    tax_amount = calculate_tax(lines)
    subtotal = sum(line.subtotal for line in lines)
    token = str(token or uuid4())
    repeat_order = recent_cart_order(request.user, {item.product_id: item.quantity for item in cart_items})
    quote = signing.dumps({
        "reviewed_at": timezone.now().timestamp(),
        "buyer": request.user.pk,
        "tax": quote_taxes(lines),
        "repeat_of": repeat_order.pk if repeat_order else None,
        "cart_lines": [item.pk for item in cart_items],
        "token": token,
        "note": note,
        "currency": currency,
        "rows": [[row["product"].pk, row["item"].quantity, str(row["product"].customer_price),
                  purchase_identity(row["product"])] for row in rows],
    }, salt=QUOTE_SALT, compress=True)
    return render(request, "shop/cart_checkout.html", {
        "repeat_order": repeat_order,
        "rows": rows, "token": token, "quote": quote, "notice": notice, "delivery_note": note, "currency": currency,
        "subtotal": subtotal, "tax_amount": tax_amount, "total": subtotal + tax_amount,
    }, status=status)


@customer_required
@never_cache
@require_POST
def review(request):
    if "edit_quote" in request.POST:
        quote = _read_quote(request, "edit_quote")
        if quote:
            return cart_page(request, selected={row[0] for row in quote["rows"]}, delivery_note=quote["note"])
        return redirect("shop:cart")

    ids = set()
    note = ""
    try:
        selected = request.POST.getlist("selected")
        if not 1 <= len(selected) <= MAX_ORDER_LINES:
            raise ValidationError(_("请选择要结算的有货商品。"))
        ids = {PRODUCT_ID.clean(value) for value in selected}
        return _review_page(request, ids, note, revision=request.POST.get("cart_revision"))
    except ValidationError as error:
        messages.error(request, error.messages[0])
        if getattr(error, "code", None) == "cart_changed":
            return cart_page(request, selected=set(), status=409)
        return cart_page(request, selected=ids, delivery_note=note[:500], status=400)


@customer_required
@never_cache
@require_POST
def confirm(request):
    quote = _read_quote(request)
    if quote is None or not quote.get("currency") or request.headers.get("Idempotency-Key", quote["token"]) != quote["token"]:
        messages.error(request, _("订单核对已失效，请从购物车重新核对。"))
        return cart_page(request, status=400)
    items = {pk: (quantity, Decimal(price), quote["currency"]) for pk, quantity, price, identity in quote["rows"]}
    identities = {row[0]: tuple(row[3]) for row in quote["rows"]}
    try:
        repeat_of = quote.get("repeat_of") if request.POST.get("repeat_order") == "1" else None
        order = checkout(request.user, items, quote["token"], reviewed_products=identities, repeat_of=repeat_of,
                         reviewed_tax=quote.get("tax", {}), reviewed_at=quote.get("reviewed_at"),
                         reviewed_cart_lines=quote.get("cart_lines", ()), delivery_note=quote["note"])
    except ValidationError as error:
        notice = error.messages[0]
        if error.code in ("price_changed", "repeat_order"):
            if error.code == "repeat_order" and quote.get("repeat_of") and not repeat_of:
                notice = _("请先勾选确认。若已勾选，请刷新页面后重新核对。")
            try:
                return _review_page(request, items, quote["note"], token=quote["token"], notice=notice, status=409)
            except ValidationError as changed:
                notice = changed.messages[0]
        messages.error(request, notice)
        return cart_page(request, selected=items, delivery_note=quote["note"], status=409)
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({"order": order.number, "url": reverse("shop:receipt", args=[order.pk])})
    messages.success(request, _("订单已提交。"))
    return redirect("shop:order_detail", pk=order.pk)


@customer_required
@never_cache
@require_GET
def receipt(request, pk):
    order = get_object_or_404(Order, customer=request.user, pk=pk)
    return render(request, "shop/receipt.html", {"order": order})
