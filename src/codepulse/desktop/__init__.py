"""桌面客户端：组合根 ``desktop_glass``，按职责分成外壳、对话、设置、工作台、主题五组。

分组只表达归属，不改变任何导入语义；包内引用一律用绝对导入，
这样移动模块时不需要重算相对层级。
"""
from pathlib import Path
import sys

# 包根与随包资源只在这里计算一次：任何按 ``__file__`` 反推目录的代码都会
# 在模块下移一层时静默指错（资源读不到、根目录跳到 src），锚点只有一个就不会。
PACKAGE_ROOT = Path(__file__).resolve().parents[1]  # src/codepulse
ASSETS = PACKAGE_ROOT / "assets"
PROJECT_ROOT = PACKAGE_ROOT.parents[1]


def default_workspace_root() -> Path:
    """Return the initial workspace directory for desktop launches.

    In source checkouts this is the repository root; in frozen packaged builds,
    avoid using the read-only application install directory (``_internal/``) as
    the active AI workspace and place the default workspace under the user's
    home directory instead.
    """
    if getattr(sys, "frozen", False):
        workspace = Path.home() / "CodePulse"
        try:
            workspace.mkdir(parents=True, exist_ok=True)
        except OSError:
            return Path.home()
        return workspace
    return PROJECT_ROOT
