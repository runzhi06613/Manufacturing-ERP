from collections.abc import Mapping
from decimal import Decimal
from hashlib import sha256
from json import dumps

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from .access import is_factory
from .audit import record
from .models import MAX_ORDER_LINES, Order, OrderDeliveryReceipt, OrderEvent, OrderLine, Product, StockMovement
from .order_tax import calculate_tax
from .services import FULFILLMENT_CLOSE_WINDOW, _lock_sales_products, _operation_note, _quantity, _shipment_quantities, _split_amount


ZERO = Decimal("0.00")


def latest_delivery_shipment(order):
    return order.events.filter(kind=OrderEvent.Kind.TRANSIT).order_by("-pk").first()


def can_reconcile_delivery(order):
    return (
        order.status == Order.Status.TRANSIT
        and not hasattr(order, "delivery_receipt")
        and not order.fulfillment_closed_at
        and (shipment := latest_delivery_shipment(order)) is not None
        and (order.fulfillment_close_due_at or shipment.created_at + FULFILLMENT_CLOSE_WINDOW) > timezone.now()
    )


def _quantity_map(values):
    if not isinstance(values, Mapping) or len(values) > MAX_ORDER_LINES:
        raise ValidationError(_("收货商品资料无效，请重新打开订单。"))
    normalized = {}
    for pk, value in values.items():
        if type(pk) is not int or pk <= 0:
            raise ValidationError(_("收货商品资料无效，请重新打开订单。"))
        normalized[pk] = _quantity(value, minimum=0)
    return normalized


def _box_map(values):
    if not isinstance(values, Mapping) or len(values) > MAX_ORDER_LINES:
        raise ValidationError(_("逐箱收货资料无效，请重新选择。"))
    normalized = {}
    for pk, indexes in values.items():
        if type(pk) is not int or pk <= 0 or not isinstance(indexes, (list, tuple)):
            raise ValidationError(_("逐箱收货资料无效，请重新选择。"))
        if any(type(index) is not int or index < 0 for index in indexes) or len(set(indexes)) != len(indexes):
            raise ValidationError(_("逐箱收货资料无效，请重新选择。"))
        normalized[pk] = tuple(sorted(indexes))
    return normalized


def _accepted_weights(line, count, indexes):
    if not line.price_per_pound:
        if indexes:
            raise ValidationError(_("只有按磅计价的商品需要逐箱选择。"))
        return []
    if len(line.case_weights) != line.quantity:
        raise ValidationError(_("原始发货的实重记录缺失，请核对订单。"))
    if not indexes and count == line.quantity:
        return line.case_weights
    if len(indexes) != count or any(index >= line.quantity for index in indexes):
        raise ValidationError(_("按磅商品「%(name)s」须选择实际签收的箱，箱数应与签收数量一致。")
                              % {"name": line.name})
    return [line.case_weights[index] for index in indexes]


def _line_result(line, count, restocked, indexes):
    if count + restocked > line.quantity:
        raise ValidationError(_("商品「%(name)s」的实收和退回数量合计不能超过发货数量。")
                              % {"name": line.name})
    weights = _accepted_weights(line, count, indexes)
    subtotal = line.weighted_amount(weights, count) if weights else line.unit_price * count
    return {
        "order_line_id": line.pk,
        "product_id": line.product_id,
        "sku": line.sku,
        "asin": line.asin,
        "name": line.name,
        "variant_label": line.variant_label,
        "sold_by_case": line.sold_by_case,
        "price_per_pound": line.price_per_pound,
        # Keep the immutable stock and pricing links even for zero received
        # lines, which are removed from the invoice but can later be corrected.
        "stock_source_id": line.stock_source_id,
        "weight_lb": str(line.weight_lb) if line.weight_lb is not None else None,
        "units_per_case": line.units_per_case,
        "pick_zone": line.pick_zone,
        "taxable": line.taxable,
        "tax_rate": str(line.tax_rate) if line.tax_rate is not None else None,
        "warehouse_note": line.warehouse_note,
        "unit_price": str(line.unit_price),
        "shipped_quantity": line.quantity,
        "received_quantity": count,
        "returned_quantity": restocked,
        "lost_quantity": line.quantity - count - restocked,
        "shipped_case_weights": list(line.case_weights),
        "received_case_weights": weights,
        "received_box_indexes": (list(indexes) if indexes else list(range(len(weights)))),
        "shipped_subtotal": str(line.subtotal),
        "received_subtotal": str(subtotal),
    }, subtotal


