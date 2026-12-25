from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from json import dumps
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext as _

from .access import is_customer, is_factory
from .audit import record
from .order_window import require_open
from .models import TransferredCheckout
from .catalog_codes import asin_match
from .customer_catalog import customer_catalog
from .models import (
    MAX_ORDER_LINES,
    MAX_QUANTITY,
    CartItem,
    Currency,
    IncomingStock,
    Order,
    OrderEvent,
    OrderLine,
    OrderShipmentSplit,
    Product,
    ProductGroup,
    ReceiptDraft,
    ReceiptDraftLine,
    StockAdjustmentBatch,
    StockMovement,
)
from .order_tax import calculate_tax, quote_taxes, snapshot_rates
from .receipt_identity import receipt_key


FULFILLMENT_CLOSE_WINDOW = timedelta(days=2)


ITEM_SNAPSHOT_FIELDS = ("weight_lb", "units_per_case", "sold_by_case", "pick_zone", "taxable", "price_per_pound")


def snapshot_item(product, *, quantity, price):
    return OrderLine(
        product=product, stock_source_id=product.stock_source_id, sku=product.sku, asin=product.asin, name=product.name,
        variant_label=product.variant_label, quantity=quantity, unit_price=price,
        weighed_subtotal=product.estimated_subtotal(price, quantity) if product.price_per_pound else None,
        **{name: getattr(product, name) for name in ITEM_SNAPSHOT_FIELDS},
    )


def _quantity(value, *, minimum=1):
    if type(value) is not int or not minimum <= value <= MAX_QUANTITY:
        raise ValidationError(_("请填写有效的数量。"))
    return value


def _operation_note(note):
    if not isinstance(note, str) or len(note.strip()) > 500:
        raise ValidationError(_("备注最多填写 500 个字符。"))
    return note.replace("\x00", "").strip()


def _checkout_items(selected):
    if not isinstance(selected, Mapping) or not 1 <= len(selected) <= MAX_ORDER_LINES:
        raise ValidationError(_("请选择要结算的商品，每张订单最多 100 款。"))

    items = {}
    for product_id, value in selected.items():
        if type(product_id) is not int or product_id < 1 or not isinstance(value, (tuple, list)):
            raise ValidationError(_("购物车数据有误，请刷新后重试。"))
        if len(value) not in (2, 3):
            raise ValidationError(_("购物车数据有误，请刷新后重试。"))
        quantity, price = value[:2]
        currency = value[2] if len(value) == 3 else Currency.USD
        _quantity(quantity)
        if not isinstance(price, Decimal) or not price.is_finite() or price < 0:
            raise ValidationError(_("购物车价格有误，请刷新后重试。"))
        # Legacy quotes are accepted only for looking up completed checkouts below.
        if currency not in (Currency.USD, "CNY"):
            raise ValidationError(_("请选择有效的币种。"))
        items[product_id] = (quantity, price, currency)
    return items


def _lock_products(ids, *, include_groups=False, group_id=None):
    rows = Product.objects.select_for_update().filter(pk__in=ids).order_by("pk")
    if group_id is not None:
        rows = rows.filter(group_id=group_id)
    if include_groups:
        rows = rows.prefetch_related("group")
    return {product.pk: product for product in rows}


def _lock_sales_products(ids, *, include_groups=False):
    """Lock sales links and physical stock in one PK order. Never lazily load an unlocked owner."""
    ids = set(ids)
    sources = Product.objects.filter(pk__in=ids, stock_source_id__isnull=False).order_by().values("stock_source_id")
    rows = Product.objects.select_for_update().filter(Q(pk__in=ids) | Q(pk__in=sources)).order_by("pk")
    if include_groups:
        rows = rows.prefetch_related("group")
    locked = {p.pk: p for p in rows}
    products = {pk: p for pk, p in locked.items() if pk in ids}
    for product in products.values():
        if product.stock_source_id:
            owner = locked.get(product.stock_source_id)
            if not owner or owner.stock_source_id or owner.sold_by_case != product.sold_by_case or (
                    product.sold_by_case and product.units_per_case != owner.units_per_case):
                raise ValidationError(_("库存来源已变化，请重新核对。"))
            product.stock_source = owner
    return products


def _owners(products):
    return {product.stock_owner.pk: product.stock_owner for product in products.values()}


REPEAT_WINDOW = timedelta(minutes=15)


def recent_cart_order(customer, quantities):
    """Find a recent equivalent basket, including quantities already split for dispatch."""
    rows = (OrderLine.objects.filter(order__customer=customer,
                                     order__created_at__gte=timezone.now() - REPEAT_WINDOW)
            .exclude(order__status=Order.Status.CANCELLED)
            .exclude(order__shipment_split__source__status=Order.Status.CANCELLED)
            .annotate(original_id=Coalesce("order__shipment_split__source_id", "order_id"))
            .order_by("-original_id")
            .values_list("original_id", "product_id", "quantity"))
    baskets = {}
    for order_id, product_id, count in rows:
        basket = baskets.setdefault(order_id, {})
        basket[product_id] = basket.get(product_id, 0) + count
    for order_id, basket in baskets.items():
        if basket == quantities:
            return Order.objects.filter(customer=customer, pk=order_id).exclude(
                status=Order.Status.CANCELLED).only("pk", "created_at", "status").first()
    return None


