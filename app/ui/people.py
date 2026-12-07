from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QInputDialog, QLabel, QListWidget, QListWidgetItem,
                               QTabWidget)
from sqlalchemy import select

from app.database.schema import (
    adjustments, approved_visits, client_rates, imported_files, payroll_periods,
    trainer_rates, trainers, visit_revisions, visits,
)
from app.database.store import audit, upsert
from app.services.csv_parser import cents, clean, decimal, key, parse_attendance
from app.services.import_service import create_trainer, resolve_review
from app.services.payroll_service import PERMANENT_CLIENT_RATE_DATE, money
from app.services.people_service import merge_trainers
from app.ui.widgets import Grid, form, page, rate_value


class People:
    def selected_staff(self):
        index = self.nav.currentRow()
        grid = self.grids[5 if index == 5 else 2]
        return grid.selected()

    def choose_staff(self, rows=None):
        if rows is None:
            rows = self.result["staff"]
        widget = QListWidget()
        widget.setSelectionMode(widget.SelectionMode.ExtendedSelection)
        widget.setMinimumSize(390, 240)
        for row in rows:
            option = QListWidgetItem(f'{row["name"]} · {row["id"]}', widget)
            option.setData(Qt.UserRole, row["id"])
        fields = form(self, "Выбор тренеров", [("Тренеры", widget)])
        return {identifier for _, identifier in fields["Тренеры"]} if fields else set()

    def identify(self, report, path):
        with self.store.engine.connect() as connection:
            staff = connection.execute(select(trainers).order_by(trainers.c.key)).mappings().all()
        options = QComboBox()
        staff = [trainer for trainer in staff if trainer["merged_into"] is None]
        if report.name:
            options.addItem(f"Создать: {report.name}", None)
        for trainer in staff:
            options.addItem(f'{trainer["name"]} · {trainer["id"]}', trainer["id"])
        options.addItem("Создать вручную", "manual")
        selected = form(self, "Тренер для отчёта", [(path.name, options)])
        if not selected:
            return None
        identifier = selected[path.name].data
        if isinstance(identifier, int):
            return identifier
        suggested = report.suggested_rate
        fields = form(self, "Новая карточка", [("Фамилия и имя", report.name), ("Должность", report.role),
                                               ("Основная ставка, %", str(suggested) if suggested is not None else "")])
        if fields:
            return (fields["Фамилия и имя"], fields["Должность"],
                    rate_value(fields["Основная ставка, %"]))

    def add_trainer(self):
        fields = form(self, "Новый тренер", [("Фамилия и имя", ""), ("Должность", ""), ("Основная ставка, %", "")])
        if fields:
            with self.store.engine.begin() as connection:
                create_trainer(connection, fields["Фамилия и имя"], fields["Должность"],
                               rate_value(fields["Основная ставка, %"]))
            self.refresh()

    def bulk_change(self, count, job):
        def apply(_):
            if count > 1:
                self.backup_now()
            with self.store.engine.begin() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                job(connection)
        self.task(apply)

    def archive(self):
        rows = self.selected_staff()
        if not rows:
            raise ValueError("Выберите тренеров")
        active = not all(row["active"] for row in rows)
        verb = "Восстановить" if active else "Архивировать"
        if self.confirm(f"{verb} выбранные карточки?"):
            ids = [row["id"] for row in rows]
            def apply(connection):
                connection.execute(trainers.update().where(trainers.c.id.in_(ids), trainers.c.merged_into.is_(None)).values(active=active))
                audit(connection, verb, trainers=ids)
            self.bulk_change(len(rows), apply)

    def merge(self):
        rows = self.selected_staff()
        if len(rows) != 2:
            raise ValueError("Выберите две карточки")
        names = [f'{row["name"]} · {row["id"]}' for row in rows]
        selected, ok = QInputDialog.getItem(self, "Объединение", "Карточка для сохранения", names, editable=False)
        if ok and self.confirm("Перенести занятия и настройки в выбранную карточку? При совпадении ставок сохранится ставка выбранной карточки."):
            target = names.index(selected)
            def apply(_):
                self.backup_now()
                merge_trainers(self.store, rows[1 - target]["id"], rows[target]["id"])
            self.task(apply)

    def set_main_rates(self, ids=None):
        from app.ui.window import date_entry
        ids = ids or [row["id"] for row in self.selected_staff()]
        if not ids:
            raise ValueError("Выберите тренеров")
        entry = date_entry(self.bounds()[0])
        fields = form(self, "Основная ставка", [("Действует с", entry), ("Ставка, %", "")])
        if fields:
            value = rate_value(fields["Ставка, %"])
            day = fields["Действует с"]
            def apply(connection):
                for identifier in ids:
                    upsert(connection, trainer_rates, ["trainer_id", "effective"], trainer_id=identifier, effective=day, rate=value)
                    audit(connection, "Основная ставка", trainer=identifier, effective=day.isoformat(), rate=value)
            self.bulk_change(len(ids), apply)

    def set_client_rates(self, ids=None, clear=False):
        ids = ids or [row["id"] for row in self.grids[3].selected()]
        if not ids:
            raise ValueError("Выберите клиентов")
        if clear:
            if not self.confirm("Сбросить индивидуальную ставку для выбранных клиентов?"):
                return
            value = None
        else:
            current = self.result["client_rates"].get(ids[0], "") if len(ids) == 1 else ""
            fields = form(self, "Постоянная ставка клиента", [("Ставка, %", current)])
            if fields is None:
                return
            value = rate_value(fields["Ставка, %"])

        def apply(connection):
            for identifier in ids:
                upsert(connection, client_rates, ["pair_id", "effective"], pair_id=identifier,
                       effective=PERMANENT_CLIENT_RATE_DATE, rate=value)
                audit(connection, "Постоянная ставка клиента", pair=identifier, rate=value)
        self.bulk_change(len(ids), apply)

    def rate_history(self, table, owner, identifier, layout):
        grid = Grid((("effective", "Действие ставки"), ("rate", "Ставка", "%")))
        layout.addWidget(grid)
        with self.store.engine.connect() as connection:
            rows = [dict(row) for row in connection.execute(
                select(table).where(owner == identifier).order_by(table.c.effective.desc())).mappings()]
        for row in rows:
            if row["effective"] == PERMANENT_CLIENT_RATE_DATE:
                row["effective"] = "Постоянно" if row["rate"] is not None else "Индивидуальная ставка сброшена"
            else:
                row["effective"] = row["effective"].isoformat()
        grid.source.replace(rows)
        return grid

    def client_history(self, grid=None, parent=None):
        row = self.chosen(grid or self.grids[3])
        dialog = QDialog(parent or self)
        dialog.setWindowTitle(f'История ставок · {row["client"]}')
        from PySide6.QtWidgets import QVBoxLayout
        self.rate_history(client_rates, client_rates.c.pair_id, row["id"], QVBoxLayout(dialog))
        dialog.resize(500, 360)
        dialog.exec()

    def edit_trainer(self, row):
        enabled = QCheckBox()
        enabled.setChecked(row["sunday_enabled"])
        fields = form(self, "Настройки тренера", [("Фамилия и имя", row["name"]), ("Должность", row["role"]),
                                                 ("Воскресная ставка включена", enabled),
                                                 ("Воскресная ставка, % (пусто — общая)", row["sunday_rate"])])
        if fields:
            name = clean(fields["Фамилия и имя"])
            if not name:
                raise ValueError("Введите имя тренера")
            rate = fields["Воскресная ставка, % (пусто — общая)"].strip()
            with self.store.engine.begin() as connection:
                connection.execute(trainers.update().where(trainers.c.id == row["id"]).values(
                    name=name, key=key(name), role=clean(fields["Должность"]),
                    sunday_enabled=fields["Воскресная ставка включена"], sunday_rate=rate_value(rate) if rate else None))
                audit(connection, "Карточка отредактирована", trainer=row["id"])
            self.refresh()

    def open_trainer(self):
        from app.ui.window import CLIENTS, PAYROLL, VISITS
        selected = self.selected_staff()
        if not selected:
            raise ValueError("Выберите тренера")
        identifier = selected[0]["id"]
        row = self.result["staff_by_id"][identifier]
        summary = next((s for s in self.result["summary"] if s["id"] == identifier), None)
        dialog = QDialog(self)
        dialog.setWindowTitle(row["name"])
        dialog.resize(1120, 670)
        from PySide6.QtWidgets import QVBoxLayout
        tabs = QTabWidget()
        QVBoxLayout(dialog).addWidget(tabs)
        def tab(label):
            widget, layout = page()
            tabs.addTab(widget, label)
            return layout
        def close_then(callback):
            dialog.accept()
            callback()
        general = tab("Общая информация")
        general.addWidget(QLabel(f'{row["name"]}\n{row["role"]}\n{"Активный" if row["active"] else "Архив"}'))
        if summary:
            general.addWidget(QLabel(f'Персональные: {summary["personal"]}  ·  Групповые: {summary["group"]}\n'
                                     f'Выручка: {money(summary["revenue"])} ₽  ·  Начислено: {money(summary["total"])} ₽'))
        self.actions(general, ("Редактировать", lambda: close_then(lambda: self.edit_trainer(row))))
        general.addStretch()
        grid = Grid(VISITS)
        tab("Тренировки").addWidget(grid)
        grid.source.replace([item for item in self.result["items"] if item["trainer_id"] == identifier])
        grid.doubleClicked.connect(lambda _: self.safe(lambda: close_then(lambda: self.edit_visit(grid))))
        client_tab = tab("Клиенты")
        clients_grid = Grid(CLIENTS)
        client_tab.addWidget(clients_grid)
        pairs = [pair for pair in self.result["pairs"] if pair["trainer_id"] == identifier]
        pair_ids = {pair["id"] for pair in pairs}
        clients_grid.source.replace([pair for pair in self.result["client_rows"] if pair["id"] in pair_ids])
        def modify_clients(clear):
            ids = [item["id"] for item in clients_grid.selected()]
            if not ids:
                raise ValueError("Выберите клиентов")
            close_then(lambda: self.set_client_rates(ids, clear))
        self.actions(client_tab, ("Установить ставки", lambda: modify_clients(False)), ("Сбросить ставки", lambda: modify_clients(True)),
                     ("История ставок", lambda: self.client_history(clients_grid, dialog)))
        rates_tab = tab("Процентные ставки")
        self.rate_history(trainer_rates, trainer_rates.c.trainer_id, identifier, rates_tab)
        self.actions(rates_tab, ("Изменить основную ставку", lambda: close_then(lambda: self.set_main_rates([identifier]))),
                     ("Настройки воскресенья", lambda: close_then(lambda: self.edit_trainer(row))))
        pay_grid = Grid(PAYROLL)
        tab("Заработная плата").addWidget(pay_grid)
        pay_grid.source.replace([summary] if summary else [])
        dialog.exec()

    def edit_visit(self, grid=None):
        item = self.chosen(grid or self.grids[4])
        with self.store.engine.connect() as connection:
            revisions = connection.execute(select(visit_revisions).where(visit_revisions.c.visit_id == item["id"])
                                           .order_by(visit_revisions.c.id.desc())).mappings().all()
        labels = []
        if revisions:
            history = QComboBox()
            for revision in revisions:
                old = revision["payload"]
                history.addItem(f'{old["when"]} · {money(old["amount"])} ₽ · {money(old["source_pay"])} ₽ · {old["description"]}')
            labels.append(("Предыдущие значения CSV", history))
        attendance_label = "Участников (пусто — по CSV)"
        if not item["personal"]:
            source_attendance = item.get("source_attendance")
            manual_attendance = item.get("manual_attendance")
            labels.append(("Участников по CSV", QLabel(str(source_attendance) if source_attendance is not None else "—")))
            labels.append((attendance_label, str(manual_attendance) if manual_attendance is not None else ""))
        fields = form(self, "Тренировка", [("Исходная расшифровка", QLabel(item["description"])), *labels,
                                           ("Ручное начисление, ₽ (пусто — по правилам)",
                                            money(item["manual_pay"]) if item["manual_pay"] is not None else ""),
                                           ("Комментарий", item["comment"])])
        if fields:
            value = decimal(fields["Ручное начисление, ₽ (пусто — по правилам)"])
            attendance = parse_attendance(fields.get(attendance_label, ""))
            comment = fields["Комментарий"]
            with self.store.engine.begin() as connection:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                if connection.scalar(select(approved_visits.c.id).where(approved_visits.c.visit_id == item["id"])):
                    raise ValueError("Сначала переоткройте утверждённый период")
                connection.execute(visits.update().where(visits.c.id == item["id"]).values(
                    manual_pay=cents(value) if value is not None else None, comment=comment, manual_attendance=attendance))
                audit(connection, "Корректировка занятия", visit=item["id"])
            self.refresh()

    def add_adjustment(self):
        from app.ui.window import combo, date_entry
        if not self.result["staff"]:
            raise ValueError("Сначала добавьте тренера")
        staff = QComboBox()
        for row in self.result["staff"]:
            staff.addItem(row["name"], row["id"])
        if selection := self.selected_staff():
            staff.setCurrentIndex(staff.findData(selection[0]["id"]))
        kind = combo("Премия", "Доплата", "Удержание", "Компенсация", "Другое")
        day = date_entry(self.bounds()[0])
        fields = form(self, "Корректировка зарплаты", [("Тренер", staff), ("Тип", kind), ("Дата", day),
                                                       ("Сумма, ₽", ""), ("Причина", ""), ("Комментарий", "")])
        if not fields:
            return
        value = decimal(fields["Сумма, ₽"])
        reason = fields["Причина"].strip()
        if value is None or not reason:
            raise ValueError("Укажите сумму и причину")
        adjustment_kind = fields["Тип"].text
        if adjustment_kind == "Удержание":
            value = -abs(value)
        effective = fields["Дата"]
        trainer_id = fields["Тренер"].data
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            approved = connection.scalar(select(payroll_periods.c.id).where(payroll_periods.c.start <= effective,
                payroll_periods.c.end >= effective, payroll_periods.c.status.in_(("Утверждено", "Выплачено"))))
            if approved:
                raise ValueError("Сначала переоткройте утверждённый период")
            connection.execute(adjustments.insert().values(trainer_id=trainer_id, day=effective, kind=adjustment_kind,
                amount=cents(value), reason=reason, comment=fields["Комментарий"]))
            audit(connection, "Корректировка зарплаты", trainer=trainer_id)
        self.refresh()

    def review(self):
        row = self.chosen(self.reviews)
        if row["status"] != "Ожидает проверки":
            raise ValueError("Совпадение уже проверено")
        candidates = QComboBox()
        with self.store.engine.connect() as connection:
            found = connection.execute(select(visits).join(imported_files).where(
                visits.c.identity == row["payload"]["identity"], imported_files.c.deleted_at.is_(None))).mappings().all()
        for item in found:
            candidates.addItem(f'{item["description"]} · {money(item["amount"])} ₽ · начислено {money(item["source_pay"])} ₽', item["id"])
        if (position := candidates.findData(row["visit_id"])) >= 0:
            candidates.setCurrentIndex(position)
        action = QComboBox()
        action.addItems(("Пропустить", "Обновить", "Добавить"))
        fields = form(self, "Проверка совпадения", [("Новая запись", QLabel(
            f'{row["description"]} · {money(row["amount"])} ₽ · начислено {money(row["payload"]["source_pay"])} ₽')),
            ("Существующая запись", candidates), ("Решение", action)])
        if fields and self.confirm("Сохранить решение по совпадению?"):
            target, operation = fields["Существующая запись"].data, fields["Решение"].text
            self.task(lambda _: resolve_review(self.store, row["id"], operation, target))

    def filter_dialog(self):
        if not self.result:
            return
        labels = {"trainer": "Тренеры", "client": "Клиенты", "kind": "Типы занятий", "location": "Локации", "weekday": "Дни недели",
                  "rate": "Ставки", "state": "Статус", "manual": "Корректировка", "source": "Источник импорта"}
        fields = []
        for name, title in labels.items():
            widget = QListWidget()
            widget.setMaximumHeight(68)
            widget.setMinimumWidth(420)
            widget.setSelectionMode(widget.SelectionMode.MultiSelection)
            values = sorted({self.filter_value(row, name) for row in self.result["items"]}, key=str.casefold)
            for value in values:
                item = QListWidgetItem(value, widget)
                item.setSelected(value in self.filters.get(name, set()))
            fields.append((title, widget))
        selected = form(self, "Фильтры журнала", fields)
        if selected:
            self.filters = {name: {text for text, _ in selected[title]} for name, title in labels.items()}
            self.render()

    def filter_value(self, row, name):
        if name == "manual":
            return "Да" if row["manual_pay"] is not None else "Нет"
        if name == "weekday":
            return ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")[
                datetime.fromisoformat(row["when"]).weekday()]
        if name == "rate" and row["rate"] is not None:
            return f'{decimal(row["rate"]):f}'.replace(".", ",") + " %"
        return str(row.get(name) or "—")

    def matches(self, row):
        return all(not values or self.filter_value(row, name) in values for name, values in self.filters.items())

    def reset_filters(self):
        self.filters.clear()
        self.search.clear()
        self.render()
