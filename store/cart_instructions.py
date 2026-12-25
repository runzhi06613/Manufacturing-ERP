import re
from dataclasses import dataclass
from unicodedata import normalize

from django.utils.translation import gettext as _

from .ai_guides import HELP
from .models import MAX_ORDER_LINES, MAX_QUANTITY


MAX_INPUT_LENGTH = 14_000
OPERATIONS = {
    "加": "add", "加上": "add", "加购": "add", "加購": "add", "加入": "add",
    "添加": "add", "增加": "add", "add": "add", "increase": "add",
    "减": "subtract", "減": "subtract", "减去": "subtract", "減去": "subtract",
    "减少": "subtract", "減少": "subtract", "subtract": "subtract",
    "decrease": "subtract", "reduce": "subtract",
    "移除": "remove", "去掉": "remove", "删掉": "remove", "刪掉": "remove",
    "删除": "remove", "刪除": "remove", "remove": "remove", "delete": "remove",
}
VERB = "|".join(
    (rf"\b{re.escape(word)}(?=\s|$)" if word.isascii() else re.escape(word))
    for word in sorted(OPERATIONS, key=len, reverse=True)
)
CART_ZH = r"(?:我的)?(?:购物车|購物車)(?:里|裡|内|內|中)?(?:的)?"
CART = CART_ZH + r"|(?:(?:my|the)\s+)?cart(?![\w-])"
START = re.compile(
    rf"^(?:(?:麻烦|麻煩|请|請|帮我|幫我|替我|我想|把|将|將|批量|please\b|"
    rf"(?:给|給|向|往|在|从|從|在我的)?(?:{CART_ZH}))\s*)+", re.I,
)
END_CART = re.compile(
    rf"(?:\s*(?P<add>加入|添加到|加到|放入|放进|放進)|\s*(?:到|进|進|至|从|從|to|from|into)\s+|\s*(?:到|进|進|至))"
    rf"(?:\s*(?:{CART}))\s*$",
    re.I,
)
QUOTED = r'"(?:[^"\r\n]|"")*"'
CODE = rf'(?:{QUOTED}|[^\s:,;、。="×]{{1,64}}?)'
PREFIX = r"(?:\s*[:=]\s*|\s+)"
ITEM = rf"(?:(?P<kind>SKU|ASIN){PREFIX})?(?P<code>{CODE})(?:\s+(?P<other_kind>SKU|ASIN){PREFIX}(?P<other_code>{CODE}))?"
CASE_UNIT = r"(?:箱|cases?)"
UNIT = rf"(?:{CASE_UNIT}|件|个|個|盒|units?|pcs?)"
COUNT = r"[+-]?[0-9]{1,9}"
COMMAND = re.compile(
    rf"(?:(?P<verb>{VERB})\s*)?"
    rf"(?:(?P<leading_count>{COUNT})\s*(?P<leading_unit>{UNIT})\s*(?:of\s+)?)?"
    rf"{ITEM}"
    rf"(?:[ \t]*(?P<after>{VERB}))?"
    rf"(?:(?:[ \t]*[:,=×][ \t]*|\s+[xX][ \t]*|[ \t]+|(?<=[加減减]))"
    rf"(?P<count>{COUNT})[ \t]*(?P<unit>{UNIT})?)?",
    re.I,
)
SEPARATORS = re.compile(
    rf"{QUOTED}|(?P<split>[;\n、。]|,(?![ \t]*{COUNT}[ \t]*(?:{UNIT})?[ \t]*(?=,|;|\n|$))"
    rf"|\s*(?:和|以及|\band\b)\s*(?=(?:SKU|ASIN)\b))",
    re.I,
)
TYPED_CODE = re.compile(r"(?<![A-Za-z0-9_])(?:SKU|ASIN)(?:\s|[:：=])", re.I)
ASIN_CODE = re.compile(r"[A-Z0-9]{10}", re.I | re.ASCII)
VERB_SEARCH = re.compile(VERB, re.I)
SIGNED_COUNT = re.compile(r"(?:^|[\s:×])[-+][0-9]+(?:\b|件|個|个)")
READ_REQUEST = re.compile(r"^(?:(?:请|請|帮我|幫我|替我|please\b)\s*)*(?:查|看|找|告诉我|告訴我|check\b|show\b|find\b)", re.I)
TABLE_HEADER = re.compile(
    r'"?(?P<identifier>SKU|ASIN|SKU\s*/\s*ASIN|商品编码|商品編碼|商品名称|商品名稱|商品名|product name|item code)"?'
    r'(?:\s*[,/|]\s*|\s+)"?(?:数量|數量|件数|件數|加减数量|加減數量|qty\.?|quantity)"?', re.I,
)
NAME_COUNT = re.compile(
    rf"(?:\s+(?:{VERB}|[xX×])\s*|\s+){COUNT}(?:\s*{UNIT})?$", re.I,
)


@dataclass(frozen=True)
class CartInstruction:
    original: str
    kind: str
    code: str
    asin: str
    operation: str
    quantity: int
    unit: str = ""


def is_cart_instruction(text):
    text = normalize("NFKC", text)
    if HELP.search(text) or READ_REQUEST.search(text):
        return False
    if re.search(CART, text, re.I) or TYPED_CODE.search(text):
        return bool(VERB_SEARCH.search(text) or SIGNED_COUNT.search(text))
    if SIGNED_COUNT.search(text):
        lines, errors = parse_instructions(text, "adjust")
        return bool(lines) and (not errors or "\n" in text)
    return False


