"""Customer cart and order limits. Never serialize raw stock, hidden variants or internal pricing."""
from datetime import timedelta
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, FilteredRelation, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse
from django.utils.crypto import salted_hmac
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import customer_required
from .shop_series import cart_projection, cart_variant_label
from .customer_catalog import account_percent, customer_catalog, hidden_section
from .models import MAX_QUANTITY, CartItem, CartReceipt, Order, Product, SalesTaxSettings
from .services import lock_customer
from .shop import (
    PRODUCT_ID, QUANTITY, _group_image, _original_price, _variant_image, _variant_price, _save_quantity,
    cart_available, cart_item_reason, cart_revision,
)


MAX_BOUND_IDS = 100


def public_limit(product):
    # Preserve numeric responses for already open tabs. The global input
    # ceiling means "no merchant cap"; never return warehouse balances.
    if product.purchase_quantity <= 0:
        return 0
    return product.max_order_quantity or MAX_QUANTITY


def _bound_ids(raw):
    """Keep malformed or oversized IDs out of the database query."""
    ids = set()
    for token in raw.split(",", MAX_BOUND_IDS)[:MAX_BOUND_IDS]:
        value = token.strip()
        if len(value) <= 19 and value.isascii() and value.isdecimal():
            pk = int(value)
            if 0 < pk <= PRODUCT_ID.max_value:
                ids.add(pk)
    return ids


def _default_tax():
    return Subquery(SalesTaxSettings.objects.filter(pk=1).values("default_rate")[:1])


def _watch_rows(customer):
    # One customer-scoped read, independent of cart length. A version is only
    # a change hint. All amounts and permissions still come from customer_catalog.
    # Capture the inputs *before* pricing. A concurrent edit cannot be missed
    # by attaching a newer version to an older response.
    rows = Product.objects.filter(cart_items__customer=customer).annotate(
        offer=FilteredRelation("customer_offers", condition=Q(customer_offers__customer=customer)),
        account=account_percent(customer), default_tax=_default_tax(), restricted=hidden_section(customer),
        balance=Coalesce(F("stock_source__stock")-F("stock_source__reserved"), F("stock")-F("reserved")),
    ).order_by("cart_items__pk").values_list(
        "cart_items__pk", "pk", "cart_items__quantity", "cart_items__started_at",
        "price", "currency", "discount_kind", "discount_value", "account",
        "offer__price", "offer__price_adjustment", "offer__calculation_base", "offer__discount_kind",
        "offer__discount_value", "offer__visibility", "taxable", "sales_tax_rate", "default_tax",
        "is_listed", "customers_only", "restricted", "group__deleted_at", "max_order_quantity",
        "sold_by_case", "price_per_pound", "weight_lb", "name", "sku", "option_values", "group__option_names",
        "balance",
    )
    items, inputs = [], []
    for pk, product, quantity, started_at, *terms, balance in rows:
        items.append(CartItem(pk=pk, customer_id=customer.pk, product_id=product,
                              quantity=quantity, started_at=started_at))
        # Changes within the same public availability band must not reveal stock.
        inputs.append((pk, product, quantity, started_at, terms, balance > 0, balance >= quantity))
    version = salted_hmac("shop.cart.watch", repr((customer.pk, inputs)), algorithm="sha256").hexdigest()
    return items, version


def _prices(products):
    return {
        str(pk): {"price": _variant_price(product), "originalPrice": _original_price(product),
                  "discount": product.discount_label}
        for pk, product in products.items()
    }


def visible_prices(customer, ids, watch):
    # One indexed, permission-filtered read for the currently displayed SKUs.
    # Do not read cart rows, image/group models, quantity limits or totals.
    products = customer_catalog(customer).filter(pk__in=ids).only(
        "price", "price_per_pound", "currency",
    ).order_by("pk")
    terms = [(p.pk, p.currency, p.price_per_pound, p.price, p.customer_price,
              p.account_rate is not None or bool(p.account_percentage)) for p in products]
    version = salted_hmac("shop.prices.watch", repr((customer.pk, terms)), algorithm="sha256").hexdigest()
    if version != watch:
        return {"watch": version, "prices": _prices({p.pk: p for p in products})}


def snapshot(customer, *, bound_ids=None, watch=None, prices=False):
    if watch is None:
        items = list(CartItem.objects.filter(customer=customer).order_by("pk"))
    else:
        items, version = _watch_rows(customer)
        if watch == version:
            return None
    # Resolve the cart and the selected variants in one permission-filtered read.
    # Limits are totals per SKU. The page subtracts its projected cart once.
    ids = {item.product_id for item in items}
    ids.update(bound_ids or ())
    catalog = customer_catalog(customer)
    if items:
        catalog = cart_projection(catalog).annotate(default_tax=_default_tax())
    else:
        catalog = catalog.only("stock", "reserved", "stock_source_id", "max_order_quantity",
                               "price", "price_per_pound", "currency")
    products = catalog.in_bulk(ids)
    lines = []
    for item in items:
        product = products.get(item.product_id)
        line = {"id": str(item.product_id), "quantity": item.quantity, "reason": cart_item_reason(item, product)}
        if product is not None:
            tax = product.sales_tax_rate if product.sales_tax_rate is not None else product.default_tax
            line.update(
                price=f"{product.customer_price:.2f}", taxable=product.taxable,
                tax=f"{tax:.3f}" if product.taxable and tax is not None else "",
                weight=f"{product.weight_lb:.3f}" if product.price_per_pound else "",
                name=product.name, variant=cart_variant_label(product), currency=product.currency,
                unit=str(product.estimated_subtotal(product.customer_price, 1)),
                case=product.sold_by_case, estimate=product.price_per_pound,
                image=_variant_image(product, _group_image(product.group)), editable=product.purchase_quantity > 0,
                maxQuantity=public_limit(product),
            )
        lines.append(line)
    state = {"lines": lines, "revision": cart_revision(customer, items)}
    if items:
        state["deadline"] = min(item.deadline for item in items).isoformat()
        state["serverNow"] = timezone.now().isoformat()
    if watch is not None:
        state["watch"] = version
    if prices:
        state["prices"] = _prices(products)
    if bound_ids is not None:
        state["bounds"] = {str(pk): public_limit(products[pk]) for pk in bound_ids if pk in products}
    return state


