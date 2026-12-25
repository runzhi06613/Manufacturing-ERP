from django.db.models import Prefetch
from django.http import StreamingHttpResponse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _

from .models import OrderLine
from .order_exports import beijing_timestamp, csv_rows, usd_column
from .xlsx_exports import xlsx_download


EXPORT_FORMATS = {"xlsx", "csv"}
EXPORT_CONTENT = {"summary", "lines"}


def _columns(detail):
    common = (
        (_("订单号"), 18), (_("客户账号"), 24),
        (_("结单时间（北京时间）"), 25), (_("币种"), 11),
    )
    if detail:
        return (*common, (_("商品"), 30), (_("商品规格"), 26), (_("当前库存分类"), 22),
                ("SKU", 20), ("ASIN", 16), (_("数量"), 12), usd_column(_("下单单价")), usd_column(_("小计")))
    return (*common, usd_column(_("订单货值")))


def _rows(orders, *, detail, native_dates):
    orders = orders.select_related("customer")
    if detail:
        orders = orders.prefetch_related(Prefetch(
            "lines", queryset=OrderLine.objects.select_related("product__group__category"),
        ))
    for order in orders.iterator(chunk_size=100):
        common = (
            order.number, order.customer.get_username(),
            beijing_timestamp(order.closed_at, native_dates=native_dates), order.currency,
        )
        if detail:
            for line in order.lines.all():
                category = line.product.group.category
                yield (*common, line.name, line.variant_label, category.name if category else str(_("未分类")),
                       line.sku, line.asin, line.quantity, line.unit_price, line.subtotal)
        else:
            yield (*common, order.total)


def export_ledger(orders, *, format_name, content, start, end):
    detail = content == "lines"
    native_dates = format_name == "xlsx"
    columns = _columns(detail)
    rows = _rows(orders, detail=detail, native_dates=native_dates)
    filename = f"finance-ledger-{content}-{start.isoformat()}_{end.isoformat()}.{format_name}"
    if native_dates:
        title = _("订单商品明细") if detail else _("账单汇总")
        return xlsx_download(columns, rows, filename=filename, sheet_title=title)
    response = StreamingHttpResponse(
        csv_rows([label for label, _width in columns], rows), content_type="text/csv; charset=utf-8",
    )
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response
