import re

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required
from .delivery_reconciliation import can_reconcile_delivery, latest_delivery_shipment, reconcile_delivery
from .models import Order


class DeliveryReceiptForm(forms.Form):
    shipment_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    outcome = forms.ChoiceField(
        label=_("收货结果"),
        choices=(("confirmed", _("确认实收数量")), ("cancelled", _("整单未交付，取消订单"))),
        widget=forms.RadioSelect,
        initial="confirmed",
    )
    note = forms.CharField(
        label=_("差异或取消原因"), max_length=500, required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    acknowledged = forms.BooleanField(label=_("我已核对实收、退回仓库的数量及本次处理结果。"))

    def __init__(self, data=None, *, lines, shipment_id, revision):
        super().__init__(data, initial={"shipment_id": shipment_id, "revision": revision})
        self.rows = []
        input_limit = settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
        use_case_numbers = (
            input_limit is not None
            and sum(len(line.case_weights) for line in lines) + 2 * len(lines) + 20 > input_limit
        )
        for line in lines:
            received_name = f"quantity_{line.pk}"
            returned_name = f"returned_{line.pk}"
            if line.price_per_pound:
                received_name = f"boxes_{line.pk}"
                if use_case_numbers:
                    self.fields[received_name] = forms.CharField(
                        label=_("未签收箱号"), required=False, max_length=100_000,
                        help_text=_("留空表示全部签收。输入未签收的箱号，可用逗号分隔，也可填范围，如 2-4。"),
                    )
                else:
                    self.fields[received_name] = forms.TypedMultipleChoiceField(
                        label=_("勾选客户实收的箱子"),
                        choices=[
                            (index, _("第 %(number)s 箱 · %(weight)s 磅") % {"number": index + 1, "weight": weight})
                            for index, weight in enumerate(line.case_weights)
                        ],
                        coerce=int,
                        required=False,
                        initial=list(range(len(line.case_weights))),
                        widget=forms.CheckboxSelectMultiple,
                    )
            else:
                self.fields[received_name] = forms.IntegerField(
                    label=_("客户实收数量"), min_value=0, max_value=line.quantity,
                    initial=line.quantity, required=False,
                )
            self.fields[returned_name] = forms.IntegerField(
                label=_("实际退回仓库数量"), min_value=0, max_value=line.quantity,
                initial=0, required=False,
            )
            self.rows.append({
                "line": line,
                "received": self[received_name],
                "returned": self[returned_name],
                "case_numbers": use_case_numbers and line.price_per_pound,
            })

    @staticmethod
    def _checked_cases(last_box, excluded_numbers):
        excluded = set()
        for part in filter(None, re.split(r"[\s,，、]+", excluded_numbers.strip())):
            if match := re.fullmatch(r"([0-9]{1,10})(?:[-–]([0-9]{1,10}))?", part):
                first, last = int(match[1]), int(match[2] or match[1])
                if 1 <= first <= last <= last_box:
                    excluded.update(range(first - 1, last))
                    continue
            raise ValidationError(_("请填写有效的未签收箱号。"))
        return tuple(number for number in range(last_box) if number not in excluded)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        cancel = data["outcome"] == "cancelled"
        quantities, returned, received_boxes = {}, {}, {}
        for row in self.rows:
            line = row["line"]
            received_name = row["received"].name
            value = data[received_name]
            if line.price_per_pound:
                if cancel:
                    boxes = ()
                elif row["case_numbers"]:
                    try:
                        boxes = self._checked_cases(len(line.case_weights), value)
                    except ValidationError as error:
                        self.add_error(received_name, error)
                        continue
                else:
                    boxes = tuple(value)
                received_boxes[line.pk] = boxes
                value = len(boxes)
            elif cancel:
                value = 0
            elif value is None:
                self.add_error(received_name, _("请输入实收数量。没有收到时填 0。"))
                continue
            quantities[line.pk] = value
            returned[line.pk] = data[row["returned"].name] or 0

        data.update(quantities=quantities, returned=returned, received_boxes=received_boxes)
        return data


class CancelShippedForm(DeliveryReceiptForm):
    """Record actual returns, never infer that cancelled goods are back in stock."""
    outcome = forms.ChoiceField(choices=(("cancelled", "cancelled"),), initial="cancelled", widget=forms.HiddenInput)
    note = forms.CharField(label=_("取消原因（客户可见）"), max_length=500, widget=forms.Textarea(attrs={"rows": 3}))
    acknowledged = forms.BooleanField(label=_("确认客户未签收本单，已逐项核实退仓数量，并同意取消整单。"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.label_suffix = ""
        for row in self.rows:
            returned = row["returned"].field
            returned.initial = None
            returned.required = True
            returned.help_text = _("没有退回请填 0。")
            received = row["received"].field
            received.initial = None

    def clean(self):
        data = super().clean()
        for row in self.rows:
            name = row["received"].name
            values = self.data.getlist(name) if hasattr(self.data, "getlist") else [self.data.get(name)]
            # Box indexes start at zero, so even "0" can mean a received box.
            allowed = (None, "") if row["line"].price_per_pound else (None, "", "0")
            if all(value in allowed for value in values):
                continue
            raise ValidationError(_("若客户仍有实收商品，请确认实收数量。整单取消须将实收数量填为零。"))
        return data


def _order_detail(order):
    return redirect(reverse("factory:order_detail", args=[order.pk], fragment="delivery-receipt"))


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def delivery_receipt(request, pk, *, cancel_only=False):
    order = get_object_or_404(Order.objects.select_related("customer", "delivery_receipt"), pk=pk)
    if not can_reconcile_delivery(order):
        if not getattr(order, "delivery_receipt", None):
            messages.warning(request, _("只有已实际发货且未确认收款的订单可核对收货。"))
        return _order_detail(order)

    shipment = latest_delivery_shipment(order)
    if shipment is None:
        messages.error(request, _("订单缺少发货记录，请核对后再操作。"))
        return _order_detail(order)

    form_class = CancelShippedForm if cancel_only else DeliveryReceiptForm
    form = form_class(
        request.POST if request.method == "POST" else None,
        lines=list(order.lines.all()),
        shipment_id=shipment.pk,
        revision=order.warehouse_revision,
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        cancel = data["outcome"] == "cancelled"
        try:
            reconcile_delivery(
                request.user, order.pk, shipment_id=data["shipment_id"], revision=data["revision"],
                quantities=data["quantities"], returned=data["returned"], received_boxes=data["received_boxes"],
                cancel=cancel, note=data["note"],
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, _("订单已取消并保存收货核对记录。") if cancel else _("实收数量和实际应收金额已确认。"))
            return _order_detail(order)

    return render(request, "factory/delivery_receipt.html", {
        "order": order, "shipment": shipment, "form": form, "cancel_only": cancel_only,
    })
