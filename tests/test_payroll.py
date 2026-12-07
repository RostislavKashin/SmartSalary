from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.database.schema import adjustments, client_rates, import_reviews, trainer_rates, visit_revisions, visits
from app.database.store import Store
from app.services.backup_service import backup, restore
from app.services.csv_parser import parse
from app.services.excel_service import export
from app.services.import_service import create_trainer, import_files, resolve_review
from app.services.people_service import merge_trainers
from app.services.payroll_service import calculate, change_status, determine, month_period, run_payroll

HEADER = """Дата формирования: 12:00 30.11.2026
ИВАНОВ   ИВАН Старший инструктор

Визиты
№ п/п;Дата;Локация;Расшифровка;Сумма;%;Начислено
"""
ROWS = """1;10:00 01.11.2026;Студия;=1+1 / Персональная тренировка / Пакет;2350;35%;822,50
2;11:00 02.11.2026;Студия;=1+1 / Персональная тренировка / Пакет;2350;35%;822,50
3;12:00 02.11.2026;Студия;Круговая тренировка;700;;700
4;13:00 02.11.2026;Студия;Силовая тренировка;;;0
Итого по виду;;;5400;;
Итого по сотруднику;;;5400;;
"""


@pytest.fixture
def database(tmp_path):
    return Store(tmp_path / "payroll.sqlite")


def report(tmp_path, name="test", rows=ROWS, encoding="utf-8"):
    path = tmp_path / f"{name}.csv"
    path.write_bytes((HEADER + rows).encode(encoding))
    return path


def resolve(parsed, _):
    return parsed.name, parsed.role, parsed.suggested_rate


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1251"])
def test_parse(tmp_path, encoding):
    parsed = parse(report(tmp_path, encoding=encoding))
    assert (parsed.name, parsed.role, parsed.suggested_rate) == ("Иванов Иван", "Старший инструктор", Decimal(35))
    assert not parsed.errors
    assert len(parsed.visits) == 4
    first, _, group, empty = parsed.visits
    assert (first.client, first.personal, first.original) == ("=1+1", True, 82250)
    assert (group.personal, group.amount, empty.amount, empty.original) == (False, 70000, None, 0)


def test_import_many_and_update(tmp_path, database):
    paths = [report(tmp_path, str(i), ROWS.replace("10:00", f"10:{i:02d}")) for i in range(25)]
    broken = tmp_path / "broken.csv"
    broken.write_text("broken")
    summary, _ = import_files(database, [broken, *paths, paths[0]], resolve)
    assert (summary.files, summary.trainers, summary.visits, summary.errors, summary.duplicates) == (27, 1, 28, 1, 73)
    update = report(tmp_path, "updated", ROWS.replace(";2350;35%;822,50", ";2500;35%;875", 1))
    summary, _ = import_files(database, [update], resolve)
    assert (summary.visits, summary.reviews) == (0, 1)
    with database.engine.begin() as connection:
        match = connection.execute(select(import_reviews)).mappings().one()
        connection.execute(visits.update().where(visits.c.id == match["visit_id"]).values(manual_pay=4200))
    resolve_review(database, match["id"], "Обновить")
    with database.engine.connect() as connection:
        stored = connection.execute(select(visits).where(visits.c.id == match["visit_id"])).mappings().one()
        assert (stored["amount"], stored["manual_pay"]) == (250000, 4200)
        previous = connection.scalar(select(visit_revisions.c.payload))
        assert previous["amount"] == 235000
        assert previous["source_pay"] == 82250


def test_merge_keeps_import_alias(tmp_path, database):
    import_files(database, [report(tmp_path)], resolve)
    with database.engine.begin() as connection:
        target = create_trainer(connection, "Иванов Иван-Илья", "Инструктор", "40")
    merge_trainers(database, 1, target)
    fresh = report(tmp_path, "fresh", ROWS.replace("10:00", "10:04"))
    summary, _ = import_files(database, [fresh], resolve)
    assert (summary.visits, summary.duplicates) == (1, 3)
    with database.engine.connect() as connection:
        assert set(connection.scalars(select(visits.c.trainer_id))) == {target}


