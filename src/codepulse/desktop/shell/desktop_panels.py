"""Desktop context meter and settings.

The glass widget kit lives in :mod:`codepulse.desktop.desktop_glass`, so this module
imports it lazily — desktop_glass builds these components, and a module-level
import would be circular.
"""
from __future__ import annotations

import math
import weakref
from dataclasses import replace
from pathlib import Path

from codepulse.desktop import ASSETS

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from codepulse.compact.budget import compaction_threshold
from codepulse.config import effective_config_path
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS, tool_label
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.desktop.theme.desktop_popup import style_combo_popup
from codepulse.desktop.theme.desktop_tooltip import TOOLTIP_BG, TOOLTIP_FG
from codepulse.desktop.settings.desktop_settings_window import FloatingSettingsWindow
from codepulse.desktop.theme.desktop_wallpaper import WallpaperCanvas, compose_background
from codepulse.llm.validator import resolve_context_window
from codepulse.preferences import (
    APPEARANCE_FIELDS,
    CHAT_FONT_CHOICES,
    PREFERENCE_FIELDS,
    Preferences,
    load_preferences,
    preferences_from_mapping,
    save_preferences,
)

PERMISSION_TITLES = (
    ("default", "默认"),
    ("bypassPermissions", "完全访问"),
)


def _ui():
    from codepulse.desktop import desktop_glass

    return desktop_glass


def tokens_text(value: int) -> str:
    """Compact token counts: whole thousands lose the decimal, like 258k."""
    value = int(value)
    for unit, size in (("M", 1_000_000), ("k", 1_000)):
        if value >= size:
            scaled = value / size
            return f"{scaled:.1f}{unit}" if abs(scaled - round(scaled)) > 0.05 else f"{round(scaled)}{unit}"
    return str(value)


def row_label(text: str, *, muted: bool = False, wrap: bool = False, size: int = 13,
              bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(wrap)
    label.setTextFormat(Qt.TextFormat.PlainText)
    # 模板一律存**浅色档**字面量，交给 `style_widget` 决定要不要翻深色档。
    # 以前是就地写 `typography.INK`（当前档位的值）且不登记，于是既躲开了主题
    # 刷新，也让设置窗这类"恒白面板"上的字留着深色档的浅墨（白底白字）。
    theme.style_widget(
        label,
        f"background: transparent; border: none;"
        f" color: {typography.LIGHT_MUTED if muted else typography.LIGHT_INK};"
        f" font-size: {size}px;" + (" font-weight: 700;" if bold else ""),
    )
    return label


def _format_compact_tokens(n: int) -> str:
    n = max(0, int(n))
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


class _SegmentedBar(QWidget):
    """圆角彩色分段进度条，用于上下文构成与缓存命中可视化。"""

    def __init__(self, parent=None, height: int = 6):
        super().__init__(parent)
        self._segments: list[tuple[float, QColor]] = []
        self.setFixedHeight(height)

    def set_segments(self, segments: list[tuple[float, QColor]]) -> None:
        self._segments = [(max(0.0, float(r)), c) for r, c in segments if r > 0]
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            radius = rect.height() / 2.0
            clip = QPainterPath()
            clip.addRoundedRect(rect, radius, radius)
            painter.setClipPath(clip)
            track = QColor(255, 255, 255, 18) if theme.is_dark() else QColor(0, 0, 0, 14)
            painter.fillRect(rect, track)
            x = rect.left()
            gap = 1.5
            for idx, (ratio, colour) in enumerate(self._segments):
                seg_w = rect.width() * min(1.0, ratio)
                if seg_w < 2.0:
                    seg_w = 2.0
                if x >= rect.right():
                    break
                draw_w = min(seg_w, rect.right() - x)
                if idx > 0 and x + gap < rect.right():
                    x += gap
                    draw_w = max(1.0, min(seg_w, rect.right() - x))
                painter.fillRect(QRectF(x, rect.top(), draw_w, rect.height()), colour)
                x += draw_w


class _Swatch(QWidget):
    """指标行前的小色块：抗锯齿自绘，不用 QFrame + 样式表。

    `border-radius` 走控件样式渲染，不做抗锯齿：小方块在 150% 缩放下四个角会
    毛成台阶，圆点把半径写成 4（差半个像素）也还是方角。自绘之后方角与正圆都由
    QPainter 平滑输出，浅色 / 深色两套主题共用同一套几何。

    两道细节都是为了「放大看也干净」：

    - 边长取 **10 逻辑像素**（偶数）：1 / 1.5 / 2 倍缩放下物理像素都是整数，
      不会出现半颗像素——那正是「一边圆、一边方」的来源。
    - 方形不用 `drawRoundedRect`，用超椭圆（squircle）：它从直边到拐角是连续
      曲率，圆弧拼接在 10px 见方时能明显看出一道「折」。
    """

    SIZE = 10
    #: 超椭圆阶数。2 是椭圆，越大越方；4 是 iOS 图标那一档的曲率。
    SQUIRCLE_POWER = 4.0
    #: 采样点数。10 逻辑像素的块每段折线不到 0.4 物理像素，抗锯齿后与真曲线无差。
    _SQUIRCLE_STEPS = 64

    def __init__(self, colour: str, *, dot: bool = False, parent=None):
        super().__init__(parent)
        self._colour = QColor(colour)
        self._dot = dot
        self._path: tuple[tuple[float, float, float], QPainterPath] | None = None
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # 只画色块本身，其余像素留给卡片底色，不要系统先刷一层。
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def _shape_rect(self) -> QRectF:
        """把色块吸附到整数物理像素上，并在控件里居中。

        控件宽高按逻辑像素给，150% 缩放下 10 逻辑 = 15 物理像素，边缘正好压在
        像素边界之间：四条边各吃到半颗像素，而且取整方向不一致时就成了「左上圆、
        右下偏方」。这里按物理像素取整、优先取偶数边长（圆心落在像素格点上，
        上下左右的抗锯齿完全对称）。
        """
        dpr = self.devicePixelRatioF() or 1.0
        side_px = int(self.width() * dpr + 1e-6)
        if side_px % 2:
            side_px -= 1
        side = max(1, side_px) / dpr
        return QRectF((self.width() - side) / 2.0, (self.height() - side) / 2.0, side, side)

    def _squircle(self, rect: QRectF) -> QPainterPath:
        """超椭圆路径（按控件尺寸缓存，重绘不重算）。"""
        key = (round(rect.x(), 3), round(rect.y(), 3), round(rect.width(), 3))
        if self._path is not None and self._path[0] == key:
            return self._path[1]
        centre = rect.center()
        half = rect.width() / 2.0
        power = 2.0 / self.SQUIRCLE_POWER
        path = QPainterPath()
        for i in range(self._SQUIRCLE_STEPS):
            theta = 2.0 * math.pi * i / self._SQUIRCLE_STEPS
            cos_t, sin_t = math.cos(theta), math.sin(theta)
            x = centre.x() + half * math.copysign(abs(cos_t) ** power, cos_t)
            y = centre.y() + half * math.copysign(abs(sin_t) ** power, sin_t)
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        path.closeSubpath()
        self._path = (key, path)
        return path

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._colour)
            rect = self._shape_rect()
            if self._dot:
                painter.drawEllipse(rect)
            else:
                painter.drawPath(self._squircle(rect))