@transaction.atomic
def apply_delta(customer, pk, delta, key):
    lock_customer(customer)
    previous = CartReceipt.objects.filter(customer=customer, key=key).first()
    if previous:
        if (previous.product_pk, previous.delta) != (pk, delta):
            raise ValidationError(_("请求已处理，请重新核对购物车。"))
        return
    if delta > 0:
        _save_quantity(customer, pk, delta, adding=True)
    else:
        row = CartItem.objects.filter(customer=customer, product_id=pk).first()
        if not row or row.quantity < -delta:
            raise ValidationError(_("购物车已变更，请重新核对。"))
        if row.quantity == -delta:
            row.delete()
        else:
            # Stock or per-order limits can fall below the cart quantity.
            # Allow a step down even if the remaining quantity is still too high.
            if not customer_catalog(customer).filter(pk=pk).exists():
                raise ValidationError(_("商品已不可购买，请从购物车移除。"))
            row.quantity += delta
            row.save(update_fields=["quantity"])
    CartReceipt.objects.filter(customer=customer, created_at__lt=timezone.now()-timedelta(days=7)).delete()
    CartReceipt.objects.create(customer=customer, product_pk=pk, delta=delta, key=key)


def _maximum(request):
    # An explicit, single-SKU action. Do not add balances to page/batch bounds
    # or allow account switches to reuse a previous tab's access.
    values = request.GET.getlist("maximum")
    raw = values[0]
    if ("X-Cart-Customer" not in request.headers or len(values) != 1 or len(raw) > 19
            or not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) <= PRODUCT_ID.max_value):
        return JsonResponse({}, status=400)
    customer = request.user
    items = list(CartItem.objects.filter(customer=customer))
    product = customer_catalog(customer).filter(pk=int(raw)).first()
    if not product:
        return JsonResponse({}, status=404)
    already = next((row.quantity for row in items if row.product_id == product.pk), 0)
    cap = min(product.purchase_quantity, cart_available(customer, product))
    return JsonResponse({"quantity": max(0, cap-already), "revision": cart_revision(customer, items),
                         "limit": public_limit(product)})


@customer_required
@never_cache
@require_http_methods(["GET", "POST"])
def view(request):
    if request.headers.get("X-Cart-Customer", str(request.user.pk)) != str(request.user.pk):
        return JsonResponse({"accountChanged": True, "error": _("登录账号已更换，请刷新页面。")}, status=409)
    if request.method == "GET" and "maximum" in request.GET and "X-Checkout-Token" not in request.headers:
        return _maximum(request)
    if request.method == "GET" and "visible" in request.GET and "X-Checkout-Token" not in request.headers:
        result = visible_prices(request.user, _bound_ids(request.GET["visible"]), request.GET.get("watch"))
        return JsonResponse(result) if result is not None else HttpResponse(status=204)
    bound_ids = None
    if request.method == "POST":
        try:
            pk = PRODUCT_ID.clean(request.POST.get("product"))
            # An initial add can fail before there is a cart line for this SKU.
            bound_ids = {pk}
            key = UUID(request.headers.get("Idempotency-Key", ""))
            change = request.POST.get("delta", "")
            delta = QUANTITY.clean(change.removeprefix("-")) * (-1 if change.startswith("-") else 1)
            apply_delta(request.user, pk, delta, key)
        except (ValidationError, ValueError, Http404) as exc:
            error = exc.messages[0] if isinstance(exc, ValidationError) else _("商品或请求已失效，请重新选择。")
            return JsonResponse({"error": error, **snapshot(request.user, bound_ids=bound_ids)}, status=409)
    elif "bounds" in request.GET:
        bound_ids = _bound_ids(request.GET["bounds"])
    # A receipt lookup must run even when the cart is unchanged.
    watch = request.GET.get("watch") if request.method == "GET" and "X-Checkout-Token" not in request.headers else None
    data = snapshot(request.user, bound_ids=bound_ids, watch=watch, prices="X-Cart-Customer" in request.headers)
    if data is None:
        return HttpResponse(status=204)
    # Only an interrupted confirmation asks for a lookup. Never put a checkout
    # key into the URL, load another account's receipt, or replay a POST here.
    if request.method == "GET" and "X-Checkout-Token" in request.headers:
        data["checkout"] = None
        try:
            key = UUID(request.headers["X-Checkout-Token"])
        except ValueError:
            pass
        else:
            order = Order.objects.filter(customer=request.user, checkout_token=key).only("pk").first()
            if order:
                data["checkout"] = {"order": order.number, "url": reverse("shop:order_detail", args=[order.pk])}
    return JsonResponse(data)
