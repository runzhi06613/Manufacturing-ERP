from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django import forms

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Prefetch, Q, Sum
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP, admin_required, factory_required, is_admin
from .account_passwords import create_portal_account, reset_portal_password
from .audit import record, snapshot
from .order_window import account_context
from .catalog_codes import asin_match
from .catalog_pricing import save_repricing
from .customer_catalog import in_section
from .catalog_discounts import customer_discount_context, product_discount_context
from .customer_price_review import product_price_preview
from .dashboard_revenue import revenue_charts
from .delivery_reconciliation import can_reconcile_delivery
from .edit_navigation import redirect_after_edit
from .product_series import describe_families
from .catalog_index import matching_ids, product_hits
from .factory_forms import (
    MAX_VARIANTS, OPTION_INDEXES, CancelShipmentForm, CustomerBillingForm, NewCustomerForm, OrderActionForm, ProductForm,
    ProductGroupForm, ResetCustomerPasswordForm, SalesFilterForm, StockForm, VariantFormSet, bind_legacy_asin,
)
from .inventory_alerts import LOW_STOCK_LIMIT, STOCK_ALERT_FILTERS
from .models import (
    MAX_QUANTITY, CustomerBillingProfile, IncomingStock, InventoryCategory, Order, OrderEvent, OrderLine, Product, ProductGroup,
    StockAlertMode, StockMovement,
)
from .order_edits import can_edit_order, can_edit_pending
from .order_exports import export_orders
from .order_reporting import is_archived_order, order_history_cutoff, visible_order_history, with_cancelled_at
from .order_weighing import weighable_order_lines
from .receipt_catalog import pending_receipt_links
from .report_dates import BEIJING, REPORT_PERIODS, ReportDateRangeForm, report_window
from .restock import factory_followups
from . import sales_picker
from .sales_export import sales_summary_download
from .sales_planning import MAX_COMPARE_SKUS, sku_forecasts
from .sales_trend import (
    compare_sku_series, export_daily_sales, sales_line_match, sales_row_series, sales_search_identifier, with_sales_asin,
)
from .services import cancel_order_shipment, change_stock, count_snapshot, ship_order_part, transition_order
from .settlements import order_settlement, overdue_count, with_shipped_at
from .stock_adjustment import stock_inventory_return


User = get_user_model()
SALES_PRESETS = (1, 3, 7, 14, 30, 365)
DASHBOARD_REVENUE_PERIODS = {period: REPORT_PERIODS[period][0] for period in ("7d", "30d")}
ORDER_ACTIONS = {
    "transit": ((Order.Status.PENDING, Order.Status.DISPATCHED), _("发货")),
    "close": ((Order.Status.TRANSIT,), _("确认结单")),
    "cancel": ((Order.Status.PENDING,), _("取消订单")),
}


def _query(request, field="q", limit=160):
    return request.GET.get(field, "").strip()[:limit]


def _page(request, items, size=24):
    return Paginator(items, size).get_page(request.GET.get("page"))


def _orders():
    return (
        Order.objects.select_related("customer")
        .annotate(
            delivery_outcome=F("delivery_receipt__outcome"),
            ordered_units=Sum("lines__quantity", filter=Q(lines__sold_by_case=False), default=0),
            ordered_cases=Sum("lines__quantity", filter=Q(lines__sold_by_case=True), default=0),
        )
        .order_by("-created_at", "-pk")
    )


def _dashboard_revenue(period, *, window=None):
    start, end = window or report_window(period)
    daily_totals = (
        Order.objects.filter(status=Order.Status.CLOSED, closed_at__gte=start, closed_at__lt=end)
        .annotate(revenue_date=TruncDate("closed_at", tzinfo=BEIJING))
        .values("revenue_date")
        .annotate(order_count=Count("pk"), amount=Sum("total", default=0))
        .order_by()
        .values_list("revenue_date", "order_count", "amount")
    )
    totals_by_date = {day: (count, amount) for day, count, amount in daily_totals}
    rows = []
    for offset in range(1, (end.date() - start.date()).days + 1):
        day = end.date() - timedelta(days=offset)
        count, amount = totals_by_date.get(day, (0, Decimal("0.00")))
        rows.append({"date": day, "order_count": count, "amount": amount})
    return rows


def _revenue_view(key, rows, cutoff):
    start, end = rows[-1]["date"], rows[0]["date"]
    query = {"status": Order.Status.CLOSED}
    if key == "custom":
        query.update(start_date=start.isoformat(), end_date=end.isoformat())
    else:
        query["period"] = key
    return {
        "revenue_key": key,
        "revenue_start": start,
        "revenue_end": end,
        "revenue_orders_url": reverse("factory:orders", query=query) if end >= cutoff else "",
        "revenue_archive_url": reverse("factory:orders", query={**query, "archive": "1"}) if start < cutoff else "",
        "revenue_rows": rows,
        "revenue_charts": revenue_charts(rows),
        "revenue_total_amount": sum((row["amount"] for row in rows), Decimal("0.00")),
        "revenue_total_orders": sum(row["order_count"] for row in rows),
    }


def _revenue_views(form, period, cutoff):
    # Newest first. Both presets share a Beijing-day boundary and one SQL snapshot.
    month = _dashboard_revenue("30d")
    views = {"7d": _revenue_view("7d", month[:7], cutoff), "30d": _revenue_view("30d", month, cutoff)}
    window = form.window
    if window:
        start, end = window
        if start.date() >= month[-1]["date"] and end.date() <= month[0]["date"] + timedelta(days=1):
            rows = [row for row in month if start.date() <= row["date"] < end.date()]
        else:
            rows = _dashboard_revenue(period, window=window)
        active = _revenue_view("custom", rows, cutoff)
    else:
        active = views.pop(period)
    return [active, *views.values()]


