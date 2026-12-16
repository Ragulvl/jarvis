# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone JARVIS desktop agent sidecar (jarvis-agent.exe).

Keeps heavy optional offline voice models/runtimes external and lazy-loaded so the
installer stays lean while Gemini Live (PortAudio/sounddevice) works out of the box.
"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve()
COMMON = ROOT.parent / "common"

hiddenimports = (
    collect_submodules("jarvis_agent")
    + collect_submodules("jarvis_common")
    + collect_submodules("numpy")
    + collect_submodules("onnxruntime")
    + [
        "sounddevice",
        "_sounddevice",
        "_sounddevice_data",
        "numpy",
        "onnxruntime",
        "psutil",
        "websockets",
        "pyperclip",
        "PIL",
        "PIL.Image",
        "pypdf",
        "docx",
        "openpyxl",
        "pptx",
        "fpdf",
    ]
)

datas = (
    collect_data_files("sounddevice", include_py_files=False)
    + collect_data_files("_sounddevice_data", include_py_files=False)
    + collect_data_files("onnxruntime", include_py_files=False)
    + copy_metadata("onnxruntime")
)
binaries = (
    collect_dynamic_libs("sounddevice")
    + collect_dynamic_libs("_sounddevice_data")
    + collect_dynamic_libs("numpy")
    + collect_dynamic_libs("onnxruntime")
)

a = Analysis(
    [str(ROOT / "pyinstaller_entry.py")],
    pathex=[str(ROOT), str(COMMON)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "scipy",
        "torch",
        "sherpa_onnx",
        "openwakeword",
        "pytest",
        "_pytest",
        "hypothesis",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="jarvis-agent",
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
    name="jarvis-agent",
)