class _CountPill(QWidget):
    """标题行右侧的小胶囊：「已压缩 2 次」。

    自绘而不是 `QLabel` + 样式表：`border-radius` 走控件样式渲染不做抗锯齿，
    这一档小胶囊在 150% 缩放下上下两端会毛。底色取 `composer_hover`（和输入栏
    模型 / 权限胶囊同一档灰），文字用 `muted`——它是读数，不该跟标题抢注意力。
    """

    PAD_X = 8
    PAD_Y = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self._text = ""
        self._font = typography.control_font(11)
        # 纯展示：按压该落到卡片上（卡面要能圈选、也不该被这枚小胶囊挡住）。
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.hide()

    def _ink(self):
        """字形外接框（相对基线）。度量交给同一个 font metrics，不手写魔数。"""
        metrics = QFontMetricsF(self._font, self)
        ink = metrics.tightBoundingRect(self._text)
        return metrics, ink if not ink.isEmpty() else metrics.boundingRect(self._text)

    def set_count(self, count: int) -> None:
        """次数为 0 时整枚胶囊不出现（图一那种「没压缩过」的状态）。"""
        text = f"已压缩 {count} 次" if count > 0 else ""
        if text == self._text:
            return
        self._text = text
        if not text:
            self.hide()
            return
        metrics, ink = self._ink()
        # 高度按「字形高度 + 上下等距内边距」算，不用行盒高度：行盒给西文下伸留的
        # 空间会把胶囊撑高，中文就只有上半段空、下半段挤，看着没对齐。
        self.setFixedSize(
            int(metrics.horizontalAdvance(text) + 0.5) + self.PAD_X * 2,
            int(ink.height() + 0.5) + self.PAD_Y * 2,
        )
        self.show()

    def paintEvent(self, event):
        if not self._text:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("composer_hover"))
            radius = self.height() / 2.0
            # 纯填充不做半像素内缩：内缩在 150% 缩放下会被取整成「上边多、下边少」
            # 的 1px 偏移，胶囊就比左侧标题高一线。
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
            painter.setFont(self._font)
            painter.setPen(theme.token_color("muted"))
            metrics, ink = self._ink()
            # 基线定位：让字形墨迹（不是行盒）落在胶囊的正中。
            baseline = self.height() / 2.0 - (ink.top() + ink.bottom()) / 2.0
            painter.drawText(QPointF((self.width() - metrics.horizontalAdvance(self._text)) / 2.0, baseline),
                             self._text)


def _context_breakdown(window, used: int, window_tokens: int) -> tuple[list[tuple[str, int, str, bool]], list[tuple[str, int, str]]]:
    """上下文窗口构成拆分：四类历史单位按占比分摊真实用量。

    「已使用」取自上一轮真实 usage 锚点；四类单位取自
    Conversation.unit_breakdown()，按占比把 used 分摊到四类（最大余数法
    找零，行数据仍可加总对账）。系统提示与工具定义在桌面端拿不到可靠的
    实测口径，不单列——与其常驻一行 0，不如不占这一行。
    """
    conversation = getattr(window, "conversation", None)
    text_u = thinking_u = tool_u = attach_u = 0
    if conversation is not None and getattr(conversation, "history", None):
        try:
            text_u, thinking_u, tool_u, attach_u = conversation.unit_breakdown()
        except Exception:
            # 拆不出来时按“全部是正文”兜底，弹层宁可失真也不留空白。
            text_u = used

    parts_sum = text_u + thinking_u + tool_u + attach_u

    if used <= 0:
        text_t = thinking_t = tool_t = attach_t = 0
    elif parts_sum <= 0:
        # 拆不出来时按“全部是正文”兜底，弹层宁可失真也不留空白。
        text_t, thinking_t, tool_t, attach_t = used, 0, 0, 0
    else:
        scale = used / parts_sum
        shares = [text_u * scale, thinking_u * scale, tool_u * scale, attach_u * scale]
        floored = [int(v) for v in shares]
        # 最大余数法找零，四类加起来正好等于真实用量。
        order = sorted(range(4), key=lambda i: shares[i] - floored[i], reverse=True)
        for i in order[:used - sum(floored)]:
            floored[i] += 1
        text_t, thinking_t, tool_t, attach_t = floored

    remaining = max(0, window_tokens - used)
    rows: list[tuple[str, int, str, bool]] = [
        ("对话消息", text_t, "#5B8DEF", False),
        ("思考过程", thinking_t, "#9B7EDE", False),
        ("工具调用与结果", tool_t, "#E69B5C", False),
        ("附件与图片", attach_t, "#56B89A", False),
        ("剩余空间", remaining, "", True),
    ]

    cache_read = max(0, int(getattr(window, "cache_read_tokens", 0) or 0))
    incoming = max(0, int(getattr(window, "total_input_tokens", 0) or 0))
    cache_rows: list[tuple[str, int, str]] = []
    if cache_read > 0 or incoming > 0:
        cache_rows = [
            ("缓存复用上下文", cache_read, "#5B8DEF"),
            ("非缓存输入", incoming, "#E69B5C"),
        ]
    return rows, cache_rows


