# -*- mode: python ; coding: utf-8 -*-
"""CodePulse 桌面客户端的 PyInstaller 打包配置（onedir）。

用法（在项目根目录执行）：

    .venv\\Scripts\\python.exe -m PyInstaller packaging\\codepulse.spec --noconfirm

产物：

    dist\\CodePulse\\CodePulse.exe

设计要点：

* **onedir 而不是 onefile**：应用带 PySide6 + WebEngine，onefile 每次启动都要
  把几百 MB 解压到临时目录，冷启动会慢到无法接受。
* **资源目录按包内相对位置放置**：源码里用 ``Path(__file__).parent / "assets"``
  定位资源，把 assets 放到 ``codepulse/assets`` 后，打包后相对结构不变，
  不需要在业务代码里判断 ``sys._MEIPASS``。
* **console=False**：窗口程序，双击不弹黑框。
"""
from pathlib import Path
import os
import sys

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve()             # packaging/
PROJECT = ROOT.parent                        # 项目根目录
SRC = PROJECT / "src"
PKG = SRC / "codepulse"
ASSETS = PKG / "assets"
APP_VERSION = os.environ.get("CODEPULSE_VERSION", "0.1.0").strip() or "0.1.0"

# 必须显式收齐全部非 .py 运行时资源：collect_submodules 只会收集 Python 模块。
datas = [
    (str(ASSETS), "codepulse/assets"),
    (str(PKG / "prompt" / "text"), "codepulse/prompt/text"),
    (str(PKG / "skills" / "builtin"), "codepulse/skills/builtin"),
    (str(PKG / "subagent" / "builtin"), "codepulse/subagent/builtin"),
    (str(PKG / "desktop" / "settings" / "settings_panel.html"), "codepulse/desktop/settings"),
]

# codepulse/tool/__init__.py 用 importlib.import_module 懒加载工具模块，
# 静态分析看不到这些导入，必须显式收集，否则运行时 ModuleNotFoundError。
hiddenimports = collect_submodules("codepulse")
hiddenimports.extend(collect_submodules("mcp_server_fetch"))

_pathex = [str(SRC)]

a = Analysis(
    [str(PROJECT / "scripts" / "launch_desktop.py")],
    pathex=_pathex,
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(ROOT / "hooks")],
    hooksconfig={},
    runtime_hooks=[],
    # 开发期工具不参与运行，排除掉能明显减小体积
    excludes=["pytest", "mypy", "ruff", "IPython", "tkinter"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    _icns = PROJECT / "build" / "codepulse.icns"
    _icon_path = str(_icns) if _icns.is_file() else None
    _entitlements = str(ROOT / "entitlements.plist")
    _win_version = None
else:
    _icon_path = str(ASSETS / "codepulse.ico")
    _entitlements = None
    _win_version = None
    if sys.platform == "win32":
        import re as _re
        from PyInstaller.utils.win32.versioninfo import (
            FixedFileInfo,
            StringFileInfo,
            StringStruct,
            StringTable,
            VarFileInfo,
            VarStruct,
            VSVersionInfo,
        )

        _nums = [int(n) for n in _re.findall(r"\d+", APP_VERSION)[:4]]
        while len(_nums) < 4:
            _nums.append(0)
        _ver_tuple = tuple(_nums[:4])
        _win_version = VSVersionInfo(
            ffi=FixedFileInfo(
                filevers=_ver_tuple,
                prodvers=_ver_tuple,
                mask=0x3F,
                flags=0x0,
                OS=0x40004,
                fileType=0x1,
                subtype=0x0,
                date=(0, 0),
            ),
            kids=[
                StringFileInfo([
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "CodePulse"),
                            StringStruct("FileDescription", "CodePulse Desktop"),
                            StringStruct("FileVersion", APP_VERSION),
                            StringStruct("InternalName", "CodePulse"),
                            StringStruct("OriginalFilename", "CodePulse.exe"),
                            StringStruct("ProductName", "CodePulse"),
                            StringStruct("ProductVersion", APP_VERSION),
                        ],
                    )
                ]),
                VarFileInfo([VarStruct("Translation", [1033, 1200])]),
            ],
        )

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CodePulse",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=os.environ.get("CODEPULSE_SIGN_IDENTITY") if sys.platform == "darwin" else None,
    entitlements_file=_entitlements,
    icon=_icon_path,
    version=_win_version,
)

console_workers = []
if sys.platform == "win32":
    # The desktop bootloader has no console. The screenshot worker must attach
    # to the conhost created by capture_terminal and own its standard streams.
    console_workers.append(EXE(
        pyz, a.scripts, [],
        exclude_binaries=True,
        name="CodePulse-Terminal",
        console=True,
        strip=False,
        upx=False,
        icon=_icon_path,
    ))

coll = COLLECT(
    exe,
    *console_workers,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CodePulse",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="CodePulse.app",
        icon=_icon_path,
        bundle_identifier="io.codepulse.desktop",
        info_plist={
            "CFBundleDisplayName": "CodePulse",
            "CFBundleShortVersionString": APP_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "13.0",
        },
    )
