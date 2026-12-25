from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _, ngettext
from django.views.decorators.http import require_http_methods

from .access import factory_required
from .edit_navigation import redirect_after_edit
from .models import MAX_QUANTITY, ProductGroup, StockMovement
from .product_lifecycle import _inventory_location
from .services import adjust_group_stock


def stock_inventory_return(source, group_id=None):
    """Restore only inventory filters, deriving the expanded group from the edited record."""
    path = reverse("factory:products")
    if source == path or source.startswith(f"{path}?"):
        return _inventory_location(source, group_id)
    return ""


class GroupStockAdjustmentForm(forms.Form):
    token = forms.UUIDField(widget=forms.HiddenInput)
    kind = forms.ChoiceField(
        label=_("操作"),
        choices=(
            (StockMovement.Kind.RECEIPT, _("增加库存")),
            (StockMovement.Kind.ISSUE, _("减少库存")),
        ),
    )
    quantity = forms.IntegerField(
        label=_("数量"), min_value=1, max_value=MAX_QUANTITY,
        help_text=_("每个选中的规格各增减此数量。"),
    )
    note = forms.CharField(label=_("操作说明"), max_length=300, required=False)
    product_ids = forms.TypedMultipleChoiceField(
        widget=forms.CheckboxSelectMultiple,
        coerce=int,
        error_messages={"required": _("请至少选择一个规格。")},
    )

    def __init__(self, variants, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product_ids"].choices = [(variant.pk, variant.sku) for variant in variants]
        if not self.is_bound:
            self.initial["token"] = uuid4()
            self.initial["product_ids"] = [variant.pk for variant in variants]


@factory_required
@require_http_methods(["GET", "POST"])
def group_stock_adjustment(request, pk):
    group = get_object_or_404(ProductGroup, pk=pk, deleted_at__isnull=True)
    back_url = stock_inventory_return(request.GET.get("return_to", ""), group.pk) or reverse("factory:products")
    variants = list(group.variants.filter(stock_source_id__isnull=True).order_by("pk"))
    if not variants:
        messages.warning(request, _("请在共享库存的来源 SKU 登记库存。"))
        return redirect(back_url)
    form = GroupStockAdjustmentForm(variants, request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            batch = adjust_group_stock(request.user, group.pk, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            count = batch.movements.count()
            messages.success(
                request,
                ngettext(
                    "已登记 %(count)d 个规格的库存变动。",
                    "已登记 %(count)d 个规格的库存变动。",
                    count,
                ) % {"count": count},
            )
            return redirect_after_edit(request, back_url)
    return render(request, "factory/group_stock_adjustment.html", {
        "group": group,
        "back_url": back_url,
        "form": form,
        "operation_fields": [form[name] for name in ("kind", "quantity", "note")],
        "choices": list(zip(variants, form["product_ids"], strict=True)),
    })
