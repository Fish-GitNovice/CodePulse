"""Shared black and white desktop palettes.

New presentation uses semantic tokens. Literal mapping below remains only for
older transcript/rendering consumers and backwards-compatible preference data.
The public desktop has two choices; legacy `system` values can still be read.
"""
from __future__ import annotations

import re
from contextlib import contextmanager

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette, QPen

from .desktop_typography import DARK_ERROR, DARK_INK, DARK_MUTED, LIGHT_ERROR, LIGHT_INK, LIGHT_MUTED

LIGHT = "light"
DARK = "dark"
SYSTEM = "system"
THEME_CHOICES = (
    ("浅色", LIGHT),
    ("深色", DARK),
)
DEFAULT_THEME = LIGHT
# Navigation, lists and text selections share neutral surfaces. Checked
# indicators have their own neutral fill so white ticks remain legible.
_LIGHT_SELECTION = '#ebebeb'
_DARK_SELECTION = '#2c303a'

# Semantic colors are independently tuned for white and black surfaces.
# User bubbles use a subdued surface; their text keeps the theme's normal ink.
# Interactive states use surface fills rather than extra focus outlines.
DESIGN_TOKENS = {'light': {'user_bg': '#e8f3ff', 'page': '#f6f7f9',
           'page_veil': '#f6f7f9',
           'window_bar': '#e9ecf0',
           'window_menu_hover': '#d6dbe2',
           'window_menu_pressed': '#c7ced8',
           'topbar': '#ffffff',
           # Sampled from the user's latest sidebar reference (2026-10-29).
           'sidebar': '#f7f7f7',
           'sidebar_veil': '#f7f7f7',
           'sidebar_hover': '#f0f0f0',
           'sidebar_selected': _LIGHT_SELECTION,
           # 侧栏会话行的"当前这条"底色：参考图给的是中性浅灰（不带蓝），
           # 压在 #f7f7f7 的侧栏上刚好一层。
           'session_selected': _LIGHT_SELECTION,
           'session_meta': '#757575',
           'sidebar_border': '#dde3e7',
           'canvas': '#ffffff',
           'canvas_veil': '#ffffff',
           'sheet': '#ffffff',
           'sheet_alt': '#f9fafb',
           'field': '#f5f7f9',
           'artifact_bg': '#f2f2f2',
           'shell_bg': '#f1f2f2',
           'shell_border': '#d9d9d9',
           'shell_ink': '#5f6263',
           'shell_scrollbar': '#d7d8d8',
           'artifact_hover': '#e7e7e7',
           'artifact_pressed': '#dddddd',
           'hover': '#f0f0f0',
           'window_hover': '#e1e1e1',
           'selected': _LIGHT_SELECTION,
           'checked': '#666666',
           'checked_ink': '#ffffff',
           'border': '#e3e8ed',
           'border_strong': '#cdd6df',
           'hairline': '#dde3e7',
           # 中性灰边框：设置页的卡片/输入框用它。带蓝调的 border 在整片白底上
           # 会泛出一层冷色，排一列卡片时尤其明显（参考稿是纯中性灰）。
           'line': '#e4e4e7',
           'line_strong': '#d6d6da',
           # 状态点用的鲜绿：positive 是"文字用的深绿"，压在白底上偏暗。
           'live': '#22c55e',
           # 卡片里的「删除」：danger 是给确认弹窗用的深砖红，压在白卡片上发闷，
           # 参考稿是一眼能认出的鲜红。
           'danger_ink': '#ef4444',
           # 内联面板的浅灰底：比 hover 更淡（#f5f5f7），白底页面上像一层薄雾，
           # 不会把面板压成"另一块灰色控件"。
           'wash': '#f5f5f7',
           'ink': '#111827',
           'ink_soft': '#4b5563',
           'muted': LIGHT_MUTED,
           'activity_ink': LIGHT_MUTED,
           'activity_hover': '#111827',
           'faint': '#9ca3af',
           'accent': '#2563eb',
           'accent_strong': '#1d4ed8',
           'accent_soft': '#e9effd',
           'accent_ink': '#ffffff',
           'positive': '#27845e',
           'positive_soft': '#eaf5ef',
           'warning': '#966d22',
           'warning_soft': '#faf3e5',
           'danger': '#c44750',
           'danger_soft': '#fceff0',
           'focus': '#737373',
           'code_bg': '#ffffff',
           'code_border': '#e3e8ed',
           'code_ink': '#111827',
           'inline_code': '#3f444b',
           'inline_code_accent': '#3b66a0',
           'shadow': '#000000',
           'white': '#ffffff',
           'code_comment': '#626d80',
           'code_key': '#d6336c',
           'code_string': '#2e7d32',
           'code_number': '#2e7d32',
           'code_keyword': '#7951b0',
           'code_method': '#225fa2',
           'code_type': '#176779'},
 'dark': {'user_bg': '#2b2b2b', 'page': '#0b0c0e',
          'page_veil': '#0b0c0e',
          'window_bar': '#0b0c0e',
          'window_menu_hover': '#343841',
          'window_menu_pressed': '#414754',
          'topbar': '#16181d',
          'sidebar': '#111317',
          'sidebar_veil': '#111317',
          'sidebar_hover': '#24272f',
          'sidebar_selected': _DARK_SELECTION,
          'session_selected': _DARK_SELECTION,
          'session_meta': '#8b919c',
          'sidebar_border': '#2b3038',
          'canvas': '#16181d',
          'canvas_veil': '#16181d',
          'sheet': '#1e2028',
          'sheet_alt': '#121418',
          'field': '#22252e',
          'artifact_bg': '#24272f',
          'shell_bg': '#242629',
          'shell_border': '#383a3d',
          'shell_ink': '#c5c6c7',
          'shell_scrollbar': '#505255',
          'artifact_hover': '#2e323c',
          'artifact_pressed': '#383d48',
          'hover': '#24272f',
          'window_hover': '#343841',
          'selected': _DARK_SELECTION,
          'checked': '#777777',
          'checked_ink': '#ffffff',
          'border': '#2b3038',
          'border_strong': '#3a424c',
          'hairline': '#2b3038',
          'line': '#2f333a',
          'line_strong': '#3d434c',
          'live': '#3ddc84',
          'danger_ink': '#f87171',
          'wash': '#1f2229',
          'ink': '#f3f4f6',
          'ink_soft': '#b0b7c3',
          'muted': DARK_MUTED,
          'activity_ink': DARK_MUTED,
          'activity_hover': '#f3f4f6',
          'faint': '#717b8b',
          'accent': '#3b82f6',
          'accent_strong': '#60a5fa',
          'accent_soft': '#1c2b46',
          'accent_ink': '#ffffff',
          'positive': '#65bd92',
          'positive_soft': '#1c332a',
          'warning': '#d6b475',
          'warning_soft': '#332d22',
          'danger': '#ed8790',
          'danger_soft': '#38252b',
          'focus': '#a3a3a3',
          'code_bg': '#0d0f13',
          'code_border': '#2b3038',
          'code_ink': '#e5e7eb',
          'inline_code': '#c6cbd2',
          'inline_code_accent': '#88a8d5',
          'shadow': '#000000',
          'white': '#ffffff',
          'code_comment': '#8e9bb0',
          'code_key': '#f783ac',
          'code_string': '#8ce99a',
          'code_number': '#8ce99a',
          'code_keyword': '#c8a1ed',
          'code_method': '#83bdf0',
          'code_type': '#83d3ce'}}

