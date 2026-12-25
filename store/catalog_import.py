"""Admin-only, create-only catalog import. Sign the exact preview and re-check it on commit."""
import hashlib
import re
from decimal import Decimal
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from defusedxml.common import DefusedXmlException
from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from openpyxl.utils.exceptions import InvalidFileException

from .access import admin_required
from .audit import record, snapshot
from .factory_forms import validate_asin
from .models import Currency, InventoryCategory, Product, ProductGroup
from .receipt_spreadsheets import MAX_FILE_SIZE, _xlsx_rows
from .xlsx_exports import xlsx_download

HEADERS = ("英文名", "中文名", "分類區塊", "分類區塊 英文", "價格 (USD)", "稅(Y/N)", "重量 (磅)", "按磅數計算價格(Y/N)")
OPTIONAL = ("SKU", "ASIN")
SALT = "store.catalog.preview.v1"
MAX_LINES = 500
PRICE = forms.DecimalField(min_value=0, max_digits=12, decimal_places=2)
WEIGHT = forms.DecimalField(min_value=Decimal("0.001"), max_digits=10, decimal_places=3)
SIMPLIFIED = str.maketrans("類區塊價稅數計隱", "类区块价税数计隐")


def _key(text):
    return "".join(normalize("NFKC", text).translate(SIMPLIFIED).lower().split())


def _section_pair(name, english):
    flag = r"\s*[(（]\s*(?:隐藏|隱藏|hidden)\s*[)）]\s*$"
    cn, en = (re.sub(flag, "", label, flags=re.I) for label in (name, english))
    if not cn or len(cn) > 60 or len(en) > 100:
        raise ValidationError(_("请填写分类名称，中文最多 60 字，英文最多 100 字。"))
    return {"name": cn, "english_name": en, "is_internal": (name, english) != (cn, en)}


def _number(field, text):
    # Limit decimal exponents and disallow locale-dependent thousands separators.
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", text):
        raise ValidationError(_("请检查价格和重量。价格最多两位小数，重量为正数且最多三位小数。"))
    try:
        return str(field.clean(text))
    except ValidationError:
        raise ValidationError(_("请检查价格和重量。价格最多两位小数，重量为正数且最多三位小数。")) from None


def _line(cells, row, categories):
    english, name, category, translation, price, taxable, weight, per_lb, sku, asin = cells
    names = [v.strip() for v in category.split("|")]
    labels = [v.strip() for v in translation.split("|")] if translation else [""] * len(names)
    if len(names) != len(labels) or len(names) > 20:
        raise ValidationError(_("中英文分类请按相同顺序用 | 分隔，每行最多 20 个。"))
    sections = []
    for cn, en in zip(names, labels):
        section = _section_pair(cn, en)
        key = section["name"].lower()
        if categories.setdefault(key, section) != section:
            raise ValidationError(_("同一分类的英文名称或隐藏标记不一致。"))
        if key not in sections:
            sections.append(key)
    if not any((price, taxable, weight, per_lb, sku, asin)):
        return None, " · ".join(filter(None, (name, english)))
    if not name or len(name) > 160 or len(english) > 160:
        raise ValidationError(_("请填写商品中文名，中英文商品名各限 160 字。"))
    if taxable.upper() not in ("Y", "N") or per_lb.upper() not in ("Y", "N"):
        raise ValidationError(_("税和按磅计价两列都必须填写 Y 或 N。"))
    if weight.upper() == "VAR" and per_lb.upper() != "Y":
        raise ValidationError(_("重量为 VAR 时必须按磅计价。"))
    code = hashlib.sha256(normalize("NFKC", name).casefold().encode()).hexdigest()[:8].upper()
    asin = asin.upper() or "IM" + code
    sku = sku.upper() or "IMP-" + code
    validate_asin(asin)
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9._/-]{0,63}", sku):
        raise ValidationError(_("请检查 SKU，最多 64 个字符。"))
    return {
        "row": row, "name": name, "english_name": english, "sections": sections, "sku": sku, "asin": asin,
        "price": _number(PRICE, price), "taxable": taxable.upper() == "Y",
        "weight_lb": None if weight.upper() == "VAR" else _number(WEIGHT, weight),
        "price_per_pound": per_lb.upper() == "Y",
    }, None