def checkout(customer, selected, token, *, delivery_note="", reviewed_products=None, reviewed_cart_lines=None,
             repeat_of=None, reviewed_tax=None, reviewed_at=None):
    return _checkout(customer, selected, token, from_cart=True, delivery_note=delivery_note,
                     reviewed_products=reviewed_products, reviewed_cart_lines=reviewed_cart_lines, repeat_of=repeat_of,
                     reviewed_tax=reviewed_tax, reviewed_at=reviewed_at)


def checkout_direct(customer, product_id, quantity, price, token, *, sku, asin, variant_label, currency=Currency.USD,
                    delivery_note="", reviewed_name=None, reviewed_identity=None):
    if reviewed_identity is None and reviewed_name is not None:
        reviewed_identity = (reviewed_name, sku, asin, variant_label)
    return _checkout(
        customer, {product_id: (quantity, price, currency)}, token, from_cart=False,
        reviewed_variant=(sku, asin, variant_label), delivery_note=delivery_note,
        reviewed_products={product_id: reviewed_identity} if reviewed_identity is not None else None,
    )


def lock_customer(customer):
    if not customer.is_authenticated:
        raise PermissionDenied
    user_model = get_user_model()
    try:
        return user_model.objects.select_for_update().get(pk=customer.pk, is_active=True)
    except user_model.DoesNotExist:
        raise PermissionDenied from None


def purchase_identity(item):
    identity = (item.name, item.sku, item.asin, item.variant_label)
    if item.price_per_pound:
        return (*identity, "lb", str(item.weight_lb.normalize()))
    if item.sold_by_case:
        return (*identity, "case", "")
    return identity


