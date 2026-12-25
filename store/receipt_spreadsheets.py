import csv
import io
import re
from datetime import date, datetime
from pathlib import Path
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from django.core.exceptions import ValidationError
from django.http import StreamingHttpResponse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .models import MAX_QUANTITY, Product
from .order_exports import csv_rows
from .receipt_extraction import MAX_RECEIPT_LINES
from .xlsx_exports import xlsx_download


MAX_FILE_SIZE = 5 * 1024 ** 2
MAX_WORKBOOK_SIZE = 20 * 1024 ** 2
HEADINGS = ("SKU", "实际入库数量", "批号", "有效期")
COLUMN_ALIASES = {
    "sku": "sku",
    "实际入库数量": "quantity", "實際入庫數量": "quantity",
    "入库数量": "quantity", "入庫數量": "quantity", "received quantity": "quantity",
    "批号": "lot", "批號": "lot", "lot": "lot", "lot number": "lot",
    "有效期": "expiry", "expiry date": "expiry",
}


def template_download(format_name):
    return receipt_download(format_name, (), name="receipt-template", title=_("入库模板"), template=True)


def receipt_download(format_name, rows, *, name, title, template=False):
    filename = f"{name}.{format_name}"
    if format_name == "xlsx":
        columns = tuple(zip(HEADINGS, (23, 21, 22, 20), strict=True))
        return xlsx_download(columns, rows, filename=filename, sheet_title=title,
                             text_columns=(1, 3) if template else ())
    response = StreamingHttpResponse(csv_rows(HEADINGS, rows), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response


def _xlsx_rows(upload):
    with ZipFile(upload) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > MAX_WORKBOOK_SIZE:
            raise ValidationError(_("表格内容太大，请把入库明细复制到新的模板。"))
    upload.seek(0)
    workbook = load_workbook(upload, read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.worksheets) != 1:
            raise ValidationError(_("请在 Excel 中保留一张入库明细工作表后重新上传。"))
        sheet = workbook.worksheets[0]
        sheet.reset_dimensions()
        for row_number, cells in enumerate(sheet.iter_rows(max_col=32), 1):
            if any(cell.data_type in {"f", "e"} for cell in cells):
                raise ValidationError(_("第 %(row)s 行含有公式或错误值，请粘贴为值。"), params={"row": row_number})
            yield tuple(cell.value for cell in cells)
    finally:
        workbook.close()


def _csv_rows(upload):
    content = upload.read()
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        decoded = content.decode("gb18030")
    yield from csv.reader(io.StringIO(decoded, newline=""), strict=True)


def _read_rows(rows):
    columns = {}
    headings = next(rows, ())
    for index, cell in enumerate(headings):
        label = " ".join(normalize("NFKC", str(cell or "")).casefold().split())
        if field := COLUMN_ALIASES.get(label):
            if field in columns:
                raise ValidationError(_("表格包含重复列名，请使用入库模板。"))
            columns[field] = index
    if not {"sku", "quantity"} <= columns.keys():
        raise ValidationError(_("第一行必须包含「SKU」和「实际入库数量」。请下载入库模板，填写本次实际收到的数量。"))

    parsed = []
    for position, cells in enumerate(rows, 2):
        if not any(value is not None and str(value).strip() for value in cells):
            continue
        if len(parsed) == MAX_RECEIPT_LINES:
            raise ValidationError(_("一份入库表格最多 40 行，请分开上传。"))
        # CSV rows can omit trailing optional cells.
        values = {name: cells[index] if index < len(cells) else None for name, index in columns.items()}
        parsed.append((position, _parse_line(values, position)))
    if not parsed:
        raise ValidationError(_("表格里没有入库明细。"))
    return parsed


def _parse_line(values, position):
    sku = values["sku"]
    sku = str(sku).strip().upper() if type(sku) in {int, str} else ""
    if not sku or len(sku) > 64 or "\x00" in sku:
        raise ValidationError(_("第 %(row)s 行的 SKU 无效，请按商品档案填写。"), params={"row": position})

    quantity = values["quantity"]
    if type(quantity) is float and quantity.is_integer():
        quantity = int(quantity)
    digits = str(quantity).strip()
    if not re.fullmatch(r"[0-9]{1,9}", digits) or not 1 <= int(digits) <= MAX_QUANTITY:
        raise ValidationError(_("第 %(row)s 行的实际入库数量必须是正整数。"), params={"row": position})

    lot = str(values["lot"]).strip() if values.get("lot") is not None else ""
    if len(lot) > 64 or "\x00" in lot:
        raise ValidationError(_("第 %(row)s 行的批号无效，最多 64 个字符。"), params={"row": position})
    expiry = values.get("expiry")
    if isinstance(expiry, datetime):
        expiry = expiry.date()
    if not isinstance(expiry, date) and expiry is not None and str(expiry).strip():
        expiry_text = str(expiry).strip()
        try:
            expiry = date.fromisoformat(expiry_text)
            if expiry.isoformat() != expiry_text:
                raise ValueError
        except ValueError:
            raise ValidationError(_("第 %(row)s 行的有效期无效，请用 YYYY-MM-DD。"), params={"row": position}) from None
    return {
        "name": "", "sku": sku, "asin": "", "quantity": int(digits), "unit": "件",
        "lot": lot, "expires_on": expiry.isoformat() if isinstance(expiry, date) else "",
    }


def read_receipt_sheet(upload):
    extension = Path(upload.name).suffix.lower()
    if extension not in {".xlsx", ".csv"}:
        raise ValidationError(_("请上传 Excel（.xlsx）或 CSV 文件。"))
    if upload.size > MAX_FILE_SIZE:
        raise ValidationError(_("入库表格最大 5 MB。"))
    reader = _xlsx_rows if extension == ".xlsx" else _csv_rows
    rows = reader(upload)
    try:
        parsed = _read_rows(rows)
    except (BadZipFile, DefusedXmlException, InvalidFileException, ParseError, csv.Error, OSError,
            UnicodeError, KeyError, IndexError, ValueError, TypeError, EOFError, OverflowError, RuntimeError):
        raise ValidationError(_("无法读取入库表格，请按模板保存为 Excel（.xlsx）或 CSV 后重新上传。")) from None
    finally:
        rows.close()

    products = Product.objects.in_bulk({row["sku"] for _, row in parsed}, field_name="sku")
    for position, row in parsed:
        product = products.get(row["sku"])
        if product is None:
            raise ValidationError(_("第 %(row)s 行未找到 SKU「%(sku)s」。含前导零的 SKU 请设为文本。"),
                                  params={"row": position, "sku": row["sku"]})
        row["name"] = product.name

    suggestions = [row for _, row in parsed]
    # Canonicalize spreadsheet content so exports saved in another format or row order compare equally.
    content = io.StringIO(newline="")
    writer = csv.writer(content, lineterminator="\n")
    writer.writerow(HEADINGS)
    writer.writerows(sorted((row["sku"], row["quantity"], row["lot"], row["expires_on"]) for row in suggestions))
    return content.getvalue(), suggestions