@factory_required
@require_GET
def dashboard(request):
    revenue_period = request.GET.get("revenue_period", "7d")
    if revenue_period not in DASHBOARD_REVENUE_PERIODS:
        revenue_period = "7d"
    revenue_date_form = ReportDateRangeForm(request.GET)
    archive_cutoff = order_history_cutoff().date()
    views = _revenue_views(revenue_date_form, revenue_period, archive_cutoff)
    now = timezone.now()
    pending = Order.Status.PENDING
    dispatched = Order.Status.DISPATCHED
    queue_orders = Order.objects.filter(status__in=(pending, dispatched)).aggregate(
        pending=Count("pk", filter=Q(status=pending)),
        dispatched=Count("pk", filter=Q(status=dispatched)),
    )
    queue_incoming = IncomingStock.objects.filter(received_at__isnull=True).aggregate(
        total=Count("pk"), due=Count("pk", filter=Q(expected_at__lte=now)),
    )
    restock_followup_count = factory_followups().count() if is_admin(request.user) else None
    product_count = ProductGroup.objects.filter(deleted_at__isnull=True).count()
    metrics = (
        {
            "label": _("已上架商品"), "value": ProductGroup.objects.filter(variants__is_listed=True).distinct().count(),
            "url": "factory:products",
            "help": _("有至少一个规格已上架的商品，每款只计一次。点卡片打开商品与库存。"),
        },
        {
            "label": _("待出库订单"), "value": queue_orders["pending"], "url": "factory:orders", "status": pending,
            "help": _("客户已下单、等待仓库处理的订单。点卡片查看待出库清单。"),
        },
        {
            "label": _("已完成订单"), "value": Order.objects.filter(
                status=Order.Status.CLOSED, closed_at__gte=order_history_cutoff(),
            ).count(),
            "url": "factory:orders", "status": Order.Status.CLOSED,
            "help": _("最近一年内已确认结单的订单。点卡片查看清单，可按完成日期筛选。"),
        },
        {
            "label": _("已发货订单"), "value": Order.objects.filter(status=Order.Status.TRANSIT).count(),
            "url": "factory:orders", "status": Order.Status.TRANSIT,
            "help": _("已标记发货并等待结单的客户订单。点卡片查看发货清单。"),
        },
    )
    return render(request, "factory/dashboard.html", {
        "metrics": metrics,
        "overdue_settlements": overdue_count(now),
        "queue_orders": queue_orders,
        "incoming_due_count": queue_incoming["due"],
        "restock_followup_count": restock_followup_count,
        "revenue_period": revenue_period,
        "revenue_periods": DASHBOARD_REVENUE_PERIODS.items(),
        "revenue_date_form": revenue_date_form,
        "revenue_is_custom": views[0]["revenue_key"] == "custom",
        "revenue_archive_cutoff": archive_cutoff,
        "revenue_views": views,
        **views[0],
        "incoming_count": queue_incoming["total"],
        "incoming_status": IncomingStock.Status.IN_TRANSIT,
        "recent_orders": visible_order_history(_orders())[:5],
        "recent_movements": StockMovement.objects.select_related("product", "actor", "order")[:5],
        "product_count": product_count,
    })


@factory_required
@require_GET
def products(request):
    q = _query(request)
    listing = _query(request, "listing", 8)
    category_filter = _query(request, "category", 24)
    categories = list(InventoryCategory.objects.all())
    variants = Product.objects.select_related("stock_source").order_by("pk")
    if listing in {"on", "off"}:
        variants = variants.filter(is_listed=listing == "on")

    related_variants = variants.filter(group_id=OuterRef("pk"))
    groups = ProductGroup.objects.select_related("category", "display_rule").filter(
        Exists(related_variants), deleted_at__isnull=listing != "deleted",
    )
    if listing != "deleted":
        all_variants = Product.objects.filter(group_id=OuterRef("pk"))
        groups = groups.annotate(
            has_listed_variants=Exists(all_variants.filter(is_listed=True)),
            has_unlisted_variants=Exists(all_variants.filter(is_listed=False)),
        )
    if category_filter == "uncategorized":
        groups = groups.filter(category__isnull=True)
    elif category_filter:
        selected = next((category for category in categories if str(category.pk) == category_filter), None)
        if selected is None:
            category_filter = ""
        else:
            groups = groups.filter(in_section(selected.pk, group=True))

    hits = None
    priority = []
    if q:
        hits = product_hits(variants.filter(group_id__in=groups.order_by().values("pk")), q)
        groups = hits.groups(groups, variants)
        if hits.exact:
            groups = groups.alias(search_exact=Exists(related_variants.filter(pk__in=matching_ids(variants, hits.exact))))
            priority.append("-search_exact")
    page = _page(request, groups.order_by(*priority, "name", "pk").prefetch_related(
        Prefetch("variants", queryset=variants, to_attr="inventory_variants"), "extra_categories",
    ))
    if listing != "deleted":
        describe_families(page)
    for group in page:
        options = group.inventory_variants
        group.inventory_representative = min(
            options, key=lambda item: (item.pk not in hits.exact, item.pk not in hits.ids), default=None,
        ) if hits else next(iter(options), None)
    return render(request, "factory/products.html", {
        "page": page, "q": q, "listing": listing, "expanded_group": _query(request, "open", 20),
        "stock_return_to": stock_inventory_return(request.get_full_path()),
        "categories": categories, "category_filter": category_filter,
        "pending_receipt_page": Paginator(pending_receipt_links(request), 20).get_page(request.GET.get("pending_page")),
    })


@factory_required
@require_GET
def inventory_shortages(request):
    q = _query(request)
    category_filter = _query(request, "category", 24)
    categories = list(InventoryCategory.objects.all())
    variants = Product.objects.filter(group__deleted_at__isnull=True, stock_source_id__isnull=True).annotate(balance=F("stock") - F("reserved"))
    if q:
        variants = variants.filter(Q(group__name__icontains=q) | Q(sku__icontains=q) | asin_match(q))
    if category_filter == "uncategorized":
        variants = variants.filter(group__category__isnull=True)
    elif category_filter:
        selected = next((category for category in categories if str(category.pk) == category_filter), None)
        if selected is None:
            category_filter = ""
        else:
            variants = variants.filter(in_section(selected.pk))

    labels = {"out": _("缺货"), "low": _("临近缺货"), "ignored": _("已取消标记")}
    tab = _query(request, "status", 8)
    if tab not in STOCK_ALERT_FILTERS:
        tab = "out"
    counts = variants.aggregate(**{key: Count("pk", filter=condition) for key, condition in STOCK_ALERT_FILTERS.items()})
    rows = variants.filter(STOCK_ALERT_FILTERS[tab]).select_related("group__category").order_by("balance", "group__name", "sku", "pk")
    return render(request, "factory/inventory_shortages.html", {
        "page": _page(request, rows), "q": q, "tab": tab, "category_filter": category_filter,
        "categories": categories, "tabs": [(key, labels[key], counts[key]) for key in STOCK_ALERT_FILTERS],
        "stock_alert_modes": StockAlertMode.choices, "low_stock_limit": LOW_STOCK_LIMIT,
    })