_TOKEN_NAME = re.compile(r"@([a-z_]+)")


def tokens() -> dict[str, str]:
    """当前生效档位的语义色板（浅色 / 深色）。"""
    return DESIGN_TOKENS[DARK if _dark else LIGHT]


def token(name: str, fallback: str = "") -> str:
    """按语义名取色：`token("ink")`。查不到时返回 fallback。"""
    return tokens().get(name, fallback)


def token_color(name: str, fallback: str = "#000000") -> QColor:
    return QColor(token(name, fallback))


def paint_sidebar_row_background(painter, rect):
    """Keep space and conversation row highlights on the same surface."""
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(token_color("session_selected"))
    painter.drawRoundedRect(rect, 7, 7)


def border_pen(name: str = "border") -> QPen:
    """A shared, one-physical-pixel outline for desktop surfaces."""
    return outline_pen(token_color(name))


def outline_pen(color: QColor | str) -> QPen:
    """Keep decorative strokes thin without changing icon or focus metrics."""
    pen = QPen(QColor(color), 1.0)
    pen.setCosmetic(True)
    return pen

# 深色档的显式覆盖：键 = 浅色档的字面量 (r,g,b,a)，值 = 深色档取值。
# 只放"结构色"——面板底、输入条、玻璃体与描边、边框；其余交给规则回退。
_EXPLICIT: dict[tuple[int, int, int, int], tuple[int, int, int, int]] = {
    # Neutral boundaries retain contrast in both themes.
    (165, 171, 179, 190): (134, 145, 160, 190),
    (182, 188, 196, 220): (118, 130, 147, 220),
    (193, 198, 205, 255): (91, 103, 119, 255),
    # ── 面板底（有背景图时的整片纱幕）────────────────────────
    (248, 249, 251, 108): (20, 23, 28, 168),
    (244, 245, 247, 96): (17, 20, 25, 160),
    (248, 249, 251, 106): (20, 23, 28, 166),
    # ── 侧栏（无背景图时的实体面）────────────────────────────
    (238, 247, 255, 185): (30, 36, 45, 235),
    (238, 249, 255, 157): (26, 31, 39, 231),
    (229, 243, 255, 177): (28, 34, 43, 233),
    # ── 侧栏（有背景图时压在图片上的白纱）────────────────────
    (255, 255, 255, 86): (14, 17, 21, 170),
    (255, 255, 255, 70): (12, 15, 19, 164),
    (255, 255, 255, 80): (14, 17, 21, 168),
    # ── 侧栏内侧描边：浅色是"高光 + 冷色阴影"，深色反过来 ─────
    (255, 255, 255, 215): (255, 255, 255, 42),
    (255, 255, 255, 155): (255, 255, 255, 32),
    (105, 143, 182, 60): (0, 0, 0, 120),
    (70, 107, 146, 36): (0, 0, 0, 80),
    # ── 输入条 ─────────────────────────────────────────────
    (255, 255, 255, 252): (38, 43, 50, 250),
    (253, 253, 254, 247): (31, 36, 42, 246),
    (220, 223, 228, 220): (255, 255, 255, 34),
    # ── 玻璃控件（paint_lens）：体 ───────────────────────────
    (255, 255, 255, 208): (62, 68, 77, 236),
    (255, 255, 255, 185): (56, 62, 70, 232),
    (250, 251, 252, 170): (50, 56, 64, 228),
    (250, 251, 252, 148): (45, 50, 58, 224),
    (239, 242, 246, 182): (41, 46, 53, 230),
    (239, 242, 246, 160): (37, 42, 49, 226),
    # ── 玻璃控件：描边 ─────────────────────────────────────
    (176, 200, 225, 145): (140, 168, 200, 120),
    (176, 200, 225, 112): (130, 158, 190, 96),
    (140, 171, 202, 175): (120, 150, 186, 150),
    (140, 171, 202, 132): (110, 140, 176, 124),
    # ── 弹层／卡片：浅色实体面 ───────────────────────────────
    (250, 252, 255, 212): (44, 50, 58, 236),
    (241, 246, 250, 196): (38, 44, 51, 230),
    (234, 241, 249, 204): (34, 40, 47, 232),
    (246, 248, 251, 250): (36, 42, 49, 248),
    (241, 245, 249, 68): (255, 255, 255, 20),
    (245, 247, 249, 115): (24, 28, 34, 200),
    # ── 消息气泡 / 代码块卡片 ────────────────────────────────
    (235, 246, 255, 246): (34, 40, 48, 244),
    (218, 235, 253, 239): (31, 37, 44, 240),
    (240, 245, 249, 250): (36, 42, 49, 248),
    (219, 235, 252, 212): (33, 39, 47, 236),
    (230, 237, 245, 255): (38, 44, 52, 248),
    (230, 237, 245, 55): (255, 255, 255, 16),
    (234, 237, 241, 170): (52, 58, 67, 200),
    (237, 240, 244, 170): (52, 58, 67, 200),
    (241, 244, 247, 195): (46, 52, 60, 225),
    (246, 251, 255, 245): (36, 43, 51, 246),
    (238, 243, 250, 255): (40, 46, 54, 250),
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
    (224, 225, 228, 255): (56, 63, 72, 255),    # 卡片描边（比卡底亮一档）
    (237, 243, 255, 255): (43, 58, 84, 255),    # 置顶开关选中底：浅蓝 → 暗蓝
    # ── 视图选中 / 悬停（列表）───────────────────────────────
    (248, 252, 255, 175): (255, 255, 255, 20),
    (214, 232, 251, 232): (44, 58, 76, 230),
    (211, 220, 230, 125): (255, 255, 255, 26),
    (206, 216, 229, 155): (58, 72, 92, 200),
    (151, 187, 225, 180): (94, 132, 180, 160),
    (252, 253, 255, 208): (44, 50, 58, 232),
    (238, 242, 246, 130): (255, 255, 255, 22),
    (221, 227, 233, 140): (255, 255, 255, 24),
    (159, 172, 188, 100): (120, 138, 160, 90),
    (117, 132, 150, 185): (110, 128, 150, 190),
    (100, 118, 139, 225): (96, 114, 136, 230),
    (126, 143, 160, 95): (150, 166, 184, 70),
    (126, 143, 160, 140): (160, 176, 194, 110),
    (204, 85, 95, 190): (198, 74, 84, 200),
    (198, 80, 90, 145): (204, 84, 94, 160),
    (244, 250, 255, 211): (40, 46, 54, 232),
    (226, 240, 255, 222): (36, 50, 68, 226),
    (145, 184, 224, 165): (86, 122, 164, 150),
    (117, 153, 190, 92): (255, 255, 255, 18),
    (62, 118, 170, 240): (86, 148, 208, 240),
    # ── 不挂在控件上的两处：亚克力着色 / 壁纸预览衬底 ─────────
    # 亚克力 tint 是塞给 DWM 的值（`apply_acrylic`）。浅色档几乎是全透明的暖白，
    # 深色档必须换成压暗的冷黑——照抄浅色档的话，深色界面背后会透出一片发亮的壁纸。
    (242, 243, 245, 16): (20, 23, 28, 48),
    # 壁纸预览那张圆角卡片的衬底（`WallpaperCanvas.paintEvent`）。
    # 不能交给"冷色降亮度"的规则回退：那是给描边用的，225/230/236 落进去会算出
    # 101/115/132 这种中调蓝灰，压在深色设置窗里依然发亮。
    (225, 230, 236, 255): (24, 27, 32, 255),
}

