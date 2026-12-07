import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter

from app.database.schema import exported_reports
from app.services.payroll_service import get_period


def rubles(cents):
    return Decimal(cents) / 100 if cents is not None else None


def percent(rate):
    return Decimal(rate) / 100 if rate is not None else None


def write_sheet(sheet, title, headers, rows, amounts=(), rates=(), total=None, wrap=()):
    sheet.append((title,))
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
    sheet["A1"].data_type = "s"
    sheet["A1"].font = Font(size=14, bold=True, color="183351")
    sheet.row_dimensions[1].height = 28
    sheet.append(headers)
    for cell in sheet[2]:
        cell.fill = PatternFill("solid", fgColor="183351")
        cell.font = Font(color="FFFFFF", bold=True)
    widths = [len(header) for header in headers]
    last_row = 2
    for last_row, row in enumerate(rows, 3):
        sheet.append(tuple(ILLEGAL_CHARACTERS_RE.sub('', value)[:32767] if isinstance(value, str) else value for value in row))
        for index, cell in enumerate(sheet[last_row]):
            if isinstance(cell.value, str):
                cell.data_type = "s"
            widths[index] = max(widths[index], len(str(cell.value or "")))
            if isinstance(cell.value, datetime):
                cell.number_format = "dd.mm.yyyy hh:mm"
            elif isinstance(cell.value, date):
                cell.number_format = "dd.mm.yyyy"
            if index in wrap:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            if index in amounts:
                cell.number_format = '#,##0.00 "₽"'
            elif index in rates:
                cell.number_format = "0.####%"
            if last_row % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="EDF3FA")
    sheet.freeze_panes = "B3"
    sheet.auto_filter.ref = f"A2:{get_column_letter(len(headers))}{last_row}"
    if total is not None:
        sheet.cell(last_row + 1, 1, "Итого").font = Font(bold=True)
        cell = sheet.cell(last_row + 1, max(amounts) + 1, rubles(total))
        cell.font = Font(bold=True)
        cell.number_format = '#,##0.00 "₽"'
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = min(52, max(12, width + 3))
    sheet.print_title_rows = "1:2"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True