def _legacy_variant_request(data, files):
    data, files = data.copy(), files.copy()
    data["variants-TOTAL_FORMS"] = "1"
    data["variants-INITIAL_FORMS"] = "0"
    for field in ("sku", "price", "currency", "cost_price", "weight_lb", "initial_stock", "max_order_quantity", "is_listed"):
        if field in data:
            data[f"variants-0-{field}"] = data[field]
    if "image" in files:
        files["variants-0-image"] = files.pop("image")[0]
    return data, files


def _assign_image(instance, data, uploads):
    field = instance.image
    previous = field.name
    image = data.get("image")
    if isinstance(image, ContentFile):
        field.save(image.name, image, save=False)
        uploads.append((field.storage, field.name))
    elif data.get("remove_image"):
        instance.image = ""
    if previous and previous != instance.image.name:
        transaction.on_commit(lambda: field.storage.delete(previous), robust=True)


GROUP_AUDIT_FIELDS = ("name", "english_name", "asin", "category_id", "option_names", "image")
PRODUCT_ORDER_FIELDS = (
    "units_per_case", "weight_lb", "max_order_quantity", "pick_zone", "sold_by_case",
    "price_per_pound", "customers_only",
)
PRODUCT_AUDIT_FIELDS = (
    "name", "sku", "option_values", "price", "cost_price", "currency", "taxable", "is_listed", "image", *PRODUCT_ORDER_FIELDS,
)


def _save_group(user, group, group_data, variant_forms, locked_sections=None):
    uploads = []
    try:
        with transaction.atomic():
            group_before = snapshot(group, GROUP_AUDIT_FIELDS) if group else {}
            group = group or ProductGroup()
            previous = set(group.extra_categories.values_list("pk", flat=True)) if group.pk else set()
            if group.pk:
                group_before["extra_categories"] = sorted(previous)
            category = group_data["category"]
            extras = {section.pk for section in group_data["extra_categories"] if section != category}
            if extras and category is None:
                raise ValidationError({"category": _("添加附加分类前，请先选择库存分类。")})
            old_ids = previous | ({group.category_id} if group.category_id else set())
            new_ids = extras | ({category.pk} if category else set())
            sections = locked_sections
            if sections is None:
                sections = InventoryCategory.objects.select_for_update().order_by("pk").in_bulk(old_ids | new_ids)
            if any(pk not in sections or not sections[pk].is_active for pk in new_ids - old_ids):
                raise ValidationError({"category": _("该分类已停用，请选择其他分类。")})
            if category and sections[category.pk].is_meat != category.is_meat:
                raise ValidationError({"category": _("分类设置已更新，请刷新页面后重试。")})
            if not is_admin(user) and any(sections[pk].is_internal for pk in old_ids - new_ids):
                raise ValidationError({"category": _("仅管理员可移除后台专属分类。")})
            group.category = category
            group.english_name = group_data["english_name"]
            group.name = group_data["name"]
            group.asin = group_data["asin"]
            group.option_names = [name for name in group_data["option_names"] if name]
            _assign_image(group, group_data, uploads)
            group.save()
            if extras != previous:
                group.extra_categories.set(extras)
            record(user, "update" if group_before else "create", group, group_before,
                   {**snapshot(group, GROUP_AUDIT_FIELDS), "extra_categories": sorted(extras)})

            variants = []
            for form in variant_forms:
                data = form.cleaned_data
                if not data:
                    continue
                variant_before = snapshot(form.product, PRODUCT_AUDIT_FIELDS) if form.product else {}
                variant = form.product or Product(group=group)
                variant.name = group.name
                variant.sku = data["sku"]
                variant.option_values = data["option_values"]
                variant.price = data["price"]
                variant.currency = data["currency"]
                variant.cost_price = data["cost_price"]
                variant.max_order_quantity = data["max_order_quantity"]
                if form.add_prefix("units_per_case") in form.data:
                    variant.units_per_case = data["units_per_case"]
                variant.weight_lb = data["weight_lb"]
                variant.sold_by_case = data["sold_by_case"]
                variant.price_per_pound = data["price_per_pound"]
                variant.is_listed = data["is_listed"]
                _assign_image(variant, data, uploads)
                if variant.pk:
                    variant.save(update_fields=[
                        "name", "sku", "option_values", "price", "currency", "cost_price",
                        "units_per_case", "weight_lb", "max_order_quantity", "sold_by_case", "price_per_pound", "is_listed", "image",
                    ])
                else:
                    variant.save()
                    if initial_stock := data.get("initial_stock"):
                        change_stock(
                            user, variant.pk, StockMovement.Kind.RECEIPT, initial_stock,
                            str(_("建立商品期初库存")),
                        )
                save_repricing(form, user)
                record(user, "update" if variant_before else "create", variant,
                       variant_before, snapshot(variant, PRODUCT_AUDIT_FIELDS))
                variants.append(variant)
    except Exception:
        for storage, name in uploads:
            storage.delete(name)
        raise
    return group, variants