class ContextPopup(QWidget):
    """上下文窗口分解浮层卡片（对标现代上下文明细视图）。

    卡片自己接住鼠标：读数可圈选复制，点在卡面上不会收起；只有点外面、
    按 Esc 或再点一次圆环才收。
    """

    RADIUS = 14
    TAIL = 0
    CARD_WIDTH = 296

    def __init__(self, parent=None):
        super().__init__(parent)
        # 卡片是「可读、可圈选」的：鼠标事件必须落在卡面上，文字才能选中复制。
        # 以前这里设了 `WA_TransparentForMouseEvents`，点卡片的那一下会穿透到
        # 下面的对话区，钉住态的应用级过滤器把它当「点外面」直接收掉——用户
        # 看到的就是「点弹窗，弹窗消失」。
        self.setVisible(False)
        self._tip_x = 0
        self.setFixedWidth(self.CARD_WIDTH)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self._title = QLabel("上下文窗口", self)
        #: 标题右侧的「已压缩 N 次」；没压缩过就不显示。
        self._compact_pill = _CountPill(self)
        title_row.addWidget(self._title)
        title_row.addStretch(1)
        title_row.addWidget(self._compact_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(title_row)

        summary = QHBoxLayout()
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(8)
        self.usage = QLabel("", self)
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        self._fraction = QLabel("", self)
        self._fraction.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        summary.addWidget(self.usage, 1)
        summary.addWidget(self._fraction)
        root.addLayout(summary)

        self._main_bar = _SegmentedBar(self, height=6)
        root.addWidget(self._main_bar)

        self._rows_box = QVBoxLayout()
        self._rows_box.setContentsMargins(0, 2, 0, 0)
        self._rows_box.setSpacing(7)
        root.addLayout(self._rows_box)

        self._cache_divider = QFrame(self)
        self._cache_divider.setFixedHeight(1)
        root.addWidget(self._cache_divider)

        self._cache_bar = _SegmentedBar(self, height=6)
        root.addWidget(self._cache_bar)

        self._cache_rows_box = QVBoxLayout()
        self._cache_rows_box.setContentsMargins(0, 2, 0, 0)
        self._cache_rows_box.setSpacing(6)
        root.addLayout(self._cache_rows_box)

        self._row_widgets: list[QWidget] = []
        self._cache_widgets: list[QWidget] = []
        self._sync_ink()
        for label in (self._title, self.usage, self._fraction):
            self._selectable(label)

    @staticmethod
    def _selectable(label: QLabel) -> QLabel:
        """让卡片上的读数能像普通文本一样圈选复制。"""
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _clear_box(self, box: QVBoxLayout, store: list[QWidget]) -> None:
        while store:
            w = store.pop()
            box.removeWidget(w)
            w.hide()
            w.setParent(None)
            w.deleteLater()

    def _make_metric_row(self, name: str, tokens: int, pct: float, colour: str,
                         *, is_remaining: bool = False, dot_round: bool = False,
                         show_tokens: bool = True) -> QWidget:
        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        swatch = _Swatch("#34343A" if (is_remaining and theme.is_dark()) else
                         ("#E4E4E7" if is_remaining else colour),
                         dot=dot_round, parent=row)
        layout.addWidget(swatch, 0, Qt.AlignmentFlag.AlignVCenter)

        ink = theme.token("ink")
        muted = theme.token("muted")
        font_css = typography.font_css()

        lbl = QLabel(name, row)
        lbl.setStyleSheet(f"background:transparent; border:none; color:{ink}; font-size:12.5px; font-weight:400; font-family:{font_css};")
        layout.addWidget(self._selectable(lbl), 1)

        if show_tokens:
            tok = QLabel(_format_compact_tokens(tokens), row)
            tok.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            tok.setStyleSheet(f"background:transparent; border:none; color:{muted}; font-size:12px; font-weight:400; font-family:{font_css};")
            layout.addWidget(self._selectable(tok))

        pct_lbl = QLabel(f"{pct:.1f}%", row)
        pct_lbl.setFixedWidth(44)
        pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        pct_lbl.setStyleSheet(f"background:transparent; border:none; color:{ink}; font-size:12px; font-weight:500; font-family:{font_css};")
        layout.addWidget(self._selectable(pct_lbl))
        return row

    def set_values(self, used: int, window_tokens: int, threshold: int, hit: int,
                   show_usage: bool = True, *, breakdown=None, cache_stats=None,
                   compactions: int = 0) -> None:
        used = max(0, int(used))
        window_tokens = max(1, int(window_tokens))
        percent = used / window_tokens * 100
        self._sync_ink()
        # 次数即本会话真正生效过的压缩次数（见 ContextManager.acompact）。
        self._compact_pill.set_count(int(compactions or 0))

        if used <= 0:
            self.usage.setText("上下文尚未使用")
            self._fraction.setText(_format_compact_tokens(window_tokens) if show_usage else "")
        else:
            suffix = " · 已达压缩阈值" if (threshold and used >= threshold) else ""
            self.usage.setText(f"已使用 {percent:.1f}%{suffix}")
            self._fraction.setText(
                f"{_format_compact_tokens(used)} / {_format_compact_tokens(window_tokens)}" if show_usage else ""
            )

        if breakdown is None:
            breakdown = [
                ("上下文消息", used, "#2563eb", False),
                ("剩余空间", max(0, window_tokens - used), "", True),
            ] if used > 0 else [("剩余空间", window_tokens, "", True)]

        self._clear_box(self._rows_box, self._row_widgets)
        segments: list[tuple[float, QColor]] = []
        for name, tokens, colour, is_rem in breakdown:
            if not is_rem and tokens <= 0:
                # 0 的分类行跟它的色块一样不出现——常驻一行“0 0.0%”没有信息量。
                continue
            pct = tokens / window_tokens * 100
            if not is_rem and tokens > 0:
                segments.append((tokens / window_tokens, QColor(colour)))
            w = self._make_metric_row(name, tokens, pct, colour, is_remaining=is_rem, show_tokens=show_usage)
            self._rows_box.addWidget(w)
            self._row_widgets.append(w)
        self._main_bar.set_segments(segments)

        self._clear_box(self._cache_rows_box, self._cache_widgets)
        has_cache = bool(cache_stats) and show_usage
        self._cache_divider.setVisible(has_cache)
        self._cache_bar.setVisible(has_cache)
        if has_cache:
            total_cache_io = sum(t for _, t, _ in cache_stats) or 1
            c_segs: list[tuple[float, QColor]] = []
            for name, tokens, colour in cache_stats:
                pct = tokens / total_cache_io * 100
                if tokens > 0:
                    c_segs.append((tokens / total_cache_io, QColor(colour)))
                w = self._make_metric_row(name, tokens, pct, colour, dot_round=True, show_tokens=True)
                self._cache_rows_box.addWidget(w)
                self._cache_widgets.append(w)
            self._cache_bar.set_segments(c_segs)

        self._relayout_after_rebuild()

    def _relayout_after_rebuild(self) -> None:
        """重建行之后先让新行真正「可见」，再量卡片尺寸。

        卡片可以在**已经可见**的状态下被刷新（钉住后再次悬停、换模型、
        会话切回来）：这时新建的行还是"刚挂上布局、尚未 show"的控件，
        布局量尺寸会把它们当隐藏控件跳过，`adjustSize()` 于是把卡片压回
        只剩表头的高度——接着行才被显示出来，但卡片没再长回去，明细就整片
        被裁掉。表现是"只有『上下文窗口』和条形图，下面几行不见了"，而且
        上一帧更高的卡片残影还留在屏幕上。所以顺序固定成：
        show 新行 → 激活布局 → 再 adjustSize。
        """
        for widget in (*self._row_widgets, *self._cache_widgets):
            widget.show()
        layout = self.layout()
        if layout is not None:
            layout.activate()
        self.adjustSize()

    def show_at(self, anchor: QPoint) -> None:
        self.adjustSize()
        self._sync_ink()
        window = self.parentWidget()
        x = anchor.x() - self.width() // 2
        y = anchor.y() - self.height() - 10
        if window is not None:
            x = max(8, min(x, window.width() - self.width() - 8))
            y = max(8, y)
        self.move(x, y)
        self._tip_x = max(11, min(self.width() - 11, anchor.x() - x))
        self.update()
        self.raise_()
        self.show()

    def _sync_ink(self) -> None:
        ink = theme.token("ink")
        muted = theme.token("muted")
        border = theme.token("border")
        font_css = typography.font_css()
        self._title.setStyleSheet(
            f"background:transparent; border:none; color:{muted}; font-size:12px; font-weight:500; font-family:{font_css};"
        )
        self.usage.setStyleSheet(
            f"background:transparent; border:none; color:{ink}; font-size:13px; font-weight:600; font-family:{font_css};"
        )
        self._fraction.setStyleSheet(
            f"background:transparent; border:none; color:{muted}; font-size:12px; font-weight:400; font-family:{font_css};"
        )
        self._cache_divider.setStyleSheet(f"background:{border}; border:none;")
        # 胶囊的底色 / 字色在 paintEvent 里按 token 取，换主题后重画一次即可。
        self._compact_pill.update()

    def mousePressEvent(self, event):
        """卡面自己吃掉左键，空白处也不让点击穿透到下面的对话区。

        文字标签各自可圈选、会处理落在字上的按下；这里兜住标签之间的间距、
        色块和进度条。以前卡片对鼠标完全穿透，点在卡上的任何位置都会落到
        对话区，被钉住态的「点外面就收」过滤器当成外部点击。
        """
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            path = QPainterPath()
            path.addRoundedRect(rect, self.RADIUS, self.RADIUS)
            if theme.animation_enabled():
                theme.paint_animation_backdrop(self, painter, rect, self.RADIUS, path=path)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.animation_surface_color())
                painter.drawPath(path)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(theme.outline_pen(theme.token_color("border_strong")))
                painter.drawPath(path)
                return
            painter.setBrush(theme.token_color("sheet"))
            painter.setPen(theme.outline_pen(theme.token_color("border")))
            painter.drawPath(path)


