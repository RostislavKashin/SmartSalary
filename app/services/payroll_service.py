from bisect import bisect_right
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import delete, func, select

from app.database.schema import (
    adjustments, approved_visits, client_rates, clients, group_rates, imported_files, payroll_items,
    payroll_periods, payroll_records, payroll_snapshots, settings, trainer_clients, trainer_rates,
    trainers, visits,
)
from app.database.store import audit
from app.services.csv_parser import cents, key


# The reserved date keeps undated client settings separate from legacy dated rates.
PERMANENT_CLIENT_RATE_DATE = date.max

DEFAULT_GROUP_PAY = 100_000  # Копейки
GROUP_ATTENDANCE_BONUS = 10_000
REFORMER_PAY_PER_PERSON = 70_000


def month_period(year, month, part):
    last = monthrange(year, month)[1]
    return date(year, month, 16 if part == 2 else 1), date(year, month, 15 if part == 1 else last)


def money(value):
    return f"{Decimal(value) / 100:,.2f}".replace(",", " ").replace(".", ",") if value is not None else "—"


def percentage_pay(amount, rate):
    return cents(Decimal(amount) * Decimal(rate) / 10000)


def group_attendance(visit):
    manual = visit.get("manual_attendance")
    return manual if manual is not None else visit.get("source_attendance")


def determine(visit, trainer, main, client, config, group, permanent_client=None):
    if visit["manual_pay"] is not None:
        return None, visit["manual_pay"], "Ручная корректировка", False
    if not visit["personal"]:
        attendance = group_attendance(visit)
        kind = key(visit.get("kind") or "")
        if attendance == 0:
            return None, 0, "Нет участников", False
        if "пилатес" in kind and "реформер" in kind:
            if attendance is None:
                return None, 0, "Укажите число участников пилатеса на реформере", True
            return None, attendance * REFORMER_PAY_PER_PERSON, "700 ₽ за участника", False
        if attendance is not None:
            extra = max(0, attendance - 5) * GROUP_ATTENDANCE_BONUS
            return None, DEFAULT_GROUP_PAY + extra, "1 000 ₽ + 100 ₽ за каждого участника сверх пяти", False
    amount = visit["amount"]
    if amount is None and not visit["source_pay"]:
        return None, 0, "Нет стоимости и исходного начисления", True
    sunday = None
    if trainer["sunday_enabled"] and visit["when"].weekday() == 6:
        sunday = trainer["sunday_rate"] if trainer["sunday_rate"] is not None else config.get("sunday_rate", "50")
    if not visit["personal"]:
        if config.get("group_sunday") and sunday is not None and amount is not None:
            return str(sunday), percentage_pay(amount, sunday), "Воскресная ставка для группы", False
        if group is not None:
            return None, group, "Фиксированная оплата", False
        return None, DEFAULT_GROUP_PAY, "Базовая оплата без учёта посещаемости", False
    choices = [(sunday, "Воскресная ставка"), (client, "Ставка клиента")]
    if config.get("client_first"):
        choices.reverse()
    choices.insert(0, (permanent_client, "Постоянная ставка клиента"))
    choices.append((main, "Основная ставка"))
    if amount is not None:
        for rate, reason in choices:
            if rate is not None:
                return str(rate), percentage_pay(amount, rate), reason, False
    return None, 0, "Нет стоимости или применимой ставки", True


def rate_index(connection, table, owner):
    histories = defaultdict(lambda: ([], []))
    for identifier, effective, rate in connection.execute(select(owner, table.c.effective, table.c.rate).order_by(table.c.effective)):
        days, rates = histories[identifier]
        days.append(effective)
        rates.append(rate)
    return histories


def effective_rate(index, owner, day):
    days, rates = index[owner]
    position = bisect_right(days, day)
    return rates[position - 1] if position else None


def client_rate_for_day(index, pair_id, day):
    days, rates = index[pair_id]
    if days and days[-1] == PERMANENT_CLIENT_RATE_DATE:
        return None, rates[-1]
    return effective_rate(index, pair_id, day), None


def get_period(connection, start, end):
    return connection.execute(select(payroll_periods).where(
        payroll_periods.c.start == start, payroll_periods.c.end == end)).mappings().first()


def snapshot(connection, period_id):
    return connection.scalar(select(payroll_snapshots.c.payload).where(
        payroll_snapshots.c.period_id == period_id).order_by(payroll_snapshots.c.id.desc()).limit(1))