def _group_editor(request, group=None, products=()):
    submitted = request.method == "POST"
    data, files = (request.POST, request.FILES) if submitted else (None, None)
    listing_mode = request.POST.get("listing_mode") if submitted else None
    legacy = bool(submitted and group is None and "variants-TOTAL_FORMS" not in data and "sku" in data)
    if legacy:
        data, files = _legacy_variant_request(data, files)

    group_form = ProductGroupForm(bind_legacy_asin(data, group), files, group=group)
    group_is_valid = group_form.is_valid()
    category = group_form.cleaned_data.get("category") if submitted else group.category if group else None
    is_meat_category = bool(category and category.is_meat)
    # Match single-SKU edits and category unlocks: lock sections before their variants.
    locked_sections = None
    if submitted and group and group_is_valid:
        ids = set(group_form.initial["extra_categories"])
        ids.update(s.pk for s in group_form.cleaned_data["extra_categories"])
        if category:
            ids.add(category.pk)
        if group.category_id:
            ids.add(group.category_id)
        locked_sections = InventoryCategory.objects.select_for_update().order_by("pk").in_bulk(ids)
    products = list(products)
    if submitted:
        option_names = [data.get(f"option_name_{index}", "").strip() for index in OPTION_INDEXES]
    else:
        option_names = group.option_names if group else []
    formset = VariantFormSet(
        data, files, prefix="variants", products=products, option_names=option_names,
        form_kwargs={"is_meat": is_meat_category},
    )

    if submitted:
        variants_are_valid = formset.is_valid()
        if listing_mode == "multiple" and not any(option_names):
            group_form.add_error(None, _("请至少填写一个规格主题。"))
            group_is_valid = False
        if group_is_valid and variants_are_valid:
            try:
                saved_group, variants = _save_group(request.user, group, group_form.cleaned_data, formset.forms, locked_sections)
            except ValidationError as error:
                group_form.add_error(None, error)
            except IntegrityError:
                group_form.add_error(None, _("SKU、ASIN 或规格组合已被使用。请检查变体后重试。"))
            else:
                messages.success(request, _("商品与变体已保存。"))
                if legacy:
                    return redirect_after_edit(request, "factory:product_detail", pk=variants[0].pk)
                return redirect_after_edit(request, "factory:product_group_edit", pk=saved_group.pk)

    return render(request, "factory/product_group_form.html", {
        "form": group_form, "formset": formset, "group": group, "max_variants": MAX_VARIANTS,
        "is_meat_category": is_meat_category,
        "meat_category_ids": list(group_form.fields["category"].queryset.filter(is_meat=True).values_list("pk", flat=True)),
        "has_multiple_variants": listing_mode == "multiple" or any(option_names) or len(formset.forms) > 1,
        "variant_mode_locked": bool(group and group.option_names and any(product.has_orders for product in products)),
        "legacy_asins": sorted({product.legacy_asin for product in products if product.legacy_asin})
                        if group and not group.asin else [],
        "page_title": _("管理商品变体") if group else _("新增商品"),
    })


@factory_required
@require_http_methods(["GET", "POST"])
def product_new(request):
    return _group_editor(request)


@factory_required
@require_http_methods(["GET", "POST"])
def product_group_edit(request, pk):
    def editor(group):
        variants = group.variants.annotate(
            has_orders=Exists(OrderLine.objects.filter(product_id=OuterRef("pk"))),
        ).order_by("pk")
        if request.method == "POST":
            variants = variants.select_for_update()
        return _group_editor(request, group, variants)

    groups = ProductGroup.objects.filter(deleted_at__isnull=True)
    if request.method == "POST":
        with transaction.atomic():
            return editor(get_object_or_404(groups.select_for_update(), pk=pk))
    return editor(get_object_or_404(groups, pk=pk))


def _product_editor(request, product):
    submitted = request.method == "POST"
    is_meat_category = product.group.is_meat_category
    previous_image = product.image.name
    before = snapshot(product, PRODUCT_AUDIT_FIELDS)
    form = ProductForm(
        request.POST if submitted else None, request.FILES if submitted else None,
        instance=product, lock_codes=product.order_lines.exists(), is_meat=is_meat_category,
    )
    form.fields["name"].disabled = True
    if submitted and form.is_valid():
        try:
            with transaction.atomic():
                saved = form.save(commit=False)
                fields = ["sku", "price", "currency", "cost_price", "image", "is_listed"]
                fields.extend(name for name in PRODUCT_ORDER_FIELDS
                              if request.POST.get("ordering_preferences") == "1" or name in request.POST
                              or (is_meat_category and name in ("weight_lb", "sold_by_case", "price_per_pound")))
                saved.save(update_fields=fields)
                save_repricing(form, request.user)
                record(request.user, "update", saved, before, snapshot(saved, PRODUCT_AUDIT_FIELDS))
                if previous_image and previous_image != saved.image.name:
                    storage = saved.image.storage
                    transaction.on_commit(lambda: storage.delete(previous_image), robust=True)
        except IntegrityError:
            form.add_error(None, _("该 SKU 已被使用。"))
        else:
            messages.success(request, _("商品已保存。"))
            return redirect_after_edit(request, "factory:product_detail", pk=product.pk)
    return render(request, "factory/product_form.html", {
        "form": form, "product": product, "page_title": _("编辑变体"), "is_meat_category": is_meat_category,
    })


@factory_required
@require_http_methods(["GET", "POST"])
def product_edit(request, pk):
    products = Product.objects.filter(group__deleted_at__isnull=True)
    if request.method == "POST":
        with transaction.atomic():
            group_id = get_object_or_404(products.values_list("group_id", flat=True), pk=pk)
            group = get_object_or_404(ProductGroup.objects.select_for_update(), pk=group_id, deleted_at__isnull=True)
            if group.category_id:
                group.category = InventoryCategory.objects.select_for_update().get(pk=group.category_id)
            product = get_object_or_404(group.variants.select_for_update(), pk=pk)
            product.group = group
            return _product_editor(request, product)
    return _product_editor(request, get_object_or_404(products, pk=pk))


@factory_required
@never_cache
@require_GET
def product_group_detail(request, pk):
    group = get_object_or_404(ProductGroup.objects.select_related("category"), pk=pk)
    variants = list(group.variants.select_related("stock_source").order_by("pk"))
    image_variant = next((variant for variant in variants if variant.image), None) if not group.image else None

    inventory_url = reverse("factory:products")
    return_to = request.GET.get("return_to", "")
    if return_to != inventory_url and not return_to.startswith(f"{inventory_url}?"):
        return_to = f"{inventory_url}?listing=deleted" if group.deleted_at else inventory_url

    return render(request, "factory/product_group_detail.html", {
        "group": group,
        "variants": variants,
        "image_variant": image_variant,
        "return_to": return_to,
        "price_preview": product_price_preview(group=group) if is_admin(request.user) else None,
    })


