import platform
import sys
from pathlib import Path


root = Path(SPECPATH)
icon = root / "app/resources/payroll.png"
analysis = Analysis(
    [str(root / "main.py")],
    pathex=[str(root)],
    datas=[(str(root / "migrations"), "migrations"), (str(icon), "app/resources"),
           (str(root / "app/resources/fonts"), "app/resources/fonts")],
    hiddenimports=["sqlalchemy.dialects.sqlite.pysqlite", "alembic.ddl.sqlite"],
    excludes=["PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore", "PySide6.QtPdf"],
)
pyz = PYZ(analysis.pure)
options = dict(name="Smart Trainer Payroll", console=False, upx=False,
               target_arch=platform.machine() if sys.platform == "darwin" else None)
if sys.platform == "darwin":
    executable = EXE(pyz, analysis.scripts, [], exclude_binaries=True, **options)
    app = COLLECT(executable, analysis.binaries, analysis.datas, name=options["name"], upx=False)
    bundle = BUNDLE(app, name="Smart Trainer Payroll.app", icon=str(icon),
                    bundle_identifier="studio.smarttrainer.payroll", version="1.0.0",
                    info_plist={"NSHighResolutionCapable": True})
else:
    executable = EXE(pyz, analysis.scripts, analysis.binaries, analysis.datas, icon=str(icon), **options)
