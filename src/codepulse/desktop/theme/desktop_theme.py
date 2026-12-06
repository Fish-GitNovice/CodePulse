"""Shared black/white palettes and an optional animation presentation layer.

New presentation uses semantic tokens. Literal mapping below remains only for
older transcript/rendering consumers and backwards-compatible preference data.
The public desktop has two choices; legacy `system` values can still be read.
"""
from __future__ import annotations

import logging
import math
import re
from functools import lru_cache
from time import perf_counter
from weakref import WeakSet
from contextlib import contextmanager

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen

from codepulse.desktop.theme.desktop_typography import DARK_ERROR, DARK_INK, DARK_MUTED, LIGHT_ERROR, LIGHT_INK, LIGHT_MUTED

LIGHT = "light"
DARK = "dark"
SYSTEM = "system"
THEME_CHOICES = (
    ("浅色", LIGHT),
    ("深色", DARK),
)
DEFAULT_THEME = LIGHT
# Shared project/session row rhythm; font-size preferences scale it once.
SIDEBAR_ROW_HEIGHT = 32
# Navigation, lists and text selections share neutral surfaces. Checked
# indicators have their own neutral fill so white ticks remain legible.
_LIGHT_SELECTION = '#efefef'
# 深色档的列表选中面：中性灰（不带蓝）。参考稿的侧栏选中行就是 #2d2d2e，
# 压在 #1f1f1f 的侧栏上仍然读得出来；带蓝的旧值会在整片中性灰里跳出来。
_DARK_SELECTION = '#2d2d2e'
# 侧栏自己的选中面：2026-11-03 侧栏底色抬到 #1f1f1f（用户色样），选中胶囊
# 跟着抬同样 4 个灰阶，仍是"比侧栏亮一档"的那一层，不会因为底色变亮而糊平。
_DARK_SIDEBAR_SELECTION = '#313132'
# 文本选区与上面那些"面上的选中态"是两件事，必须分开取色。
#
# `selected` 描述的是"这一行/这一块被选中"，它只需要比**所在面**高一层灰（深色档
# #2d2d2e 曾压在 #2c2c2e 的输入卡上只差 1 个灰阶——2026-11-20 卡面压深到
# #202022 后差 13 个灰阶，作为整行底色读得出来了）。但拿它当**文字选区**底
# 曾经过不去：高亮块与卡面同色、`selection-color` 又和正文同色，用户在深色档上看到的就是
# "拖了没反应"（2026-11-16 反馈）。
#
# 2026-11-30 用户给了参考图（浏览器式选区）：底色是实心蓝 #3367d1、字整片翻白。
# 之前那档中性灰（#dcdcdc）跟行内代码芯片的灰底太近，整段选中时"哪一块是选中的"
# 读不出来；换成高饱和蓝之后，选区和页面上任何中性面都不同色，芯片底、代码卡片底
# 也会被选区整片盖掉——和参考图一致。`text_selection` 只管文字选区，面上选中态仍是
# 中性灰。
_LIGHT_TEXT_SELECTION = '#3367d1'
# 深色档同一支蓝（色相不变）压深一档：压在 #202022 的卡面上读得出边界，
# 白字对比约 6:1，也不会像浅色档那个蓝一样在暗底上发光。
_DARK_TEXT_SELECTION = '#2f5cb8'
# 选区上的字一律翻白。蓝底不能再用 `ink`：浅色档 #1a1a1a 压在 #3367d1 上只有
# 2.4:1，读起来比不选还费力。
_LIGHT_TEXT_SELECTION_INK = '#ffffff'
_DARK_TEXT_SELECTION_INK = '#ffffff'

# Semantic colors are independently tuned for white and black surfaces.
# User bubbles use a subdued surface; their text keeps the theme's normal ink.
# Interactive states use surface fills rather than extra focus outlines.
DESIGN_TOKENS = {'light': {'user_bg': '#f0f0f0', 'page': '#fafafa',
           'page_veil': '#fafafa',
           'window_bar': '#fafafa',
           # 菜单项（文件/编辑/视图/帮助）的高亮底：纯中性浅灰 #efefef（对齐图一）。
           'window_menu_hover': '#efefef',
           'window_menu_pressed': '#eaeaea',
           # 圆角主卡内的顶栏与右侧标签栏统一为纯白 #ffffff，与内部正文画布一体融合，外围外壳仍保持 #fafafa。
           'topbar': '#ffffff',
           'canvas_shell': '#fafafa',
           'canvas_border': '#e5e5e5',
           # 外围外壳、顶栏与左侧栏全线统一为 #fafafa（用户色样），与纯白 #ffffff 主画布干净分层。
           'sidebar': '#fafafa',
           'sidebar_veil': '#fafafa',
           'sidebar_hover': '#f1f1f1',
           'account_card': '#f1f1f1',
           'account_avatar': '#0fbfa6',
           'account_avatar_ink': '#ffffff',
           'sidebar_selected': '#ececec',
           # 侧栏会话行的"当前这条"底色：与色样一致的纯中性浅灰 #ececec，压在 #fafafa 外围上层次分明。
           'session_selected': '#ececec',
           'session_selected_border': '#dfdfdf',
           'session_title': '#363636',
           'session_meta': '#8e8e8e',
           'sidebar_border': '#e3e3e3',
           'canvas': '#ffffff',
           'canvas_veil': '#ffffff',
           'sheet': '#ffffff',
           'sheet_alt': '#f7f7f7',
           # 镜像深色主题的卡片层级：画布(#ffffff) -> 卡片(#f7f7f7) -> 悬停(#efefef) -> 选中(#ececec) -> 悬停图标/次级胶囊(#e6e6e6)。
           'field': '#f7f7f7',
           'artifact_bg': '#f7f7f7',
           'artifact_border': '#e6e6e6',
           'artifact_border_hover': '#d3d3d3',
           'artifact_pill_bg': '#ebebeb',
           'artifact_pill_hover': '#e2e2e2',
           'shell_bg': '#f7f7f7',
           'shell_border': '#e6e6e6',
           'shell_ink': '#555555',
           'shell_scrollbar': '#cccccc',
           # 侧栏与滚动区域共享的纯中性浅灰把手。
           'scrollbar': '#cccccc',
           'scrollbar_hover': '#999999',
           'artifact_hover': '#efefef',
           'artifact_pressed': '#eaeaea',
           'hover': '#efefef',
           # 输入栏胶囊（权限 / 模型 / 上下文百分比）与非会话区选中底色统一为
           # 图二那枚百分比胶囊的浅灰 #f1f1f1：底色更淡，压在输入卡面上几乎只
           # 剩一个轮廓，文字才是主角。
           'composer_hover': '#f1f1f1',
           'window_hover': '#efefef',
           'selected': _LIGHT_SELECTION,
           # 文字选区底：实心蓝（浏览器习惯），配 `text_selection_ink` 的白字。
           'text_selection': _LIGHT_TEXT_SELECTION,
           'text_selection_ink': _LIGHT_TEXT_SELECTION_INK,
           # 选中态（开关轨道、勾选框底）用近墨黑，白圆点/白勾对比利落。
           'checked': '#1a1a1a',
           'checked_ink': '#ffffff',
           # iOS 式开关：打开是鲜绿轨 + 白钮，关闭是纯中性浅灰轨 + 白钮。
           'switch_on': '#22c55e',
           'switch_off': '#d2d2d2',
           'switch_knob': '#ffffff',
           'border': '#e6e6e6',
           'border_strong': '#d6d6d6',
           # 窗口最外那一圈 1px 描边（`WindowBorder`）：纯中性灰，收住浅色窗缘。
           'window_frame': '#c8c8c8',
           # 弹层内部的分组线：菜单分隔线、弹窗里的 group rule，轻盈清晰。
           'divider': '#e8e8e8',
           'hairline': '#e8e8e8',
           # 纯中性灰边框：设置页与表单卡片无蓝紫偏。
           'line': '#e6e6e6',
           'line_strong': '#d6d6d6',
           # 状态点用的鲜绿。
           'live': '#22c55e',
           # 「运行中」的行尾标记。
           'running': '#10b994',
           # 卡片里的「删除」鲜红。
           'danger_ink': '#e5484d',
           # 画布内卡片（工作台、插件、定时任务、设置卡等）的纯中性浅灰底：镜像深色主题的抬起卡面。
           'wash': '#f7f7f7',
           'ink': '#1a1a1a',
           'ink_soft': '#484848',
           'muted': LIGHT_MUTED,
           'activity_ink': LIGHT_MUTED,
           'activity_hover': '#1a1a1a',
           'faint': '#969696',
           'accent': '#2563eb',
           'accent_strong': '#1d4ed8',
           'accent_soft': '#e8f0fe',
           'accent_ink': '#ffffff',
           # 正文里的链接（网址 / 本地路径）。
           'link': '#2b67cc',
           'positive': '#228059',
           'positive_soft': '#e8f5ee',
           'warning': '#b45309',
           'warning_soft': '#fdf3e2',
           'danger': '#c83f4c',
           # 实心危险块（标题栏关闭钮悬停）。
           'danger_solid': '#c83f4c',
           'danger_soft': '#fdeeef',
           'focus': '#707070',
           'code_bg': '#f7f7f7',
           'code_border': '#e6e6e6',
           'code_ink': '#1a1a1a',
           'inline_code': '#383838',
           'inline_code_accent': '#2f62ab',
           'shadow': '#000000',
           'white': '#ffffff',
           'code_comment': '#6b7280',
           'code_key': '#cc2f65',
           'code_string': '#26732d',
           'code_number': '#26732d',
           'code_keyword': '#7448bf',
           'code_method': '#205ca8',
           'code_type': '#176678'},
 # 主界面背景按参考色样统一为中性深灰 RGB(20, 20, 20)。
 'dark': {'user_bg': '#2c2c2e', 'page': '#141414',
          'page_veil': '#141414',
          # 菜单条、左侧栏与主画布外围外壳共用一层底色，把圆角卡片衬出来。
          'window_bar': '#1f1f1f',
          'window_menu_hover': '#262628',
          'window_menu_pressed': '#323234',
          'topbar': '#111113',
          'canvas_shell': '#1f1f1f',
          'canvas_border': '#27272a',
          # 侧栏比画布亮一档（2026-11-03 用户色样：画布 #141414、侧栏 #1f1f1f）。
          # 层次靠"面抬起来"而不是靠一条描边，所以侧栏分隔线也压到几乎看不见。
          'sidebar': '#1f1f1f',
          'sidebar_veil': '#1f1f1f',
          'sidebar_hover': '#282828',
          # 胶囊悬停色压在与列表同色的账号栏（sidebar #1f1f1f）上：底色更暗，
          # #3e3e40 的灰阶差足够读出「悬停在这条上」。
          'account_card': '#3e3e40',
          'account_avatar': '#0fbfa6',
          'account_avatar_ink': '#ffffff',
          'sidebar_selected': _DARK_SIDEBAR_SELECTION,
          'session_selected': _DARK_SIDEBAR_SELECTION,
          'session_selected_border': '#4c4c4e',
          'session_title': '#dedede',
          'session_meta': '#929292',
          'sidebar_border': '#272727',
          'canvas': '#111113',
          'canvas_veil': '#111113',
          # 抬起来的那张纸：输入卡、弹层、卡片都是它。2026-11-20 用户反馈
          # 整体偏亮，从参考稿的 #2c2c2e 压深 12 个灰阶到 #202022；家族里
          # 的相对灰阶差（field/sheet_alt/hairline 等）跟着平移，没动。
          'sheet': '#202022',
          'sheet_alt': '#19191b',
          'field': '#1a1a1c',
          'artifact_bg': '#19191b',
          'artifact_border': '#29292d',
          'artifact_border_hover': '#34343a',
          'artifact_pill_bg': '#27272b',
          'artifact_pill_hover': '#343439',
          'shell_bg': '#202022',
          'shell_border': '#333335',
          'shell_ink': '#c6c6c8',
          'shell_scrollbar': '#4a4a4d',
          'scrollbar': '#77777b',
          'scrollbar_hover': DARK_MUTED,
          'artifact_hover': '#222225',
          'artifact_pressed': '#2d2d32',
          'hover': '#2a2a2c',
          # 深色档的输入卡面是 #202022，通用 `hover`(#2a2a2c) 压上去只亮
          # 10 个灰阶——方向对了但偏弱；输入栏的胶囊悬停走专用的
          # `composer_hover`（见下），这里是弹层行/画布行的通用悬停底。
          # 取 #313134：比卡面亮 17 个灰阶，与开关关闭轨 `switch_off`(#303032)
          # 同一档，说明这个亮度在卡面上是被设计认可的可读层次。
          'composer_hover': '#313134',
          'window_hover': '#2a2a2c',
          'selected': _DARK_SELECTION,
          # 深色档的文字选区底：同一支蓝压深一档，配白字；压在 #202022 的
          # 输入卡上边界清楚，且不是一条发白的亮条。
          'text_selection': _DARK_TEXT_SELECTION,
          'text_selection_ink': _DARK_TEXT_SELECTION_INK,
          'checked': '#777779',
          'checked_ink': '#ffffff',
          # 深色档的开关轨：深底上不能沿用浅色的 #cfd4da（那是一条发白的
          # 亮条，比卡片还抢眼），压到比卡面亮一档的中性灰。绿轨在深底上
          # 提亮一档，和参考图里那枚 #34c759 的观感对齐。
          'switch_on': '#34c759',
          'switch_off': '#303032',
          'switch_knob': '#ffffff',
          'border': '#2a2a2c',
          # 卡片外轮廓：比卡面亮 16 个灰阶（原来压 #2c2c2e 时是 #3a3a3c，
          # 卡面压深后跟着平移，轮廓的视觉分量不变）。
          'border_strong': '#303032',
          # 窗口最外那一圈 1px 描边（`WindowBorder`）。和 `border_strong` 同值
          # 的旧值（#3a3a3c / 58）压在 #1f1f1f 侧栏上只差 27 个灰阶，在 1px 细
          # 线上偏暗读不出来；2026-11-21 对齐参考窗口（Windows 11 原生 1px 边缘线）
          # 取中性灰 #464648（70，比 #141414 亮 50、比 #1f1f1f 亮 39），既能在四边
          # 均匀读出细线，又不越过 70 的亮条上限。
          'window_frame': '#464648',
          # 分组线要**比卡面亮**才看得见：卡面 #202022 上取 #333337，差 19 个灰阶，
          # 一条 1px 细线刚好读成"这儿断开了"，再亮就会变成一道实线边框。
          'divider': '#333337',
          'hairline': '#19191b',
          'line': '#2a2a2c',
          'line_strong': '#38383a',
          'live': '#3ddc84',
          'running': '#2fd4ae',
          'danger_ink': '#f87171',
          'wash': '#202022',
          'ink': '#f2f2f3',
          'ink_soft': '#b6b6b9',
          'muted': DARK_MUTED,
          'activity_ink': DARK_MUTED,
          'activity_hover': '#f2f2f3',
          'faint': '#77777b',
          'accent': '#4d6bfe',
          'accent_strong': '#7b8fff',
          'accent_soft': '#232842',
          'accent_ink': '#ffffff',
          # 深色档的链接蓝：深底上要比 accent 亮一档才读得出"这是链接"。
          'link': '#7fa9f5',
          'positive': '#65bd92',
          'positive_soft': '#1c332a',
          'warning': '#d6b475',
          'warning_soft': '#332d22',
          'danger': '#ed8790',
          # 关闭钮悬停的实心红：`#ed8790` 是给深底上的**红字**用的，拿它铺满
          # 46×32 的块会读成粉色（2026-11-14 截图）。实心块单独取深砖红。
          'danger_solid': '#b23a48',
          'danger_soft': '#38252b',
          'focus': '#8a8a8e',
          'code_bg': '#101012',
          'code_border': '#2c2c2e',
          'code_ink': '#e8e8ea',
          'inline_code': '#c8c8cb',
          'inline_code_accent': '#9aa9e8',
          'shadow': '#000000',
          'white': '#ffffff',
          'code_comment': '#8b8b8f',
          'code_key': '#f783ac',
          'code_string': '#8ce99a',
          'code_number': '#8ce99a',
          'code_keyword': '#c8a1ed',
          'code_method': '#83bdf0',
          'code_type': '#83d3ce'}}