@factory_required
@never_cache
@require_GET
def product_detail(request, pk):
    product = get_object_or_404(Product.objects.select_related("group__category"), pk=pk)
    return render(request, "factory/product_detail.html", {
        **(product_discount_context(product) if is_admin(request.user) else {}),
        "product": product,
        "page": _page(request, product.stock_movements.select_related("actor", "order")),
        "stock_alert_modes": StockAlertMode.choices,
        "price_preview": product_price_preview(product=product) if is_admin(request.user) else None,
    })


@factory_required
@require_POST
def product_stock_alert(request, pk):
    product = get_object_or_404(Product, pk=pk, group__deleted_at__isnull=True)
    mode = request.POST.get("mode", "")
    if mode in StockAlertMode.values:
        product.stock_alert_mode = mode
        product.save(update_fields=["stock_alert_mode"])
        messages.success(request, _("缺货标记已更新。"))
    else:
        messages.error(request, _("请选择有效的缺货标记。"))
    return redirect_after_edit(request, "factory:product_detail", pk=product.pk)


@factory_required
@require_http_methods(["GET", "POST"])
def product_stock(request, pk):
    product = get_object_or_404(Product, pk=pk, group__deleted_at__isnull=True)
    if product.stock_source_id:
        messages.warning(request, _("请在共享库存的来源 SKU 登记库存。"))
        return redirect("factory:product_detail", pk=product.stock_source_id)
    return_to = request.GET.get("return_to", "")
    shortages = reverse("factory:inventory_shortages")
    inventory_url = stock_inventory_return(return_to, product.group_id)
    from_shortages = return_to == shortages or return_to.startswith(f"{shortages}?")
    back_url = return_to if from_shortages else inventory_url or reverse("factory:product_detail", args=[product.pk])
    if request.method == "POST":
        form = StockForm(request.POST)
    else:
        token = uuid4()
        form = StockForm(initial={"token": token, "count_version": count_snapshot(request.user, product, token)})
    if form.is_valid():
        try:
            movement = change_stock(request.user, product.pk, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, _("库存流水已登记。") if movement else _("盘点与系统库存一致。"))
            return redirect_after_edit(request, back_url)
    return render(request, "factory/product_stock.html", {
        "form": form, "product": product, "back_url": back_url,
        "last_stock_change": product.stock_movements.order_by("-pk").values_list("pk", flat=True).first(),
        "from_shortages": from_shortages, "from_inventory": bool(inventory_url),
    })


@factory_required
@require_GET
@never_cache
def orders(request):
    archived = request.GET.get("archive") == "1"
    q = _query(request)
    status = _query(request, "status", 12)
    statuses = Order.Status.choices
    if archived:
        statuses = [choice for choice in statuses if choice[0] in {Order.Status.CLOSED, Order.Status.CANCELLED}]
    if status == "shortage" and not archived:
        status = Order.Status.PENDING
    elif status not in {value for value, _label in statuses}:
        status = ""
    period = "all" if archived else _query(request, "period", 12)
    if period not in REPORT_PERIODS:
        period = "all"
    order_date_form = ReportDateRangeForm(request.GET)
    custom_order_window = order_date_form.window

    items = visible_order_history(_orders(), archived=archived)
    customer_id = _query(request, "customer", 18)
    if customer_id.isascii() and customer_id.isdecimal():
        items = items.filter(customer_id=int(customer_id))
    if status:
        items = items.filter(status=status)

    show_completion_time = status == Order.Status.CLOSED
    show_cancellation_time = status == Order.Status.CANCELLED
    date_field = "created_at"
    if show_cancellation_time:
        date_field = "cancelled_at"
        items = items.order_by(F(date_field).desc(nulls_last=True), "-pk")
    elif show_completion_time:
        date_field = "closed_at"
        items = items.order_by("-closed_at", "-pk")
    if window := custom_order_window or report_window(period):
        start, end = window
        items = items.filter(**{f"{date_field}__gte": start, f"{date_field}__lt": end})

    if q:
        from .order_search import search_orders
        items = search_orders(items, q, factory=True)

    fragment = request.headers.get("X-ERP-Fragment") == "orders"
    export_format = request.GET.get("export")
    if not fragment and export_format in {"csv", "xlsx", "print"} and not order_date_form.errors:
        return export_orders(
            request, items, format_name=export_format,
            detail=request.GET.get("detail") == "lines", factory=True,
        )

    table_context = {
        "page": _page(request, items), "show_completion_time": show_completion_time,
        "show_cancellation_time": show_cancellation_time, "archived": archived,
    }
    if fragment:
        return render(request, "factory/order_results.html", table_context)

    titles = {
        Order.Status.PENDING: _("待出库订单"),
        Order.Status.TRANSIT: _("已发货订单"),
        Order.Status.CLOSED: _("已完成订单"),
        Order.Status.CANCELLED: _("已取消订单"),
    }
    return render(request, "factory/orders.html", {
        **table_context,
        "q": q, "status": status, "statuses": statuses, "customer_filter": customer_id,
        "period": period, "periods": [(value, label) for value, (label, _window) in REPORT_PERIODS.items()],
        "order_date_form": order_date_form, "order_is_custom": custom_order_window is not None,
        "order_start_date": custom_order_window[0].date().isoformat() if custom_order_window else "",
        "order_end_date": (custom_order_window[1].date() - timedelta(days=1)).isoformat() if custom_order_window else "",
        "page_title": _("归档订单") if archived else titles.get(status, _("订单与日志")),
        "order_section": "archive" if archived else "cancelled" if show_cancellation_time else "orders",
    })


@factory_required
@require_GET
@never_cache
def order_notifications(request):
    checked_at = int(timezone.now().timestamp() * 1000)
    raw_since = request.GET.get("since", "")
    count = 0
    if len(raw_since) <= 13 and raw_since.isascii() and raw_since.isdecimal():
        since = int(raw_since)
        if since < checked_at:
            count = OrderEvent.objects.filter(
                kind=OrderEvent.Kind.SUBMITTED, order__status=Order.Status.PENDING,
                created_at__gt=datetime.fromtimestamp(since / 1000, UTC),
                created_at__lte=datetime.fromtimestamp(checked_at / 1000, UTC),
            ).count()
    data = {"count": count, "checked_at": checked_at}
    watch = request.GET.get("watch")
    if watch in ("1", "carts"):
        from .factory_live import cart_version, live_version
        data["version"] = cart_version() if watch == "carts" else live_version()
        data["viewer"] = str(request.user.pk)
    return JsonResponse(data)


