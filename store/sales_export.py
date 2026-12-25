"""Product totals and the legacy daily sales workbook."""
from io import BytesIO
from itertools import islice
from tempfile import SpooledTemporaryFile
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from django.http import FileResponse
from django.utils.cache import add_never_cache_headers
from django.utils.translation import gettext as _
from openpyxl import Workbook
from openpyxl.utils.datetime import to_excel

from .xlsx_exports import _INVALID_XLSX_CHARACTERS, _XLSX_DATA_ROWS, _XLSX_MEDIA_TYPE, _xlsx_cell, _xlsx_sheet, xlsx_download


def sales_summary_download(rows, start, end, sort):
    # The sales page counts a product once across all its SKUs and historical ASINs.
    # The caller already applied the SKU selection and calculated current-period units.
    totals = {}
    for row in rows:
        key = row["group_id"]
        totals.setdefault(key, [row["name"], 0])[1] += int(row["units"])
    direction = 1 if sort == "asc" else -1
    records = sorted(totals.values(), key=lambda item: (direction * item[1], item[0]))
    response = xlsx_download(
        ((_("商品"), 48), (_("销量"), 16)), records, text_columns=(1,),
        filename=f"sales-summary-{start}_{end}.xlsx", sheet_title=_("销量统计"),
    )
    add_never_cache_headers(response)
    return response


def _text(value):
    # Inline strings preserve leading zeroes and prevent formula interpretation.
    return escape(_INVALID_XLSX_CHARACTERS.sub("", str(value))).replace("\r", "&#13;")


def _records(dates, daily_rows):
    # Escape each product only once even for a full year. Numeric values come from DB sums.
    cells = [(day, int(to_excel(day))) for day in dates]
    for row, totals in daily_rows:
        name, variant, sku, asin = (_text(row[key]) for key in ("name", "variant_label", "sku", "asin"))
        for day, serial in cells:
            yield serial, name, variant, sku, asin, int(totals.get(day, 0))


def _write_sheet(sheet, header, style, records):
    beginning, end = header.split(b'</sheetData>', 1)
    sheet.write(beginning)
    for i, (serial, name, variant, sku, asin, units) in enumerate(records, start=2):
        sheet.write((
            f'<row r="{i}"><c r="A{i}" s="{style}" t="n"><v>{serial}</v></c>'
            f'<c r="B{i}" t="inlineStr"><is><t xml:space="preserve">{name}</t></is></c>'
            f'<c r="C{i}" t="inlineStr"><is><t xml:space="preserve">{variant}</t></is></c>'
            f'<c r="D{i}" t="inlineStr"><is><t xml:space="preserve">{sku}</t></is></c>'
            f'<c r="E{i}" t="inlineStr"><is><t xml:space="preserve">{asin}</t></is></c>'
            f'<c r="F{i}" t="n"><v>{units}</v></c></row>'
        ).encode("utf-8"))
    sheet.write(b'</sheetData>' + end)


def sales_download(dates, row_count, daily_rows):
    # openpyxl owns sheet creation, metadata, styles and all of the workbook relationships.
    # The only part we stream directly is the fixed data area after the column headings.
    columns = ((_("日期"), 15), (_("商品"), 28), (_("商品规格"), 24),
               ("SKU", 22), ("ASIN", 18), (_("每日销量"), 16))
    workbook = Workbook(write_only=True)
    template = BytesIO()
    sheets = {}
    for n in range(1 + max(0, row_count * len(dates) - 1) // _XLSX_DATA_ROWS):
        worksheet = _xlsx_sheet(workbook, _("每日销量"), columns, ())
        sheets[f'xl/worksheets/sheet{n + 1}.xml'] = _xlsx_cell(worksheet, dates[0]).style_id
    workbook.save(template)
    records = _records(dates, daily_rows)
    output = SpooledTemporaryFile(max_size=4 * 1024 * 1024)
    try:
        with ZipFile(template) as source, ZipFile(output, "w", ZIP_DEFLATED, compresslevel=1) as target:
            for path in source.namelist():
                if path not in sheets:
                    target.writestr(path, source.read(path))
            for path, style in sheets.items():
                with target.open(path, "w") as sheet:
                    _write_sheet(sheet, source.read(path), style, islice(records, _XLSX_DATA_ROWS))
        output.seek(0)
        response = FileResponse(output, as_attachment=True, content_type=_XLSX_MEDIA_TYPE,
                                filename=f"daily-sales-{dates[0]}_{dates[-1]}.xlsx")
    except Exception:
        output.close()
        raise
    add_never_cache_headers(response)
    return response
