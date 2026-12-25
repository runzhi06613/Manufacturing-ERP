"""Warehouse corrections and physical returns before fulfillment closes."""
import re
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required
from .audit import record, snapshot
from .delivery_reconciliation import _line_result, _return_stock, latest_delivery_shipment
from .models import MAX_QUANTITY, Order, OrderDeliveryReceipt, OrderEvent, OrderLine, Product, StockMovement
from .order_edits import _snapshot_order, parse_case_weights
from .order_settlement import FIELDS as SETTLEMENT_FIELDS
from .order_tax import ZERO, calculate_tax
from .services import FULFILLMENT_CLOSE_WINDOW, _lock_sales_products, _quantity, _split_amount


STALE = _("订单状态或内容已经变化，请刷新后再修改。")
MISMATCH = _("出库流水与订单商品不符，请核对后再操作。")


def can_correct(order, shipment):
    return (order.status == Order.Status.TRANSIT and shipment is not None
            and not order.fulfillment_closed_at
            and (order.fulfillment_close_due_at or shipment.created_at + FULFILLMENT_CLOSE_WINDOW) > timezone.now())


class _ShipmentAction(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    shipment_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)


class CorrectionForm(_ShipmentAction):
    reason = forms.CharField(label=_("修改原因"), max_length=500, widget=forms.Textarea(attrs={"rows": 2}))
    acknowledged = forms.BooleanField(label=_("我已核对实际发货、签收和退仓数量，并确认库存差额。"))


class ReturnForm(_ShipmentAction):
    reason = forms.CharField(label=_("整单退货原因（客户可见）"), max_length=500, widget=forms.Textarea(attrs={"rows": 2}))
    confirm_return = forms.BooleanField(label=_("我已确认客户未保留任何商品，并核对了累计实际退仓数量。"))


class ReturnLine(forms.Form):
    def __init__(self, data, line, row):
        self.line, self.previous = line, row
        super().__init__(data, prefix=f"item-{line.product_id}")
        self.fields["returned"] = forms.IntegerField(
            label=_("累计实际退仓数量"), min_value=row["returned_quantity"], max_value=row["shipped_quantity"],
        )


class CorrectLine(forms.Form):
    price = forms.DecimalField(label=_("单价"), min_value=0, max_digits=12, decimal_places=2)
    shipped = forms.IntegerField(label=_("实际发货数量"), min_value=1, max_value=MAX_QUANTITY)
    weights = forms.CharField(label=_("每箱实际磅数"), widget=forms.Textarea(attrs={"rows": 2}),
                              help_text=_("按发货顺序每箱填一个磅数，用空格或逗号分隔。"))
    received = forms.IntegerField(label=_("客户实收数量"), min_value=0, max_value=MAX_QUANTITY)
    returned = forms.IntegerField(label=_("实际退回仓库数量"), min_value=0, max_value=MAX_QUANTITY)
    boxes = forms.CharField(label=_("已签收箱号"), required=False,
                            help_text=_("按发货顺序从 1 开始编号，多个箱号用逗号分隔。全部签收或全部未签收可留空。"))

    def __init__(self, data, line, row):
        self.line, self.previous = line, row
        quantity = row["shipped_quantity"] if row else line.quantity
        weights = row["shipped_case_weights"] if row else line.case_weights
        initial = {"price": line.unit_price, "shipped": quantity, "weights": ", ".join(weights)}
        if row:
            initial.update(received=row["received_quantity"], returned=row["returned_quantity"],
                           boxes=", ".join(str(n + 1) for n in row["received_box_indexes"]))
        super().__init__(data, prefix=f"item-{line.product_id}", initial=initial)
        if not row:
            for name in ("received", "returned", "boxes"):
                del self.fields[name]
        if not line.price_per_pound:
            self.fields.pop("boxes", None)
            del self.fields["weights"]
        else:
            self.fields["price"].label = _("每磅单价")

    def changed_billing(self):
        # Decimal and box identities, not punctuation or decimal padding.
        data = self.cleaned_data
        if data["price"] != self.initial["price"] or data["shipped"] != self.initial["shipped"]:
            return True
        if "weights" in data:
            original = parse_case_weights(self.initial["weights"])
            if list(map(Decimal, data["weights"])) != list(map(Decimal, original)):
                return True
        if self.previous:
            if data["received"] != self.initial["received"]:
                return True
            if "boxes" in data:
                indexes = data["boxes"] or (list(range(len(data["weights"]))) if data["received"] else [])
                return indexes != self.previous["received_box_indexes"]
        return False

    def clean_weights(self):
        values = parse_case_weights(self.cleaned_data["weights"])
        if len(values) != self.cleaned_data.get("shipped"):
            raise ValidationError(_("SKU %(sku)s 的实际磅数必须与箱数逐一对应。") % {"sku": self.line.sku})
        return values

    def clean_boxes(self):
        values = [n for n in re.split(r"[\s,，、]+", self.cleaned_data["boxes"]) if n]
        if any(not re.fullmatch(r"[0-9]{1,9}", n) or int(n) < 1 for n in values):
            raise ValidationError(_("请填写有效的签收箱号，不可重复。"))
        indexes = sorted(int(n) - 1 for n in values)
        if len(set(indexes)) != len(indexes):
            raise ValidationError(_("请填写有效的签收箱号，不可重复。"))
        return indexes