def _render_order(request, order, form, *, split_error=None):
    now = timezone.now()
    receipt = getattr(order, "delivery_receipt", None)
    has_shortage = order.has_shortage
    actions = [
        {"code": code, "label": label}
        for code, (statuses, label) in ORDER_ACTIONS.items()
        if order.status in statuses and (code != "transit" or not has_shortage)
    ]
    allow_split = order.status == Order.Status.PENDING and not hasattr(order, "restock_offer")
    if allow_split:
        lines = list(order.lines.all())
        allow_split = sum(line.quantity for line in lines) > 1
        allocation = order.shipping_allocation({line.product_id: line.product for line in lines})
        split_rows = [(line, min(line.quantity, allocation[line.product_id])) for line in lines]
    else:
        split_rows = []
    if not form.is_bound:
        form.initial["revision"] = order.warehouse_revision
    from .order_settlement import can_adjust
    can_reconcile = can_reconcile_delivery(order)
    can_transfer = can_edit_order(order)
    return render(request, "factory/order_detail.html", {
        "order": order, "form": form, "actions": actions, "has_shortage": has_shortage,
        "can_edit_order": can_transfer or can_edit_pending(order),
        "can_transfer_order": can_transfer,
        "can_edit_shipped": can_reconcile,
        "can_weigh_order": bool(weighable_order_lines(order)),
        "can_reconcile_delivery": can_reconcile,
        "can_adjust_payment": can_adjust(order),
        "delivery_receipt": receipt,
        "can_cancel_shipment": can_reconcile,
        "settlement": order_settlement(order.shipped_at, now) if order.status == Order.Status.TRANSIT else None,
        "split_rows": split_rows if allow_split and any(maximum for _, maximum in split_rows) else [],
        "split_token": uuid4(), "split_error": split_error,
        "shipment_splits": order.shipment_splits.select_related("shipped_order__delivery_receipt").defer(
            "shipped_order__delivery_receipt__lines"),
        "split_source": getattr(order, "shipment_split", None),
        "archived": is_archived_order(order),
    })


def _order_detail_queryset():
    orders = _orders().select_related("delivery_receipt__actor").prefetch_related(
        Prefetch("lines", queryset=OrderLine.objects.select_related("product__group")),
        "events__actor",
    )
    return with_shipped_at(with_cancelled_at(orders))


@factory_required
@require_GET
def order_detail(request, pk):
    order = get_object_or_404(_order_detail_queryset(), pk=pk)
    return _render_order(request, order, OrderActionForm())


