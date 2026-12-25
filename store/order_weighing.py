from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required, is_factory
from .audit import record
from .models import Order, OrderLine
from .order_tax import calculate_tax
from .order_edits import parse_case_weights


def weighable_order_lines(order):
    if order.status != Order.Status.PENDING:
        return []
    return [line for line in order.lines.all() if line.price_per_pound]


def _weight_field(line):
    return f"weights_{line.pk}"


class OrderWeightForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    def __init__(self, data, order, lines):
        super().__init__(data, initial={"revision": order.warehouse_revision})
        self.lines = lines
        for line in lines:
            self.fields[_weight_field(line)] = forms.CharField(
                label=_("%(name)s · %(sku)s") % {"name": line.name, "sku": line.sku},
                help_text=_("本批 %(quantity)s 箱。按拣货顺序每箱填写一个磅数，用换行、空格或逗号分隔。")
                % {"quantity": line.quantity},
                widget=forms.Textarea(attrs={"rows": 3}),
                initial="\n".join(line.case_weights),
            )

    def clean(self):
        data = super().clean()
        weights = {}
        for line in self.lines:
            field = _weight_field(line)
            if field not in data:
                continue
            try:
                values = parse_case_weights(data[field])
                if len(values) != line.quantity:
                    raise ValidationError(_("实际磅数必须与本批箱数逐一对应。"))
            except ValidationError as error:
                self.add_error(field, error)
            else:
                weights[line.pk] = values
        data["weights"] = weights
        return data


def _snapshot(order, weighted_lines):
    return {
        "total": str(order.total),
        "case_weights": {line.sku: line.case_weights for line in weighted_lines},
    }


@transaction.atomic
def _save_weights(actor, order_id, data):
    if not is_factory(actor):
        raise PermissionDenied
    order = get_object_or_404(Order.objects.select_for_update(), pk=order_id)
    weighted_lines = weighable_order_lines(order)
    weights = data["weights"]
    if (
        not weighted_lines or order.warehouse_revision != data["revision"]
        or weights.keys() != {line.pk for line in weighted_lines}
        or any(len(weights[line.pk]) != line.quantity for line in weighted_lines)
    ):
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))

    before = _snapshot(order, weighted_lines)
    for line in weighted_lines:
        line.case_weights = weights[line.pk]
        line.weighed_subtotal = line.weighted_amount(line.case_weights, line.quantity)
    lines = weighted_lines + [line for line in order.lines.all() if not line.price_per_pound]
    order.total = sum(line.subtotal for line in lines) - order.discount_amount
    if order.total < 0:
        raise ValidationError(_("订单折扣金额不能超过商品小计。"))
    order.tax_amount = calculate_tax(lines, order.discount_amount)
    order.total += order.tax_amount
    Order._meta.get_field("total").run_validators(order.total)
    after = _snapshot(order, weighted_lines)
    if before == after:
        return
    OrderLine.objects.bulk_update(lines, ("case_weights", "weighed_subtotal", "discount_share", "tax_amount"))
    order.warehouse_revision += 1
    order.save(update_fields=("total", "tax_amount", "warehouse_revision", *order.update_payment_preview()))
    record(actor, "update", order, before, after)


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def edit_weights(request, pk):
    order = get_object_or_404(Order.objects.select_related("customer").prefetch_related("lines"), pk=pk)
    lines = weighable_order_lines(order)
    if not lines:
        messages.warning(request, _("只有待出库且按磅计价的订单可以录入实重。"))
        return redirect("factory:order_detail", pk=pk)

    form = OrderWeightForm(request.POST if request.method == "POST" else None, order, lines)
    if form.is_valid():
        try:
            _save_weights(request.user, pk, form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, _("已保存实际磅数并更新订单金额。"))
            return redirect("factory:order_detail", pk=pk)
    return render(request, "factory/order_restock_weights.html", {"order": order, "form": form})
