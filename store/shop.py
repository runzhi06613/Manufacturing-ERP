import json
from django.utils import timezone
from decimal import Decimal
from hashlib import sha256

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, F, Max, OuterRef, Prefetch, Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.formats import number_format
from django.utils.translation import get_language, gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import customer_required
from .customer_catalog import customer_catalog, in_section, Membership
from .catalog_index import matching_ids, product_hits
from .models import MAX_ORDER_LINES, MAX_QUANTITY, CartItem, Currency, InventoryCategory, Order, OrderEvent, OrderLine, ProductGroup
from .order_exports import export_orders
from .order_reporting import awaiting_reshipment, visible_order_history
from .report_dates import ReportDateRangeForm
from .services import cancel_customer_order, lock_customer
from .shop_series import cart_projection, cart_variant_label, catalog_families, consistent_family, series_part, sibling_rules
from .workspace_sessions import workspace_reverse


QUANTITY = forms.IntegerField(min_value=1, max_value=MAX_QUANTITY)
PRODUCT_ID = forms.IntegerField(min_value=1, max_value=2**63 - 1)
CART_ISSUE_SALT = "store.shop.cart_issue"
CART_ISSUE_MAX_AGE = 300


class CartQuantityConflict(ValidationError):
    def __init__(self, product, quantity, *, shortage):
        self.product = product
        self.quantity = quantity
        self.shortage = shortage
        if shortage:
            message = _("当前无法按所选数量下单，请调低数量。")
        else:
            message = _("该商品每单限购 %(limit)s，请调整数量。") % {"limit": product.max_order_quantity}
        super().__init__(message)


class CustomerOrderExportForm(ReportDateRangeForm):
    def __init__(self, data=None, *, orders):
        super().__init__(data)
        self.order_lines = OrderLine.objects.filter(order__in=orders.order_by())
        latest = self.order_lines.order_by().values("product_id").annotate(last_id=Max("pk")).values("last_id")
        snapshots = OrderLine.objects.filter(pk__in=latest).order_by("name", "variant_label", "product_id")
        variants = snapshots.values_list("product_id", "name", "variant_label")
        self.fields["product"] = forms.TypedChoiceField(
            label=_("商品"), required=False, coerce=int, empty_value=None,
            choices=[("", _("全部商品")), *(
                (pk, f"{name} · {variant}" if variant else name) for pk, name, variant in variants
            )],
            error_messages={"invalid_choice": _("请选择本人订单中的商品。")},
        )

    def clean(self):
        data = super().clean()
        # Previously generated URLs can still filter by the frozen code in an owned order.
        legacy_sku = self.data.get("sku", "") if not data.get("product") else ""
        if legacy_sku and not self.order_lines.filter(sku=legacy_sku).exists():
            raise forms.ValidationError(_("请选择本人订单中的商品。"))
        data["legacy_sku"] = legacy_sku
        return data


def _listed_groups(customer):
    listed = customer_catalog(customer)
    return ProductGroup.objects.filter(Exists(listed.filter(group_id=OuterRef("pk"))), deleted_at__isnull=True).select_related("display_rule").annotate(
        has_siblings=Exists(sibling_rules(OuterRef("display_rule__family"), OuterRef("pk"))),
    ).prefetch_related(
        Prefetch("variants", queryset=listed.order_by("sku", "pk"), to_attr="shop_variants"),
    ).order_by("name", "pk")


def _group_image(group):
    return workspace_reverse("product_group_image", "shop", args=[group.pk]) if group.image else ""


def _variant_image(variant, group_image):
    return workspace_reverse("product_image", "shop", args=[variant.pk]) if variant.image else group_image


def _price(value, currency):
    return Currency(currency).symbol + number_format(value, decimal_pos=2, force_grouping=True)


def _variant_price(variant, *, original=False):
    label = _price(variant.price if original else variant.customer_price, variant.currency)
    return f"{label} / {_('磅')}" if variant.price_per_pound else label


