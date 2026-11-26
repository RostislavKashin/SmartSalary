from concurrent.futures import Future
from dataclasses import dataclass, field
from decimal import Decimal
from threading import Event

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QSortFilterProxyModel, Qt, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QBrush
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox,
                               QFormLayout, QLineEdit, QListWidget, QTableView, QVBoxLayout, QWidget)

from app.services.csv_parser import decimal
from app.services.payroll_service import money


@dataclass
class ImportDecision:
    cancelled: Event
    response: Future = field(default_factory=Future)
    shown: bool = False


class Worker(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(object, int)
    decision = Signal(object, object, object)
    finished = Signal()

    def __init__(self, job):
        super().__init__()
        self.job = job
        self.cancel = Event()

    def ask(self, report, path):
        request = ImportDecision(self.cancel)
        self.decision.emit(report, path, request)
        return request.response.result()

    @Slot()
    def run(self):
        try:
            self.done.emit(self.job(self))
        except ValueError as error:
            self.failed.emit(str(error))
        except Exception as error:
            import logging
            logging.getLogger(__name__).error("Background operation failed: %s", type(error).__name__)
            self.failed.emit("Не удалось завершить операцию. Проверьте файл и доступ к папке.")
        finally:
            self.finished.emit()


class TableModel(QAbstractTableModel):
    def __init__(self, columns, parent=None):
        super().__init__(parent)
        self.columns = columns
        self.rows = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.columns[section][1]

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        field, _, *format_type = self.columns[index.column()]
        value = row.get(field)
        fmt = format_type[0] if format_type else ""
        if role == Qt.UserRole:
            return float(Decimal(value)) if fmt == "%" and value is not None else value
        if role == Qt.DisplayRole:
            if fmt == "₽":
                return money(value)
            if fmt == "%" and value is not None:
                return f"{Decimal(value):f}".replace(".", ",") + " %"
            if isinstance(value, bool):
                return "Да" if value else "Нет"
            return str(value) if value is not None else "—"
        if role == Qt.ForegroundRole:
            if row.get("review"):
                return QBrush(QColor("#c86a25"))
            if row.get("manual_pay") is not None:
                return QBrush(QColor("#369c75"))
            if row.get("sunday"):
                return QBrush(QColor("#5989cd"))
            if row.get("pay") == 0:
                return QBrush(QColor("#778397"))

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()


class Grid(QTableView):
    def __init__(self, columns):
        super().__init__()
        self.source = TableModel(columns, self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.source)
        self.proxy.setSortRole(Qt.UserRole)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.setModel(self.proxy)
        self.setSortingEnabled(True)
        self.sortByColumn(-1, Qt.AscendingOrder)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setAlternatingRowColors(True)
        self.verticalHeader().hide()
        self.horizontalHeader().setStretchLastSection(True)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.proxy.rowCount():
            painter = QPainter(self.viewport())
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.drawText(self.viewport().rect(), Qt.AlignCenter, "Нет записей")

    def selected(self):
        return [self.source.rows[self.proxy.mapToSource(index).row()]
                for index in self.selectionModel().selectedRows()]


@dataclass(frozen=True)
class ComboSelection:
    data: object
    text: str
    index: int


def form_value(widget):
    if isinstance(widget, QComboBox):
        return ComboSelection(widget.currentData(), widget.currentText(), widget.currentIndex())
    if isinstance(widget, QLineEdit):
        return widget.text()
    if isinstance(widget, QDateEdit):
        return widget.date().toPython()
    if isinstance(widget, QCheckBox):
        return widget.isChecked()
    if isinstance(widget, QListWidget):
        return [(item.text(), item.data(Qt.UserRole)) for item in widget.selectedItems()]
    return None


def form(parent, title, fields):
    dialog = QDialog(parent)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    dialog.setWindowTitle(title)
    layout = QFormLayout(dialog)
    widgets = {}
    for name, value in fields:
        widget = value if isinstance(value, QWidget) else QLineEdit(str(value or ""))
        layout.addRow(name, widget)
        widgets[name] = widget
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addRow(buttons)
    try:
        # The dialog still owns its widgets here. Only plain values leave this function.
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return {name: form_value(widget) for name, widget in widgets.items()}
        return None
    finally:
        dialog.deleteLater()


def rate_value(value):
    result = decimal(value)
    if result is None or not 0 <= result <= 100:
        raise ValueError("Введите ставку от 0 до 100")
    return str(result)


def page():
    widget = QWidget()
    return widget, QVBoxLayout(widget)