_TOKEN_NAME = re.compile(r"@([a-z_]+)")

# The optional animation theme is a presentation layer over the saved light /
# dark choice. Never mutate DESIGN_TOKENS: switching it off restores that exact
# palette, including already-created menus and historical message rows.
_animation_theme = False
ANIMATION_TOKENS = {
    LIGHT: {
        'user_bg': '#cadff5', 'page': '#e5edf7', 'page_veil': '#e5edf7',
        'canvas': '#e8f0fa', 'canvas_veil': '#e8f0fa', 'canvas_shell': '#e5edf7',
        'canvas_border': '#9ab6d3', 'sidebar': '#e0e9f5',
        'sidebar_veil': '#e0e9f5', 'topbar': '#e4edf8', 'window_bar': '#dce7f5',
        'sheet': '#e6effb', 'sheet_alt': '#dbe8f7', 'field': '#d5e4f5',
        'wash': '#dce8f7', 'hover': '#cddff1', 'selected': '#bad8ed',
        'session_selected': '#b5d4e9', 'session_selected_border': '#4c8aa9', 'sidebar_selected': '#b5d4e9',
        'sidebar_hover': '#cddff1', 'account_card': '#cddff1',
        'border': '#b3c9e0', 'border_strong': '#9ab6d3', 'divider': '#9ab6d3',
        'sidebar_border': '#9ab6d3', 'hairline': '#9ab6d3',
        'line': '#9ab6d3', 'line_strong': '#9ab6d3',
        'artifact_bg': '#dce8f7', 'artifact_hover': '#cddff1', 'artifact_pressed': '#bad8ed',
        'artifact_border': '#b3c9e0', 'artifact_border_hover': '#9ab6d3',
        'artifact_pill_bg': '#e6effb', 'artifact_pill_hover': '#cddff1',
        'shell_bg': '#dce8f7', 'shell_border': '#b3c9e0', 'shell_ink': '#35516d',
        'shell_scrollbar': '#9ab6d3', 'scrollbar': '#758ca3', 'scrollbar_hover': '#586f87',
        'code_bg': '#deebf9', 'code_border': '#a7c0db',
        'table_bg': '#e1edfa', 'table_header': '#ccdff3',
        'window_hover': '#cddff1', 'window_menu_hover': '#cddff1',
        'window_menu_pressed': '#bad8ed', 'accent': '#236e98', 'accent_strong': '#195578',
        'accent_soft': '#c5e4f3', 'focus': '#4c8aa9',
        'ink': '#14283f', 'ink_soft': '#3c566f', 'muted': '#586f87',
        'activity_ink': '#586f87', 'activity_hover': '#14283f', 'faint': '#758ca3',
        'session_title': '#223b54', 'session_meta': '#607991',
        'checked': '#236e98', 'checked_ink': '#ffffff',
        # 动画档的输入卡是浅蓝 #e6effb：选区仍用那支实心蓝，压在浅蓝卡面上照样
        # 一眼可辨，字随 `text_selection_ink` 翻白。
        'text_selection': _LIGHT_TEXT_SELECTION,
        'text_selection_ink': _LIGHT_TEXT_SELECTION_INK,
        'code_ink': '#1c344f', 'inline_code': '#304b69', 'inline_code_accent': '#236e98',
    },
    DARK: {
        'user_bg': '#294366', 'page': '#080f20', 'page_veil': '#080f20',
        'canvas': '#0b1428', 'canvas_veil': '#0b1428', 'canvas_shell': '#080f20',
        'canvas_border': '#476283', 'sidebar': '#0b1223',
        'sidebar_veil': '#0b1223', 'topbar': '#0e192d', 'window_bar': '#0b1425',
        'sheet': '#14223a', 'sheet_alt': '#192d49', 'field': '#1b304c',
        'wash': '#14243c', 'hover': '#223b58', 'selected': '#24495e',
        'session_selected': '#24495e', 'session_selected_border': '#67afc9', 'sidebar_selected': '#24495e',
        'sidebar_hover': '#1a3049', 'account_card': '#223b58',
        'border': '#476283', 'border_strong': '#476283', 'divider': '#526b8e',
        'sidebar_border': '#526b8e', 'hairline': '#526b8e',
        'line': '#526b8e', 'line_strong': '#526b8e',
        'artifact_bg': '#14243c', 'artifact_hover': '#223b58', 'artifact_pressed': '#294a66',
        'artifact_border': '#476283', 'artifact_border_hover': '#526b8e',
        'artifact_pill_bg': '#1b304c', 'artifact_pill_hover': '#223b58',
        'shell_bg': '#101e34', 'shell_border': '#304964', 'shell_ink': '#bbd0e8',
        'shell_scrollbar': '#476283', 'scrollbar': '#7c94b2', 'scrollbar_hover': '#a1b5cf',
        'code_bg': '#0d1931', 'code_border': '#385372',
        'table_bg': '#101e35', 'table_header': '#1c3352',
        'window_hover': '#223b58', 'window_menu_hover': '#1a3049',
        'window_menu_pressed': '#24495e', 'accent': '#67c5df', 'accent_strong': '#409dbd',
        'accent_soft': '#1d4057', 'accent_ink': '#07131f', 'focus': '#67afc9',
        'ink': '#e7effa', 'ink_soft': '#c2d3e9', 'muted': '#a1b5cf',
        'activity_ink': '#a1b5cf', 'activity_hover': '#e7effa', 'faint': '#7c94b2',
        'session_title': '#deebfa', 'session_meta': '#8fa9c6',
        'checked': '#67c5df', 'checked_ink': '#07131f',
        # 动画档的输入卡是深蓝 #14223a：选区沿用深色档那支蓝，字翻白。
        'text_selection': _DARK_TEXT_SELECTION,
        'text_selection_ink': _DARK_TEXT_SELECTION_INK,
        'code_ink': '#e0eafa', 'inline_code': '#c9dcf0', 'inline_code_accent': '#8dd9ee',
    },
}
for _mode, _palette in DESIGN_TOKENS.items():
    # QSS-only aliases let old tool cards keep their exact original surface.
    _palette['glass_bg'] = _palette['shell_bg']
    _palette['glass_edge'] = _palette['shell_border']
    ANIMATION_TOKENS[_mode]['glass_bg'] = ('rgba(16,30,53,100)' if _mode == DARK
                                         else 'rgba(225,237,250,100)')
    ANIMATION_TOKENS[_mode]['glass_edge'] = ANIMATION_TOKENS[_mode]['border_strong']
