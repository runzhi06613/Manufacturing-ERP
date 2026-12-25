import re
from itertools import batched
from unicodedata import normalize

from .access import is_customer, is_factory, is_finance
from .catalog_index import matching_ids, product_hits
from .search_engine import matching_indices, query_terms
from .customer_catalog import customer_catalog
from .finance_reporting import detail_orders
from .models import OrderLine, Product


QUERY_MAX = 120
SEARCH_COMMAND = re.compile(
    r"^(?:(?:请|請)?\s*(?:帮我|幫我)?\s*(?:搜索|搜尋|搜寻|搜一下|查找|查询商品|查詢商品|查商品|找商品)"
    r"\s*(?:商品\s*[：:]?|[：:])?\s*"
    r"|(?:please\s+)?(?:search\s+(?:products?\s+for\s+|for\s+)?|find\s+products?\s+))(?P<term>\S.*)$",
    re.IGNORECASE,
)
BARE_TERM = re.compile(r"^[\w\- .·#]{1,40}$")
PRODUCT_CODE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
SKU_PREFIX = re.compile(r"^sku(?:\s*:\s*|\s+)(.+)$", re.IGNORECASE)
PRICE = r"(?:[统統]一)?(?:售[价價]|[价價]格|[单單][价價]|多少[钱錢])"
WEIGHT = r"(?:(?:每箱)?[标標][称稱])?(?:重量|磅[数數])"
FACTORY_QUOTE = re.compile(
    rf"(?:[请請][问問]|查一下|查[询詢])?\s*(?P<term>.{{0,120}}?)\s*"
    rf"(?:[这這那][款个個件]\s*(?:商品|[产產]品|sku)?|它)?\s*(?:的)?(?:[当當]前|[现現]在|目前)?(?:的)?"
    rf"(?P<fields>{PRICE}(?:[和与與、及]{WEIGHT})?|{WEIGHT}(?:[和与與、及]{PRICE})?)"
    rf"(?:分[别別]|各)?(?:是?多少(?:[钱錢]|美[元金]|磅)?)?(?:呢)?"
    rf"(?:[?,。!]\s*[请請]?只(?:回答|[说說]|[报報])(?:[单單][价價]|[价價]格))?"
    rf"|(?:what(?:'s| is| are) (?:the )?)?(?:current )?(?:unit |list |selling )?price(?P<weight> and weight)?"
    rf"(?: (?:of|for) (?P<en>.{{1,120}}))?|how much is (?P<much>.{{1,120}})", re.IGNORECASE,
)


def factory_price_query(user, text, previous=None):
    if len(text) > QUERY_MAX + 100:
        return None
    match = FACTORY_QUOTE.fullmatch(text.rstrip("?!。.").strip())
    if not match:
        return None
    term = (match["term"] or match["en"] or match["much"] or "").strip(" ,")
    paging = {}
    if term.casefold() in {"", "那", "it", "this item", "this product"}:
        if not previous or previous["name"] not in {"product_search", "inventory_lookup"}:
            return None
        args = previous["arguments"]
        if not isinstance(args.get("q"), str) or not args["q"]:
            return None
        if previous["name"] == "inventory_lookup" and args.keys() - {"q", "limit", "page"}:
            return previous  # filtered inventory results also carry live price and weight
        term = args["q"]
        paging = {k: args[k] for k in ("limit", "page") if k in args}
    else:
        if code := SKU_PREFIX.fullmatch(term):
            term = "sku:" + code[1]
        # A question about an invoice amount can also end with "多少钱".
        if not 1 <= len(term) <= QUERY_MAX or "\x00" in term or not _known_product(user, term):
            return None
    detail = "price_weight" if match["weight"] or re.search(WEIGHT, match["fields"] or "") else "price"
    return {"name": "product_search", "arguments": {"q": term, "detail": detail, **paging}}


def search_products(products, term):
    hits = product_hits(products, term, exact_codes=True)
    return products.filter(pk__in=matching_ids(products, hits.exact or hits.ids))


def finance_product_lines(term):
    orders = detail_orders(include_delivery_cancelled=True).order_by().values("pk")
    lines = OrderLine.objects.filter(order_id__in=orders)
    # Match a complete historical SKU, never the live catalog or a partial code.
    # Scope both paths to finance-visible orders before matching.
    if code := SKU_PREFIX.fullmatch(normalize("NFKC", term)):
        return lines.filter(sku__iexact=code[1].strip('" '))
    sku_matches = lines.filter(sku__iexact=normalize("NFKC", term).strip('" '))
    if sku_matches.exists():
        return sku_matches
    fields = lines.order_by("pk").values_list("pk", "name", "variant_label")
    ids = []
    for batch in batched(fields.iterator(chunk_size=2000), 4000):
        docs = ["\n".join(filter(None, row[1:])) for row in batch]
        ids.extend(batch[i][0] for i in matching_indices(docs, query_terms(term)))
    return lines.filter(pk__in=matching_ids(lines, ids))


def _known_product(user, term):
    if is_customer(user):
        products = customer_catalog(user)
    elif is_factory(user):
        products = Product.objects.filter(group__deleted_at__isnull=True)
    elif is_finance(user):
        return finance_product_lines(term).exists()
    else:
        return False
    return search_products(products, term).exists()


def product_lookup_query(user, question):
    question = normalize("NFKC", question).strip()
    explicit = SEARCH_COMMAND.fullmatch(question)
    term = (explicit["term"] if explicit else question).rstrip("。！？!?").strip(" 「」『』'")
    if not 1 <= len(term) <= QUERY_MAX or "\x00" in term:
        return None
    if is_finance(user) and SKU_PREFIX.fullmatch(term):
        return {"name": "product_search", "arguments": {"q": term}}
    if explicit or ((BARE_TERM.fullmatch(term) or PRODUCT_CODE.fullmatch(term)) and _known_product(user, term)):
        return {"name": "product_search", "arguments": {"q": term}}
    return None