def test_partial_error_and_cancel(tmp_path, database):
    path = report(tmp_path, rows=ROWS + "5;oops;x;y;z;0;0\n")
    cancel = []
    summary, _ = import_files(database, [path, path], resolve, lambda *_: cancel.append(True), lambda: bool(cancel))
    assert (summary.files, summary.errors, summary.visits) == (1, 1, 4)


@pytest.mark.parametrize(("year", "last"), [(2024, 29), (2025, 28), (2100, 28), (2000, 29)])
def test_leap_year(year, last):
    assert month_period(year, 2, 2) == (date(year, 2, 16), date(year, 2, last))


def test_preview_approval_history_and_excel(tmp_path, database):
    import_files(database, [report(tmp_path)], resolve)
    start, end = month_period(2026, 11, 1)
    with database.engine.begin() as connection:
        connection.execute(client_rates.insert().values(pair_id=1, effective=start, rate="37.5"))
        connection.execute(adjustments.insert().values(trainer_id=1, day=start, kind="Премия", amount=10000))
        result = calculate(connection, start, end)
    assert [item["pay"] for item in result["items"]] == [117500, 88125, 100000, 0]
    assert result["status"] == "Требует проверки"
    database.set_setting("client_first", True)
    approved = run_payroll(database, start, end, approve=True)
    assert approved["status"] == "Утверждено"
    assert approved["items"][0]["pay"] == 88125
    with database.engine.begin() as connection:
        connection.execute(trainer_rates.insert().values(trainer_id=1, effective=start, rate="90"))
        connection.execute(client_rates.update().values(rate="90"))
        assert calculate(connection, start, end)["summary"] == approved["summary"]
        assert len(calculate(connection, start, start)["items"]) == 1
    with pytest.raises(ValueError, match="пересекается"):
        run_payroll(database, start, start, approve=True)
    path, = export(database, approved, tmp_path)
    workbook = load_workbook(path)
    assert len(workbook.sheetnames) == 4
    sheet = workbook.worksheets[1]
    assert sheet["B3"].value == datetime(2026, 11, 1, 10)
    assert sheet["B3"].number_format == "dd.mm.yyyy hh:mm"
    assert workbook["Сводная ведомость"]["B3"].value == "01.11.2026 — 15.11.2026"
    assert sheet["H3"].data_type == "s"
    assert sheet["D3"].value == 2350
    assert sheet["J3"].value == 0.35
    assert [sheet[f"E{row}"].value for row in range(3, 7)] == [0.375, 0.375, "Без процента", "На проверке"]
    assert [sheet[f"F{row}"].value for row in range(3, 7)] == [881.25, 881.25, 1000, 0]
    assert sheet.auto_filter.ref == "A2:N6"
    assert sheet.cell(sheet.max_row, 1).value == "Итого к выплате"
    assert sheet.cell(sheet.max_row - 4, 6).value == 2762.50
    assert sheet.cell(sheet.max_row, 6).value == 2862.50
    assert workbook["Корректировки"]["C3"].number_format == "dd.mm.yyyy"
    individual, = export(database, approved, tmp_path, selected={1}, separate=True)
    assert individual.stem.startswith(path.stem + "_")
    assert path.name == "Иванов_Smart_Trainer_Payroll_2026-11_01-15.xlsx"
    assert individual != path
    assert load_workbook(individual).active.title == sheet.title
    late = report(tmp_path, "late", ROWS.replace("10:00", "10:05"))
    import_files(database, [late], resolve)
    with database.engine.connect() as connection:
        current = calculate(connection, start, end)
        assert current["unapproved_visits"] == {1: 1}
        assert current["items"] == approved["items"]
    change_status(database, 1, "Выплачено")
    change_status(database, 1, "Черновик", "Уточнение")
    updated = run_payroll(database, start, end, approve=True)
    assert updated["items"][0]["pay"] == 211500