@transaction.atomic
def _checkout(customer, selected, token, *, from_cart, reviewed_variant=None, reviewed_products=None,
              delivery_note="", reviewed_cart_lines=None, repeat_of=None, reviewed_tax=None, reviewed_at=None):
    delivery_note = delivery_note.replace("\x00", "").strip()
    if len(delivery_note) > 500:
        raise ValidationError(_("收货备注最多 500 字。"))
    items = _checkout_items(selected)
    currencies = {item[2] for item in items.values()}
    if len(currencies) != 1:
        raise ValidationError(_("结算币种已统一为美元，请重新核对金额后提交。"), code="price_changed")
    currency, = currencies
    try:
        token = UUID(str(token))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError(_("订单提交凭据无效，请刷新后重试。")) from None

    customer = lock_customer(customer)

    previous = Order.objects.filter(customer=customer, checkout_token=token).first()
    if previous is not None:
        previous_lines = list(previous.lines.all())
        frozen = {line.product_id: (line.quantity, line.unit_price, previous.currency) for line in previous_lines}
        # A lost response can be retried across the USD cutover. Match an
        # existing token only, keeping every price, quantity and identity check.
        if currency == "CNY" and previous.currency == Currency.USD:
            items = {key: (qty, price, Currency.USD) for key, (qty, price, _) in items.items()}
        frozen_identities = {line.product_id: purchase_identity(line) for line in previous_lines}
        if frozen != items or previous.delivery_note != delivery_note or (
            reviewed_products is not None and frozen_identities != reviewed_products
        ) or (reviewed_variant is not None and (
            previous_lines[0].sku, previous_lines[0].asin, previous_lines[0].variant_label,
        ) != reviewed_variant):
            raise ValidationError(
                _("这次结算已处理，请刷新购物车后再提交。") if from_cart
                else _("这次下单已处理，请在历史订单中查看。"),
            )
        return previous
    if TransferredCheckout.objects.filter(customer=customer, token=token).exists():
        raise ValidationError(_("这次结算已处理，请刷新购物车后再提交。"))

    if currency != Currency.USD:
        raise ValidationError(_("结算币种已统一为美元，请重新核对金额后提交。"), code="price_changed")

    if from_cart:
        # Only check the selected rows, after the idempotency lookup. A retry of
        # a successful checkout must not consume a later cart with the same SKU.
        rows = list(CartItem.objects.select_for_update().filter(
            customer=customer, product_id__in=items,
        ).order_by("pk"))
        deadline = min((line.deadline for line in rows), default=None)
        if deadline and timezone.now() >= deadline and (reviewed_at is None or reviewed_at < deadline.timestamp()):
            raise ValidationError(_("购物车已到期，商品已保留，请重新核对后再下单。"), code="cart_expired")
        line_ids = {line.pk for line in rows}
        if reviewed_cart_lines is not None and line_ids != set(reviewed_cart_lines):
            raise ValidationError(_("购物车已变更，请重新核对。"))
        cart = {line.product_id: line.quantity for line in rows}
        selected_quantities = {product_id: item[0] for product_id, item in items.items()}
        if cart != selected_quantities:
            raise ValidationError(_("购物车数量已变化，请核对后重新提交。"))
        # Under the customer lock. A refresh may issue a fresh key and new cart
        # rows. An intentional repeat must acknowledge the latest matching order.
        if reviewed_cart_lines is not None:
            recent = recent_cart_order(customer, selected_quantities)
            if recent and repeat_of != recent.pk:
                raise ValidationError(_("已有相同商品和数量的订单，请先核对。"), code="repeat_order")

    products = _lock_sales_products(items, include_groups=True)
    if products.keys() != items.keys():
        raise ValidationError(
            _("所选商品已下架，请核对购物车后重试。") if from_cart else _("所选商品已下架。"),
        )

    prices = dict(customer_catalog(customer).filter(pk__in=products).values_list("pk", "customer_price"))
    if prices.keys() != products.keys():
        raise ValidationError(_("所选商品已不可购买，请核对购物车。"))
    total = Decimal("0.00")
    lines = []
    for product_id, product in products.items():
        quantity, expected_price, expected_currency = items[product_id]
        variant_label = product.variant_label
        display_name = f"{product.name} · {variant_label}" if variant_label else product.name
        if reviewed_variant is not None and (product.sku, product.asin, variant_label) != reviewed_variant:
            raise ValidationError(_("商品规格已变更，请返回商品页重新核对。"))
        if reviewed_products is not None and purchase_identity(product) != reviewed_products.get(product_id):
            raise ValidationError(_("商品资料已变更，请重新核对购物车。") if from_cart
                                  else _("商品规格已变更，请返回商品页重新核对。"))
        if product.max_order_quantity and quantity > product.max_order_quantity:
            raise ValidationError(_("商品「%(name)s」超过每单限购 %(limit)s。")
                                  % {"name": display_name, "limit": product.max_order_quantity})
        if quantity > product.available_stock:
            raise ValidationError(_("商品「%(name)s」当前无法按所选数量下单，请调低数量。") % {"name": display_name})
        price = prices[product_id]
        if price != expected_price or product.currency != expected_currency:
            raise ValidationError(
                _("商品「%(name)s」价格已更新，请核对新金额后再提交。")
                % {"name": display_name}, code="price_changed",
            )
        line = snapshot_item(product, quantity=quantity, price=price)
        total += line.subtotal
        product.stock_owner.reserved += quantity
        lines.append(line)

    snapshot_rates(lines)
    tax_amount = calculate_tax(lines)
    if reviewed_tax is not None and reviewed_tax != quote_taxes(lines):
        raise ValidationError(_("销售税已更新，请重新核对订单金额。"), code="price_changed")
    total += tax_amount
    Order._meta.get_field("total").run_validators(total)
    require_open(customer)
    order = Order.objects.create(customer=customer, total=total, tax_amount=tax_amount,
                                 currency=currency, checkout_token=token, delivery_note=delivery_note)
    for line in lines:
        line.order = order
    OrderLine.objects.bulk_create(lines)
    Product.objects.bulk_update(_owners(products).values(), ("reserved",))
    OrderEvent.objects.create(order=order, actor=customer, kind=OrderEvent.Kind.SUBMITTED)
    if from_cart:
        CartItem.objects.filter(customer=customer, pk__in=line_ids).delete()
    return order


def _stock_adjustment(actor, product, kind, quantity, note, *, batch=None):
    if product.stock_source_id:
        raise ValidationError(_("共享库存商品须在来源 SKU %(sku)s 上办理出入库或盘点。") % {"sku": product.stock_source.sku})
    movement_kind = StockMovement.Kind
    if kind == movement_kind.RECEIPT:
        balance = product.stock + quantity
    elif kind == movement_kind.ISSUE:
        if quantity > product.available_stock:
            raise ValidationError(_("可出库数量不足，待发订单占用的库存不能手工出库。"))
        balance = product.stock - quantity
    else:
        balance = quantity
    _quantity(balance, minimum=0)

    delta = balance - product.stock
    product.stock = balance
    return StockMovement(
        product=product,
        actor=actor,
        batch=batch,
        kind=kind,
        quantity_delta=delta,
        balance_after=balance,
        note=note,
    )


def count_snapshot(actor, product, token):
    # The movement ID catches intervening receipt/issue even if balances came back
    # to their original values. Do not expose warehouse balances in the form.
    last = product.stock_movements.order_by("-pk").values_list("pk", flat=True).first()
    values = [actor.pk, str(token), product.pk, product.group_id, product.sku, product.stock, product.reserved,
              product.sold_by_case, product.units_per_case, last]
    return signing.Signer(salt="store.stock-count").signature(dumps(values))


