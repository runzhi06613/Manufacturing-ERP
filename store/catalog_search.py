import re
from difflib import SequenceMatcher
from unicodedata import normalize


PRODUCT_SCRIPT = str.maketrans({
    "樂": "乐", "無": "无", "紙": "纸", "蓋": "盖", "醬": "酱", "湯": "汤", "麵": "面",
    "飯": "饭", "雞": "鸡", "魚": "鱼", "蝦": "虾", "綠": "绿", "藍": "蓝",
    "紅": "红", "鮮": "鲜", "凍": "冻", "蘋": "苹", "蘿": "萝", "製": "制",
    "膠": "胶", "處": "处", "兩": "两", "個": "个", "圓": "圆", "裝": "装", "臺": "台",
    "廚": "厨", "鋁": "铝", "廢": "废", "餅": "饼", "讓": "让", "優": "优", "龍": "龙",
    "廣": "广", "東": "东", "類": "类", "鐵": "铁", "鍋": "锅", "鹽": "盐", "萬": "万",
    "禮": "礼", "電": "电", "腦": "脑", "機": "机", "擋": "挡", "塊": "块",
    "壓": "压", "環": "环", "條": "条", "爐": "炉", "織": "织", "氣": "气", "櫻": "樱",
    "攪": "搅", "軟": "软", "髮": "发", "燒": "烧", "烏": "乌", "紋": "纹",
})
PRODUCT_ALIASES = {
    "0糖": "无糖", "零糖": "无糖",
    "番茄沙司": "番茄酱", "餐纸": "餐巾纸",
    "绵纸": "棉纸", "纸船碗": "船形纸碗", "船型纸碗": "船形纸碗",
    "外带盒": "外卖盒", "打包盒": "外卖盒",
}
ENGLISH_ALIASES = {
    "cocacola": "可口可乐", "coke": "可口可乐", "cola": "可乐", "pepsi": "百事可乐",
    "ketchup": "番茄酱", "napkin": "餐巾纸", "napkins": "餐巾纸",
    "takeoutcontainer": "外卖盒", "takeoutcontainers": "外卖盒",
}
ALIASES = re.compile("|".join(sorted(PRODUCT_ALIASES, key=len, reverse=True)))
ENGLISH_WORDS = re.compile(r"(?<![a-z])(?:coca[\s-]*cola|takeout[\s-]*containers?|ketchup|napkins?|coke|cola|pepsi)(?![a-z])")
BUY_PREFIX = re.compile(
    r"^(?:(?:请|請)?(?:帮我|幫我|我)?\s*(?:想(?:去|要)?|打算|准备|準備|需要|要)?\s*"
    r"(?:购买|購買|采购|採購|订购|訂購|买|買)"
    r"|(?:(?:i\s+)?(?:would like to|want to|need to)\s+)?(?:buy|purchase|order)\b)\s*",
    re.IGNORECASE,
)
UNIT_CODES = {
    "箱": "case", "case": "case", "cases": "case", "carton": "case", "cartons": "case",
    "盒": "box", "box": "box", "boxes": "box", "包": "pack", "袋": "bag",
    "瓶": "bottle", "罐": "can", "件": "unit", "个": "unit", "個": "unit",
    "unit": "unit", "units": "unit",
}
UNIT_PATTERN = "|".join(sorted(UNIT_CODES, key=len, reverse=True))
AMOUNT = rf"(?P<count>[1-9][0-9]{{0,8}})\s*(?P<unit>{UNIT_PATTERN})(?![a-zA-Z])"
LEADING_AMOUNT = re.compile(rf"^{AMOUNT}\s*(?:of\s+)?(?P<product>\S.*)$", re.IGNORECASE)
TRAILING_AMOUNT = re.compile(rf"^(?P<product>.+?)\s*{AMOUNT}$", re.IGNORECASE)
SKU_LIKE = re.compile(r"(?=.*[a-zA-Z])(?=.*\d)[a-zA-Z0-9._-]{5,}")
# Remove only recognized trailing questions. Keep model numbers, dimensions,
# punctuation within names and package sizes (for example "#200 ... 1000只").
BUY_QUESTION = re.compile(
    r"(?:[现現]在|目前|[当當]前)?(?:按我(?:的)?|我的)?"
    r"(?:(?:[单單]?[价價](?:格)?|售[价價])(?:是?多少[钱錢]?)?|多少[钱錢]"
    r"|(?:能否|能不能|可不可以|可以|能|可)下[单單]|可以[买買]?|能[买買]|有[没沒]有[货貨]|有[货貨]|[够夠]不[够夠])"
    r"(?:[吗嗎呢])?$"
    r"|\b(?:how much (?:does it cost|is it)|what(?:'s| is) (?:my|the) price"
    r"|can i (?:order|buy)(?: it)?(?: now)?|is it (?:available|in stock))$", re.IGNORECASE,
)
MULTIPLE_PURCHASES = re.compile(rf"(?:[、;；]|和|以及)\s*{AMOUNT}", re.IGNORECASE)


