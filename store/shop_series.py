"""Read-only storefront labels for separately listed sizes of the same item."""
import re
from unicodedata import normalize


_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_LENGTH = r'(?i:mm|cm|inches|inch|in|厘米|毫米|英寸|寸|["”]|′′)'
_VOLUME = r"(?i:ml|oz|L|gal|毫升|升|安士)"
_COUNT = r"(?i:pcs?|只|个|個|套|片|支|卷|双|雙|包|袋|盒|瓶)"
_SPEC = rf"""
    (?P<型号>
        (?:\#|型号|型號|[Mm]odel)\s*:?\s*[A-Za-z]*[0-9]+(?:[-.][A-Za-z0-9]+)*[A-Za-z]*
    )
    | (?P<尺寸>
        (?:(?:尺寸|尺码|尺碼)\s*:?\s*)?(?:
            {_NUMBER}(?:\s*[xX×]\s*{_NUMBER}){{1,2}}(?:\s*{_LENGTH})?
            | {_NUMBER}\s*{_LENGTH}
            | {_NUMBER}\s*{_VOLUME}(?:\s*/\s*{_NUMBER}\s*{_VOLUME})?
            | (?:X{{0,3}}[SL]|M|[2-9]XL)[码碼]? | 特?[大中小][号號码碼]
        )
    )
    | (?P<规格>(?:[0-9]+|單|单|雙|双)杯[裝装])
    | (?P<包装>
        {_NUMBER}\s*(?i:lbs?|kg|g|磅|公斤|千克|克)
        | [0-9]+\s*{_COUNT}(?:\s*\([0-9]+\s*{_COUNT}/箱\))?
    )
    | (?P<颜色>水洗[灰紫黑蓝藍白绿綠红紅粉])
"""
# Only remove whole tokens at title boundaries. Never strip intervening
# product words (e.g. a lid, flavor or brand), or infer options from bare IDs.
_TOKEN = rf"(?P<wrap>\(\s*)?(?:{_SPEC})(?(wrap)\s*\))"
_PREFIX = re.compile(rf"^{_TOKEN}(?![A-Za-z0-9])", re.VERBOSE)
_SUFFIX = re.compile(rf"(?<![A-Za-z0-9./-]){_TOKEN}$", re.VERBOSE)


def series_part(name: str) -> tuple[str, str, str] | None:
    """Return (exact title, option axis, option) or leave the product alone."""
    title = " ".join(normalize("NFKC", name).split())
    first = _PREFIX.match(title)
    if first:
        title = title[first.end():].strip()
    last = _SUFFIX.search(title)
    if last:
        title = title[:last.start()].strip()
    parts = [match for match in (first, last) if match]
    if not parts or sum(char.isalpha() for char in title) < 2:
        return None
    value = " · ".join(match[match.lastgroup] for match in parts)
    return title, parts[0].lastgroup, value


def catalog_families(groups):
    """Partition an already permission-filtered query. Explicit decisions always win."""
    order, buckets = [], {}
    for pk, name, category, axes, rule_pk, family in groups.values_list(
        "pk", "name", "category_id", "option_names", "display_rule__group_id", "display_rule__family",
    ):
        key, value = None, None
        if rule_pk is not None:
            if family:
                key, value = ("manual", family), pk
        else:
            part = series_part(name)
            if part and part[1] not in axes:
                key, value = ("auto", category, part[0], part[1], tuple(axes)), part[2]
        order.append((pk, key))
        if key:
            buckets.setdefault(key, {})[pk] = value
    valid = {k for k, rows in buckets.items() if len(rows) > 1 and len(rows) == len(set(rows.values()))}
    for pk, key in order:
        if key not in valid:
            yield [pk]
        elif pk == next(iter(buckets[key])):
            yield list(buckets[key])


def consistent_family(members):
    """A second read can race a factory edit. Never display stale siblings together."""
    if len(members) < 2:
        return True
    rules = [getattr(g, "display_rule", None) for g in members]
    if any(rules):
        return bool(rules[0] and rules[0].family and all(
            rule and rule.family == rules[0].family for rule in rules
        ))
    parts = [series_part(g.name) for g in members]
    return all(parts) and all(
        part[:2] == parts[0][:2] and g.category_id == members[0].category_id
        and g.option_names == members[0].option_names and part[1] not in g.option_names
        for g, part in zip(members, parts)
    ) and len({p[2] for p in parts}) == len(parts)


def manual_option(product):
    """Customer-facing text only. Never write it into a SKU or a past order."""
    rule = getattr(product.group, "display_rule", None)
    if rule and rule.family and getattr(product, 'has_siblings', True):
        return f"{rule.get_axis_display()}: {rule.value}"
    return ""


def sibling_rules(family_ref, group_ref):
    from .models import ProductDisplayRule
    return ProductDisplayRule.objects.filter(
        family=family_ref, group__deleted_at__isnull=True,
    ).exclude(group_id=group_ref)


def cart_projection(products):
    from django.db.models import Exists, OuterRef
    return products.select_related("group__display_rule").annotate(has_siblings=Exists(
        sibling_rules(OuterRef("group__display_rule__family"), OuterRef("group_id"))
    ))


def cart_variant_label(product):
    return " · ".join(filter(None, (manual_option(product), product.variant_label)))
