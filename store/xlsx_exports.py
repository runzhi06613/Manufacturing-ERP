import re
from datetime import date, datetime
from tempfile import SpooledTemporaryFile

from django.http import FileResponse
from django.utils.functional import Promise
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter


_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_XLSX_DATA_ROWS = 1_048_575  # One row per sheet is reserved for column headings.
_INVALID_XLSX_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_HEADER_FONT = Font(bold=True)


def _xlsx_cell(worksheet, value):
    if isinstance(value, (str, Promise)):
        cell = WriteOnlyCell(worksheet, _INVALID_XLSX_CHARACTERS.sub("", str(value)))
        cell.data_type = "s"
        return cell
    if value is None or isinstance(value, int):
        return value
    if isinstance(value, date):
        cell = WriteOnlyCell(worksheet, value)
        cell.number_format = "yyyy-mm-dd hh:mm:ss" if isinstance(value, datetime) else "yyyy-mm-dd"
        return cell
    # Excel stores up to 15 significant digits. Retain larger decimal totals as exact text.
    if len(value.normalize().as_tuple().digits) > 15:
        return _xlsx_cell(worksheet, format(value, "f"))
    cell = WriteOnlyCell(worksheet, value)
    cell.number_format = "#,##0.00"
    return cell


def _xlsx_sheet(workbook, title, columns, text_columns):
    worksheet = workbook.create_sheet(title=str(title) if title is not None else None)
    worksheet.freeze_panes = "A2"
    headings = []
    for index, (label, width) in enumerate(columns, start=1):
        dimension = worksheet.column_dimensions[get_column_letter(index)]
        dimension.width = width
        if index in text_columns:
            dimension.number_format = "@"
        cell = _xlsx_cell(worksheet, label)
        cell.font = _HEADER_FONT
        headings.append(cell)
    worksheet.append(headings)
    return worksheet


def _xlsx_file(sheets, text_columns):
    workbook = Workbook(write_only=True)
    output = SpooledTemporaryFile(max_size=4 * 1024 * 1024)
    try:
        for title, columns, rows in sheets:
            worksheet = _xlsx_sheet(workbook, title, columns, text_columns)
            for count, row in enumerate(rows):
                if count and count % _XLSX_DATA_ROWS == 0:
                    worksheet = _xlsx_sheet(workbook, title, columns, text_columns)
                worksheet.append(_xlsx_cell(worksheet, value) for value in row)
        workbook.save(output)
        output.seek(0)
    except Exception:
        output.close()
        raise
    return output


def xlsx_workbook_download(sheets, *, filename, text_columns=()):
    return FileResponse(
        _xlsx_file(sheets, text_columns), as_attachment=True, filename=filename, content_type=_XLSX_MEDIA_TYPE,
    )


def xlsx_download(columns, rows, *, filename, sheet_title=None, text_columns=()):
    return xlsx_workbook_download(((sheet_title, columns, rows),), filename=filename, text_columns=text_columns)