# 浅色档的文本色（与 desktop_typography 同源）与深色档对应值。
# 这张表同时是 `css()`（样式表里的 #rrggbb）与 `color("#rrggbb")` 的查表依据，
# 所以**凡是"字符串取色"用到的浅色字面量都要登记在这里**；漏一个，
# 那个控件在深色档就会保持浅色（语法高亮与上下文环的状态色就栽过这个跟头）。
_TEXT_DARK = {
    LIGHT_INK: DARK_INK,
    LIGHT_MUTED: DARK_MUTED,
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
    (255, 255, 255): (36, 42, 49),
    (244, 250, 255): (40, 46, 54),
    (226, 240, 255): (36, 50, 68),
    (145, 184, 224): (86, 122, 164),
    (221, 227, 233): (52, 58, 66),
    (238, 242, 246): (44, 49, 57),
    (248, 252, 255): (44, 50, 58),
    (214, 232, 251): (44, 58, 76),
    (206, 216, 229): (58, 72, 92),
    (211, 220, 230): (52, 62, 78),
    (151, 187, 225): (94, 132, 180),
    (126, 143, 160): (150, 166, 184),
    (117, 132, 150): (110, 128, 150),
    (100, 118, 139): (96, 114, 136),
    (159, 172, 188): (120, 138, 160),
    (204, 85, 95): (198, 74, 84),
    (230, 237, 242): (44, 49, 57),
    (150, 175, 200): (96, 124, 158),
    (105, 120, 135): (255, 255, 255),
    # 顶栏（浅底 → 深底）。注意"栏底 / 下边框 / 悬停块"三者必须各自不同档，
    # 否则深色档里边框和悬停都退化成同一个颜色、等于没有。
    (250, 250, 250): (36, 42, 49),      # 栏底
    (236, 237, 239): (56, 63, 72),      # 下边框（比栏底亮一档）
    (236, 238, 241): (47, 54, 63),      # 图标按钮悬停块
    (240, 242, 244): (47, 54, 63),      # 胶囊悬停块
    (217, 220, 224): (98, 110, 125),    # 胶囊描边
    (173, 181, 191): (130, 142, 160),
    (251, 231, 240): (58, 40, 52),      # Spark 徽标底
    # 置顶摘要卡：悬停块与分隔线（CSS 字面量走这张表）。
    (245, 246, 248): (47, 54, 63),      # 卡内按钮悬停
    (236, 236, 238): (47, 54, 63),      # 卡内分隔线（比描边更接近卡底，更轻）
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
        pass
    return current()


def set_theme(name: str, *, app=None) -> str:
    """切换主题并把文本色同步给 typography；返回真正生效的档位。"""
    global _dark
    chosen = resolve(name, app=app)
    _dark = chosen == DARK
    from . import desktop_typography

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
        palette.setColor(group, QPalette.ColorRole.Highlight, token_color('selected'))
        palette.setColor(group, QPalette.ColorRole.HighlightedText, token_color('ink'))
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
    from . import desktop_typography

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
    return _TOKEN_NAME.sub(lambda match: palette.get(match.group(1), match.group(0)), text)


def css(text: str) -> str:
    """样式表字符串的主题化：语义 token、`rgba()` 与 `#rrggbb` 都过一遍。"""
    text = _substitute_tokens(text, tokens())
    if not _dark:
        return text

    def rgba(match: re.Match) -> str:
        r, g, b = (int(match.group(i)) for i in (1, 2, 3))
        a = int(match.group(4)) if match.group(4) is not None else 255
        nr, ng, nb, na = _map(r, g, b, a)
        return f"rgb({nr},{ng},{nb})" if na >= 255 else f"rgba({nr},{ng},{nb},{na})"

    def hexcode(match: re.Match) -> str:
        raw = match.group(1)
        lower = "#" + raw.lower()
        if lower in _TEXT_DARK:
            return _TEXT_DARK[lower]
        if raw.lower() in _DARK_HEX:
            # 已经是深色档的值：原样返回（幂等）。
            return lower
        r, g, b = (int(raw[i:i + 2], 16) for i in (0, 2, 4))
        nr, ng, nb = _SURFACE_DARK.get((r, g, b)) or _map(r, g, b, 255)[:3]
        return f"#{nr:02x}{ng:02x}{nb:02x}"

    return _HEX.sub(hexcode, _RGBA.sub(rgba, text))


# 样式表「模板」存在控件的动态属性上：主题切换时只要遍历一遍控件树，
# 把模板重新过一遍调色板即可。用属性而不是全局列表，是因为属性的寿命
# 跟着控件走——控件销毁就自然消失，不会留下一堆悬空的强引用。
STYLE_TEMPLATE_PROPERTY = "_codepulseThemeStyle"

def style_window(widget, template):
    """Keep metrics on the window; apply color rules to bounded chrome branches."""
    widget.setProperty('_codepulseWindowTemplate', template)
    # Theme-dependent declarations move to chrome branches and message rows.
    # The common ancestor of every historical row never changes its stylesheet.
    neutral = re.sub(r'[\w-]+\s*:[^;{}]*@\w+[^;{}]*(?:;|(?=\}))', '', template)
    widget.setStyleSheet(neutral)

def style_widget(widget, text: str, *, light: bool = False) -> None:
    """给控件设样式表，同时记住模板，供主题切换时整批重设。

    `text` 必须是**浅色档的字面量**；套深色档发生在 `css()` 里，只做一次。
    `light=True` 用于恒白弹层；模板在主题切换时保持原色。
    """
    widget.setProperty(STYLE_TEMPLATE_PROPERTY, text)
    widget.setProperty("_codepulseLightSurface", light)
    combined = (widget.property('_codepulseScopeStyle') or '') + text
    rendered = _substitute_tokens(combined, DESIGN_TOKENS[LIGHT]) if light else css(combined)
    if widget.styleSheet() != rendered:
        widget.setStyleSheet(rendered)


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


def refresh_widgets(root=None) -> None:
    """主题切换后重算所有登记过的样式表，并让绘制型控件重新上色。"""
    from PySide6.QtWidgets import QApplication, QWidget

    if root is None:
        widgets = QApplication.allWidgets()
    else:
        # Transcript contents can contain thousands of widgets, including warm
        # cached pages. Their owner updates rows as they enter the viewport.
        from PySide6.QtCore import Qt
        widgets, pending, boundaries = [], [root], []
        while pending:
            widget = pending.pop()
            if widget is not root and widget.property('_codepulseDeferredTheme'):
                boundaries.append(widget)
                continue
            widgets.append(widget)
            pending.extend(widget.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly))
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
                    if not widget.property('_codepulseScopeStyle'):
                        local = widget.property(STYLE_TEMPLATE_PROPERTY) or widget.styleSheet()
                        widget.setProperty('_codepulseScopeStyle', template)
                        widget.setProperty(STYLE_TEMPLATE_PROPERTY, local)
    for widget in widgets:
        template = widget.property(STYLE_TEMPLATE_PROPERTY)
        scoped = widget.property('_codepulseScopeStyle') or ''
        if template or scoped:
            combined = scoped + (template or '')
            rendered = (_substitute_tokens(combined, DESIGN_TOKENS[LIGHT])
                        if widget.property("_codepulseLightSurface") else css(combined))
            if widget.styleSheet() != rendered:
                widget.setStyleSheet(rendered)
        widget.update()
    # Settings use their own explicit light/dark palette, rather than the
    # wallpaper-oriented color conversion used by the chat surfaces.
    from .desktop_settings_style import ROOT_PROPERTY, refresh_surface
    for widget in widgets:
        if widget.property(ROOT_PROPERTY):
            refresh_surface(widget)


__all__ = [
    "DARK", "DEFAULT_THEME", "DESIGN_TOKENS", "LIGHT", "LIGHT_ISLAND_PROPERTY",
    "SYSTEM", "THEME_CHOICES", "accent", "color", "css", "current", "is_dark",
    "make_light_island", "paint_sidebar_row_background", "refresh_widgets", "resolve", "set_theme", "style_widget",
    "system_scheme_changed", "token", "token_color", "tokens", "border_pen", "outline_pen",
]
