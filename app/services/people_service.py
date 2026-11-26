from datetime import datetime

from sqlalchemy import select

from app.database.schema import (
    adjustments, approved_visits, client_rates, clients, group_rates, import_reviews, imported_files,
    trainer_clients, trainer_rates, trainers, visits,
)
from app.database.store import audit
from app.services.csv_parser import key
from app.services.import_service import fingerprint


def merge_trainers(store, source, target):
    if source == target:
        raise ValueError("Выберите две разные карточки")
    with store.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        if connection.scalar(select(trainers.c.id).where(
                trainers.c.id.in_((source, target)), trainers.c.merged_into.is_not(None)).limit(1)):
            raise ValueError("Выберите карточки, которые ещё не объединены")
        confirmed = connection.scalar(select(approved_visits.c.id).join(visits).where(
            visits.c.trainer_id == source).limit(1))
        if confirmed:
            raise ValueError("Переоткройте утверждённые ведомости переносимой карточки")
        if connection.scalar(select(import_reviews.c.id).join(imported_files).where(
                imported_files.c.deleted_at.is_(None),
                import_reviews.c.trainer_id == source, import_reviews.c.status == "Ожидает проверки").limit(1)):
            raise ValueError("Сначала обработайте совпадения для переносимой карточки")

        def move_history(table, owner, old, new, match_field):
            target_values = set(connection.scalars(select(match_field).where(owner == new)))
            for record in connection.execute(select(table).where(owner == old)).mappings().all():
                if record[match_field.name] not in target_values:
                    connection.execute(table.update().where(table.c.id == record["id"]).values({owner.name: new}))

        staff = trainer_clients.alias("staff_pairs")
        pair_rows = connection.execute(select(staff.c.id, staff.c.client_id, clients.c.name).join(clients).where(
            staff.c.trainer_id == source)).mappings().all()
        pair_map = {}
        for pair in pair_rows:
            existing = connection.scalar(select(trainer_clients.c.id).where(
                trainer_clients.c.trainer_id == target, trainer_clients.c.client_id == pair["client_id"]))
            if existing is None:
                existing = connection.execute(trainer_clients.insert().values(
                    trainer_id=target, client_id=pair["client_id"])).inserted_primary_key[0]
            move_history(client_rates, client_rates.c.pair_id, pair["id"], existing, client_rates.c.effective)
            pair_map[pair["id"]] = (existing, pair["name"])
        for visit in connection.execute(select(visits).join(imported_files).where(
                visits.c.trainer_id == source, imported_files.c.deleted_at.is_(None))).mappings().all():
            pair, client = pair_map.get(visit["pair_id"], (None, ""))
            identity = fingerprint(target, visit["when"], key(visit["location"]), key(client), key(visit["kind"]))
            exact = fingerprint(identity, key(visit["description"]), visit["amount"])
            if connection.scalar(select(visits.c.id).join(imported_files).where(
                    visits.c.identity == identity, imported_files.c.deleted_at.is_(None)).limit(1)):
                raise ValueError("Объединение выявило совпадающие тренировки. Карточки сохранены.")
            connection.execute(visits.update().where(visits.c.id == visit["id"]).values(
                trainer_id=target, pair_id=pair, identity=identity, fingerprint=exact))
        move_history(trainer_rates, trainer_rates.c.trainer_id, source, target, trainer_rates.c.effective)
        move_history(group_rates, group_rates.c.trainer_id, source, target, group_rates.c.kind)
        connection.execute(adjustments.update().where(adjustments.c.trainer_id == source).values(trainer_id=target))
        connection.execute(trainers.update().where(trainers.c.id == source).values(active=False, merged_into=target))
        audit(connection, "Объединение карточек", source=source, target=target)
