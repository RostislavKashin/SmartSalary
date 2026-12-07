from datetime import date
from pathlib import Path

from PySide6.QtCore import QDate, QSettings, QThread, QTimer, QUrl, Qt, Slot
from PySide6.QtGui import QColor, QDesktopServices, QPalette, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDateEdit, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListWidget, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)
from sqlalchemy import func, select

from app.database.schema import (
    client_rates, clients, exported_reports, import_batches, import_reviews, imported_files,
    trainer_clients, trainer_rates, trainers, visits,
)
from app.services.backup_service import backup, restore
from app.services.excel_service import export
from app.services.import_service import import_files, remove_imported_files
from app.services.payroll_service import (PERMANENT_CLIENT_RATE_DATE, calculate, change_status, get_period, money, month_period, run_payroll)
from app.ui.people import People
from app.ui.widgets import Grid, Worker, page, rate_value

NAMES = ("Главная", "Импорт отчётов", "Тренеры", "Клиенты", "Журнал тренировок",
         "Заработная плата", "История отчётов", "Настройки")
TRAINERS = (("name", "Тренер"), ("role", "Должность"), ("rate", "Основная", "%"), ("sunday_rate", "Воскресная", "%"),
            ("count", "Всего"), ("personal", "Персональные"), ("group", "Групповые"),
            ("revenue", "Выручка", "₽"), ("total", "Зарплата", "₽"), ("active", "Активный"))
CLIENTS = (("client", "Клиент"), ("trainer", "Тренер"), ("count", "Занятия"), ("last", "Последняя стоимость", "₽"),
           ("revenue", "Выручка", "₽"), ("client_rate", "Ставка клиента", "%"), ("pay", "Начислено", "₽"))
VISITS = (("day", "Дата"), ("time", "Время"), ("trainer", "Тренер"), ("client", "Клиент"), ("location", "Локация"),
          ("kind", "Тип"), ("attendance", "Участников"), ("amount", "Стоимость", "₽"), ("source_rate", "Исх. ставка", "%"),
          ("source_pay", "Исх. начисление", "₽"), ("rate", "Ставка", "%"), ("pay", "Начисление", "₽"),
          ("difference", "Разница", "₽"), ("reason", "Основание"), ("state", "Статус"), ("comment", "Комментарий"),
          ("source", "Файл"))
PAYROLL = (("name", "Тренер"), ("rate", "Ставка", "%"), ("personal", "Персональные"), ("group", "Групповые"),
           ("sundays", "Воскресные"), ("revenue", "Выручка", "₽"), ("personal_pay", "Персональные, ₽", "₽"),
           ("group_pay", "Групповые, ₽", "₽"), ("bonuses", "Премии", "₽"), ("deductions", "Удержания", "₽"),
           ("corrections", "Корректировки", "₽"), ("total", "Зарплата", "₽"), ("state", "Статус"))


def date_entry(value):
    widget = QDateEdit(QDate(value.year, value.month, value.day))
    widget.setDisplayFormat("dd.MM.yyyy")
    widget.setCalendarPopup(True)
    return widget


def combo(*options):
    widget = QComboBox()
    widget.addItems(options)
    return widget


