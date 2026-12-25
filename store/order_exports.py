import csv
from unicodedata import normalize

from django.db.models import Prefetch
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _

from .models import Order, OrderDeliveryReceipt, OrderLine
from .order_reporting import with_cancelled_at
from .report_dates import BEIJING
from .xlsx_exports import xlsx_download


def usd_column(label, width=24):
    """Keep amounts numeric in spreadsheets and CSV; put the unit in the heading."""
    return f"{label} (USD)", width


def _columns(*, detail, factory):
    columns = [(_("订单号"), 18)]
    if factory:
        columns.append((_("客户账号"), 22))
    columns.extend((
        (_("下单时间（北京时间）"), 28), (_("订单状态"), 20),
        (_("完成时间（北京时间）"), 28), (_("取消时间（北京时间）"), 28),
    ))
    if detail:
        columns.extend(((_("商品"), 32), (_("商品规格"), 24)))
        if factory:
            columns.extend((("SKU", 20), ("ASIN", 16)))
        columns.extend((
            (_("数量"), 12),
            usd_column(_("下单单价")),
            usd_column(_("小计")),
        ))
    else:
        columns.extend(((_("数量"), 12), usd_column(_("订单货值"))))
    columns.append((_("收货备注"), 40))
    return columns


def beijing_timestamp(timestamp, *, native_dates):
    if timestamp is None:
        return None if native_dates else ""
    local = timezone.localtime(timestamp, BEIJING).replace(tzinfo=None)
    return local if native_dates else local.isoformat(sep=" ", timespec="seconds")


def _order_rows(orders, *, detail, factory, status_labels, line_filter, native_dates=False):
    lines = OrderLine.objects.only("order_id", "name", "variant_label", "sku", "asin", "quantity", "unit_price", "weighed_subtotal")
    if detail and line_filter:
        lines = lines.filter(**line_filter)
    orders = orders.prefetch_related(None).prefetch_related(Prefetch("lines", queryset=lines))
    if factory:
        orders = orders.select_related("customer")
    orders = orders.select_related("delivery_receipt").defer("delivery_receipt__lines")

    for order in with_cancelled_at(orders).iterator(chunk_size=100):
        common = [order.number]
        if factory:
            common.append(order.customer.get_username())
        common.extend((
            beijing_timestamp(order.created_at, native_dates=native_dates), status_labels[order.status],
            beijing_timestamp(order.closed_at, native_dates=native_dates), beijing_timestamp(order.cancelled_at, native_dates=native_dates),
        ))
        order_lines = list(order.lines.all())
        receipt = getattr(order, "delivery_receipt", None)
        delivery_cancelled = receipt is not None and receipt.outcome == OrderDeliveryReceipt.Outcome.CANCELLED
        if detail:
            for line in order_lines:
                quantity = 0 if delivery_cancelled else line.quantity
                subtotal = receipt.final_total if delivery_cancelled else line.subtotal
                codes = (line.sku, line.asin) if factory else ()
                yield (*common, line.name, line.variant_label, *codes,
                       quantity, line.unit_price, subtotal, order.delivery_note)
        else:
            quantity = 0 if delivery_cancelled else sum(line.quantity for line in order_lines)
            total = receipt.final_total if delivery_cancelled else order.total
            yield (*common, quantity, total, order.delivery_note)


class _CSVBuffer:
    def write(self, data):
        return data


def _csv_value(value):
    if not isinstance(value, str):
        return value
    # Excel and other CSV viewers may treat formula-leading text as executable.
    normalized = normalize("NFKC", value)
    if normalized.startswith(("\t", "\r", "\n")) or normalized.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_rows(headers, rows):
    writer = csv.writer(_CSVBuffer())
    yield "\ufeff"
    yield writer.writerow(headers)
    for row in rows:
        yield writer.writerow(_csv_value(value) for value in row)


def export_orders(request, orders, *, format_name, detail, factory, line_filter=None):
    """Export the exact order scope selected and authorized by the caller."""
    if format_name not in {"csv", "xlsx", "print"}:
        raise Http404

    columns = _columns(detail=detail, factory=factory)
    headers = [label for label, _width in columns]
    status_labels = {code: str(label) for code, label in Order.Status.choices}
    rows = _order_rows(orders, detail=detail, factory=factory, status_labels=status_labels,
                       line_filter=line_filter, native_dates=format_name == "xlsx")
    date = timezone.localdate(timezone=BEIJING).isoformat()
    mode = "detail" if detail else "summary"
    if format_name == "csv":
        response = StreamingHttpResponse(csv_rows(headers, rows), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = content_disposition_header(True, f"orders-{mode}-{date}.csv")
    elif format_name == "xlsx":
        sheet_title = _("订单明细") if detail else _("订单汇总")
        response = xlsx_download(columns, rows, filename=f"orders-{mode}-{date}.xlsx", sheet_title=sheet_title)
    else:
        response = render(request, "store/order_export_print.html", {
            "title": _("订单商品明细") if detail else _("订单汇总"),
            "headers": headers, "rows": rows, "factory": factory, "detail": detail,
        })
    add_never_cache_headers(response)
    return response
