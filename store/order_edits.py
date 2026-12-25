import re
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models.functions import Upper
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import factory_required, is_factory
from .audit import record, snapshot
from .customer_catalog import customer_catalog
from .delivery_reconciliation import can_reconcile_delivery, latest_delivery_shipment
from .models import MAX_ORDER_LINES, MAX_QUANTITY, Order, OrderEvent, OrderLine, Product
from .order_tax import calculate_tax, snapshot_rates
from .services import (
    _check_pending_stock, _lock_sales_products, _shipment_quantities, cancel_order_shipment, snapshot_item,
)


ORDER_FIELDS = ("delivery_contact", "delivery_phone", "delivery_address", "delivery_note", "warehouse_note",
                "discount_amount")
LINE_FIELDS = ("sku", "quantity", "unit_price", "warehouse_note", "case_weights")
WEIGHT = forms.DecimalField(min_value=Decimal("0.001"), max_digits=10, decimal_places=3)


def parse_case_weights(raw):
    return [str(WEIGHT.clean(value)) for value in re.split(r"[\s,，、]+", raw) if value]


class OrderEditForm(forms.ModelForm):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    class Meta:
        model = Order
        fields = tuple(name for name in ORDER_FIELDS if name != "discount_amount")
        labels = {"delivery_note": _("收货备注")}
        widgets = {
            "warehouse_note": forms.Textarea(attrs={"rows": 2}),
            "delivery_note": forms.Textarea(attrs={"rows": 2}),
            "delivery_address": forms.Textarea(attrs={"rows": 2}),
        }


class ShipmentChangeForm(forms.Form):
    shipment_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    reason = forms.CharField(label=_("修改原因"), max_length=500, widget=forms.Textarea(attrs={"rows": 2}))
    returned_to_stock = forms.BooleanField(
        label=_("本单商品已全部在仓，确认退回待出库并按新明细重新预留库存。"), required=False,
    )
    acknowledged = forms.BooleanField(label=_("我已核对订单、金额和本次修改的库存影响。"))


class EditableLine(forms.Form):
    sku = forms.CharField(label="SKU", max_length=64)
    quantity = forms.IntegerField(label=_("数量"), min_value=1, max_value=MAX_QUANTITY)
    unit_price = forms.DecimalField(label=_("下单单价"), min_value=0, max_digits=12, decimal_places=2, required=False)
    warehouse_note = forms.CharField(label=_("商品备注"), max_length=500, required=False)

    case_weights = forms.CharField(
        label=_("每箱实际磅数"), required=False, widget=forms.Textarea(attrs={"rows": 2}),
        help_text=_("按拣货顺序填写，每箱一个数，用换行、空格或逗号隔开。按固定价格销售的商品留空。"),
    )

    def clean_case_weights(self):
        return parse_case_weights(self.cleaned_data["case_weights"])

    def clean_sku(self):
        return self.cleaned_data["sku"].upper()


class EditableLines(forms.BaseFormSet):
    def clean(self):
        if any(self.errors):
            return
        codes = [row["sku"] for row in self.cleaned_data if row and not row.get("DELETE")]
        if len(codes) != len(set(codes)):
            raise ValidationError(_("同一订单内不能重复填写同一个 SKU。"))


LineSet = forms.formset_factory(
    EditableLine, formset=EditableLines, extra=1, min_num=1, max_num=MAX_ORDER_LINES,
    validate_min=True, validate_max=True, can_delete=True,
)


def can_edit_order(order):
    return (order.status == Order.Status.PENDING and not hasattr(order, "restock_offer")
            and not order.stock_movements.exists())


def can_edit_pending(order):
    # The original can_edit_order guard also protects customer transfers. A
    # fully reversed shipment can be corrected, but must keep its customer.
    if can_edit_order(order):
        return True
    if (order.status != Order.Status.PENDING or hasattr(order, "restock_offer")
            or hasattr(order, "shipment_split") or hasattr(order, "delivery_receipt")):
        return False
    try:
        _check_pending_stock(order)
    except ValidationError:
        return False
    return True


def can_edit_shipped(order):
    return can_reconcile_delivery(order)


def _linked_parcel(order):
    return hasattr(order, "restock_offer") or hasattr(order, "shipment_split")


def _snapshot_order(order, lines):
    return {
        **snapshot(order, (*ORDER_FIELDS, "total", "tax_amount", "status", "settlement_rate", "settlement_paid")),
        "items": [snapshot(line, (*LINE_FIELDS, "tax_rate", "tax_amount", "discount_share"))
                  for line in sorted(lines, key=lambda line: line.sku)],
    }


