from django import forms
from django.db import IntegrityError, connection, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required
from .factory_forms import MAX_VARIANTS, OPTION_INDEXES, VariantForm, _identity, clean_product_asin, product_asin_field
from .models import Product, ProductGroup


class ProductGroupChoice(forms.Form):
    group = forms.ModelChoiceField(label=_("商品"), queryset=ProductGroup.objects.filter(deleted_at__isnull=True))

    def __init__(self, *args, matches=None, **kwargs):
        super().__init__(*args, **kwargs)
        if matches is not None:
            self.fields["group"].queryset = matches
            self.fields["group"].label_from_instance = lambda group: f"{group.name} #{group.pk}"


class ProductNameChoice(forms.Form):
    product_name = forms.CharField(
        label=_("商品名称"), max_length=160,
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": _("搜索或输入名称")}),
    )


class IncomingVariantForm(VariantForm):
    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        for key in ("variant_id", "initial_stock", "image", "is_listed", "units_per_case"):
            self.fields.pop(key)
        self.fields["asin"] = product_asin_field()
        self.initial["asin"] = group.asin
        self.fields["asin"].disabled = bool(group.asin)
        for index in OPTION_INDEXES:
            key = f"option_value_{index}"
            if index <= len(group.option_names):
                self.fields[key].label = group.option_names[index - 1]
                self.fields[key].required = True
            else:
                self.fields.pop(key)
        self.order_fields(["asin"] + [f"option_value_{index}" for index in OPTION_INDEXES] + ["sku", "price", "currency"])
        self.group = group

    def clean_asin(self):
        return clean_product_asin(self.cleaned_data["asin"], self.group)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        options = [data[f"option_value_{index}"] for index in range(1, len(self.group.option_names) + 1)]
        siblings = list(self.group.variants.values_list("option_values", flat=True)) if self.group.pk else []
        if len(siblings) >= MAX_VARIANTS:
            raise forms.ValidationError(_("生成的变体超出本商品可添加的数量。"))
        signature = tuple(map(_identity, options))
        if any(signature == tuple(map(_identity, values)) for values in siblings):
            raise forms.ValidationError(_("SKU、ASIN 或规格组合已被使用。请检查变体后重试。"))
        if Product.objects.filter(sku__iexact=data["sku"]).exists():
            self.add_error("sku", _("该 SKU 已被使用。"))
        data["option_values"] = options
        return data


def _render(request, name_form, *, group=None, form=None, product=None, picker=None):
    template = "factory/incoming_variant_fields.html" if request.GET.get("fragment") == "1" else "factory/incoming_variant.html"
    return render(request, template, {
        "name_form": name_form, "picker": picker, "group": group, "form": form, "created_variant": product,
        "product_names": ProductGroup.objects.filter(deleted_at__isnull=True).order_by("name").values_list("name", flat=True).distinct(),
    })


def _create_incoming_group(group):
    if connection.vendor == "postgresql":
        # Serialize quick adds for the same name while preserving existing same-name catalog groups.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('incoming-variant:' || upper(%s), 0))",
                [group.name],
            )
    if ProductGroup.objects.filter(name__iexact=group.name, deleted_at__isnull=True).exists():
        raise forms.ValidationError(_("已有同名商品，请按名称查找后选择。"))
    group.save()
    return group


def _save_variant(group, data):
    group.asin = data["asin"]
    if not group.pk:
        group = _create_incoming_group(group)
    else:
        group.save(update_fields=["asin"])
    return Product.objects.create(group=group, name=group.name, sold_by_case=group.is_meat_category, **{
        key: data[key] for key in ("sku", "price", "currency", "option_values")
    })


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def incoming_variant_new(request):
    submitted = request.method == "POST"
    data = request.POST if submitted else request.GET
    name_form = ProductNameChoice(data if "product_name" in data else None)
    if "group" in data:
        picker = ProductGroupChoice(data)
        if not picker.is_valid():
            name_form = ProductNameChoice(data)
            name_form.add_error("product_name", _("该商品不存在。"))
            return _render(request, name_form)
        group = picker.cleaned_data["group"]
        name_form = ProductNameChoice({"product_name": group.name})
    elif name_form.is_valid():
        name = name_form.cleaned_data["product_name"]
        matches = ProductGroup.objects.filter(name__iexact=name, deleted_at__isnull=True)
        # A submitted name came from a new-product preview. The save rechecks for conflicts.
        groups = list(matches[:2]) if not submitted else []
        if len(groups) == 2:
            return _render(request, name_form, picker=ProductGroupChoice(matches=matches))
        group = groups[0] if groups else ProductGroup(name=name, option_names=[str(_("规格"))])
    else:
        return _render(request, name_form)

    if not submitted:
        return _render(request, name_form, group=group, form=IncomingVariantForm(group=group))

    try:
        with transaction.atomic():
            if group.pk:
                group = ProductGroup.objects.select_for_update().filter(pk=group.pk, deleted_at__isnull=True).first()
                if group is None:
                    name_form.add_error("product_name", _("该商品不存在。"))
                    return _render(request, name_form)
            form = IncomingVariantForm(request.POST, group=group)
            if not form.is_valid():
                return _render(request, name_form, group=group, form=form)
            product = _save_variant(group, form.cleaned_data)
    except forms.ValidationError as error:
        name_form.add_error("product_name", error)
        return _render(request, name_form)
    except IntegrityError:
        form.add_error(None, _("SKU、ASIN 或规格组合已被使用。请检查变体后重试。"))
        return _render(request, name_form, group=form.group, form=form)

    if request.GET.get("fragment") == "1":
        return JsonResponse({"id": str(product.pk), "label": " · ".join(
            value for value in (group.name, product.variant_label, product.sku) if value
        )})
    return _render(request, name_form, group=group, product=product)