def workbook(result, selected=None):
    staff = [row for row in result["summary"] if selected is None or row["id"] in selected]
    ids = {row["id"] for row in staff}
    items = defaultdict(list)
    for row in result["items"]:
        if row["trainer_id"] in ids:
            items[row["trainer_id"]].append(row)
    changes = [row for row in result["adjustments"] if row["trainer_id"] in ids]
    start, end = (date.fromisoformat(result[field]) for field in ("start", "end"))
    bounds = f"{start:%d.%m.%Y} — {end:%d.%m.%Y}"
    title = f"Smart Trainer Studio · {bounds}"
    book = Workbook()
    book.active.title = "Сводная ведомость"
    write_sheet(book.active, title,
                ("Тренер", "Период", "Всего", "Персональные", "Групповые", "Воскресные", "Выручка", "Ставка",
                 "Персональные начисления", "Групповые начисления", "Премии", "Удержания", "Корректировки", "Зарплата"),
                ((s["name"], bounds, s["personal"] + s["group"], s["personal"], s["group"], s["sundays"],
                  rubles(s["revenue"]), percent(s["rate"]), *(rubles(s[k]) for k in (
                      "personal_pay", "group_pay", "bonuses", "deductions", "corrections", "total"))) for s in staff),
                amounts=(6, 8, 9, 10, 11, 12, 13), rates=(7,), total=sum(s["total"] for s in staff))
    for s in staff:
        label = re.sub(r'[\\/*?:\[\]]', " ", s["name"]).strip(" '")[:24] or "Тренер"
        sheet = book.create_sheet(f"{s['id']} {label}"[:31])
        rows = sorted(items[s["id"]], key=lambda item: item["when"])
        write_sheet(
            sheet, f'{title} · {s["name"]}',
            ("№", "Дата и время", "Вид тренировки", "Стоимость", "Применённый процент", "Начислено",
             "Основание", "Клиент", "Локация", "Процент в CSV", "Начислено в CSV", "Расшифровка из CSV",
             "Комментарий", "Участников"),
            ((number, datetime.fromisoformat(i["when"]), i["kind"], rubles(i["amount"]),
              percent(i["rate"]) if i["rate"] is not None else ("На проверке" if i["review"] else "Без процента"),
              rubles(i["pay"]), i["reason"], i["client"], i["location"],
              percent(i["source_rate"]) if i["source_rate"] is not None else "—",
              rubles(i["source_pay"]), i["description"], i["comment"], i.get("attendance"))
             for number, i in enumerate(rows, 1)),
            amounts=(3, 5, 10), rates=(4, 9), wrap=(2, 6, 11, 12),
        )
        sheet.freeze_panes = "C3"
        sheet.column_dimensions["A"].width = 6
        sheet.column_dimensions["C"].width = 30
        totals = (
            ("Итого за тренировки", sum(i["pay"] for i in rows)),
            ("Премии", s["bonuses"]),
            ("Удержания", s["deductions"]),
            ("Корректировки", s["corrections"]),
            ("Итого к выплате", s["total"]),
        )
        first_total = sheet.max_row + 2
        for index, (caption, amount) in enumerate(totals, first_total):
            sheet.merge_cells(start_row=index, start_column=1, end_row=index, end_column=5)
            label_cell = sheet.cell(index, 1, caption)
            amount_cell = sheet.cell(index, 6, rubles(amount))
            amount_cell.number_format = '#,##0.00 "₽"'
            if caption == "Итого к выплате":
                for cell in (label_cell, amount_cell):
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="183351")
        if selected is not None and len(staff) == 1:
            book.active = sheet
    write_sheet(book.create_sheet("Корректировки"), title, ("Тренер", "Тип", "Дата", "Сумма", "Причина", "Комментарий"),
                ((c["trainer"], c["kind"], date.fromisoformat(c["day"]), rubles(c["amount"]), c["reason"], c["comment"]) for c in changes),
                amounts=(3,))
    write_sheet(book.create_sheet("Требуют проверки"), title, ("Тренер", "Дата", "Расшифровка", "Причина"),
                ((i["trainer"], datetime.fromisoformat(i["when"]), i["description"], i["reason"]) for rows in items.values() for i in rows if i["review"]))
    return book


def trainer_surname(name):
    parts = name.split(maxsplit=1)
    surname = re.sub(r"[^\w-]+", "_", parts[0]).strip("_-")[:48] if parts else ""
    return surname or "Тренер"


def export(store, result, folder, selected=None, separate=False, *, file_format="xlsx"):
    if file_format not in ("xlsx", "pdf"):
        raise ValueError("Выберите формат Excel или PDF")
    folder = Path(folder)
    start, end = (date.fromisoformat(result[field]) for field in ("start", "end"))
    period_label = f"{start:%Y-%m_%d}-{end:%d}" if (start.year, start.month) == (end.year, end.month) else f"{start}_{end}"
    base = f"Smart_Trainer_Payroll_{period_label}"
    staff = {row["id"]: trainer_surname(row["name"])
             for row in result["summary"] if selected is None or row["id"] in selected}
    labels = [(base, selected)]
    if separate or len(staff) == 1:
        surname_counts = Counter(surname.casefold() for surname in staff.values())
        labels = []
        for identifier, surname in staff.items():
            suffix = f"_{identifier}" if surname_counts[surname.casefold()] > 1 else ""
            labels.append((f"{surname}{suffix}_{base}", {identifier}))
    paths = []
    for base_name, ids in labels:
        target = folder / f"{base_name}.{file_format}"
        if target.exists():
            target = folder / f"{base_name}_{uuid4().hex[:8]}.{file_format}"
        with NamedTemporaryFile(dir=folder, suffix=f".{file_format}", delete=False) as output:
            temporary = Path(output.name)
        try:
            if file_format == "pdf":
                from app.services.pdf_service import write_pdf

                write_pdf(temporary, result, ids)
            else:
                workbook(result, ids).save(temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        with store.engine.begin() as connection:
            period = get_period(connection, start, end)
            connection.execute(exported_reports.insert().values(period_id=period["id"] if period else None,
                                                                 created=datetime.now(), path=str(target)))
        paths.append(target)
    return paths
