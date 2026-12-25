from django.db.models import Q

from .access import is_admin, is_factory
from .catalog_codes import asin_match
from .models import Product, ReceiptDraft


def visible_receipt_drafts(user):
    drafts = ReceiptDraft.objects.all()
    if is_admin(user):
        return drafts
    return drafts.filter(actor=user)


def match_receipt_products(suggestions):
    skus = {row["sku"] for row in suggestions if row["sku"]}
    asins = {row["asin"] for row in suggestions if row["asin"]}
    names = {row["name"] for row in suggestions if not row["sku"] and not row["asin"] and row["name"]}
    products = list(Product.objects.filter(
        Q(sku__in=skus) | asin_match(asins, lookup="in") | Q(name__in=names),
        group__deleted_at__isnull=True, stock_source_id__isnull=True,
    ).select_related("group"))
    by_sku = {product.sku: product for product in products}
    by_asin = {}
    by_name = {}
    for product in products:
        for asin in {product.asin, product.legacy_asin} & asins:
            by_asin.setdefault(asin, []).append(product)
        by_name.setdefault(product.name, []).append(product)

    for row in suggestions:
        if row["sku"]:
            product = by_sku.get(row["sku"])
            yield product if product and (not row["asin"] or row["asin"] in (product.asin, product.legacy_asin)) else None
        elif row["asin"]:
            matches = by_asin.get(row["asin"], [])
            yield matches[0] if len(matches) == 1 else None
        else:
            matches = by_name.get(row["name"], [])
            yield matches[0] if len(matches) == 1 else None


def pending_receipt_links(request):
    if not hasattr(request, "_pending_receipt_links"):
        drafts = visible_receipt_drafts(request.user).filter(confirmed_at__isnull=True).exclude(suggestions=[])
        entries = [
            (draft, number, suggestion)
            for draft in drafts.only("pk", "receipt_reference", "suggestions")
            for number, suggestion in enumerate(draft.suggestions, 1)
        ]
        matches = match_receipt_products([suggestion for _, _, suggestion in entries])
        request._pending_receipt_links = [
            {"draft": draft, "line_number": number, **suggestion}
            for (draft, number, suggestion), product in zip(entries, matches, strict=True)
            if product is None
        ]
    return request._pending_receipt_links


def receipt_inventory_context(request):
    if is_factory(request.user):
        return {"pending_receipt_link_count": len(pending_receipt_links(request))}
    return {}
