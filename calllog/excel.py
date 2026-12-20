"""Export an already filtered, ordered cursor without materialising it in memory."""

import re
from contextlib import suppress
from datetime import datetime, timedelta

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .presentation import call_direction, call_status
from .quality import LEVELS

MAX_ROWS = 1_048_576  # Including the header.
INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
DATE_FORMAT = 'dd"."mm"."yyyy hh:mm:ss'


def _columns(zone, number, quality):
    yield f"Начало вызова\n({zone.key})", max(24, len(zone.key) + 6), DATE_FORMAT
    if number:
        yield "Направление", 21, "@"
    yield "Кто звонил", 21, "@"
    yield "Кому звонили", 21, "@"
    yield "Конечный номер", 22, "@"
    yield "Последняя переадресация с номера", 25, "@"
    yield "Результат", 22, "@"
    yield "Длительность", 19, "[h]:mm:ss"
    yield "Длительность, с", 20, "0"
    yield f"Соединение\n({zone.key})", max(24, len(zone.key) + 6), DATE_FORMAT
    yield "Источник данных", 34, "@"
    if quality:
        yield "Качество связи", 20, "@"
        yield "Потери, макс.", 19, "0.00%"
        yield "Джиттер, макс. (мс)", 21, "0"
        yield "Задержка, макс. (мс)", 22, "0"
    yield "ID записи", 15, "0"


def _values(row, zone, number, direction, quality):
    # Excel timestamps have no timezone. Store the same local time shown in the journal.
    yield datetime.fromtimestamp(row["started"], zone).replace(tzinfo=None)
    if number:
        yield call_direction(row, number, direction)[1]
    yield row["caller"]
    yield row["original"]
    yield row["destination"]
    yield row["redirect"]
    yield call_status(row)[1]
    yield timedelta(seconds=row["duration"])
    yield row["duration"]
    yield datetime.fromtimestamp(row["connected"], zone).replace(tzinfo=None) if row["connected"] else None
    yield row["collection"]
    if quality:
        yield LEVELS[row["grade"]].label
        yield row["loss"] / 100 if row["loss"] is not None else None
        yield row["jitter"]
        yield row["latency"]
    yield row["id"]


def _new_sheet(book, columns):
    n = len(book.worksheets) + 1
    sheet = book.create_sheet("Вызовы" if n == 1 else f"Вызовы {n}")
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.tabColor = "00695C"
    sheet.freeze_panes = "A2"
    sheet.sheet_format.defaultRowHeight = 19
    sheet.row_dimensions[1].height = 42
    headers, cells = [], []
    for index, (title, width, fmt) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
        header = WriteOnlyCell(sheet, value=title)
        header.fill = PatternFill("solid", fgColor="00695C")
        header.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        header.alignment = Alignment(vertical="center", wrap_text=True)
        headers.append(header)

        # A write-only worksheet serialises each append immediately. Reuse its styled cells.
        cell = WriteOnlyCell(sheet)
        cell.font = Font(name="Calibri", size=10, color="182827")
        cell.border = Border(bottom=Side(style="thin", color="E3E9E6"))
        cell.alignment = Alignment(vertical="center")
        cell.number_format = fmt
        cells.append(cell)
    sheet.append(headers)
    return sheet, cells


def write_workbook(output, rows, zone, number, direction, *, quality=False):
    """Write all calls to a seekable binary stream and rewind it for the HTTP response."""
    book = Workbook(write_only=True)
    book.properties.title = "Детализация вызовов"
    book.properties.creator = "Журнал вызовов CUCM"
    columns = list(_columns(zone, number, quality))
    last_column = get_column_letter(len(columns))
    try:
        sheet, cells = _new_sheet(book, columns)
        count = 1
        for row in rows:
            if count == MAX_ROWS:
                sheet.auto_filter.ref = f"A1:{last_column}{count}"
                sheet.close()
                sheet, cells = _new_sheet(book, columns)
                count = 1
            for cell, value in zip(cells, _values(row, zone, number, direction, quality), strict=True):
                if isinstance(value, str):
                    cell.value = INVALID_XML.sub("�", value)
                    # Override openpyxl's formula and error inference for imported strings.
                    cell.data_type = "s"
                else:
                    cell.value = value
            sheet.append(cells)
            count += 1
        sheet.auto_filter.ref = f"A1:{last_column}{count}"
        book.save(output)
    except BaseException:
        # openpyxl normally removes temporary plaintext XML only after a successful save.
        for sheet in book.worksheets:
            if sheet._writer is not None:
                with suppress(Exception):
                    if not sheet.closed:
                        sheet.close()
                with suppress(FileNotFoundError):
                    sheet._writer.cleanup()
        raise
    output.seek(0)