def _original_price(variant):
    return _variant_price(variant, original=True) if variant.customer_price < variant.price else ""


def _limit_label(quantity, sold_by_case):
    if not quantity:
        return ""
    pattern = _("每单限购 %(quantity)s 箱") if sold_by_case else _("每单限购 %(quantity)s 件")
    return pattern % {"quantity": number_format(quantity, decimal_pos=0, force_grouping=True)}


def _cart_issue(request):
    token = request.GET.get("buy_issue", "")
    if not token or len(token) > 500:
        return {}
    try:
        issue = signing.loads(token, salt=CART_ISSUE_SALT, max_age=CART_ISSUE_MAX_AGE)
    except signing.BadSignature:
        return {}
    return issue if isinstance(issue, dict) and issue.get("buyer") == request.user.pk else {}


def _purchase_issue(product, issue):
    if not product or issue.get("product") != product.pk:
        return {"cart_error": "", "cart_quantity": 1}
    if issue["shortage"]:
        message = _("当前无法按所选数量下单，请调低数量。")
    else:
        message = _("所填数量超过每单限购，请调整数量。")
    return {"cart_error": message, "cart_quantity": issue["quantity"]}


def _group_limit(variants):
    limits = {(variant.max_order_quantity, variant.sold_by_case) for variant in variants}
    if len(limits) == 1:
        return _limit_label(*next(iter(limits)))
    return _("依规格限购") if any(quantity for quantity, _sold_by_case in limits) else ""


def _price_range(variants):
    prices = []
    for currency in Currency.values:
        for per_pound in (False, True):
            amounts = [variant.customer_price for variant in variants
                       if variant.currency == currency and variant.price_per_pound == per_pound]
            if not amounts:
                continue
            lowest, highest = min(amounts), max(amounts)
            label = _price(lowest, currency)
            if lowest != highest:
                label = f"{label} – {_price(highest, currency)}"
            prices.append(f"{label} / {_('磅')}" if per_pound else label)
    return " · ".join(prices)


def _display_group(members):
    """Display sibling choices while retaining original SKU IDs, terms and inventory."""
    group = members[0]
    rule = getattr(group, "display_rule", None)
    manual = bool(rule and rule.family and group.has_siblings)
    series = series_part(group.name) if len(members) > 1 and not manual else None
    group.shop_title = rule.title if manual and len(members) > 1 else series[0] if series else group.name
    if len(members) == 1 and group.english_name and get_language() == "en":
        group.shop_title = group.english_name
    group.manual_options = manual
    group.mixed_categories = len({g.category_id for g in members}) > 1
    # Independent products may have different original variant fields. Keep
    # each native selection intact instead of manufacturing a cross product.
    mixed = any(g.option_names != group.option_names for g in members)
    group.shop_axes = [_("原规格")] if mixed else list(group.option_names)
    if manual:
        axis = rule.get_axis_display()
        if axis in group.shop_axes:
            axis = _("商品尺寸") if rule.axis == "size" else _("商品型号")
        group.shop_axes.insert(0, axis)
    elif series:
        axis = series[1]
        if axis == '型号':
            axis = {'en':'Model', 'zh-hant':'型號'}.get(get_language(), axis)
        group.shop_axes.insert(0, _(axis))
    variants = []
    for member in members:
        prefix = [member.display_rule.value] if manual else [series_part(member.name)[2]] if series else []
        cover = _group_image(member)
        for v in member.shop_variants:
            native = [v.variant_label or _("标准")] if mixed else v.option_values
            v.shop_values = prefix + native
            v.shop_label = " · ".join(f"{k}: {val}" for k, val in zip(group.shop_axes, v.shop_values)) or v.name
            v.shop_image = _variant_image(v, cover)
            variants.append(v)
    group.shop_variants = variants
    return group


