"""Translate already-scoped catalog rows into searchable documents, one per SKU."""
from dataclasses import dataclass, field
from itertools import batched

from django.db import connections
from django.db.models import Exists, OuterRef
from django.db.models.expressions import RawSQL

from .search_engine import matching_indices, normalize_text, query_terms
from .shop_series import sibling_rules


def matching_ids(queryset, ids):
    # A broad query can feed more than one IN predicate into a single statement.
    if len(ids) > 12000 and connections[queryset.db].vendor == "postgresql":
        return RawSQL("SELECT unnest(%s::bigint[])", [sorted(ids)])
    return ids


@dataclass
class ProductHits:
    ids: set = field(default_factory=set)
    exact: set = field(default_factory=set)

    def groups(self, groups, products):
        # Reapply the caller's live listing + visibility predicate after searching.
        if not self.ids:
            return groups.none()
        rows = products.filter(group_id=OuterRef("pk"), pk__in=matching_ids(products, self.ids))
        return groups.filter(Exists(rows))


def _tokens(query):
    terms, fields = [], []
    for term in query_terms(query):
        key, sep, value = term.partition(":")
        if sep and value and key in {"name", "sku", "asin", "spec"}:
            fields.append((key, value))
            term = value
        terms.append(term)
    return terms, fields


def _doc(row):
    pk, name, title, sku, asin, legacy, options, has_siblings, series, model, english = row
    return {
        'name': '\n'.join(filter(None, (name, english, title if title != name else '', series if has_siblings else ''))),
        'spec': '\n'.join(str(v) for v in [*(options or []), model if has_siblings else ''] if v),
        'sku': sku,
        'asin': '\n'.join(filter(None, (asin, legacy))),
    }


def product_hits(products, query, *, exact_codes=False):
    """No prices, customers, hidden products, stock counts or access grants go to Zoekt."""
    hits = ProductHits()
    raw = normalize_text(query)
    exact_skus = set()
    terms, fields = _tokens(query)
    if not terms:
        return hits
    rows = products.order_by("pk").annotate(search_siblings=Exists(
        sibling_rules(OuterRef("group__display_rule__family"), OuterRef("group_id"))
    )).values_list(
        "pk", "group__name", "name", "sku", "group__asin", "legacy_asin",
        "option_values", "search_siblings", "group__display_rule__title", "group__display_rule__value", "group__english_name",
    )
    for chunk in batched(rows.iterator(chunk_size=2000), 4000):
        parts = [_doc(row) for row in chunk]
        docs = ["\n".join(d.values()) for d in parts]
        for i in matching_indices(docs, terms):
            row = parts[i]
            if not all(value in normalize_text(row[key]) for key, value in fields):
                continue
            sku = normalize_text(row["sku"])
            asins = {normalize_text(code) for code in row["asin"].splitlines() if code}
            codes = asins | {sku}
            if exact_codes and raw not in codes:
                # Natural-language AI lookup accepts only complete identifiers.
                label = normalize_text(row["name"] + "\n" + row["spec"])
                if any(t not in label and t not in codes for t in terms):
                    continue
                if any((k == "sku" and v != sku) or (k == "asin" and v not in asins) for k, v in fields):
                    continue
            pk = chunk[i][0]
            hits.ids.add(pk)
            if sku and (sku == raw or sku in terms):
                exact_skus.add(pk)
            elif raw in asins or asins.intersection(terms):
                hits.exact.add(pk)
    # An ASIN shared by all sizes must not override a specific SKU.
    if exact_skus:
        hits.exact = exact_skus
    return hits