def purchase_subject(phrase):
    for _ in range(3):
        match = BUY_QUESTION.search(phrase)
        if not match:
            break
        phrase = phrase[:match.start()].rstrip(" ,?!。")
        phrase = re.sub(r"(?:\s+and|[，,]?[还還]有)$", "", phrase, flags=re.IGNORECASE).rstrip(" ,")
    return phrase


def product_request(text):
    text = normalize("NFKC", text).strip().rstrip("。.!?！？，,")
    prefix = BUY_PREFIX.match(text)
    phrase = purchase_subject(text[prefix.end():] if prefix else text).strip()
    if MULTIPLE_PURCHASES.search(phrase):
        return None
    amount = LEADING_AMOUNT.fullmatch(phrase) or (TRAILING_AMOUNT.fullmatch(phrase) if prefix else None)
    if amount:
        return {
            "q": amount["product"].strip(), "quantity": int(amount["count"]),
            "unit": UNIT_CODES[amount["unit"].lower()],
        }
    return {"q": phrase.strip()} if prefix and phrase.strip() else None


def _compact(value):
    return "".join(char for char in normalize("NFKC", value).casefold().translate(PRODUCT_SCRIPT) if char.isalnum())


def _with_aliases(value):
    words = ENGLISH_WORDS.sub(
        lambda match: ENGLISH_ALIASES[_compact(match[0])], normalize("NFKC", value).casefold(),
    )
    return ALIASES.sub(lambda match: PRODUCT_ALIASES[match[0]], _compact(words))


def _similarity(needle, title):
    size = len(needle)
    if not 3 <= size <= 24 or not any(needle[index:index + 2] in title for index in range(size - 1)):
        return 0
    return max((
        SequenceMatcher(None, needle, title[start:start + width], autojunk=False).ratio()
        for width in (size - 1, size, size + 1)
        for start in range(max(len(title) - width + 1, 0))
    ), default=0)


def ranked_catalog_matches(products, query):
    needle = _compact(query)
    if len(needle) < 2:
        return []
    alias = _with_aliases(query)
    english_word = re.compile(rf"(?<![a-z]){re.escape(needle)}(?![a-z])") if needle.isascii() and needle.isalpha() else None
    is_code = SKU_LIKE.fullmatch(query) is not None
    ranked = []
    approximate = []
    code_query = query.casefold()
    for product in products:
        name = f"{product.group.name} {product.variant_label}"
        english = getattr(product.group, "english_name", "")
        title = _compact(name)
        if english:
            name += " " + english
        variant_name = _compact(product.name)
        name_match = (bool(english_word.search(normalize("NFKC", f"{name} {product.name}").casefold()))
                      if english_word else needle in title or needle in variant_name or needle in _compact(english))
        codes = (product.sku.casefold(), product.asin.casefold(), (product.legacy_asin or "").casefold())
        code_match = (any(english_word.search(code) for code in codes)
                      if english_word else any(code_query in code for code in codes))
        alias_title = _with_aliases(name)
        if needle == title:
            ranked.append((0, product))
        elif name_match or code_match:
            ranked.append((1, product))
        elif (alias != needle or alias_title != title) and alias in alias_title:
            ranked.append((2, product))
        elif not is_code:
            approximate.append((alias_title, product))
    if ranked:
        return [product for _, product in sorted(ranked, key=lambda row: row[0])]
    close = [(score, product) for title, product in approximate
             if (score := _similarity(alias, title)) >= 0.79]
    return [product for _, product in sorted(close, key=lambda row: -row[0])]