def _card_label(size: int, colour: str) -> QLabel:
    """Keep the bundled rounded family on floating cards.

    Window chrome uses the UI font; this small reading surface keeps the
    conversation family explicitly instead of inheriting that chrome font.
    """
    label = QLabel("")
    theme.style_widget(
        label,
        "background: transparent; border: none;"
        f" color: {colour}; font-size: {size}px; font-weight: 500;"
        f" font-family: {typography.font_css()};"
    )
    label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    return label


class ContextRing(QWidget):
    """Small context ring next to the model selector; hover only highlights the
    capsule, clicking opens the interactive breakdown card."""

    DIAMETER = 22
    STROKE = 2.8

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.app_window = window
        self.used = 0
        self.window_tokens = 200_000
        self.threshold = compaction_threshold(200_000)
        self.hit = 0
        self._text_ref = None
        #: 上一次称读数时用的那个会话对象（弱引用，不比 id，避免 id 复用误判）。
        self._conversation_ref = None
        #: 点过之后卡片被「钉住」：鼠标松开、指针移开都不收，再点一次才收。
        self._pinned = False
        #: 钉住期间才挂的应用级收卡过滤器（见 `_arm_click_away`）。
        self._click_away = False
        self.setFixedSize(self.DIAMETER, self.DIAMETER)
        # 这枚胶囊现在点了有反应，指针给手形；箭头会让人以为它只是个读数。
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.popup = ContextPopup(self.app_window)
        self.refresh()

    def align_with(self, widget) -> None:
        """让圆心跟某个控件的文字「中心对中心」（输入栏里是模型名）。"""
        self._text_ref = widget
        self.update()

    def _compact_offset(self) -> float:
        """折叠态圆环要下沉多少，才能和旁边的模型名「中心对中心」。

        文字按 ``AlignVCenter`` 绘制时 Qt 居中的是 ascent+descent 组成的行盒，
        而文字真正的视觉中心是它**字形外接矩形**的上下边中点（含 g/p 的下伸部）。
        圆心只跟行盒走就会比文字高一线，所以按字形外接矩形把圆心挪到同一条
        中线上。字重算没有缓存——换了模型名，圆环自动跟着重新对齐。
        """
        ref = self._text_ref
        if ref is not None and getattr(ref, 'compact', False):
            return 0.0
        font = ref.font() if ref is not None else text_font(15)
        metrics = QFontMetricsF(font, self)
        text = ref.text() if ref is not None else ""
        if not text:
            return (metrics.ascent() - metrics.capHeight()) / 2
        line_box_centre = ref.height() / 2
        baseline = line_box_centre + (metrics.ascent() - metrics.descent()) / 2
        glyphs = metrics.tightBoundingRect(text)
        # 旁边的模型名由 `draw_text_centred` 绘制：它已经按视觉中心上移了
        # `visual_centre_shift`。这里要减掉同一个位移，圆环才跟文字同一条中线。
        from codepulse.desktop.theme.desktop_typography import visual_centre_shift
        return (baseline + (glyphs.top() + glyphs.bottom()) / 2 - line_box_centre
                - visual_centre_shift(font))

    def _numbers(self, used=None):
        if used is None:
            used = self.app_window.conversation.estimate_tokens()
        total = int(getattr(self.app_window, "context_window", 200_000))
        cache = getattr(self.app_window, "cache_read_tokens", 0)
        incoming = getattr(self.app_window, "total_input_tokens", 0)
        hit = round(cache / (incoming + cache) * 100) if (incoming + cache) else 0
        return used, total, compaction_threshold(total), hit

    def refresh(self, *, used=None, repaint=True):
        self.used, self.window_tokens, self.threshold, self.hit = self._numbers(used)
        conversation = self.app_window.conversation
        self._conversation_ref = weakref.ref(conversation)
        history = getattr(conversation, "history", None)
        self.conversation_signature = (
            id(history), len(history), id(history[-1]) if history else None,
            getattr(conversation, "_anchor_input_tokens", None), getattr(conversation, "_anchor_units", 0)
        ) if history is not None else None
        self.setToolTip("")  # Only the custom tooltip should appear on hover.
        self.setAccessibleName("上下文用量")
        self.setAccessibleDescription(
            f"上下文 {self.used / self.window_tokens * 100:.1f}%" if self.window_tokens else "上下文 0.0%"
        )
        self.setAccessibleDescription(self.accessibleDescription() +
            f"（{tokens_text(self.used)} / {tokens_text(self.window_tokens)}）"
        )
        self._sync_capsule_width()
        if repaint:
            self.update()

    def _percent_text(self) -> str:
        if self.used <= 0 or not self.window_tokens:
            return ""
        return f"{self.used / self.window_tokens * 100:.1f}%"

    def _sync_capsule_width(self) -> None:
        text = self._percent_text()
        if not text:
            if self.width() != self.DIAMETER or self.height() != self.DIAMETER:
                self.setFixedSize(self.DIAMETER, self.DIAMETER)
            return
        from codepulse.desktop.theme.desktop_typography import control_font
        font = control_font(12.5)
        metrics = QFontMetricsF(font, self)
        h = 26
        w = int(round(10 + 13 + 7 + metrics.horizontalAdvance(text) + 10))
        if self.width() != w or self.height() != h:
            self.setFixedSize(w, h)

    def _sync_conversation(self) -> None:
        """会话对象被换掉时，先把读数重新称一遍再画。

        ``used`` 是 ``refresh`` 那一刻算好存下来的，而「新会话」「切项目」
        「编辑后重发」换掉的都是 ``app_window.conversation`` 这个**对象本身**，
        换的人不一定记得回头刷新圆环。漏了这一下，新建的空会话仍顶着上一场的
        百分比：实测上一场 62K/200K，新会话第一帧就画成一圈 31% 的弧，看起来
        像"还没开口就用了三成上下文"。
        这里只比一次对象身份，稳态零成本；真换了才走重算那一遍。
        """
        reference = self._conversation_ref
        conversation = self.app_window.conversation
        if reference is not None and reference() is conversation:
            return
        # 画之前已经"在画这一帧"了，不必再 schedule 一次重绘。
        self.refresh(repaint=False)

    def ratio(self) -> float:
        return min(1.0, self.used / self.window_tokens) if self.window_tokens else 0.0

    def _colour(self) -> QColor:
        pressure = self.used / self.threshold if self.threshold else 0
        if pressure >= 1:
            return theme.token_color("danger")
        if pressure >= .8:
            return theme.token_color("warning")
        if self.property("composerCompact"):
            # 参考图的输入栏圆环是中性墨色，不抢模型名与权限色的注意力。
            return theme.token_color("ink_soft")
        return theme.token_color("accent")

    def _ring_geometry(self) -> tuple[QRectF, float]:
        """圆环的绘制矩形与线宽；有百分比文字时靠左居中绘制。"""
        compact = bool(self.property("composerCompact"))
        text = self._percent_text()
        if text:
            stroke = 2.2
            d = 13.0
            y = (self.height() - d) / 2.0
            return QRectF(10.0, y, d, d), stroke
        stroke = 1.5 if compact else self.STROKE
        inset = 4.5 if compact else stroke / 2 + .5
        rect = QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        if compact:
            # 跟模型名共用同一条视觉中线，而不是行盒中心。
            rect.translate(0, self._compact_offset())
        return rect, stroke

    def paintEvent(self, event):
        """The compact ring uses the same theme as the composer."""
        self._sync_conversation()
        self._paint_ring(event)

    def _paint_ring(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            text = self._percent_text()
            dark = theme.is_dark()
            hovered = self.underMouse()
            if text and hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                # 和模型 / 权限胶囊同一档底色（`composer_hover`）：输入栏里所有
                # 小胶囊悬停时必须是一模一样的灰，否则并排看会像两套控件。
                painter.setBrush(theme.token_color("composer_hover"))
                painter.drawRoundedRect(QRectF(self.rect()), self.height() / 2.0, self.height() / 2.0)
            rect, stroke = self._ring_geometry()
            track_color = QColor(255, 255, 255, 42 if not hovered else 56) if dark else QColor(0, 0, 0, 34 if not hovered else 46)
            pen = QPen(track_color, stroke)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap if text else Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(rect, 90 * 16, -360 * 16)
            ratio = self.ratio()
            fg_color = theme.token_color("ink" if hovered else "muted")
            if ratio > 0:
                arc_color = fg_color if (text and self.used < self.threshold * 0.8) else self._colour()
                pen.setColor(arc_color)
                painter.setPen(pen)
                painter.drawArc(rect, 90 * 16, -int(360 * 16 * ratio))
            if text:
                from codepulse.desktop.theme.desktop_typography import control_font
                font = control_font(12.5)
                font.setWeight(font.Weight.Medium)
                painter.setFont(font)
                painter.setPen(fg_color)
                text_rect = QRectF(rect.right() + 7.0, 0.0, self.width() - rect.right() - 10.0, float(self.height()))
                painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)

    # ── 点击弹窗 ────────────────────────────────────────────────
    def show_popup(self):
        """点击圆环弹上下文窗口分解卡片；空会话不弹。"""
        from codepulse.desktop.theme.desktop_tooltip import hide_active_tooltip
        hide_active_tooltip()
        self.refresh()
        if self.used <= 0:
            self.hide_popup()
            return
        breakdown, cache_stats = _context_breakdown(self.app_window, self.used, self.window_tokens)
        self.popup.set_values(
            self.used, self.window_tokens, self.threshold, self.hit,
            getattr(self.app_window, "show_usage", True),
            breakdown=breakdown,
            cache_stats=cache_stats,
            compactions=getattr(self.app_window.conversation, "compactions", 0),
        )
        self.popup.show_at(self.mapTo(
            self.app_window,
            QPoint(self.width() // 2, 0),
        ))
        if self._pinned:
            # 只有真钉住才挂应用级过滤器：纯悬停预览一律不碰全局事件流，
            # 免得每次划过输入栏都多一道派发开销。
            self._arm_click_away()

    def hide_popup(self):
        # 任何一次收起都撤销「钉住」，否则下一次悬停离开会被残留的钉住状态挡住。
        self._pinned = False
        self._disarm_click_away()
        rect = self.popup.geometry()
        self.popup.hide()
        parent = self.popup.parentWidget()
        if parent is not None:
            parent.update(rect)

    def pin_popup(self) -> None:
        """点一下圆环 = 钉住卡片；再点一下收起。

        结算放在**松开**而不是按下：连点两下时系统把第二下发成
        ``MouseButtonDblClick``（没有配对的 press），按 release 结算才不会漏掉
        那一下，也不会出现"按下收起、松开又打开"的抖动。
        """
        if self._pinned:
            self.hide_popup()
            return
        self._pinned = True
        self.show_popup()

    def is_pinned(self) -> bool:
        return self._pinned

    def _arm_click_away(self) -> None:
        if self._click_away:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._click_away = True

    def _disarm_click_away(self) -> None:
        if not self._click_away:
            return
        self._click_away = False
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def _owns_press(self, watched, event) -> bool:
        """这一下按压算不算「点在圆环或卡片自己身上」。

        圆环不接管按下（`mousePressEvent` 走默认实现 = 忽略），事件会继续冒泡
        给 composer，于是应用级过滤器**同一次按下要看好几遍**：第一遍
        ``watched`` 就是圆环，之后换成 composer。所以除了认祖先链，还要按落点
        认一次——否则「再点一下收起」会在按下那一刻就被当成点外面收掉。

        卡片现在会接住鼠标（文字要能圈选），祖先链已经能认出它；落点再兜一层，
        避免任何穿透式派发的按压被误判成外部点击，把正在看/选字的卡片收掉。
        """
        widget = watched if isinstance(watched, QWidget) else None
        while widget is not None:
            if widget is self or widget is self.popup:
                return True
            widget = widget.parentWidget()
        position = getattr(event, "globalPosition", None)
        if not callable(position):
            return False
        point = position().toPoint()
        if self.rect().contains(self.mapFromGlobal(point)):
            return True
        popup = self.popup
        return popup.isVisible() and popup.rect().contains(popup.mapFromGlobal(point))

    def eventFilter(self, watched, event):
        """钉住期间的收卡手势：点别处、按 Esc、滚走都算"看完了"。"""
        etype = event.type()
        if etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            if not self._owns_press(watched, event):
                self.hide_popup()
        elif etype == QEvent.Type.Wheel:
            # 面板不会跟着内容滚动，用户一滚就已经在看别处了。
            if not self._owns_press(watched, event):
                self.hide_popup()
        elif etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            # 不吞这一下：Esc 该继续被输入框之类的控件处理。
            self.hide_popup()
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.pin_popup()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def enterEvent(self, event):
        # 悬停只高亮胶囊本身，不自动弹出卡片；只有点击才打开交互式弹窗。
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        # 卡片仅由点击打开，指针移出胶囊只还原悬停态，不收起已打开的弹窗。
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.hide_popup()
        super().hideEvent(event)

    def moveEvent(self, event):
        # 胶囊宽度变化（如 refresh 后从圆环变宽成百分比胶囊）或窗口缩放会触发
        # 布局重排并派发 moveEvent：弹窗若正开着应重新对齐锚点，而不是把它藏掉。
        if self.popup.isVisible():
            self.popup.show_at(self.mapTo(self.app_window, QPoint(self.width() // 2, 0)))
        super().moveEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            from codepulse.desktop.theme.desktop_tooltip import hide_active_tooltip
            hide_active_tooltip()
            return True
        return super().event(event)


# ── 设置对话框 ────────────────────────────────────────────────

class WallpaperEditor:
    """A themed crop editor; changes stay local until the user applies them."""

    def __init__(self, parent, window, picture, zoom=1., focus_x=.5, focus_y=.5):
        ui = _ui()
        self.dialog = ui.GlassDialog(parent, acrylic=False)
        self.dialog.setWindowTitle("CodePulse · 调整壁纸")
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(row_label("调整壁纸", size=20))
        header.addStretch()
        header.addWidget(ui.button("×", self.dialog.reject, width=32))
        layout.addLayout(header)
        layout.addWidget(row_label("拖动图片调整位置，滚轮或滑块缩放", muted=True, size=13))
        self.canvas = WallpaperCanvas(picture, window.size(), zoom, focus_x, focus_y)
        self.canvas.setObjectName("wallpaperCanvas")
        layout.addWidget(self.canvas, 1)
        controls = QHBoxLayout()
        controls.addWidget(row_label("缩放", size=13))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("wallpaperZoom")
        self.slider.setRange(100, 400)
        self.slider.setValue(round(self.canvas.zoom*100))
        theme.style_widget(
            self.slider,
            "QSlider::groove:horizontal { height:3px; background:@border; border-radius:1px; }"
            "QSlider::sub-page:horizontal { background:@accent; border-radius:1px; }"
            "QSlider::handle:horizontal { width:12px; margin:-5px 0; background:@sheet;"
            " border:1px solid @accent; border-radius:6px; }"
        )
        controls.addWidget(self.slider, 1)
        self.zoom_label = row_label(f"{self.slider.value()}%", muted=True, size=13)
        self.zoom_label.setFixedWidth(48)
        controls.addWidget(self.zoom_label)
        layout.addLayout(controls)
        layout.addWidget(row_label("100% 为铺满窗口的最小尺寸，拖动不会露出空白", muted=True, size=12))
        actions = QHBoxLayout()
        actions.addWidget(ui.button("一键铺满", lambda: self.canvas.set_transform(1., .5, .5)))
        actions.addWidget(ui.button("居中", lambda: self.canvas.set_transform(self.canvas.zoom, .5, .5)))
        actions.addStretch()
        actions.addWidget(ui.button("取消", self.dialog.reject, "settingsGhost"))
        actions.addWidget(ui.button("应用", self.dialog.accept, "settingsPrimary"))
        layout.addLayout(actions)
        self.slider.valueChanged.connect(lambda value: self.canvas.set_zoom(value/100))
        self.canvas.changed.connect(self._changed)
        # The wallpaper editor follows the same palette as the settings page.
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(self.dialog, sheet=True)
        self.dialog.set_responsive_size(860, 640, scale_ui_px=False, min_floor_w=340, min_floor_h=280)

    def _changed(self, zoom, focus_x, focus_y):
        self.slider.blockSignals(True)
        self.slider.setValue(round(zoom*100))
        self.slider.blockSignals(False)
        self.zoom_label.setText(f"{zoom*100:.0f}%")

    def exec(self):
        return self.dialog.exec()

    def result_transform(self):
        return self.canvas.zoom, self.canvas.focus_x, self.canvas.focus_y


class SettingsPage(FloatingSettingsWindow):
    """Floating shell retaining the existing accept/reject settings contract."""

    def accept(self):
        self.done(QDialog.DialogCode.Accepted)

    def done(self, result):
        flush = getattr(self, "flush_pending_edits", None)
        if flush is not None and flush() is False:
            return
        if result == QDialog.DialogCode.Accepted:
            commit = getattr(self, "commit_preferences", None)
            if commit is not None and not commit():
                return
        super().done(result)

class SettingsDialog:
    """Build the category navigation and the existing settings controls."""

    def __init__(self, window):
        self.app_window = window
        self._collect = None
        self._models_page = None
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._appearance_controls = {}
        self._synced_appearance = None
        self._preview_flush = None
        self._theme_choices = []
        self._theme_preview_update = lambda: None
        self._background_preview_update = lambda: None

    def _stop_preview(self):
        """设置页收尾：摘掉回调，免得页面已经关掉还被引用着。"""
        self._preview_flush = None

    def build(self):
        from codepulse.desktop.settings.desktop_preferences_ui import build_settings
        return build_settings(self)

    def appearance_changed_fields(self):
        return {name for name in APPEARANCE_FIELDS
                if getattr(self._appearance, name) != getattr(self._baseline, name)}

    def sync_saved_appearance(self, preferences):
        """Follow newer commits in controls that the user has not edited."""
        dirty = self.appearance_changed_fields()
        for name in APPEARANCE_FIELDS:
            value = getattr(preferences, name)
            # The save baseline is always the latest commit. An edited draft
            # remains visible, but choosing a previous value afterwards is a
            # new edit when another window has committed a different value.
            setattr(self._baseline, name, value)
            if name in dirty:
                continue
            setattr(self._appearance, name, value)
            control = self._appearance_controls.get(name)
            if control is not None:
                with QSignalBlocker(control):
                    if name == "theme":
                        control.setCurrentIndex(control.findData(value))
                    elif name == "chat_font_family":
                        control.setCurrentText(value)
                    else:
                        control.setValue(value)
            if name == "theme":
                for choice in self._theme_choices:
                    choice.setChecked(choice.value == value)
        sync_note = getattr(self, "_sync_theme_note", None)
        if callable(sync_note):
            sync_note()
        self._synced_appearance = replace(preferences)

    def result_changed_fields(self):
        result = self.result()
        return {name for name in PREFERENCE_FIELDS
                if getattr(result, name) != getattr(self._baseline, name)} if result else set()

    def background_changed(self):
        return self._background_selection != self._initial_background

    def background_layout_changed(self):
        return self.result_background_layout() != self._initial_background_layout

    def result(self) -> Preferences | None:
        """The edited preferences; called only after the dialog was accepted."""
        return self._collect() if self._collect is not None else None

    def result_providers(self):
        """「模型」页里的草稿 provider 列表；没有这一页时返回 None。"""
        page = self._models_page
        return page.providers() if page is not None else None

    def providers_changed(self) -> bool:
        """模型配置有没有被改动过——决定保存后要不要重载配置、重建模型下拉。"""
        page = self._models_page
        return bool(page is not None and page.providers_changed())

    def result_background(self) -> str:
        return self._background_selection

    def result_background_layout(self) -> tuple[str, str, float, float, float]:
        return (self._background_fit, self._background_position, self._background_zoom,
                self._background_focus_x, self._background_focus_y)

    def mark_committed(self, preferences) -> None:
        """一次成功落盘后推进基线：下一次比较只看新的改动。

        设置项即改即存，没有「确定」这个统一收集点；不推进基线的话，每次
        改动都会被判成"整份草稿都变了"，既多写盘也多触发一次整窗重排。
        """
        self._baseline = replace(preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        page = self._models_page
        saved = getattr(page, "mark_saved", None)
        if callable(saved):
            saved()

def _check_style() -> str:
    # 这里只产出"浅色档模板"，套用与登记交给 theme.style_widget()。
    #
    # 指示器必须显式画：只给 `QCheckBox` 上色时，Qt 在样式表接管后不再画那个
    # 方框，只剩一个光秃秃的"✓"（未勾选时干脆什么都没有），在白面板上根本
    # 认不出是复选框。
    return (
        "QCheckBox { color: #202124; font-size:14px; background: transparent; spacing: 7px; }"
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
LIGHT_FIELD_INK = "#202124"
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
        " border-radius: 9px; padding: 4px 10px; color: #202124; font-size:14px; min-height: 22px; }"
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
        " border-radius: 9px; padding: 4px 8px; color: #202124; font-size:14px; min-height: 22px; }"
        "QSpinBox::up-button, QSpinBox::down-button { width: 18px; border: none; background: transparent; }"
    )


def resolve_window_tokens(cfg) -> int:
    """The window the agent actually uses, from the provider configuration."""
    return int(resolve_context_window(getattr(cfg, "context_window", None),
                                      getattr(cfg, "model", ""),
                                      getattr(cfg, "protocol", "")))


def preferences_path(project: Path) -> Path:
    return Path(project) / ".codepulse" / "settings.yaml"


def load_window_preferences(project: Path, provider_count: int, default_permission: str = "default", *,
                            settings=None, persist: bool = True) -> Preferences:
    source = preferences_path(project)
    # Permission mode is user-level intent. A repository-controlled
    # `settings.yaml` must never seed (or override) the application profile.
    preferences = load_preferences(source, provider_count, default_permission_mode=default_permission,
                                   allow_permission_mode=False)
    if settings is None:
        return preferences
    # 只有**真的存在一份项目设置文件**时才允许把它迁移成应用级偏好。
    # 项目里没有 settings.yaml 时 `load_preferences` 返回的是一整套默认值——那不是
    # 用户意图，拿它去填应用级存储会把用户真正的偏好（主题 / 权限 / 工具开关）整份
    # 抹成默认。这个坑真实发生过：一个没有 settings.yaml 的临时项目把用户的深色主题
    # 冲成了「跟随系统」，权限从「完全访问」掉回「请求批准」。
    return _apply_stored_preferences(preferences, settings, provider_count,
                                     persist=persist, seed=source.exists())


def save_window_preferences(project: Path, preferences: Preferences, *, settings=None,
                            appearance: bool = True, changed_fields=None) -> None:
    """Commit user intent while preserving newer values outside that intent.

    ``changed_fields`` names exactly the controls the user changed. Other fields
    come from the latest application profile, including in the compatibility
    YAML file. Omitting it preserves the original complete-save API. Runtime
    saves additionally exclude appearance fields even when explicitly listed.
    """
    from codepulse.preferences import APPEARANCE_FIELDS

    fields = PREFERENCE_FIELDS
    if changed_fields is not None:
        selected = set(changed_fields)
        unknown = selected.difference(PREFERENCE_FIELDS)
        if unknown:
            raise ValueError(f"未知偏好字段：{', '.join(sorted(unknown))}")
        fields = tuple(name for name in PREFERENCE_FIELDS if name in selected)
    if not appearance:
        fields = tuple(name for name in fields if name not in APPEARANCE_FIELDS)

    target = preferences_path(project)
    if changed_fields is not None or (settings is not None and not appearance):
        # A stale window can have an older provider index too. Determine the
        # validation bound from both snapshots, so a font-only save cannot
        # inadvertently clamp the newer committed model back to index zero.
        provider_count = max(1, preferences.provider_index + 1)
        if settings is not None:
            settings.sync()
            index = _normalise_stored(settings.value("preferences/provider_index", 0), 0)
            provider_count = max(provider_count, index + 1)
        # No provider catalogue is available to this save helper; a standalone
        # YAML merge must preserve its existing index rather than infer a
        # catalogue size from the stale incoming snapshot.
        committed = (load_preferences(target, max(provider_count, 2**31),
                                      allow_permission_mode=False)
                     if changed_fields is not None and target.exists() else preferences)
        if settings is not None:
            committed = _apply_stored_preferences(
                committed, settings, provider_count, persist=False, seed=False)
            if not settings.contains(_preference_key("permission_mode")):
                # The app profile has never stored a mode. Keep the caller's
                # current choice instead of letting the project file (now
                # ignored) or bare defaults reset it.
                committed = replace(committed, permission_mode=preferences.permission_mode)
        else:
            committed = replace(committed, permission_mode=preferences.permission_mode)
        merged_fields = (PREFERENCE_FIELDS if changed_fields is not None
                         else APPEARANCE_FIELDS)
        preferences = replace(preferences, **{
            name: getattr(committed, name) for name in merged_fields if name not in fields
        })

    if settings is None:
        save_preferences(target, preferences, include_permission_mode=False)
        return
    previous = target.read_bytes() if target.exists() else None
    # 权限模式是用户级意图，归应用档案；项目里的 settings.yaml 受仓库控制，写进去
    # 等于让仓库有机会携带（进而在别的机器上影响）用户的安全设置。读取侧早已忽略
    # 它（见 load_window_preferences 的 allow_permission_mode=False），写入侧也一
    # 并不写，否则文件和读取语义会各说各话。TUI 的保存路径本来就是这么做的。
    save_preferences(target, preferences, include_permission_mode=False)
    try:
        if fields:
            _store_preferences(settings, preferences, fields=fields)
    except OSError:
        # Do not leave a project file claiming that an application commit which
        # failed actually succeeded. Restore the exact previous YAML bytes.
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            temporary = target.with_suffix(target.suffix + ".rollback.tmp")
            temporary.write_bytes(previous)
            temporary.replace(target)
        raise


def _preference_key(name: str) -> str:
    return "preferences/" + name


THEME_COMMIT_KEY = "preferences/theme_committed"


def committed_theme(settings):
    """The last explicit theme commit wins over a legacy theme-only writer.

    Older desktop processes know only ``preferences/theme``. If one saves an
    obsolete snapshot later, it must not silently undo a newer explicit
    choice. New processes update both keys in the same QSettings sync.
    """
    value = settings.value(THEME_COMMIT_KEY, None)
    if isinstance(value, str) and value in {theme.LIGHT, theme.DARK, theme.SYSTEM}:
        return value
    return settings.value(_preference_key("theme"), None)


def _sync_settings(settings) -> None:
    """QSettings.sync() has no success result; check status after flushing."""
    from PySide6.QtCore import QSettings

    settings.sync()
    status = settings.status()
    if status != QSettings.Status.NoError:
        reason = getattr(status, "name", str(status))
        raise OSError(f"无法保存应用设置（{reason}）")


def _settings_for_write(settings):
    """Retry a real QSettings backend without its sticky historical status.

    Qt retains the first error on a QSettings instance even after the backend
    becomes writable again. A fresh writer distinguishes a new I/O failure
    from that old error. Keep injected wrappers intact so their own storage
    contracts and error reporting continue to apply.
    """
    from PySide6.QtCore import QSettings

    if type(settings) is not QSettings or settings.status() == QSettings.Status.NoError:
        return settings
    writer = QSettings(settings.fileName(), settings.format())
    writer.setAtomicSyncRequired(settings.isAtomicSyncRequired())
    writer.setFallbacksEnabled(settings.fallbacksEnabled())
    return writer


def _store_preferences(settings, preferences: Preferences, *, fields=PREFERENCE_FIELDS,
                       source="preferences-save") -> None:
    """Commit only the requested keys; restore those keys on a failed sync."""
    original = settings
    settings = _settings_for_write(settings)
    settings.sync()
    previous = {
        _preference_key(name): (settings.contains(_preference_key(name)),
                                settings.value(_preference_key(name), None))
        for name in fields
    }
    from codepulse.desktop.settings.desktop_appearance_audit import record_appearance_event
    from codepulse.preferences import APPEARANCE_FIELDS
    appearance = {name: getattr(preferences, name) for name in fields if name in APPEARANCE_FIELDS}
    before = {name: previous[_preference_key(name)][1] for name in appearance}
    if "theme" in fields:
        previous[THEME_COMMIT_KEY] = (
            settings.contains(THEME_COMMIT_KEY), settings.value(THEME_COMMIT_KEY, None)
        )
    font_version_key = _preference_key("font_family_version")
    if "chat_font_family" in fields:
        previous[font_version_key] = (settings.contains(font_version_key), settings.value(font_version_key, None))
    for name in fields:
        settings.setValue(_preference_key(name), getattr(preferences, name))
    if "theme" in fields:
        settings.setValue(THEME_COMMIT_KEY, preferences.theme)
    if "chat_font_family" in fields:
        settings.setValue(font_version_key, 4)
    try:
        _sync_settings(settings)
    except OSError as exc:
        for key, (present, raw) in previous.items():
            if present:
                settings.setValue(key, raw)
            else:
                settings.remove(key)
        # QSettings.status() retains the first error. A second sync flushes the
        # restored values; that sticky status is not a new rollback failure.
        settings.sync()
        if appearance:
            record_appearance_event(settings, "preferences-save-failed", source=source,
                                    before=before, requested=appearance, error=str(exc))
        raise
    else:
        if appearance:
            record_appearance_event(settings, "preferences-saved", source=source,
                                    before=before, after=appearance)
    finally:
        if settings is not original:
            # Import values written (or rolled back) through the fresh backend.
            # The original status deliberately stays sticky; future writes
            # will use another fresh writer rather than misreporting success.
            original.sync()


def _normalise_stored(raw, current):
    """QSettings 往返会把 bool / int 变成字符串、把单元素列表变成标量，这里还原。"""
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes"}:
            return True
        if value in {"0", "false", "no"}:
            return False
        return current
    if isinstance(current, int):
        if isinstance(raw, bool):
            return current
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return current
    if isinstance(current, tuple):
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        return current
    return raw


def _stored_value_matches(raw, value) -> bool:
    """Compare semantic INI values without rewriting valid stringified numbers."""
    if isinstance(value, bool):
        if isinstance(raw, bool):
            return raw == value
        word = str(raw).strip().lower()
        return word in ({"1", "true", "yes"} if value else {"0", "false", "no"})
    if isinstance(value, int):
        if isinstance(raw, bool):
            return False
        try:
            return int(raw) == value
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(value, tuple):
        if isinstance(raw, str):
            raw = [raw]
        return isinstance(raw, (tuple, list)) and tuple(raw) == value
    return raw == value


def _apply_stored_preferences(preferences: Preferences, settings, provider_count: int,
                              *, persist: bool = True, seed: bool = True) -> Preferences:
    """偏好跟着应用走，不跟着项目 / 会话走。

    桌面端把 ``Preferences`` 存在 QSettings（应用级）里，和壁纸、窗口几何同级。
    项目目录里的 `.codepulse/settings.yaml` 仍然写（兼容 TUI 与旧文件），但**读的时候
    应用级优先**——否则新建或切换到别的会话时，模型 / 权限 / 工具开关 / 主题会跟着
    那个项目的文件一起变，而用户只是换了个会话。

    第一次（还没存过）时把当前项目里的偏好迁移过来，之后保持一致。``seed=False``
    表示"当前项目根本没有设置文件，手上这份是默认值"——那就**不要**写进应用级存储。
    """
    from codepulse.preferences import APPEARANCE_FIELDS

    # Import changes made by another window / process before consulting the
    # profile. Reading remains usable on a read-only settings backend.
    settings.sync()
    present = {}
    for name in PREFERENCE_FIELDS:
        key = _preference_key(name)
        if settings.contains(key):
            present[name] = settings.value(key, None)
        elif name in APPEARANCE_FIELDS and settings.contains("appearance/" + name):
            # Upgrade the earlier appearance-only profile without letting the
            # current project's old theme overwrite it.
            present[name] = settings.value("appearance/" + name, None)
    # The explicit commit is authoritative even when a legacy instance has
    # subsequently written a different value to the old key.
    if settings.contains(THEME_COMMIT_KEY):
        present["theme"] = committed_theme(settings)
    base = Preferences() if present else preferences
    if present and present.get("theme") is None:
        # A model / permission save can predate the first theme migration.
        # Those runtime keys do not establish an appearance profile. Preserve
        # the saved project appearance once, rather than seeding system / 40%.
        base = replace(base, **{
            name: getattr(preferences, name) for name in APPEARANCE_FIELDS
        })
    values = {}
    for name in PREFERENCE_FIELDS:
        current = getattr(base, name)
        raw = present.get(name, current)
        normalised = _normalise_stored(raw, current)
        # Validate each field separately: one malformed numeric field must not
        # reset a valid dark theme or any of the other committed settings.
        # `network_tools_version` 是工具迁移（补 web_search / get_weather）的记账本，
        # "只迁一次"全靠它。按字段构造映射时必须带上存储里的版本号，否则每次加载
        # 都满足 `version < N` 的条件，把用户明确关掉的工具反复加回来。
        candidate = preferences_from_mapping(
            {"version": settings.value(_preference_key("font_family_version"), 3), "network_tools_version":
                settings.value(_preference_key("network_tools_version"), 0),
             "automation_tools_version": settings.value(_preference_key("automation_tools_version"), 0),
             "document_tools_version": settings.value(_preference_key("document_tools_version"), 0),
             "reliability_tools_version": settings.value(_preference_key("reliability_tools_version"), 0),
             "ui_tools_version": settings.value(_preference_key("ui_tools_version"), 0),
             "terminal_tools_version": settings.value(_preference_key("terminal_tools_version"), 0),
             "git_tools_version": settings.value(_preference_key("git_tools_version"), 0),
             name: normalised}, provider_count, fallback=base)
        values[name] = getattr(candidate, name)
    from codepulse.runtime_policy import AUTO_EXPAND_ARTIFACTS, MAX_AGENT_ITERATIONS
    applied = replace(preferences, **values, max_iterations=MAX_AGENT_ITERATIONS,
                      auto_expand_artifacts=AUTO_EXPAND_ARTIFACTS)
    migration_fields = tuple(
        name for name in PREFERENCE_FIELDS if
        not settings.contains(_preference_key(name)) or
        not _stored_value_matches(settings.value(_preference_key(name), None), values[name])
    )
    # `present` 为空 = 应用级存储从没被配置过。这种情况下**只有**手上这份偏好确实来自
    # 一份项目设置文件（`seed`）才允许把它写进去当初始值；否则那就是一整套默认值，
    # 写进去等于把用户真正的偏好抹掉。存储已经配置过时照常修复缺失 / 非法的字段。
    if persist and migration_fields and (present or seed):
        try:
            # Repair only missing / invalid fields. Do not rewrite a valid
            # theme when normalising an unrelated setting from an old reader.
            _store_preferences(settings, applied, fields=migration_fields,
                               source="preferences-migration")
        except OSError:
            import logging

            logging.getLogger(__name__).warning(
                "应用设置只读，保留已读取的主题与偏好，未能保存规范化配置", exc_info=True)
    return applied
