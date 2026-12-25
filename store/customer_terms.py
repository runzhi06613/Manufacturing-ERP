from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import admin_required
from .access_review import check_access_review
from .catalog_discounts import percent_from_rate, rate_from_percent
from .catalog_pricing import with_offer_price
from .customer_catalog import account_percent, customer_catalog, hidden_section, in_section
from .factory import _customer_accounts
from .models import Currency, CustomerCategoryRestriction, InventoryCategory, Product, ProductCustomerOffer
from .offer_rules import (
    calculate_offer_price,
    hide_customer_products,
    restore_customer_products,
    set_customer_category_hidden,
    set_customer_offer,
)


PAGE_SIZE = 24
SCOPE_CHOICES = (
    ("", gettext_lazy("全部商品")),
    ("visible", gettext_lazy("当前客户可见")),
    ("hidden", gettext_lazy("当前客户不可见")),
    ("individually_hidden", gettext_lazy("仅看单独隐藏的商品")),
    ("configured", gettext_lazy("已设专属价或权限")),
)
PRICING_MODES = (
    ("formula", gettext_lazy("按加减价与折扣计算")),
    ("fixed", gettext_lazy("直接填专属价")),
)
ZERO = Decimal("0.00")


class CustomerTermsForm(forms.Form):
    product = forms.IntegerField(min_value=1, max_value=2**63-1, widget=forms.HiddenInput)
    visibility = forms.ChoiceField(label=gettext_lazy("此客户的可见范围"))
    expected_currency = forms.ChoiceField(choices=Currency.choices, widget=forms.HiddenInput)
    price = forms.DecimalField(
        label=gettext_lazy("客户专属价格"), required=False, min_value=0,
        max_digits=12, decimal_places=2, widget=forms.NumberInput(attrs={"inputmode": "decimal"}),
        help_text=gettext_lazy("留空时沿用默认价。"),
    )
    pricing_mode = forms.ChoiceField(label=gettext_lazy("定价方式"), choices=PRICING_MODES, required=False)
    expected_base_price = forms.DecimalField(
        required=False, min_value=0, max_digits=12, decimal_places=2, widget=forms.HiddenInput,
    )
    adjustment = forms.DecimalField(
        label=gettext_lazy("加减价金额"), required=False, max_digits=12, decimal_places=2,
        widget=forms.NumberInput(attrs={"inputmode": "decimal"}),
        help_text=gettext_lazy("正数加价，负数减价。"),
    )
    rate = forms.DecimalField(
        label=gettext_lazy("折数"), required=False, min_value=0, max_value=10, max_digits=5, decimal_places=3,
        widget=forms.NumberInput(attrs={"inputmode": "decimal", "placeholder": "8.5", "step": "0.001"}),
        help_text=gettext_lazy("8.5 折按 85% 收款，10 折按原价。加减价和折数均留空时沿用默认价。"),
    )

    def clean(self):
        values = super().clean()
        if any(name in self.data for name in ("discount_value", "discount_kind", "percent")):
            raise ValidationError(_("旧版折扣表单已失效，请刷新后填写折数。"))
        rate = values.get("rate") if values.get("pricing_mode") == "formula" else None
        reduction = percent_from_rate(rate) if rate is not None else ZERO
        values["discount_kind"] = "percent" if reduction else ""
        values["discount_value"] = reduction
        return values

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        visibility = ProductCustomerOffer.Visibility
        self.fields["visibility"].choices = (
            (visibility.DEFAULT, _("按商品默认规则")),
            (visibility.VISIBLE, _("允许此客户查看")),
            (visibility.HIDDEN, _("对此客户隐藏")),
        )