_ANIMATION_PALETTES = {mode: {**DESIGN_TOKENS[mode], **overlay}
                       for mode, overlay in ANIMATION_TOKENS.items()}

# Interaction washes should reveal the wallpaper, just like the glass panels.
# ARGB works in both QColor painters and native QSS/settings palettes. Keep
# sidebar/session selection independent: its approved solid fill is intentional.
_ANIMATION_WASH_ALPHA = {
    'hover': 90, 'composer_hover': 90, 'selected': 120, 'sheet_alt': 95, 'field': 100, 'wash': 90,
    'accent_soft': 100, 'account_card': 95,
    'artifact_hover': 90, 'artifact_pressed': 120,
    'window_hover': 90, 'window_menu_hover': 90, 'window_menu_pressed': 120,
}
for _palette in _ANIMATION_PALETTES.values():
    for _role, _alpha in _ANIMATION_WASH_ALPHA.items():
        _tint = QColor(_palette[_role])
        _tint.setAlpha(_alpha)
        _palette[_role] = _tint.name(QColor.NameFormat.HexArgb)


def animation_enabled() -> bool:
    return _animation_theme


def set_animation_theme(enabled: bool) -> bool:
    """Set the app-wide optional theme, just like the existing base theme."""
    global _animation_theme
    changed = _animation_theme != bool(enabled)
    _animation_theme = bool(enabled)
    if changed:
        _refresh_selection_palette()
    return changed


def tokens() -> dict[str, str]:
    """当前生效档位的语义色板（浅色 / 深色）。"""
    palettes = _ANIMATION_PALETTES if _animation_theme else DESIGN_TOKENS
    return palettes[DARK if _dark else LIGHT]


def token(name: str, fallback: str = "") -> str:
    """按语义名取色：`token("ink")`。查不到时返回 fallback。"""
    return tokens().get(name, fallback)


# Store parsed values, but hand callers copies because QColor is mutable.
_token_colors: dict[tuple[bool, bool, str, str], QColor] = {}
_paint_colors: dict[tuple[bool, bool, str], QColor] = {}
_surface_colors: dict[tuple[bool, bool, bool, bool], QColor] = {}


def token_color(name: str, fallback: str = "#000000") -> QColor:
    key = (_animation_theme, _dark, name, fallback)
    cached = _token_colors.get(key)
    if cached is not None:
        return QColor(cached)
    result = QColor(token(name, fallback))
    if _animation_theme:
        # Header tint is drawn OVER the table body; a low alpha avoids two
        # translucent layers accidentally adding up to an opaque header.
        alpha = {'user_bg': 100, 'table_bg': 100, 'table_header': 55, 'code_bg': 100}.get(name)
        if alpha is not None:
            result.setAlpha(alpha)
    _token_colors[key] = result
    return QColor(result)


def animation_surface_color(*, hover=False, pressed=False) -> QColor:
    """The approved table tint, shared by cards, popups and the workbench."""
    key = (_animation_theme, _dark, bool(hover), bool(pressed))
    cached = _surface_colors.get(key)
    if cached is None:
        cached = QColor(token('table_bg'))
        cached.setAlpha(140 if pressed else 120 if hover else 100)
        _surface_colors[key] = cached
    return QColor(cached)


def paint_animation_backdrop(widget, painter, rect, radius=14, *, path=None) -> bool:
    """只做 `paint_animation_surface` 的采样那一半：把壁纸采进 `rect` 身后。

    给需要"整块采一次样、再把染色/描边拆开铺"的调用方用（FileWorkspace 的
    头带要保持裸壁纸，染色只铺头带以下）。动态壁纸模式下每少一次采样就是
    每帧少一次全幅模糊位图的搬运。

    `path` 用来传一个非矩形轮廓（比如带小三角的气泡）：采样被裁到这条路径里，
    而不是圆角矩形——否则三角那几像素采不到壁纸，只有染色，会明显发灰。
    """
    owner = widget
    while owner is not None and not callable(getattr(owner, '_paint_background_image', None)):
        owner = owner.parentWidget()
    if owner is None or not getattr(owner, '_wallpaper_effects_active', False):
        return False
    if not hasattr(owner, '_animation_backdrops'):
        owner._animation_backdrops = WeakSet()
    owner._animation_backdrops.add(widget)
    shape = QPainterPath()
    if path is not None:
        shape.addPath(path)
    else:
        shape.addRoundedRect(QRectF(rect), radius, radius)
    painter.save()
    painter.setClipPath(shape, Qt.ClipOperation.IntersectClip)
    origin = owner.mapFromGlobal(widget.mapToGlobal(QPoint()))
    painter.translate(-origin.x(), -origin.y())
    owner._paint_background_image(painter, soft=True)
    painter.restore()
    return True


def paint_animation_surface(widget, painter, rect, radius=14, *, backdrop=False,
                            hover=False, pressed=False) -> bool:
    """Paint one glass layer and hairline; optionally sample the app wallpaper.

    Detached menus and nested panes sample wallpaper at their global position,
    avoiding both desktop capture and stacked opaque parent/card backgrounds.
    """
    if not animation_enabled():
        return False
    if backdrop:
        paint_animation_backdrop(widget, painter, rect, radius)
    paint_surface(painter, rect, radius,
                  fill=animation_surface_color(hover=hover, pressed=pressed), border='border_strong')
    return True


def paint_sidebar_row_background(painter, rect, *, selected: bool = False):
    """Keep space and conversation row highlights on the same surface."""
    if animation_enabled():
        paint_surface(painter, rect, 7, fill=token_color('session_selected'), border='focus')
        return
    if selected:
        paint_surface(painter, rect, 7, fill=token_color('session_selected'),
                      border='session_selected_border')
        return
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(token_color("session_selected"))
    painter.drawRoundedRect(rect, 7, 7)


# 侧栏相邻两行之间的垂直缝隙（逻辑像素）。紧凑档的会话行和空间行都从
# 「行矩形」里内缩这么多画胶囊，两行的圆角卡之间才留得出一道看得见的缝，
# 而不是连成一片。参考图里每一行都是各自独立的圆角卡片，行距 34、行高 32，
# 上下各内缩 1 正好是那条 2px 的缝（150% 屏上约 3 物理像素）。
SIDEBAR_ROW_GAP = 1


def sidebar_row_area(rect, horizontal: int = 1) -> QRectF:
    """The rounded card a sidebar row paints inside its own row rectangle.

    Both the compact conversation rows and the space rows go through here so
    the two surfaces stay pixel-identical: same inset, same radius, same gap.
    """
    gap = SIDEBAR_ROW_GAP
    return QRectF(rect).adjusted(horizontal, gap, -horizontal, -gap)


def border_pen(name: str = "border") -> QPen:
    """A shared, one-physical-pixel outline for desktop surfaces."""
    return outline_pen(token_color(name))


def outline_pen(color: QColor | str) -> QPen:
    """Keep decorative strokes thin without changing icon or focus metrics."""
    pen = QPen(QColor(color), 1.0)
    pen.setCosmetic(True)
    return pen


