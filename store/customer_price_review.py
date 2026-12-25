from itertools import islice
from sys import maxsize

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Prefetch, Q
from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import admin_required
from .catalog_discounts import rate_from_percent
from .catalog_pricing import offer_basis, offer_price
from .customer_identity import CustomerChoice
from .models import CustomerDiscount, CustomerCategoryRestriction, Product, ProductCustomerOffer, ProductGroup
from .xlsx_exports import xlsx_download


PAGE_SIZE = 30
DETAIL_ROWS = 8
User = get_user_model()


def _products():
    return Product.objects.filter(group__deleted_at__isnull=True).select_related("group__category").order_by(
        "group__name", "group_id", "sku", "pk",
    )


def _accounts():
    from .factory import _customer_accounts

    return _customer_accounts().only("pk", "username", "first_name", "is_active").order_by("username", "pk")


class CustomerPriceReviewForm(forms.Form):
    q = forms.CharField(label=gettext_lazy("搜索商品"), max_length=120, required=False,
                        widget=forms.TextInput(attrs={"type": "search"}))
    customer = CustomerChoice(
        label=gettext_lazy("客户账号"), queryset=User.objects.none(), required=False,
        empty_label=gettext_lazy("所有客户账号"),
    )
    account_scope = forms.ChoiceField(label=gettext_lazy("账号范围"), required=False, choices=(
        ("active", gettext_lazy("仅启用账号")), ("all", gettext_lazy("所有账号（含停用）")),
    ))
    risk = forms.ChoiceField(label=gettext_lazy("核价结果"), required=False, choices=(
        ("", gettext_lazy("全部核价结果")),
        ("below", gettext_lazy("低于成本")),
        ("missing", gettext_lazy("缺少成本价")),
        ("base_changed", gettext_lazy("统一售价已变")),
    ))
    product = forms.ModelChoiceField(queryset=Product.objects.none(), required=False, widget=forms.HiddenInput)
    group = forms.ModelChoiceField(queryset=ProductGroup.objects.none(), required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customer"].queryset = _accounts()
        self.fields["product"].queryset = _products()
        self.fields["group"].queryset = ProductGroup.objects.filter(deleted_at__isnull=True)

    def clean(self):
        data = super().clean()
        if data.get("product") and data.get("group"):
            raise forms.ValidationError(_("请单独选择一个规格或一个商品范围。"))
        return data


def _effective_visibility(product, customer, offer, category_hidden):
    visibility = ProductCustomerOffer.Visibility
    if not (product.is_listed and customer.is_active) or category_hidden:
        return False
    if offer and offer.visibility != visibility.DEFAULT:
        return offer.visibility == visibility.VISIBLE
    return not product.customers_only


def _unit(product):
    if product.price_per_pound:
        return _("每磅")
    if product.sold_by_case:
        return _("每箱")
    return _("每件")


def _row(product, customer, offer, unit, category_hidden):
    explicit = offer and offer.price is not None
    price = offer_price(offer, product) if explicit else product.discounted_price
    default_discount = not explicit and (product.account_percentage or product.discount_kind)
    reference = offer.calculation_base if offer else None
    cost = product.cost_price
    difference = price - cost if cost is not None else None
    if reference is not None:
        method = _("加减价与折扣")
    elif explicit:
        method = _("固定专属价")
    elif default_discount:
        method = _("客户默认折扣") if product.account_percentage else _("单品折扣")
    else:
        method = _("统一售价")
    if default_discount:
        kind = "percent" if product.account_percentage else product.discount_kind
        value = product.account_percentage or product.discount_value
    else:
        kind = offer.discount_kind if reference is not None else ""
        value = offer.discount_value if kind else None
    return {
        "product": product,
        "customer": customer,
        "customer_price": price,
        "pricing_method": method,
        "calculation_base": offer_basis(offer, product),
        "price_adjustment": offer.price_adjustment if reference is not None else None,
        "discount_kind": kind,
        "discount_type": _("折数") if kind == "percent" else Product.DiscountKind(kind).label if kind else "",
        "discount_value": rate_from_percent(value) if kind == "percent" else value,
        "price_difference": price - product.price,
        "fixed_price": reference is None and offer is not None and offer.price is not None,
        "cost": cost,
        "cost_difference": difference,
        "below_cost": difference is not None and difference < 0,
        "base_changed": reference is not None and reference != product.price,
        "visible": _effective_visibility(product, customer, offer, category_hidden),
        "category_hidden": category_hidden,
        "unit": unit,
    }


def _matches_risk(row, risk):
    return (
        (not risk)
        or (risk == "below" and row["below_cost"])
        or (risk == "missing" and row["cost"] is None)
        or (risk == "base_changed" and row["base_changed"])
    )


def _review_rows(products, accounts, risk=""):
    if not accounts:
        return
    customer_ids = [account.pk for account in accounts]
    percentages = dict(CustomerDiscount.objects.filter(customer_id__in=customer_ids).values_list("customer_id", "percent"))
    locks = set(CustomerCategoryRestriction.objects.filter(customer_id__in=customer_ids)
                .values_list("customer_id", "category_id"))
    offers = ProductCustomerOffer.objects.filter(customer_id__in=customer_ids).only(
        "product_id", "customer_id", "visibility", "price", "calculation_base", "price_adjustment",
        "discount_kind", "discount_value",
    )
    products = products.prefetch_related(
        Prefetch("customer_offers", queryset=offers, to_attr="review_offers"), "group__extra_categories"
    )
    for product in products.iterator(chunk_size=80):
        by_customer = {offer.customer_id: offer for offer in product.review_offers}
        unit = _unit(product)
        sections = [product.group.category, *product.group.extra_categories.all()]
        internal = any(section and section.is_internal for section in sections)
        for account in accounts:
            category_hidden = internal or any((account.pk, c.pk if c else None) in locks for c in sections)
            product.account_percentage = percentages.get(account.pk)
            row = _row(product, account, by_customer.get(account.pk), unit, category_hidden)
            if _matches_risk(row, risk):
                yield row


def product_price_preview(*, product=None, group=None):
    if product:
        if product.group.deleted_at is not None:
            return None
        scope = {"product": product.pk, "account_scope": "all"}
        products = _products().filter(pk=product.pk)
    else:
        if group.deleted_at is not None:
            return None
        scope = {"group": group.pk, "account_scope": "all"}
        products = _products().filter(group=group)
    accounts = list(_accounts().order_by("-is_active", "username", "pk")[:DETAIL_ROWS + 1])
    rows = list(islice(_review_rows(products, accounts), DETAIL_ROWS + 1))
    return {
        "rows": rows[:DETAIL_ROWS],
        "has_more": len(rows) > DETAIL_ROWS,
        "show_product": group is not None,
        "review_url": reverse("factory:customer_price_review", query=scope),
        "export_url": reverse("factory:customer_price_review", query={**scope, "export": "xlsx"}),
    }


def _filtered_products(data):
    products = _products()
    if data.get("product"):
        products = products.filter(pk=data["product"].pk)
    if data.get("group"):
        products = products.filter(group=data["group"])
    if query := data.get("q"):
        products = products.filter(
            Q(name__icontains=query) | Q(group__name__icontains=query) | Q(sku__icontains=query)
            | Q(group__asin__icontains=query) | Q(legacy_asin__icontains=query)
        )
    return products


def _filtered_accounts(data):
    accounts = _accounts()
    if customer := data.get("customer"):
        return list(accounts.filter(pk=customer.pk))
    if data.get("account_scope") != "all":
        accounts = accounts.filter(is_active=True)
    return list(accounts)


def _excel_row(row):
    product, customer = row["product"], row["customer"]
    if row["cost"] is None:
        check = _("缺少成本价")
    elif row["below_cost"]:
        check = _("低于成本")
    else:
        check = _("不低于成本")
    return (
        customer.username, customer.first_name, _("已启用") if customer.is_active else _("已停用"),
        product.name, product.variant_label, product.sku, product.asin, product.currency,
        row["unit"], product.price, row["pricing_method"], row["calculation_base"], row["price_adjustment"],
        row["discount_type"], row["discount_value"], row["customer_price"], row["cost"], row["cost_difference"],
        _("可见") if row["visible"] else _("不可见"), check,
        _("是") if row["base_changed"] else _("否"), row["price_difference"],
        _("整类已隐藏") if row["category_hidden"] else "",
    )


def _excel_export(rows):
    columns = (
        (_("客户账号"), 24), (_("客户名称"), 28), (_("账号状态"), 15), (_("商品名称"), 36),
        (_("规格"), 26), ("SKU", 28), ("ASIN", 17), (_("币种"), 12), (_("计价单位"), 14),
        (_("统一售价"), 16), (_("定价方式"), 19), (_("计算时统一售价"), 19), (_("加减价"), 16),
        (_("折扣方式"), 16), (_("折扣值"), 16), (_("客户价"), 16), (_("成本价"), 16),
        (_("单价减成本"), 16), (_("可见性"), 14), (_("核价结果"), 18), (_("统一售价已变"), 18),
        (_("与统一售价差额"), 19), (_("分类可见规则"), 18),
    )
    return xlsx_download(
        columns, (_excel_row(row) for row in rows), filename="customer-price-review.xlsx",
        sheet_title=_("客户价格核查"), text_columns=(1, 6, 7),
    )


@admin_required
@never_cache
@require_GET
def customer_price_review(request):
    form = CustomerPriceReviewForm(request.GET)
    if not form.is_valid():
        return render(request, "factory/customer_price_review.html", {"form": form}, status=400)
    data = form.cleaned_data
    products = _filtered_products(data)
    accounts = _filtered_accounts(data)
    rows = _review_rows(products, accounts, risk=data["risk"])
    if request.GET.get("export") == "xlsx":
        return _excel_export(rows)
    try:
        page = forms.IntegerField(min_value=1, max_value=maxsize // PAGE_SIZE).clean(request.GET.get("page", 1))
    except forms.ValidationError:
        page = 1
    start = (page - 1) * PAGE_SIZE
    paginated = list(islice(rows, start, start + PAGE_SIZE + 1))
    return render(request, "factory/customer_price_review.html", {
        "form": form,
        "rows": paginated[:PAGE_SIZE],
        "show_product": True,
        "page_number": page,
        "previous_page": page - 1 if page > 1 else None,
        "next_page": page + 1 if len(paginated) > PAGE_SIZE else None,
        "scope_product": data.get("product"),
        "scope_group": data.get("group"),
    })