def _products_for_account(customer, query, scope, category=""):
    visibility = ProductCustomerOffer.Visibility
    offer = with_offer_price(
        ProductCustomerOffer.objects.filter(customer=customer, product_id=OuterRef("pk")), OuterRef("price"),
    )
    visible = Exists(customer_catalog(customer).filter(pk=OuterRef("pk"))) if customer.is_active else Value(False)
    products = (
        Product.objects.filter(group__deleted_at__isnull=True).select_related("group", "group__category")
        .prefetch_related(Prefetch(
            "customer_offers",
            queryset=ProductCustomerOffer.objects.filter(customer=customer),
            to_attr="account_offers",
        ))
        .annotate(
            account_visibility=Coalesce(Subquery(offer.values("visibility")[:1]), Value(visibility.DEFAULT)),
            account_price=Subquery(offer.values("active_price")[:1]),
            account_percentage=account_percent(customer),
            account_can_see=visible,
            account_category_locked=hidden_section(customer),
        )
    )
    if category == "uncategorized":
        products = products.filter(group__category__isnull=True)
    elif category:
        products = products.filter(in_section(category))
    if query:
        products = products.filter(
            Q(group__name__icontains=query) | Q(group__english_name__icontains=query)
            | Q(name__icontains=query) | Q(sku__icontains=query)
            | Q(group__asin__icontains=query) | Q(legacy_asin__icontains=query)
        )
    if scope in {"visible", "hidden"}:
        products = products.filter(account_can_see=(scope == "visible"))
    elif scope == "individually_hidden":
        products = products.filter(account_visibility=visibility.HIDDEN)
    elif scope == "configured":
        products = products.filter(
            ~Q(account_visibility=visibility.DEFAULT) | Q(account_price__isnull=False) | Q(account_category_locked=True),
        )
    return products.order_by("group__name", "group_id", "sku", "pk")


def _category_visibility(customer, categories):
    locked_ids = set(CustomerCategoryRestriction.objects.filter(customer=customer).values_list("category_id", flat=True))
    totals = dict(
        Product.objects.filter(group__deleted_at__isnull=True).order_by().values("group__category_id")
        .annotate(count=Count("pk")).values_list("group__category_id", "count")
    )
    hidden = dict(
        ProductCustomerOffer.objects.filter(
            customer=customer,
            visibility=ProductCustomerOffer.Visibility.HIDDEN,
            product__group__deleted_at__isnull=True,
        ).order_by().values("product__group__category_id")
        .annotate(count=Count("pk")).values_list("product__group__category_id", "count")
    )
    # Count linked variants once per section, without changing inventory aggregates.
    secondary = Product.objects.filter(group__deleted_at__isnull=True, group__extra_categories__isnull=False)
    for counts, subset in (
        (totals, secondary),
        (hidden, secondary.filter(customer_offers__customer=customer,
                                  customer_offers__visibility=ProductCustomerOffer.Visibility.HIDDEN)),
    ):
        for key, count in (subset.order_by().values("group__extra_categories")
                           .annotate(count=Count("pk")).values_list("group__extra_categories", "count")):
            counts[key] = counts.get(key, 0) + count
    route = "factory:customer_terms"
    args = [customer.pk]
    rows = []
    for category in [*categories, None]:
        category_id = category.pk if category else None
        key = str(category_id) if category else "uncategorized"
        rows.append({
            "key": key,
            "name": (f"{category.name} · {_('仅后台可见')}" if category and category.is_internal
                     else category.name if category else _("未分类")),
            "is_active": category.is_active if category else True,
            "locked": category_id in locked_ids,
            "hidden_count": hidden.get(category_id, 0),
            "total_count": totals.get(category_id, 0),
            "category_url": reverse(route, args=args, query={"category": key}),
            "individual_url": reverse(route, args=args, query={"category": key, "scope": "individually_hidden"}),
        })
    return rows


def _preview_price(product, values):
    if values.get("pricing_mode") != "formula":
        return product.discounted_price if values.get("price") is None else values["price"]
    adjustment = values.get("adjustment") or ZERO
    discount_value = values.get("discount_value") or ZERO
    discount_kind = (values.get("discount_kind") or "") if discount_value else ""
    if not adjustment and values.get("rate") is None:
        return product.discounted_price
    try:
        return calculate_offer_price(product.price, adjustment, discount_kind, discount_value)
    except ValidationError:
        return None