def test_fixed_and_rounding():
    visit = dict(when=datetime(2026, 11, 2), amount=1, manual_pay=None, source_pay=100, personal=True)
    trainer = dict(sunday_enabled=True, sunday_rate=None)
    assert determine(visit, trainer, "50", None, {}, None)[1] == 1
    visit["personal"] = False
    assert determine(visit, trainer, None, None, {}, None)[1] == 100000
    assert determine(visit, trainer, None, None, {}, 45000)[1] == 45000
    visit.update(amount=None, source_pay=0)
    assert determine(visit, trainer, None, None, {}, 45000)[1:] == (0, "Нет стоимости и исходного начисления", True)
    visit["manual_pay"] = 45000
    assert determine(visit, trainer, None, None, {}, 45000)[1] == 45000


def test_group_attendance_import_and_pay(tmp_path, database):
    source = tmp_path / "attendance.csv"
    source.write_text(
        HEADER.replace("%;Начислено", "%;Начислено;Количество участников")
        + "1;10:00 01.11.2026;Студия;Круговая;;;0;5\n"
          "2;11:00 01.11.2026;Студия;Силовая;;;0;7\n"
          "3;12:00 01.11.2026;Студия;Пилатес на реформере;;;0;1\n"
          "4;13:00 01.11.2026;Студия;Пилатес на реформере;;;0;2\n"
          "5;14:00 01.11.2026;Студия;Пилатес на реформере;500;;500;\n"
          "6;15:00 01.11.2026;Студия;Сайкл;500;;500;0\n",
        encoding="utf-8",
    )
    summary, _ = import_files(database, [source], resolve)
    assert summary.visits == 6
    bounds = month_period(2026, 11, 1)
    with database.engine.begin() as connection:
        result = calculate(connection, *bounds)
        assert [item["pay"] for item in result["items"]] == [100000, 120000, 70000, 140000, 0, 0]
        assert result["items"][4]["review"]
        connection.execute(visits.update().where(visits.c.id == result["items"][2]["id"]).values(manual_attendance=3))
    with database.engine.connect() as connection:
        result = calculate(connection, *bounds)
        assert result["items"][2]["pay"] == 210000
    path, = export(database, result, tmp_path)
    with path.open("rb") as stream:
        sheet = load_workbook(stream).active
        assert sheet["N5"].value == 3


def test_backup_round_trip(tmp_path, database):
    database.set_setting("sunday_rate", "51")
    previous = backup(database, tmp_path / "backups")
    database.set_setting("sunday_rate", "60")
    pre_restore = restore(database, previous, tmp_path / "backups")
    assert pre_restore.exists()
    assert database.setting("sunday_rate") == "51"


def test_local_report():
    path = Path("report_20261125_151201.csv")
    if not path.exists():
        pytest.skip("Защищённый локальный отчёт отсутствует")
    result = parse(path)
    assert len(result.visits) == 104
    assert sum(row.amount or 0 for row in result.visits) == 19545000
    assert sum(row.original for row in result.visits) == 7458250


def test_payroll_approves_both_halves_without_double_counting(tmp_path, database):
    row = ROWS.splitlines()[0]
    days = (1, 15, 16, 31)
    rows = "\n".join(row.replace("01.11.2026", f"{day:02d}.10.2026") for day in days)
    import_files(database, [report(tmp_path, rows=rows)], resolve)
    first = run_payroll(database, *month_period(2026, 10, 1), approve=True)
    second = run_payroll(database, *month_period(2026, 10, 2), approve=True)

    assert first["status"] == second["status"] == "Утверждено"
    assert [datetime.fromisoformat(item["when"]).day for item in first["items"]] == [1, 15]
    assert [datetime.fromisoformat(item["when"]).day for item in second["items"]] == [16, 31]
    assert first["summary"][0]["total"] == second["summary"][0]["total"] == 164500


def test_remove_imported_files_preserves_snapshots_and_allows_reimport(tmp_path, database):
    from app.database.schema import imported_files, payroll_snapshots
    from app.services.import_service import remove_imported_files

    first = report(tmp_path, "first")
    later = report(tmp_path, "later", ROWS.replace("01.11.2026", "21.11.2026").replace("02.11.2026", "22.11.2026"))
    import_files(database, [first, later], resolve)
    start, end = month_period(2026, 11, 1)
    approved = run_payroll(database, start, end, approve=True)

    with pytest.raises(ValueError, match="переоткройте"):
        remove_imported_files(database, [1, 2])
    with database.engine.connect() as connection:
        assert connection.scalars(select(imported_files.c.deleted_at)).all() == [None, None]

    change_status(database, 1, "Черновик", "Удаление ошибочного отчёта")
    remove_imported_files(database, [1])
    assert first.exists()
    with database.engine.connect() as connection:
        assert calculate(connection, start, end)["items"] == []
        assert len(calculate(connection, *month_period(2026, 11, 2))["items"]) == 4
        assert connection.scalar(select(payroll_snapshots.c.payload)) == approved
    summary, _ = import_files(database, [first], resolve)
    assert (summary.visits, summary.reviews, summary.duplicates) == (4, 0, 0)