def _return_stock(order, event, actor, rows, note, lines):
    returns = {row["product_id"]: row for row in rows if row["returned_quantity"]}
    if not returns:
        return
    products = _lock_sales_products(returns)
    shipped = {line.product_id: line for line in lines}
    if products.keys() != returns.keys():
        raise ValidationError(_("库存来源已变化，请重新核对。"))
    movements = []
    totals = {}
    for product_id, product in products.items():
        row = returns[product_id]
        line = shipped[product_id]
        if product.stock_source_id != line.stock_source_id:
            raise ValidationError(_("库存来源已变化，请重新核对。"))
        if (product.sold_by_case != line.sold_by_case or
                (line.sold_by_case and product.units_per_case != line.units_per_case)):
            raise ValidationError(_("商品「%(name)s」的库存单位已变化，请核对箱数与件数后办理退回。")
                                  % {"name": row["name"]})
        owner = product.stock_owner
        totals[owner] = totals.get(owner, 0) + row["returned_quantity"]
    for product, quantity in totals.items():
        product.stock = _quantity(product.stock + quantity)
        movements.append(StockMovement(
            product=product, actor=actor, order=order, shipment_event=event,
            kind=StockMovement.Kind.RECEIPT, quantity_delta=quantity, balance_after=product.stock,
            note=note,
        ))
    Product.objects.bulk_update(list(totals), ("stock",))
    StockMovement.objects.bulk_create(movements)


