from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .access import customer_required
from .models import MAX_QUANTITY, Currency, Product
from .services import checkout_direct


QUOTE_SALT = "store.direct_checkout"
QUOTE_MAX_AGE = 15 * 60


class DirectReviewForm(forms.Form):
    product = forms.IntegerField(min_value=1, max_value=9_223_372_036_854_775_807)
    quantity = forms.IntegerField(min_value=1, max_value=MAX_QUANTITY)


class SignedQuoteForm(DirectReviewForm):
    name = forms.CharField(max_length=160, strip=False)
    sku = forms.CharField(max_length=64, strip=False)
    asin = forms.CharField(max_length=10, strip=False, required=False)
    variant_label = forms.CharField(max_length=300, required=False, strip=False)
    price = forms.DecimalField(min_value=0, max_digits=12, decimal_places=2)
    currency = forms.ChoiceField(choices=Currency.choices)
    order_token = forms.UUIDField()


def _listed_product(product_id):
    return Product.objects.filter(pk=product_id, is_listed=True, group__deleted_at__isnull=True).select_related("group").first()


def _review_page(request, *, product=None, quantity=None, quote=None, notice=None, status=200):
    back = (
        reverse("shop:product_detail", args=[product.group_id], query={"variant": product.pk})
        if product else reverse("shop:catalog")
    )
    return render(request, "shop/direct_checkout.html", {
        "product": product,
        "quantity": quantity,
        "total": product.price * quantity if quote else None,
        "quote": quote,
        "notice": notice,
        "delivery_note": request.POST.get("delivery_note", "")[:500],
        "back": back,
    }, status=status)


def _make_review(request, product, quantity, *, order_token=None, notice=None, status=200):
    if quantity > product.available_stock:
        return _review_page(
            request, product=product, quantity=quantity, status=409,
            notice=_("当前无法按所选数量下单，请调低数量。"),
        )
    quote = signing.dumps({
        "buyer": request.user.pk,
        "product": product.pk,
        "name": product.name,
        "quantity": quantity,
        "sku": product.sku,
        "asin": product.asin,
        "variant_label": product.variant_label,
        "price": str(product.price),
        "currency": product.currency,
        "order_token": str(order_token or uuid4()),
    }, salt=QUOTE_SALT)
    return _review_page(request, product=product, quantity=quantity, quote=quote, notice=notice, status=status)


@customer_required
@never_cache
@require_POST
def review(request):
    form = DirectReviewForm(request.POST)
    valid = form.is_valid()
    product_id = form.cleaned_data.get("product")
    if product_id is None:
        return _review_page(request, notice=_("请先选择规格。"), status=400)
    product = _listed_product(product_id)
    if product is None:
        return _review_page(request, notice=_("所选商品已下架。"), status=404)
    if not valid:
        return _review_page(request, product=product, notice=_("请填写有效的数量。"), status=400)
    return _make_review(request, product, form.cleaned_data["quantity"])


def _read_quote(request):
    token = request.POST.get("quote", "")
    if not token or len(token) > 4096:
        return None
    try:
        payload = signing.loads(token, salt=QUOTE_SALT, max_age=QUOTE_MAX_AGE)
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict) or payload.get("buyer") != request.user.pk:
        return None
    form = SignedQuoteForm(payload)
    return form.cleaned_data if form.is_valid() else None


@customer_required
@never_cache
@require_POST
def confirm(request):
    quote = _read_quote(request)
    if quote is None:
        return _review_page(request, notice=_("订单确认已失效，请重新选择商品。"), status=400)
    note = request.POST.get("delivery_note", "")
    if len(note.strip()) > 500:
        product = _listed_product(quote["product"])
        notice = _("收货备注最多 500 字。")
        if product is not None:
            return _make_review(request, product, quote["quantity"], order_token=quote["order_token"],
                                notice=notice, status=400)
        return _review_page(request, notice=notice, status=400)
    try:
        order = checkout_direct(
            request.user, quote["product"], quote["quantity"], quote["price"], quote["order_token"],
            sku=quote["sku"], asin=quote["asin"], variant_label=quote["variant_label"],
            currency=quote["currency"], delivery_note=note, reviewed_name=quote["name"],
        )
    except ValidationError as error:
        product = _listed_product(quote["product"])
        if getattr(error, "code", None) == "price_changed" and product and (
            product.name, product.sku, product.asin, product.variant_label,
        ) == (quote["name"], quote["sku"], quote["asin"], quote["variant_label"]):
            return _make_review(
                request, product, quote["quantity"], order_token=quote["order_token"],
                notice=error.messages[0], status=409,
            )
        return _review_page(request, product=product, quantity=quote["quantity"], notice=error.messages[0], status=409)
    messages.success(request, _("订单已提交。"))
    return redirect("shop:order_detail", pk=order.pk)
