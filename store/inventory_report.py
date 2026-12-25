import csv
from io import StringIO

from django.core.paginator import Paginator
from django.db.models import BigIntegerField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _
from django.utils.translation import pgettext
from django.views.decorators.http import require_GET, require_POST

from .access import factory_required, is_admin
from .catalog_index import matching_ids, product_hits
from .models import MAX_QUANTITY, InventoryCategory, InventoryExport, Order, OrderLine, Product


INVENTORY_SORTS = {"available_asc": "orderable_units", "available_desc": "-orderable_units"}
INVENTORY_PRODUCT_ORDER = ("group__name", "group_id", "sku", "pk")


def _filters(values, categories):
    category = values.get("category", "").strip()[:24]
    selected = next((item for item in categories if str(item.pk) == category), None)
    listing = values.get("listing", "").strip()
    sort = values.get("sort", "")
    maximum = values.get("max_available", "").strip()
    max_available = None
    if maximum.isascii() and maximum.isdecimal() and len(maximum) <= len(str(MAX_QUANTITY)):
        quantity = int(maximum)
        if quantity <= MAX_QUANTITY:
            max_available = quantity
    return {
        "q": values.get("q", "").strip()[:160],
        "category": str(selected.pk) if selected else category if category == "uncategorized" else "",
        "category_name": selected.name if selected else "",
        "listing": listing if listing in ("on", "off") else "",
        "sort": sort if sort in INVENTORY_SORTS else "",
        "max_available": max_available,
    }


def _stock_rows(filters):
    rows = Product.objects.filter(group__deleted_at__isnull=True, stock_source_id__isnull=True).select_related("group").order_by(*INVENTORY_PRODUCT_ORDER)
    q = filters["q"]
    category = filters["category"]
    if category == "uncategorized":
        rows = rows.filter(group__category__isnull=True)
    elif category:
        rows = rows.filter(group__category_id=category)
    if filters["listing"]:
        rows = rows.filter(is_listed=filters["listing"] == "on")
    stock_ordering = INVENTORY_SORTS.get(filters.get("sort"))
    max_available = filters.get("max_available")
    if stock_ordering or max_available is not None:
        rows = rows.alias(orderable_units=Greatest(F("stock") - F("reserved"), Value(0), output_field=BigIntegerField()))
        if max_available is not None:
            rows = rows.filter(orderable_units__lte=max_available)
        if stock_ordering:
            rows = rows.order_by(stock_ordering, *INVENTORY_PRODUCT_ORDER)
    if q:
        rows = rows.filter(pk__in=matching_ids(rows, product_hits(rows, q).ids))
    def activity(*statuses):
        lines = OrderLine.objects.filter(
            Q(stock_source_id=OuterRef("pk")) | Q(stock_source_id__isnull=True, product_id=OuterRef("pk")),
            order__status__in=statuses,
        ).order_by().annotate(owner=Coalesce("stock_source_id", "product_id")).values("owner")
        units = lines.annotate(total=Sum("quantity")).values("total")
        return Coalesce(Subquery(units), Value(0), output_field=BigIntegerField())

    return rows.annotate(
        dispatched_quantity=activity(Order.Status.DISPATCHED, Order.Status.TRANSIT),
        completed_quantity=activity(Order.Status.CLOSED),
    )


def _scope(filters):
    parts = []
    if q := filters.get("q"):
        parts.append(_("搜索 %(query)s") % {"query": q})
    if filters.get("category") == "uncategorized":
        parts.append(_("未分类"))
    elif name := filters.get("category_name"):
        parts.append(name)
    if filters.get("listing") == "on":
        parts.append(_("已上架"))
    elif filters.get("listing") == "off":
        parts.append(_("未上架"))
    if (maximum := filters.get("max_available")) is not None:
        parts.append(_("可下单数量不超过 %(quantity)s") % {"quantity": maximum})
    return " · ".join(parts) if parts else _("全部库存")


def _visible_exports(user):
    records = InventoryExport.objects.all()
    return records if is_admin(user) else records.filter(created_by=user)


@factory_required
@require_GET
def inventory_report(request):
    categories = list(InventoryCategory.objects.all())
    filters = _filters(request.GET, categories)
    rows = _stock_rows(filters)
    print_mode = request.GET.get("print") == "1"
    page = None
    if print_mode:
        rows = list(rows)
        count = len(rows)
    else:
        page = Paginator(rows, 24).get_page(request.GET.get("page"))
        rows = page
        count = page.paginator.count
    return render(request, "factory/inventory_report.html", {
        "filters": filters, "categories": categories, "scope": _scope(filters),
        "print_mode": print_mode, "rows": rows, "page": page, "count": count, "max_quantity": MAX_QUANTITY,
    })


def _csv_text(value):
    if value.startswith(("\t", "\r", "\n")) or value.lstrip(" \t\r\n\v\f\ufeff").startswith(
        ("=", "+", "-", "@", "＝", "＋", "－", "＠")
    ):
        return "'" + value
    return value


def _download(record):
    response = HttpResponse(bytes(record.csv_bytes), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(True, record.file_name)
    response["Cache-Control"] = "private, no-store"
    return response


@factory_required
@require_POST
def export_csv(request):
    filters = _filters(request.POST, InventoryCategory.objects.all())
    text = StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow((
        _("商品"), _("规格"), "SKU", "ASIN",
        _("在库"), pgettext("inventory report column", "出库"), _("完成"), _("可下单"), _("已占用"),
    ))
    row_count = 0
    for product in _stock_rows(filters).iterator():
        string_cells = (product.group.name, product.variant_label or _("单规格"), product.sku, product.asin)
        writer.writerow((
            *map(_csv_text, string_cells),
            product.stock,
            product.dispatched_quantity,
            product.completed_quantity,
            product.available_stock,
            product.reserved,
        ))
        row_count += 1
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
    record = InventoryExport.objects.create(
        created_by=request.user,
        filters=filters,
        row_count=row_count,
        file_name=f"inventory-distribution-{stamp}.csv",
        csv_bytes=text.getvalue().encode("utf-8-sig"),
    )
    return _download(record)


@factory_required
@require_GET
def export_history(request):
    records = _visible_exports(request.user).select_related("created_by").defer("csv_bytes")
    page = Paginator(records, 24).get_page(request.GET.get("page"))
    rows = [(record, _scope(record.filters)) for record in page]
    return render(request, "factory/inventory_exports.html", {"page": page, "rows": rows})


@factory_required
@require_GET
def export_download(request, pk):
    return _download(get_object_or_404(_visible_exports(request.user), pk=pk))