# ── 以线为边缘 ────────────────────────────────────────────────────────────
#
# 项目里所有**有轮廓**的形状（浮层、卡片、输入框、胶囊、表格框、对话框、
# 开关、聚焦环）都走同一条规范：
#
#   1. 形状的边 = 一条线，而不是"两块填色挨在一起露出来的那条缝"；
#   2. 线宽恒为 1 个**物理**像素（`border_pen()`，cosmetic），不随 UI 缩放
#      变成 1.5 根或 0.75 根；
#   3. 这条线**整格落在形状内侧**：轮廓和描边路径都吸附到设备像素网格，笔心落在
#      最外那一格像素的中心，于是线在形状里正好占满一格，形状外侧一格不多占；
#   4. 面按真实几何铺满，线只在面里侧那一圈——线与面之间不留缝，线外也不留半条。
#
# 两条反例，都曾真实地出现在这个仓库里：
#
#   * 描边画在几何边界上（`drawRoundedRect(rect)`，面和线共用同一条路径）。
#     笔宽 1 是**跨**在路径两侧各半格：一半在形状里、一半压在投影或背景上。
#     同一条边，外侧读到的是"线"，内侧读到的是"线 + 面"，到底哪一侧算边缘
#     就说不清了；相邻两块面各自画半条线，接缝还会比别处粗一倍。
#   * 逻辑半像素内缩（`.adjusted(.5, .5, -.5, -.5)` 或 `.4/.6/.7/.8`）。
#     逻辑 0.5 在 150% 屏上是 0.75 个物理像素，笔心落在格子中间，抗锯齿把
#     一格线摊成两列灰：边缘发虚，说不清到底有没有线、线在哪一侧。
#
# 用法：`paint_surface(painter, rect, radius, fill=..., border=...)`；只画轮廓
# 时把 `fill` 留空，只铺面时把 `border` 传 None。


def _device_ratio(painter: QPainter | None) -> float:
    if painter is None:
        return 1.0
    try:
        return float(painter.device().devicePixelRatioF()) or 1.0
    except RuntimeError:            # 画笔已 end()
        return 1.0


def _snap_edge(edge: float, ratio: float, *, outer: bool) -> float:
    """把一条边吸到设备像素边界上，`outer=True` 时向外扩到整格。

    形状的几何边界很少正好落在像素边界上（150% 缩放下一半的控件落在半格）。
    向内收，形状会缩水最多一格——贴边的表格/卡片看起来就是"框线往里缩了一
    道"；向外扩，形状最多多半格，肉眼看不出，而边线正好压住边界所在那一格。
    浮点噪声也不会翻向：`.5` 两边都落到同一侧。
    """
    scaled = edge * ratio
    return (math.ceil(scaled) if outer else math.floor(scaled)) / ratio


def inside_stroke_rect(painter: QPainter | None, rect, width: float = 1.0) -> QRectF:
    """描边要走的路径：宽 `width` 个物理像素的线整格压在形状内侧。

    形状边界先吸到设备像素网格（向外取整），线再占住边界里侧那一格。
    `width=0` 时返回的就是"面该铺到哪"——面和线共用同一条网格，中间不留缝，
    外侧不越界。
    """
    ratio = _device_ratio(painter)
    frame = QRectF(rect)
    half = width / 2 / ratio          # 半个**设备**像素折成逻辑单位
    left = _snap_edge(frame.left(), ratio, outer=False) + half
    top = _snap_edge(frame.top(), ratio, outer=False) + half
    right = _snap_edge(frame.right(), ratio, outer=True) - half
    bottom = _snap_edge(frame.bottom(), ratio, outer=True) - half
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top))


def _snapped_surface_rect(painter: QPainter | None, rect) -> tuple[QRectF, float]:
    """把圆角表面或贴边控件矩形吸附到设备像素网格内侧，防止奇数列宽高下底/右边线被 Qt 剪裁。"""
    frame = QRectF(rect)
    ratio = _device_ratio(painter)
    if painter is None:
        return frame, ratio
    xform = painter.deviceTransform()
    if xform.isRotating() or xform.m11() <= 0 or xform.m22() <= 0:
        return frame, ratio
    sx = float(xform.m11())
    sy = float(xform.m22())
    tl = xform.map(frame.topLeft())
    br = xform.map(frame.bottomRight())
    eps = 1e-4
    left = frame.left() + (math.ceil(tl.x() - eps) - tl.x()) / sx
    top = frame.top() + (math.ceil(tl.y() - eps) - tl.y()) / sy
    right = frame.right() - (br.x() - math.floor(br.x() + eps)) / sx
    bottom = frame.bottom() - (br.y() - math.floor(br.y() + eps)) / sy
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top)), ratio


def paint_surface(painter: QPainter, rect, radius: float, *, fill=None,
                  border="border", width: float = 1.0) -> None:
    """按「以线为边缘」的规范画一块面：面铺满形状，线压在形状内侧。

    `fill` 收语义色名 / 字面色值 / QColor / 任意笔刷；`border` 收语义色名 /
    字面色值 / QColor / QPen，传 None 表示这块面不描边（例如纯高亮底）。

    对圆角矩形采用设备像素网格内对齐与 `OddEvenFill` 同心矢量环描边：相比
    `1px QPen` 描边，拐角零锯齿、零外溢，100%/125%/150%/200% 下四边与四角
    均匀锐利且不会被奇数列宽高控件的剪裁区切掉半格。
    """
    frame = QRectF(rect)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    is_custom_pen = isinstance(border, QPen) and border.style() != Qt.PenStyle.SolidLine
    if radius > 0.0 and not is_custom_pen:
        outer, ratio = _snapped_surface_rect(painter, frame)
        r = min(float(radius), outer.width() / 2.0, outer.height() / 2.0)
        if fill is not None:
            fill_path = QPainterPath()
            fill_path.addRoundedRect(outer, r, r)
            painter.fillPath(fill_path, paint_color(fill))
        if border is not None:
            d = float(width) / ratio
            inner = outer.adjusted(d, d, -d, -d)
            r_inner = max(0.0, r - d)
            ring = QPainterPath()
            ring.setFillRule(Qt.FillRule.OddEvenFill)
            ring.addRoundedRect(outer, r, r)
            if inner.width() > 0.0 and inner.height() > 0.0:
                ring.addRoundedRect(inner, r_inner, r_inner)
            brush = border.brush() if isinstance(border, QPen) else paint_color(border)
            painter.fillPath(ring, brush)
        painter.restore()
        return

    if fill is not None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(paint_color(fill))
        fill_rect = _snapped_surface_rect(painter, frame)[0] if (frame.left() == 0.0 and frame.top() == 0.0) else inside_stroke_rect(painter, frame, 0.0)
        painter.drawRoundedRect(fill_rect, radius, radius)
    if border is not None:
        pen = border if isinstance(border, QPen) else outline_pen(paint_color(border))
        if frame.left() == 0.0 and frame.top() == 0.0:
            outer, ratio = _snapped_surface_rect(painter, frame)
            half = float(width) / 2.0 / ratio
            path = outer.adjusted(half, half, -half, -half)
        else:
            path = inside_stroke_rect(painter, frame, width)
        inner_radius = max(0.0, radius - width / 2 / _device_ratio(painter))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(pen)
        painter.drawRoundedRect(path, inner_radius, inner_radius)
    painter.restore()


# 媒体卡片（图片、视频）在预览面板里的投影：层数少、透明度极淡，只用来把卡片
# 从画布上"托起"一档，不制造明显的影子。层数多了每层的抗锯齿会叠成一圈毛边。
MEDIA_SHADOW_STEPS = 8
MEDIA_SHADOW_SPREAD = 12


def paint_gaussian_shadow_layers(painter: QPainter, card: QRectF, radius: float,
                                 ring: float, peak: float, *,
                                 dy: float = 4.0, sigma: float = 5.4,
                                 steps: int = 36, color: QColor | None = None) -> None:
    """在卡片外环按高斯累积分布叠出一圈无硬边的柔和环境投影。

    与早先从 spread=1 起步、整段平移 SHADOW_DROP 的矩形叠加不同：这里从负内缩
    s_min 起按高斯 CDF 递增累积不透明度，既消除了卡面下沿的平直灰条，也让
    上/左/右/下四边按同一条光滑曲线连续淡出。
    """
    if ring <= 1 or peak <= 0:
        return
    base = QColor(color) if color is not None else token_color("shadow")
    dy_eff = min(dy, ring * 0.25)
    sigma_eff = min(sigma, max(1.0, (ring - dy_eff) * 0.46))
    s_max = max(1.0, ring - dy_eff - 0.5)
    min_side = min(card.width(), card.height())
    s_min = -min(2.2 * sigma_eff, min_side * 0.35)
    if s_max <= s_min:
        return
    denom = sigma_eff * math.sqrt(2.0)
    previous = 0
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    for step in range(steps - 1, -1, -1):
        s = s_min + (s_max - s_min) * (step / max(1, steps - 1))
        cum = round(peak * 0.5 * (1.0 - math.erf(s / denom)))
        delta = cum - previous
        if delta <= 0:
            continue
        layer = QColor(base)
        layer.setAlpha(min(255, delta))
        painter.setBrush(layer)
        r = max(0.0, radius + s)
        painter.drawRoundedRect(card.adjusted(-s, -s + dy_eff, s, s + dy_eff), r, r)
        previous = cum
    painter.restore()


def paint_media_shadow(painter: QPainter, rect, radius: float, *,
                       steps: int = MEDIA_SHADOW_STEPS, spread: int = MEDIA_SHADOW_SPREAD) -> None:
    """在一块媒体卡片的**外圈**叠出柔和投影。

    调用方必须在这之后才画卡片本身（图片/画面会盖住内侧），投影只留在边缘外。
    视频播放时每帧重绘的是画面子控件，父层这份投影不会跟着重画，等于免费。
    """
    paint_gaussian_shadow_layers(
        painter, QRectF(rect), radius, float(spread),
        32.0 if is_dark() else 16.5,
        dy=spread / 4.0, sigma=max(2.0, spread * 0.35),
        steps=max(steps * 3, 24),
    )


def paint_color(value) -> QColor:
    """描边/填充参数归一化：语义色名走色板，字面色值（#rrggbb / white）直接用。"""
    if isinstance(value, QColor):
        return value
    if not isinstance(value, str):
        return value
    key = (_animation_theme, _dark, value)
    cached = _paint_colors.get(key)
    if cached is None:
        literal = QColor(value)
        cached = literal if literal.isValid() else token_color(value)
        _paint_colors[key] = cached
    return QColor(cached)


def paint_outline(painter: QPainter, rect, radius: float, border="border",
                  width: float = 1.0) -> None:
    """只画那一条线，不动下面的底（聚焦环、选中环）。"""
    paint_surface(painter, rect, radius, border=border, width=width)