@transaction.atomic
def change_stock(actor, product_id, kind, quantity, note="", *, token=None, count_version=None):
    if token is not None and (not actor.is_authenticated or not actor.is_active):
        raise PermissionDenied
    movement_kind = StockMovement.Kind
    if kind not in (movement_kind.RECEIPT, movement_kind.ISSUE, movement_kind.COUNT):
        raise ValidationError(_("请选择有效的库存操作。"))
    quantity = _quantity(quantity, minimum=0 if kind == movement_kind.COUNT else 1)
    note = _operation_note(note)

    products = Product.objects.select_for_update() if token is None else Product.objects.only("group")
    try:
        product = products.get(pk=product_id)
    except Product.DoesNotExist:
        raise ValidationError(_("该商品不存在。")) from None

    if token is not None:
        batch = _adjust_stock_batch(actor, product.group_id, (product.pk,), kind, quantity, token, note,
                                    count_version=count_version)
        return batch.movements.first()

    movement = _stock_adjustment(actor, product, kind, quantity, note)
    if kind == StockMovement.Kind.COUNT and not movement.quantity_delta:
        record(actor, "stock_count", product, {}, {"sku": product.sku, "counted": quantity, "note": note})
        return None
    product.save(update_fields=("stock",))
    movement.save()
    return movement


@transaction.atomic
def confirm_receipt_draft(actor, draft_id, rows):
    if not is_factory(actor):
        raise PermissionDenied
    draft = ReceiptDraft.objects.select_for_update().get(pk=draft_id, actor=actor)
    if draft.confirmed_at:
        return
    if not rows:
        raise ValidationError(_("请至少确认一条入库明细。"))
    # Reserve the delivery note across drafts and staff before updating inventory.
    key = receipt_key(draft.source_text, draft.receipt_reference)
    if key:
        try:
            with transaction.atomic():
                draft.confirmed_receipt_key = key
                draft.save(update_fields=("confirmed_receipt_key",))
        except IntegrityError:
            if ReceiptDraft.objects.filter(confirmed_receipt_key=key).exists():
                raise ValidationError(_("这张送货单已经确认入库，请勿重复入库。")) from None
            raise
    codes = {row["sku"] for row in rows}
    products = Product.objects.select_for_update().filter(sku__in=codes).order_by("pk")
    by_sku = {product.sku: product for product in products}
    if codes != by_sku.keys():
        raise ValidationError(_("有 SKU 无法匹配，请核对后重试。"))

    movements = []
    for row in rows:
        product = by_sku[row["sku"]]
        note = _("送货单入库草稿 #%(number)s") % {"number": draft.pk}
        if row["lot"]:
            note += " · " + _("批号 %(lot)s") % {"lot": row["lot"]}
        if row["expires_on"]:
            note += " · " + _("有效期 %(date)s") % {"date": row["expires_on"].isoformat()}
        movements.append(_stock_adjustment(
            actor, product, StockMovement.Kind.RECEIPT, _quantity(row["quantity"]), _operation_note(note),
        ))
    Product.objects.bulk_update(by_sku.values(), ("stock",))
    StockMovement.objects.bulk_create(movements)
    ReceiptDraftLine.objects.bulk_create([
        ReceiptDraftLine(draft=draft, movement=movement, sku=row["sku"], lot=row["lot"], expires_on=row["expires_on"])
        for row, movement in zip(rows, movements, strict=True)
    ])
    draft.confirmed_at = timezone.now()
    draft.save(update_fields=("confirmed_at",))


@transaction.atomic
def adjust_group_stock(actor, group_id, product_ids, kind, quantity, token, note=""):
    if not actor.is_authenticated or not actor.is_active:
        raise PermissionDenied
    if kind not in (StockMovement.Kind.RECEIPT, StockMovement.Kind.ISSUE):
        raise ValidationError(_("请选择有效的库存操作。"))
    quantity = _quantity(quantity)
    note = _operation_note(note)
    return _adjust_stock_batch(
        actor, group_id, product_ids, kind, quantity, token, note, default_note=_("统一增减库存"),
    )