class Window(QMainWindow, People):
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.settings = QSettings()
        self.thread = None
        self.worker = None
        self.result = None
        self.pending = True
        self.filters = {}
        self.setWindowTitle("Smart Trainer Payroll")
        self.resize(1440, 875)
        self.setMinimumSize(900, 640)
        self.setAcceptDrops(True)
        root = QWidget()
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        left = QWidget()
        left.setObjectName("sidebar")
        left.setFixedWidth(210)
        rail = QVBoxLayout(left)
        rail.setContentsMargins(14, 23, 14, 16)
        brand = QLabel("Smart Trainer\nPayroll")
        brand.setObjectName("brand")
        rail.addWidget(brand)
        self.nav = QListWidget()
        self.nav.addItems(NAMES)
        rail.addWidget(self.nav)
        outer.addWidget(left)
        body = QVBoxLayout()
        body.setContentsMargins(22, 14, 22, 14)
        outer.addLayout(body, 1)
        top = QHBoxLayout()
        body.addLayout(top)
        self.title = QLabel(NAMES[0])
        self.title.setObjectName("heading")
        top.addWidget(self.title, 1)
        self.mode = combo("С 1 по 15", "С 16 по конец месяца", "Месяц", "Произвольный")
        today = date.today()
        self.mode.setCurrentIndex(0 if today.day < 16 else 1)
        start, end = month_period(today.year, today.month, self.mode.currentIndex() + 1)
        self.start, self.end = date_entry(start), date_entry(end)
        self.start.setToolTip("Для стандартного периода выберите месяц и год в календаре")
        self.mode.setToolTip("Первая или вторая половина месяца, весь месяц или произвольный интервал")
        self.search = QLineEdit(placeholderText="Поиск по тренеру или клиенту")
        self.search.setToolTip("Ctrl+F или ⌘F · поиск по видимым столбцам")
        top.addWidget(self.mode)
        top.addWidget(self.start)
        top.addWidget(self.end)
        top.addWidget(self.search)
        self.theme_button = QPushButton("Тема")
        self.theme_button.clicked.connect(self.toggle_theme)
        top.addWidget(self.theme_button)
        self.stack = QStackedWidget()
        body.addWidget(self.stack, 1)
        self.build()
        self.nav.currentRowChanged.connect(self.navigate)
        self.nav.setCurrentRow(0)
        self.mode.currentIndexChanged.connect(self.update_dates)
        self.start.dateChanged.connect(self.update_dates)
        self.end.dateChanged.connect(self.refresh)
        self.search.textChanged.connect(self.filter_rows)
        QShortcut(QKeySequence("F11"), self, activated=self.fullscreen)
        QShortcut(QKeySequence.Find, self, activated=self.search.setFocus)
        if geometry := self.settings.value("geometry"):
            self.restoreGeometry(geometry)
        self.theme(self.settings.value("dark", False, type=bool))
        QTimer.singleShot(0, self.initialize)

    def initialize(self):
        if self.store.setting("client_first") is None:
            value, accepted = QInputDialog.getItem(self, "Первоначальная настройка", "Приоритет ставок с датой",
                                                   ["Воскресная ставка", "Ставка клиента с датой"], 0, False)
            if accepted:
                self.store.set_setting("client_first", value.startswith("Ставка клиента"))
        self.end.setEnabled(self.mode.currentIndex() == 3)
        if self.store.setting("auto_backup", True):
            self.task(lambda _: self.backup_now())
        else:
            self.refresh()

    def actions(self, layout, *entries):
        line = QHBoxLayout()
        for name, callback in entries:
            button = QPushButton(name)
            button.clicked.connect(lambda checked=False, cb=callback: self.safe(cb))
            line.addWidget(button)
        line.addStretch(1)
        layout.addLayout(line)

    def safe(self, callback):
        try:
            callback()
        except (ValueError, ArithmeticError) as error:
            self.error(str(error))
        except Exception as error:
            import logging
            logging.error("UI operation failed: %s", type(error).__name__)
            self.error("Операция не выполнена. Проверьте введённые данные и доступ к файлам.")

    def error(self, message):
        QMessageBox.warning(self, self.windowTitle(), message)

    def confirm(self, message):
        return QMessageBox.question(self, self.windowTitle(), message, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) == QMessageBox.Yes

    def build(self):
        for _ in NAMES:
            widget, layout = page()
            layout.setContentsMargins(0, 14, 0, 0)
            self.stack.addWidget(widget)
        dash = self.stack.widget(0).layout()
        self.metrics = QLabel("Загрузка данных…")
        self.metrics.setObjectName("metrics")
        dash.addWidget(self.metrics)
        self.actions(dash, ("Загрузить отчёты", lambda: self.nav.setCurrentRow(1)), ("Рассчитать", self.payroll),
                     ("Выгрузить отчёт", self.export_dialog), ("Тренеры", lambda: self.nav.setCurrentRow(2)))
        self.charts = QTabWidget()
        dash.addWidget(self.charts, 1)
        imp = self.stack.widget(1).layout()
        self.actions(imp, ("Добавить файлы", self.choose_files), ("Добавить папку", self.choose_folder),
                     ("Удалить из списка", self.remove_files), ("Импортировать", self.begin_import),
                     ("Отменить", self.cancel_import))
        self.files = QListWidget()
        self.files.setSelectionMode(self.files.SelectionMode.ExtendedSelection)
        imp.addWidget(QLabel("Перетащите CSV-файлы или папку в окно приложения."))
        imp.addWidget(self.files, 3)
        self.progress = QProgressBar()
        imp.addWidget(self.progress)
        self.import_status = QPlainTextEdit(readOnly=True)
        imp.addWidget(self.import_status, 1)
        self.reviews = Grid((("name", "Тренер"), ("when", "Дата"), ("description", "Из CSV"), ("amount", "Стоимость", "₽"),
                             ("status", "Статус"), ("source", "Файл")))
        imp.addWidget(self.reviews, 2)
        self.actions(imp, ("Проверить совпадение", self.review))
        self.grids = {}
        entries = (
            (2, TRAINERS, (("Добавить", self.add_trainer), ("Открыть карточку", self.open_trainer),
                           ("Изменить ставки", self.set_main_rates), ("Архив / восстановление", self.archive),
                           ("Объединить карточки", self.merge))),
            (3, CLIENTS, (("Изменить процент", self.set_client_rates), ("Сбросить ставки", lambda: self.set_client_rates(clear=True)),
                          ("История ставок", self.client_history))),
            (4, VISITS, (("Фильтры", self.filter_dialog), ("Сбросить фильтры", self.reset_filters),
                         ("Открыть запись", self.edit_visit))),
            (5, PAYROLL, (("Рассчитать / пересчитать", self.payroll), ("Проверить", self.check_payroll),
                          ("Добавить корректировку", self.add_adjustment),
                          ("Выгрузить отчёт", self.export_dialog), ("Карточка тренера", self.open_trainer))),
        )
        for index, columns, buttons in entries:
            layout = self.stack.widget(index).layout()
            self.actions(layout, *buttons)
            grid = self.grids[index] = Grid(columns)
            layout.addWidget(grid, 1)
            if index == 3:
                grid.doubleClicked.connect(lambda _: self.safe(self.set_client_rates))
            if index in (2, 4, 5):
                grid.doubleClicked.connect(lambda _, i=index: self.safe(self.edit_visit if i == 4 else self.open_trainer))
            grid.setContextMenuPolicy(Qt.ActionsContextMenu)
            from PySide6.QtGui import QAction
            for label, cb in buttons:
                action = QAction(label, grid)
                action.triggered.connect(lambda checked=False, fn=cb: self.safe(fn))
                grid.addAction(action)
        self.pay_label = QLabel()
        payroll_layout = self.stack.widget(5).layout()
        payroll_layout.addWidget(self.pay_label)
        self.reopen_button = QPushButton("Переоткрыть период")
        self.reopen_button.hide()
        self.reopen_button.clicked.connect(lambda: self.safe(self.reopen))
        payroll_layout.addWidget(self.reopen_button, alignment=Qt.AlignLeft)
        history = self.stack.widget(6).layout()
        self.history = QTabWidget()
        history.addWidget(self.history, 1)
        exports_page, exports_layout = page()
        self.exports = Grid((("created", "Дата"), ("path", "Файл")))
        self.exports.doubleClicked.connect(lambda _: self.safe(self.open_export))
        exports_layout.addWidget(self.exports, 1)
        self.actions(exports_layout, ("Открыть файл", self.open_export))
        self.history.addTab(exports_page, "Выгрузки")

        import_page, import_layout = page()
        self.batches = Grid((("created", "Дата"), ("files", "Файлы"), ("trainers", "Тренеры"),
                             ("visits", "Визиты"), ("duplicates", "Дубликаты"), ("errors", "Ошибки"),
                             ("reviews", "К проверке"), ("cancelled", "Отменён")))
        self.batches.doubleClicked.connect(lambda _: self.safe(self.batch_detail))
        import_layout.addWidget(QLabel("Операции импорта"))
        import_layout.addWidget(self.batches, 1)
        self.imported = Grid((("name", "Файл CSV"), ("created", "Дата импорта"), ("visit_count", "Визиты")))
        import_layout.addWidget(QLabel("Импортированные CSV"))
        import_layout.addWidget(self.imported, 1)
        self.actions(import_layout, ("Удалить выбранные файлы из базы", self.remove_imported))
        self.history.addTab(import_page, "Импорт")
        prefs = self.stack.widget(7).layout()
        self.actions(prefs, ("Правила ставок", self.edit_settings))
        self.actions(prefs, ("Параметры копирования", self.backup_settings), ("Создать копию", self.manual_backup),
                     ("Восстановить копию", self.restore_backup))
        self.config_label = QLabel()
        prefs.addWidget(self.config_label)
        prefs.addStretch()

    def navigate(self, index):
        if index >= 0:
            self.stack.setCurrentIndex(index)
            self.title.setText(NAMES[index])
            if index == 0 and self.result:
                self.dashboard()

    def update_dates(self, *_):
        part = self.mode.currentIndex() + 1
        self.end.setEnabled(part == 4)
        if part < 4:
            day = self.start.date().toPython()
            start, end = month_period(day.year, day.month, part)
            for widget, value in ((self.start, start), (self.end, end)):
                widget.blockSignals(True)
                widget.setDate(QDate(value.year, value.month, value.day))
                widget.blockSignals(False)
        self.refresh()

    def bounds(self):
        return self.start.date().toPython(), self.end.date().toPython()

    def refresh(self, *_):
        self.pending = True
        if self.thread is not None:
            return
        self.pending = False
        start, end = self.bounds()
        if start > end:
            self.statusBar().showMessage("Дата окончания раньше даты начала")
            return

        def load(_):
            with self.store.engine.connect() as connection:
                result = calculate(connection, start, end)
                result["default_sunday_rate"] = self.store.setting("sunday_rate", "50")
                result["staff"] = [dict(row) for row in connection.execute(select(trainers).order_by(trainers.c.key)).mappings()]
                rates = connection.execute(select(trainer_rates).where(trainer_rates.c.effective <= end)
                                           .order_by(trainer_rates.c.effective)).mappings()
                result["staff_rates"] = {row["trainer_id"]: row["rate"] for row in rates}
                pairs = select(trainer_clients.c.id, trainer_clients.c.trainer_id, trainer_clients.c.client_id, trainers.c.name.label("trainer"),
                               clients.c.name.label("client")).join(trainers).join(clients).where(trainers.c.merged_into.is_(None))
                result["pairs"] = [dict(row) for row in connection.execute(pairs).mappings()]
                rates = connection.execute(select(client_rates).where((client_rates.c.effective <= end) |
                                                                     (client_rates.c.effective == PERMANENT_CLIENT_RATE_DATE))
                                           .order_by(client_rates.c.effective)).mappings()
                result["client_rates"] = {row["pair_id"]: row["rate"] for row in rates}
                result["exports"] = [dict(row) for row in connection.execute(
                    select(exported_reports).order_by(exported_reports.c.id.desc())).mappings()]
                result["batches"] = [dict(row, **(row["summary"] or {})) for row in connection.execute(
                    select(import_batches).order_by(import_batches.c.id.desc())).mappings()]
                files = (select(imported_files.c.id, imported_files.c.name, import_batches.c.created,
                                func.count(visits.c.id).label("visit_count"))
                         .join(import_batches, imported_files.c.batch_id == import_batches.c.id)
                         .outerjoin(visits, visits.c.file_id == imported_files.c.id)
                         .where(imported_files.c.deleted_at.is_(None))
                         .group_by(imported_files.c.id).order_by(imported_files.c.id.desc()))
                result["imported"] = [dict(row) for row in connection.execute(files).mappings()]
                reviews = select(import_reviews, trainers.c.name, imported_files.c.name.label("source")).join(
                    trainers, trainers.c.id == import_reviews.c.trainer_id).join(imported_files).where(imported_files.c.deleted_at.is_(None))
                result["reviews"] = [dict(row, **{field: row["payload"].get(field) for field in ("when", "description", "amount")})
                                     for row in connection.execute(reviews).mappings()]
            self.prepare(result)
            return result

        self.task(load, self.loaded, refresh=False)

    def loaded(self, result):
        self.result = result
        self.render()

    @staticmethod
    def prepare(result):
        summary = {row["id"]: row for row in result["summary"]}
        result["trainer_rows"] = []
        for trainer in result["staff"]:
            row = dict(trainer, personal=0, group=0, revenue=0, total=0, rate=result["staff_rates"].get(trainer["id"]))
            row.update(summary.get(trainer["id"], {}))
            row["active"] = trainer["active"]
            row["count"] = row["personal"] + row["group"]
            if not trainer["sunday_enabled"]:
                row["sunday_rate"] = None
            elif row["sunday_rate"] is None:
                row["sunday_rate"] = result["default_sunday_rate"]
            result["trainer_rows"].append(row)
        pairs = {row["id"]: dict(row, count=0, last=None, revenue=0, pay=0, client_rate=result["client_rates"].get(row["id"]))
                 for row in result["pairs"]}
        for item in result["items"]:
            item["day"], item["time"] = item["when"].split()
            item["difference"] = item["pay"] - item["source_pay"]
            item["state"] = "Требует проверки" if item["review"] else "Начислено" if item["pay"] else "Без начисления"
            pair = pairs.get(item["pair_id"])
            if pair is not None:
                pair["count"] += 1
                pair["last"] = item["amount"]
                pair["revenue"] += item["amount"] or 0
                pair["pay"] += item["pay"]
        result["client_rows"] = sorted(pairs.values(), key=lambda row: row["client"].casefold())
        result["staff_by_id"] = {row["id"]: row for row in result["staff"]}

    def render(self):
        if not self.result:
            return
        result = self.result
        for row in result["summary"]:
            row["state"] = result["status"]
        self.grids[2].source.replace(result["trainer_rows"])
        self.grids[3].source.replace(result["client_rows"])
        self.grids[4].source.replace([item for item in result["items"] if self.matches(item)])
        self.grids[5].source.replace(result["summary"])
        self.exports.source.replace(result["exports"])
        self.batches.source.replace(result["batches"])
        self.imported.source.replace(result["imported"])
        self.reviews.source.replace(result["reviews"])
        self.filter_rows()
        total = sum(row["total"] for row in result["summary"])
        self.reopen_button.setVisible(result["status"] in ("Утверждено", "Выплачено"))
        self.pay_label.setText(f'{result["status"]}   ·   Всего к выплате   {money(total)} ₽')
        self.config_label.setText(f'Воскресная ставка   {self.store.setting("sunday_rate", "50")} %\n'
                                  f'Приоритет   {"ставка клиента" if self.store.setting("client_first") else "воскресная ставка"}\n'
                                  f'Резервные копии   {self.backup_folder()}')
        if self.nav.currentRow() == 0:
            self.dashboard()

    def filter_rows(self):
        text = self.search.text().strip()
        for grid in self.grids.values():
            grid.proxy.setFilterFixedString(text)

    def task(self, job, done=None, refresh=True, importer=False):
        if self.thread is not None:
            self.statusBar().showMessage("Дождитесь завершения текущей операции")
            return
        thread = self.thread = QThread(self)
        worker = self.worker = Worker(job)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self.task_done)
        worker.failed.connect(self.error)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self.task_finished)
        thread.finished.connect(thread.deleteLater)
        self.done_callback = done
        self.refresh_after = refresh
        self.importing = importer
        if importer:
            worker.progress.connect(self.import_progress)
            worker.decision.connect(self.import_decision, Qt.ConnectionType.QueuedConnection)
        self.statusBar().showMessage("Выполняется операция…")
        thread.start()

    @Slot(object)
    def task_done(self, value):
        if self.done_callback:
            self.safe(lambda: self.done_callback(value))

    @Slot()
    def task_finished(self):
        self.thread = self.worker = None
        self.statusBar().showMessage("Готово", 4000)
        if self.refresh_after or self.pending:
            self.refresh()

    def closeEvent(self, event):
        if self.thread is not None:
            self.statusBar().showMessage("Дождитесь завершения текущей операции")
            event.ignore()
        else:
            self.settings.setValue("geometry", self.saveGeometry())
            super().closeEvent(event)

    def fullscreen(self):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def toggle_theme(self):
        self.theme(not self.settings.value("dark", False, type=bool))
        if self.result and self.nav.currentRow() == 0:
            self.dashboard()

    def theme(self, dark):
        self.settings.setValue("dark", dark)
        base, panel, ink, border = ("#141b26", "#1e2938", "#e2eaf5", "#344154") if dark else (
            "#f3f6fa", "#ffffff", "#21354c", "#d8e2ee")
        palette = QPalette()
        for role, value in ((QPalette.Window, base), (QPalette.WindowText, ink), (QPalette.Base, panel),
                            (QPalette.AlternateBase, base), (QPalette.Text, ink), (QPalette.Button, panel),
                            (QPalette.ButtonText, ink), (QPalette.Highlight, "#2676bb"), (QPalette.HighlightedText, "#ffffff")):
            palette.setColor(role, QColor(value))
        QApplication.instance().setPalette(palette)
        QApplication.instance().setStyleSheet(f"""
            QWidget {{ font-size: 13px; }}
            #sidebar {{ background: #182b42; }}
            #brand {{ color: white; font-size: 23px; font-weight: 700; padding: 5px 10px 20px; }}
            #sidebar QListWidget {{ background: transparent; color: #d6e4f5; border: 0; }}
            #sidebar QListWidget::item {{ padding: 10px; margin-bottom: 3px; border-radius: 5px; }}
            #sidebar QListWidget::item:selected {{ background: #2a5078; color: white; }}
            #heading {{ font-size: 24px; font-weight: 700; }}
            #metrics {{ background: {panel}; border: 1px solid {border}; border-radius: 8px; padding: 18px; font-size: 15px; }}
            QTableView {{ border: 1px solid {border}; gridline-color: {border}; }}
            QHeaderView::section {{ background: {base}; color: {ink}; padding: 7px; border: 1px solid {border}; }}
            QPushButton, QLineEdit, QComboBox, QDateEdit {{ padding: 6px 9px; border: 1px solid {border}; border-radius: 5px; background: {panel}; }}
            QPushButton:hover {{ border-color: #478dd0; }}
        """)

    def add_paths(self, paths):
        current = {self.files.item(i).text() for i in range(self.files.count())}
        for entry in paths:
            path = Path(entry)
            files = sorted(path.iterdir()) if path.is_dir() else [path]
            for file in files:
                if file.is_file() and file.suffix.casefold() == ".csv" and str(file.resolve()) not in current:
                    self.files.addItem(str(file.resolve()))
                    current.add(str(file.resolve()))

    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "CSV-отчёты", filter="CSV (*.csv *.CSV)")
        self.add_paths(paths)

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Папка отчётов")
        if path:
            self.add_paths([path])

    def remove_files(self):
        for item in self.files.selectedItems():
            self.files.takeItem(self.files.row(item))

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.nav.setCurrentRow(1)
        self.safe(lambda: self.add_paths([url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]))
        event.acceptProposedAction()

    def begin_import(self):
        paths = [Path(self.files.item(i).text()) for i in range(self.files.count())]
        if not paths:
            raise ValueError("Добавьте отчёты в список")
        self.progress.setRange(0, len(paths))
        self.progress.setValue(0)
        self.task(lambda worker: import_files(self.store, paths, worker.ask, worker.progress.emit, worker.cancel.is_set),
                  self.import_finished, importer=True)

    def import_finished(self, result):
        summary, messages = result
        self.import_progress(summary, self.progress.maximum())
        self.import_status.appendPlainText("Импорт отменён." if summary.files < self.progress.maximum() else "Импорт завершён.")
        if messages:
            self.import_status.appendPlainText("\n".join(messages))

    def cancel_import(self):
        if self.worker and self.importing:
            self.worker.cancel.set()

    @Slot(object, int)
    def import_progress(self, summary, count):
        self.progress.setValue(summary.files)
        self.import_status.setPlainText(
            f"Файлы {summary.files}/{count} · тренеры {summary.trainers} · визиты {summary.visits}\n"
            f"Дубликаты {summary.duplicates} · ошибки {summary.errors} · совпадения для проверки {summary.reviews}")

    @Slot(object, object, object)
    def import_decision(self, report, path, request):
        # The same queued request can only claim one dialog, even in its nested event loop.
        if request.shown:
            return
        request.shown = True
        response = None
        try:
            if not request.cancelled.is_set():
                response = self.identify(report, path)
        except (ValueError, ArithmeticError) as error:
            self.error(str(error))
        finally:
            request.response.set_result(response)

    def payroll(self):
        start, end = self.bounds()
        self.task(lambda _: run_payroll(self.store, start, end))

    def check_payroll(self):
        self.filters = {"state": {"Требует проверки"}}
        self.nav.setCurrentRow(4)
        self.render()

    def export_dialog(self, result=None):
        chosen = result or self.result
        if not chosen:
            raise ValueError("Дождитесь загрузки ведомости")
        mode, accepted = QInputDialog.getItem(self, "Экспорт", "Вариант", (
            "Общая ведомость", "Общий файл для выбранных тренеров", "Отдельные файлы для выбранных тренеров"), 0, False)
        if not accepted:
            return
        selected = None
        if mode != "Общая ведомость":
            selected = self.choose_staff(chosen["summary"])
            if not selected:
                return
        omitted = sum(count for identifier, count in chosen.get("unapproved_visits", {}).items()
                      if selected is None or identifier in selected)
        if omitted and not self.confirm(
            f"В этом периоде есть визиты вне утверждённой ведомости ({omitted}).\n"
            "Чтобы включить их, переоткройте период и пересчитайте ведомость. Экспортировать сохранённую ведомость?"
        ):
            return
        format_label, accepted = QInputDialog.getItem(self, "Экспорт", "Формат", ("Excel", "PDF"), 0, False)
        if not accepted:
            return
        folder = QFileDialog.getExistingDirectory(self, "Папка для отчётов")
        if folder:
            self.task(lambda _: export(
                self.store, chosen, folder, selected, mode.startswith("Отдельные"),
                file_format="pdf" if format_label == "PDF" else "xlsx",
            ), self.export_done)

    def export_done(self, paths):
        if paths and self.confirm(f"Сохранено файлов: {len(paths)}. Открыть {'файл' if len(paths) == 1 else 'папку'}?"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(paths[0] if len(paths) == 1 else paths[0].parent)))

    def chosen(self, grid):
        rows = grid.selected()
        if not rows:
            raise ValueError("Выберите строку в таблице")
        return rows[0]

    def reopen(self):
        with self.store.engine.connect() as connection:
            period = get_period(connection, *self.bounds())
        if period is None or period["status"] not in ("Утверждено", "Выплачено"):
            raise ValueError("Выберите даты закрытого периода")
        if self.confirm("Переоткрыть период для редактирования?"):
            reason, accepted = QInputDialog.getText(self, "Переоткрытие периода", "Причина")
            if accepted:
                self.task(lambda _: change_status(self.store, period["id"], "Черновик", reason))

    def remove_imported(self):
        rows = self.imported.selected()
        if not rows:
            raise ValueError("Выберите файлы CSV")
        count = sum(row["visit_count"] for row in rows)
        if not self.confirm(f"Удалить из базы файлы ({len(rows)}) и связанные визиты ({count})?\n"
                            "Исходные CSV на диске останутся доступны."):
            return
        identifiers = [row["id"] for row in rows]

        def remove(_):
            self.backup_now()
            remove_imported_files(self.store, identifiers)

        self.task(remove)

    def batch_detail(self):
        row = self.chosen(self.batches)
        messages = row.get("messages", [])
        box = QMessageBox(QMessageBox.Information, "Результаты импорта",
                          f'Обработано файлов: {row.get("files", 0)}. Импортировано визитов: {row.get("visits", 0)}.',
                          parent=self)
        if messages:
            box.setDetailedText("\n".join(messages))
        box.exec()

    def open_export(self):
        row = self.chosen(self.exports)
        if not Path(row["path"]).is_file():
            raise ValueError("Файл перемещён или удалён")
        QDesktopServices.openUrl(QUrl.fromLocalFile(row["path"]))

    def backup_folder(self):
        return Path(self.store.setting("backup_folder", str(self.store.path.parent / "backups")))

    def backup_now(self):
        return backup(self.store, self.backup_folder(), self.store.setting("backup_keep", 10))

    def manual_backup(self):
        self.task(lambda _: self.backup_now(), lambda path: QMessageBox.information(self, "Резервная копия", str(path)))

    def restore_backup(self):
        source, _ = QFileDialog.getOpenFileName(self, "Резервная копия", str(self.backup_folder()), "SQLite (*.sqlite *.db)")
        if source and self.confirm("Заменить текущие данные выбранной копией? Текущая база будет предварительно сохранена."):
            self.task(lambda _: restore(self.store, source, self.backup_folder()))

    def backup_settings(self):
        folder = QFileDialog.getExistingDirectory(self, "Папка резервных копий")
        if not folder:
            return
        keep, ok = QInputDialog.getInt(self, "Резервное копирование", "Количество копий", self.store.setting("backup_keep", 10), 1, 365)
        if ok:
            self.store.set_setting("backup_folder", folder)
            self.store.set_setting("backup_keep", keep)
            self.store.set_setting("auto_backup", self.confirm("Создавать копию автоматически при запуске?"))
            self.render()

    def edit_settings(self):
        from app.ui.widgets import form
        options = combo("Воскресная ставка", "Ставка клиента с датой")
        options.setCurrentIndex(int(self.store.setting("client_first", False)))
        group = QCheckBox()
        group.setChecked(self.store.setting("group_sunday", False))
        fields = form(self, "Правила расчёта", [("Воскресная ставка, %", self.store.setting("sunday_rate", "50")),
                                                ("Приоритет", options), ("Воскресная ставка для групп", group)])
        if fields:
            self.store.set_setting("sunday_rate", rate_value(fields["Воскресная ставка, %"]))
            self.store.set_setting("client_first", fields["Приоритет"].index == 1)
            self.store.set_setting("group_sunday", fields["Воскресная ставка для групп"])
            self.refresh()

    def dashboard(self):
        from PySide6.QtCharts import QBarCategoryAxis, QBarSeries, QBarSet, QChart, QChartView, QPieSeries, QValueAxis
        from PySide6.QtGui import QPainter
        result = self.result
        staff = result["summary"]
        items = result["items"]
        def total(field):
            return sum(row[field] for row in staff)
        self.metrics.setText(
            f"Активные тренеры   {sum(t['active'] for t in result['staff'])}     Клиенты   {len({p['client_id'] for p in result['client_rows'] if p['count']})}"
            f"     Тренировки   {len(items)}     Воскресные   {total('sundays')}     К проверке   {total('review')}\n"
            f"Выручка   {money(total('revenue'))} ₽     Зарплата   {money(total('total'))} ₽\n"
            f"Персональные начисления   {money(total('personal_pay'))} ₽     Групповые   {money(total('group_pay'))} ₽")
        active_tab = self.charts.currentIndex()
        while self.charts.count():
            child = self.charts.widget(0)
            self.charts.removeTab(0)
            child.deleteLater()
        def show(label, series, categories=None):
            chart = QChart()
            if self.settings.value("dark", False, type=bool):
                chart.setTheme(QChart.ChartThemeDark)
            chart.addSeries(series)
            chart.legend().setVisible(categories is None)
            if categories:
                axis = QBarCategoryAxis()
                axis.append(categories)
                axis.setLabelsAngle(-45)
                chart.addAxis(axis, Qt.AlignBottom)
                series.attachAxis(axis)
                values = QValueAxis()
                chart.addAxis(values, Qt.AlignLeft)
                series.attachAxis(values)
                data = [series.barSets()[0].at(i) for i in range(len(categories))]
                values.setRange(min(0, *data), max(1, *data))
            view = QChartView(chart)
            view.setRenderHint(QPainter.Antialiasing)
            self.charts.addTab(view, label)
        def bars(label, mapping):
            series = QBarSeries()
            values = QBarSet(label)
            if mapping:
                values.append([value / 100 for value in mapping.values()])
            series.append(values)
            show(label, series, list(mapping))
        bars("Зарплата", {row["name"]: row["total"] for row in staff})
        bars("Выручка", {row["name"]: row["revenue"] for row in staff})
        pie = QPieSeries()
        pie.append("Персональные", total("personal"))
        pie.append("Групповые", total("group"))
        show("Тренировки", pie)
        self.charts.setCurrentIndex(max(0, active_tab))