def paint_switch(painter: QPainter, rect, on: bool, *, hover: bool = False,
                 muted: bool = False) -> None:
    """画一枚 iOS 式开关：胶囊轨 + 圆钮，几何完全由 rect 决定。

    调用方只给矩形和状态（`on`），尺寸/圆角/钮径都在这一处算：行内开关与
    设置页开关要长得一模一样，不能各调一套数字。`on` 只决定轨道取哪一档
    语义色、钮贴左边还是右边——开关状态本身仍归调用方的数据，这里不持有。

    `hover` 提亮轨道（指针停在开关上＝"这里能点"），`muted` 是轨道半透明
    （行被禁用时用）。
    """
    frame = QRectF(rect)
    height = frame.height()
    if height <= 0 or frame.width() <= 0:
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    track = token_color("switch_on" if on else "switch_off")
    if hover:
        # 关闭态本来就是深/浅中性灰，提亮幅度要大一点才看得出响应。
        track = track.lighter(104 if on else (110 if _dark else 106))
    if muted:
        track.setAlphaF(0.5)
    painter.setBrush(track)
    painter.drawRoundedRect(frame, height / 2, height / 2)

    inset = max(1.0, height * 0.1)
    diameter = height - inset * 2
    centre_x = (frame.right() - inset - diameter / 2) if on else (frame.left() + inset + diameter / 2)
    painter.setBrush(token_color("switch_knob"))
    painter.drawEllipse(QPointF(centre_x, frame.center().y()), diameter / 2, diameter / 2)
    painter.restore()


# 深色档的显式覆盖：键 = 浅色档的字面量 (r,g,b,a)，值 = 深色档取值。
# 只放"结构色"——面板底、输入条、玻璃体与描边、边框；其余交给规则回退。
_EXPLICIT: dict[tuple[int, int, int, int], tuple[int, int, int, int]] = {
    # Neutral boundaries retain contrast in both themes.
    (165, 171, 179, 190): (134, 145, 160, 190),
    (182, 188, 196, 220): (118, 130, 147, 220),
    (193, 198, 205, 255): (91, 103, 119, 255),
    # ── 面板底（有背景图时的整片纱幕）────────────────────────
    (248, 249, 251, 108): (23, 23, 23, 168),
    (244, 245, 247, 96): (20, 20, 20, 160),
    (248, 249, 251, 106): (23, 23, 23, 166),
    # ── 侧栏（无背景图时的实体面）────────────────────────────
    (238, 247, 255, 185): (35, 35, 35, 235),
    (238, 249, 255, 157): (31, 31, 31, 231),
    (229, 243, 255, 177): (33, 33, 33, 233),
    # ── 侧栏（有背景图时压在图片上的白纱）────────────────────
    (255, 255, 255, 86): (17, 17, 17, 170),
    (255, 255, 255, 70): (15, 15, 15, 164),
    (255, 255, 255, 80): (17, 17, 17, 168),
    # ── 侧栏内侧描边：浅色是"高光 + 冷色阴影"，深色反过来 ─────
    (255, 255, 255, 215): (255, 255, 255, 42),
    (255, 255, 255, 155): (255, 255, 255, 32),
    (105, 143, 182, 60): (0, 0, 0, 120),
    (70, 107, 146, 36): (0, 0, 0, 80),
    # ── 输入条 ─────────────────────────────────────────────
    (255, 255, 255, 252): (42, 42, 42, 250),
    (253, 253, 254, 247): (35, 35, 35, 246),
    (220, 223, 228, 220): (255, 255, 255, 34),
    # ── 玻璃控件（paint_lens）：体 ───────────────────────────
    (255, 255, 255, 208): (67, 67, 67, 236),
    (255, 255, 255, 185): (61, 61, 61, 232),
    (250, 251, 252, 170): (55, 55, 55, 228),
    (250, 251, 252, 148): (50, 50, 50, 224),
    (239, 242, 246, 182): (45, 45, 45, 230),
    (239, 242, 246, 160): (41, 41, 41, 226),
    # ── 玻璃控件：描边 ─────────────────────────────────────
    (176, 200, 225, 145): (140, 168, 200, 120),
    (176, 200, 225, 112): (130, 158, 190, 96),
    (140, 171, 202, 175): (120, 150, 186, 150),
    (140, 171, 202, 132): (110, 140, 176, 124),
    # ── 弹层／卡片：浅色实体面 ───────────────────────────────
    (250, 252, 255, 212): (49, 49, 49, 236),
    (241, 246, 250, 196): (43, 43, 43, 230),
    (234, 241, 249, 204): (39, 39, 39, 232),
    (246, 248, 251, 250): (41, 41, 41, 248),
    (241, 245, 249, 68): (255, 255, 255, 20),
    (245, 247, 249, 115): (28, 28, 28, 200),
    # ── 消息气泡 / 代码块卡片 ────────────────────────────────
    (235, 246, 255, 246): (39, 39, 39, 244),
    (218, 235, 253, 239): (36, 36, 36, 240),
    (240, 245, 249, 250): (41, 41, 41, 248),
    (219, 235, 252, 212): (38, 38, 38, 236),
    (230, 237, 245, 255): (43, 43, 43, 248),
    (230, 237, 245, 55): (255, 255, 255, 16),
    (234, 237, 241, 170): (57, 57, 57, 200),
    (237, 240, 244, 170): (57, 57, 57, 200),
    (241, 244, 247, 195): (51, 51, 51, 225),
    (246, 251, 255, 245): (42, 42, 42, 246),
    (238, 243, 250, 255): (45, 45, 45, 250),
    (176, 202, 227, 210): (96, 124, 158, 180),
    (165, 194, 227, 170): (92, 120, 156, 150),
    (138, 181, 227, 205): (74, 108, 150, 190),
    (216, 235, 255, 224): (58, 78, 104, 220),
    (216, 235, 255, 165): (48, 66, 90, 180),
    (127, 178, 229, 145): (96, 148, 210, 150),
    (127, 178, 229, 80): (80, 130, 190, 96),
    (255, 255, 255, 235): (255, 255, 255, 44),
    (255, 255, 255, 225): (255, 255, 255, 40),
    (255, 255, 255, 230): (255, 255, 255, 42),
    (255, 255, 255, 249): (255, 255, 255, 46),
    (255, 255, 255, 178): (255, 255, 255, 34),
    (255, 255, 255, 195): (255, 255, 255, 36),
    (255, 255, 255, 200): (255, 255, 255, 36),
    (255, 255, 255, 150): (255, 255, 255, 28),
    (255, 255, 255, 125): (255, 255, 255, 24),
    (255, 255, 255, 120): (255, 255, 255, 24),
    (255, 255, 255, 95): (255, 255, 255, 20),
    (255, 255, 255, 75): (255, 255, 255, 18),
    (255, 255, 255, 65): (255, 255, 255, 16),
    (255, 255, 255, 50): (255, 255, 255, 14),
    (255, 255, 255, 48): (255, 255, 255, 14),
    (255, 255, 255, 35): (255, 255, 255, 12),
    (255, 255, 255, 26): (255, 255, 255, 10),
    # ── 置顶摘要卡（跟主题翻档；composer / 弹出菜单才是"恒白岛"）────
    (224, 225, 228, 255): (62, 62, 62, 255),    # 卡片描边（比卡底亮一档）
    (237, 243, 255, 255): (43, 58, 84, 255),    # 置顶开关选中底：浅蓝 → 暗蓝
    # ── 视图选中 / 悬停（列表）───────────────────────────────
    (248, 252, 255, 175): (255, 255, 255, 20),
    (214, 232, 251, 232): (44, 58, 76, 230),
    (211, 220, 230, 125): (255, 255, 255, 26),
    (206, 216, 229, 155): (58, 72, 92, 200),
    (151, 187, 225, 180): (94, 132, 180, 160),
    (252, 253, 255, 208): (49, 49, 49, 232),
    (238, 242, 246, 130): (255, 255, 255, 22),
    (221, 227, 233, 140): (255, 255, 255, 24),
    (159, 172, 188, 100): (120, 138, 160, 90),
    (117, 132, 150, 185): (110, 128, 150, 190),
    (100, 118, 139, 225): (96, 114, 136, 230),
    (126, 143, 160, 95): (150, 166, 184, 70),
    (126, 143, 160, 140): (160, 176, 194, 110),
    (204, 85, 95, 190): (198, 74, 84, 200),
    (198, 80, 90, 145): (204, 84, 94, 160),
    (244, 250, 255, 211): (45, 45, 45, 232),
    (226, 240, 255, 222): (36, 50, 68, 226),
    (145, 184, 224, 165): (86, 122, 164, 150),
    (117, 153, 190, 92): (255, 255, 255, 18),
    (62, 118, 170, 240): (86, 148, 208, 240),
    # ── 不挂在控件上的两处：亚克力着色 / 壁纸预览衬底 ─────────
    # 亚克力 tint 是塞给 DWM 的值（`apply_acrylic`）。浅色档几乎是全透明的暖白，
    # 深色档必须换成压暗的冷黑——照抄浅色档的话，深色界面背后会透出一片发亮的壁纸。
    (242, 243, 245, 16): (23, 23, 23, 48),
    # 壁纸预览那张圆角卡片的衬底（`WallpaperCanvas.paintEvent`）。
    # 不能交给"冷色降亮度"的规则回退：那是给描边用的，225/230/236 落进去会算出
    # 101/115/132 这种中调蓝灰，压在深色设置窗里依然发亮。
    (225, 230, 236, 255): (27, 27, 27, 255),
}

