from time import monotonic, sleep

from PySide6.QtCore import QDate, QSettings
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog

from app.database.store import Store
from app.database.schema import payroll_periods
from sqlalchemy import select
from app.ui.window import Window
from test_payroll import report, resolve


def test_desktop_workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path / "payroll.sqlite")
    store.set_setting("client_first", False)
    store.set_setting("auto_backup", False)
    window = Window(store)
    window.settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    path = report(tmp_path)
    errors = []
    monkeypatch.setattr(window, "error", errors.append)
    monkeypatch.setattr(window, "identify", resolve)
    window.show()

    def until(condition):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            app.processEvents()
            if condition():
                return
            sleep(0.005)
        raise AssertionError(f"Сценарий не завершился: {errors}")

    until(lambda: window.result is not None and window.thread is None)
    window.mode.setCurrentIndex(3)
    window.start.setDate(QDate(2026, 11, 1))
    window.end.setDate(QDate(2026, 11, 30))
    until(lambda: window.thread is None)
    window.add_paths([path])
    window.begin_import()
    until(lambda: window.thread is None and len(window.result["items"]) == 4)
    assert window.reviews.source.rowCount() == 0
    assert "визиты 4" in window.import_status.toPlainText()
    window.nav.setCurrentRow(2)
    window.grids[2].selectRow(0)
    monkeypatch.setattr(QDialog, "exec", lambda self: 0)
    window.open_trainer()
    window.nav.setCurrentRow(5)
    window.payroll()
    until(lambda: window.thread is None)
    assert window.result["status"] == "Требует проверки"
    with store.engine.connect() as connection:
        assert connection.scalar(select(payroll_periods.c.status)) == "Требует проверки"
    assert [window.history.tabText(i) for i in range(window.history.count())] == ["Выгрузки", "Импорт"]
    answers = iter(("Общая ведомость", "PDF"))
    monkeypatch.setattr(QInputDialog, "getItem", lambda *args: (next(answers), True))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    monkeypatch.setattr(window, "confirm", lambda message: False)
    window.export_dialog()
    until(lambda: window.thread is None)
    from PySide6.QtPdf import QPdfDocument

    path, = tmp_path.glob("*.pdf")
    document = QPdfDocument()
    assert document.load(str(path)) == QPdfDocument.Error.None_
    assert "Круговая тренировка" in document.getAllText(0).text()
    document.close()
    window.check_payroll()
    assert window.grids[4].proxy.rowCount() == 1
    visits_grid = window.grids[4]
    window.filters = {}
    window.render()
    group_index = next(i for i, row in enumerate(visits_grid.source.rows) if row["kind"] == "Круговая тренировка")
    group_row = visits_grid.proxy.mapFromSource(visits_grid.source.index(group_index, 0)).row()
    visits_grid.selectRow(group_row)
    from app.ui import people

    def enter_attendance(parent, title, labels):
        fields = dict(labels)
        assert fields["Участников (пусто — по CSV)"] == ""
        fields["Участников (пусто — по CSV)"] = "7"
        return fields

    monkeypatch.setattr(people, "form", enter_attendance)
    window.edit_visit()
    until(lambda: window.thread is None)
    group = next(row for row in window.result["items"] if row["kind"] == "Круговая тренировка")
    assert (group["attendance"], group["pay"]) == (7, 120000)
    assert not errors
    window.hide()


