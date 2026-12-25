from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import (
    BigIntegerField, Case, Count, DecimalField, Exists, ExpressionWrapper, F, Max, OuterRef, Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Coalesce, Greatest, Round
from django.utils import timezone
from django.utils.translation import gettext as _

from .access import is_customer, is_factory, is_finance
from .ai_navigation import PAGE_KEYS, allowed_pages, open_erp_page, source_link as _source
from .ai_product_search import finance_product_lines, search_products
from .catalog_codes import asin_match, catalog_asin
from .catalog_search import UNIT_CODES, product_request, ranked_catalog_matches
from .customer_catalog import customer_catalog, Membership
from .finance_reporting import closed_orders, detail_orders, receivables
from .inventory_report import _stock_rows
from .models import (
    MAX_QUANTITY, CartItem, Currency, IncomingStock, InventoryCategory, Order, OrderDeliveryReceipt, OrderEvent,
    OrderLine, Product, ProductGroup, StockMovement,
)
from .order_reporting import visible_order_history
from .search_engine import normalize_text, query_terms
from .report_dates import BEIJING, MAX_REPORT_DAYS, MIN_REPORT_DATE, REPORT_PERIODS, US_EASTERN, US_PACIFIC, date_window, report_window
from .sales_trend import daily_sales, sales_line_match, sales_search_identifier, with_sales_asin
from .settlements import SETTLEMENT_WINDOW
from .stock_report import _movement_totals


@dataclass(frozen=True)
class DateWindow:
    start: datetime | None = None
    end: datetime | None = None
    period: str = "all"

    def filters(self, field):
        if self.start is None:
            return {}
        return {f"{field}__gte": self.start, f"{field}__lt": self.end}

    def data(self):
        return {
            "time_zone": BEIJING.key,
            "start_date": self.start.date().isoformat() if self.start else None,
            "end_date": (self.end.date() - timedelta(days=1)).isoformat() if self.end else None,
        }


def _window(args, default, *, allow_all=True):
    start_date, end_date = args.get("start_date"), args.get("end_date")
    if "start_date" in args or "end_date" in args:
        if not (start_date and end_date) or "days" in args or "period" in args:
            raise ValueError("Provide start_date and end_date together, without days or period.")
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if start.isoformat() != start_date or end.isoformat() != end_date:
            raise ValueError("Use YYYY-MM-DD dates.")
        today = timezone.localdate(timezone=BEIJING)
        if not MIN_REPORT_DATE <= start <= end <= today or (end - start).days >= MAX_REPORT_DAYS:
            raise ValueError("Choose an inclusive date range of at most 365 days from 1900-01-01 to today.")
        return DateWindow(*date_window(start, end))
    if "days" in args:
        if "period" in args:
            raise ValueError("Choose either days or period.")
        today = timezone.localdate(timezone=BEIJING)
        first = today - timedelta(days=args["days"] - 1)
        return DateWindow(*date_window(first, today))
    period = args.get("period", default)
    if period == "all" and not allow_all:
        raise ValueError("Sales rankings use windows of at most 365 days.")
    dates = report_window(period)
    return DateWindow(*dates, period=period) if dates else DateWindow()


def _report_period(window):
    if window.start is None or window.period != "all":
        return window.period
    today = timezone.localdate(timezone=BEIJING)
    offsets = ((window.start.date() - today).days, (window.end.date() - today).days)
    return next((key for key, (_, dates) in REPORT_PERIODS.items() if dates == offsets), "all")


def _report_date_filters(window):
    period = _report_period(window)
    if period != "all" or not window.start:
        return {"period": period}
    return {"start_date": window.start.date().isoformat(), "end_date": (window.end.date() - timedelta(days=1)).isoformat()}


def _time(value, zone=BEIJING):
    return timezone.localtime(value, zone).isoformat(timespec="seconds") if value else None


def _money(value):
    return f"{value:.2f}"


def _product_match(q, prefix=""):
    return (Q(**{f"{prefix}group__name__icontains": q}) | Q(**{f"{prefix}name__icontains": q})
            | Q(**{f"{prefix}sku__icontains": q}) | asin_match(q, prefix=prefix))


def _bounded_rows(queryset, args):
    limit = args.get("limit", 10)
    page = args.get("page", 1)
    offset = (page - 1) * limit
    rows = list(queryset[offset:offset + limit + 1])
    return rows[:limit], {"page": page, "has_more": len(rows) > limit}


def _unique_match(query, rows, paging):
    return bool(query) and paging["page"] == 1 and len(rows) == 1 and not paging["has_more"]


def _line_amount():
    return Coalesce("weighed_subtotal", F("unit_price") * F("quantity"),
                    output_field=DecimalField(max_digits=38, decimal_places=2))


def _amount_annotations(amount, *, when=None):
    return {"amount_usd": Sum(amount, filter=when, default=0)}


def _amount_fields(values, *, prefix="amount"):
    return {f"{prefix}_usd": _money(values["amount_usd"])}


def _line_totals(lines):
    totals = lines.aggregate(units=Sum("quantity", default=0), **_amount_annotations(_line_amount()))
    return {"units": int(totals["units"]), **_amount_fields(totals)}


def _rank_lines(lines, args, *, prior_start=None, show_codes=True):
    grouping = args.get("group_by", "sku")
    metric = args.get("metric", "units")
    fields = ("product__group_id", "product__group__name", "product__group__asin") if grouping == "product" else (
        "sku", "sales_asin", "product__group__name",
    )
    if grouping == "sku":
        lines = with_sales_asin(lines)
        if not show_codes:
            fields += ("variant_label",)
    current = Q(order__closed_at__gte=prior_start) if prior_start is not None else None
    annotation = {"units": Sum("quantity", filter=current, default=0),
                  **_amount_annotations(_line_amount(), when=current)}
    if prior_start is not None:
        annotation["previous_units"] = Sum("quantity", filter=~current, default=0)
    ranked = lines.values(*fields).annotate(**annotation)
    if metric in ("increase", "decrease"):
        ranked = ranked.annotate(change=F("units") - F("previous_units"))
        if metric == "increase":
            ranked = ranked.filter(change__gt=0).order_by("-change", *fields)
        else:
            ranked = ranked.filter(change__lt=0).order_by("change", *fields)
    else:
        sort_field = "amount_usd" if metric == "amount" else metric
        ranked = ranked.filter(units__gt=0).order_by(f"-{sort_field}", *fields)
    rows, paging = _bounded_rows(ranked, args)
    output = []
    for row in rows:
        item = {"product": row["product__group__name"], "units": int(row["units"]), **_amount_fields(row)}
        if show_codes:
            if grouping == "sku":
                item.update(sku=row["sku"], asin=row["sales_asin"])
            else:
                item["asin"] = row["product__group__asin"] or None
        elif grouping == "sku":
            item["variant"] = row["variant_label"]
        if prior_start is not None:
            item["previous_units"] = int(row["previous_units"])
            item["units_change"] = item["units"] - item["previous_units"]
        output.append(item)
    return {"ranked_by": metric, "grouped_by": grouping if show_codes or grouping == "product" else "variant",
            "rows": output, **paging}


def _sales_ranking(user, args):
    window = _window(args, "7d", allow_all=False)
    days = (window.end - window.start).days
    q = args.get("q", "")
    previous = window.start - timedelta(days=days)
    current = OrderLine.objects.filter(order__status=Order.Status.CLOSED, **window.filters("order__closed_at"))
    comparison = OrderLine.objects.filter(order__status=Order.Status.CLOSED,
                                          order__closed_at__gte=previous, order__closed_at__lt=window.end)
    identifier = sales_search_identifier(q, comparison)
    if q:
        match = sales_line_match(q, identifier)
        current = current.filter(match)
        comparison = comparison.filter(match)
    output = _rank_lines(comparison, args, prior_start=window.start)
    for row in output["rows"]:
        row["average_daily_units"] = f"{Decimal(row['units']) / days:.2f}"
    sources = [_source("factory:orders", _("已完成订单"), query={"status": "closed", **_report_date_filters(window)})]
    linked_report_filters = {}
    today = timezone.localdate(timezone=BEIJING)
    end = window.end.date() - timedelta(days=1)
    if end <= today and output["ranked_by"] == "units" and output["grouped_by"] == "sku":
        linked_report_filters = {"days": days, "sort": "desc", "q": q, "identifier": identifier}
        if end < today or "end_date" in args:
            linked_report_filters["end"] = end.isoformat()
        sources.insert(0, _source("factory:sales", _("销量统计"), query=linked_report_filters))
    return {"date_basis": "completed_at", "filter": q, "window": window.data(), "totals": _line_totals(current),
            "linked_report_filters": linked_report_filters,
            "previous_window": DateWindow(previous, window.start).data(), **output}, sources


def _product_output(product, *, show_codes=True):
    fields = {"product": product.group.name, "variant": product.variant_label}
    if show_codes:
        fields.update(sku=product.sku, asin=product.asin)
    return fields


def _incoming_shipments(user, args):
    q = args.get("q", "")
    status = args.get("status", "all")
    records = IncomingStock.objects.select_related("product__group")
    if q:
        records = records.filter(Q(name__icontains=q) | Q(received_asin__icontains=q) | Q(received_sku__icontains=q)
                                 | _product_match(q, "product__"))
    if status == "due":
        records = records.filter(received_at__isnull=True, expected_at__lte=timezone.now())
    elif status != "all":
        records = records.filter(received_at__isnull=status == "in_transit")
    totals = records.aggregate(
        shipments=Count("pk"),
        in_transit_units=Sum("quantity", filter=Q(received_at__isnull=True), default=0),
        received_units=Sum("quantity", filter=Q(received_at__isnull=False), default=0),
    )
    records = records.order_by(F("received_at").desc(nulls_first=True), "expected_at", "-pk")
    rows, paging = _bounded_rows(records, args)
    output = [{"product": item.display_name, "variant": item.product.variant_label if item.product_id else None,
               "sku": item.display_sku or None, "asin": item.display_asin or None,
               "quantity": item.quantity, "status": item.status,
               "expected_arrival": _time(item.expected_at), "actual_arrival": _time(item.received_at),
               "expected_arrival_us_eastern": _time(item.expected_at, US_EASTERN),
               "expected_arrival_us_pacific": _time(item.expected_at, US_PACIFIC),
               "actual_arrival_us_eastern": _time(item.received_at, US_EASTERN),
               "actual_arrival_us_pacific": _time(item.received_at, US_PACIFIC)} for item in rows]
    sources = [_source("factory:incoming_list", _("入库在途"), query={"q": q, "status": status if status != "all" else ""})]
    if _unique_match(q, rows, paging):
        sources.insert(0, _source("factory:incoming_detail", _("入库记录"), args=[rows[0].pk]))
    return {"time_zone": BEIJING.key, "status_filter": status,
            "totals": {key: int(value) for key, value in totals.items()}, "rows": output, **paging}, sources


def _product_sales_curve(user, args):
    query = args.get("q", "")
    if not query:
        raise ValueError("Provide a product name, SKU or ASIN.")
    choose_product = [_source("factory:products", _("商品与库存"), query={"q": query})]
    group = ProductGroup.objects.filter(asin__iexact=query).first()
    product = None
    if group is None:
        products = list(Product.objects.filter(sku__iexact=query).select_related("group")[:2])
        if not products:
            products = list(Product.objects.filter(legacy_asin__iexact=query).select_related("group")[:8])
        if len(products) > 1:
            return {"found": False, "matching_variants": [_product_output(item) for item in products]}, choose_product
        if products:
            product = products[0]
            group = product.group
    if group is None:
        groups = ProductGroup.objects.filter(name__iexact=query).order_by("pk")
        matched = list(groups[:8])
        if not matched:
            matched = list(ProductGroup.objects.filter(name__icontains=query).order_by("name", "pk")[:8])
        if len(matched) != 1:
            return {"found": False, "matching_product_names": [item.name for item in matched]}, choose_product
        group = matched[0]

    days = args.get("days", 30)
    result = daily_sales(group.pk, product.pk if product else None, days=days)
    result["product"] = group.name
    result["sku"] = product.sku if product else None
    result["asin"] = group.asin or (product.asin if product else None)
    return {"found": True, "date_basis": "completed_at", **result}, [
        _source("factory:product_group_sales", _("销售曲线"), args=[group.pk],
                query={"days": days, "variant": product.pk if product else None}),
    ]


def _factory_price(product):
    # Same fields as the factory detail page. A shared stock owner does not
    # determine the selling SKU's price, unit or weight.
    return {"list_price_usd": _money(product.price), **_pricing_basis(product),
            "weight_lb": str(product.weight_lb) if product.weight_lb is not None else None}


def _inventory_lookup(user, args, *, name_search=False):
    q = args.get("q", "")
    listing = args.get("listing", "")
    category = args.get("category", "")
    sort = args.get("sort", "product")
    categories = InventoryCategory.objects.filter(name__icontains=category) if category else None
    source_query = {"q": q, "listing": listing}
    if category == "uncategorized":
        source_query["category"] = category
    products = _stock_rows({"q": "" if name_search else q, "category": source_query.get("category", ""), "listing": listing})
    if name_search:
        products = search_products(products, q)
    if categories is not None and category != "uncategorized":
        products = products.filter(group__category__in=categories)
        matching = list(categories.values_list("pk", flat=True)[:2])
        if len(matching) == 1:
            source_query["category"] = matching[0]
    if "max_available" in args:
        products = products.filter(stock__lte=F("reserved") + args["max_available"])
    available = Greatest(F("stock") - F("reserved"), Value(0), output_field=BigIntegerField())
    totals = products.aggregate(variants=Count("pk"), on_hand=Sum("stock", default=0),
                                reserved_total=Sum("reserved", default=0), available_to_order=Sum(available, default=0))
    totals["reserved"] = totals.pop("reserved_total")
    products = products.select_related("group__category")
    if sort != "product":
        direction = available.asc() if sort == "available_asc" else available.desc()
        products = products.order_by(direction, "group__name", "sku", "pk")
    rows, paging = _bounded_rows(products, args)
    data = [{**_product_output(product), **(_factory_price(product) if q else {}),
             "category": product.group.category.name if product.group.category else None,
             "listed": product.is_listed, "on_hand": product.stock, "reserved": product.reserved,
             "available_to_order": product.available_stock,
             "order_outstanding_dispatched_units": int(product.dispatched_quantity),
             "order_completed_units_all_time": int(product.completed_quantity)} for product in rows]
    source_query.update(sort=sort if sort != "product" else "", max_available=args.get("max_available"))
    sources = [_source("factory:inventory_report", _("库存明细分布"), query=source_query)]
    if _unique_match(q, rows, paging):
        sources.insert(0, _source("factory:product_detail", _("商品详情"), args=[rows[0].pk]))
    return {"as_of": _time(timezone.now()), "filter": q, "sort": sort,
            "totals": {key: int(value) for key, value in totals.items()}, "rows": data, **paging}, sources


def _stock_movements(user, args):
    q = args.get("q", "")
    window = _window(args, "today")
    if window.start is None:
        window = _window({"days": MAX_REPORT_DAYS}, "today")
    mode = args.get("mode", "summary")
    sort = args.get("sort", "product")
    if mode == "details" and sort != "product":
        raise ValueError("Use summary mode to rank stock quantities across SKUs.")
    moves = StockMovement.objects.filter(**window.filters("created_at"))
    if q:
        moves = moves.filter(_product_match(q, "product__"))
    if kind := args.get("kind"):
        moves = moves.filter(kind=kind)
    totals = {key: int(value) for key, value in moves.aggregate(**_movement_totals()).items()}
    if mode == "details":
        rows, paging = _bounded_rows(moves.select_related("product__group", "order"), args)
        output = [{**_product_output(move.product), "recorded_at": _time(move.created_at), "kind": move.kind,
                   "quantity_delta": move.quantity_delta, "balance_after": move.balance_after,
                   "order_number": move.order.number if move.order else None} for move in rows]
    else:
        summaries = moves.values("product__sku", "product__group__name", asin=catalog_asin("product__")).annotate(
            **_movement_totals(),
        )
        ordering = ("product__group__name", "product__sku")
        if sort != "product":
            ordering = (f"-{sort}", *ordering)
        summaries = summaries.order_by(*ordering)
        rows, paging = _bounded_rows(summaries, args)
        output = [{"product": row["product__group__name"], "sku": row["product__sku"], "asin": row["asin"],
                   **{key: int(row[key]) for key in totals}} for row in rows]
    return {"window": window.data(), "date_basis": "stock_movement_recorded_at", "kind_filter": kind,
            "filter": q, "mode": mode, "sort": sort if mode == "summary" else "newest_first",
            "totals": totals, "rows": output, **paging}, [
        _source("factory:order_stock_report", _("出入库统计"),
                query={"q": q, **_report_date_filters(window), "sort": sort if sort != "product" else ""}),
    ]


def _order_id(number):
    digits = number.upper().removeprefix("SO-")
    if not (digits.isascii() and digits.isdigit() and 1 <= int(digits) <= 9_223_372_036_854_775_807):
        raise ValueError("Provide a valid order number, such as SO-000123.")
    return int(digits)


def _receipt_output(receipt):
    return {"outcome": receipt.outcome, "recorded_at": _time(receipt.created_at, US_PACIFIC), "time_zone": US_PACIFIC.key}


def _order_output(order):
    receipt = getattr(order, "delivery_receipt", None)
    cancellation_zone = US_PACIFIC if receipt and receipt.outcome == OrderDeliveryReceipt.Outcome.CANCELLED else BEIJING
    output = {
        "number": order.number, "status": order.status, "status_label": str(order.status_label),
        "placed_at": _time(order.created_at), "completed_at": _time(order.closed_at),
        "cancelled_at": _time(order.cancelled_at, cancellation_zone),
        "currency": order.currency, "order_total_usd": _money(order.effective_total),
        "units": int(order.ordered_quantity),
    }
    if receipt:
        output["delivery_reconciliation"] = _receipt_output(receipt)
    return output


def _settlement_output(order):
    # Only posted payments change the balance. A proposed rate is not a receipt.
    cancelled = order.status == Order.Status.CANCELLED
    paid = order.status == Order.Status.CLOSED
    summary = {
        "balance_usd": _money(0 if cancelled or paid else order.total),
        "paid_usd": _money(order.total if paid else 0),
    }
    if not cancelled:
        summary.update(tax_usd=_money(order.tax_amount), discount_usd=_money(order.discount_amount))
        # Use the recorded 0–10 factor, never infer it from rounded amounts or item discounts.
        rate = order.settlement_rate
        summary["settlement_rate"] = format(Decimal(rate).normalize(), "f") if rate is not None else None
        if paid and order.settlement_payable is not None:
            summary["payable_usd"] = _money(order.settlement_payable)
            summary["settlement_savings_usd"] = _money(order.settlement_payable - order.total)
        elif order.proposed_rate is not None and order.settlement_paid is not None:
            summary["estimated_payable_usd"] = _money(order.settlement_paid)
            summary["estimated_savings_usd"] = _money(order.total - order.settlement_paid)
    return summary


def _pricing_basis(product):
    return {"pricing_unit": "pound" if product.price_per_pound else "case" if product.sold_by_case else "unit"}


def _order_detail(user, orders, number, detail_route):
    order = orders.filter(pk=_order_id(number)).first()
    if order is None:
        return {"found": False, "order_number": number}, []
    factory = is_factory(user)
    receipt = getattr(order, "delivery_receipt", None)
    delivery_cancelled = receipt is not None and receipt.outcome == OrderDeliveryReceipt.Outcome.CANCELLED
    payload = _order_output(order)
    payload["has_stock_shortage"] = order.has_shortage if factory else None
    payload.update(_settlement_output(order))
    payload["lines"] = [{**({"sku": line.sku, "asin": line.asin} if factory else {}), "product": line.name,
                         "variant": line.variant_label, "quantity": 0 if delivery_cancelled else line.quantity,
                         "ordered_price_usd": _money(line.unit_price), **_pricing_basis(line),
                         "amount_usd": _money(Decimal("0.00") if delivery_cancelled else line.subtotal)}
                        for line in order.lines.all()[:30]]
    payload["lines_truncated"] = order.lines.count() > len(payload["lines"])
    payload["events"] = [
        {"event": event.kind, "label": str(event.get_kind_display()), "time": _time(
            event.created_at, US_PACIFIC if event.kind == OrderEvent.Kind.DELIVERY
            or (delivery_cancelled and event.kind == OrderEvent.Kind.CANCELLED) else BEIJING,
        )}
        for event in order.events.all()
    ]
    if receipt and factory:
        payload["delivery_reconciliation"]["shipment_audit"] = {
            "original_shipped_value_usd": _money(receipt.original_total),
            "original_shipment_lines": [
                {key: row[key] for key in ("sku", "shipped_quantity", "received_quantity", "returned_quantity", "lost_quantity")}
                for row in receipt.lines[:30]
            ],
            "lines_truncated": len(receipt.lines) > 30,
        }
    return {"found": True, "order": payload}, [_source(detail_route, _("订单详情"), args=[order.pk])]


def _order_history(user, args):
    factory = is_factory(user)
    list_route = "factory:orders" if factory else "shop:orders"
    detail_route = "factory:order_detail" if factory else "shop:order_detail"
    label = _("订单与日志") if factory else _("历史订单")
    orders = Order.objects.all() if factory else Order.objects.filter(customer=user)
    delivery_cancelled = Q(status=Order.Status.CANCELLED, delivery_receipt__outcome=OrderDeliveryReceipt.Outcome.CANCELLED)
    orders = visible_order_history(orders.annotate(
        ordered_quantity=Sum("lines__quantity", filter=~delivery_cancelled, default=0),
        effective_total=Case(When(delivery_cancelled, then=F("delivery_receipt__final_total")), default=F("total")),
    ))
    if number := args.get("order_number"):
        return _order_detail(user, orders.select_related("delivery_receipt"), number, detail_route)
    status = args.get("status", "all")
    window = _window(args, "all")
    q = args.get("q", "")
    date_field = {Order.Status.CLOSED: "closed_at", Order.Status.CANCELLED: "cancelled_at"}.get(status, "created_at")
    orders = orders.filter(**window.filters(date_field)).order_by(F(date_field).desc(nulls_last=True), "-pk")
    if status != "all":
        orders = orders.filter(status=status)
    if q:
        orders = orders.filter(Exists(OrderLine.objects.filter(order_id=OuterRef("pk")).filter(sales_line_match(q))))
    rows, paging = _bounded_rows(orders.select_related("delivery_receipt").defer("delivery_receipt__lines"), args)
    filters = {**_report_date_filters(window), "status": status if status != "all" else ""} if factory else None
    totals = orders.aggregate(count=Count("pk"), units=Sum("ordered_quantity", default=0),
                              **_amount_annotations("effective_total"))
    data = {"scope": "factory" if factory else "own", "date_basis": date_field, "window": window.data(),
            "status_filter": status, "product_filter": q if factory else None, "total_orders": totals["count"],
            "total_units": int(totals["units"]), **_amount_fields(totals, prefix="total_amount"),
            "rows": [_order_output(order) for order in rows], **paging}
    sources = [_source(list_route, label, query=filters)]
    if _unique_match(q, rows, paging):
        sources.insert(0, _source(detail_route, _("订单详情"), args=[rows[0].pk]))
    return data, sources


def _finance_row(order):
    return {"order_number": order.number, "currency": order.currency, "order_value": _money(order.total)}


def _finance_totals(orders):
    totals = orders.aggregate(orders=Count("pk"), amount=Sum("total", default=0))
    return {
        "total_orders": totals["orders"],
        "totals_by_currency": [
            {"currency": Currency.USD, "orders": totals["orders"], "amount": _money(totals["amount"])},
        ],
    }


def _payment_deadline(order):
    return order.shipped_at + SETTLEMENT_WINDOW if order.shipped_at else None


def _finance_ledger(user, args):
    window = _window(args, "30d", allow_all=False)
    currency = Currency.USD
    orders = closed_orders(window.start, window.end, currency=currency)
    rows, paging = _bounded_rows(orders, args)
    filters = {**_report_date_filters(window), "currency": currency}
    return {
        "date_basis": "ERP order closing time, not bank transactions",
        "window": window.data(), "linked_report_filters": filters, **_finance_totals(orders),
        "rows": [{**_finance_row(row), "completed_at": _time(row.closed_at)} for row in rows], **paging,
    }, [_source("finance:ledger", _("近期流水"), query=filters, fragment="flow")]


def _finance_receivables(user, args):
    now = timezone.now()
    currency = Currency.USD
    due_only = args.get("status") == "due"
    orders = receivables(now, due_only=due_only, currency=currency)
    rows, paging = _bounded_rows(orders, args)
    filters = {"due": "1" if due_only else "", "currency": currency}
    output = []
    for row in rows:
        deadline = _payment_deadline(row)
        output.append({
            **_finance_row(row), "shipped_at": _time(row.shipped_at), "payment_deadline": _time(deadline),
            "settlement_status": ("due" if deadline <= now else "awaiting") if deadline else "shipment_time_missing",
        })
    label = _("查看到期订单") if due_only else _("待收货款")
    return {
        "as_of": _time(now), "time_zone": BEIJING.key, "payment_term_days": SETTLEMENT_WINDOW.days,
        "linked_report_filters": filters, **_finance_totals(orders), "rows": output, **paging,
    }, [_source("finance:dashboard", label, query=filters, fragment="receivables")]


def _finance_order(user, args):
    number = args["order_number"]
    orders = detail_orders(include_delivery_cancelled=True).select_related("delivery_receipt").defer("delivery_receipt__lines")
    order = orders.filter(pk=_order_id(number)).first()
    if order is None:
        return {"found": False, "order_number": number}, []
    receipt = getattr(order, "delivery_receipt", None)
    delivery_cancelled = receipt is not None and receipt.outcome == OrderDeliveryReceipt.Outcome.CANCELLED
    lines = list(order.lines.all())
    line_rows = []
    for line in lines[:20]:
        category = line.product.group.category
        line_rows.append({
            "product": line.name, "current_category": category.name if category else None,
            "variant": line.variant_label, "sku": line.sku, "asin": line.asin,
            "quantity": 0 if delivery_cancelled else line.quantity, "unit_price": _money(line.unit_price),
            **_pricing_basis(line), "subtotal": _money(Decimal("0.00") if delivery_cancelled else line.subtotal),
        })
    facts = {
        "found": True, **_finance_row(order), **_settlement_output(order),
        "status": order.status, "status_label": str(order.status_label),
        "shipped_at": _time(order.shipped_at), "payment_deadline": None if delivery_cancelled else _time(_payment_deadline(order)),
        "completed_at": _time(order.closed_at), "time_zone": BEIJING.key,
        "rows": line_rows, "line_count": len(lines), "lines_truncated": len(lines) > len(line_rows),
    }
    if receipt:
        if delivery_cancelled:
            facts["order_value"] = _money(receipt.final_total)
        facts["delivery_reconciliation"] = _receipt_output(receipt)
    return facts, [_source("finance:order_detail", _("订单详情"), args=[order.pk])]


def _catalog_lookup(user, args, *, name_search=False):
    request_terms = {} if name_search else product_request(args.get("q", "")) or {}
    q = request_terms.get("q", args.get("q", ""))
    requested_quantity = args.get("quantity", request_terms.get("quantity"))
    requested_unit = args.get("unit", request_terms.get("unit"))
    category = args.get("category", "")
    products = customer_catalog(user).select_related("group__category").order_by("group__name", "sku")
    category_key = ""
    if category == "uncategorized":
        category_key = category
        products = products.filter(Q(group__category__isnull=True) | Q(group__category__is_active=False))
    elif category:
        categories = InventoryCategory.objects.filter(
            Q(name__icontains=category) | Q(english_name__icontains=category),
            is_active=True, is_internal=False,
        )
        matching_extras = Membership.objects.filter(inventorycategory__in=categories)
        products = products.filter(Q(group__category__in=categories) |
                                   Q(group_id__in=matching_extras.values("productgroup_id")))
        matching = list(categories.values_list("pk", flat=True)[:2])
        if len(matching) == 1:
            category_key = matching[0]
    availability = args.get("availability")
    if availability == "in_stock":
        products = products.filter(source_balance__gt=0)
    elif availability == "out_of_stock":
        products = products.filter(source_balance__lte=0)
    if name_search:
        products = search_products(products, q)
    elif q:
        exact = products.filter(Q(sku__iexact=q) | asin_match(q, lookup="iexact"))
        if exact.exists():
            products = exact
        elif len(q) == 1:
            products = products.filter(_product_match(q))
        else:
            products = ranked_catalog_matches(products, q)
    rows, paging = _bounded_rows(products, args)
    output = [{**_product_output(product, show_codes=False), "price_usd": _money(product.customer_price),
               "available": product.available_stock > 0,
               **_pricing_basis(product),
               "category": product.group.category.name if product.group.category and product.group.category.is_active else None}
              for product in rows]
    catalog_query = q if rows else ""
    # A field-qualified or fullwidth identifier must not reappear in a buyer-facing link.
    terms = query_terms(q) if name_search else [normalize_text(q)]
    if q and (any(term.startswith(("sku:", "asin:")) for term in terms) or
              any(term in normalize_text(code) for product in rows
                  for code in (product.sku, product.asin, product.legacy_asin) for term in terms)):
        catalog_query = rows[0].group.name if all(product.group_id == rows[0].group_id for product in rows) else ""
    sources = [_source("shop:catalog", _("商品"), query={"q": catalog_query, "category": category_key})]
    if _unique_match(q, rows, paging):
        found = rows[0]
        sources.insert(0, _source("shop:product_detail", _("商品详情"), args=[found.group_id], query={"variant": found.pk}))
    elif q and rows:
        sources[:0] = [
            _source("shop:product_detail", " · ".join(filter(None, (product.group.name, product.variant_label))),
                    args=[product.group_id], query={"variant": product.pk})
            for product in rows[:4]
        ]
    return {"filtered": bool(q), "category": category, "availability_filter": availability, "rows": output,
            "requested_quantity": requested_quantity, "requested_unit": requested_unit, **paging}, sources


def _product_search(user, args):
    term = args["q"]
    if not term:
        raise ValueError("Provide a product name to search.")
    if detail := args.get("detail"):
        if not is_factory(user):
            raise PermissionDenied
        products = Product.objects.filter(group__deleted_at__isnull=True).select_related("group")
        rows, paging = _bounded_rows(search_products(products, term), args)
        data = [{**_product_output(p), **_factory_price(p)} for p in rows]
        sources = [_source("factory:product_detail", _("商品详情"), args=[p.pk]) for p in rows[:4]]
        return {"scope": "factory", "detail": detail, "rows": data, **paging}, sources
    if is_customer(user):
        result, sources = _catalog_lookup(user, args, name_search=True)
        return {**result, "scope": "customer"}, sources
    if is_factory(user):
        result, sources = _inventory_lookup(user, args, name_search=True)
        return {**result, "scope": "factory"}, sources
    matches = (finance_product_lines(term).values("name", "variant_label")
               .annotate(order_id=Max("order_id")).order_by("name", "variant_label"))
    rows, paging = _bounded_rows(matches, args)
    output = [{"product": row["name"], "variant": row["variant_label"], "number": f"SO-{row['order_id']:06d}"} for row in rows]
    sources = [_source("finance:order_detail", row["product"], args=[raw["order_id"]])
               for row, raw in zip(output[:4], rows[:4], strict=True)]
    return {"scope": "finance", "rows": output, **paging}, sources


def _cart_status(user, args):
    offers = customer_catalog(user).filter(pk=OuterRef("product_id")).values("customer_price")[:1]
    cart = (CartItem.objects.filter(customer=user).select_related("product__group")
             .annotate(offer_price=Subquery(offers), source_available=Coalesce(
                F("product__stock_source__stock") - F("product__stock_source__reserved"),
                F("product__stock") - F("product__reserved"))).order_by("pk"))
    checkable = cart.filter(
        Q(product__max_order_quantity__isnull=True) | Q(product__max_order_quantity__gte=F("quantity")),
        offer_price__isnull=False, source_available__gte=F("quantity"),
    )
    case_price = models.Case(
        models.When(product__price_per_pound=True, then=Round(F("offer_price") * F("product__weight_lb"), 2)),
        default=F("offer_price"), output_field=DecimalField(max_digits=38, decimal_places=2),
    )
    amount = ExpressionWrapper(case_price * F("quantity"),
                               output_field=DecimalField(max_digits=38, decimal_places=2))
    eligible = checkable.aggregate(lines=Count("pk"), **_amount_annotations(amount))
    rows, paging = _bounded_rows(cart, args)
    output = []
    for line in rows:
        product = line.product
        if line.offer_price is None:
            output.append({"product": str(_("不可购买的商品")), "requested_quantity": line.quantity,
                           "status": "unavailable"})
            continue
        eligible_quantity = (line.source_available >= line.quantity
                             and (product.max_order_quantity is None or line.quantity <= product.max_order_quantity))
        output.append({**_product_output(product, show_codes=False), "requested_quantity": line.quantity,
                       **_pricing_basis(product), "price_usd": _money(line.offer_price),
                       "current_subtotal_usd": _money(product.estimated_subtotal(line.offer_price, line.quantity)),
                       "status": "available" if eligible_quantity else "unavailable"})
    return {"total_lines": cart.count(), "eligible_lines": eligible["lines"],
            **_amount_fields(eligible, prefix="eligible_total"), "rows": output, **paging}, [_source("shop:cart", _("购物车"))]


def _purchase_totals(user, args):
    window = _window(args, "all")
    q = args.get("q", "")
    lines = OrderLine.objects.filter(order__customer=user, order__status=Order.Status.CLOSED,
                                     **window.filters("order__closed_at"))
    if q:
        lines = lines.filter(sales_line_match(q))
    ranking = _rank_lines(lines, {"group_by": "product", **args}, show_codes=False)
    dates = window.data()
    source = _source("shop:purchase_summary", _("消费合集"), query={
        "start_date": dates["start_date"], "end_date": dates["end_date"],
    })
    return {"scope": "own", "date_basis": "completed_at", "window": dates, "currency": Currency.USD,
            "totals": _line_totals(lines), **ranking}, [source]


def _string(description, maximum=120):
    return {"type": "string", "maxLength": maximum, "description": description}


def _integer(description, minimum, maximum):
    return {"type": "integer", "minimum": minimum, "maximum": maximum, "description": description}


def _choice(description, values):
    return {"type": "string", "enum": list(values), "description": description}


QUERY = {"q": _string("Search by product name, SKU, or ASIN. Omit for all products.")}
RANGE = {"period": _choice("Beijing date preset, mutually exclusive with days or explicit dates.", REPORT_PERIODS),
         "days": _integer("Recent day count including today in Beijing, from 1 to 365.", 1, 365),
         "start_date": _string("Inclusive Beijing date, YYYY-MM-DD. Requires end_date.", 10),
         "end_date": _string("Inclusive Beijing date, YYYY-MM-DD. Requires start_date.", 10)}
PAGING = {"limit": _integer("Maximum number of rows to return. Default 10.", 1, 20),
          "page": _integer("Page number for longer lists. Default 1.", 1, 100)}
RANK = {"metric": _choice("Rank by units or USD merchandise amount before order discounts and tax.", ("units", "amount")),
        "currency": _choice("USD only. Never convert prices.", Currency.values),
        "group_by": _choice("Use SKU for variants or product for the combined product group.", ("sku", "product"))}
CATEGORY = {"category": _string("Search a category name, or use uncategorized.", 60)}


@dataclass(frozen=True)
class Tool:
    description: str
    properties: dict
    handler: object
    roles: tuple[str, ...]
    required: tuple[str, ...] = ()


TOOLS = {
    "product_search": Tool(
        "Find products by name or variant. Spaces combine terms. Keep the user's wording and any quoted phrases intact. "
        "Returns role-scoped matches. Finance searches visible historical order lines by label or exact SKU.",
        {"q": _string("Product terms, optionally with quoted phrases, variant or a complete code."),
         "detail": _choice("Factory current list price only, or price and nominal weight.", ("price", "price_weight")),
         **PAGING},
        _product_search, ("factory", "customer", "finance"), ("q",),
    ),
    "erp_page": Tool(
        "Attach the relevant ERP page as a clickable link for where-to-go, direct navigation, or workflow instructions. "
        "Use a destination key permitted for the current user. Use receipt_drafts to turn a delivery note into a receiving draft, "
        "or incoming_new to register planned inbound goods, "
        "customer_new to open a customer account, and cart to edit the customer's cart. "
        "Use feedback for a customer's Support conversations or the factory administrator's Customer Inbox. "
        "Use feedback_internal for factory staff's own issue-reporting area, or feedback_new to compose a new message. "
        "Use restock for existing shortage records only if offered, otherwise direct the customer to feedback. "
        "This only provides a link. It neither reads business records nor submits anything. For actual figures or exact "
        "order/product records, call the corresponding data tool instead.",
        {"destination": _choice("ERP page or form to open.", PAGE_KEYS)},
        open_erp_page, ("factory", "customer", "finance"), ("destination",),
    ),
    "finance_ledger": Tool(
        "Summarize ERP closed-order amounts and recent records by closing date in Beijing. Default last 30 days. "
        "Totals use posted USD order values, not bank deposits.",
        {**RANGE, **PAGING, "currency": _choice("USD only. Never convert prices.", Currency.values)},
        _finance_ledger, ("finance",),
    ),
    "finance_receivables": Tool(
        "Read recent or overdue shipped, unclosed customer orders, amounts and payment deadlines. "
        "Use status=due for orders that reached the deadline. Use all for all open receivables. "
        "Each shipment is due 15 days after actual shipment. If shipment time is absent, report that the deadline is unknown.",
        {**PAGING, "currency": _choice("USD only. Never convert prices.", Currency.values),
         "status": _choice("All receivables or only items whose deadline is reached.", ("all", "due"))},
        _finance_receivables, ("finance",),
    ),
    "finance_order": Tool(
        "Read an exact shipped, closed, or delivery-cancelled order from the finance portal. "
        "Returns payment deadline, amount, product and variant, current inventory category, quantity and order prices. "
        "A delivery cancellation has zero accepted units, zero payable, and no payment deadline. "
        "Delivery reconciliation time uses US Pacific.",
        {"order_number": _string("Exact ERP order number, such as SO-000123.", 24)},
        _finance_order, ("finance",), ("order_number",),
    ),
    "incoming_shipments": Tool(
        "Factory inbound goods on the way to our warehouse or already received. Search by recorded name, SKU or ASIN. "
        "An inbound record can have no variant codes until receipt. Returns arrival times in Beijing, US Eastern and US Pacific. "
        "These are warehouse receipts, not deliveries to customers. Use status=in_transit for loads coming in, "
        "due for pending receipts whose planned arrival time has passed or been reached, and received for confirmed arrival.",
        {**QUERY, **PAGING, "status": _choice("Inbound warehouse shipment state or due filter.", ("all", "in_transit", "due", "received"))},
        _incoming_shipments, ("factory",),
    ),
    "product_sales_curve": Tool(
        "Read daily completed sales units for one exact SKU, or all SKUs of the product identified by its ASIN or name. "
        "Use for sales curves, day-by-day variation or restocking. Includes days with no sales and the prior equal period.",
        {"q": _string("Product name, product ASIN, or exact SKU for one variant."),
         "days": _integer("Recent day count including today in Beijing. Default 30 days.", 1, 365)},
        _product_sales_curve, ("factory",),
    ),
    "sales_ranking": Tool(
        "Rank completed historical order lines for the factory by SKU or product and by units or USD merchandise amount before order discounts and tax. "
        "A product ASIN includes all its SKUs. Use group_by=product for a whole-product ranking. "
        "Use this for best sellers and historical sales trends, with completed date in Beijing. Default last 7 days.",
        {**QUERY, **RANGE, **PAGING, **RANK, "metric": _choice(
            "Rank by units, USD merchandise amount before order discounts and tax, unit increase, or unit decrease versus the preceding equal period.",
            ("units", "amount", "increase", "decrease"),
        )}, _sales_ranking, ("factory",),
    ),
    "inventory_lookup": Tool(
        "Find live factory stock and variants. Shows physical, reserved, and orderable units plus listing and category. "
        "A product ASIN returns all its SKUs. A SKU identifies one variant. "
        "Use sort=available_asc for lowest stock and max_available for a defined low-stock threshold. "
        "Dispatched units are outstanding order units, not warehouse ledger issues.",
        {**QUERY, **CATEGORY, **PAGING, "listing": _choice("Filter listing state.", ("on", "off")),
         "sort": _choice("Sort all matching SKUs by product or by orderable stock before pagination.",
                         ("product", "available_asc", "available_desc")),
         "max_available": _integer("Only return stock with at most this many units available to order.", 0, MAX_QUANTITY)},
        _inventory_lookup, ("factory",),
    ),
    "stock_movements": Tool(
        "Actual factory stock ledger. Receipt includes opening stock, outbound includes order shipment and manual issue, "
        "and stocktakes are separate. Use summary and a sort metric to rank all matching SKUs before pagination. "
        "Use details for ledger entries. Default today in Beijing.",
        {**QUERY, **RANGE, **PAGING, "mode": _choice("Group by SKU or look at actual ledger records.", ("summary", "details")),
         "sort": _choice("For summaries, sort by product (default) or largest receipt/outbound/issue/shipment.",
                         ("product", "receipt", "outbound", "issue", "shipment")),
         "kind": _choice("Optional movement type filter.", StockMovement.Kind.values)}, _stock_movements, ("factory",),
    ),
    "order_history": Tool(
        "Find ERP orders or check an exact order number and its timeline and frozen prices. Only factory results include internal codes. "
        "Factory sees factory orders, customers see their own. State transit means shipped to a customer. "
        "Warehouse inbound loads are in incoming_shipments, not customer orders. Closed dates use completion time, "
        "cancelled dates use the recorded cancellation time, and pending dates use order time. Date filters use Beijing. "
        "Delivery reconciliation times use US Pacific. A delivery cancellation has zero accepted units and zero payable. "
        "Values under shipment_audit describe the original shipment only.",
        {**QUERY, **RANGE, **PAGING, "status": _choice("Order status filter; all is the default.", ("all", *Order.Status.values)),
         "order_number": _string("Exact ERP order number, such as SO-000123. Omit for a list.", 24)},
        _order_history, ("factory", "customer"),
    ),
    "catalog_lookup": Tool(
        "Find listed products with verified availability and prices. Put the product words in q, e.g. 可乐 from "
        "我想买100箱可乐. Keep the search terms on retries and omit q only for an explicit unfiltered catalog request. "
        "Check quantity and unit separately. Customer catalog uses product names and variants without internal codes or inventory totals.",
        {**QUERY, **CATEGORY, **PAGING,
         "quantity": _integer("Quantity the customer asks about, when specified.", 1, MAX_QUANTITY),
         "unit": _choice("Unit for the requested quantity.", sorted(set(UNIT_CODES.values()))),
         "availability": _choice("Filter by whether the listed product can currently be ordered.", ("in_stock", "out_of_stock"))},
        _catalog_lookup, ("customer",),
    ),
    "cart_status": Tool(
        "Read the current customer's own cart, selected quantities and whether each line is still available. No cart changes.",
        PAGING, _cart_status, ("customer",),
    ),
    "purchase_totals": Tool(
        "Summarize the current customer's completed past purchases at historical prices. Group by product or variant. Default all time.",
        {**QUERY, **RANGE, **PAGING, **RANK}, _purchase_totals, ("customer",),
    ),
}


def _role(user):
    if is_factory(user):
        return "factory"
    if is_customer(user):
        return "customer"
    if is_finance(user):
        return "finance"
    return None


def tool_specs(user):
    role = _role(user)
    specs = []
    for name, tool in TOOLS.items():
        if role not in tool.roles:
            continue
        properties = tool.properties
        if name == "product_search" and role != "factory":
            properties = {k: v for k, v in properties.items() if k != "detail"}
        if name == "erp_page":
            properties = {"destination": _choice("ERP page or form to open.", allowed_pages(user))}
        parameters = {"type": "object", "additionalProperties": False, "properties": properties}
        if tool.required:
            parameters["required"] = list(tool.required)
        specs.append({"type": "function", "function": {"name": name, "description": tool.description,
                                                        "parameters": parameters}})
    return specs


def run_tool(user, name, arguments):
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        raise ValueError("Unknown ERP tool.")
    if _role(user) not in tool.roles:
        raise PermissionDenied
    if not isinstance(arguments, dict) or arguments.keys() - tool.properties.keys():
        raise ValueError("Unknown ERP tool argument.")
    if set(tool.required) - arguments.keys():
        raise ValueError("Missing required ERP tool argument.")
    values = {}
    for key, value in arguments.items():
        spec = tool.properties[key]
        if spec["type"] == "integer":
            if type(value) is not int or not spec["minimum"] <= value <= spec["maximum"]:
                raise ValueError(f"Invalid number for {key}.")
        elif not isinstance(value, str):
            raise ValueError(f"Invalid text for {key}.")
        else:
            value = value.strip()
            if "enum" in spec and value not in spec["enum"]:
                raise ValueError(f"Invalid option for {key}.")
            if len(value) > spec.get("maxLength", 120) or "\x00" in value:
                raise ValueError(f"Invalid text for {key}.")
        values[key] = value
    return tool.handler(user, values)
