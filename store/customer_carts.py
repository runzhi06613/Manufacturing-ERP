"""Read-only warehouse view over existing customer cart lines."""
from collections import Counter, defaultdict
from decimal import Decimal

from django.db.models import Min, Prefetch, Q
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import factory_required
from .customer_catalog import customer_catalog
from .factory import _customer_accounts, _page, _query
from .models import CartItem
from .shop_series import cart_projection, cart_variant_label


def _unavailable(customer, item, product, combined):
    if not customer.is_active:
        return _("账号已停用")
    if product is None:
        return _("对该客户不可售")
    if product.max_order_quantity and item.quantity > product.max_order_quantity:
        return _("超过每单限购")
    if item.quantity > product.available_stock:
        return _("库存不足")
    if combined > product.available_stock:
        return _("共享库存不足")
    return ""


def _cart(customer, now):
    lines = customer.current_items
    # Use the buyer's actual catalog, including private prices, shared stock and manual variants.
    products = cart_projection(customer_catalog(customer)).in_bulk(item.product_id for item in lines)
    combined = Counter()
    for line in lines:
        product = products.get(line.product_id)
        if product and line.quantity <= product.purchase_quantity:
            combined[(product.currency, product.stock_source_id or product.pk)] += line.quantity
    rows = []
    totals = defaultdict(Decimal)
    for line in lines:
        product = products.get(line.product_id)
        info = product or line.product
        requested = combined[(info.currency, info.stock_source_id or info.pk)]
        reason = _unavailable(customer, line, product, requested)
        amount = None
        if not reason:
            amount = product.estimated_subtotal(product.customer_price, line.quantity)
            totals[product.currency] += amount
        rows.append({
            "product": info, "variant": cart_variant_label(info), "quantity": line.quantity,
            "amount": amount, "reason": reason, "deadline": line.deadline, "expired": now >= line.deadline,
        })
    deadline = min(line.deadline for line in lines)
    return {"customer": customer, "rows": rows, "totals": sorted(totals.items()),
            "deadline": deadline, "expired": now >= deadline}


@factory_required
@require_GET
@never_cache
def customer_carts(request, customer_id=None):
    accounts = _customer_accounts().only("id", "username", "first_name", "is_active")
    owner = None
    query = ""
    if customer_id is not None:
        owner = get_object_or_404(accounts, pk=customer_id)
        accounts = accounts.filter(pk=owner.pk)
    else:
        query = _query(request, limit=150)
        if query:
            accounts = accounts.filter(Q(username__icontains=query) | Q(first_name__icontains=query))
    # Page by account, never across lines of one cart. Never persist or renew a cart during inspection.
    accounts = (accounts.filter(cart_items__isnull=False).annotate(first_added=Min("cart_items__started_at"))
                .order_by("first_added", "pk").prefetch_related(Prefetch(
                    "cart_items", queryset=CartItem.objects.select_related("product__group__display_rule"),
                    to_attr="current_items",
                )))
    page = _page(request, accounts, size=10)
    now = timezone.now()
    carts = [_cart(account, now) for account in page if account.current_items]
    next_expiry = min((row["deadline"] for cart in carts for row in cart["rows"] if not row["expired"]), default=None)
    return render(request, "factory/customer_carts.html", {
        "next_expiry_ms": str(int(next_expiry.timestamp()*1000)+1) if next_expiry else "",
        "carts": carts, "page": page, "owner": owner, "q": query, "as_of": now,
    })
