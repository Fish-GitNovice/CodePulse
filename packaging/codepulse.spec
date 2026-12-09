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

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve()             # packaging/
PROJECT = ROOT.parent                        # 项目根目录
SRC = PROJECT / "src"
ASSETS = SRC / "codepulse" / "assets"

datas = [
    (str(ASSETS), "codepulse/assets"),
]

# codepulse/tool/__init__.py 用 importlib.import_module 懒加载工具模块，
# 静态分析看不到这些导入，必须显式收集，否则运行时 ModuleNotFoundError。
hiddenimports = collect_submodules("codepulse")

a = Analysis(
    [str(PROJECT / "scripts" / "launch_desktop.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 开发期工具不参与运行，排除掉能明显减小体积
    excludes=["pytest", "mypy", "ruff", "IPython", "tkinter"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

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
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ASSETS / "codepulse.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CodePulse",
)
