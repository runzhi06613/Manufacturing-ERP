from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib import messages
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Prefetch
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.cache import add_never_cache_headers
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET

from .access import factory_required
from .models import Order, OrderDeliveryReceipt, OrderLine, PickZone
from .xlsx_exports import xlsx_download


MAX_SELECTED_ORDERS = 100
ORDER_ID = forms.IntegerField(min_value=1, max_value=2**63 - 1)
ZONES = (PickZone.FROZEN, PickZone.DRY, PickZone.UNSPECIFIED)
DOCUMENTS = {"pick": _("拣货单"), "invoice": _("账单"), "both": _("拣货单和账单")}


def _pick_orders():
    lines = OrderLine.objects.select_related("product__group").order_by("sku", "pk")
    return (Order.objects.exclude(status=Order.Status.CANCELLED)
            .select_related("customer", "customer__customerbillingprofile")
            .annotate(received=Exists(OrderDeliveryReceipt.objects.filter(
                order_id=OuterRef("pk"), outcome=OrderDeliveryReceipt.Outcome.CONFIRMED,
            )))
            .prefetch_related(Prefetch("lines", queryset=lines)))


def _pick_rows(order):
    groups = {name: [] for name in ZONES}
    cases = loose = 0
    for line in order.lines.all():
        zone = line.pick_zone or line.product.pick_zone
        # The name and option on the order remain authoritative after catalogue changes.
        english = line.product.group.english_name.strip()
        name = line.name
        if english and english.casefold() not in name.casefold() and line.product.group.name in name:
            name = f"{english} ({name})"
        groups[PickZone(zone)].append({
            "line": line, "name": name,
            "pounds": sum(Decimal(w) for w in line.case_weights) if line.case_weights else None,
        })
        # Convert each line from its own order snapshot. Never pool different SKUs or orders.
        line_cases, line_loose = line.cases_and_loose_units
        cases += line_cases
        loose += line_loose
    return {
        "order": order,
        "groups": [(zone.label if zone else "", groups[zone]) for zone in ZONES if groups[zone]],
        "cases": cases, "loose": loose,
        "balance": Decimal("0.00") if order.status == Order.Status.CLOSED else order.total,
        "provisional": order.status in (Order.Status.PENDING, Order.Status.DISPATCHED),
    }


def _xlsx_totals(number, label, totals):
    for key, unit in (("cases", _("总箱数")), ("loose", _("散件数"))):
        yield (number, "", str(label), "", str(unit), "", totals[key])


def _xlsx_rows(sheets, batch):
    for sheet in sheets:
        order = sheet["order"]
        for zone, rows in sheet["groups"]:
            for row in rows:
                line = row["line"]
                yield (
                    order.number, order.customer.first_name or order.customer.username, str(zone),
                    line.sku, row["name"], line.variant_label, line.quantity, line.weight_lb,
                    line.warehouse_note, order.warehouse_note, order.delivery_contact, order.delivery_phone,
                    order.delivery_address, order.delivery_note, order.customer.username,
                )
        yield from _xlsx_totals(order.number, _("订单合计"), sheet)
    yield from _xlsx_totals("", _("批次总计"), batch)


def _load_orders(pk, ids):
    # Keep totals, reassigned customers and prefetched items in one snapshot.
    # No write locks and no transaction held during rendering or streaming.
    standalone = not connection.in_atomic_block and connection.get_autocommit()
    with transaction.atomic():
        if standalone and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if pk is not None:
            return [get_object_or_404(_pick_orders(), pk=pk)]
        return list(_pick_orders().filter(pk__in=ids).order_by("created_at", "pk"))


@factory_required
@require_GET
def picking(request, pk=None):
    document = request.GET.get("document", "pick")
    if document not in DOCUMENTS:
        return HttpResponseBadRequest()
    ids = None
    if pk is None:
        raw_ids = request.GET.getlist("selected")
        try:
            if not 1 <= len(raw_ids) <= MAX_SELECTED_ORDERS:
                raise forms.ValidationError("")
            ids = {ORDER_ID.clean(raw_id) for raw_id in raw_ids}
        except forms.ValidationError:
            messages.error(request, _("请选择 1 至 100 张订单。"))
            return redirect("factory:orders")
    selected = _load_orders(pk, ids)
    if ids is not None and len(selected) != len(ids):
        messages.error(request, _("部分订单已取消或找不到，请重新选择。"))
        return redirect("factory:orders")
    sheets = [_pick_rows(order) for order in selected]
    batch = {key: sum(sheet[key] for sheet in sheets) for key in ("cases", "loose")}
    if request.GET.get("format") == "xlsx":
        if document != "pick":
            return HttpResponseBadRequest()
        columns = [
            (_("订单号"), 18), (_("客户"), 22), (_("拣货分区"), 14), ("SKU", 20), (_("商品"), 36),
            (_("商品规格"), 22), (_("下单数量"), 14), (_("标称重量（磅）"), 16),
            (_("商品备注"), 35), (_("仓库备注"), 35), (_("收货联系人"), 20),
            (_("收货联系电话"), 22), (_("收货地址"), 45), (_("收货备注"), 40), (_("客户账号"), 22),
        ]
        response = xlsx_download(columns, _xlsx_rows(sheets, batch), filename="picking-list.xlsx",
                                 sheet_title=_("拣货单"), text_columns=(1, 2, 4, 5, 6, 9, 10, 11, 12, 13, 14, 15))
    else:
        response = render(request, "factory/picking.html", {
            "sheets": sheets, "batch": batch, "document": document, "title": DOCUMENTS[document],
            "remit_to": settings.ERP_STATEMENT_REMIT_TO,
        })
    add_never_cache_headers(response)
    return response