@transaction.atomic
def update_pending(actor, order_id, header, rows):
    order = get_object_or_404(Order.objects.select_for_update(), pk=order_id)
    if not can_edit_pending(order) or order.warehouse_revision != header["revision"]:
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))

    existing = {line.product_id: line for line in order.lines.all()}
    before = _snapshot_order(order, existing.values())
    return _edit_items(actor, order, existing, header, rows, before)


def _edit_items(actor, order, existing, header, rows, before, *, change=None):
    codes = [row["sku"] for row in rows]
    matched_products = Product.objects.alias(normalized_sku=Upper("sku")).filter(normalized_sku__in=codes)
    product_ids = set(matched_products.values_list("pk", flat=True))
    if len(product_ids) > len(codes):
        raise ValidationError(_("存在仅大小写不同的重复 SKU，请核对商品编码后再修改订单。"))
    # Acquire every sales link and physical owner in the same order as checkout,
    # including SKUs being removed. No new stock locks after the reversal.
    ids = product_ids | existing.keys()
    products = _lock_sales_products(ids, include_groups=True)
    if products.keys() != ids or any(
        products[pk].stock_source_id != line.stock_source_id for pk, line in existing.items()
    ):
        raise ValidationError(_("库存来源已变化，请重新核对。"))
    if change is not None:
        order = cancel_order_shipment(actor, order.pk, change["shipment_id"], change["reason"],
                                      revision=header["revision"])
        _check_pending_stock(order)
        # Use the post-reversal balances from our transaction, never the
        # pre-reversal ORM objects. Any later validation error rolls it all back.
        products = _lock_sales_products(ids, include_groups=True)
    by_sku = {product.sku.upper(): product for product in products.values()}
    prices = dict(customer_catalog(order.customer).filter(pk__in=product_ids).values_list("pk", "customer_price"))
    items = {}
    for row in rows:
        code = row["sku"]
        product = by_sku.get(code)
        if product is None or product.pk not in product_ids:
            raise ValidationError(_("找不到 SKU %(sku)s。") % {"sku": code})
        previous = existing.get(product.pk)
        previous_quantity = previous.quantity if previous else 0
        quantity = row["quantity"]
        if previous is None and (product.pk not in prices or product.currency != order.currency):
            raise ValidationError(_("SKU %(sku)s 对该客户不可购买或币种不同。") % {"sku": code})
        if quantity > previous_quantity and product.pk not in prices:
            raise ValidationError(_("SKU %(sku)s 当前不可购买，不能增加数量。") % {"sku": code})
        if (quantity > previous_quantity and product.max_order_quantity
                and quantity > product.max_order_quantity):
            raise ValidationError(_("SKU %(sku)s 超过每单限购数量。") % {"sku": code})
        price = row["unit_price"]
        if price is None:
            price = previous.unit_price if previous else prices[product.pk]
        line = previous or snapshot_item(product, quantity=quantity, price=price)
        line.order = order
        line.quantity = quantity
        line.unit_price = price
        line.warehouse_note = row["warehouse_note"]
        weights = row["case_weights"]
        if weights and (not line.price_per_pound or len(weights) != quantity):
            raise ValidationError(_("SKU %(sku)s 的实际磅数必须与箱数逐一对应。") % {"sku": code})
        if line.price_per_pound:
            line.case_weights = weights
            line.weighed_subtotal = line.weighted_amount(weights, quantity)
        items[product.pk] = line

    _price_order(order, header, items)

    changed = []
    # Use the stored quantities before applying any changes to the order lines.
    persisted = dict(order.lines.values_list("product_id", "quantity"))
    changes = {}
    for product_id, product in products.items():
        delta = (items[product_id].quantity if product_id in items else 0) - persisted.get(product_id, 0)
        owner = product.stock_owner
        changes[owner] = changes.get(owner, 0) + delta
    for product, delta in changes.items():
        if delta > product.available_stock:
            raise ValidationError(_("SKU %(sku)s 没有足够的库存增加数量。") % {"sku": product.sku})
        if delta:
            if not 0 <= product.reserved + delta <= MAX_QUANTITY:
                raise ValidationError(_("占用库存记录异常，请核对后再保存订单。"))
            product.reserved += delta
            changed.append(product)
    if changed:
        Product.objects.bulk_update(changed, ("reserved",))
    order.lines.filter(product_id__in=existing.keys() - items.keys()).delete()
    return _persist_edit(actor, order, header, items, before, change)


