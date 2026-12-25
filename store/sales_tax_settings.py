from decimal import Decimal
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.http import require_GET, require_POST

from .access import factory_required
from .audit import record
from .models import Product, ProductGroup, SalesTaxSettings


GROUP_ID = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
STATUS = {"taxable": True, "untaxed": False}


class RateField(forms.DecimalField):
    def __init__(self, label):
        super().__init__(
            label=label,
            required=False,
            min_value=Decimal("0"),
            max_value=Decimal("100"),
            max_digits=6,
            decimal_places=3,
            widget=forms.NumberInput(attrs={"inputmode": "decimal"}),
        )


class DefaultRateForm(forms.Form):
    default_rate = RateField(gettext_lazy("默认税率（%）"))


class VariantRateForm(forms.Form):
    sales_tax_rate = RateField(gettext_lazy("SKU 自定义税率（%）"))


def _filters(request):
    q = request.GET.get("q", "").strip()[:120]
    status = request.GET.get("status", "")
    try:
        group_id = GROUP_ID.clean(request.GET.get("group"))
    except ValidationError:
        raise Http404 from None
    query = {}
    if q:
        query["q"] = q
    if status in STATUS:
        query["status"] = status
    if group_id is not None:
        query["group"] = group_id
    return query


def _render_settings(request, filters, *, default_rate_form=None, rate_error_product_id=None,
                     rate_error_form=None, status=200):
    groups = ProductGroup.objects.filter(deleted_at__isnull=True)
    group = get_object_or_404(groups, pk=filters["group"]) if "group" in filters else None
    variants = Product.objects.filter(group__in=groups).select_related("group")
    if group is not None:
        variants = variants.filter(group=group)
    if q := filters.get("q"):
        variants = variants.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(group__asin__icontains=q) | Q(legacy_asin__icontains=q))
    if selected_status := filters.get("status"):
        variants = variants.filter(taxable=STATUS[selected_status])
    page = Paginator(variants.order_by("name", "sku", "pk"), 24).get_page(request.GET.get("page"))
    if page.number > 1:
        filters["page"] = page.number
    default_rate = SalesTaxSettings.objects.filter(pk=1).values_list("default_rate", flat=True).first()
    if default_rate_form is None:
        default_rate_form = DefaultRateForm(initial={"default_rate": default_rate})
    return render(request, "factory/sales_tax_settings.html", {
        "page": page, "group": group, "filters": filters, "settings_active": True,
        "update_query": f"?{urlencode(filters)}" if filters else "",
        "default_rate": default_rate, "default_rate_form": default_rate_form,
        "rate_error_product_id": rate_error_product_id, "rate_error_form": rate_error_form,
    }, status=status)


def _return_to_settings(request, filters):
    if (page := request.GET.get("page", "")[:10]).isdecimal():
        filters["page"] = page
    return redirect(reverse("factory:sales_tax_settings", query=filters))


def _update_rate(actor, instance, field, rate):
    previous = getattr(instance, field)
    if previous == rate:
        return
    setattr(instance, field, rate)
    instance.save(update_fields=[field])
    before = {field: format(previous, ".3f") if previous is not None else None}
    after = {field: format(rate, ".3f") if rate is not None else None}
    record(actor, "update", instance, before, after)


@factory_required
@require_GET
def sales_tax_settings(request):
    return _render_settings(request, _filters(request))


@factory_required
@require_POST
@transaction.atomic
def sales_tax_default_update(request):
    filters = _filters(request)
    if "default_rate" not in request.POST:
        raise Http404
    if "group" in filters:
        get_object_or_404(ProductGroup.objects.filter(deleted_at__isnull=True), pk=filters["group"])
    form = DefaultRateForm(request.POST)
    if not form.is_valid():
        return _render_settings(request, filters, default_rate_form=form, status=400)
    rate = form.cleaned_data["default_rate"]
    settings_rows = SalesTaxSettings.objects.select_for_update()
    if rate is None:
        tax_settings = settings_rows.filter(pk=1).first()
    else:
        tax_settings, _created = settings_rows.get_or_create(pk=1)
    if tax_settings is not None:
        _update_rate(request.user, tax_settings, "default_rate", rate)
    messages.success(request, _("默认税率已保存。"))
    return _return_to_settings(request, filters)


@factory_required
@require_POST
@transaction.atomic
def sales_tax_update(request, pk):
    filters = _filters(request)
    value = request.POST.get("taxable")
    rate_update = "sales_tax_rate" in request.POST
    if (rate_update and value is not None) or (not rate_update and value not in ("0", "1")):
        raise Http404
    product_group = get_object_or_404(Product.objects.values_list("group_id", flat=True), pk=pk)
    group = get_object_or_404(ProductGroup.objects.select_for_update(), pk=product_group, deleted_at__isnull=True)
    product = get_object_or_404(group.variants.select_for_update(), pk=pk)
    if "group" in filters and group.pk != filters["group"]:
        raise Http404

    if rate_update:
        form = VariantRateForm(request.POST, auto_id=f"id_tax_rate_{pk}_%s")
        if not form.is_valid():
            return _render_settings(request, filters, rate_error_product_id=pk, rate_error_form=form, status=400)
        _update_rate(request.user, product, "sales_tax_rate", form.cleaned_data["sales_tax_rate"])
        messages.success(request, _("SKU 自定义税率已保存。"))
    else:
        taxable = value == "1"
        if product.taxable != taxable:
            before = {"taxable": product.taxable}
            product.taxable = taxable
            product.save(update_fields=["taxable"])
            record(request.user, "update", product, before, {"taxable": taxable})
        messages.success(request, _("应税标记已保存。"))
    return _return_to_settings(request, filters)