def test_restore_backup_from_before_csv_removal(tmp_path, database):
    import sqlite3
    from contextlib import closing

    database.set_setting("sunday_rate", "52")
    previous = backup(database, tmp_path / "backups")
    with closing(sqlite3.connect(previous)) as connection, connection:
        connection.execute("ALTER TABLE imported_files DROP COLUMN deleted_at")
        connection.execute("ALTER TABLE visits DROP COLUMN source_attendance")
        connection.execute("ALTER TABLE visits DROP COLUMN manual_attendance")
        connection.execute("UPDATE alembic_version SET version_num = '0001'")
    database.set_setting("sunday_rate", "60")
    restore(database, previous, tmp_path / "backups")
    assert database.setting("sunday_rate") == "52"
    with database.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0003"
        connection.exec_driver_sql("SELECT deleted_at FROM imported_files")


def test_separate_excel_names_distinguish_trainers_with_same_surname(tmp_path, database):
    with database.engine.begin() as connection:
        create_trainer(connection, "Иванов Иван")
        create_trainer(connection, "Иванов Пётр")
        result = calculate(connection, *month_period(2026, 11, 1))

    files = export(database, result, tmp_path, separate=True)
    assert {file.name for file in files} == {
        "Иванов_1_Smart_Trainer_Payroll_2026-11_01-15.xlsx",
        "Иванов_2_Smart_Trainer_Payroll_2026-11_01-15.xlsx",
    }
    common, = export(database, result, tmp_path)
    assert common.name == "Smart_Trainer_Payroll_2026-11_01-15.xlsx"


def test_permanent_client_rate_applies_to_new_visits_and_respects_snapshots(tmp_path, database):
    from app.database.store import upsert
    from app.services.payroll_service import PERMANENT_CLIENT_RATE_DATE

    first = report(tmp_path)
    import_files(database, [first], resolve)
    first_half = month_period(2026, 11, 1)
    approved = run_payroll(database, *first_half, approve=True)
    with database.engine.begin() as connection:
        connection.execute(client_rates.insert().values(pair_id=1, effective=date(2026, 11, 1), rate="45"))
        upsert(connection, client_rates, ["pair_id", "effective"], pair_id=1,
               effective=PERMANENT_CLIENT_RATE_DATE, rate="55")
    database.engine.dispose()
    reopened = Store(database.path)
    later_rows = ROWS.replace("01.11.2026", "22.11.2026").replace("02.11.2026", "23.11.2026")
    later = report(tmp_path, "later", later_rows)
    other = report(tmp_path, "other", later_rows)
    other.write_text(other.read_text().replace("ИВАНОВ   ИВАН", "ПЕТРОВ ПЁТР"), encoding="utf-8")
    import_files(reopened, [later, other], resolve)
    second_half = month_period(2026, 11, 2)
    with reopened.engine.begin() as connection:
        result = calculate(connection, *second_half)
        personal = [row for row in result["items"] if row["personal"]]
        assert [row["rate"] for row in personal if row["trainer_id"] == 1] == ["55", "55"]
        assert [row["rate"] for row in personal if row["trainer_id"] == 2] == ["50", "35"]
        assert calculate(connection, *first_half)["items"] == approved["items"]
        upsert(connection, client_rates, ["pair_id", "effective"], pair_id=1,
               effective=PERMANENT_CLIENT_RATE_DATE, rate=None)
        reset = calculate(connection, *second_half)
        assert [row["rate"] for row in reset["items"] if row["personal"] and row["trainer_id"] == 1] == ["50", "35"]
