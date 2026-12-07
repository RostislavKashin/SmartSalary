import csv
import hashlib
import json
from dataclasses import dataclass, asdict, replace
from datetime import date, datetime

from sqlalchemy import String, select
from sqlalchemy.exc import IntegrityError

from app.database.schema import (
    approved_visits, clients, import_batches, imported_files, import_reviews, payroll_periods, trainer_clients,
    trainer_rates, trainers, visit_revisions, visits,
)
from app.database.store import audit, upsert
from app.services.csv_parser import clean, key, parse


@dataclass
class ImportSummary:
    files: int = 0
    trainers: int = 0
    visits: int = 0
    duplicates: int = 0
    errors: int = 0
    reviews: int = 0


def create_trainer(connection, name, role="", rate=None):
    if not clean(name):
        raise ValueError("Введите имя тренера")
    identifier = connection.execute(trainers.insert().values(
        name=clean(name), key=key(name), role=clean(role), active=True, sunday_enabled=True
    )).inserted_primary_key[0]
    if rate is not None:
        connection.execute(trainer_rates.insert().values(trainer_id=identifier, effective=date.min, rate=str(rate)))
    audit(connection, "Создан тренер", trainer=identifier)
    return identifier


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, default=str).encode()).hexdigest()


def canonical_trainer(connection, identifier):
    while identifier is not None:
        target = connection.scalar(select(trainers.c.merged_into).where(trainers.c.id == identifier))
        if target is None:
            return identifier
        identifier = target


def import_files(store, paths, resolve, progress=lambda *_: None, cancelled=lambda: False):
    summary = ImportSummary()
    messages = []
    seen = set()
    with store.engine.begin() as connection:
        batch = connection.execute(import_batches.insert().values(created=datetime.now())).inserted_primary_key[0]
    for path in paths:
        if cancelled():
            break
        pending = ImportSummary()
        trainer_id = None
        try:
            report = parse(path)
            pending.errors = len(report.errors)
            if report.errors:
                messages.append(f"{path.name} · ошибки в строках {', '.join(map(str, report.errors))}")
            with store.engine.connect() as connection:
                duplicate = connection.scalar(select(imported_files.c.id).where(imported_files.c.digest == report.digest))
                trainer_id = connection.scalar(select(trainers.c.id).where(trainers.c.key == key(report.name)))
            decision = resolve(report, path) if not duplicate and report.visits and trainer_id is None else None
            if cancelled():
                break
            if duplicate:
                pending.duplicates += 1
            elif not report.visits or (trainer_id is None and decision is None):
                pending.errors = max(1, pending.errors)
                messages.append(f"{path.name} · файл пропущен")
            else:
                with store.engine.begin() as connection:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                    if connection.scalar(select(imported_files.c.id).where(imported_files.c.digest == report.digest)):
                        pending.duplicates += 1
                    else:
                        if trainer_id is None:
                            if isinstance(decision, int):
                                trainer_id = decision
                            else:
                                trainer_id = connection.scalar(select(trainers.c.id).where(trainers.c.key == key(decision[0])))
                                if trainer_id is None:
                                    trainer_id = create_trainer(connection, *decision)
                        trainer_id = canonical_trainer(connection, trainer_id)
                        file_id = connection.execute(imported_files.insert().values(
                            batch_id=batch, digest=report.digest, name=path.name, formed_at=report.formed_at
                        )).inserted_primary_key[0]
                        for visit in report.visits:
                            identity = fingerprint(trainer_id, visit.when, key(visit.location), key(visit.client), key(visit.kind))
                            exact = fingerprint(identity, key(visit.description), visit.amount)
                            candidates = connection.execute(select(visits).join(imported_files).where(
                                visits.c.identity == identity, imported_files.c.deleted_at.is_(None))).mappings().all()
                            exact_candidates = [row for row in candidates if
                                                (key(row["description"]), row["amount"]) == (key(visit.description), visit.amount)]
                            match = exact_candidates[0] if len(exact_candidates) == 1 else None
                            source_rate = str(visit.rate.normalize()) if visit.rate is not None else None
                            if any((row["source_rate"], row["source_pay"], row["source_attendance"]) ==
                                   (source_rate, visit.original, visit.attendance)
                                   for row in exact_candidates):
                                pending.duplicates += 1
                                continue
                            pair_id = None
                            if visit.client:
                                upsert(connection, clients, ["key"], key=key(visit.client), name=visit.client)
                                client_id = connection.scalar(select(clients.c.id).where(clients.c.key == key(visit.client)))
                                upsert(connection, trainer_clients, ["trainer_id", "client_id"],
                                       trainer_id=trainer_id, client_id=client_id)
                                pair_id = connection.scalar(select(trainer_clients.c.id).where(
                                    trainer_clients.c.trainer_id == trainer_id, trainer_clients.c.client_id == client_id))
                            values = dict(trainer_id=trainer_id, pair_id=pair_id, file_id=file_id, when=visit.when,
                                          location=visit.location, description=visit.description, kind=visit.kind,
                                          personal=visit.personal, amount=visit.amount, source_rate=source_rate,
                                          source_pay=visit.original, source_attendance=visit.attendance,
                                          identity=identity, fingerprint=exact)
                            if candidates:
                                target = match or (candidates[0] if len(candidates) == 1 else None)
                                values["when"] = visit.when.isoformat()
                                connection.execute(import_reviews.insert().values(
                                    file_id=file_id, trainer_id=trainer_id, visit_id=target["id"] if target else None,
                                    payload=values, status="Ожидает проверки"))
                                pending.reviews += 1
                            else:
                                connection.execute(visits.insert().values(**values))
                                pending.visits += 1
        except (ValueError, ArithmeticError, csv.Error, OSError, IntegrityError):
            pending = ImportSummary(errors=1)
            trainer_id = None
            messages.append(f"{path.name} · файл не удалось прочитать")
        if trainer_id is not None:
            seen.add(trainer_id)
        summary.files += 1
        summary.trainers = len(seen)
        for field in ("visits", "duplicates", "errors", "reviews"):
            setattr(summary, field, getattr(summary, field) + getattr(pending, field))
        progress(replace(summary), len(paths))
    with store.engine.begin() as connection:
        connection.execute(import_batches.update().where(import_batches.c.id == batch).values(
            summary={**asdict(summary), "messages": messages, "cancelled": cancelled()}))
        audit(connection, "Импорт отчётов", batch=batch)
    return summary, messages