def _default_variant(variants):
    return next((item for item in variants if item.purchase_quantity > 0), variants[0])


def _catalog_row(group, hits, issue):
    variants = group.shop_variants
    issue_variant = next((item for item in variants if item.pk == issue.get("product")), None)
    matched = [v for v in variants if v.pk in hits.ids] if hits else []
    exact = [v for v in matched if v.pk in hits.exact]
    variant = issue_variant or _default_variant(exact or matched or variants)
    detail_query = {"variant": variant.pk} if exact or len(variants)>1 else {}
    cover = variant.shop_image or next((v.shop_image for v in variants if v.group_id == variant.group_id and v.shop_image), "")
    axes = group.shop_axes
    split_axes = len(axes)>1 and all(len(item.shop_values)==len(axes) for item in variants)
    split_axes = split_axes and len({tuple(v.shop_values) for v in variants})==len(variants)
    return {
        "group": group,
        "variant": variant,
        "quick_add": len(variants) == 1,
        "axis": axes[0] if len(axes)==1 else _("选择规格"),
        "axes": json.dumps(axes,ensure_ascii=False) if split_axes else "",
        "choices": [{
            "product": item, "price": _variant_price(item), "original_price": _original_price(item),
            "url": reverse("shop:product_detail", args=[item.group_id], query={"variant": item.pk}),
            "values": json.dumps(item.shop_values,ensure_ascii=False) if split_axes else "",
            "limit_label": _limit_label(item.max_order_quantity, item.sold_by_case),
            "available": item.purchase_quantity > 0,
        } for item in variants],
        "image_url": cover,
        "price": _variant_price(variant),
        "original_price": _original_price(variant),
        "base_limit": _group_limit(variants),
        "limit_label": _limit_label(variant.max_order_quantity,variant.sold_by_case),
        "has_stock": any(item.purchase_quantity for item in variants),
        "current_unavailable": not variant.purchase_quantity,
        "cart_variant_id": variant.pk,
        **_purchase_issue(issue_variant, issue),
        "variant_count": len(variants),
        "url": reverse("shop:product_detail", args=[variant.group_id], query=detail_query),
    }


@customer_required
@require_GET
def catalog(request):
    query = request.GET.get("q", "").strip()[:120]
    groups = _listed_groups(request.user).select_related("category")
    uncategorized = Q(category__isnull=True) | Q(category__is_active=False)
    has_uncategorized = groups.filter(uncategorized).exists()
    listed_in_category = customer_catalog(request.user).filter(group__category_id=OuterRef("pk"))
    extra_listing = Membership.objects.filter(
        inventorycategory_id=OuterRef("pk"),
        productgroup_id__in=customer_catalog(request.user).order_by().values("group_id"),
    )
    categories = list(InventoryCategory.objects.filter(is_active=True, is_internal=False).filter(
        Exists(listed_in_category) | Exists(extra_listing)
    ))
    category_key = request.GET.get("category", "")
    selected_category = next((category for category in categories if str(category.pk) == category_key), None)
    if category_key == "uncategorized" and has_uncategorized:
        groups = groups.filter(uncategorized)
    elif selected_category:
        groups = groups.filter(in_section(selected_category.pk, group=True))
    else:
        category_key = ""
    hits = None
    priority = []
    listed = customer_catalog(request.user)
    if query:
        hits = product_hits(listed.filter(group_id__in=groups.order_by().values("pk")), query)
        groups = hits.groups(groups, listed)
        if hits.exact:
            groups = groups.alias(search_exact=Exists(listed.filter(group_id=OuterRef("pk"), pk__in=matching_ids(listed, hits.exact))))
            priority.append("-search_exact")
    purchasable = listed.filter(group_id=OuterRef("pk"), source_balance__gt=0).exclude(max_order_quantity=0)
    if hits and hits.ids:
        purchasable = purchasable.filter(pk__in=matching_ids(listed, hits.ids))
    groups = groups.alias(can_buy=Exists(purchasable)).order_by("-can_buy", *priority, "name", "pk")
    page = Paginator(list(catalog_families(groups)), 24).get_page(request.GET.get("page"))
    ids = [pk for family in page.object_list for pk in family]
    visible = {g.pk:g for g in groups.filter(pk__in=ids) if g.shop_variants}
    cards = []
    for family in page.object_list:
        members = [visible[pk] for pk in family if pk in visible]
        if members and consistent_family(members):
            cards.append(_display_group(members))
        else:
            cards.extend(_display_group([member]) for member in members)
    page.object_list = cards
    issue = _cart_issue(request)
    rows = [_catalog_row(group, hits, issue) for group in page]
    return render(request, "shop/catalog.html", {
        "page": page, "query": query, "rows": rows,
        "categories": categories, "category_key": category_key, "selected_category": selected_category,
        "has_uncategorized": has_uncategorized,
    })


