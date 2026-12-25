from uuid import UUID, uuid4, uuid5

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .access import factory_required
from .catalog_codes import asin_match
from .models import MAX_QUANTITY, InventoryCategory, Product, ProductGroup, StockAdjustmentBatch, StockMovement
from .services import change_stock


PAGE_SIZE = 24
QUOTE_SALT = "store.warehouse_counts"
QUOTE_MAX_AGE = 30 * 60


class StocktakeForm(forms.Form):
    note = forms.CharField(label=_("操作说明"), max_length=300, required=False)

    def __init__(self, products, data=None):
        super().__init__(data)
        self.products = products
        for product in products:
            self.fields[f"count_{product.pk}"] = forms.IntegerField(
                label=_("实盘数量 · %(sku)s") % {"sku": product.sku},
                min_value=0, max_value=MAX_QUANTITY, required=False,
                widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
            )

    def clean(self):
        cleaned = super().clean()
        if any(name.startswith("count_") and name not in self.fields and self.data[name] for name in self.data):
            raise ValidationError(_("盘点列表已变化，请重新核对商品。"))
        if not self.errors and all(cleaned.get(f"count_{item.pk}") is None for item in self.products):
            raise ValidationError(_("请填写至少一个 SKU 的实盘数量。"))
        return cleaned


def _count_page(request, categories):
    q = request.GET.get("q", "").strip()[:160]
    category = request.GET.get("category", "").strip()[:24]
    category = category if category in {"uncategorized", *(str(item.pk) for item in categories)} else ""
    products = Product.objects.filter(group__deleted_at__isnull=True, stock_source_id__isnull=True).select_related("group")
    if q:
        products = products.filter(Q(group__name__icontains=q) | Q(sku__icontains=q) | asin_match(q))
    if category == "uncategorized":
        products = products.filter(group__category__isnull=True)
    elif category:
        products = products.filter(group__category_id=category)
    page = Paginator(products.order_by("group__name", "sku", "pk"), PAGE_SIZE).get_page(request.GET.get("page"))
    return page, q, category


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def stocktake(request):
    categories = list(InventoryCategory.objects.all())
    page, q, category = _count_page(request, categories)
    products = list(page.object_list)
    form = StocktakeForm(products, request.POST if request.method == "POST" else None)
    if form.is_valid():
        rows = []
        for product in products:
            actual = form.cleaned_data[f"count_{product.pk}"]
            if actual is not None:
                rows.append({
                    "id": product.pk, "group": product.group_id, "sku": product.sku, "name": product.group.name,
                    "variant": product.variant_label, "stock": product.stock, "reserved": product.reserved,
                    "actual": actual, "delta": actual - product.stock,
                })
        query = {"page": page.number}
        if q:
            query["q"] = q
        if category:
            query["category"] = category
        quote = signing.dumps({
            "actor": request.user.pk, "batch": uuid4().hex, "rows": rows,
            "note": form.cleaned_data["note"], "query": query,
        }, salt=QUOTE_SALT, compress=True)
        return render(request, "factory/warehouse_stocktake_review.html", {
            "rows": rows, "quote": quote, "note": form.cleaned_data["note"],
            "back_url": reverse("factory:warehouse_stocktake", query=query),
            "changed": sum(row["delta"] != 0 for row in rows),
        })
    return render(request, "factory/warehouse_stocktake.html", {
        "page": page, "q": q, "category": category, "categories": categories, "form": form,
        "fields": [(product, form[f"count_{product.pk}"]) for product in products],
    })


@transaction.atomic
def _apply_counts(actor, quote):
    rows = sorted(quote["rows"], key=lambda row: row["id"])
    batch = UUID(quote["batch"])
    tokens = {row["id"]: uuid5(batch, str(row["id"])) for row in rows}
    groups = {row["group"] for row in rows}

    # Keep the group-before-product lock order used by the catalog editor and stock service.
    locked_groups = {group.pk: group for group in ProductGroup.objects.select_for_update().filter(
        pk__in=groups,
    ).order_by("pk")}
    processed = StockAdjustmentBatch.objects.filter(actor=actor, token__in=tokens.values()).count()
    if processed == len(rows):
        return
    if processed or locked_groups.keys() != groups or any(group.deleted_at for group in locked_groups.values()):
        raise ValidationError(_("所选规格已变更，请刷新页面后再试。"))

    products = {product.pk: product for product in Product.objects.select_for_update().filter(
        pk__in=tokens,
    ).order_by("pk")}
    for row in rows:
        product = products.get(row["id"])
        if not product or (product.group_id, product.sku, product.stock, product.reserved) != (
            row["group"], row["sku"], row["stock"], row["reserved"],
        ):
            raise ValidationError(_("SKU %(sku)s 的库存或规格已变化，请重新核对本批盘点。") % {"sku": row["sku"]})
    note = quote["note"] or str(_("批量盘点"))
    for row in rows:
        change_stock(actor, row["id"], StockMovement.Kind.COUNT, row["actual"], note, token=tokens[row["id"]])


@factory_required
@never_cache
@require_POST
def stocktake_confirm(request):
    try:
        quote = signing.loads(request.POST.get("quote", ""), salt=QUOTE_SALT, max_age=QUOTE_MAX_AGE)
        if not isinstance(quote, dict) or quote.get("actor") != request.user.pk:
            raise signing.BadSignature
    except signing.BadSignature:
        messages.error(request, _("盘点核对已失效，请重新核对。"))
        return redirect("factory:warehouse_stocktake")

    back_url = reverse("factory:warehouse_stocktake", query=quote["query"])
    try:
        _apply_counts(request.user, quote)
    except ValidationError as error:
        return render(request, "factory/warehouse_stocktake_review.html", {
            "rows": quote["rows"], "note": quote["note"], "back_url": back_url, "error": error.messages[0],
            "changed": sum(row["delta"] != 0 for row in quote["rows"]),
        }, status=409)

    messages.success(request, _("已确认 %(count)s 个 SKU 的盘点，登记 %(moves)s 条库存变动。") % {
        "count": len(quote["rows"]), "moves": sum(row["delta"] != 0 for row in quote["rows"]),
    })
    return redirect(back_url)