def parse_instructions(text, mode):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(part if part.startswith('"') and part.endswith('"') else normalize("NFKC", part)
                   for part in re.split(rf"({QUOTED})", text)).strip()
    if len(text) > MAX_INPUT_LENGTH:
        return [], [("", _("购物车清单过长，请分批处理。"))]
    if "\x00" in text:
        return [], [("", _("请填写有效的商品编码。"))]
    clauses, header_kind = [], ""
    for number, line in enumerate(text.lstrip("\ufeff").split("\n"), 1):
        line = line.strip()
        if not line:
            continue
        if number == 1 and (header := TABLE_HEADER.fullmatch(line)):
            identifier = header["identifier"].lower()
            if identifier in {"sku", "asin"}:
                header_kind = identifier
            continue
        # A trailing “加入购物车” can describe several items in one sentence.
        # Neither verbs nor signs may leak into another item or pasted row.
        tail = END_CART.search(line[-60:])
        default = "add" if mode == "add" or tail and tail["add"] else ""
        if tail and line[:-len(tail[0])].strip():
            line = line[:-len(tail[0])].rstrip()
        start = 0
        for separator in SEPARATORS.finditer(line):
            if separator["split"] is not None:
                clause = line[start:separator.start()].strip()
                if clause:
                    clauses.append((number, clause, default))
                start = separator.end()
        if line[start:].strip():
            clauses.append((number, line[start:].strip(), default))
    if not 1 <= len(clauses) <= MAX_ORDER_LINES:
        return [], [("", _("每次请填写 1 至 100 行商品清单。"))]
    instructions, errors = [], []
    for number, clause, default in clauses:
        try:
            instruction = _parse_row(clause, mode, default, header_kind)
        except ValueError as error:
            errors.append((_("第 %(number)s 行 · %(line)s") % {"number": number, "line": clause}, str(error)))
        else:
            instructions.append(instruction)
    return instructions, errors


def _spaced_name(text):
    """Quote a plain name after isolating its action and quantity, never a typed code."""
    if '"' in text or TYPED_CODE.search(text):
        return None
    verb = VERB_SEARCH.match(text)
    start = verb.end() if verb else 0
    count = NAME_COUNT.search(text)
    end = count.start() if count else len(text)
    name = text[start:end].strip()
    if " " not in name or not (verb or count):
        return None
    return COMMAND.fullmatch(f'{text[:start]}"{name}"{text[end:]}')


def _parse_row(clause, mode, default_operation, header_kind):
    if len(clause) > 220:
        raise ValueError(_("单行内容过长，请将不同商品分行填写。"))
    text = START.sub("", clause)
    text = re.sub(rf"(?:加入|加到|添加到)\s*(?:{CART_ZH})\s*(?={COUNT})", " 加 ", text)
    tail = END_CART.search(text)
    if tail:
        if tail["add"]:
            default_operation = "add"
        text = text[:tail.start()]
    text = text.strip()
    # A quantity following a Chinese verb can be written without whitespace.
    text = re.sub(rf"{QUOTED}|(?P<verb>{VERB})(?={COUNT})",
                  lambda match: f" {match['verb']} " if match["verb"] else match[0], text, flags=re.I)
    match = COMMAND.fullmatch(text)
    if not match and mode == "adjust":
        match = _spaced_name(text)
    if not match:
        raise ValueError(_("无法识别这一行。请填写 SKU 或 ASIN 和件数。"))

    kind = (match["kind"] or header_kind).lower()
    code = _unquote(match["code"])
    asin = ""
    if match["other_kind"]:
        other = match["other_kind"].lower()
        if {kind, other} != {"sku", "asin"}:
            raise ValueError(_("同一行可以填写一个 ASIN 和一个 SKU。"))
        other_code = _unquote(match["other_code"])
        code, asin = (code, other_code) if kind == "sku" else (other_code, code)
        kind = "sku"
    if (kind == "asin" and not ASIN_CODE.fullmatch(code)) or (asin and not ASIN_CODE.fullmatch(asin)):
        raise ValueError(_("ASIN 必须由 10 个字母或数字组成。"))
    if not 1 <= len(code) <= (160 if mode == "adjust" and not kind else 64) or not code.isprintable():
        raise ValueError(_("请填写有效的商品编码。"))
    if match["leading_count"] and match["count"]:
        raise ValueError(_("同一行只填写一个件数。"))

    directions = {OPERATIONS[word.lower()] for word in (match["verb"], match["after"]) if word}
    if len(directions) > 1:
        raise ValueError(_("同一行只填写一个加减方向。"))
    explicit = next(iter(directions), "")
    raw_quantity = match["leading_count"] or match["count"] or ""
    sign = {"-": "subtract", "+": "add"}.get(raw_quantity[:1])
    if sign and explicit and explicit != sign and not (explicit == "remove" and sign == "subtract"):
        raise ValueError(_("数量的正负号与加减方向不一致。"))
    operation = explicit or sign or default_operation
    if not operation:
        raise ValueError(_("请用 +2、-2 或“移除”注明要怎样改数量。"))
    if mode == "add" and operation != "add":
        raise ValueError(_("请在 AI 助手的批量加减购物车中处理减量或移除。"))
    if raw_quantity:
        quantity = abs(int(raw_quantity))
        if not 1 <= quantity <= MAX_QUANTITY:
            raise ValueError(_("请填写大于零的有效件数。"))
        if operation == "remove":
            operation = "subtract"
    elif operation == "remove":
        quantity = 0
    elif mode == "add":
        quantity = 1
    else:
        raise ValueError(_("请为这一行填写要加减的件数。"))
    unit_text = match["leading_unit"] or match["unit"]
    unit = ""
    if unit_text:
        unit = "case" if re.fullmatch(CASE_UNIT, unit_text, re.I) else "piece"
    return CartInstruction(clause, kind, code, asin, operation, quantity, unit)


def _unquote(code):
    return code[1:-1].replace('""', '"') if code.startswith('"') else code
