from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from html import escape
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from app.services.payroll_service import money


NAVY = colors.HexColor("#193952")
INK = colors.HexColor("#1c2936")
MUTED = colors.HexColor("#40556a")
PALE = colors.HexColor("#edf3f8")


@lru_cache(maxsize=1)
def register_fonts():
    directory = Path(__file__).resolve().parents[1] / "resources" / "fonts"
    pdfmetrics.registerFont(TTFont("NotoSans", str(directory / "NotoSans-Regular.ttf")))
    pdfmetrics.registerFont(TTFont("NotoSans-Bold", str(directory / "NotoSans-Bold.ttf")))


def paragraph(value, style):
    return Paragraph(escape(str(value) if value is not None else "-").replace("\n", "<br/>"), style)


def table(headers, rows, widths, body, heading, available_width):
    data = [[paragraph(label, heading) for label in headers]]
    data.extend([paragraph(value, body) for value in row] for row in rows)
    return LongTable(data, colWidths=[available_width * ratio / 100 for ratio in widths],
                     repeatRows=1, splitInRow=1, hAlign="LEFT", style=TableStyle([
                         ("BACKGROUND", (0, 0), (-1, 0), NAVY),
                         ("ROWBACKGROUNDS", (0, 1), (-1, -1), [PALE, colors.white]),
                         ("VALIGN", (0, 0), (-1, -1), "TOP"),
                         ("TOPPADDING", (0, 0), (-1, -1), 5),
                         ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                     ]))


def write_pdf(path, result, selected=None):
    register_fonts()
    start, end = (date.fromisoformat(result[key]) for key in ("start", "end"))
    period = f"{start:%d.%m.%Y} - {end:%d.%m.%Y}"
    doc = SimpleDocTemplate(str(path), pagesize=landscape(A4), title="Ведомость начислений",
                            author="Smart Trainer Studio", leftMargin=30, rightMargin=30,
                            topMargin=46, bottomMargin=38)
    # The default frame adds six points of padding at each edge.
    table_width = doc.width - 12
    body = ParagraphStyle("Body", fontName="NotoSans", fontSize=8.5, leading=12, textColor=INK)
    heading = ParagraphStyle("Table heading", parent=body, fontName="NotoSans-Bold", textColor=colors.white)
    title = ParagraphStyle("Title", parent=body, fontName="NotoSans-Bold", fontSize=25, leading=31,
                           textColor=NAVY, spaceAfter=6, keepWithNext=True)
    subtitle = ParagraphStyle("Section", parent=body, fontName="NotoSans-Bold", fontSize=14, leading=19,
                              textColor=NAVY, spaceBefore=14, spaceAfter=5, keepWithNext=True)
    trainer_total = ParagraphStyle("Total", parent=body, fontName="NotoSans-Bold", fontSize=10.5, leading=15,
                                   spaceAfter=8, keepWithNext=True)
    staff = [row for row in result["summary"] if selected is None or row["id"] in selected]
    sessions = defaultdict(list)
    adjustments = defaultdict(list)
    for item in result["items"]:
        sessions[item["trainer_id"]].append(item)
    for change in result["adjustments"]:
        adjustments[change["trainer_id"]].append(change)
    story = [paragraph("Ведомость начислений", title), paragraph(period, body), Spacer(1, 12)]
    if not staff:
        story.append(paragraph("В выбранном периоде начислений нет.", body))
    if len(staff) > 1:
        story.append(table(
            ("Тренер", "Персональные", "Групповые", "К выплате, ₽"),
            ((row["name"], row["personal"], row["group"], money(row["total"])) for row in staff),
            (53, 16, 15, 16), body, heading, table_width,
        ))
        story.append(Spacer(1, 8))
        total_style = ParagraphStyle("Summary total", parent=trainer_total, keepWithNext=False)
        story.append(paragraph(f'Всего к выплате {money(sum(row["total"] for row in staff))} ₽', total_style))
    for row in staff:
        if len(staff) > 1:
            story.append(PageBreak())
        story.append(paragraph(row["name"], subtitle))
        story.append(paragraph(
            f'К выплате {money(row["total"])} ₽ · Персональные {money(row["personal_pay"])} ₽ · '
            f'Групповые {money(row["group_pay"])} ₽', trainer_total))
        entries = sorted(sessions[row["id"]], key=lambda item: item["when"])
        if entries:
            story.append(table(
                ("Дата и время", "Тренировка / клиент", "Чел.", "Цена, ₽", "Ставка", "Начислено, ₽", "Основание"),
                ((datetime.fromisoformat(item["when"]).strftime("%d.%m.%Y %H:%M"),
                  " / ".join(part for part in (item["kind"], item.get("client")) if part),
                  item.get("attendance"), money(item["amount"]) if item["amount"] is not None else "-",
                  f'{item["rate"]}%' if item["rate"] is not None else "-",
                  money(item["pay"]), item["reason"]) for item in entries),
                (17, 26, 6, 11, 7, 12, 21), body, heading, table_width,
            ))
        else:
            story.append(paragraph("В выбранном периоде тренировок нет.", body))
        if adjustments[row["id"]]:
            story.append(paragraph("Корректировки", subtitle))
            story.append(table(
                ("Дата", "Вид", "Сумма, ₽", "Причина", "Комментарий"),
                ((date.fromisoformat(item["day"]).strftime("%d.%m.%Y"), item["kind"], money(item["amount"]),
                  item["reason"], item["comment"]) for item in adjustments[row["id"]]),
                (15, 17, 13, 27, 28), body, heading, table_width,
            ))

    def page_margins(canvas, document):
        width, height = document.pagesize
        canvas.saveState()
        canvas.setFont("NotoSans", 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(36, height - 31, "Smart Trainer Studio")
        canvas.drawRightString(width - 36, height - 31, period)
        canvas.setStrokeColor(PALE)
        canvas.line(36, 33, width - 36, 33)
        canvas.drawRightString(width - 36, 20, f"Страница {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=page_margins, onLaterPages=page_margins)