def _adjust_stock_batch(actor, group_id, product_ids, kind, quantity, token, note, *, default_note="",
                        count_version=None):
    try:
        token = UUID(str(token))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError(_("库存调整凭据无效，请刷新后重试。")) from None

    try:
        ids = tuple(product_ids)
    except TypeError:
        raise ValidationError(_("请至少选择一个有效规格。")) from None
    if not ids or any(type(pk) is not int or pk < 1 for pk in ids):
        raise ValidationError(_("请至少选择一个有效规格。"))
    selected_ids = sorted(set(ids))

    # The factory group editor also locks the group before its products.
    try:
        group = ProductGroup.objects.select_for_update().only("pk").get(pk=group_id, deleted_at__isnull=True)
    except ProductGroup.DoesNotExist:
        raise ValidationError(_("该商品不存在。")) from None

    fingerprint = sha256(dumps([group.pk, selected_ids, kind, quantity, note]).encode()).hexdigest()
    batch, is_new = StockAdjustmentBatch.objects.get_or_create(
        actor=actor, token=token, defaults={"group": group, "fingerprint": fingerprint},
    )
    if not is_new:
        if batch.fingerprint != fingerprint:
            raise ValidationError(_("这次库存调整已处理，请刷新页面后再提交。"))
        return batch

    products = _lock_products(selected_ids, group_id=group.pk)
    if len(products) != len(selected_ids):
        raise ValidationError(_("所选规格已变更，请刷新页面后再试。"))

    # Check *after* claiming the token and locking products: successful retries
    # return the original batch, but a stale count cannot undo another write.
    if kind == StockMovement.Kind.COUNT and count_version is not None:
        for product in products.values():
            if not constant_time_compare(count_version, count_snapshot(actor, product, token)):
                raise ValidationError(_("SKU %(sku)s 的库存或规格已变化，请重新核对本批盘点。")
                                      % {"sku": product.sku})

    movements = []
    movement_note = note or default_note
    for product in products.values():
        try:
            movement = _stock_adjustment(actor, product, kind, quantity, movement_note, batch=batch)
            if kind == StockMovement.Kind.COUNT and not movement.quantity_delta:
                record(actor, "stock_count", product, {}, {"sku": product.sku, "counted": quantity, "note": movement_note})
            else:
                movements.append(movement)
        except ValidationError as error:
            raise ValidationError(
                _("SKU %(sku)s：%(detail)s") % {"sku": product.sku, "detail": error.messages[0]},
            ) from error

    Product.objects.bulk_update(products.values(), ("stock",))
    StockMovement.objects.bulk_create(movements)
    return batch


@transaction.atomic
def receive_incoming_stock(actor, incoming_id, received_at, *, asin=None, sku=None):
    if not is_factory(actor):
        raise PermissionDenied
    if not isinstance(received_at, datetime) or timezone.is_naive(received_at):
        raise ValidationError(_("请填写实际到仓时间。"))
    if received_at > timezone.now():
        raise ValidationError(_("实际到仓时间不能晚于当前时间。"))

    has_codes = asin is not None or sku is not None
    if has_codes:
        asin = asin.strip().upper() if isinstance(asin, str) else ""
        sku = sku.strip().upper() if isinstance(sku, str) else ""
        if not 1 <= len(asin) <= 10 or not 1 <= len(sku) <= 64 or "\x00" in asin or "\x00" in sku:
            raise ValidationError(_("请填写有效的 ASIN 和 SKU。"))

    try:
        incoming = IncomingStock.objects.select_for_update().get(pk=incoming_id)
    except IncomingStock.DoesNotExist:
        raise ValidationError(_("该进仓记录不存在。")) from None

    if incoming.received_at is not None:
        if incoming.received_at == received_at and (
            not has_codes or (asin, sku) == (incoming.display_asin.upper(), incoming.display_sku.upper())
        ):
            return incoming
        raise ValidationError(_("这批货已经入库，请刷新后查看实际到仓时间。"))

    if not has_codes and incoming.product_id is None:
        raise ValidationError(_("请填写有效的 ASIN 和 SKU。"))

    products = Product.objects.select_for_update(of=("self",))
    if incoming.product_id is not None:
        products = products.filter(pk=incoming.product_id)
    if has_codes:
        products = products.filter(asin_match(asin, lookup="iexact"), sku__iexact=sku)
    try:
        product = products.get()
    except (Product.DoesNotExist, Product.MultipleObjectsReturned):
        if incoming.product_id is not None:
            raise ValidationError(_("ASIN 和 SKU 与原先关联的商品规格不符。")) from None
        raise ValidationError(_("ASIN 和 SKU 必须对应同一个已登记的商品规格。")) from None

    movement = _stock_adjustment(actor, product, StockMovement.Kind.RECEIPT, incoming.quantity, incoming.note)
    movement.incoming_stock = incoming
    product.save(update_fields=("stock",))
    movement.save()
    incoming.product = product
    incoming.received_at = received_at
    incoming.received_by = actor
    incoming.received_asin = asin if has_codes else product.asin
    incoming.received_sku = product.sku
    incoming.save(update_fields=("product", "received_at", "received_by", "received_asin", "received_sku"))
    return incoming


_ORDER_TRANSITIONS = {
    "transit": ((Order.Status.PENDING, Order.Status.DISPATCHED), Order.Status.TRANSIT, OrderEvent.Kind.TRANSIT),
    "close": ((Order.Status.TRANSIT,), Order.Status.CLOSED, OrderEvent.Kind.CLOSED),
    "cancel": ((Order.Status.PENDING,), Order.Status.CANCELLED, OrderEvent.Kind.CANCELLED),
}


