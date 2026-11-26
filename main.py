import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QLocale, QStandardPaths, QTranslator
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from app.database.store import Store
from app.ui.window import Window


def main():
    app = QApplication(sys.argv)
    app.setOrganizationName("Smart Trainer Studio")
    app.setApplicationName("Smart Trainer Payroll")
    app.setStyle("Fusion")
    QLocale.setDefault(QLocale("ru_RU"))
    translator = QTranslator(app)
    if translator.load("qtbase_ru", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    app.setWindowIcon(QIcon(str(Path(__file__).with_name("app") / "resources" / "payroll.png")))
    folder = Path(QStandardPaths.writableLocation(QStandardPaths.AppDataLocation))
    try:
        folder.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[RotatingFileHandler(folder / "application.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")],
        )
        window = Window(Store(folder / "payroll.sqlite"))
    except Exception as error:
        logging.error("Startup failed: %s", type(error).__name__)
        QMessageBox.critical(None, app.applicationName(), "Не удалось открыть базу приложения.")
        return 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