def _option_groups(group, variants):
    return [
        {"name": name, "field": f"option_{index}", "values": list(dict.fromkeys(
            variant.shop_values[index] for variant in variants if index < len(variant.shop_values)
        ))}
        for index, name in enumerate(group.shop_axes)
    ]


def _selected_variant(params, options, variants):
    if options and any(option["field"] in params for option in options):
        values = [params.get(option["field"], "") for option in options]
        selected = next((variant for variant in variants if variant.shop_values == values), None)
        return values, selected
    if params.get("variant"):
        selected = next((variant for variant in variants if str(variant.pk) == params["variant"]), None)
        if selected:
            return selected.shop_values, selected
        return [], None
    selected = _default_variant(variants)
    return selected.shop_values, selected


@customer_required
@require_GET
def product_detail(request, pk):
    groups = _listed_groups(request.user)
    group = get_object_or_404(groups, pk=pk)
    if not group.shop_variants:
        raise Http404
    members = [group]
    rule = getattr(group, "display_rule", None)
    if rule and rule.family:
        siblings = groups.filter(display_rule__family=rule.family).exclude(pk=pk)
        members.extend(g for g in siblings if g.shop_variants)
    elif not rule and series_part(group.name):
        category = groups.filter(category_id=group.category_id)
        family = next((ids for ids in catalog_families(category) if pk in ids), [])
        if len(family) > 1:
            members.extend(g for g in category.filter(pk__in=family).exclude(pk=pk) if g.shop_variants)
    group = _display_group(members if consistent_family(members) else [group])
    variants = group.shop_variants
    options = _option_groups(group, variants)
    chosen, selected = _selected_variant(request.GET, options, variants)
    issue = _cart_issue(request)
    for index, option in enumerate(options):
        option["selected"] = chosen[index] if index < len(chosen) else ""

    cover = _group_image(group) or next((v.shop_image for v in variants if v.group_id==group.pk and v.shop_image), "")
    price_range = _price_range(variants)
    choose_label = _("请先选择规格。")
    missing_label = _("该规格组合暂未上架，请选择其他规格。")
    complete = len(chosen) == len(options) and all(chosen)
    variant_data = [
        {
            "id": str(variant.pk),
            "values": variant.shop_values,
            "cartLabel": variant.shop_label,
            "soldByCase": variant.sold_by_case,
            "image": variant.shop_image,
            "price": _variant_price(variant),
            "originalPrice": _original_price(variant),
            "discount": variant.discount_label,
            "limitLabel": _limit_label(variant.max_order_quantity, variant.sold_by_case),
            "available": variant.purchase_quantity > 0,
            "maxOrderQuantity": variant.max_order_quantity,
            "cartUrl": reverse("shop:cart_add", args=[variant.pk]),
        }
        for variant in variants
    ]
    return render(request, "shop/product_detail.html", {
        "group": group,
        "options": options,
        "selected": selected,
        "image_url": selected.shop_image if selected else cover,
        "price": _variant_price(selected) if selected else price_range,
        "original_price": _original_price(selected) if selected else "",
        "limit_label": _limit_label(selected.max_order_quantity, selected.sold_by_case) if selected else _group_limit(variants),
        "selection_hint": "" if selected else (missing_label if complete else choose_label),
        "selected_available": selected is not None and selected.purchase_quantity > 0,
        **_purchase_issue(selected, issue),
        "variant_data": {"variants": variant_data, "basePrice": price_range, "baseLimit": _group_limit(variants), "cover": cover,
                         "chooseLabel": choose_label, "missingLabel": missing_label},
    })