# 浅色档的文本色（与 desktop_typography 同源）与深色档对应值。
# 这张表同时是 `css()`（样式表里的 #rrggbb）与 `color("#rrggbb")` 的查表依据，
# 所以**凡是"字符串取色"用到的浅色字面量都要登记在这里**；漏一个，
# 那个控件在深色档就会保持浅色（语法高亮与上下文环的状态色就栽过这个跟头）。
_TEXT_DARK = {
    LIGHT_INK: DARK_INK,
    LIGHT_MUTED: DARK_MUTED,
    "#747577": DARK_MUTED,
    LIGHT_ERROR: DARK_ERROR,
    "#e0602c": "#ff9256",
    "#17364f": "#e8eef5",
    "#243950": "#e8eef5",
    "#173b5e": "#dbe7f4",
    "#303941": "#dfe6ee",
    "#438bd8": "#6aa9e6",
    "#47637c": "#b6c6d6",
    # 侧栏小节标题「项目 / 最近」：浅色档比 muted 更深（压在有壁纸的纱幕上），
    # 深色档相应比 MUTED 更亮。漏登记就会在深色档静默保持浅色。
    "#38454f": "#b6c6d6",
    "#526b82": "#b3c3d3",
    "#2d5277": "#bcd2e8",
    "#606b76": "#9aa4b0",
    "#aeb8c5": "#5c646e",
    "#2f7d43": "#6fc98b",
    "#ffffff": "#f2f5f9",
    # 纯黑在小标题/正文里是"最重的墨色"，深色档必须翻成浅色，否则直接隐形。
    "#000000": "#f2f6fb",
    # ── 代码块语法高亮（浅色是 VS Code Light，深色换 One Dark）────────
    # 浅色档的紫/深橙/棕在深色卡片上对比度只有 1.6~2.6，基本读不出来。
    "#a626a4": "#c678dd",   # 关键字
    "#c18401": "#e5c07b",   # 类型 / 类名
    "#4078f2": "#61afef",   # 方法调用
    "#986801": "#d19a66",   # 数字
    "#50a14f": "#98c379",   # 字符串
    "#9da5b4": "#7f848e",   # 注释
    "#d6336c": "#f783ac",   # JSON / dict 键
    "#2e7d32": "#8ce99a",   # JSON 字符串与数字
    # ── 上下文环的状态色（压力 <80% / 80~100% / ≥100%）────────────
    "#6c85cc": "#93ace8",
    "#c78a3b": "#e0a95e",
    # ── 发送按钮与输入框 ────────────────────────────────────────
    "#2874e5": "#4f93f0",
    "#3b82f6": "#5b9bf7",
    "#d3dae3": "#5b6570",
    "#23456a": "#dbe7f4",
    "#aeb2b8": "#7e868f",
    # ── 组件描边 ───────────────────────────────────────────────
    "#82909d": "#a9b6c2",
    # ── 置顶摘要卡（与卡片一起随主题翻档）────────────────────────
    "#73767b": "#9aa4b0",   # 卡内正文 / 默认图标色
    "#91959a": "#7e868f",   # 「变更」禁用态
    "#a5a7aa": "#7e868f",   # 禁用按钮与「暂无来源」
    "#94b7fb": "#5b9bf7",   # 焦点描边
    "#4386ff": "#6fa8ff",   # 置顶开关选中描边
    "#313740": "#e8eef5",   # 置顶开关选中图标
    "#00ae54": "#4ecb7f",   # 变更行数：新增
    "#df2626": "#ff7b7b",   # 变更行数：删除
    # ── 顶部不透明栏 ─────────────────────────────────────────────
    # 顶栏是浅底实体条，其上的字/图标都是"深墨压浅底"。**必须逐条登记**：
    # 这些近黑字面量若交给规则回退，会走"近黑 → 保留"，在深色档仍是黑的、
    # 压在深色栏底上直接隐形（会话标题就栽过这个跟头）。
    "#1f1f1f": "#e8ecf1",
    "#23272c": "#dfe5eb",
    "#333b44": "#c6ced7",
    "#4c5560": "#9aa5b1",
    "#b0b4b9": "#616a75",
    "#4b525a": "#8b95a1",
    "#2568dd": "#6fa5f2",
}
# CSS 里出现的浅色档三元组 → 深色档（表驱动，避免逐行改样式表）。
_SURFACE_DARK = {
    (255, 255, 255): (41, 41, 41),
    (244, 250, 255): (45, 45, 45),
    (226, 240, 255): (36, 50, 68),
    (145, 184, 224): (86, 122, 164),
    (221, 227, 233): (57, 57, 57),
    (238, 242, 246): (49, 49, 49),
    (248, 252, 255): (49, 49, 49),
    (214, 232, 251): (44, 58, 76),
    (206, 216, 229): (58, 72, 92),
    (211, 220, 230): (52, 62, 78),
    (151, 187, 225): (94, 132, 180),
    (126, 143, 160): (150, 166, 184),
    (117, 132, 150): (110, 128, 150),
    (100, 118, 139): (96, 114, 136),
    (159, 172, 188): (120, 138, 160),
    (204, 85, 95): (198, 74, 84),
    (230, 237, 242): (49, 49, 49),
    (150, 175, 200): (96, 124, 158),
    (105, 120, 135): (255, 255, 255),
    # 顶栏（浅底 → 深底）。注意"栏底 / 下边框 / 悬停块"三者必须各自不同档，
    # 否则深色档里边框和悬停都退化成同一个颜色、等于没有。
    (250, 250, 250): (41, 41, 41),      # 栏底
    (236, 237, 239): (62, 62, 62),      # 下边框（比栏底亮一档）
    (236, 238, 241): (53, 53, 53),      # 图标按钮悬停块
    (240, 242, 244): (53, 53, 53),      # 胶囊悬停块
    (217, 220, 224): (98, 110, 125),    # 胶囊描边
    (173, 181, 191): (130, 142, 160),
    (251, 231, 240): (45, 45, 45),      # Spark 徽标底
    # 置顶摘要卡：悬停块与分隔线（CSS 字面量走这张表）。
    (245, 246, 248): (53, 53, 53),      # 卡内按钮悬停
    (236, 236, 238): (53, 53, 53),      # 卡内分隔线（比描边更接近卡底，更轻）
}

_RGBA = re.compile(r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*(\d{1,3})\s*)?\)")
_HEX = re.compile(r"#([0-9a-fA-F]{6})\b")

# 深色档已经产出的颜色（**只取映射结果，不含浅色档的键**），用来让
# `color()` / `css()` 幂等：同一个字符串被套两层（比如重复 apply）不会再被映射一次。
# 把键也算进来是错的——那样浅色档的输入会被当成"已经是深色"而原样放行。
_DARK_RESULTS = set(_EXPLICIT.values())
_DARK_HEX = {value.lower().lstrip("#") for value in _TEXT_DARK.values()} | {
    f"{r:02x}{g:02x}{b:02x}" for (r, g, b) in _SURFACE_DARK.values()
}
# 语义 token 的值已经是设计好的当前档颜色，绝不能落进下面的历史映射再被
# 翻一次（深色 @ink 是暖白，翻一次就变成深灰）。两档的值都登记进来。
_DARK_HEX |= {
    value.lower().lstrip("#")
    for palette in DESIGN_TOKENS.values()
    for value in palette.values()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", value)
}

# 权限档位的高亮色：浅色是暖橙，深色提亮一档，免得压在深底上发暗。
_ACCENT = {LIGHT: "#e0602c", DARK: "#f1d451"}

_dark = False


def accent() -> str:
    """高风险"完全访问"档的高亮色（唯一允许出现橙色的地方）。"""
    return _ACCENT[DARK if _dark else LIGHT]


def resolve(name: str, *, app=None) -> str:
    """把「跟随系统」解析成具体档位；暂时读不到时保留当前档位。"""
    if name in {LIGHT, DARK}:
        return name
    try:
        from PySide6.QtCore import Qt

        application = app
        if application is None:
            from PySide6.QtWidgets import QApplication

            application = QApplication.instance()
        if application is not None:
            scheme = application.styleHints().colorScheme()
            if scheme == Qt.ColorScheme.Dark:
                return DARK
            if scheme == Qt.ColorScheme.Light:
                return LIGHT
    except Exception:
        logging.getLogger(__name__).debug("读取系统配色方案失败", exc_info=True)
    return current()


def set_theme(name: str, *, app=None) -> str:
    """切换主题并把文本色同步给 typography；返回真正生效的档位。"""
    global _dark
    chosen = resolve(name, app=app)
    _dark = chosen == DARK
    from codepulse.desktop.theme import desktop_typography

    desktop_typography.set_dark(_dark)
    _refresh_selection_palette(app)
    return chosen


def _refresh_selection_palette(app=None):
    """Cover native controls and detached dialogs that have no local QSS."""
    from PySide6.QtWidgets import QApplication

    application = app if isinstance(app, QApplication) else QApplication.instance()
    if not isinstance(application, QApplication):
        return
    palette = application.palette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        # 取 `text_selection` 而不是 `selected`：原生控件与没有本地 QSS 的弹窗
        # 画文本选区时用的是 Highlight，用 `selected` 在深色档等于不给高亮。
        palette.setColor(group, QPalette.ColorRole.Highlight, token_color('text_selection'))
        # 选区上的字翻白：蓝底配墨色只剩 2.4:1，选中反而更难读。
        palette.setColor(group, QPalette.ColorRole.HighlightedText, token_color('text_selection_ink'))
    if palette != application.palette():
        application.setPalette(palette)


def system_scheme_changed(app=None):
    """系统配色变化的信号；拿不到这个信号就返回 ``None``。

    ``resolve()`` 是"被问才读一次"的接口——系统在应用运行期间切深浅色时，它自己
    不会知道，所以「跟随系统」必须额外挂这个监听，否则就只是"启动时读一次"。

    ``QStyleHints.colorSchemeChanged``（Qt 6.5+）在部分版本 / 平台上不存在，
    这时返回 ``None``，调用方静默退化回旧行为。
    """
    if app is None:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
    if app is None:
        return None
    try:
        return app.styleHints().colorSchemeChanged
    except (AttributeError, RuntimeError):
        return None


def is_dark() -> bool:
    return _dark


def current() -> str:
    return DARK if _dark else LIGHT


