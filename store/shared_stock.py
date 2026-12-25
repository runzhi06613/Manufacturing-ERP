"""One physical SKU can support multiple independently priced sales links."""
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required, is_factory
from .audit import record
from .models import Order, Product, ProductGroup


def _constraints(product):
    if product.stock or product.reserved:
        return _("只有实物库存和占用均为零的销售 SKU 才可设置来源。请保留原 SKU 作为库存来源，另建零库存销售 SKU。")
    if product.stock_aliases.exists():
        return _("此 SKU 已是其他商品的库存来源，请先解除下方关联。")
    if product.order_lines.filter(order__status__in=(
            Order.Status.PENDING, Order.Status.DISPATCHED, Order.Status.TRANSIT)).exists():
        return _("此销售 SKU 仍有待出库、已出库或待结算订单，暂不能更改库存来源。")
    if product.incoming_stock.filter(received_at__isnull=True).exists():
        return _("此 SKU 有未入库的在途记录，请先核对。")
    return ""


def _candidates(product):
    return Product.objects.filter(
        group__deleted_at__isnull=True, stock_source__isnull=True, sold_by_case=product.sold_by_case,
        units_per_case=product.units_per_case, price_per_pound=product.price_per_pound,
    ).exclude(pk=product.pk)


@transaction.atomic
def configure_stock_source(actor, pk, source_id, *, expected):
    if not is_factory(actor):
        raise PermissionDenied
    ids = {pk, source_id, expected} - {None}
    # Same lock order as catalog edits and soft deletion: group, then SKU.
    group_ids = Product.objects.filter(pk__in=ids).order_by().values("group_id")
    groups = set(ProductGroup.objects.select_for_update().filter(
        pk__in=group_ids, deleted_at__isnull=True,
    ).order_by("pk").values_list("pk", flat=True))
    rows = {p.pk: p for p in Product.objects.select_for_update().filter(
        pk__in=ids, group_id__in=groups,
    ).order_by("pk")}
    if rows.keys() != ids or rows[pk].stock_source_id != expected:
        raise ValidationError(_("库存来源已变化，请重新核对。"))
    product = rows[pk]
    if source_id == expected:
        return
    if error := _constraints(product):
        raise ValidationError(error)
    if source_id and not _candidates(product).filter(pk=source_id).exists():
        raise ValidationError(_("请选择同一库存单位、每箱件数和计价方式的独立 SKU，不能形成循环或多级共享。"))
    product.stock_source_id = source_id
    product.save(update_fields=["stock_source"])
    record(actor, "update", product, {"stock_source_id": expected}, {"stock_source_id": source_id})


class SourceForm(forms.Form):
    expected = forms.IntegerField(required=False, min_value=1, max_value=2**63-1, widget=forms.HiddenInput)
    source = forms.IntegerField(min_value=0, max_value=2**63-1)
    confirm = forms.BooleanField(label=_("已核对两个 SKU 对应同一种实物，确认更改库存来源"))


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def shared_stock(request, pk):
    product = get_object_or_404(Product.objects.select_related("stock_source"), pk=pk, group__deleted_at__isnull=True)
    form = SourceForm(request.POST if request.method == "POST" else None, initial={"expected": product.stock_source_id})
    if form.is_valid():
        try:
            configure_stock_source(request.user, pk, form.cleaned_data["source"] or None,
                                   expected=form.cleaned_data["expected"])
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, _("库存来源已更新，原有价格、库存和流水均已保留。"))
            return redirect("factory:product_detail", pk=pk)
    q = request.GET.get("q", "").strip()[:160]
    candidates = _candidates(product)
    if q:
        candidates = candidates.filter(Q(sku__icontains=q) | Q(name__icontains=q) | Q(group__asin__icontains=q))
    return render(request, "factory/shared_stock.html", {
        "product": product, "form": form, "blocked": _constraints(product), "q": q,
        "candidates": candidates.order_by("sku", "pk")[:100],
        "aliases": product.stock_aliases.order_by("sku", "pk"),
    })
