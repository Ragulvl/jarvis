# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone JARVIS backend sidecar (jarvis-backend.exe)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()
COMMON = ROOT.parent / "common"

hiddenimports = (
    collect_submodules("jarvis_backend")
    + collect_submodules("jarvis_common")
    + collect_submodules("uvicorn")
    + collect_submodules("fastapi")
    + collect_submodules("pydantic")
    + collect_submodules("google.genai")
    + collect_submodules("cryptography")
    + [
        "jarvis_backend.build_info",
        "jarvis_backend.email_client",
        "google.genai",
        "httpx",
        "websockets",
        "psutil",
        "cryptography",
        "sqlite3",
        "smtplib",
        "imaplib",
        "email",
        "email.header",
        "email.message",
        "email.utils",
        "ssl",
        "hmac",
        "tzdata",
    ]
)

datas = [
    (str(ROOT / "jarvis_backend" / "data" / "public_apis.json"), "jarvis_backend/data"),
] + collect_data_files("tzdata")
_meta_file = ROOT / "jarvis_backend" / "build_meta.json"
if _meta_file.is_file():
    datas.append((str(_meta_file), "jarvis_backend"))

a = Analysis(
    [str(ROOT / "pyinstaller_entry.py")],
    pathex=[str(ROOT), str(COMMON)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "onnxruntime", "sherpa_onnx", "pytest", "_pytest", "hypothesis"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="jarvis-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="jarvis-backend",
)
