"""Shared light-theme templates for settings controls."""
from __future__ import annotations

from codepulse.desktop import ASSETS
from codepulse.desktop.theme import desktop_typography as typography


def _check_style() -> str:
    # 这里只产出"浅色档模板"，套用与登记交给 theme.style_widget()。
    #
    # 指示器必须显式画：只给 `QCheckBox` 上色时，Qt 在样式表接管后不再画那个
    # 方框，只剩一个光秃秃的"✓"（未勾选时干脆什么都没有），在白面板上根本
    # 认不出是复选框。
    return (
        f"QCheckBox {{ color: {typography.LIGHT_INK}; font-size:14px; background: transparent; spacing: 7px; }}"
        "QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid #c3cbd6;"
        " border-radius: 3px; background: #ffffff; }"
        "QCheckBox::indicator:hover { border-color: @border_strong; }"
        "QCheckBox::indicator:checked { background: @checked; border-color: @checked;"
        f' image: url("{_ASSETS}/field-check.svg"); }}'
        "QCheckBox::indicator:checked:hover { background: @checked; border-color: @checked; }"
        "QCheckBox::indicator:disabled { background: #f1f3f6; border-color: #e1e5ea; }"
    )


# ── 实体表单的浅色模板，由设置配色统一转换 ────────────────────
#
# 输入类控件原来那套"白玻璃"（半透明白底 + 白描边）压在白卡上等于隐形，只剩一行字。
# 这里统一成实体白面 + 可见的浅灰描边，四个控件（下拉 / 微调 / 单行 / 数值）共用
# 同一个 `light_field_sheet()`——免得各写一份、各自漂移。
# 玻璃档（默认）留给主窗口里那些压在壁纸上的控件。
LIGHT_FIELD_FILL = "#ffffff"
LIGHT_FIELD_HOVER_BG = "#f7f7f7"
LIGHT_FIELD_INK = typography.LIGHT_INK
LIGHT_FIELD_BORDER = "#dcdcdc"
LIGHT_FIELD_BORDER_HOVER = "@border_strong"
LIGHT_FIELD_BORDER_FOCUS = "@border"
# 箭头复用滚动条那对三角（同一套视觉语言）。样式表里一写 `::drop-down`，
# Qt 就不再画默认箭头了，必须自己给 `::down-arrow` 指图，否则白面板上的
# 下拉/微调框看起来就是个纯文本框。
_ASSETS = ASSETS.as_posix()


def light_field_sheet(selector: str, *, radius: int = 6, padding: str = "4px 10px",
                      extra: str = "") -> str:
    """Canonical field template, recolored by the settings surface palette."""
    return (
        f"{selector} {{ background: {LIGHT_FIELD_FILL}; border: 1px solid {LIGHT_FIELD_BORDER};"
        f" border-radius: {radius}px; padding: {padding}; color: {LIGHT_FIELD_INK};"
        " font-size:14px; min-height: 22px; }"
        f"{selector}:hover {{ border-color: {LIGHT_FIELD_BORDER_HOVER};"
        f" background: {LIGHT_FIELD_HOVER_BG}; }}"
        f"{selector}:focus {{ border-color: {LIGHT_FIELD_BORDER_FOCUS}; }}"
        f"{extra}"
    )


# 下拉弹出列表的样式。**必须单独写**：`QComboBox` 那一条只作用于闭合态，
# 弹层是独立顶层窗口（QComboBoxPrivateContainer），不写这一条就整块保持 Qt 默认的
# 浅色底，而字色又继承了深档 —— 深色面板上一拉就是白底浅字，几乎读不出来。
# 容器自己的那圈边（弹层四周 4px）打不中任何选择器，由
# `desktop_settings_style.style_combo_popups()` 单独贴。
_COMBO_POPUP = (
    "QComboBox QAbstractItemView {{ background: {fill}; color: {ink}; border: none;"
    " outline: none; padding: 4px; selection-background-color: {selected};"
    " selection-color: {ink}; }}"
    "QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 3px 8px; border: none; }}"
    "QComboBox QAbstractItemView::item:hover {{ background: {hover}; }}"
)


def _combo_style(light: bool = False) -> str:
    if light:
        return light_field_sheet(
            "QComboBox",
            extra=(
                "QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right;"
                " border: none; background: transparent; width: 24px; }"
                f'QComboBox::down-arrow {{ image: url("{_ASSETS}/scroll-down.svg");'
                " width: 9px; height: 7px; }"
            ),
        ) + _COMBO_POPUP.format(
            fill=LIGHT_FIELD_FILL, ink=LIGHT_FIELD_INK, selected="@selected", hover="@hover"
        )
    return (
        "QComboBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        f" border-radius: 9px; padding: 4px 10px; color: {typography.LIGHT_INK}; font-size:14px; min-height: 22px; }}"
        "QComboBox:hover { background: rgba(255,255,255,175); }"
        "QComboBox::drop-down { border: none; background: transparent; width: 22px; }"
    ) + _COMBO_POPUP.format(
        fill="@sheet", ink="@ink", selected="@selected", hover="@hover"
    )


def _spin_style(light: bool = False) -> str:
    if light:
        return light_field_sheet(
            "QSpinBox", padding="4px 8px",
            extra=(
                "QSpinBox::up-button, QSpinBox::down-button { width: 20px; border: none;"
                " background: transparent; }"
                "QSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; }"
                "QSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; }"
                f'QSpinBox::up-arrow {{ image: url("{_ASSETS}/scroll-up.svg"); width: 8px; height: 6px; }}'
                f'QSpinBox::down-arrow {{ image: url("{_ASSETS}/scroll-down.svg"); width: 8px; height: 6px; }}'
            ),
        )
    return (
        "QSpinBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        f" border-radius: 9px; padding: 4px 8px; color: {typography.LIGHT_INK}; font-size:14px; min-height: 22px; }}"
        "QSpinBox::up-button, QSpinBox::down-button { width: 18px; border: none; background: transparent; }"
    )