@factory_required
@never_cache
@require_http_methods(["GET", "POST"])
def order_cancel_shipment(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if request.method == "GET":
        if hasattr(order, "delivery_receipt"):
            messages.error(request, _("收货结果已确认，请查看订单的收货核对记录。"))
            return redirect("factory:order_detail", pk=pk)
        if order.status != Order.Status.TRANSIT:
            messages.error(request, _("仅已发货且未结单的订单可以取消发货。"))
            return redirect("factory:order_detail", pk=pk)
        shipment = order.events.filter(kind=OrderEvent.Kind.TRANSIT).order_by("-pk").first()
        if shipment is None:
            messages.error(request, _("订单缺少发货记录，请核对后再操作。"))
            return redirect("factory:order_detail", pk=pk)
        form = CancelShipmentForm(initial={"shipment_event": shipment.pk, "revision": order.warehouse_revision})
    else:
        form = CancelShipmentForm(request.POST)
        if form.is_valid():
            try:
                cancel_order_shipment(request.user, pk, form.cleaned_data["shipment_event"], form.cleaned_data["note"],
                                      revision=form.cleaned_data["revision"] or 0)
            except ValidationError as error:
                messages.error(request, error.messages[0])
            else:
                messages.success(request, _("发货已取消。订单已退回待出库，库存已恢复。"))
        else:
            messages.error(request, _("取消发货未提交，请重新打开确认页后检查填写内容。"))
        return redirect("factory:order_detail", pk=pk)
    return render(request, "factory/order_cancel_shipment.html", {"order": order, "form": form})


@factory_required
@require_POST
def order_action(request, pk, action):
    if action not in ORDER_ACTIONS:
        raise Http404
    order = get_object_or_404(_order_detail_queryset(), pk=pk)
    form = OrderActionForm(request.POST)
    if form.is_valid():
        try:
            transition_order(request.user, order.pk, action, note=form.cleaned_data["note"],
                             revision=form.cleaned_data["revision"] or 0, reviewed_paid=request.POST.get("reviewed_paid"))
        except ValidationError as error:
            order = get_object_or_404(_order_detail_queryset(), pk=pk)
            form.add_error(None, error)
        else:
            messages.success(request, _("订单状态已更新。"))
            return redirect("factory:order_detail", pk=order.pk)
    return _render_order(request, order, form)


@factory_required
@require_POST
def order_ship_part(request, pk):
    get_object_or_404(Order, pk=pk)
    number = forms.IntegerField(min_value=0, max_value=MAX_QUANTITY, required=False)
    quantities = {}
    try:
        stale = _("订单状态或内容已经变化，请刷新后再修改。")
        revision = forms.IntegerField(
            min_value=0, max_value=2**31 - 1, error_messages={"required": stale, "invalid": stale},
        ).clean(request.POST.get("revision"))
        for key, value in request.POST.items():
            if key.startswith("ship_qty_"):
                line_id = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(key.removeprefix("ship_qty_"))
                if amount := number.clean(value):
                    quantities[line_id] = amount
        child = ship_order_part(
            request.user, pk, quantities, request.POST.get("token"), request.POST.get("note", ""), revision=revision,
        )
    except ValidationError as error:
        order = get_object_or_404(_order_detail_queryset(), pk=pk)
        return _render_order(request, order, OrderActionForm(), split_error=error.messages[0])
    messages.success(request, _("本批已发货，剩余商品保留在原订单。"))
    return redirect("factory:order_detail", pk=child.pk)


def _customer_accounts():
    return User.objects.filter(groups__name=CUSTOMER_GROUP, is_staff=False, is_superuser=False).exclude(
        groups__name__in=(FINANCE_GROUP, WAREHOUSE_GROUP),
    ).order_by("username")


@admin_required
@require_GET
def customers(request):
    q = _query(request, limit=150)
    results = _customer_accounts().select_related("customerordering")
    if q:
        results = results.filter(Q(username__icontains=q) | Q(first_name__icontains=q))
    return render(request, "factory/customers.html", {"page": _page(request, results), "q": q})


@admin_required
@require_http_methods(["GET", "POST"])
def customer_new(request):
    form = NewCustomerForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        data = form.cleaned_data
        try:
            customer = create_portal_account(
                request.user, CUSTOMER_GROUP, username=data["username"], password=data["password"],
                display_name=data["display_name"], email=data["email"], billing_address=data["billing_address"],
            )
        except IntegrityError:
            form.add_error("username", _("该账号已存在。"))
        else:
            messages.success(request, _("客户账号已开通。"))
            return redirect("factory:customer_detail", pk=customer.pk)
    return render(request, "factory/customer_form.html", {"form": form, "page_title": _("开通客户账号")})


@admin_required
@require_GET
def customer_detail(request, pk):
    customer = get_object_or_404(_customer_accounts(), pk=pk)
    own_orders = Order.objects.filter(customer=customer)
    totals = own_orders.filter(status=Order.Status.CLOSED).order_by().values("currency").annotate(amount=Sum("total"))
    return render(request, "factory/customer_detail.html", {
        **customer_discount_context(customer),
        **account_context(customer),
        "customer": customer, "recent_orders": own_orders.select_related("delivery_receipt").defer(
            "delivery_receipt__lines")[:5], "order_count": own_orders.count(),
        "name_form": CustomerBillingForm(initial={
            "display_name": customer.first_name,
            "billing_address": getattr(getattr(customer, "customerbillingprofile", None), "address", ""),
        }),
        "completed_totals": totals, "customer_orders_url": reverse("factory:orders", query={"customer": customer.pk}),
    })


@admin_required
@require_POST
@transaction.atomic
def customer_name(request, pk):
    customer = get_object_or_404(_customer_accounts().select_for_update(of=("self",)), pk=pk)
    form = CustomerBillingForm(request.POST)
    if form.is_valid():
        existing_address = getattr(getattr(customer, "customerbillingprofile", None), "address", "")
        before = {**snapshot(customer, ("first_name",)), "billing_address": existing_address}
        customer.first_name = form.cleaned_data["display_name"]
        customer.save(update_fields=("first_name",))
        address = form.cleaned_data["billing_address"] if "billing_address" in request.POST else existing_address
        if address != existing_address:
            CustomerBillingProfile.objects.update_or_create(customer=customer, defaults={"address": address})
        record(request.user, "update", customer, before,
               {**snapshot(customer, ("first_name",)), "billing_address": address})
        messages.success(request, _("客户账单资料已保存。"))
    else:
        for errors in form.errors.values():
            messages.error(request, " ".join(errors))
    return redirect("factory:customer_detail", pk=pk)


@admin_required
@require_POST
@transaction.atomic
def customer_status(request, pk):
    customer = get_object_or_404(_customer_accounts().select_for_update(of=("self",)), pk=pk)
    active = request.POST.get("active")
    if active not in ("0", "1"):
        raise Http404
    state = active == "1"
    if customer.is_active != state:
        before = snapshot(customer, ("username", "is_active"))
        customer.is_active = state
        customer.save(update_fields=["is_active"])
        record(request.user, "update", customer, before, snapshot(customer, ("username", "is_active")))
    messages.success(request, _("客户账号已启用。") if state else _("客户账号已停用。"))
    return redirect("factory:customer_detail", pk=customer.pk)


@admin_required
@require_http_methods(["GET", "POST"])
def customer_password(request, pk):
    customer = get_object_or_404(_customer_accounts(), pk=pk)
    form = ResetCustomerPasswordForm(request.POST if request.method == "POST" else None, customer=customer)
    if form.is_valid():
        reset_portal_password(request.user, customer.pk, form.cleaned_data["password"])
        messages.success(request, _("客户密码已重设。"))
        return redirect("factory:customer_detail", pk=customer.pk)
    return render(request, "factory/customer_form.html", {
        "form": form, "customer": customer, "page_title": _("重设客户密码"),
    })


def _sales_rows(q, days, direction, today, *, identifier="", picker=False, export_skus=None):
    starts = [today - timedelta(days=days - 1), today - timedelta(days=2 * days - 1)]
    current_start, prior_start, end = [
        datetime.combine(day, time.min, BEIJING) for day in (*starts, today + timedelta(days=1))
    ]
    if not q:
        product_match = Q()
    elif identifier == "sku":
        product_match = Q(sku__iexact=q)
    elif identifier == "asin":
        product_match = Q(group__asin__iexact=q) if ProductGroup.objects.filter(asin__iexact=q).exists() else Q(legacy_asin__iexact=q)
    else:
        product_match = Q(sku__icontains=q) | asin_match(q) | Q(name__icontains=q) | Q(group__name__icontains=q)
    line_match = sales_line_match(q, identifier) if q else Q()
    if export_skus and len(export_skus) <= 1000:
        product_match &= Q(sku__in=export_skus)
        line_match &= Q(sku__in=export_skus)
    # Read only the columns used here. The picker needs historical codes, not totals or forecasts.
    products = Product.objects.filter(product_match).order_by()
    lines = with_sales_asin(OrderLine.objects.filter(
        line_match, order__status=Order.Status.CLOSED, order__closed_at__gte=prior_start, order__closed_at__lt=end,
    ))
    fields = ("sku", "group__asin", "legacy_asin", "pk", "image", "group_id", "group__image")
    if not picker:
        fields += ("group__name", "group__option_names", "option_values")
    rows = {}
    for sku, asin, legacy, pk, image, group_id, group_image, *spec in products.values_list(*fields).iterator():
        asin = asin or legacy or ""
        row = {"sku": sku, "asin": asin, "variant_image_id": pk if image else None,
               "group_image_id": group_id if group_image else None}
        if not picker:
            name, labels, values = spec
            variant = " · ".join(f"{k}: {v}" for k, v in zip(labels, values))
            row.update(name=name, variant_label=variant, units=0, prior=0, group_id=group_id)
        rows[sku, asin] = row
    if picker:
        for sku, asin in lines.order_by().values_list("sku", "sales_asin").distinct():
            rows.setdefault((sku, asin), {"sku": sku, "asin": asin})
        return rows.values()
    closed_lines = lines.values("sku", "sales_asin").annotate(
        name=Max("name"),
        group_id=Max("product__group_id"),
        variant_label=Max("variant_label"),
        units=Sum("quantity", filter=Q(order__closed_at__gte=current_start), default=0),
        prior=Sum("quantity", filter=Q(order__closed_at__lt=current_start), default=0),
    ).order_by()
    for item in closed_lines:
        item["asin"] = item.pop("sales_asin")
        key = (item["sku"], item["asin"])
        row = rows.setdefault(key, item)
        row.update(units=item["units"], prior=item["prior"])
    for row in rows.values():
        units, prior = row["units"], row["prior"]
        change = units - prior
        row["delta"] = f"{change:+d}" if change else "0"
        row["delta_direction"] = "up" if change > 0 else "down" if change < 0 else ""
        row["average"] = (Decimal(units) / days).quantize(Decimal("0.01"))
    sign = 1 if direction == "asc" else -1
    return sorted(rows.values(), key=lambda row: (sign * row["units"], row["sku"], row["asin"]))


@factory_required
@require_http_methods(["GET", "POST"])
def sales(request):
    params = request.POST if request.method == "POST" else request.GET
    exporting = params.get("export") == "xlsx"
    picking = request.method == "POST" and params.get("picker") == "1" and not exporting
    if request.method == "POST" and not exporting and not picking:
        return HttpResponseNotAllowed(["GET"])
    initial = {"days": 7, "sort": "desc", "q": ""}
    filters = params.dict()
    preset_days = filters.pop("preset_days", "")
    if preset_days:
        filters["days"] = preset_days
        for field in ("start_date", "end_date", "end"):
            filters.pop(field, None)
    today = timezone.localdate(timezone=BEIJING)
    date_form = ReportDateRangeForm(filters, today=today)
    dates_valid = date_form.is_valid()
    date_window = date_form.window
    if date_window:
        range_start, range_end = date_window
        filters["days"] = (range_end.date() - range_start.date()).days
        filters.pop("end", None)
    form = SalesFilterForm({**initial, **filters})
    for field in ("end", "identifier"):
        if not form[field].value():
            form.fields[field].widget.attrs["disabled"] = True
    results = None
    comparing = params.get("compare") == "1"
    try:
        selected_export_skus = sales_picker.selected_skus(params)
    except ValueError:
        return JsonResponse({"error": "invalid_selection"}, status=400)
    export_sku_error = False
    compare_error = False
    if form.is_valid() and dates_valid:
        days, sort, q = (form.cleaned_data[key] for key in ("days", "sort", "q"))
        identifier = form.cleaned_data["identifier"] or sales_search_identifier(
            q, OrderLine.objects.filter(order__status=Order.Status.CLOSED),
        )
        report_end = range_end.date() - timedelta(days=1) if date_window else form.cleaned_data["end"] or today
        results = _sales_rows(q, days, sort, report_end, identifier=identifier, picker=picking,
                              export_skus=selected_export_skus if exporting else None)
        if picking:
            return sales_picker.picker_response(results, params)
        start_date = report_end - timedelta(days=days - 1)
        available_skus = {row["sku"] for row in results if row["sku"]}
        if exporting:
            if selected_export_skus <= available_skus:
                export_rows = (
                    row for row in results if not selected_export_skus or row["sku"] in selected_export_skus
                )
                if params.get("summary") == "1":
                    return sales_summary_download(export_rows, start_date, report_end, sort)
                return export_daily_sales(export_rows, start_date, report_end, query=q, identifier=identifier)
            export_sku_error = True
        page = _page(request, results)
        page_codes = [(row["sku"], row["asin"]) for row in page]
        forecasts = sku_forecasts(set(page_codes))
        for row, code in zip(page, page_codes, strict=True):
            row["forecast"] = forecasts["by_variant"].get(code)
        series = sales_row_series(page_codes, start_date, report_end, query=q, identifier=identifier)
        comparison = []
        if comparing:
            compare_error = not (2 <= len(selected_export_skus) <= MAX_COMPARE_SKUS
                                 and selected_export_skus <= available_skus)
            if not compare_error:
                compare_codes = [(row["sku"], row["asin"]) for row in results if row["sku"] in selected_export_skus]
                comparison = compare_sku_series(compare_codes, selected_export_skus, start_date, report_end,
                                                query=q, identifier=identifier)
        sku_products, sku_asins = sales_picker.sales_choices(results)
        limit = sales_picker.PAGE_SIZE
        sku_options = [sales_picker.option(sku, sku_products, sku_asins)
                       for sku in sorted(sku_products)[:limit]]
        comparison_products = [
            {**sku_products[line["sku"]], "total_units": sum(point["units"] for point in line["points"])}
            for line in comparison
        ]
        context = {
            "page": page, "total_units": sum(row["units"] for row in results),
            "result_count": len({row["group_id"] for row in results}), "sku_count": len(available_skus),
            "days": days, "start_date": formats.date_format(start_date, "Y-m-d"), "end_date": formats.date_format(report_end, "Y-m-d"),
            "q": q, "sort": sort, "sales_series": series, "sku_options": sku_options,
            "picker_pages": (len(available_skus) + limit - 1) // limit,
            "picker_selected": sorted(selected_export_skus & available_skus),
            "forecasts": forecasts, "comparison": comparison, "comparison_products": comparison_products,
            "comparison_start": start_date.isoformat(), "comparison_end": report_end.isoformat(),
        }
    elif picking:
        return JsonResponse({"error": "invalid_filters"}, status=400)
    else:
        context = initial
    return render(request, "factory/sales.html", {
        "form": form, "date_form": date_form, "presets": SALES_PRESETS, "custom_range": bool(date_window),
        "results_available": results is not None, "selected_export_skus": selected_export_skus,
        "export_sku_error": export_sku_error, "compare_error": compare_error,
        "max_compare_skus": MAX_COMPARE_SKUS,
        **context,
    }, status=400 if exporting or compare_error else 200)