def _receipt_line(order, row):
    # Zero-accepted lines are absent from the invoice. Never infer historical
    # inventory links, prices or tax rates from today's catalogue.
    fields = ("product_id", "sku", "asin", "name", "variant_label", "sold_by_case", "price_per_pound",
              "stock_source_id", "units_per_case", "pick_zone", "taxable", "warehouse_note")
    return OrderLine(order=order, unit_price=Decimal(row["unit_price"]),
                     weight_lb=Decimal(row["weight_lb"]) if row["weight_lb"] is not None else None,
                     tax_rate=Decimal(row["tax_rate"]) if row["tax_rate"] is not None else None,
                     **{field: row[field] for field in fields})


def _forms(data, order, lines, receipt, *, full_return=False):
    if not receipt:
        return [CorrectLine(data, line, None) for line in lines], []
    active = {line.product_id: line for line in lines}
    forms, historical = [], []
    for row in receipt.lines:
        line = active.pop(row["product_id"], None)
        if line is None:
            if row["received_quantity"]:
                raise ValidationError(MISMATCH)
            if "stock_source_id" not in row:
                historical.append(row)
                continue
            line = _receipt_line(order, row)
        elif line.quantity != row["received_quantity"] or line.sku != row["sku"]:
            raise ValidationError(MISMATCH)
        forms.append((ReturnLine if full_return else CorrectLine)(data, line, row))
    if active:
        raise ValidationError(MISMATCH)
    return forms, historical


def _check_ledger(order, forms, historical):
    # Include previous reversals, which must net to zero. Unknown legacy
    # stock ownership only affects absent, uneditable receipt lines.
    recorded = dict(order.stock_movements.order_by().values("product_id")
                    .annotate(net=Sum("quantity_delta")).values_list("product_id", "net"))
    for form in forms:
        owner_id = form.line.stock_source_id or form.line.product_id
        row = form.previous
        shipped = row["shipped_quantity"] - row["returned_quantity"] if row else form.line.quantity
        recorded[owner_id] = recorded.get(owner_id, 0) + shipped
    if any(value > 0 for value in recorded.values()) or (
        -sum(recorded.values()) != sum(row["shipped_quantity"] - row["returned_quantity"] for row in historical)
    ):
        raise ValidationError(MISMATCH)


def _stock_change(order, actor, note, forms):
    # Quantity corrections to dispatch and physical returns are separate
    # journal entries. A signature alone never moves stock.
    changed = [f for f in forms if any(f.cleaned_data[k] != f.initial[k]
               for k in ("shipped", "returned") if k in f.initial)]
    products = _lock_sales_products(f.line.product_id for f in changed) if changed else {}
    shipping, returns = {}, {}
    for form in changed:
        line = form.line
        product = products.get(line.product_id)
        if (not product or product.stock_source_id != line.stock_source_id
                or product.sold_by_case != line.sold_by_case
                or (line.sold_by_case and product.units_per_case != line.units_per_case)):
            raise ValidationError(_("库存来源已变化，请重新核对。"))
        owner = product.stock_owner
        shipping[owner] = shipping.get(owner, 0) + form.initial["shipped"] - form.cleaned_data["shipped"]
        if form.previous:
            returns[owner] = returns.get(owner, 0) + form.cleaned_data["returned"] - form.initial["returned"]
    for owner, delta in shipping.items():
        final = owner.stock + delta + returns.get(owner, 0)
        if final < owner.stock and final < owner.reserved:
            raise ValidationError(_("SKU %(sku)s 没有足够的库存增加数量。") % {"sku": owner.sku})
        _quantity(final, minimum=0)
    event = OrderEvent.objects.create(order=order, actor=actor, kind=OrderEvent.Kind.CORRECTION, note=note)
    # One movement per event and owner. Keep separate events when both
    # dispatch and returns changed, applying any positive delta first.
    entries = []
    extra = None
    for owner, delta in shipping.items():
        pending = [(delta, StockMovement.Kind.SHIPMENT if delta < 0 else StockMovement.Kind.UNSHIP),
                   (returns.get(owner, 0), StockMovement.Kind.RECEIPT)]
        pending = sorted(((n, kind) for n, kind in pending if n), reverse=True)
        if pending and owner.stock + pending[0][0] > MAX_QUANTITY:
            pending.reverse()
        for i, (amount, kind) in enumerate(pending):
            if i and extra is None:
                extra = OrderEvent.objects.create(order=order, actor=actor, kind=OrderEvent.Kind.CORRECTION,
                                                  note=_("退仓与发货分项调整"))
            owner.stock = _quantity(owner.stock + amount, minimum=0)
            entries.append(StockMovement(product=owner, actor=actor, order=order, shipment_event=extra if i else event,
                                         kind=kind, quantity_delta=amount, balance_after=owner.stock, note=note))
    if entries:
        Product.objects.bulk_update(list(shipping), ("stock",))
        StockMovement.objects.bulk_create(entries)
    return event