@contextmanager
def light_surface():
    """在深色档里把取色**临时**当浅色档用——"白色岛"。

    composer 那张卡是恒白的（它不跟主题翻档，见 `LiquidPanel` 的 composer 分支），
    可它的子控件全都走 `theme.color(typography.INK)` / `accent()` 取色。白底上再取
    深色档的浅色墨就是白底白字，所以这些子控件必须在**绘制期间**按浅色档取色。

    给每个子控件单独写一份浅色分支既啰嗦又必然漏（选择器、圆环、附件芯片是三处
    不同的绘制路径），所以这里反过来压模块级的 `_dark`：`color()` / `css()` /
    `_literal_color()` / `accent()` / `is_dark()` 读的都是它，整棵子树一起翻档。

    两条使用约束：

    * **只包住一次绘制**（`paintEvent` 里），别跨事件循环持有——它是全局状态，
      持有期间任何其它重绘都会跟着变浅色；
    * `typography.INK / MUTED / ERROR` 是另外一份副本（`set_dark()` 直接改写模块
      属性），所以一起翻、一起还原。

    浅色档下是空操作（嵌套也安全：还原的是进入前的值）。
    """
    global _dark
    previous = _dark
    if not previous:
        yield
        return
    from codepulse.desktop.theme import desktop_typography

    _dark = False
    desktop_typography.set_dark(False)
    try:
        yield
    finally:
        _dark = previous
        desktop_typography.set_dark(previous)


def _map(r: int, g: int, b: int, a: int) -> tuple[int, int, int, int]:
    """浅色字面量 → 深色字面量。显式表优先，其余按规则回退。"""
    if (r, g, b, a) in _DARK_RESULTS:
        # 已经是深色档的值：原样返回，保证重复映射不会二次变暗。
        return (r, g, b, a)
    override = _EXPLICIT.get((r, g, b, a))
    if override is not None:
        return override
    if r >= 235 and g >= 235 and b >= 235:
        # 近白：不透明的是"实体面"，半透明的是"叠上去的高光"。
        if a >= 200:
            return (36, 42, 49, a)
        return (255, 255, 255, max(6, round(a * 0.30)))
    if r <= 60 and g <= 60 and b <= 60:
        # 近黑的多半是投影/遮罩，两种主题下都成立。
        return (r, g, b, a)
    if b > r and b > g:
        # 冷色描边：降亮度、压一点透明度，免得在深底上发荧光。
        return (round(r * 0.45), round(g * 0.50), round(b * 0.56), round(a * 0.85))
    factor = (0.42, 0.45, 0.48)
    return (round(r * factor[0]), round(g * factor[1]), round(b * factor[2]), a)


def color(*args) -> QColor:
    """绘制代码的统一取色入口：分量走规则映射，字符串走查表。

    两条路径的口径不同，是刻意的：分量形式（`color(238, 243, 250)`）多半是
    面板/玻璃/描边这类"层叠色"，规则回退能给出合理结果；字符串形式
    （`color("#a626a4")`、`color("white")`）是**具名语义色**——语法高亮、
    状态色、图标色——必须精确匹配，绝不能交给规则回退。否则 `color("white")`
    会被"近白即实体面"的规则翻成深灰，发送按钮上的白色图标就没了。
    """
    if len(args) == 1 and isinstance(args[0], str):
        return _literal_color(args[0])
    if not _dark:
        return QColor(*args)
    values = list(args)
    if len(values) == 3:
        values.append(255)
    r, g, b, a = (int(value) for value in values[:4])
    return QColor(*_map(r, g, b, a))


def _literal_color(text: str) -> QColor:
    """字符串取色：浅色档原样返回；深色档在 `_TEXT_DARK` / `_SURFACE_DARK` 里精确查表。

    查不到的一律原样返回（含 `#rrggbb` 之外的具名色）。这不是偷懒：调用方写死
    某个字符串时，往往已经确定它在两种主题下都成立（深色提示气泡、"跟随但不改"
    的品牌色），替它做主比放过更容易出事。
    """
    literal = QColor(text)
    if _animation_theme and literal.isValid():
        # Older text renderers still use typography literals. Keep them in
        # step with semantic labels, without changing white brand icons.
        from codepulse.desktop.theme import desktop_typography as typography
        for value, role in ((typography.INK, 'ink'), (typography.MUTED, 'muted')):
            if literal.name().lower() == value.lower():
                return token_color(role)
    if not _dark or not literal.isValid():
        return literal
    r, g, b = literal.red(), literal.green(), literal.blue()
    mapped = _TEXT_DARK.get("#{:02x}{:02x}{:02x}".format(r, g, b))
    if mapped is None:
        surface = _SURFACE_DARK.get((r, g, b))
        mapped = "#{:02x}{:02x}{:02x}".format(*surface) if surface is not None else None
    if mapped is None:
        return literal
    result = QColor(mapped)
    # 带透明度的字面量（`rgba` 那类）只翻色相，alpha 是调用方自己调的。
    result.setAlpha(literal.alpha())
    return result


def _substitute_tokens(text: str, palette: dict[str, str]) -> str:
    """把 `@ink` 这类语义 token 换成当前档位的字面量。

    先换 token、再做深色映射：token 的值本身是已设计好的深/浅字面量，不能再
    让历史映射规则"猜"一遍。浅色档因此也支持 token，而普通字面量仍原样返回。
    """
    if "@" not in text:
        return text
    return _TOKEN_NAME.sub(lambda match: palette.get(match.group(1), match.group(0)), text)


@lru_cache(maxsize=1024)
def _substitute_light_tokens_cached(text: str) -> str:
    return _substitute_tokens(text, DESIGN_TOKENS[LIGHT])


@lru_cache(maxsize=1024)
def _css_cached(dark: bool, animation_theme: bool, text: str) -> str:
    palette = (_ANIMATION_PALETTES if animation_theme else DESIGN_TOKENS)[DARK if dark else LIGHT]
    if not dark:
        return _substitute_tokens(text, palette)

    def rgba(match: re.Match) -> str:
        r, g, b = (int(match.group(i)) for i in (1, 2, 3))
        a = int(match.group(4)) if match.group(4) is not None else 255
        nr, ng, nb, na = _map(r, g, b, a)
        return f"rgb({nr},{ng},{nb})" if na >= 255 else f"rgba({nr},{ng},{nb},{na})"

    palette_values = frozenset(palette.values()) if animation_theme else ()

    def hexcode(match: re.Match) -> str:
        raw = match.group(1)
        lower = "#" + raw.lower()
        if animation_theme and lower in palette_values:
            return lower
        if lower in _TEXT_DARK:
            return _TEXT_DARK[lower]
        if raw.lower() in _DARK_HEX:
            # 已经是深色档的值：原样返回（幂等）。
            return lower
        r, g, b = (int(raw[i:i + 2], 16) for i in (0, 2, 4))
        nr, ng, nb = _SURFACE_DARK.get((r, g, b)) or _map(r, g, b, 255)[:3]
        return f"#{nr:02x}{ng:02x}{nb:02x}"

    # Map legacy literals first. Semantic values (especially the blue animation
    # palette) are already designed colours and must never be mapped again.
    return _substitute_tokens(_HEX.sub(hexcode, _RGBA.sub(rgba, text)), palette)


def css(text: str) -> str:
    """样式表字符串的主题化：语义 token、`rgba()` 与 `#rrggbb` 都过一遍。"""
    if not text:
        return text
    return _css_cached(_dark, _animation_theme, text)


# 样式表「模板」存在控件的动态属性上：主题切换时只要遍历一遍控件树，
# 把模板重新过一遍调色板即可。用属性而不是全局列表，是因为属性的寿命
# 跟着控件走——控件销毁就自然消失，不会留下一堆悬空的强引用。
STYLE_TEMPLATE_PROPERTY = "_codepulseThemeStyle"

def style_window(widget, template):
    """Keep neutral layout rules on the window; color and font-size rules live on bounded branches."""
    widget.setProperty('_codepulseWindowTemplate', template)
    # Theme-dependent and font-size declarations move to chrome branches and
    # message rows. The common ancestor of every historical row must never change
    # its stylesheet on theme OR font-size switches (a single setStyleSheet on
    # the top-level window repolishes every historical row and hidden panel).
    neutral = re.sub(r'[\w-]+\s*:[^;{}]*@\w+[^;{}]*(?:;|(?=\}))', '', template)
    neutral = re.sub(r'font-size\s*:[^;{}]*(?:;|(?=\}))', '', neutral, flags=re.I)
    widget.setStyleSheet(neutral)
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is not None:
        from codepulse.desktop.theme.desktop_scaling import apply_app_fonts
        apply_app_fonts(app)

def style_widget(widget, text: str, *, light: bool = False) -> None:
    """给控件设样式表，同时记住模板，供主题切换时整批重设。

    `text` 必须是**浅色档的字面量**；套深色档发生在 `css()` 里，只做一次。
    `light=True` 用于恒白弹层；模板在主题切换时保持原色。
    """
    widget.setProperty(STYLE_TEMPLATE_PROPERTY, text)
    widget.setProperty("_codepulseLightSurface", light)
    combined = (widget.property('_codepulseScopeStyle') or '') + text
    rendered = _substitute_light_tokens_cached(combined) if light else css(combined)
    rendered = _scaled_for(widget, rendered)
    if widget.styleSheet() != rendered:
        widget.setStyleSheet(rendered)


def apply_stylesheet(widget, text: str) -> None:
    """写一份**已经算好颜色**的样式表，字号档一并折进去。

    给自绘面板（`FileWorkspace.apply_palette` 那种整块 QSS）用：这些字符串不走
    `style_widget` 的模板登记，但同样需要按当前字号档渲染，否则 `hold()` 期间
    被抑制的 `StyleChange` 就没人补这一遍了。
    """
    rendered = _scaled_for(widget, text)
    if widget.styleSheet() != rendered:
        widget.setStyleSheet(rendered)


def _scaled_for(widget, rendered: str) -> str:
    """把排版缩放并进这次写入（见 `desktop_scaling.render_for`）。"""
    from codepulse.desktop.theme import desktop_scaling

    return desktop_scaling.render_for(widget, rendered)


# 子树级"恒白面板"标记：见 `make_light_island()`。
LIGHT_ISLAND_PROPERTY = "_codepulseLightIsland"