def _term_row(product, submitted):
    offer = product.account_offers[0] if product.account_offers else None
    legacy_amount = offer is not None and offer.discount_kind == "amount"
    formula = offer is not None and offer.calculation_base is not None and not legacy_amount
    current_price = product.account_price if product.account_price is not None else product.discounted_price
    form = submitted or CustomerTermsForm(
        initial={
            "product": product.pk,
            "visibility": product.account_visibility,
            "price": None if formula else product.account_price,
            "expected_currency": product.currency,
            "expected_base_price": product.price,
            "pricing_mode": "formula" if formula or product.account_price is None else "fixed",
            "adjustment": offer.price_adjustment if formula else None,
            "rate": rate_from_percent(offer.discount_value) if formula else None,
        },
        auto_id=f"id_terms_{product.pk}_%s",
    )
    cost = product.cost_price
    preview_price = _preview_price(product, submitted.cleaned_data) if submitted else current_price
    return {
        "product": product,
        "category_locked": product.account_category_locked,
        "form": form,
        "formula": offer if formula else None,
        "legacy_amount": legacy_amount,
        "current_price": current_price,
        "preview_price": preview_price,
        "margin": preview_price - cost if preview_price is not None and cost is not None else None,
        "below_cost": preview_price is not None and cost is not None and preview_price < cost,
    }


def _save_bulk_visibility(request, customer, categories):
    action = request.POST.get("bulk_action")
    if action in {"lock_categories", "unlock_categories"}:
        selected = set(request.POST.getlist("category"))
        ids = {str(c.pk): c.pk for c in categories}
        ids["uncategorized"] = None
        if not selected or not selected.issubset(ids):
            raise ValidationError(_("请选择有效的分类。"))
        hidden = action == "lock_categories"
        with transaction.atomic():
            # Take all target section locks ahead of the first product lock.
            list(InventoryCategory.objects.select_for_update().filter(
                pk__in=[ids[key] for key in selected if ids[key] is not None],
            ).order_by("pk").values_list("pk", flat=True))
            count = sum(set_customer_category_hidden(request.user, customer.pk, ids[key], hidden=hidden)
                        for key in sorted(selected, key=lambda key: ids[key] or 0))
        return (_("已锁定 %s 个分类。") if hidden else _("已解锁 %s 个分类，保留单独隐藏设置。")) % count
    if action in {"lock_category", "unlock_category", "restore_category_products", "hide_category"}:
        category = request.POST.get("category")
        if category == "uncategorized":
            category_id = None
        else:
            option = next((item for item in categories if str(item.pk) == category), None)
            if option is None:
                raise ValidationError(_("请选择有效的分类。"))
            category_id = option.pk
        if action == "lock_category":
            changed = set_customer_category_hidden(request.user, customer.pk, category_id, hidden=True)
            return _("已对此客户隐藏此分类。") if changed else _("此分类已对此客户隐藏。")
        if action == "unlock_category":
            changed = set_customer_category_hidden(request.user, customer.pk, category_id, hidden=False)
            return _("已解锁此分类。单独隐藏的商品保持原有设置。") if changed else _("此分类已经解锁。")
        if action == "restore_category_products":
            restored = restore_customer_products(request.user, customer.pk, category_id=category_id)
            return _restored_visibility_message(restored)
        # Previously loaded forms can still submit the original per-product action.
        hidden = hide_customer_products(request.user, customer.pk, category_id=category_id)
    elif action in {"hide_products", "restore_products"}:
        group_id = forms.IntegerField(min_value=1, max_value=2**63 - 1)
        try:
            groups = {group_id.clean(value) for value in request.POST.getlist("groups")}
        except ValidationError:
            raise ValidationError(_("商品选择无效，请刷新后重新选择。")) from None
        if not groups:
            raise ValidationError(_("请至少勾选一件商品。"))
        if action == "restore_products":
            restored = restore_customer_products(request.user, customer.pk, group_ids=groups)
            return _restored_visibility_message(restored)
        hidden = hide_customer_products(request.user, customer.pk, group_ids=groups)
    else:
        raise ValidationError(_("请选择有效的批量操作。"))
    return (_("已为此客户隐藏 %(count)d 个商品规格。") % {"count": hidden} if hidden
            else _("所选商品已对此客户隐藏。"))


