# -*- mode: python ; coding: utf-8 -*-
"""Build one app bundle on macOS, or one portable executable on Windows and Linux."""
import os
from pathlib import Path
import sys

root = Path(SPECPATH).parent
sys.path.insert(0, str(root))
mac = sys.platform == "darwin"
win = sys.platform == "win32"
from conductor_fleet import __version__ as version

build = Path(os.environ.get("CONDUCTOR_BUILD_DIR", root / "build")).expanduser().resolve()
icons = build / "icons"
name = "Conductor" if mac or win else "conductor"
signer = os.environ.get("CONDUCTOR_CODESIGN_IDENTITY") if mac else None
data = [(str(root / "conductor_fleet/migrations/001.sql"), "conductor_fleet/migrations"),
        (str(root / "LICENSE"), "conductor_fleet"),
        (str(build / "THIRD-PARTY.txt"), "conductor_fleet"),
        (str(icons / "Conductor.png"), "conductor_fleet")]
for asset in ("index.html", "mark.svg", "menubar.png", "app.js", "style.css", "views.js", "map.js", "tasks.js"):
    data.append((str(root / "conductor_fleet/web" / asset), "conductor_fleet/web"))
a = Analysis([str(root / "tools/desktop.py")], pathex=[str(root)], datas=data, binaries=[],
             hiddenimports=["AppKit", "Foundation", "WebKit", "objc"] if mac else [],
             excludes=["tkinter", "numpy", "onnxruntime", "tokenizers", "safetensors",
                       "pydoc", "pytest", "PIL", "setuptools", "pip", "unittest", "IPython"],
             noarchive=False)
pyz = PYZ(a.pure)
payload = [[], []] if mac else [a.binaries, a.datas]
exe = EXE(pyz, a.scripts, *payload, name=name, exclude_binaries=mac, debug=False, strip=False, upx=False,
          bootloader_ignore_signals=False, console=True, argv_emulation=False, codesign_identity=signer,
          icon=str(icons / "Conductor.ico") if win else None)
if mac:
    dist = COLLECT(exe, a.binaries, a.datas, name=name, strip=False, upx=False)
    app = BUNDLE(dist, name="Conductor.app", icon=str(icons / "Conductor.icns"),
                 bundle_identifier="com.iantrimble.buildfleet.mac", version=version,
                 codesign_identity=signer, info_plist={
                     "CFBundleDisplayName":"Conductor", "CFBundleName":"Conductor",
                     "CFBundleShortVersionString": version, "CFBundleVersion":"1005",
                     "NSHighResolutionCapable":True, "LSMinimumSystemVersion":"13.0",
                     "NSAppTransportSecurity":{"NSAllowsLocalNetworking":True},
                     "NSHumanReadableCopyright":"Copyright © 2026 Ian Trimble",
                     "LSApplicationCategoryType":"public.app-category.developer-tools"})