def _release_reservations(order, actor, *, shipment_event=None, note, priority_order=None):
    ship = shipment_event is not None
    lines = list(order.lines.all())
    if not lines:
        raise ValidationError(_("订单缺少商品，无法办理。"))
    products = _lock_sales_products(line.product_id for line in lines)
    allocation = (priority_order or order).shipping_allocation(products, lines=lines) if ship else {}
    owners = _owners(products)
    totals = {}
    movements = []
    for line in lines:
        product = products[line.product_id]
        if product.stock_source_id != line.stock_source_id:
            raise ValidationError(_("库存来源已变化，请重新核对。"))
        if ship and line.quantity > allocation[product.pk]:
            raise ValidationError(
                _("商品「%(name)s」实物库存按订单顺序分配后不足，请核对或分批发货。")
                % {"name": product.name}
            )
        pk = product.stock_owner.pk
        totals[pk] = totals.get(pk, 0) + line.quantity
    for pk, quantity in totals.items():
        product = owners[pk]
        if product.reserved < quantity:
            raise ValidationError(_("订单占用库存有误，无法办理。"))
        product.reserved -= quantity
        if ship:
            product.stock -= quantity
            movements.append(StockMovement(
                product=product, actor=actor, order=order, shipment_event=shipment_event,
                kind=StockMovement.Kind.SHIPMENT, quantity_delta=-quantity,
                balance_after=product.stock, note=note,
            ))
    Product.objects.bulk_update(owners.values(), ("stock", "reserved") if ship else ("reserved",))
    if movements:
        StockMovement.objects.bulk_create(movements)


def _shipment_quantities(order, movements):
    quantities = {}
    for pk, source, count in order.lines.values_list("product_id", "stock_source_id", "quantity"):
        owner = source or pk
        quantities[owner] = quantities.get(owner, 0) + count
    expected = {pk: (StockMovement.Kind.SHIPMENT, -count) for pk, count in quantities.items()}
    recorded = {
        product_id: (kind, delta)
        for product_id, kind, delta in movements.values_list("product_id", "kind", "quantity_delta")
    }
    # A correction adjusts the active dispatch. Earlier adjustments were already
    # reversed with their shipment and must not carry into a later dispatch.
    if order.status == Order.Status.TRANSIT:
        latest = order.events.filter(kind=OrderEvent.Kind.TRANSIT).order_by("-pk").values_list("pk", flat=True).first()
        changes = order.stock_movements.filter(
            shipment_event__kind=OrderEvent.Kind.CORRECTION, shipment_event_id__gt=latest or 0,
        )
        for product_id, kind, delta in changes.values_list("product_id", "kind", "quantity_delta"):
            expected_kind = StockMovement.Kind.SHIPMENT if delta < 0 else StockMovement.Kind.UNSHIP
            if kind != expected_kind or product_id not in recorded:
                raise ValidationError(_("出库流水与订单商品不符，请核对后再操作。"))
            original_kind, original_delta = recorded[product_id]
            recorded[product_id] = (original_kind, original_delta + delta)
    if not expected or recorded != expected:
        raise ValidationError(_("出库流水与订单商品不符，请核对后再操作。"))
    return {product_id: -delta for product_id, (_, delta) in recorded.items()}


def _check_pending_stock(order):
    if order.stock_movements.exists():
        latest_kind = order.events.order_by("-pk").values_list("kind", flat=True).first()
        unbalanced = order.stock_movements.order_by().values("product_id").annotate(
            balance=Sum("quantity_delta")
        ).exclude(balance=0)
        if latest_kind != OrderEvent.Kind.UNSHIP or unbalanced.exists():
            raise ValidationError(_("订单已有出库流水，请核对后再办理。"))


def _split_amount(amount, part, whole):
    if amount is None:
        return None
    if not whole:
        return Decimal("0.00")
    with localcontext() as context:
        context.prec = 60
        return (amount * part / whole).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@transaction.atomic