def cart_item_reason(item, product):
    if product is None:
        return _("商品已不可购买，请从购物车移除。")
    if product.max_order_quantity and item.quantity > product.max_order_quantity:
        return _("超过每单限购数量，请调低数量。")
    if product.available_stock == 0:
        return _("暂不可下单")
    if item.quantity > product.available_stock:
        return _("当前无法按所选数量下单，请调低数量。")
    return ""


def cart_revision(customer, items):
    # Tie the draft to this customer's exact lines, even after a remove/re-add
    # of the same product and quantity. No new persistent records are needed.
    snapshot = (customer.pk, sorted((item.pk, item.product_id, item.quantity) for item in items))
    return sha256(json.dumps(snapshot).encode()).hexdigest()


def cart_page(request, selected=None, *, delivery_note="", status=200):
    items = list(CartItem.objects.filter(customer=request.user).order_by("pk"))
    available_products = cart_projection(customer_catalog(request.user)).in_bulk(item.product_id for item in items)
    rows = []
    checked_total = Decimal("0.00")
    checked_currency = None
    for item in items:
        product = available_products.get(item.product_id)
        reason = cart_item_reason(item, product)
        if product is None:
            rows.append({"item": item, "reason": reason, "checked": False})
            continue
        checked = (not reason and (selected is None or product.pk in selected)
                   and (checked_currency is None or product.currency == checked_currency))
        subtotal = product.estimated_subtotal(product.customer_price, item.quantity)
        if checked:
            checked_currency = product.currency
            checked_total += subtotal
        rows.append({
            "item": item,
            "product": product,
            "variant_label": cart_variant_label(product),
            "can_update": product.available_stock > 0,
            "image_url": _variant_image(product, _group_image(product.group)),
            "reason": reason,
            "checked": checked,
            "subtotal": subtotal,
            "cents": int(subtotal * 100),
        })
    return render(request, "shop/cart.html", {
        "rows": rows,
        "checked_total": checked_total,
        "checked_currency": checked_currency or Currency.USD,
        "has_checked": any(row["checked"] for row in rows),
        "delivery_note": delivery_note,
        "cart_revision": cart_revision(request.user, items),
        "cart_deadline": min((item.deadline for item in items), default=None),
        "review_return": selected is not None,
    }, status=status)


@customer_required
@require_GET
def cart(request):
    return cart_page(request)


def cart_available(customer, product):
    # Multiple sale SKUs can consume one physical balance in the same order.
    # Do not count another buyer's basket, hidden items or a different currency.
    owner = product.stock_source_id or product.pk
    siblings = customer_catalog(customer).filter(
        Q(pk=owner) | Q(stock_source_id=owner), currency=product.currency, cart_items__customer=customer,
    ).exclude(pk=product.pk)
    used = siblings.aggregate(total=Sum("cart_items__quantity"))["total"] or 0
    return max(0, product.available_stock - used)