def _price_order(order, header, items):
    discount = header["discount_amount"]
    subtotal = sum((line.subtotal for line in items.values()), Decimal("0.00"))
    if discount > subtotal:
        raise ValidationError(_("订单折扣金额不能超过商品小计。"))
    snapshot_rates([line for line in items.values() if not line.pk])
    order.tax_amount = calculate_tax(items.values(), discount)
    order.total = subtotal - discount + order.tax_amount
    Order._meta.get_field("total").run_validators(order.total)


def _persist_edit(actor, order, header, items, before, change):
    OrderLine.objects.bulk_update([line for line in items.values() if line.pk], (
        "quantity", "unit_price", "warehouse_note", "case_weights", "weighed_subtotal", "discount_share", "tax_amount",
    ))
    OrderLine.objects.bulk_create([line for line in items.values() if not line.pk])

    for name in ORDER_FIELDS:
        setattr(order, name, header[name])
    order.warehouse_revision += 1
    order.save(update_fields=(*ORDER_FIELDS, "total", "tax_amount", "warehouse_revision",
                              *order.update_payment_preview()))
    after = _snapshot_order(order, items.values())
    if change is not None:
        after.update(shipment_id=change["shipment_id"], reason=change["reason"],
                     returned_to_stock=change["returned_to_stock"])
    record(actor, "update", order, before, after)
    return order


def _same_parcel(lines, rows):
    # Price/contact edits must never depend on a later catalog or price change.
    # Compare the signed-off shipment by SKU, including the weight of each box.
    if len(lines) != len(rows) or len({r["sku"] for r in rows}) != len(rows):
        return False

    def parcel(sku, quantity, weights):
        return sku.upper(), quantity, tuple(Decimal(w) for w in weights)

    return ({parcel(line.sku, line.quantity, line.case_weights) for line in lines} ==
            {parcel(row["sku"], row["quantity"], row["case_weights"]) for row in rows})


@transaction.atomic
def update_shipped(actor, order_id, header, rows, change):
    if not is_factory(actor):
        raise PermissionDenied
    order = get_object_or_404(Order.objects.select_for_update(), pk=order_id)
    if not can_edit_shipped(order) or order.warehouse_revision != header["revision"]:
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))
    shipment = latest_delivery_shipment(order)
    if shipment.pk != change["shipment_id"]:
        raise ValidationError(_("发货记录已变化，请重新核对订单。"))
    if not change["acknowledged"] or not change["reason"].strip():
        raise ValidationError(_("请填写修改原因并核对本次修改。"))

    existing = {line.product_id: line for line in order.lines.all()}
    before = _snapshot_order(order, existing.values())
    if not _same_parcel(existing.values(), rows):
        if _linked_parcel(order):
            raise ValidationError(_("分批发货子单和补货订单可修改收货资料、备注、单价和折扣，不能改动发货明细。"))
        if not change["returned_to_stock"]:
            raise ValidationError(_("修改商品、数量或每箱实重前，须确认本单商品已全部在仓。"))
        return _edit_items(actor, order, existing, header, rows, before, change=change)

    if change["returned_to_stock"]:
        raise ValidationError(_("发货明细未变，请取消退仓勾选。如需退仓，请在订单详情选择取消发货。"))
    movements = order.stock_movements.filter(shipment_event=shipment)
    if not movements.exists() and not order.events.filter(kind=OrderEvent.Kind.UNSHIP).exists():
        movements = order.stock_movements.filter(shipment_event__isnull=True)
    _shipment_quantities(order, movements)
    by_sku = {row["sku"]: row for row in rows}
    reprice = order.discount_amount != header["discount_amount"]
    for line in existing.values():
        row = by_sku[line.sku.upper()]
        line.warehouse_note = row["warehouse_note"]
        price = row["unit_price"]
        if price is not None and price != line.unit_price:
            reprice = True
            line.unit_price = price
            if line.price_per_pound:
                line.weighed_subtotal = line.weighted_amount(line.case_weights, line.quantity)
    # Preserve any original split rounding on address or note changes.
    if reprice:
        _price_order(order, header, existing)
    return _persist_edit(actor, order, header, existing, before, change)


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def edit_pending(request, pk):
    return _edit_order(request, pk, shipped=False)


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def edit_shipped(request, pk):
    return _edit_order(request, pk, shipped=True)


