# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata


project = Path(SPECPATH).resolve()

# PyWebView's JavaScript bridge and smaller native runtimes are loaded at runtime.
# Keep the user state and application static files in the installation root.
data = (
    collect_data_files("webview", subdir="js")
    + collect_data_files("faster_whisper", subdir="assets")
    + copy_metadata("pywebview")
)
binaries = (
    collect_dynamic_libs("ctranslate2")
    + collect_dynamic_libs("vosk")
    + collect_dynamic_libs("webview")
)
analysis = Analysis(
    [str(project / "desktop_app.py")],
    pathex=[str(project)],
    binaries=binaries,
    datas=data,
    hiddenimports=[
        "clr",
        "pystray._win32",
        "webview.platforms.edgechromium",
        "webview.platforms.winforms",
    ],
    excludes=[
        "IPython",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "matplotlib",
        "pandas",
        "pytest",
        "tkinter",
        "torch",
    ],
)
archive = PYZ(analysis.pure)
application = EXE(
    archive,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="SuperAI",
    debug=False,
    console=False,
    strip=False,
    upx=False,
    icon=str(project / "SuperAI.ico"),
)
distribution = COLLECT(
    application,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    name="SuperAI",
)
