from json import dumps

from django import forms
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required
from .factory_forms import (
    BaseVariantFormSet, MAX_VARIANTS, OPTION_INDEXES, ProductGroupForm, VariantForm, _identity, bind_legacy_asin,
)
from .incoming_variant import ProductGroupChoice, ProductNameChoice, _create_incoming_group
from .models import Product, ProductGroup


class IncomingVariantAxesForm(ProductGroupForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key in ("name", "category", "extra_categories", "english_name", "image", "remove_image"):
            self.fields.pop(key, None)
        if self.group:
            for field in self.option_fields:
                field.field.disabled = True
            self.fields["asin"].disabled = bool(self.group.asin)


class IncomingBatchVariantForm(VariantForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key in ("initial_stock", "image", "is_listed"):
            self.fields.pop(key, None)


class BaseIncomingBatchVariantFormSet(BaseVariantFormSet):
    def __init__(self, *args, existing_combinations, limit, **kwargs):
        super().__init__(*args, products=(), **kwargs)
        self.existing_combinations = {tuple(map(_identity, values)) for values in existing_combinations}
        self.max_num = limit

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        variants = [row for row in self.forms if row.cleaned_data]
        for row in variants:
            data = row.cleaned_data
            if tuple(map(_identity, data["option_values"])) in self.existing_combinations:
                row.add_error(None, _("每个规格组合只能有一个变体。"))


IncomingBatchVariantFormSet = forms.formset_factory(
    IncomingBatchVariantForm, formset=BaseIncomingBatchVariantFormSet,
    extra=0, min_num=1, max_num=MAX_VARIANTS, validate_min=True, validate_max=True,
    absolute_max=MAX_VARIANTS,
)


def _limit(request):
    try:
        limit = int(request.GET.get("limit", MAX_VARIANTS))
    except ValueError:
        limit = MAX_VARIANTS
    return max(0, min(MAX_VARIANTS, limit))


def _pick_group(data, submitted):
    if "group" in data:
        picker = ProductGroupChoice(data)
        if picker.is_valid():
            group = picker.cleaned_data["group"]
            return ProductNameChoice({"product_name": group.name}), group, None
        name_form = ProductNameChoice(data)
        name_form.add_error("product_name", _("该商品不存在。"))
        return name_form, None, None

    name_form = ProductNameChoice(data if "product_name" in data else None)
    if not name_form.is_valid():
        return name_form, None, None
    name = name_form.cleaned_data["product_name"]
    matches = ProductGroup.objects.filter(name__iexact=name, deleted_at__isnull=True)
    if submitted:
        return name_form, ProductGroup(name=name), None
    groups = list(matches[:2])
    if len(groups) == 2:
        return name_form, None, ProductGroupChoice(matches=matches)
    return name_form, groups[0] if groups else ProductGroup(name=name), None


def _render(request, name_form, **context):
    template = (
        "factory/incoming_variants_batch_fields.html" if request.GET.get("fragment") == "1"
        else "factory/incoming_variants_batch.html"
    )
    return render(request, template, {
        "name_form": name_form,
        "product_names": ProductGroup.objects.filter(deleted_at__isnull=True).order_by("name").values_list("name", flat=True).distinct(),
        "limit": _limit(request),
        "existing_combinations": "[]",
        **context,
    })


def _forms(group, data, limit):
    existing = list(group.variants.values_list("option_values", flat=True)) if group.pk else []
    capacity = min(limit, max(0, MAX_VARIANTS - len(existing)))
    if existing and not group.option_names:
        capacity = 0
    form = IncomingVariantAxesForm(bind_legacy_asin(data, group), group=group if group.pk else None)
    option_names = (
        group.option_names if group.pk or data is None
        else [data.get(f"option_name_{index}", "").strip() for index in OPTION_INDEXES]
    )
    formset = IncomingBatchVariantFormSet(
        data, prefix="variants", option_names=option_names,
        existing_combinations=existing, limit=capacity,
    ) if capacity > 0 else None
    return {
        "group": group,
        "form": form,
        "formset": formset,
        "max_variants": capacity,
        "existing_combinations": dumps([
            [*values, *([""] * (len(OPTION_INDEXES) - len(values)))] for values in existing
        ]),
    }


def _save_batch(group, form_data, forms):
    group.asin = form_data["asin"]
    if not group.pk:
        group.option_names = [name for name in form_data["option_names"] if name]
        group = _create_incoming_group(group)
    else:
        group.save(update_fields=["asin"])
    fields = ("sku", "price", "currency", "option_values")
    sold_by_case = group.is_meat_category
    return Product.objects.bulk_create([
        Product(group=group, name=group.name, sold_by_case=sold_by_case,
                **{key: row.cleaned_data[key] for key in fields})
        for row in forms if row.cleaned_data
    ])


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def incoming_variants_batch(request):
    submitted = request.method == "POST"
    name_form, group, picker = _pick_group(request.POST if submitted else request.GET, submitted)
    if group is None:
        return _render(request, name_form, picker=picker)
    limit = _limit(request)
    if not submitted:
        return _render(request, name_form, **_forms(group, None, limit))

    try:
        with transaction.atomic():
            if group.pk:
                group = ProductGroup.objects.select_for_update().filter(pk=group.pk, deleted_at__isnull=True).first()
                if group is None:
                    name_form.add_error("product_name", _("该商品不存在。"))
                    return _render(request, name_form)
            context = _forms(group, request.POST, limit)
            form, formset = context["form"], context["formset"]
            if formset is None:
                return _render(request, name_form, **context)
            valid = form.is_valid()
            if not formset.is_valid() or not valid:
                return _render(request, name_form, **context)
            variants = _save_batch(group, form.cleaned_data, formset.forms)
    except forms.ValidationError as error:
        form.add_error(None, error)
        return _render(request, name_form, **context)
    except IntegrityError:
        form.add_error(None, _("SKU、ASIN 或规格组合已被使用。请检查变体后重试。"))
        return _render(request, name_form, **context)

    if request.GET.get("fragment") == "1":
        return JsonResponse({"variants": [
            {"id": str(product.pk), "label": " · ".join(
                value for value in (product.group.name, product.variant_label, product.sku) if value
            )}
            for product in variants
        ]})
    return _render(request, name_form, created_variants=variants)
