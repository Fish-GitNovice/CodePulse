"""布局闸门：桌面模块的分组、绝对导入与目录锚点。

这三条都是「静默失效」型的约定——违反了不会立刻报错，而是资源读不到、
根目录指到 `src/`、或者包根重新长出上百个平铺文件。所以放进回归里跑。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "codepulse"
DESKTOP = PACKAGE / "desktop"
GROUPS = {"shell", "chat", "settings", "workspace", "theme", "automation", "plugins"}
# 组合根（含 desktop_glass 拆分后的顶层入口片段）与跨包契约留在包顶，不归属任何一组。
TOP_LEVEL = {
    "desktop_glass.py",
    "desktop_glass_account.py",
    "desktop_glass_appearance.py",
    "desktop_glass_build.py",
    "desktop_glass_startup.py",
    "desktop_glass_turns.py",
    "desktop_glass_window.py",
    "desktop_events.py",
    "desktop_tools.py",
}


def modules() -> list[Path]:
    return sorted(p for p in DESKTOP.rglob("*.py") if p.name != "__init__.py")


def test_no_flat_desktop_modules_left() -> None:
    flat = sorted(p.name for p in PACKAGE.glob("desktop_*.py"))
    assert not flat, f"桌面模块应放进 desktop/<组>/，不要平铺在 codepulse/：{flat}"


def test_every_desktop_module_has_a_group() -> None:
    stray = [p.name for p in modules() if p.parent == DESKTOP and p.name not in TOP_LEVEL]
    assert not stray, f"desktop/ 顶层只留组合根与跨包契约，其余请入组：{stray}"
    unknown = sorted({p.parent.name for p in modules() if p.parent != DESKTOP and p.parent.name not in GROUPS})
    assert not unknown, f"出现未登记的组：{unknown}，请一并更新 GROUPS 与本说明"


def test_desktop_package_uses_absolute_imports() -> None:
    offenders = []
    for path in modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                offenders.append(f"{path.relative_to(DESKTOP)}:{node.lineno}")
    assert not offenders, (
        "包内请用绝对导入：模块下沉后 `from .` 的基准会跟着变，"
        f"重算层级是纯手工风险：{offenders[:5]}"
    )


def test_assets_are_located_through_the_package_anchor() -> None:
    banned = re.compile(r"Path\(__file__\)\.parent\s*/\s*[\"']assets")
    offenders = []
    for path in modules():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if banned.search(line):
                offenders.append(f"{path.relative_to(DESKTOP)}:{lineno}")
    assert not offenders, (
        "资源目录请走 `from codepulse.desktop import ASSETS`："
        f"按 __file__ 反推的路径在模块换层后会静默指错：{offenders[:5]}"
    )


def test_theme_layer_has_no_reverse_imports() -> None:
    theme_dir = DESKTOP / "theme"
    forbidden = ("shell", "chat", "workspace", "settings", "automation", "plugins", "desktop_glass")
    offenders = []
    for path in sorted(theme_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("codepulse.desktop."):
                parts = node.module.split(".")
                if len(parts) > 2 and parts[2] in forbidden:
                    offenders.append(f"{path.name}:{node.lineno} -> {node.module}")
    assert not offenders, (
        "theme/ 是底层绘制与样式原语，禁止反向依赖上层业务组："
        f"{offenders}"
    )
