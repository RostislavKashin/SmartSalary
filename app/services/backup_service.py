import sqlite3
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from app.database.store import Store


def backup(store, folder, keep=None):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / datetime.now().strftime("payroll-%Y%m%d-%H%M%S-%f.sqlite")
    copy(store.path, target)
    if keep is not None:
        for old in sorted(folder.glob("payroll-*.sqlite"), reverse=True)[max(1, keep):]:
            old.unlink()
    return target


def copy(source, target):
    from contextlib import closing

    with closing(sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(target)) as destination:
            original.backup(destination)


def restore(store, source, folder):
    from contextlib import closing

    source = Path(source).resolve()
    if source == store.path.resolve():
        raise ValueError("Выберите резервную копию")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("Резервная копия повреждена")
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        if revision not in (("0001",), ("0002",), ("0003",)):
            raise ValueError("Версия резервной копии несовместима")
        required = {"trainers", "visits", "payroll_snapshots", "settings"}
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required.issubset(present):
            raise ValueError("В копии отсутствуют таблицы приложения")
    with TemporaryDirectory(dir=store.path.parent) as folder_for_restore:
        staged = Path(folder_for_restore) / "restore.sqlite"
        copy(source, staged)
        migrated = Store(staged)
        migrated.engine.dispose()
        previous = backup(store, folder)
        store.engine.dispose()
        copy(staged, store.path)
    return previous