def make_light_island(root) -> None:
    """把一棵子树整体钉成"恒白面板"（设置窗用）。

    和 composer 白卡是同一套机制，区别只在作用范围——那里是逐个控件手工登记，
    这里一次覆盖整棵子树：

    * 每个控件的样式表模板用 `light=True` 重贴一遍。模板里存的本来就是**浅色档
      字面量**，所以这一步等于"深色档下也不翻档"，并登记 `_codepulseLightSurface`，
      之后 `refresh_widgets()` 同样不会再把它翻深；
    * 每个控件打上 `lightIsland`，绘制型控件（LiquidButton / LiquidPanel）在自己
      的 `paintEvent` 里据此走 `light_surface()`。

    必须在**整棵子树构建完成之后**调用一次；之后再新建的控件不在保护范围内。
    """
    from PySide6.QtWidgets import QWidget

    for widget in (root, *root.findChildren(QWidget)):
        widget.setProperty(LIGHT_ISLAND_PROPERTY, True)
        widget.setProperty("lightIsland", True)
        template = widget.property(STYLE_TEMPLATE_PROPERTY)
        if template:
            style_widget(widget, template, light=True)


class ThemeSlicer:
    """整树重贴的切片阀：任何子步骤之间问一句"该还事件循环了吗"。

    `refresh_widgets` 的循环切片只护住自己的循环；`apply_theme` 的收尾链
    （composer/顶栏图标/transcript 落账/automation 页/亚克力/scaling 收尾）
    之间没有天然缝隙，这些段接力起来照样把事件循环堵上一两百毫秒——圆环
    和忙线就是在这段接力的间隙里断档的。重贴开始时造一个，关键接缝处
    `tick()` 一下：累计工作满 `yield_ms` 就归还一次事件循环。
    """

    def __init__(self, yield_ms):
        self.yield_ms = yield_ms
        self._mark = perf_counter() if yield_ms else None

    def tick(self):
        if self._mark is None:
            return
        from PySide6.QtCore import QEventLoop
        from PySide6.QtWidgets import QApplication

        if (perf_counter() - self._mark) * 1000 >= self.yield_ms:
            # 只放行定时器/绘制，不吃鼠标键盘（与 refresh_widgets 同一口径）。
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            self._mark = perf_counter()


_restyle_depth = 0


def is_restyle_active() -> bool:
    """Return True while `refresh_widgets` is actively walking and slicing the tree."""
    return _restyle_depth > 0


def refresh_widgets(root=None, *, yield_ms: float | None = None, update_widgets: bool = True) -> None:
    """主题切换后重算所有登记过的样式表，并让绘制型控件重新上色。

    `yield_ms` 是给"屏幕上还有东西在自己动"的场景（视频、网页预览、进行中
    一轮的流光圆环/顶部忙线，见 `desktop_theme_transition.turn_animating`）准备的：
    一次整树重贴实测 104 次 `setStyleSheet`、合计 150–200ms，全程霸占 GUI 线程，
    期间视频帧只能排队、动画定时器一个都进不来——用户看到的就是"切主题把
    转圈冻住了"。给了这个值就每花掉这么多毫秒把事件循环跑一次
    （`ExcludeUserInputEvents`：不吃鼠标键盘，避免重入），
    让 Qt 有机会把积压的帧合成出去。默认 `None` 仍是原来的同步全量行为。
    """
    global _restyle_depth
    from PySide6.QtWidgets import QApplication, QWidget
    from shiboken6 import isValid
    from time import perf_counter

    from PySide6.QtCore import QEventLoop
    _restyle_depth += 1
    try:
        _refresh_widgets_inner(root, yield_ms=yield_ms, update_widgets=update_widgets,
                               QApplication=QApplication, QWidget=QWidget,
                               QEventLoop=QEventLoop, isValid=isValid, perf_counter=perf_counter)
    finally:
        _restyle_depth -= 1


def _refresh_widgets_inner(root, *, yield_ms, update_widgets, QApplication, QWidget, QEventLoop, isValid, perf_counter) -> None:
    slice_start = perf_counter()

    def _yield_if_due():
        # 遍历与重贴共用一把 8ms 切片刀：几千个控件的 findChildren 递归本身就是
        # 一段上百毫秒的同步块，不切片的话动画定时器照样被堵死。
        if yield_ms is not None and (perf_counter() - slice_start) * 1000 >= yield_ms:
            # 只放行定时器/绘制，不吃鼠标键盘：拖动中的输入不会被这次重排打断。
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            return True
        return False

    if root is None:
        widgets = QApplication.allWidgets()
    else:
        # Transcript contents can contain thousands of widgets, including warm
        # cached pages. Their owner updates rows as they enter the viewport.
        from PySide6.QtCore import Qt
        widgets, pending, boundaries = [], [root], []
        while pending:
            widget = pending.pop()
            # `yield_ms` 会让事件循环在遍历途中跑起来，控件可能在此期间被销毁。
            if not isValid(widget):
                continue
            if widget is not root and widget.property('_codepulseDeferredTheme'):
                boundaries.append(widget)
                # 边界不参与下面的遍历，但要能带着自己那份样式表随主题重算：
                # 万一将来有边界自己也持有 QSS，不至于停在旧色上。
                template = widget.property(STYLE_TEMPLATE_PROPERTY)
                if template:
                    combined = (widget.property('_codepulseScopeStyle') or '') + template
                    rendered = (_substitute_light_tokens_cached(combined)
                                if widget.property("_codepulseLightSurface") else css(combined))
                    rendered = _scaled_for(widget, rendered)
                    if widget.styleSheet() != rendered:
                        widget.setStyleSheet(rendered)
                continue
            widgets.append(widget)
            pending.extend(widget.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly))
            if _yield_if_due():
                slice_start = perf_counter()
        template = root.property('_codepulseWindowTemplate')
        if template:
            ancestors = {root}
            for boundary in boundaries:
                parent = boundary.parentWidget()
                while parent is not None and parent is not root:
                    ancestors.add(parent)
                    parent = parent.parentWidget()
            for widget in widgets:
                if widget not in ancestors and widget.parentWidget() in ancestors:
                    if not widget.property('_codepulseScopeStyle') and not widget.property('_codepulseStandaloneStyle'):
                        local = widget.property(STYLE_TEMPLATE_PROPERTY) or widget.styleSheet()
                        widget.setProperty('_codepulseScopeStyle', template)
                        widget.setProperty(STYLE_TEMPLATE_PROPERTY, local)
    for widget in widgets:
        # `yield_ms` 会让事件循环在遍历途中跑起来，控件可能在此期间被销毁。
        if not isValid(widget):
            continue
        template = widget.property(STYLE_TEMPLATE_PROPERTY)
        scoped = widget.property('_codepulseScopeStyle') or ''
        if template or scoped:
            combined = scoped + (template or '')
            rendered = (_substitute_light_tokens_cached(combined)
                        if widget.property("_codepulseLightSurface") else css(combined))
            rendered = _scaled_for(widget, rendered)
            if widget.styleSheet() != rendered:
                widget.setStyleSheet(rendered)
        if update_widgets:
            widget.update()
        refresh = getattr(widget, '_refresh_theme_palette', None)
        if callable(refresh):
            refresh()
        if yield_ms is not None and (perf_counter() - slice_start) * 1000 >= yield_ms:
            # 只放行定时器/绘制，不吃鼠标键盘：拖动中的输入不会被这次重排打断。
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            slice_start = perf_counter()
    for prop_name, refresh_fn in _surface_refreshers:
        for widget in widgets:
            if isValid(widget) and widget.property(prop_name):
                refresh_fn(widget)
    from codepulse.desktop.theme.desktop_tooltip import refresh_tooltip_theme
    refresh_tooltip_theme()


_surface_refreshers: list[tuple[str, object]] = []


def register_surface_refresher(prop_name: str, refresher) -> None:
    """Register an explicit root property refresher without importing higher UI layers."""
    entry = (prop_name, refresher)
    if entry not in _surface_refreshers:
        _surface_refreshers.append(entry)


def _settings_palette(t, *, card="sheet"):
    roles = {"page":"canvas", "shell":"canvas", "nav":"canvas", "panel":"sheet",
             "panel_end":"sheet", "field":"sheet", "border":"border", "soft":"hairline",
             "text":"ink", "muted":"muted", "sub":"ink_soft", "accent":"accent",
             "accent_end":"accent_strong", "focus":"focus", "selected":"selected", "hover":"hover",
             "text_selection":"text_selection", "text_selection_ink":"text_selection_ink",
             "primary_ink":"accent_ink", "checked":"checked", "checked_ink":"checked_ink",
             "preview":"sheet_alt", "preview_end":"field",
             "preview_border":"border_strong", "success":"positive", "success_bg":"positive_soft",
             "disabled":"faint", "mono":"muted", "danger":"danger", "danger_bg":"danger_soft",
             "line":"line", "line_strong":"line_strong", "live":"live",
             "danger_ink":"danger_ink", "wash":"wash",
             "border_strong":"border_strong",
             "faint":"faint", "ink_soft":"ink_soft", "ink":"ink",
             "positive":"positive", "warning":"warning", "warning_soft":"warning_soft",
             "accent_soft":"accent_soft", "sheet":"sheet",
             "card":card}
    return {role:t[token] for role, token in roles.items()}


LIGHT_PALETTE = _settings_palette(DESIGN_TOKENS[LIGHT], card="wash")
DARK_PALETTE = _settings_palette(DESIGN_TOKENS[DARK])


def settings_palette():
    if animation_enabled():
        return _settings_palette(tokens(), card="sheet" if is_dark() else "wash")
    return DARK_PALETTE if is_dark() else LIGHT_PALETTE


__all__ = [
    "DARK", "DARK_PALETTE", "DEFAULT_THEME", "DESIGN_TOKENS", "LIGHT", "LIGHT_ISLAND_PROPERTY",
    "LIGHT_PALETTE", "SYSTEM", "THEME_CHOICES", "accent", "apply_stylesheet", "color", "css",
    "current", "is_dark", "make_light_island", "paint_sidebar_row_background",
    "paint_switch", "paint_outline", "paint_surface",
    "refresh_widgets", "register_surface_refresher", "resolve", "set_theme", "settings_palette",
    "style_widget", "ThemeSlicer",
    "system_scheme_changed", "token", "token_color", "tokens", "border_pen", "outline_pen",
    "ANIMATION_TOKENS", "animation_enabled", "set_animation_theme",
    "animation_surface_color", "paint_animation_surface",
]