def ship_order_part(actor, order_id, quantities, token, note="", *, revision):
    if not is_factory(actor):
        raise PermissionDenied
    note = _operation_note(note)
    if not quantities:
        raise ValidationError(_("请填写本批发货数量。"))
    quantities = {pk: _quantity(quantity) for pk, quantity in quantities.items()}
    try:
        token = UUID(str(token))
    except (ValueError, AttributeError, TypeError):
        raise ValidationError(_("发货凭据无效，请刷新后重试。")) from None

    order = Order.objects.select_for_update().get(pk=order_id)
    fingerprint = sha256(dumps([sorted(quantities.items()), note]).encode()).hexdigest()
    previous = order.shipment_splits.filter(token=token).select_related("shipped_order").first()
    if previous:
        if fingerprint != previous.fingerprint:
            raise ValidationError(_("这次发货已处理，请刷新后再操作。"))
        return previous.shipped_order
    if order.status != Order.Status.PENDING or order.warehouse_revision != revision:
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))
    _check_pending_stock(order)
    if hasattr(order, "restock_offer"):
        raise ValidationError(_("请按缺货需求中已确认的批次发货。"))

    lines = {line.pk: line for line in order.lines.all()}
    if quantities.keys() - lines.keys() or any(quantities[pk] > lines[pk].quantity for pk in quantities):
        raise ValidationError(_("本批数量超过订单剩余数量，请刷新后核对。"))
    if sum(quantities.values()) >= sum(line.quantity for line in lines.values()):
        raise ValidationError(_("本批包含全部剩余商品，请使用整单发货。"))

    part_amounts = {}
    for pk, quantity in quantities.items():
        line = lines[pk]
        if line.price_per_pound:
            _require_case_weights(line)
            part_amounts[pk] = line.weighted_amount(line.case_weights[:quantity], quantity)
        else:
            part_amounts[pk] = line.unit_price * quantity
    gross = sum(part_amounts.values())
    # Split saved amounts, leaving every rounding remainder on the original order.
    shares = {pk: _split_amount(lines[pk].discount_share, amount, lines[pk].subtotal)
              for pk, amount in part_amounts.items()}
    taxes = {
        pk: _split_amount(lines[pk].tax_amount, amount - (shares[pk] or 0),
                          lines[pk].subtotal - (lines[pk].discount_share or 0))
        for pk, amount in part_amounts.items()
    }
    discount = (sum(shares.values()) if all(line.discount_share is not None for line in lines.values())
                else _split_amount(order.discount_amount, gross, order.merchandise_total))
    tax_amount = sum(taxes.values())
    total = gross - discount + tax_amount
    shipment = Order.objects.create(
        customer_id=order.customer_id, total=total, currency=order.currency,
        delivery_note=order.delivery_note, checkout_token=uuid4(), status=Order.Status.TRANSIT,
        discount_amount=discount, tax_amount=tax_amount,
        warehouse_note=order.warehouse_note, delivery_contact=order.delivery_contact,
        delivery_phone=order.delivery_phone, delivery_address=order.delivery_address,
    )
    # Both orders retain the customer's original order date for history, plus the actual split time in the log.
    Order.objects.filter(pk=shipment.pk).update(created_at=order.created_at)
    child_lines = []
    for pk, quantity in quantities.items():
        line = lines[pk]
        child_lines.append(OrderLine(
            order=shipment, product_id=line.product_id, stock_source_id=line.stock_source_id, sku=line.sku, asin=line.asin, name=line.name,
            variant_label=line.variant_label, unit_price=line.unit_price, quantity=quantity,
            warehouse_note=line.warehouse_note, case_weights=line.case_weights[:quantity],
            weighed_subtotal=part_amounts[pk] if line.price_per_pound else None,
            tax_rate=line.tax_rate, tax_amount=taxes[pk], discount_share=shares[pk],
            **{name: getattr(line, name) for name in ITEM_SNAPSHOT_FIELDS},
        ))
        line.quantity -= quantity
        if line.quantity:
            if line.price_per_pound:
                line.case_weights = line.case_weights[quantity:]
                line.weighed_subtotal -= part_amounts[pk]
            line.tax_amount -= taxes[pk]
            if shares[pk] is not None:
                line.discount_share -= shares[pk]
            line.save(update_fields=("quantity", "case_weights", "weighed_subtotal", "discount_share", "tax_amount"))
        else:
            line.delete()
    OrderLine.objects.bulk_create(child_lines)
    order.total -= total
    order.discount_amount -= discount
    order.tax_amount -= tax_amount
    order.warehouse_revision += 1
    order.save(update_fields=("total", "discount_amount", "tax_amount", "warehouse_revision",
                              *order.update_payment_preview()))
    if order.proposed_rate is not None:
        # Separate invoices each round to cents and require their own payment confirmation.
        shipment.settlement_rate = order.proposed_rate
        shipment.save(update_fields=("settlement_rate", *shipment.update_payment_preview()))
    event = OrderEvent.objects.create(order=shipment, actor=actor, kind=OrderEvent.Kind.TRANSIT, note=note)
    shipment.fulfillment_close_due_at = event.created_at + FULFILLMENT_CLOSE_WINDOW
    shipment.save(update_fields=("fulfillment_close_due_at",))
    _release_reservations(shipment, actor, shipment_event=event, note=note, priority_order=order)
    OrderShipmentSplit.objects.create(source=order, shipped_order=shipment, token=token, fingerprint=fingerprint)
    return shipment

@transaction.atomic
def transition_order(actor, order_id, action, note="", *, revision=None, reviewed_paid=None):
    if not is_factory(actor):
        raise PermissionDenied
    return _transition_order(actor, Order.objects.filter(pk=order_id), action, note, revision=revision,
                             reviewed_paid=reviewed_paid)


@transaction.atomic
def cancel_customer_order(actor, order_id, note="", *, revision=None):
    if not is_customer(actor):
        raise PermissionDenied
    orders = Order.objects.filter(pk=order_id, customer_id=actor.pk)
    return _transition_order(actor, orders, "cancel", note, revision=revision)