def test_real_import_dialogs(tmp_path, monkeypatch):
    from collections import deque

    from PySide6.QtCore import QThread, QTimer
    from PySide6.QtWidgets import QComboBox, QDialogButtonBox
    from sqlalchemy import select

    from app.database.schema import imported_files, trainers, visits
    from test_payroll import ROWS

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path / "payroll.sqlite")
    store.set_setting("client_first", False)
    store.set_setting("auto_backup", False)

    window = Window(store)
    window.settings = QSettings(str(tmp_path / "import.ini"), QSettings.Format.IniFormat)
    errors, seen, leaks = [], [], []
    monkeypatch.setattr(window, "error", errors.append)
    responses = deque()

    def interact():
        dialog = next((widget for widget in app.topLevelWidgets()
                       if isinstance(widget, QDialog) and widget.isVisible()), None)
        if dialog is None or dialog.property("testHandled"):
            return
        dialog.setProperty("testHandled", True)
        title = dialog.windowTitle()
        seen.append(title)
        dialog.destroyed.connect(lambda: leaks.pop())
        leaks.append(title)
        if not responses:
            errors.append(f"Повторный или неожиданный диалог: {title}")
            dialog.reject()
            return
        expected, action = responses.popleft()
        if title != expected or dialog.thread() != app.thread() or QThread.currentThread() != app.thread():
            errors.append(f"Диалог {title} должен открыться в GUI-потоке как {expected}")
            dialog.reject()
            return
        buttons = dialog.findChild(QDialogButtonBox)
        if action == "cancel":
            buttons.button(QDialogButtonBox.StandardButton.Cancel).click()
        elif action == "close":
            dialog.close()
        else:
            if action in ("existing", "manual"):
                options = dialog.findChild(QComboBox)
                options.setCurrentIndex(options.findData(1 if action == "existing" else "manual"))
            buttons.button(QDialogButtonBox.StandardButton.Ok).click()

    timer = QTimer(window)
    timer.timeout.connect(interact)
    timer.start(1)
    window.show()

    def until(condition):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            app.processEvents()
            if condition():
                return
            sleep(0.005)
        raise AssertionError(f"Импорт не завершился: {seen}, {errors}")

    identify = "Тренер для отчёта"
    create = "Новая карточка"

    def run(paths, answers):
        responses.extend(answers)
        window.files.clear()
        window.add_paths(paths)
        window.begin_import()
        until(lambda: window.thread is None)
        assert not responses
        until(lambda: not leaks)

    try:
        until(lambda: window.result is not None and window.thread is None)
        first = report(tmp_path)
        run([first], [(identify, "default"), (create, "default")])
        assert "визиты 4" in window.import_status.toPlainText()

        batch = []
        for index in range(20):
            path = report(tmp_path, f"batch-{index}", ROWS.replace("10:00", f"10:{index + 1:02d}"))
            if index < 5:
                path.write_text(path.read_text().replace("ИВАНОВ   ИВАН Старший инструктор\n", ""), encoding="utf-8")
            batch.append(path)
        batch[3].write_text("повреждённый отчёт", encoding="utf-8")
        run(batch, [(identify, "existing"), (identify, "cancel"), (identify, "manual"), (create, "close"),
                    (identify, "existing")])
        assert "Файлы 20/20" in window.import_status.toPlainText()
        assert "ошибки 3" in window.import_status.toPlainText()

        # All successfully imported reports are duplicates, even those requiring manual identification before.
        already_imported = [first, batch[0], *batch[4:]]
        count = len(seen)
        run(already_imported, [])
        assert len(seen) == count
        assert "визиты 0" in window.import_status.toPlainText()
        assert f"Дубликаты {len(already_imported)}" in window.import_status.toPlainText()
        assert not errors
        with store.engine.connect() as connection:
            assert len(connection.scalars(select(imported_files.c.id)).all()) == 18
            assert set(connection.scalars(select(visits.c.trainer_id))) == {1}
            assert connection.scalars(select(trainers.c.name)).all() == ["Иванов Иван"]

        window.nav.setCurrentRow(6)
        file_tab = window.history.indexOf(window.imported.parentWidget())
        window.history.setCurrentIndex(file_tab)
        window.imported.selectRow(0)
        monkeypatch.setattr(window, "confirm", lambda _: True)
        window.remove_imported()
        until(lambda: window.thread is None)
        assert window.imported.source.rowCount() == 17
        assert list(window.backup_folder().glob("*.sqlite"))
        assert not errors
    finally:
        timer.stop()
        window.hide()


def test_import_decision_is_answered_once():
    from threading import Event

    from app.ui.widgets import ImportDecision

    class Receiver:
        def identify(self, report, path):
            calls.append(path)
            # A duplicate may arrive while Qt is processing events inside the dialog.
            Window.import_decision(self, report, path, request)
            return 7

    calls = []
    receiver = Receiver()
    request = ImportDecision(Event())
    Window.import_decision(receiver, None, "report.csv", request)
    Window.import_decision(receiver, None, "report.csv", request)
    assert request.response.result(timeout=0) == 7
    assert calls == ["report.csv"]

    cancelled = ImportDecision(Event())
    cancelled.cancelled.set()
    Window.import_decision(receiver, None, "cancelled.csv", cancelled)
    assert cancelled.response.result(timeout=0) is None
    assert calls == ["report.csv"]
