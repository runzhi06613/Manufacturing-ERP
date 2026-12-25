"""Small, read-only change hints shared by all WSGI processes.

The notification endpoint never returns business data from another page. A
changed hint only tells the browser to re-read its authorised, filtered view.
"""
from hashlib import blake2s

from django.contrib.auth import get_user_model
from django.db import connection

from .models import (
    CartItem, CartReceipt, CustomerCategoryRestriction, CustomerDiscount, IncomingStock,
    InventoryCategory, Order, OrderEvent, Product, ProductCustomerOffer, ProductDisplayRule,
    ProductGroup, ReceiptDraft, StockMovement,
)

CART_SCREENS = frozenset({"customer_carts", "customer_cart"})
SCREENS = CART_SCREENS | frozenset({
    "dashboard", "orders", "warehouse_workbench", "incoming_list", "incoming_detail",
    "products", "product_group_detail", "product_detail", "product_stock", "receipt_drafts",
    "inventory_shortages", "inventory_report", "order_stock_report", "order_detail",
})


def live_version():
    # Index probes, not scans of historical ledgers. Include a short tail to
    # catch concurrent commits with IDs allocated in the opposite order.
    # PostgreSQL counters also cover older updates (ETA, draft confirmation,
    # and long transactions). They can lag or reset, so never rely on them
    # for the normal order, shipment or receipt path. No writes on polling.
    parts = []
    stats = []
    for i, (model, extra) in enumerate((
        (OrderEvent, "id"), (StockMovement, "id"), (Order, "warehouse_revision"),
        (IncomingStock, "expected_at"), (ReceiptDraft, "confirmed_at"),
    )):
        table = connection.ops.quote_name(model._meta.db_table)
        parts.append(f"SELECT {i} AS kind, id, CAST({extra} AS TEXT) AS value "
                     f"FROM (SELECT id{', ' + extra if extra != 'id' else ''} "
                     f"FROM {table} ORDER BY id DESC LIMIT 32) AS recent")
        if connection.vendor == "postgresql":
            stats.append(f"SELECT {i+10}, pg_stat_get_tuples_inserted('{table}'::regclass), "
                         f"CAST(pg_stat_get_tuples_updated('{table}'::regclass) AS TEXT)")
    with connection.cursor() as cursor:
        cursor.execute(" UNION ALL ".join(parts + stats) + " ORDER BY 1, 2")
        return blake2s(repr(cursor.fetchall()).encode(), digest_size=12).hexdigest()


def cart_version():
    # Do not fetch/reprice every shopping basket on a timer. The recent lines
    # catch direct edits and the receipt tail catches deltas to older lines.
    # PostgreSQL counters pick up older deletes, access/price and stock changes.
    # Other warehouse screens never subscribe to this high-churn channel.
    quote = connection.ops.quote_name
    lines, receipts = (quote(model._meta.db_table) for model in (CartItem, CartReceipt))
    limit = "LIMIT 32" if connection.vendor == "postgresql" else ""
    parts = [
        f"SELECT 0 AS kind, id, quantity, CAST(started_at AS TEXT) FROM "
        f"(SELECT id, quantity, started_at FROM {lines} ORDER BY id DESC {limit}) AS recent",
        f"SELECT 1, id, 0, '' FROM (SELECT id FROM {receipts} ORDER BY id DESC LIMIT 32) AS changes",
    ]
    if connection.vendor == "postgresql":
        models = (CartItem, Product, ProductGroup, InventoryCategory, ProductGroup.extra_categories.through,
                  ProductDisplayRule, ProductCustomerOffer, CustomerDiscount, CustomerCategoryRestriction,
                  get_user_model(), get_user_model().groups.through)
        tables = ", ".join(f"'{quote(model._meta.db_table)}'::regclass" for model in models)
        parts.append("SELECT 2, rel::oid::bigint, pg_stat_get_tuples_updated(rel), "
                     "pg_stat_get_tuples_inserted(rel)::text || '/' || pg_stat_get_tuples_deleted(rel)::text "
                     f"FROM unnest(ARRAY[{tables}]) AS t(rel)")
    with connection.cursor() as cursor:
        cursor.execute(" UNION ALL ".join(parts) + " ORDER BY 1, 2")
        return blake2s(repr(cursor.fetchall()).encode(), digest_size=12).hexdigest()


def watch_page(request):
    match = getattr(request, "resolver_match", None)
    if (request.method == "GET" and match and match.namespace == "factory"
            and match.url_name in SCREENS and request.headers.get("X-ERP-Fragment") != "orders"
            and not any(k in request.GET for k in ("export", "print", "format")) and request.GET.get("archive") != "1"):
        # Snapshot BEFORE the view reads its rows, so a commit between the
        # initial render and the first browser check cannot go unnoticed.
        request.factory_version = cart_version() if match.url_name in CART_SCREENS else live_version()