@transaction.atomic
def _save_quantity(customer, pk, quantity, *, adding=False):
    lock_customer(customer)
    items = CartItem.objects.filter(customer=customer)
    requested = quantity
    if adding:
        product = get_object_or_404(customer_catalog(customer), pk=pk)
        item = items.filter(product=product).first()
        quantity += item.quantity if item else 0
    else:
        item = get_object_or_404(items, product_id=pk)
        product = customer_catalog(customer).filter(pk=pk).first()
        if product is None:
            raise ValidationError(_("商品已不可购买，请从购物车移除。"))
    if quantity > MAX_QUANTITY:
        raise ValidationError(_("购物车数量超过上限。"))
    # A maximum shown earlier is not a reservation. Re-evaluate under the
    # customer's write lock, also for manual input and legacy form submissions.
    available = cart_available(customer, product)
    if quantity > min(product.purchase_quantity, available):
        raise CartQuantityConflict(product, requested, shortage=quantity > available)
    if item:
        item.quantity = quantity
        item.save(update_fields=["quantity"])
    else:
        if items.count() >= MAX_ORDER_LINES:
            raise ValidationError(_("购物车已满，请先结算或移除部分商品。"))
        start = items.order_by("started_at").values_list("started_at", flat=True).first()
        CartItem.objects.create(customer=customer, product=product, quantity=quantity, started_at=start or timezone.now())


@customer_required
@require_POST
def cart_add(request, pk=None):
    source = request.POST.get("source")
    filters = {
        name: request.POST.get(f"catalog_{suffix}", "").strip()[:limit]
        for name, suffix, limit in (("q", "q", 120), ("page", "page", 10), ("category", "category", 20))
    } if source == "catalog" else {}
    try:
        if pk is None:
            pk = PRODUCT_ID.clean(request.POST.get("product"))
        quantity = QUANTITY.clean(request.POST.get("quantity", "1"))
        _save_quantity(request.user, pk, quantity, adding=True)
    except CartQuantityConflict as error:
        if source in {"catalog", "detail"}:
            issue = signing.dumps({
                "buyer": request.user.pk, "product": error.product.pk, "quantity": error.quantity,
                "shortage": error.shortage,
            }, salt=CART_ISSUE_SALT)
            if source == "catalog":
                return redirect(reverse("shop:catalog", query={**filters, "buy_issue": issue},
                                        fragment=f"shop-product-{error.product.group_id}"))
            return redirect(reverse("shop:product_detail", args=[error.product.group_id],
                                    query={"variant": error.product.pk, "buy_issue": issue},
                                    fragment="shop-variant-purchase"))
        messages.error(request, error.messages[0])
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        messages.success(request, _("已加入购物车。"))
    if source == "catalog":
        return redirect(reverse("shop:catalog", query={name: value for name, value in filters.items() if value}))
    return redirect("shop:cart")


@customer_required
@require_http_methods(["GET", "POST"])
def old_direct_checkout(request):
    return redirect("shop:cart")


@customer_required
@require_POST
def cart_update(request, pk):
    try:
        quantity = QUANTITY.clean(request.POST.get("quantity"))
        _save_quantity(request.user, pk, quantity)
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        messages.success(request, _("购物车数量已更新。"))
    return redirect("shop:cart")


@customer_required
@require_POST
@transaction.atomic
def cart_remove(request, pk):
    lock_customer(request.user)
    CartItem.objects.filter(customer=request.user, product_id=pk).delete()
    return redirect("shop:cart")


def _order_query(request):
    if request.GET.get("shipment") == "reversed":
        return ""
    return request.GET.get("q", "").replace("\x00", "").strip()[:160]


def _customer_order_history(request):
    orders = Order.objects.filter(customer=request.user).order_by("-created_at", "-pk")
    if request.GET.get("shipment") == "reversed":
        return orders.filter(awaiting_reshipment())
    orders = visible_order_history(orders)
    if q := _order_query(request):
        from .order_search import search_orders
        orders = search_orders(orders, q, factory=False)
    return orders


def _customer_order_page(request, orders):
    orders = (
        orders.annotate(awaiting_reshipment=awaiting_reshipment())
        .select_related("delivery_receipt").defer("delivery_receipt__lines")
        .prefetch_related("lines")
    )
    return Paginator(orders, 30).get_page(request.GET.get("page"))