@transaction.atomic
def _return_all(actor, order, shipment, receipt, header, forms, historical, lines):
    # The caller holds the order lock, shared by edits, payment and automatic close.
    if header["revision"] != order.warehouse_revision or header["shipment_id"] != shipment.pk:
        raise ValidationError(STALE)
    _check_ledger(order, forms, historical)
    if (not lines or receipt.final_total != order.total or receipt.final_discount != order.discount_amount
            or sum(line.subtotal for line in lines) != order.merchandise_total):
        raise ValidationError(_("原发货金额与商品明细不符，请核对后再办理。"))
    before = _snapshot_order(order, lines)
    before.update(snapshot(order, SETTLEMENT_FIELDS), receipt=receipt.lines,
                  delivery=snapshot(receipt, ("outcome", "actor_id", "created_at", "reason", "final_total", "final_discount")))
    # Reconcile against the latest corrected dispatch, including lines that
    # disappeared from the invoice because no boxes were accepted initially.
    revised, increments = {}, []
    for form in forms:
        row = form.previous
        returned = form.cleaned_data["returned"]
        increments.append({**row, "returned_quantity": returned - row["returned_quantity"]})
        revised[row["product_id"]] = {
            **row, "received_quantity": 0, "returned_quantity": returned,
            "lost_quantity": row["shipped_quantity"] - returned, "received_case_weights": [],
            "received_box_indexes": [], "received_subtotal": str(ZERO), "received_tax": str(ZERO),
        }
    note = header["reason"]
    event = OrderEvent.objects.create(order=order, actor=actor, kind=OrderEvent.Kind.CANCELLED, note=note)
    _return_stock(order, event, actor, increments, note, [form.line for form in forms])
    if not can_correct(order, shipment):
        raise ValidationError(STALE)
    # As in a refusal at delivery, keep the pre-cancellation merchandise and
    # its prices for audit. The receipt holds the effective bill and taxes.
    receipt.lines = [revised.get(row["product_id"], row) for row in receipt.lines]
    receipt.outcome = OrderDeliveryReceipt.Outcome.CANCELLED
    receipt.final_total = receipt.final_discount = ZERO
    receipt.reason, receipt.actor, receipt.created_at = note, actor, event.created_at
    receipt.save(update_fields=("lines", "outcome", "final_total", "final_discount", "reason", "actor", "created_at"))
    order.status = Order.Status.CANCELLED
    order.fulfillment_close_due_at = None
    order.warehouse_revision += 1
    for field in SETTLEMENT_FIELDS:
        setattr(order, field, None)
    order.save(update_fields=("status", "fulfillment_close_due_at", "warehouse_revision", *SETTLEMENT_FIELDS))
    record(actor, "update", order, before, {
        "status": order.status, "shipment_id": shipment.pk, "cancellation_id": event.pk,
        "receipt_id": receipt.pk, "receipt": receipt.lines, "reason": note, "total": str(ZERO),
        "tax_amount": str(ZERO), "discount_amount": str(ZERO),
    })