def _restored_visibility_message(restored):
    if restored:
        return _("已解除 %(count)d 个商品规格的单独隐藏。") % {"count": restored}
    return _("所选范围没有需要解除的单独隐藏。")


@admin_required
@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def customer_terms(request, pk):
    customer = get_object_or_404(_customer_accounts(), pk=pk)
    query = request.GET.get("q", "").strip()[:120]
    scope = request.GET.get("scope", "")
    if scope not in dict(SCOPE_CHOICES):
        scope = ""
    categories = list(InventoryCategory.objects.all())
    category = request.GET.get("category", "")
    if category != "uncategorized" and not any(str(item.pk) == category for item in categories):
        category = ""
    search = {key: value for key, value in {"q": query, "scope": scope, "category": category}.items() if value}
    if request.GET.get("page"):
        search["page"] = request.GET["page"]
    submitted = None
    bulk_error = ""
    if request.method == "POST" and "bulk_action" in request.POST:
        try:
            review = check_access_review(request, customer, categories=categories)
            if review is not None:
                return review
            notification = _save_bulk_visibility(request, customer, categories)
        except ValidationError as error:
            bulk_error = error.messages[0]
        else:
            messages.success(request, notification)
            if request.POST["bulk_action"] in {"hide_products", "restore_products"}:
                search["visibility_done"] = "1"
            return redirect(reverse(
                "factory:customer_terms", args=[customer.pk], query=search,
            ))
    elif request.method == "POST":
        submitted = CustomerTermsForm(request.POST, auto_id="id_terms_submitted_%s")
        if submitted.is_valid():
            values = submitted.cleaned_data
            try:
                review = check_access_review(
                    request, customer, sku_id=values["product"],
                    price_preview=lambda item, _: _preview_price(item, values),
                )
                if review is not None:
                    return review
                set_customer_offer(
                    request.user, customer.pk, values["product"],
                    price=values["price"], visibility=values["visibility"],
                    expected_currency=values["expected_currency"],
                    pricing_mode=values["pricing_mode"] or None,
                    adjustment=values["adjustment"], discount_kind=values["discount_kind"],
                    discount_value=values["discount_value"], expected_base_price=values["expected_base_price"],
                    explicit_rate=values["rate"] is not None,
                )
            except ValidationError as error:
                submitted.add_error(None, error)
            else:
                messages.success(request, _("此客户的商品价格和可见范围已保存。"))
                return redirect(reverse(
                    "factory:customer_terms", args=[customer.pk], query=search,
                    fragment=f"terms-{values['product']}",
                ))

    page = Paginator(_products_for_account(customer, query, scope, category), PAGE_SIZE).get_page(request.GET.get("page"))
    submitted_id = submitted.cleaned_data.get("product") if submitted else None
    rows, seen_groups = [], set()
    for product in page:
        row = _term_row(product, submitted if product.pk == submitted_id else None)
        row["group_selectable"] = product.group_id not in seen_groups
        seen_groups.add(product.group_id)
        rows.append(row)
    category_visibility = _category_visibility(customer, categories)
    uncategorized = category_visibility[-1]
    return render(request, "factory/customer_terms.html", {
        "customer": customer,
        "rows": rows,
        "page": page,
        "q": query,
        "scope": scope,
        "scope_choices": SCOPE_CHOICES,
        "categories": categories,
        "category": category,
        "has_uncategorized": bool(uncategorized["locked"] or uncategorized["total_count"]),
        "category_visibility_rows": [entry for entry in category_visibility if entry["locked"] or entry["hidden_count"]],
        "category_unlock_choices": [entry for entry in category_visibility if entry["locked"]],
        "category_lock_choices": [entry for entry in category_visibility if not entry["locked"]],
        "bulk_error": bulk_error,
        "visibility_done": request.method == "GET" and request.GET.get("visibility_done") == "1",
        "save_failed": submitted is not None,
    }, status=400 if submitted is not None or bulk_error else 200)
