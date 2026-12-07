"""Read the studio's semicolon-delimited visit reports."""
import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


def clean(value: str) -> str:
    return " ".join(value.split())


def key(value: str) -> str:
    return clean(value).casefold()


def decimal(value: str) -> Decimal | None:
    value = "".join(value.split()).removesuffix("%").replace(",", ".")
    if not value:
        return None
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("Некорректное число")
    return result


def cents(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_attendance(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{1,9}", value):
        raise ValueError("Введите целое неотрицательное количество участников")
    return int(value)


@dataclass(frozen=True)
class VisitRow:
    when: datetime
    location: str
    description: str
    client: str
    kind: str
    personal: bool
    amount: int | None
    rate: Decimal | None
    original: int
    attendance: int | None = None


@dataclass(frozen=True)
class Report:
    digest: str
    name: str
    role: str
    visits: list[VisitRow]
    errors: list[int]
    formed_at: datetime | None

    @property
    def suggested_rate(self) -> Decimal | None:
        rates = {v.rate for v in self.visits if v.personal and v.when.weekday() != 6 and v.rate is not None}
        return next(iter(rates)) if len(rates) == 1 else None


def parse(path: Path) -> Report:
    data = path.read_bytes()
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("cp1251")
    reader = csv.reader(io.StringIO(content, newline=""), delimiter=";", strict=True)
    expected = ("дата", "локация", "расшифровка", "сумма", "%", "начислено")
    preamble = []
    for row in reader:
        headers = tuple(map(key, row))
        if all(field in headers for field in expected):
            indices = [headers.index(field) for field in expected]
            attendance_index = next((i for i, header in enumerate(headers) if header in {
                "участники", "участников", "количество участников", "кол-во участников",
                "количество посетителей", "количество человек", "присутствовало",
            }), None)
            break
        preamble.append(clean(" ".join(row)))
    else:
        raise ValueError("Заголовок таблицы визитов отсутствует")
    name = role = ""
    marker = next((i for i, line in enumerate(preamble) if key(line).strip(":") == "визиты"), None)
    if marker is not None:
        candidates = [line for line in preamble[:marker] if line and not re.search(r"\d", line)]
        if len(candidates) == 1:
            candidate = re.sub(r"^(сотрудник|тренер)\s*:\s*", "", candidates[0], flags=re.I)
            parts = candidate.split(maxsplit=2)
            if len(parts) >= 2 and all(re.fullmatch(r"[^\W\d_]+(?:[-’'][^\W\d_]+)*", part) for part in parts[:2]):
                name = " ".join(part.title() for part in parts[:2])
                role = parts[2] if len(parts) == 3 else ""
    formed_at = None
    for line in preamble:
        match = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?) (\d{2}\.\d{2}\.\d{4})", line)
        if match:
            try:
                format_string = "%H:%M:%S %d.%m.%Y" if match[1].count(":") == 2 else "%H:%M %d.%m.%Y"
                formed_at = datetime.strptime(match[0], format_string)
            except ValueError:
                continue
            break
    visits, errors = [], []
    for row in reader:
        if not any(map(clean, row)) or key(row[0]).startswith("итого"):
            continue
        try:
            date, location, description, amount, rate, original = (row[i] for i in indices)
            when = datetime.strptime(clean(date), "%H:%M %d.%m.%Y")
            source_amount, source_rate = decimal(amount), decimal(rate)
            if source_rate is not None and not 0 <= source_rate <= 100:
                raise ValueError("Ставка вне диапазона")
            parts = [clean(part) for part in description.split("/")]
            personal = len(parts) >= 2 and bool(parts[0] and parts[1]) and (
                any(term in key(parts[1]) for term in ("персональн", "индивидуальн")) or
                (len(parts) >= 3 and len(parts[0].split()) >= 2)
            )
            client, kind = (parts[0], parts[1]) if personal else ("", clean(description))
            if not kind:
                raise ValueError("Отсутствует вид тренировки")
            attendance = None
            if not personal and attendance_index is not None and attendance_index < len(row):
                attendance = parse_attendance(row[attendance_index])
            visits.append(VisitRow(when, clean(location), description, client, kind, personal,
                                   cents(source_amount) if source_amount is not None else None,
                                   source_rate, cents(decimal(original) or Decimal(0)), attendance))
        except (ValueError, ArithmeticError, IndexError):
            errors.append(reader.line_num)
    return Report(hashlib.sha256(data).hexdigest(), name, role, visits, errors, formed_at)