def _parse(rows):
    heading = [_key(str(value or "")) for value in next(rows, ())]
    needed = [_key(h) for h in HEADERS]
    # The previous USD-only workbook used a bare dollar sign.
    if len(heading) >= 5 and heading[4] == _key("價格 ($)"):
        heading[4] = needed[4]
    optional = [_key(h) for h in OPTIONAL]
    if (heading[:8] != needed or any(key and key not in optional for key in heading[8:])
            or any(heading.count(key) > 1 for key in optional)):
        raise ValidationError(_("表头与商品模板不一致，请核对前八列。仅可追加 SKU 和 ASIN 列。"))
    indexes = list(range(8)) + [heading.index(key) if key in heading else None for key in optional]
    categories, products, skipped = {}, {}, []
    for row, raw in enumerate(rows, start=2):
        if row > MAX_LINES + 1:
            raise ValidationError(_("每次最多导入 500 行，请拆分表格。"))
        values = [str(v).strip() if v is not None else "" for v in raw]
        if not any(values):
            continue
        try:
            if any(len(v) > 2048 or (v and not h) for h, v in zip(heading, values)):
                raise ValidationError(_("内容过长或存在没有表头的数据。"))
            product, placeholder = _line([values[i] if i is not None else "" for i in indexes], row, categories)
            if placeholder:
                skipped.append((row, placeholder))
            if product:
                key = product["name"].lower()
                original = products.setdefault(key, product)
                if original is not product:
                    if any(v != original[k] for k, v in product.items() if k not in ("sections", "row")):
                        raise ValidationError(_("同名商品资料不一致，请核对后再导入。"))
                    original["sections"] += [s for s in product["sections"] if s not in original["sections"]]
        except ValidationError as error:
            raise ValidationError(_("第 %(row)s 行：%(error)s"), params={"row": row, "error": error.messages[0]}) from None
    if not categories:
        raise ValidationError(_("请填写商品或分类。"))
    return {"products": list(products.values()), "categories": categories, "skipped": skipped}


def read_catalog(upload):
    if not upload or not upload.name.lower().endswith(".xlsx") or upload.size > MAX_FILE_SIZE:
        raise ValidationError(_("请上传不超过 5 MB 的 Excel（.xlsx）商品表。"))
    rows = _xlsx_rows(upload)
    try:
        return _parse(rows)
    except (BadZipFile, DefusedXmlException, InvalidFileException, ParseError, OSError, UnicodeError,
            KeyError, IndexError, ValueError, TypeError, EOFError, OverflowError, RuntimeError):
        raise ValidationError(_("无法读取商品表，请按模板另存为 .xlsx 后重试。")) from None
    finally:
        rows.close()


def _matches(model, field, values):
    return model.objects.alias(key=Lower(field)).filter(key__in=values).exists()


def _check(plan, *, lock=False):
    products = plan["products"]
    names = {p["name"].lower() for p in products}
    skus = {p["sku"].lower() for p in products}
    asins = {p["asin"].lower() for p in products}
    if (len(skus) != len(products) or len(asins) != len(products)
            or _matches(ProductGroup, "name", names) or _matches(Product, "name", names)
            or _matches(ProductGroup, "asin", asins) or _matches(Product, "legacy_asin", asins)
            or _matches(Product, "sku", skus)):
        raise ValidationError(_("商品名、SKU 或 ASIN 已存在或重复。请移除重复行，已有商品请在商品详情中编辑。"))
    categories = plan["categories"]
    existing = InventoryCategory.objects.alias(key=Lower("name")).filter(key__in=list(categories)).order_by("pk")
    if lock:
        existing = existing.select_for_update()
    found = {s.name.lower(): s for s in existing}
    for key, section in categories.items():
        current = found.get(key)
        if current and (not current.is_active or current.is_internal != section["is_internal"]
                        or current.english_name and section["english_name"] and current.english_name != section["english_name"]):
            raise ValidationError(_("分类「%(name)s」已停用，或与已有英文名、隐藏设置冲突。"), params={"name": section["name"]})
        state = [current.pk, current.english_name, current.is_meat] if current else None
        if lock and section["existing"] != state:
            raise ValidationError(_("分类设置已更新，请刷新页面后重试。"))
        section["existing"] = state
    for row in products:
        primary = found.get(row["sections"][0])
        if primary and primary.is_meat and not row["price_per_pound"]:
            raise ValidationError(_("第 %(row)s 行的主分类为肉类，请按磅计价。"), params={"row": row["row"]})
    return found