def calculate(connection, start, end, frozen=True):
    if start > end:
        raise ValueError("Дата окончания раньше даты начала")
    period = get_period(connection, start, end)
    if frozen and period and period["status"] in ("Утверждено", "Выплачено"):
        result = snapshot(connection, period["id"])
        result["status"] = period["status"]
        omitted = (select(visits.c.trainer_id, func.count())
                   .join_from(visits, imported_files)
                   .outerjoin(approved_visits, approved_visits.c.visit_id == visits.c.id)
                   .where(imported_files.c.deleted_at.is_(None), approved_visits.c.id.is_(None),
                          visits.c.when.between(datetime.combine(start, time.min), datetime.combine(end, time.max)))
                   .group_by(visits.c.trainer_id))
        result["unapproved_visits"] = dict(connection.execute(omitted).all())
        return result
    staff = {t["id"]: t for t in connection.execute(select(trainers)).mappings()}
    trainer_index = rate_index(connection, trainer_rates, trainer_rates.c.trainer_id)
    client_index = rate_index(connection, client_rates, client_rates.c.pair_id)
    config = dict(connection.execute(select(settings.c.key, settings.c.value)).all())
    groups = {(owner, kind): amount for owner, kind, amount in connection.execute(
        select(group_rates.c.trainer_id, group_rates.c.kind, group_rates.c.amount))}
    totals = {}
    for identifier, trainer in staff.items():
        totals[identifier] = dict(id=identifier, name=trainer["name"], role=trainer["role"], active=trainer["active"],
                                  rate=effective_rate(trainer_index, identifier, end),
                                  sunday_rate=(trainer["sunday_rate"] or config.get("sunday_rate", "50")) if trainer["sunday_enabled"] else None,
                                  personal=0, group=0, sundays=0, revenue=0, personal_pay=0, group_pay=0,
                                  bonuses=0, deductions=0, corrections=0, total=0, review=0)
    items = []
    query = (select(visits, clients.c.name.label("client"), imported_files.c.name.label("source"))
             .join(imported_files).outerjoin(trainer_clients, visits.c.pair_id == trainer_clients.c.id)
             .outerjoin(clients, trainer_clients.c.client_id == clients.c.id)
             .where(imported_files.c.deleted_at.is_(None), visits.c.when.between(datetime.combine(start, time.min), datetime.combine(end, time.max)))
             .order_by(visits.c.when, visits.c.id))
    for row in connection.execute(query).mappings():
        trainer_id = row["trainer_id"]
        day = row["when"].date()
        kind = key(row["kind"])
        dated_rate, permanent_rate = client_rate_for_day(client_index, row["pair_id"], day)
        rate, pay, reason, review = determine(
            row, staff[trainer_id], effective_rate(trainer_index, trainer_id, day),
            dated_rate, config,
            groups.get((trainer_id, kind), groups.get((0, kind))), permanent_rate)
        item = dict(row)
        item.update(when=row["when"].isoformat(sep=" ", timespec="minutes"), trainer=staff[trainer_id]["name"],
                    rate=rate, pay=pay, reason=reason, review=review, sunday=day.weekday() == 6,
                    attendance=group_attendance(row) if not row["personal"] else None)
        items.append(item)
        total = totals[trainer_id]
        category = "personal" if row["personal"] else "group"
        total[category] += 1
        total[category + "_pay"] += pay
        total["sundays"] += item["sunday"]
        total["revenue"] += row["amount"] or 0
        total["review"] += review
    changes = []
    for row in connection.execute(select(adjustments).where(adjustments.c.day.between(start, end))).mappings():
        category = {"Премия": "bonuses", "Удержание": "deductions"}.get(row["kind"], "corrections")
        totals[row["trainer_id"]][category] += row["amount"]
        changes.append(dict(row, day=row["day"].isoformat(), trainer=staff[row["trainer_id"]]["name"]))
    summary = []
    for total in sorted(totals.values(), key=lambda row: key(row["name"])):
        total["total"] = total["personal_pay"] + total["group_pay"] + total["bonuses"] + total["deductions"] + total["corrections"]
        if total["active"] or total["personal"] or total["group"] or any(c["trainer_id"] == total["id"] for c in changes):
            summary.append(total)
    status = "Требует проверки" if any(row["review"] for row in summary) else "Рассчитано"
    return dict(start=start.isoformat(), end=end.isoformat(), status=status, summary=summary, items=items, adjustments=changes)


def run_payroll(store, start, end, approve=False, allow_negative=False):
    with store.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        period = get_period(connection, start, end)
        result = calculate(connection, start, end)
        if period and period["status"] in ("Утверждено", "Выплачено"):
            return result
        if period is None:
            identifier = connection.execute(payroll_periods.insert().values(
                start=start, end=end, status=result["status"])).inserted_primary_key[0]
        else:
            identifier = period["id"]
        if approve:
            if not allow_negative and any(item["total"] < 0 for item in result["summary"]):
                raise ValueError("Подтвердите отрицательные начисления")
            overlap = connection.scalar(select(payroll_periods.c.id).where(
                payroll_periods.c.status.in_(("Утверждено", "Выплачено")),
                payroll_periods.c.start <= end, payroll_periods.c.end >= start).limit(1))
            if overlap:
                raise ValueError("Период пересекается с утверждённой ведомостью")
            result["status"] = "Утверждено"
            snap = connection.execute(payroll_snapshots.insert().values(
                period_id=identifier, created=datetime.now(), payload=result)).inserted_primary_key[0]
            by_trainer = defaultdict(list)
            for item in result["items"]:
                by_trainer[item["trainer_id"]].append(item)
            for total in result["summary"]:
                record = connection.execute(payroll_records.insert().values(
                    snapshot_id=snap, trainer_id=total["id"], total=total["total"])).inserted_primary_key[0]
                items = by_trainer[total["id"]]
                if items:
                    connection.execute(payroll_items.insert(), [dict(record_id=record, visit_id=i["id"], payload=i) for i in items])
                    connection.execute(approved_visits.insert(), [dict(period_id=identifier, visit_id=i["id"]) for i in items])
        connection.execute(payroll_periods.update().where(payroll_periods.c.id == identifier).values(status=result["status"]))
        audit(connection, result["status"], period=identifier)
        return result


def change_status(store, period_id, target, reason=""):
    with store.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = connection.scalar(select(payroll_periods.c.status).where(payroll_periods.c.id == period_id))
        if target == "Выплачено" and current == "Утверждено":
            pass
        elif target == "Черновик" and current in ("Утверждено", "Выплачено") and reason.strip():
            connection.execute(delete(approved_visits).where(approved_visits.c.period_id == period_id))
        else:
            raise ValueError("Недопустимое изменение статуса")
        connection.execute(payroll_periods.update().where(payroll_periods.c.id == period_id).values(status=target))
        audit(connection, target, period=period_id, reason=reason)
