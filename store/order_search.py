"""Order search uses each order line's historical snapshot, never the live catalog."""
from itertools import batched
import re

from django.db import connections
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.expressions import RawSQL

from .models import OrderLine
from .search_engine import matching_indices, normalize_text, query_terms

_BATCH_SIZE = 3000
_ARRAY_THRESHOLD = 12000


def _matching_orders(orders, ids):
    # Keep the original scope and aggregates. A new line join could multiply totals.
    if len(ids) > _ARRAY_THRESHOLD and connections[orders.db].vendor == "postgresql":
        # A single array parameter also works above PostgreSQL's bind parameter limit.
        return orders.filter(pk__in=RawSQL("SELECT unnest(%s::bigint[])", [sorted(ids)]))
    return orders.filter(pk__in=ids)


def _matches(row, fields, terms, query):
    for key, value in fields:
        text = normalize_text(row[key])
        if key in {"sku", "asin"}:
            if value != text:
                return False
        elif value not in text:
            return False
    if "sku" not in row:
        return True
    # SKU / ASIN scans must match a complete identifier, including SKUs with spaces.
    codes = {normalize_text(row["sku"]), normalize_text(row["asin"])}
    label = normalize_text("\n".join(filter(None, (row["name"], row["spec"], row["account"]))))
    return query in codes or all(term in label or term in codes for term in terms)


def search_orders(orders, query, *, factory):
    """Search within a pre-authorized queryset. All terms must hit the same line."""
    tokens = query_terms(query)
    if not tokens:
        return orders.none()
    if len(tokens) == 1 and re.fullmatch(r"[0-9]{1,18}", tokens[0]):
        number = tokens[0]
        match = Q(pk=int(number))
        if factory:
            code = OrderLine.objects.filter(order_id=OuterRef("pk")).filter(
                Q(sku__iexact=number) | Q(asin__iexact=number)
            )
            match |= Q(customer__username__icontains=number) | Q(Exists(code))
        return orders.filter(match)

    columns = {"name": F("lines__name"), "spec": F("lines__variant_label")}
    if factory:
        columns.update(account=F("customer__username"), sku=F("lines__sku"), asin=F("lines__asin"))
    terms, fields = [], []
    for token in tokens:
        if number := re.fullmatch(r"so-([0-9]+)", token):
            if len(number[1]) > 18:
                return orders.none()
            orders = orders.filter(pk=int(number[1]))
            continue
        key, sep, value = token.partition(":")
        if sep and value and key in columns:
            fields.append((key, value))
            token = value
        terms.append(token)
    if not terms:
        return orders

    # Only authorized snapshot fields reach the worker. Shopper rows omit account,
    # SKU and ASIN entirely. Never truncate the search at a worker batch boundary.
    rows = orders.order_by("pk", "lines__pk").values("pk", **columns)
    ids = set()
    query = normalize_text(query)
    for chunk in batched(rows.iterator(chunk_size=_BATCH_SIZE), _BATCH_SIZE):
        docs = ["\n".join(row[key] or "" for key in columns) for row in chunk]
        for i in matching_indices(docs, terms):
            row = chunk[i]
            if _matches(row, fields, terms, query):
                ids.add(row["pk"])
    return _matching_orders(orders, ids)