@transaction.atomic
def _commit(user, plan):
    sections = _check(plan, lock=True)
    for key, definition in plan["categories"].items():
        if key not in sections:
            section = InventoryCategory.objects.create(
                name=definition["name"], english_name=definition["english_name"], is_internal=definition["is_internal"],
            )
            sections[key] = section
            record(user, "create", section, {}, snapshot(section, ("name", "english_name", "is_internal")))
        elif definition["english_name"] and not sections[key].english_name:
            section = sections[key]
            section.english_name = definition["english_name"]
            section.save(update_fields=["english_name"])
            record(user, "update", section, {"english_name": ""}, snapshot(section, ("english_name",)))
    for row in plan["products"]:
        primary, *extras = [sections[key] for key in row["sections"]]
        group = ProductGroup.objects.create(name=row["name"], english_name=row["english_name"],
                                            asin=row["asin"], category=primary)
        if extras:
            group.extra_categories.add(*extras)
        record(user, "create", group, {}, {
            **snapshot(group, ("name", "english_name", "asin", "category_id")),
            "extra_categories": [s.pk for s in extras],
        })
        item = Product.objects.create(
            group=group, name=group.name, sku=row["sku"], price=row["price"], currency=Currency.USD,
            weight_lb=row["weight_lb"] or row["estimate"], taxable=row["taxable"], sold_by_case=row["price_per_pound"],
            price_per_pound=row["price_per_pound"], is_listed=False,
        )
        record(user, "create", item, {}, snapshot(item, (
            "group_id", "name", "sku", "price", "currency", "weight_lb", "taxable", "sold_by_case",
            "price_per_pound", "is_listed",
        )))


@admin_required
@require_GET
def import_template(request):
    return xlsx_download(tuple(zip(HEADERS + OPTIONAL, (32, 26, 24, 28, 16, 13, 16, 28, 24, 20))), (),
                         filename="catalog-template.xlsx", sheet_title=_("商品"), text_columns=(1, 2, 3, 4, 6, 8, 9, 10))


@admin_required
@never_cache
@require_http_methods(["GET", "POST"])
def import_products(request):
    context = {}
    if request.method == "POST":
        try:
            if "preview" in request.POST:
                signed = request.POST["preview"]
                user_id, plan = signing.loads(signed, salt=SALT, max_age=900)
                if user_id != request.user.pk:
                    raise signing.BadSignature()
                context.update(preview=signed, plan=plan)
                for row in plan["products"]:
                    if row["weight_lb"] is None:
                        text = request.POST.get(f"weight_{row['row']}", "").strip()
                        row["estimate"] = text
                        try:
                            _number(WEIGHT, text)
                        except ValidationError:
                            raise ValidationError(_("请补充第 %(row)s 行每箱预估磅数。"), params={"row": row["row"]}) from None
                _commit(request.user, plan)
                messages.success(request, _("商品和分类已导入，请核对新商品后再上架。"))
                return redirect("factory:products")
            plan = read_catalog(request.FILES.get("sheet"))
            _check(plan)
            context.update(plan=plan, preview=signing.dumps([request.user.pk, plan], salt=SALT, compress=True))
        except ValidationError as error:
            context["error"] = error.messages[0]
        except (signing.BadSignature, IntegrityError):
            context = {"error": _("预览已过期或商品资料已改变，请重新上传。")}
    if "plan" in context:
        plan = context["plan"]
        for row in plan["products"]:
            row["labels"] = [plan["categories"][k]["name"] for k in row["sections"]]
    return render(request, "factory/catalog_import.html", context)