def remove_imported_files(store, file_ids):
    file_ids = set(file_ids)
    if not file_ids:
        raise ValueError("Выберите импортированные файлы")
    with store.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        active = set(connection.scalars(select(imported_files.c.id).where(
            imported_files.c.id.in_(file_ids), imported_files.c.deleted_at.is_(None))))
        if active != file_ids:
            raise ValueError("Список импортированных файлов изменился. Обновите выбор.")
        closed = (select(payroll_periods.c.start, payroll_periods.c.end)
                  .join_from(payroll_periods, approved_visits)
                  .join_from(approved_visits, visits)
                  .where(visits.c.file_id.in_(file_ids)).limit(1))
        period = connection.execute(closed).first()
        if period:
            raise ValueError(f"Файл содержит визиты из закрытой ведомости ({period.start:%d.%m.%Y}–{period.end:%d.%m.%Y}). "
                             "Сначала переоткройте этот период.")
        # Keep foreign keys for old snapshots, while releasing keys used by duplicate detection.
        connection.execute(visits.update().where(visits.c.file_id.in_(file_ids)).values(
            fingerprint="deleted:" + visits.c.id.cast(String)))
        connection.execute(imported_files.update().where(imported_files.c.id.in_(file_ids)).values(
            deleted_at=datetime.now(), digest=None))
        audit(connection, "Удалены импортированные отчёты", files=sorted(file_ids))


def resolve_review(store, review_id, action, target=None):
    if action not in ("Обновить", "Добавить", "Пропустить"):
        raise ValueError("Неизвестное решение")
    with store.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        review = connection.execute(select(import_reviews).join(imported_files).where(
            import_reviews.c.id == review_id, imported_files.c.deleted_at.is_(None))).mappings().first()
        if review is None:
            raise ValueError("Отчёт удалён или запись отсутствует")
        if review["status"] != "Ожидает проверки":
            raise ValueError("Запись уже проверена")
        values = dict(review["payload"])
        values["when"] = datetime.fromisoformat(values["when"])
        if action == "Обновить":
            target = target or review["visit_id"]
            current = connection.execute(select(visits).join(imported_files).where(
                visits.c.id == target, visits.c.identity == values["identity"], imported_files.c.deleted_at.is_(None))).mappings().first()
            if not current:
                raise ValueError("Выберите существующую тренировку")
            if connection.scalar(select(approved_visits.c.id).where(approved_visits.c.visit_id == target)):
                raise ValueError("Сначала откройте утверждённый период")
            old = dict(current, when=current["when"].isoformat())
            connection.execute(visit_revisions.insert().values(
                visit_id=target, file_id=current["file_id"], replaced_at=datetime.now(), payload=old))
            existing = connection.scalar(select(visits.c.id).where(
                visits.c.id != target, visits.c.fingerprint == values["fingerprint"]))
            if existing is not None:
                values["fingerprint"] = fingerprint(values["fingerprint"], review_id)
            connection.execute(visits.update().where(visits.c.id == target).values(**values))
        elif action == "Добавить":
            values["fingerprint"] = fingerprint(values["fingerprint"], review_id)
            connection.execute(visits.insert().values(**values))
        connection.execute(import_reviews.update().where(import_reviews.c.id == review_id).values(status=action))
        audit(connection, "Проверка совпадения", review=review_id, action_taken=action)
