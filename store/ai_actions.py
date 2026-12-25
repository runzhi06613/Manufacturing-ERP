"""Limited, role-checked edits supported by the assistant's review screen."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils.translation import gettext as _

from .access import is_admin, is_factory, is_finance
from .audit import record
from .feedback import send_feedback_reply
from .models import MAX_QUANTITY, FeedbackReply, FeedbackThread, Order, Product, ProductGroup, StockMovement
from .services import change_stock


_KINDS = {"add": StockMovement.Kind.RECEIPT, "subtract": StockMovement.Kind.ISSUE}


def _number(value, label, maximum=2**63 - 1):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValidationError(label)
    return value


def _text(value, label, limit, *, required=True):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValidationError(label)
    text = value.strip()
    if required and not text:
        raise ValidationError(label)
    return text


def _changed(label, before, after):
    return {"label": str(label), "before": str(before), "after": str(after)}


def _required_record(query, message):
    row = query.first()
    if row is None:
        raise ValidationError(message)
    return row


def _stock_preview(args, lock):
    products = Product.objects.filter(group__deleted_at__isnull=True, stock_source_id__isnull=True).select_related("group")
    missing = _("找不到可调整的商品，请核对 SKU。")
    if "product_id" in args:
        target = _number(args["product_id"], missing)
        product = _required_record(products.filter(pk=target), missing)
    else:
        sku = _text(args.get("sku"), _("请输入要调整的完整 SKU。"), 64)
        matches = list(products.filter(sku__iexact=sku).order_by("pk")[:2])
        if len(matches) != 1:
            raise ValidationError(missing if not matches else _("此 SKU 有多个匹配项，请核对后再试。"))
        product = matches[0]

    if lock:
        # Match the group-first locking order used by the factory stock adjustment service.
        _required_record(ProductGroup.objects.select_for_update().filter(
            pk=product.group_id, deleted_at__isnull=True,
        ), missing)
        product = _required_record(products.select_for_update(of=("self",)).filter(pk=product.pk), missing)

    direction = args.get("direction")
    if not isinstance(direction, str) or direction not in _KINDS:
        raise ValidationError(_("请选择增加或减少库存。"))
    quantity = _number(args.get("quantity"), _("请输入有效的库存数量。"), MAX_QUANTITY)
    requested_unit = args.get("unit")
    if requested_unit in ("个", "個"):
        requested_unit = "件"
    if requested_unit is not None and requested_unit != ("箱" if product.sold_by_case else "件"):
        raise ValidationError(_("数量单位与该 SKU 的库存单位不符，请按商品库存单位填写。"))
    note = _text(args.get("note", ""), _("库存调整备注最多 500 字。"), 500, required=False)
    if direction == "subtract" and quantity > product.available_stock:
        raise ValidationError(_("可出库数量不足，待发订单占用的库存不能手工出库。"))
    updated = product.stock + quantity if direction == "add" else product.stock - quantity
    if updated > MAX_QUANTITY:
        raise ValidationError(_("调整后的库存超出系统上限。"))

    unit = _("箱") if product.sold_by_case else _("件")
    changes = [_changed(_("实物库存"), f"{product.stock} {unit}", f"{updated} {unit}")]
    if note:
        changes.append(_changed(_("备注"), "", note))
    subject = " · ".join(value for value in (product.group.name, product.variant_label, product.sku) if value)
    return {
        "action": "adjust_stock", "args": {
            "product_id": product.pk, "direction": direction, "quantity": quantity, "note": note,
            "unit": requested_unit,
        },
        "subject": subject, "changes": changes, "url": reverse("factory:product_detail", args=[product.pk]),
        "version": [product.group_id, product.group.name, product.sku, product.variant_label, product.stock,
                    product.reserved, product.sold_by_case],
    }


def _support_preview(args, lock):
    missing = _("找不到指定的客户会话，请核对会话编号。")
    pk = _number(args.get("thread_id"), missing)
    threads = FeedbackThread.objects.filter(origin=FeedbackThread.Origin.CUSTOMER)
    if lock:
        threads = threads.select_for_update()
    thread = _required_record(threads.filter(pk=pk), missing)
    body = _text(args.get("body"), _("请填写 1 到 4000 字的回复。"), 4000)
    latest = thread.replies.order_by("-created_at", "-pk").values_list("pk", flat=True).first()
    return {
        "action": "reply_support", "args": {"thread_id": thread.pk, "body": body},
        "subject": _("客服会话 #%(number)s · %(title)s") % {"number": thread.pk, "title": thread.subject},
        "changes": [_changed(_("发送客服回复"), "", body)],
        "url": reverse("factory:feedback_detail", args=[thread.pk]),
        "version": [thread.author_id, thread.subject, latest],
    }


def _finance_preview(args, lock):
    missing = _("找不到可备注的财务订单，请核对已发货或已完成的订单号。")
    number = args.get("order_id", args.get("order_number"))
    if isinstance(number, str):
        number = number.strip().upper().removeprefix("SO-")
    pk = _number(number, missing)
    orders = Order.objects.filter(status__in=(Order.Status.TRANSIT, Order.Status.CLOSED))
    if lock:
        orders = orders.select_for_update()
    order = _required_record(orders.filter(pk=pk), missing)
    note = _text(args.get("note"), _("请填写 1 到 500 字的财务跟进备注。"), 500)
    if note == order.finance_note:
        raise ValidationError(_("财务跟进备注没有变化。"))
    return {
        "action": "finance_note", "args": {"order_id": order.pk, "note": note},
        "subject": order.number, "changes": [_changed(_("财务跟进备注"), order.finance_note, note)],
        "url": reverse("finance:order_detail", args=[order.pk]),
        "version": [order.status, order.currency, str(order.total), order.warehouse_revision, order.finance_note],
    }


_ACTIONS = {
    "adjust_stock": ("factory", is_factory, _stock_preview),
    "reply_support": ("factory", is_admin, _support_preview),
    "finance_note": ("finance", is_finance, _finance_preview),
}


def build_preview(user, workspace, action, args, *, lock=False):
    """Resolve a single action and describe it without changing business records."""
    allowed = _ACTIONS.get(action) if isinstance(action, str) else None
    if allowed is None or workspace != allowed[0] or not allowed[1](user):
        raise PermissionDenied
    if not isinstance(args, dict):
        raise ValidationError(_("修改内容格式不正确。"))
    return allowed[2](args, lock)


@transaction.atomic
def execute_existing(user, workspace, action, args, *, token):
    """Run an already reviewed action using the existing role's service."""
    preview = build_preview(user, workspace, action, args, lock=True)
    args = preview["args"]
    if action == "adjust_stock":
        change_stock(user, args["product_id"], _KINDS[args["direction"]], args["quantity"], args["note"], token=token)
    elif action == "reply_support":
        send_feedback_reply(user, args["thread_id"], FeedbackReply(body=args["body"]))
    else:
        order = Order.objects.get(pk=args["order_id"])
        previous = order.finance_note
        order.finance_note = args["note"]
        order.save(update_fields=("finance_note",))
        record(user, "update", order, {"finance_note": previous}, {"finance_note": order.finance_note})
    return {"subject": preview["subject"], "url": preview["url"]}