def _edit_order(request, pk, *, shipped):
    order = get_object_or_404(Order.objects.select_related("customer"), pk=pk)
    allowed = can_edit_shipped(order) if shipped else can_edit_pending(order)
    if not allowed:
        messages.warning(request, _("订单状态或内容已经变化，请刷新后再修改。") if shipped
                         else _("仅支持修改尚未出库的普通订单。"))
        return redirect("factory:order_detail", pk=pk)

    data = request.POST if request.method == "POST" else None
    change = ShipmentChangeForm(data, initial={"shipment_id": latest_delivery_shipment(order).pk},
                                label_suffix="") if shipped else None
    linked_parcel = shipped and _linked_parcel(order)
    if linked_parcel:
        change.fields["returned_to_stock"].widget = forms.HiddenInput()
    # Bind to a separate instance. ModelForm validation writes cleaned fields to its instance.
    form = OrderEditForm(data, instance=order, initial={"revision": order.warehouse_revision})
    if not form.is_bound and not shipped:
        form.initial["delivery_contact"] = order.delivery_contact or order.customer.first_name
    initial_lines = list(order.lines.values(
        *LINE_FIELDS, "name", "variant_label", "product_id", "price_per_pound", "weight_lb", "taxable", "tax_rate",
    ))
    for line in initial_lines:
        line["case_weights"] = "\n".join(line["case_weights"])
    lines = LineSet(data, prefix="lines", initial=initial_lines)
    if linked_parcel:
        lines.extra = 0
        lines.can_delete = False
        for line_form in lines:
            for name in ("sku", "quantity", "case_weights"):
                line_form.fields[name].widget.attrs["readonly"] = True
    if form.is_valid() and lines.is_valid() and (not shipped or change.is_valid()):
        form.cleaned_data["discount_amount"] = order.discount_amount
        if "discount_amount" in request.POST:
            try:
                old_discount = Order._meta.get_field("discount_amount").clean(request.POST["discount_amount"], order)
            except ValidationError:
                old_discount = None
            if old_discount != order.discount_amount:
                form.add_error(None, _("请在订单详情的打折入口核对应付款和实际收款。"))
                return render(request, "factory/order_edit.html", {
                    "order": order, "form": form, "lines": lines, "change": change,
                    "linked_parcel": _linked_parcel(order),
                })
        rows = [row for row in lines.cleaned_data if row and not row.get("DELETE")]
        try:
            if shipped:
                edited = update_shipped(request.user, pk, form.cleaned_data, rows, change.cleaned_data)
            else:
                edited = update_pending(request.user, pk, form.cleaned_data, rows)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            if shipped and edited.status == Order.Status.PENDING:
                messages.success(request, _("订单已修改并退回待出库。请按新明细重新发货。"))
            else:
                messages.success(request, _("订单已更新。"))
            return redirect("factory:order_detail", pk=pk)
    return render(request, "factory/order_edit.html", {
        "order": order, "form": form, "lines": lines, "change": change,
        "linked_parcel": linked_parcel,
        "can_transfer": not shipped and can_edit_order(order) and not order.shipment_splits.exists(),
    })


@factory_required
@never_cache
@require_http_methods(["GET"])
def sku_label(request):
    from django.http import JsonResponse
    code = request.GET.get("sku", "").strip()
    product = (Product.objects.select_related("group").filter(sku__iexact=code).first()
               if 0 < len(code) <= 64 else None)
    result = {"label": f"{product.name} {product.variant_label}".strip() if product else str(_("未找到商品"))}
    # Optional order-scoped quote for new lines. As on save, a prior line
    # keeps its captured price and tax rules even if the catalogue changed.
    pk = request.GET.get("order", "")
    revision = request.GET.get("revision", "")
    if product and re.fullmatch(r"[0-9]{1,18}", pk) and re.fullmatch(r"[0-9]{1,10}", revision):
        order = Order.objects.select_related("customer").filter(
            pk=pk, warehouse_revision=revision, status__in=(Order.Status.PENDING, Order.Status.TRANSIT),
        ).first()
        if order:
            line = order.lines.filter(product=product).first()
            if not line and product.currency == order.currency:
                price = customer_catalog(order.customer).filter(pk=product.pk).values_list(
                    "customer_price", flat=True,
                ).first()
                if price is not None:
                    line = snapshot_item(product, quantity=1, price=price)
                    snapshot_rates([line])
            if line:
                result["quote"] = {
                    "sku": line.sku, "product": str(line.product_id), "price": f"{line.unit_price:.2f}",
                    "weighted": "1" if line.price_per_pound else "0", "weight": str(line.weight_lb or ""),
                    "taxable": "" if line.taxable is None else str(int(line.taxable)),
                    "taxRate": "" if line.tax_rate is None else str(line.tax_rate),
                }
    return JsonResponse(result)