@transaction.atomic
def _save(actor, order, shipment, receipt, header, forms, historical, lines):
    if (header["shipment_id"] != shipment.pk or header["revision"] != order.warehouse_revision
            or (receipt and (receipt.shipment_id != shipment.pk or receipt.outcome != OrderDeliveryReceipt.Outcome.CONFIRMED))):
        raise ValidationError(STALE)
    reprice = any(form.changed_billing() for form in forms)
    if not reprice and not any(f.previous and f.cleaned_data["returned"] != f.initial["returned"] for f in forms):
        raise ValidationError(_("请先修改发货、收货或价格再提交。"))
    _check_ledger(order, forms, historical)
    if sum(line.subtotal for line in lines) != order.merchandise_total:
        raise ValidationError(_("原发货金额与商品明细不符，请核对后再办理。"))
    before = _snapshot_order(order, lines)
    if receipt:
        before["receipt"] = receipt.lines
    accepted, revised, removed = [], {}, []
    gross = sum((Decimal(row["shipped_subtotal"]) for row in historical), ZERO)
    for form in forms:
        data, line = form.cleaned_data, form.line
        line.quantity, line.unit_price = data["shipped"], data["price"]
        if line.price_per_pound:
            line.case_weights = data["weights"]
            line.weighed_subtotal = line.weighted_amount(line.case_weights, line.quantity)
        gross += line.subtotal
        if receipt:
            row, subtotal = _line_result(line, data["received"], data["returned"], data.get("boxes", []))
            row["shipped_tax"] = form.previous.get("shipped_tax", str(ZERO))
            row["order_line_id"] = form.previous["order_line_id"]
            revised[line.product_id] = row
            line.quantity = data["received"]
            if line.price_per_pound:
                line.case_weights, line.weighed_subtotal = row["received_case_weights"], subtotal
        if line.quantity:
            accepted.append(line)
        elif line.pk:
            removed.append(line.pk)
    if not accepted:
        raise ValidationError(_("实收为零时，请选择整单退货。"))
    subtotal = sum(line.subtotal for line in accepted)
    discount = receipt.original_discount if receipt else order.discount_amount
    if discount > gross:
        raise ValidationError(_("订单折扣金额不能超过商品小计。"))
    if receipt:
        discount = _split_amount(discount, subtotal, gross)
    # Stock-only adjustments must preserve cent rounding from split shipments.
    if reprice:
        tax = calculate_tax(accepted, discount)
    else:
        discount, tax = order.discount_amount, order.tax_amount
    total = subtotal - discount + tax
    Order._meta.get_field("total").run_validators(total)
    for line in accepted:
        if line.price_per_pound:
            OrderLine._meta.get_field("weighed_subtotal").run_validators(line.weighed_subtotal)
        if receipt:
            revised[line.product_id]["received_tax"] = str(line.tax_amount)
    if receipt:
        for row in revised.values():
            row.setdefault("received_tax", str(ZERO))
        receipt.lines = [revised.get(row["product_id"], row) for row in receipt.lines]
        receipt.final_total, receipt.final_discount = total, discount
        # Preserve the original signature, actor, timestamp and audit evidence.
        receipt.save(update_fields=("lines", "final_total", "final_discount"))
    event = _stock_change(order, actor, header["reason"], forms)
    if not can_correct(order, shipment):
        raise ValidationError(STALE)
    if removed:
        order.lines.filter(pk__in=removed).delete()
    OrderLine.objects.bulk_update([line for line in accepted if line.pk], (
        "quantity", "unit_price", "case_weights", "weighed_subtotal", "discount_share", "tax_amount",
    ))
    OrderLine.objects.bulk_create([line for line in accepted if not line.pk])
    order.total, order.discount_amount, order.tax_amount = total, discount, tax
    order.warehouse_revision += 1
    order.save(update_fields=("total", "discount_amount", "tax_amount", "warehouse_revision",
                              *order.update_payment_preview()))
    after = _snapshot_order(order, accepted)
    if receipt:
        after["receipt"] = receipt.lines
    after.update(shipment_id=shipment.pk, correction_id=event.pk, reason=header["reason"])
    record(actor, "update", order, before, after)


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def correct(request, pk, *, full_return=False):
    data = request.POST if request.method == "POST" else None
    with transaction.atomic():
        orders = Order.objects.select_related("customer")
        if data is not None:
            orders = orders.select_for_update(of=("self",))
        order = get_object_or_404(orders, pk=pk)
        shipment = latest_delivery_shipment(order)
        if not can_correct(order, shipment):
            messages.warning(request, STALE)
            return redirect("factory:order_detail", pk=pk)
        receipt = getattr(order, "delivery_receipt", None)
        if full_return and (not receipt or receipt.outcome != OrderDeliveryReceipt.Outcome.CONFIRMED
                            or receipt.shipment_id != shipment.pk):
            messages.warning(request, STALE)
            return redirect("factory:order_detail", pk=pk)
        lines = list(order.lines.all())
        try:
            rows, historical = _forms(data, order, lines, receipt, full_return=full_return)
        except ValidationError as error:
            messages.error(request, error.messages[0])
            return redirect("factory:order_detail", pk=pk)
        form_type = ReturnForm if full_return else CorrectionForm
        form = form_type(data, label_suffix="", initial={"shipment_id": shipment.pk, "revision": order.warehouse_revision})
        if data is not None and all(f.is_valid() for f in [form, *rows]):
            try:
                action = _return_all if full_return else _save
                action(request.user, order, shipment, receipt, form.cleaned_data, rows, historical, lines)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, _("订单已更新。"))
                return redirect("factory:order_detail", pk=pk)
    return render(request, "factory/return_delivery.html" if full_return else "factory/shipment_correction.html", {
        "order": order, "rows": rows, "form": form, "receipt": receipt, "historical": historical,
    })
