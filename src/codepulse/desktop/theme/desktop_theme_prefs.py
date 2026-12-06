"""启动路径读取「已提交主题」的轻量入口。

``desktop_panels.committed_theme`` 只是两行 QSettings 读取，但为了它要付
``desktop_panels``（97 KB、连带一串控件模块）约 0.3 s 的导入代价，而启动卡上屏
之前正是「双击之后有没有反应」的临界路径。实现只在这里一份，
``desktop_panels`` 从本模块再导出，语义与键名都不分叉。
"""
from __future__ import annotations

from codepulse.desktop.theme import desktop_theme as theme

THEME_COMMIT_KEY = "preferences/theme_committed"
THEME_KEY = "preferences/theme"


def committed_theme(settings):
    """The last explicit theme commit wins over a legacy theme-only writer.

    Older desktop processes know only ``preferences/theme``. If one saves an
    obsolete snapshot later, it must not silently undo a newer explicit
    choice. New processes update both keys in the same QSettings sync.
    """
    value = settings.value(THEME_COMMIT_KEY, None)
    if isinstance(value, str) and value in {theme.LIGHT, theme.DARK, theme.SYSTEM}:
        return value
    return settings.value(THEME_KEY, None)


__all__ = ["THEME_COMMIT_KEY", "THEME_KEY", "committed_theme"]
