"""紧凑表单弹窗：标题 + 说明 + 内容 + 底部动作条。

用户 2026-11-02 给的参考稿（重命名聊天 / 编辑项目）里，弹窗显小的关键不在"把字体
调小"，而在**每一行只占自己需要的高度**：标题一行、输入一行、文件夹列表按行堆叠、
动作条一行。旧版 `_ask_text` 恰好相反——不管问的是一个名字还是一段目标，都先铺一块
560px 宽、145px 高的多行编辑框，于是「编辑项目」这种一句话的输入也撑出一大片空白。

这一层因此只提供"骨架 + 行型"，不绑定任何业务：

* :class:`FormDialog` —— 标题、右上关闭、可选说明、内容区、底部动作条；
* :class:`FormField` —— 带图标的一行输入外框（描边与焦点环自己画）；
* :class:`FormCard` / :class:`FormRow` —— 分组卡片与其中一行（图标 + 文案 + 尾部动作）。

尺寸统一走 `ui_px`，跟随用户的界面字号缩放；颜色一律取语义 token，浅深两档都成立。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import font_css, mark_hover_passthrough
from .controls import LiquidButton
from .dialog import GlassDialog, ModalScrim
from ..desktop.theme.svg_icon import render_svg, wrap_body
from .surface import label

# 表单窗的默认宽度：参考稿在 150% 缩放下约 640 物理像素，折算回来 ~420。
FORM_WIDTH = 388
FORM_PADDING = 18
FORM_GAP = 11
TITLE_SIZE = 15
ROW_HEIGHT = 36
CARD_RADIUS = 10
FIELD_RADIUS = 8
BUTTON_HEIGHT = 28
ACTION_FONT_SIZE = 13
ACTION_PADDING_X = 14
ACTION_MIN_WIDTH = 56
ACTION_RADIUS = 8


def glyph_pixmap(body: str, color: str, size: int, dpr: float = 0.0, *, stroke: float = 1.6) -> QPixmap:
    """把一段 24×24 视图盒的 SVG 主体渲染成 `size` 见方的位图（栅格缓存在 desktop.theme.svg_icon）。

    `color` 是**已解析**的颜色字符串（`theme.token("ink_soft")`），因为 SVG 里的
    `currentColor` 得由根节点的 `color` 属性喂进去——直接塞 `@ink` 这种样式表 token
    QSvgRenderer 不认识。
    """
    dpr = dpr or (QApplication.instance().devicePixelRatio()
                  if QApplication.instance() is not None else 1.0)
    return render_svg(wrap_body(body, color, stroke=stroke), dpr=dpr, width=size, height=size)


def glyph_label(body: str, size: int = 18, *, color: str | None = None, dpr: float = 0.0) -> QLabel:
    item = QLabel()
    item.setPixmap(glyph_pixmap(body, color or theme.token("muted"), size, dpr))
    item.setFixedSize(ui_px(size), ui_px(size))
    item.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    return item


class _FormBodyScroll(QScrollArea):
    """自然高度下完整展开、空间不足时才退化为内部滚动的表单体容器。"""

    def sizeHint(self) -> QSize:
        widget = self.widget()
        if widget is None:
            return super().sizeHint()
        return widget.sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    def hasHeightForWidth(self) -> bool:
        widget = self.widget()
        return bool(widget is not None and widget.hasHeightForWidth())

    def heightForWidth(self, width: int) -> int:
        widget = self.widget()
        if widget is None:
            return super().heightForWidth(width)
        return widget.heightForWidth(width)


class FormDialog(GlassDialog):
    """紧凑表单窗：按宿窗尺寸动态适配宽度、内容不足时内部滚动。

    `GlassDialog` 已有的屏幕钳制、圆角裁剪、原生玻璃与宿窗缩放跟踪都继续生效；
    这里只负责把"标题 / 说明 / 内容 / 动作条"四段排好，并给底部按钮三档语义形态。
    """

    corner_radius = 12

    def __init__(self, parent=None, title="", *, width=FORM_WIDTH, hint="", acrylic=False):
        super().__init__(parent, acrylic=acrylic)
        self.setWindowTitle(title)
        self.setModal(True)
        root = QVBoxLayout(self)
        root.setContentsMargins(ui_px(FORM_PADDING), ui_px(16), ui_px(FORM_PADDING), ui_px(15))
        root.setSpacing(ui_px(FORM_GAP))

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(ui_px(6))
        self.title_label = label(title, "formDialogTitle")
        theme.style_widget(self.title_label,
            f"color:@ink; font-size:{TITLE_SIZE}px; font-weight:700; background:transparent;")
        header.addWidget(self.title_label)
        header.addStretch(1)
        self.close_button = QPushButton("×", self)
        self.close_button.setObjectName("formDialogClose")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.setFixedSize(ui_px(24), ui_px(24))
        self.close_button.setToolTip("关闭")
        theme.style_widget(self.close_button,
            "QPushButton#formDialogClose { background:transparent; border:0; border-radius:6px;"
            " color:@muted; font-size:16px; padding:0; }"
            "QPushButton#formDialogClose:hover { background:@hover; color:@ink; }")
        self.close_button.clicked.connect(self.reject)
        header.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignVCenter)

        # 标题与说明是一组：两者的间距要比"说明 → 内容"小，否则说明会读成正文的
        # 第一段。所以这里单独一层竖排，而不是全部交给外层的 FORM_GAP。
        heading = QVBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(ui_px(5))
        heading.addLayout(header)

        self.hint_label = None
        if hint:
            self.hint_label = label(hint, "formDialogHint")
            self.hint_label.setWordWrap(True)
            theme.style_widget(self.hint_label,
                "color:@muted; font-size:12px; background:transparent;")
            heading.addWidget(self.hint_label)
        root.addLayout(heading)

        self._body_container = QWidget(self)
        self._body_container.setObjectName("formDialogBody")
        self._body_container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        theme.style_widget(self._body_container, "QWidget#formDialogBody { background:transparent; border:none; }")
        self.body = QVBoxLayout(self._body_container)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(ui_px(FORM_GAP))

        self._body_scroll = _FormBodyScroll(self)
        self._body_scroll.setObjectName("formDialogScroll")
        self._body_scroll.setWidgetResizable(True)
        self._body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._body_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._body_scroll.viewport().setAutoFillBackground(False)
        self._body_scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        theme.style_widget(self._body_scroll,
            "QScrollArea#formDialogScroll { background:transparent; border:none; }"
            "QScrollArea#formDialogScroll > QWidget > QWidget { background:transparent; }")
        self._body_scroll.setWidget(self._body_container)
        root.addWidget(self._body_scroll, 1)

        self.footer = QHBoxLayout()
        self.footer.setContentsMargins(0, ui_px(4), 0, 0)
        self.footer.setSpacing(ui_px(8))
        root.addLayout(self.footer)
        self.primary_action = None
        self.set_responsive_width(width, scale_ui_px=True, min_floor=260)

    def _sync_before_responsive_layout(self):
        if getattr(self, "body", None) is not None:
            self.body.invalidate()
            self.body.activate()
        if getattr(self, "_body_container", None) is not None:
            self._body_container.updateGeometry()
        if getattr(self, "_body_scroll", None) is not None:
            self._body_scroll.updateGeometry()

    # ── 内容与动作 ────────────────────────────────────────────────
    def exec(self):
        """模态显示，并让宿主窗口在它底下退后一层。

        这一步不能只给「删除会话」做：表单窗和宿主里的输入卡用的是同一张
        纸面，任何一次确认都会出现「两块白粘在一起、分不出层」的观感。
        """
        scrim = ModalScrim.attach(self.parentWidget())
        try:
            return super().exec()
        finally:
            if scrim is not None:
                scrim.release()

    def add_body(self, widget, *, stretch=0):
        self.body.addWidget(widget, stretch)
        return widget

    def add_action(self, text, callback, kind="ghost"):
        """底部动作按钮：`ghost`（取消）/ `primary`（保存）/ `danger`（移除）/
        `dangerSolid`（不可逆确认）/ `outline`（带框的次要动作）。"""
        names = {"ghost": "formGhost", "primary": "formPrimary", "danger": "formDanger",
                 "dangerSolid": "formDangerSolid", "outline": "formOutline"}
        item = LiquidButton(text, self)
        item.setObjectName(names.get(kind, "formGhost"))
        # 业务可以重命名 objectName 来定位按钮，绘制角色仍须保留。
        item.setProperty("formActionRole", names.get(kind, "formGhost"))
        # 字号必须写进样式表：GlassDialog 在窗口上压了一条 QWidget{font-size:15px}，
        # 不显式覆盖的话底部按钮会继承正文 15px，看起来和标题一样大，比旁边的
        # 12px 说明还抢眼。字族/字号/字重一起写，避免父级规则接手其中任何一项。
        theme.style_widget(
            item,
            f"QPushButton {{ font-family:{font_css()}; font-size:{ACTION_FONT_SIZE}px;"
            f" font-weight:500; padding:0 {ui_px(ACTION_PADDING_X)}px; }}",
        )
        item.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(item, BUTTON_HEIGHT)
        item.setMinimumWidth(ui_px(ACTION_MIN_WIDTH))
        # QDialog 里的 QPushButton 默认 autoDefault：焦点不在任何按钮上时，回车会
        # 落到布局里的**第一枚** autoDefault 按钮。第一枚恰好是「移除本地项目」，
        # 在输入框里敲回车就删项目——所以除主按钮外一律关掉。
        item.setAutoDefault(kind == "primary")
        first_primary = kind == "primary" and self.primary_action is None
        item.setDefault(first_primary)
        item.clicked.connect(callback)
        if first_primary:
            self.primary_action = item
        return item

    def add_footer_divider(self):
        """在底部动作条上方加一条 1px 细分隔线，使弹窗操作区更有层次。"""
        line = QFrame(self)
        line.setFixedHeight(1)
        theme.style_widget(line, "background:@line_strong; border:0;")
        layout = self.layout()
        layout.insertWidget(max(0, layout.count() - 1), line)
        self.footer.setContentsMargins(0, ui_px(2), 0, 0)
        return line

    def add_footer(self, text, callback, kind="ghost"):
        item = self.add_action(text, callback, kind)
        self.footer.addWidget(item)
        return item


class FormField(QFrame):
    """带图标的一行输入：底色、描边与焦点环都由这里画。

    外框自己画而不是套样式表，是因为"子控件拿到焦点时父框变色"在 QSS 里没有
    可靠的写法（`:focus` 只看自己）。焦点变化通过 :class:`QEvent` 过滤器回传，
    描边从 @border_strong 换成 @focus，和参考稿的"输入时框变深"一致。
    """

    def __init__(self, *, icon="", placeholder="", initial="", height=ROW_HEIGHT,
                 radius=FIELD_RADIUS, dpr=0.0, parent=None, surface="sheet"):
        super().__init__(parent)
        self._radius = radius
        self._surface = surface
        self._focused = False
        self.setFixedHeight(ui_px(height))
        row = QHBoxLayout(self)
        row.setContentsMargins(ui_px(14), 0, ui_px(8), 0)
        row.setSpacing(ui_px(8))
        self.icon_label = None
        if icon:
            self.icon_label = glyph_label(icon, 18, dpr=dpr)
            row.addWidget(self.icon_label)
        from .editors import ChatLineEdit
        self.editor = ChatLineEdit(initial, self)
        self.editor.setFrame(False)
        self.editor.setPlaceholderText(placeholder)
        self.editor.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        theme.style_widget(self.editor,
            "QLineEdit { background:transparent; border:0; padding:0 4px;"
            " color:@ink; font-size:14px; }")
        self.editor.installEventFilter(self)
        row.addWidget(self.editor, 1)

    def eventFilter(self, watched, event):
        if watched is self.editor:
            if event.type() == QEvent.Type.FocusIn and not self._focused:
                self._focused = True
                self.update()
            elif event.type() == QEvent.Type.FocusOut and self._focused:
                self._focused = False
                self.update()
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(painter, self.rect(), self._radius,
                                fill=theme.token_color(self._surface),
                                border=theme.token_color("focus" if self._focused else "border_strong"))

    def text(self):
        return self.editor.text()

    def set_focus(self):
        self.editor.setFocus()
        self.editor.selectAll()

    def mousePressEvent(self, event):
        # 外框的左右内边距也是这行的"有效点击区"：点图标或留白同样聚焦输入框。
        self.editor.setFocus()
        super().mousePressEvent(event)


class FormRow(QWidget):
    """分组卡里的一行：图标 + 文案 + 可选尾部控件。

    悬停底色画成内缩的圆角块，而不是铺满整行矩形——卡片的圆角只属于卡片自己，
    行内直角方块压在圆角上会露出两个硬角。
    """

    def __init__(self, *, icon="", text="", muted=False, trailing=None, on_click=None,
                 height=ROW_HEIGHT, dpr=0.0, parent=None):
        super().__init__(parent)
        self._hover = False
        self._on_click = on_click
        self._full_text = text
        self.setFixedHeight(ui_px(height))
        if on_click is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            self.setMouseTracking(True)
        row = QHBoxLayout(self)
        row.setContentsMargins(ui_px(13), 0, ui_px(8), 0)
        row.setSpacing(ui_px(10))
        self.icon_label = None
        if icon:
            self.icon_label = glyph_label(icon, 18, color=theme.token("muted" if muted else "ink_soft"), dpr=dpr)
            if on_click is not None:
                mark_hover_passthrough(self.icon_label)
            row.addWidget(self.icon_label)
        self.text_label = label(text, "formRowText")
        # 省略号由 resizeEvent 按可用宽度算：标签自己再参与尺寸协商会来回抖。
        self.text_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        if on_click is not None:
            mark_hover_passthrough(self.text_label)
        theme.style_widget(self.text_label,
            "color:@muted; font-size:14px; background:transparent;" if muted
            else "color:@ink; font-size:14px; background:transparent;")
        row.addWidget(self.text_label, 1)
        self.trailing = trailing
        if trailing is not None:
            row.addWidget(trailing, 0, Qt.AlignmentFlag.AlignVCenter)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 路径可能很长：中段省略，保住两头的项目名与末级目录。
        metrics = QFontMetricsF(self.text_label.font())
        icon_reserve = (ui_px(18) + ui_px(10)) if self.icon_label is not None else 0
        trailing_reserve = (self.trailing.width() + ui_px(8)) if self.trailing is not None else 0
        elided = metrics.elidedText(
            self._full_text, Qt.TextElideMode.ElideMiddle,
            max(40, self.width() - ui_px(13) - ui_px(8) - icon_reserve - ui_px(8) - trailing_reserve))
        self.text_label.setText(elided)
        self.text_label.setToolTip(self._full_text if elided != self._full_text else "")

    def enterEvent(self, event):
        if self._on_click is not None:
            self._hover = True
            self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if self._on_click is not None and not self._hover and self.rect().contains(event.position().toPoint()):
            self._hover = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover:
            self._hover = False
            self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hover = False
        super().hideEvent(event)

    def event(self, event):
        if self._on_click is not None:
            kind = event.type()
            if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
                if not self._hover:
                    self._hover = True
                    self.update()
            elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
                if self._hover:
                    self._hover = False
                    self.update()
        return super().event(event)

    def mouseReleaseEvent(self, event):
        if (self._on_click is not None and event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self._on_click()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        if not self._hover:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("hover"))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(ui_px(3), ui_px(2), -ui_px(3), -ui_px(2)),
                                    ACTION_RADIUS, ACTION_RADIUS)


class FormCard(QFrame):
    """分组卡片：圆角描边容器，行与行之间由 1px 分隔线断开。"""

    def __init__(self, *, radius=CARD_RADIUS, parent=None, surface=""):
        super().__init__(parent)
        self._radius = radius
        self._surface = surface
        self._count = 0
        self._rows = QVBoxLayout(self)
        self._rows.setContentsMargins(0, ui_px(4), 0, ui_px(4))
        self._rows.setSpacing(0)

    def add_row(self, row):
        if self._count:
            self._rows.addWidget(self._divider())
        self._rows.addWidget(row)
        self._count += 1
        return row

    def _divider(self):
        line = QFrame(self)
        line.setFixedHeight(1)
        # 深色档的 @border 压在 @sheet 上太淡（曾几乎同色），分组就散成了
        # 一列孤立的行；分隔线统一取 @line_strong，两档都能读出"这是一个组"。
        theme.style_widget(line, "background:@line_strong; border:0;")
        return line

    def count(self):
        return self._count

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(
                painter, self.rect(), self._radius,
                fill=theme.token_color(self._surface) if self._surface
                else QColor(Qt.GlobalColor.transparent),
                border=theme.token_color("line_strong"))

    def clear(self):
        while self._rows.count():
            item = self._rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._count = 0


def small_icon_button(body: str, callback, *, tooltip="", size=18, dpr=0.0, parent=None) -> QPushButton:
    """行尾的裸图标按钮（×/＋）：无底色，悬停给一层圆角淡底。"""
    item = IconButton(body, dpr=dpr, parent=parent)
    item.setToolTip(tooltip)
    item.clicked.connect(callback)
    return item


class IconButton(QPushButton):
    def __init__(self, body: str, *, dpr=0.0, parent=None):
        super().__init__(parent)
        self._body = body
        self._dpr = dpr
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(ui_px(26), ui_px(26))
        self.setFlat(True)
        self.setStyleSheet("QPushButton { background:transparent; border:0; padding:0; }")

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 6, 6)
            color = theme.token("ink_soft" if self.underMouse() else "muted")
            painter.drawPixmap(QPointF((self.width() - ui_px(16)) / 2, (self.height() - ui_px(16)) / 2),
                               glyph_pixmap(self._body, color, ui_px(16), self._dpr))
