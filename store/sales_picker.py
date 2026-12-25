"""Page the filtered sales SKU list without dropping historic ASINs or batch matches."""
import json
import re
from unicodedata import normalize

from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers

from .workspace_sessions import workspace_reverse

PAGE_SIZE = 24


def selected_skus(params):
    # A large selection uses one field so it cannot overflow Django's form field limit.
    if 'export_selection' not in params:
        return set(filter(None, params.getlist('export_sku')))
    if 'export_sku' in params or len(params.getlist('export_selection')) != 1:
        raise ValueError
    try:
        values = json.loads(params['export_selection'])
    except RecursionError as exc:
        raise ValueError from exc
    if not isinstance(values, list) or not all(
        isinstance(v, str) and 0 < len(v) <= 64 and '\0' not in v and not re.search(r'[\ud800-\udfff]', v)
        for v in values
    ):
        raise ValueError
    return set(values)


def sales_choices(rows):
    asins = {}
    products = {}
    for row in rows:
        sku = row['sku']
        if not sku:
            continue
        identifiers = asins.setdefault(sku, set())
        if row['asin']:
            identifiers.add(row['asin'])
        if sku not in products or "variant_image_id" in row:
            products[sku] = row
    return products, asins


def option(sku, products, asins):
    product = products[sku]
    return sku, sorted(asins[sku]), product.get('variant_image_id'), product.get('group_image_id')


def _key(value):
    return normalize('NFKC', value).strip().casefold()


def _batch(raw, asins):
    by_code = {}
    for sku, codes in asins.items():
        for key in [sku, *codes]:
            by_code.setdefault(_key(key), set()).add(sku)
    matched = set()
    missing = {}
    for value in re.split(r'[,;、\t\r\n]+', normalize('NFKC', raw)):
        value = value.strip()
        # Prefer an exact identifier, including any spaces inside the SKU.
        for token in ([value] if _key(value) in by_code else value.split()):
            key = _key(token)
            if key in by_code:
                matched.update(by_code[key])
            else:
                missing.setdefault(key, token)
    return sorted(matched), list(missing.values())


def _choice_data(sku, products, asins):
    _, codes, variant_id, group_id = option(sku, products, asins)
    image = ''
    if variant_id or group_id:
        image = workspace_reverse('product_image' if variant_id else 'product_group_image',
                                  'factory', args=[variant_id or group_id])
    return {'sku': sku, 'asins': codes, 'image': image}


def picker_response(rows, params):
    mode = params.get('picker_mode', 'sku')
    raw = params.get('picker_query', '')
    try:
        page = int(params.get('picker_page', 1))
    except ValueError:
        page = 0
    if page < 1 or mode not in ('sku', 'asin', 'batch') or len(raw) > 500_000:
        return JsonResponse({'error': 'invalid_picker_request'}, status=400)
    products, asins = sales_choices(rows)
    missing = []
    if mode == 'batch':
        matches, missing = _batch(raw, asins)
    else:
        query = _key(raw)
        if not query:
            matches = sorted(products)
        elif mode == 'sku':
            matches = sorted(sku for sku in products if query in _key(sku))
        else:
            matches = sorted(sku for sku, codes in asins.items() if any(query in _key(code) for code in codes))
    pages = max(1, (len(matches) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    selection = matches[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    response = JsonResponse({
        'options': [_choice_data(sku, products, asins) for sku in selection],
        'page': page, 'pages': pages, 'count': len(matches),
        'batch_matches': matches if mode == 'batch' else [], 'missing': missing,
    }, json_dumps_params={'ensure_ascii': False})
    add_never_cache_headers(response)
    return response