@transaction.atomic
def cancel_order_shipment(actor, order_id, shipment_id, note="", *, revision=None):
    if not is_factory(actor):
        raise PermissionDenied
    note = _operation_note(note)
    order = Order.objects.select_for_update().get(pk=order_id)
    shipment = order.events.filter(kind=OrderEvent.Kind.TRANSIT).order_by("-pk").first()
    if shipment is None or shipment.pk != shipment_id:
        raise ValidationError(_("发货记录已变化，请重新核对订单。"))

    previous_reversals = order.events.filter(kind=OrderEvent.Kind.UNSHIP)
    if order.status == Order.Status.PENDING and previous_reversals.filter(pk__gt=shipment.pk).exists():
        return order
    if order.status != Order.Status.TRANSIT:
        raise ValidationError(_("仅已发货且未结单的订单可以取消发货。"))
    if revision is not None and revision != order.warehouse_revision:
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))
    if hasattr(order, "delivery_receipt"):
        raise ValidationError(_("该订单已核对送达，不能撤回发货。"))
    if order.fulfillment_closed_at or (order.fulfillment_close_due_at or shipment.created_at + FULFILLMENT_CLOSE_WINDOW) <= timezone.now():
        raise ValidationError(_("该订单已自动关单，请联系财务处理后续调整。"))

    movements = order.stock_movements.filter(shipment_event=shipment)
    # Shipments from before shipment events were linked have a single set of order movements.
    if not movements.exists() and not previous_reversals.exists():
        movements = order.stock_movements.filter(shipment_event__isnull=True)
    quantities = _shipment_quantities(order, movements)
    products = _lock_products(quantities)
    for line in order.lines.all():
        product = products[line.stock_source_id or line.product_id]
        if (product.sold_by_case != line.sold_by_case or
                (line.sold_by_case and product.units_per_case != line.units_per_case)):
            raise ValidationError(_("商品「%(name)s」的库存单位已变化，请核对箱数与件数后办理退回。")
                                  % {"name": line.name})
    reversal = OrderEvent.objects.create(order=order, actor=actor, kind=OrderEvent.Kind.UNSHIP, note=note)
    returns = []
    for product in products.values():
        quantity = quantities[product.pk]
        product.stock = _quantity(product.stock + quantity)
        product.reserved = _quantity(product.reserved + quantity)
        returns.append(StockMovement(
            product=product, actor=actor, order=order, shipment_event=reversal,
            kind=StockMovement.Kind.UNSHIP, quantity_delta=quantity, balance_after=product.stock, note=note,
        ))
    Product.objects.bulk_update(products.values(), ("stock", "reserved"))
    StockMovement.objects.bulk_create(returns)
    order.status = Order.Status.PENDING
    order.fulfillment_close_due_at = None
    order.fulfillment_closed_at = None
    order.warehouse_revision += 1
    order.save(update_fields=("status", "fulfillment_close_due_at", "fulfillment_closed_at", "warehouse_revision",
                              *order.update_payment_preview()))
    return order


def _require_case_weights(line):
    if line.price_per_pound and len(line.case_weights) != line.quantity:
        raise ValidationError(_("SKU %(sku)s 须完成逐箱称重后才能发货。") % {"sku": line.sku})


def _transition_order(actor, orders, action, note, *, revision=None, reviewed_paid=None):
    try:
        starts, end, event = _ORDER_TRANSITIONS[action]
    except (KeyError, TypeError):
        raise ValidationError(_("请选择有效的订单操作。")) from None
    note = _operation_note(note)

    try:
        order = orders.select_for_update().get()
    except Order.DoesNotExist:
        raise ValidationError(_("该订单不存在。")) from None

    if order.status == end:
        return order
    if order.status not in starts:
        if action == "cancel" and order.cancellation_requires_phone and is_customer(actor):
            raise ValidationError(_("如需取消，请电话联系工厂客服。"))
        raise ValidationError(_("订单状态已变化，请刷新后再办理。"))

    # A factory form binds all decisions, including settlement, to the displayed revision.
    if (revision is not None or action == "transit") and (revision or 0) != order.warehouse_revision:
        raise ValidationError(_("订单状态或内容已经变化，请刷新后再修改。"))
    if action == "close" and order.proposed_rate is not None and not order.active_settlement:
        # A price, weight, quantity or parcel changed after the first review.
        # Require a click on the current revision's displayed net amount.
        order.update_payment_preview(reviewed=True)
        if revision is None or reviewed_paid != format(order.settlement_paid, ".2f"):
            raise ValidationError(_("订单已变更，请核对重算后的实收金额再结单。"))
        order.save(update_fields=("settlement_payable", "settlement_paid", "settlement_revision"))
    if action == "transit":
        for line in order.lines.all():
            _require_case_weights(line)
    if action == "transit" and order.status == Order.Status.DISPATCHED:
        _shipment_quantities(order, order.stock_movements.all())
    if order.status == Order.Status.PENDING:
        _check_pending_stock(order)

    order_event = OrderEvent.objects.create(order=order, actor=actor, kind=event, note=note)
    if order.status == Order.Status.PENDING:
        _release_reservations(order, actor, shipment_event=order_event if action == "transit" else None, note=note)

    order.status = end
    if action == "close":
        from .order_settlement import finalize_payment
        finalize_payment(actor, order)
        order.closed_at = timezone.now()
        order.save(update_fields=("status", "closed_at"))
    elif action == "transit":
        order.fulfillment_close_due_at = order_event.created_at + FULFILLMENT_CLOSE_WINDOW
        order.save(update_fields=("status", "fulfillment_close_due_at"))
    else:
        order.save(update_fields=("status",))
    return order