@transaction.atomic
def reconcile_delivery(actor, order_id, *, shipment_id, revision, quantities, returned, received_boxes, cancel=False, note=""):
    """Confirm what the buyer kept, and only return stock physically received by the warehouse."""
    if not is_factory(actor):
        raise PermissionDenied
    if type(shipment_id) is not int or shipment_id <= 0 or type(revision) is not int or revision < 0:
        raise ValidationError(_("收货凭据无效，请刷新订单。"))
    if type(cancel) is not bool:
        raise ValidationError(_("请选择有效的收货处理方式。"))

    note = _operation_note(note)
    counts = _quantity_map(quantities)
    returns = _quantity_map(returned)
    boxes = _box_map(received_boxes)
    fingerprint = sha256(dumps((shipment_id, revision, counts, returns, boxes, cancel, note),
                                sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    try:
        order = Order.objects.select_for_update().get(pk=order_id)
    except Order.DoesNotExist:
        raise ValidationError(_("该订单不存在。")) from None
    if existing := getattr(order, "delivery_receipt", None):
        # A warehouse return may have superseded the original confirmation.
        if existing.fingerprint == fingerprint and (existing.outcome == OrderDeliveryReceipt.Outcome.CANCELLED) == cancel:
            return existing
        raise ValidationError(_("此订单已经核对送达，请查看原处理记录。"))
    if order.status != Order.Status.TRANSIT or order.warehouse_revision != revision:
        raise ValidationError(_("订单已变化，或货款已确认，请刷新并核对订单。"))
    shipment = latest_delivery_shipment(order)
    if shipment is None or shipment.pk != shipment_id:
        raise ValidationError(_("发货记录已变化，请重新核对订单。"))

    if order.fulfillment_closed_at or (order.fulfillment_close_due_at or shipment.created_at + FULFILLMENT_CLOSE_WINDOW) <= timezone.now():
        raise ValidationError(_("该订单已自动关单，请联系财务处理后续调整。"))
    lines = list(order.lines.all())
    ids = {line.pk for line in lines}
    if not ids or (set(counts) | set(returns) | set(boxes)) - ids:
        raise ValidationError(_("收货商品与本次发货单不符，请刷新订单。"))
    movements = order.stock_movements.filter(shipment_event=shipment)
    if not movements.exists() and not order.events.filter(kind=OrderEvent.Kind.UNSHIP).exists():
        movements = order.stock_movements.filter(shipment_event__isnull=True)
    _shipment_quantities(order, movements)

    original_total = order.total
    original_discount = order.discount_amount
    original_subtotal = sum((line.subtotal for line in lines), ZERO)
    if original_discount > original_subtotal or original_total != original_subtotal - original_discount + order.tax_amount:
        raise ValidationError(_("原发货金额与商品明细不符，请核对后再办理。"))

    rows = []
    accepted_lines = []
    removed_ids = []
    merchandise_total = ZERO
    for line in lines:
        actual = counts.get(line.pk)
        indexes = boxes.get(line.pk, ())
        if actual is None:
            if cancel:
                actual = 0
            elif line.price_per_pound and line.pk in boxes:
                actual = len(indexes)
            else:
                raise ValidationError(_("请填写每项商品的实收数量。"))
        row, subtotal = _line_result(line, actual, returns.get(line.pk, 0), indexes)
        row["shipped_tax"] = str(line.tax_amount)
        rows.append(row)
        if actual:
            line.quantity = actual
            if line.price_per_pound:
                line.case_weights = row["received_case_weights"]
                line.weighed_subtotal = subtotal
            accepted_lines.append(line)
            merchandise_total += subtotal
        else:
            removed_ids.append(line.pk)

    if cancel and accepted_lines:
        raise ValidationError(_("若客户仍有实收商品，请确认实收数量。整单取消须将实收数量填为零。"))
    if not cancel and not accepted_lines:
        raise ValidationError(_("实收为零时，请明确选择整单取消。"))
    if (cancel or any(row["received_quantity"] != row["shipped_quantity"] for row in rows)) and not note:
        raise ValidationError(_("有配送差异或取消整单时，请填写原因。"))

    final_discount = _split_amount(original_discount, merchandise_total, original_subtotal)
    # Preserve split rounding for an unchanged receipt. Reprice differences at the original rates.
    final_tax = order.tax_amount
    if cancel or any(row["received_quantity"] != row["shipped_quantity"] for row in rows):
        final_tax = calculate_tax(accepted_lines, final_discount)
    received_tax = {line.product_id: line.tax_amount for line in accepted_lines}
    for row in rows:
        row["received_tax"] = str(received_tax.get(row["product_id"], ZERO))
    final_total = merchandise_total - final_discount + final_tax
    outcome = OrderDeliveryReceipt.Outcome.CANCELLED if cancel else OrderDeliveryReceipt.Outcome.CONFIRMED
    event = OrderEvent.objects.create(order=order, actor=actor, kind=OrderEvent.Kind.DELIVERY, note=note)
    _return_stock(order, event, actor, rows, note, lines)
    retain_rate = order.active_settlement and not cancel and all(
        row["received_quantity"] == row["shipped_quantity"] for row in rows
    )
    order.warehouse_revision += 1
    if cancel:
        # A cancelled order retains the original merchandise and invoice history.
        order.status = Order.Status.CANCELLED
        order.fulfillment_close_due_at = None
        OrderEvent.objects.create(order=order, actor=actor, kind=OrderEvent.Kind.CANCELLED, note=note)
        order.save(update_fields=("status", "fulfillment_close_due_at", "warehouse_revision"))
    else:
        OrderLine.objects.bulk_update(accepted_lines, ("quantity", "case_weights", "weighed_subtotal", "discount_share", "tax_amount"))
        order.lines.filter(pk__in=removed_ids).delete()
        order.total = final_total
        order.discount_amount = final_discount
        order.tax_amount = final_tax
        order.save(update_fields=("total", "discount_amount", "tax_amount", "warehouse_revision",
                                  *order.update_payment_preview(reviewed=retain_rate)))
    receipt = OrderDeliveryReceipt.objects.create(
        order=order, shipment=shipment, actor=actor, outcome=outcome, reason=note,
        original_total=original_total, original_discount=original_discount,
        final_total=final_total, final_discount=final_discount, lines=rows, fingerprint=fingerprint,
    )
    record(actor, "update", order, {"delivery": "awaiting", "total": str(original_total)},
           {"delivery": outcome, "total": str(final_total), "receipt_id": receipt.pk})
    return receipt