@customer_required
@require_GET
def orders(request):
    own_orders = _customer_order_history(request)
    export_format = request.GET.get("export")
    exporting = export_format in {"csv", "xlsx", "print"}
    export_detail = request.GET.get("detail") == "lines"
    export_form = CustomerOrderExportForm(request.GET if exporting else None, orders=own_orders)
    if exporting and export_form.is_valid():
        selected_orders = own_orders
        if window := export_form.window:
            selected_orders = selected_orders.filter(created_at__gte=window[0], created_at__lt=window[1])
        product = export_form.cleaned_data["product"]
        line_filter = {"product_id": product} if product is not None else {}
        if legacy_sku := export_form.cleaned_data["legacy_sku"]:
            line_filter["sku"] = legacy_sku
        if line_filter:
            selected_orders = selected_orders.filter(
                Exists(OrderLine.objects.filter(order_id=OuterRef("pk"), **line_filter)),
            )
        return export_orders(
            request, selected_orders, format_name=export_format,
            detail=export_detail, factory=False, line_filter=line_filter,
        )
    return render(request, "shop/orders.html", {
        "q": _order_query(request),
        "page": _customer_order_page(request, own_orders),
        "customer_order_export_form": export_form,
        "export_detail": export_detail,
        "export_format": export_format,
        "export_open": exporting,
        "shipment_alerts_only": request.GET.get("shipment") == "reversed",
    }, status=400 if exporting else 200)


@customer_required
@never_cache
@require_GET
def order_history_updates(request):
    page = _customer_order_page(request, _customer_order_history(request))
    return render(request, "shop/order_history_content.html", {
        "q": _order_query(request),
        "page": page, "shipment_alerts_only": request.GET.get("shipment") == "reversed",
    })


def _order_detail_context(request, pk):
    own_orders = (Order.objects.filter(customer=request.user)
                  .annotate(awaiting_reshipment=awaiting_reshipment())
                  .select_related("delivery_receipt")
                  .prefetch_related("lines__product", "events"))
    order = get_object_or_404(own_orders, pk=pk)
    return {
        "order": order, "can_cancel": order.status == Order.Status.PENDING,
        "can_invoice": order.status in (Order.Status.TRANSIT, Order.Status.CLOSED)
                       and any(event.kind == OrderEvent.Kind.TRANSIT for event in order.events.all()),
        "delivery_receipt": getattr(order, "delivery_receipt", None),
        "cancellation_phone": settings.SHOP_CANCELLATION_PHONE,
        "shipment_splits": order.shipment_splits.select_related("shipped_order__delivery_receipt")
                           .defer("shipped_order__delivery_receipt__lines"),
        "split_source": getattr(order, "shipment_split", None),
    }


@customer_required
@require_GET
@never_cache
def order_detail(request, pk):
    return render(request, "shop/order_detail.html", _order_detail_context(request, pk))


@customer_required
@never_cache
@require_GET
def order_detail_updates(request, pk):
    return render(request, "shop/order_detail_content.html", _order_detail_context(request, pk))


@customer_required
@never_cache
@require_http_methods(["GET", "POST"])
def order_cancel(request, pk):
    order = get_object_or_404(Order.objects.filter(customer=request.user), pk=pk)
    if request.method == "GET":
        if order.status == Order.Status.PENDING:
            return render(request, "shop/order_cancel.html", {"order": order})
        if order.status != Order.Status.CANCELLED and not order.cancellation_requires_phone:
            messages.error(request, _("仅待出库的订单可以取消。"))
    else:
        try:
            revision = forms.IntegerField(min_value=0).clean(request.POST.get("revision", 0))
            cancel_customer_order(request.user, order.pk, request.POST.get("note", ""), revision=revision)
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, _("订单已取消。"))
    return redirect("shop:order_detail", pk=order.pk)
