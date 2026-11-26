from datetime import datetime
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, create_engine, event, select
from sqlalchemy.dialects.sqlite import insert

from app.database.schema import audit_logs, settings


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(URL.create("sqlite", database=str(path)))

        @event.listens_for(self.engine, "connect")
        def configure(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA journal_mode=WAL")

        config = Config()
        config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

    def setting(self, name, default=None):
        with self.engine.connect() as connection:
            row = connection.execute(select(settings.c.value).where(settings.c.key == name)).first()
            return row.value if row else default

    def set_setting(self, name, value):
        with self.engine.begin() as connection:
            upsert(connection, settings, ["key"], key=name, value=value)


def upsert(connection, table, keys, **values):
    statement = insert(table).values(**values)
    changes = {name: value for name, value in values.items() if name not in keys}
    if changes:
        statement = statement.on_conflict_do_update(index_elements=keys, set_=changes)
    else:
        statement = statement.on_conflict_do_nothing(index_elements=keys)
    connection.execute(statement)



def audit(connection, action, **details):
    connection.execute(audit_logs.insert().values(created=datetime.now(), action=action, details=details))
