"""窗口框架控件：会话列表、composer 输入框与顶栏。"""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPalette, QPixmap, QTextCursor, QTextLayout
from PySide6.QtWidgets import QApplication, QListWidget, QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px, ui_scale
from codepulse.desktop.theme.desktop_ui import enable_item_view_hover
from .editors import ChatPlainTextEdit
from .dialog import belongs_to
from .surface import surface_has_curves, window_corner_radius, window_surface_path


_PROMPT_DROP_EVENTS = frozenset((
    QEvent.Type.DragEnter,
    QEvent.Type.DragMove,
    QEvent.Type.DragLeave,
    QEvent.Type.Drop,
))
_PROMPT_FILTER_EVENTS = _PROMPT_DROP_EVENTS | frozenset((
    QEvent.Type.Resize,
    QEvent.Type.MouseMove,
    QEvent.Type.MouseButtonPress,
))


class SessionList(QListWidget):
    menuRequested = Signal(QPoint)
    # 悬停到某一行 / 离开列表。信息卡由 `SidebarNavigation` 持有，列表只负责报告
    # "现在悬停的是哪一行、这一行在窗口里的位置"，至于卡片摆在哪由卡片自己算。
    rowHovered = Signal(object, QRect)
    hoverCleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # Conversation delegates use one row height per list. Avoid measuring
        # every archive again whenever a disclosure changes the viewport.
        self.setUniformItemSizes(True)
        # 不按下鼠标也要收 MouseMove，否则悬停卡只在拖拽时才更新；同时开启 WA_Hover 保证
        # 列表行 hover 样式与自绘 delegate 在首次进入/切窗返回时稳定触发。
        enable_item_view_hover(self)
        self._hovered_item = None
        self._hovered_rect = None
        self._menu_hover_row = -1
        self._menu_pressed_row = -1

    def clear(self):
        self._hovered_item = None
        self._hovered_rect = None
        self._menu_hover_row = -1
        self._menu_pressed_row = -1
        super().clear()

    def _menu_target_for(self, item) -> QRectF:
        row = self.visualItemRect(item)
        delegate = self.itemDelegate()
        button_rect = getattr(delegate, 'menu_button_rect', None)
        if callable(button_rect):
            return button_rect(row, self.indexFromItem(item))
        menu_rect = getattr(delegate, 'menu_rect', None)
        if callable(menu_rect):
            return menu_rect(row, self.indexFromItem(item))
        return QRectF(row).adjusted(row.width() - 36, 0, 0, 0)

    def _set_menu_state(self, hover_row: int, pressed_row: int) -> None:
        prev_hover = self._menu_hover_row
        prev_pressed = self._menu_pressed_row
        if prev_hover == hover_row and prev_pressed == pressed_row:
            return
        self._menu_hover_row = hover_row
        self._menu_pressed_row = pressed_row
        dirty = {r for r in (prev_hover, prev_pressed, hover_row, pressed_row) if 0 <= r < self.count()}
        for row_idx in dirty:
            target = self.item(row_idx)
            if target is not None:
                self.viewport().update(self.visualItemRect(target))

    def hideEvent(self, event):
        self._set_menu_state(-1, -1)
        super().hideEvent(event)

    def viewportEvent(self, event):
        kind = event.type()
        if kind in (QEvent.Type.MouseMove, QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            item = self.itemAt(event.position().toPoint())
            if item is None:
                self._set_menu_state(-1, self._menu_pressed_row)
                if self._hovered_item is not None:
                    self._hovered_item = None
                    self._hovered_rect = None
                    self.hoverCleared.emit()
            else:
                menu_hover = self.row(item) if self._menu_target_for(item).contains(event.position()) else -1
                self._set_menu_state(menu_hover, self._menu_pressed_row)
                row = self.visualItemRect(item)
                mapped = QRect(self.viewport().mapTo(self.window(), row.topLeft()), row.size())
                # 只在行或其窗口位置变化时上报：行内移动本就不重建卡片，每次
                # 移动都发信号只是白做一次信号编组。位置变了（缩放/滚动）仍要
                # 重发，下游靠新的 row_rect 重摆悬停卡。
                if item is not self._hovered_item or mapped != self._hovered_rect:
                    self._hovered_item = item
                    self._hovered_rect = mapped
                    self.rowHovered.emit(item, mapped)
        elif kind in (QEvent.Type.Leave, QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            self._set_menu_state(-1, -1)
            if self._hovered_item is not None:
                self._hovered_item = None
                self._hovered_rect = None
                self.hoverCleared.emit()
        if (theme.is_dark() or self.property("compactConversation")) and kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            item = self.itemAt(event.position().toPoint())
            if item is not None and self._menu_target_for(item).contains(event.position()):
                row_idx = self.row(item)
                self._set_menu_state(row_idx, row_idx)
                event.accept()
                return True
        if (theme.is_dark() or self.property("compactConversation")) and kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            pressed_row = self._menu_pressed_row
            item = self.itemAt(event.position().toPoint())
            hit_row = self.row(item) if (item is not None and self._menu_target_for(item).contains(event.position())) else -1
            self._set_menu_state(hit_row, -1)
            if hit_row != -1 and (pressed_row == -1 or pressed_row == hit_row):
                self.menuRequested.emit(event.position().toPoint())
                event.accept()
                return True
            if pressed_row != -1:
                event.accept()
                return True
        if kind == QEvent.Type.ContextMenu:
            self.menuRequested.emit(event.pos())
            event.accept()
            return True
        return super().viewportEvent(event)


class CaretLayer(QWidget):
    """光标条的透明浮层。

    视口（viewport）是编辑器的子控件，先于父控件绘制：画在父控件上的光标会被
    文字整块盖掉；画在视口的 Paint 事件里（事件过滤器）又是在文字之前落笔，字形
    的抗锯齿边缘——Windows 的 ClearType 还会带一圈彩色——正好啃在光标条右边，
    放大看就是毛边。挂一个铺满视口的透明子控件，它永远最后画，光标条才是干净的
    一整条。
    """

    def __init__(self, editor):
        super().__init__(editor.viewport())
        self._editor = editor
        # 只负责画一根线：不接鼠标、不抢焦点、不铺底色，底下的文字照常透出来。
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

    def paintEvent(self, event):
        editor = self._editor
        # 量占位文字墨迹的那一遍要干净，不能把光标条画进去。
        if editor._measuring or not editor._caret_should_show():
            return
        rect = editor._caret_rect()
        if rect is None:
            return
        left, top, width, height, ratio = editor._caret_device_rect(rect)
        painter = QPainter(self)
        if not painter.isActive():
            return
        try:
            # 反缩放之后按物理像素整数坐标画：四个边都压在像素边界上，不产生半格。
            painter.scale(1.0 / ratio, 1.0 / ratio)
            painter.fillRect(QRectF(left, top, width, height),
                             editor.palette().color(QPalette.ColorRole.Text))
        finally:
            painter.end()


class PromptEdit(ChatPlainTextEdit):
    submitted = Signal()
    filesAttached = Signal(list)
    imageAttached = Signal(object)
    # 高度变了要通知外层重排：输入框是手动 setGeometry 定位的，
    # 自己长高不会自动把 composer 往上顶。
    heightChanged = Signal()

    # 单行时的基础高度（整体长宽缩窄 10%，由 43 调整为 39）。
    BASE_HEIGHT = 39
    # 最多长到这么多行，再多就交给滚动条。取 12 行是按参考界面（约 10 行仍完整可见）
    # 留一点余量；真正的上限还受窗口高度 45% 约束，小窗口不会把对话区挤没。
    MAX_VISIBLE_LINES = 12

    def __init__(self, parent=None, *, auto_height=True, center_content=True):
        super().__init__(parent)
        self._auto_height = auto_height
        self._center_content = center_content
        self._idle_placeholder = ""
        self.send_shortcut = "enter"
        self._is_composing = False
        self._attachment_drop_surface = None
        self.attachments_enabled = None
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        # Slash-command completion and prompt recall, wired by the window.
        self.completion_provider = None
        self.history: list[str] = []
        self._history_index = None
        self._history_draft = ""
        self._navigating_history = False
        self._height = ui_px(self.BASE_HEIGHT)
        # 单行时给视口加的上留白：把光标条和文字推到输入框的垂直中线（见
        # `_sync_content_inset`）。0 表示顶部对齐（多行/滚动时就是这样）。
        self._content_inset = 0
        # Text changes and IME preedit can invalidate block layouts several
        # times in one input event. Measure once after Qt has settled them;
        # changing geometry inside those notifications makes the composer jump.
        self._height_timer = QTimer(self)
        self._height_timer.setSingleShot(True)
        self._height_timer.setInterval(0)
        self._height_timer.timeout.connect(self._update_height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # An embedded editor is sized by its host row. Registering a composer
        # height here would let the typography controller reapply it on polish.
        if self._auto_height:
            set_ui_height(self, self.BASE_HEIGHT)
        self.textChanged.connect(self._sync_placeholder)
        self.textChanged.connect(self.sync_height)
        self.textChanged.connect(self._on_text_changed_history)
        # 自动换行折出来的行不会触发 textChanged，只会让文档尺寸变，得单独听。
        self.document().documentLayout().documentSizeChanged.connect(self.sync_height)
        self._init_caret()
        self._init_drag_selection()
        self._sync_content_inset()
        self._app_filter_installed = False
        self._window_watched = None

    def _sync_window_filter(self):
        win = self.window()
        if win is self._window_watched:
            return
        if self._window_watched is not None:
            try:
                self._window_watched.removeEventFilter(self)
            except RuntimeError:
                pass
        self._window_watched = win if (win is not None and win is not self) else None
        if self._window_watched is not None:
            self._window_watched.installEventFilter(self)

    def _set_app_filter(self, active: bool):
        app = QApplication.instance()
        if app is None or active == self._app_filter_installed:
            return
        if active:
            win = self.window()
            if win is not self and getattr(win, "_handles_prompt_focus_dismiss", False):
                return
            app.installEventFilter(self)
            self._app_filter_installed = True
        else:
            app.removeEventFilter(self)
            self._app_filter_installed = False

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_window_filter()
        # 首次显示时才拿到真实宽度/高度，居中留白在这里补一次。
        self._sync_content_inset()
        self._sync_caret_layer()
        if self.hasFocus():
            self._set_app_filter(True)
            self._ensure_placeholder_ink_measured()

    def hideEvent(self, event):
        self._set_app_filter(False)
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ParentChange:
            self._sync_window_filter()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._set_app_filter(True)
        self._ensure_placeholder_ink_measured()
        self._restart_caret()

    # ── 左键拖选：框外自动滚动 ────────────────────────────────
    # 按下-拖动-释放的连续选区由 QPlainTextEdit 原生完成（单选词、三击选行也是它）。
    # 缺的一块是"拖到框外"：Qt 只给 QTextEdit 实现了拖出边界时的自动滚动
    # （`_q_autoscroll`），QPlainTextEdit 没有——草稿超过一屏后，按住拖到框的下沿
    # 只会停在当前可见的最后一行，选不到下面的内容。这里补上：指针停在视口外的
    # 上下缘时按拍子滚一格并把选区延伸到新的可见边界，节奏与手速无关。
    #
    # 另一个坑：拖动会让滚动条把手等几何变化，Qt 会借机补发合成 MouseMove，
    # 它的局部坐标不可信（实测拿陈旧的全局光标位置当局部坐标）。交给控件
    # 处理会把选区"拖"回合成坐标映射的位置（文档开头），选区永远建不起来。
    # 防线有两道：只认"发到视口、且局部坐标与 mapFromGlobal 对得上"的移动
    # （`_drag_via_viewport`，见 eventFilter），拖动期间其余移动直接丢弃。
    AUTOSCROLL_INTERVAL_MS = 30
    # 每拍最多滚的行数：指针离边缘越远滚得越快，24px 一档。
    AUTOSCROLL_BAND = 24
    AUTOSCROLL_MAX_STEP = 4

    def _init_drag_selection(self):
        self._drag_anchor = None   # 这次按下真正落定的字符位置（释放后归 None）
        self._drag_point = None    # 最近一次指针位置（视口坐标，允许越界）
        self._drag_via_viewport = False  # 这条移动是否真的经过视口转发
        self._drag_timer = QTimer(self)
        self._drag_timer.setInterval(self.AUTOSCROLL_INTERVAL_MS)
        self._drag_timer.timeout.connect(self._continue_drag_selection)
        self.viewport().installEventFilter(self)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_drag_selection()
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            # 锚点取"按下真正落定的位置"：普通点击后 super() 把光标放到按下处；
            # 双击时它是被选中那个词的起点，随后的拖动仍从词首延伸。
            self._drag_anchor = self.textCursor().anchor()
            self._drag_point = event.position().toPoint()

    def mouseMoveEvent(self, event):
        via_viewport = self._drag_via_viewport
        self._drag_via_viewport = False
        if self._drag_anchor is not None and not via_viewport:
            # 合成移动（见 _init_drag_selection 注释）：它的坐标是失真的，绝不能
            # 交给控件——QWidgetTextControl 会把选区"拖"到合成坐标映射的位置，
            # 实测每滚一格就被它拖回文档开头，选区永远建不起来。
            event.accept()
            return
        super().mouseMoveEvent(event)
        if self._drag_anchor is None or not via_viewport:
            return
        self._drag_point = event.position().toPoint()
        if self._drag_is_outside():
            # 先延伸一次再起拍子：指针一出去就该看到边界跟着动，不该等 30ms。
            self._extend_drag_selection()
            if not self._drag_timer.isActive():
                self._drag_timer.start()
        else:
            self._drag_timer.stop()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_drag_selection()

    def _drag_is_outside(self):
        point, rect = self._drag_point, self.viewport().rect()
        if point is None or rect.height() <= 0:
            return False
        # 左右越界不用管：Qt 自己会把位置夹到行首/行尾，选区边界已经正确。
        return point.y() < 0 or point.y() >= rect.height()

    def _extend_drag_selection(self) -> bool:
        """滚一格并把选区延伸到滚动后的可见边界；返回滚动条是否真的动了。"""
        anchor, point = self._drag_anchor, self._drag_point
        if anchor is None or point is None:
            return False
        rect = self.viewport().rect()
        height = rect.height()
        if height <= 0:
            return False
        above = point.y() < 0
        distance = -point.y() if above else point.y() - (height - 1)
        step = max(1, min(self.AUTOSCROLL_MAX_STEP, 1 + distance // self.AUTOSCROLL_BAND))
        bar = self.verticalScrollBar()
        value = bar.value()
        target = (max(bar.minimum(), value - step) if above
                  else min(bar.maximum(), value + step))
        if target != value:
            bar.setValue(target)
        # 位置必须按"滚动之后"的可见边界取：先取位置再滚动会把选区停在旧的一行。
        x = min(max(point.x(), 0), rect.width() - 1)
        edge = 0 if above else height - 1
        cursor = self.textCursor()
        cursor.setPosition(anchor)
        cursor.setPosition(self.cursorForPosition(QPoint(x, edge)).position(),
                           QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        return target != value

    def _continue_drag_selection(self):
        # 滚到头（或指针回到框内）就停拍子；选区的延伸仍由指针移动负责。
        if not self._drag_is_outside() or not self._extend_drag_selection():
            self._drag_timer.stop()

    def _end_drag_selection(self):
        self._drag_timer.stop()
        self._drag_anchor = None
        self._drag_point = None

    # ── 随内容长高 ────────────────────────────────────────────
    def _visual_line_count(self, limit=None):
        """视觉行数——自动换行折出来的行也算，光数逻辑行会漏。"""
        count = 0
        document = self.document()
        document_layout = document.documentLayout()
        block = document.firstBlock()
        while block.isValid():
            # QPlainTextDocumentLayout lays out blocks lazily. An invalidated
            # wrapped paragraph reports zero lines until laid out again; using
            # that as one line temporarily shrinks the editor while typing.
            document_layout.ensureBlockLayout(block)
            layout = block.layout()
            count += (layout.lineCount() if layout is not None else 0) or 1
            if limit is not None and count >= limit:
                break
            block = block.next()
        return max(1, count)

    def _max_height(self):
        base_h = ui_px(self.BASE_HEIGHT)
        pitch = max(self.fontMetrics().height(), self.fontMetrics().lineSpacing())
        grown = base_h + max(0, self.MAX_VISIBLE_LINES - 1) * pitch
        window = self.window()
        # 小窗口里不能让输入框把对话区挤没：最多占窗口高度的 45%。
        room = int((window.height() if window is not None else 0) * .45)
        return grown if room <= 0 else max(base_h, min(grown, room))

    def target_height(self):
        if not self._auto_height:
            return self.height()
        # Wrapped lines advance by lineSpacing, which can exceed glyph height.
        # Using glyph height underallocates and repeatedly toggles scrolling.
        base_h = ui_px(self.BASE_HEIGHT)
        pitch = max(1, self.fontMetrics().height(), self.fontMetrics().lineSpacing())
        maximum = self._max_height()
        limit = 1 + math.ceil((maximum - base_h) / pitch)
        wanted = base_h + max(0, self._visual_line_count(limit) - 1) * pitch
        return max(base_h, min(wanted, maximum))

    def sync_height(self, *_):
        if not self._height_timer.isActive():
            self._height_timer.start()

    def _update_height(self):
        if not self._auto_height:
            self._sync_content_inset()
            return
        base_h = ui_px(self.BASE_HEIGHT)
        wanted = self.target_height()
        if wanted != self._height:
            self._height = wanted
            self.setProperty(
                "_typographyControlHeight",
                self.BASE_HEIGHT if wanted == base_h else wanted / ui_scale(),
            )
            self.setFixedHeight(wanted)
            self.heightChanged.emit()
        self._sync_content_inset()

    def refresh_typography(self):
        self._update_height()

    # ── 内容垂直居中 ──────────────────────────────────────────
    # 固定高度按「一行 43→39」留的余量比一行字高出一截，而 QPlainTextEdit 默认
    # 把首行顶在文档上沿：光标条贴着输入框上边，下面空一大块，看着就不在中间。
    # 把多出来的高度对半分，用视口上边距把整块文字压到中线；多行按整块算，
    # 内容一旦超过可用高度（该出滚动条了）就退回顶部对齐，不留假留白。
    def _content_height(self, budget: int) -> int:
        """文档实际占高（含上下文档边距），累计到 ``budget`` 就停。

        不能拿 ``fontMetrics().lineSpacing()`` 乘行数：CJK 走回退字体，
        行高会比西文基线高一两像素，按标称行距算会把内容高度估小。
        """
        document = self.document()
        document_layout = document.documentLayout()
        pitch = max(1, self.fontMetrics().height(), self.fontMetrics().lineSpacing())
        total = 0
        block = document.firstBlock()
        while block.isValid() and total < budget:
            document_layout.ensureBlockLayout(block)
            layout = block.layout()
            count = (layout.lineCount() if layout is not None else 0) or 1
            for index in range(count):
                total += int(layout.lineAt(index).height()) if layout is not None else pitch
                if total >= budget:
                    break
            block = block.next()
        return total + int(document.documentMargin() * 2)

    def _sync_content_inset(self) -> None:
        if not self._center_content:
            if self._content_inset != 0:
                self._content_inset = 0
                self.setViewportMargins(0, 0, 0, 0)
                if self.hasFocus():
                    self.ensureCursorVisible()
                    if (method := QGuiApplication.inputMethod()) is not None:
                        method.update(Qt.InputMethodQuery.ImCursorRectangle)
            return
        # 视口高度已经扣掉了当前上边距，加回来才是这块区域的总高度。
        available = self.viewport().height() + self._content_inset
        if available <= 0:
            return
        content = self._content_height(available + 1)
        slack = available - content
        inset = max(0, slack // 2)
        if inset == self._content_inset:
            return
        self._content_inset = inset
        self.setViewportMargins(0, inset, 0, 0)
        if self.hasFocus():
            # 边距一改，光标在视口里的位置就变了，别让它停在可视区外。
            self.ensureCursorVisible()
            if (method := QGuiApplication.inputMethod()) is not None:
                method.update(Qt.InputMethodQuery.ImCursorRectangle)

    def resizeEvent(self, event):
        # 宽度变了，自动换行的折行数就变了，高度要跟着重算。
        super().resizeEvent(event)
        self._sync_caret_layer()
        if event.size().width() != event.oldSize().width():
            self.sync_height()
        if event.size().height() != event.oldSize().height():
            self._sync_content_inset()
            if self.hasFocus():
                self.ensureCursorVisible()

    # ── 自绘光标 ──────────────────────────────────────────────
    # 原生光标画的是整行行盒：西文上伸部把行盒撑高，CJK 字形只落在行盒下半截，
    # 空输入时那根白杠就顶着上沿、比占位字高出一截（用户反馈「光标条不在中间」）。
    # 按字形墨迹的中线自绘一根同样高的细条，盖住原生那根。
    CARET_WIDTH = 1.0
    # 取不到所在字时用它量墨迹：CJK 方块字的字形盒最稳定。
    CARET_PROBE_GLYPH = "国"
    # 原生光标关不掉（`setCursorWidth(0)` 仍会画 1 个物理像素，见下），只能盖住。
    # 自绘条不再另起独立定时器：Qt 的 `QPlainTextEdit` 在单击、双击或按键时并不会
    # 重置内部闪烁计时器，独立计时必然与原生节拍错相，在灭的那半拍露出底下 1px
    # 细线。这里直接读取 Qt 自身的绘制状态 `getPaintContext().cursorPosition >= 0`
    # 并在 `updateRequest` 时同帧刷新浮层，两边天然锁相。
    CARET_BLINKS = True

    def _init_caret(self):
        self.setCursorWidth(0)
        self._caret_on = True
        self._native_caret_on = False
        self._caret_layout_key = None
        self._caret_layout_ascent = 0.0
        # 占位文字的墨迹中线（视口坐标），量一次缓存；见 `_measure_placeholder_ink`。
        self._ink_center = None
        self._ink_key = None
        self._measuring = False
        self._ink_timer = QTimer(self)
        self._ink_timer.setSingleShot(True)
        self._ink_timer.setInterval(0)
        self._ink_timer.timeout.connect(self._measure_placeholder_ink)
        self._caret_layer = CaretLayer(self)
        self._sync_caret_layer()
        self.updateRequest.connect(self._on_caret_update_request)
        self.cursorPositionChanged.connect(self._refresh_caret)
        self.selectionChanged.connect(self._refresh_caret)
        self.textChanged.connect(self._refresh_caret)
        # 滚动只改 cursorRect、不发 cursorPositionChanged：不跟着刷，光标条会僵在
        # 原来的位置，文字从它底下滚过去。
        self.verticalScrollBar().valueChanged.connect(lambda *_: self._refresh_caret())

    def _native_caret_visible(self) -> bool:
        """Qt 原生光标当前这一拍是否处于亮起状态。"""
        return self.getPaintContext().cursorPosition >= 0

    def _on_caret_update_request(self, _rect, dy: int) -> None:
        """原生光标翻转或视口滚动时同步标脏整层浮层（早于本帧绘制）。

        原生闪烁只局部脏化行盒内那条窄带，而自绘条上下对称补长、左退 1px；
        在亮灭翻转或滚动时把浮层标脏，同一帧就能完整盖住或擦净，不留残尾。
        """
        native_on = self._native_caret_visible()
        if native_on != self._native_caret_on or dy != 0:
            self._native_caret_on = native_on
            self._caret_layer.update()

    def _refresh_caret(self) -> None:
        self._native_caret_on = self._native_caret_visible()
        self._caret_layer.update()

    def _restart_caret(self):
        """刷新自绘光标浮层，与 Qt 原生光标当前亮灭状态保持同步。"""
        self._caret_on = True
        self._refresh_caret()

    def _caret_should_show(self) -> bool:
        if not self._caret_on or not self.hasFocus() or self.isReadOnly() or not self.isEnabled():
            return False
        # 有选区或正在输入法组字时不画：前者原生也不画，后者由输入法自己定位。
        if self.textCursor().hasSelection() or self._is_composing:
            return False
        return (not self.CARET_BLINKS) or self._native_caret_visible()

    def _caret_line_ascent(self) -> float:
        """光标所在行的基线高度（含 CJK 回退字体，可能高于 fontMetrics）。"""
        if self.document().isEmpty() and self.placeholderText():
            return self._placeholder_ascent()
        layout = self.textCursor().block().layout()
        if layout is not None and layout.lineCount():
            line = layout.lineForTextPosition(self.textCursor().positionInBlock())
            if line.isValid():
                return float(line.ascent())
        return float(self.fontMetrics().ascent())

    def _placeholder_ascent(self) -> float:
        """占位串按控件字体排版后的行基线：它比空文档的行盒高（CJK 回退字体）。"""
        text = self.placeholderText() or self.CARET_PROBE_GLYPH
        key = (self.font().toString(), text)
        if key != self._caret_layout_key:
            layout = QTextLayout(text, self.font())
            layout.beginLayout()
            line = layout.createLine()
            if line.isValid():
                line.setLineWidth(1e6)
            layout.endLayout()
            self._caret_layout_key = key
            self._caret_layout_ascent = (float(line.ascent()) if line.isValid()
                                         else float(self.fontMetrics().ascent()))
        return self._caret_layout_ascent

    def _caret_glyph(self) -> str:
        """取光标旁的字符来量墨迹；空文档用占位串首字。"""
        if self.document().isEmpty():
            text = self.placeholderText()
            return text[0] if text else self.CARET_PROBE_GLYPH
        position = self.textCursor().position()
        text = self.toPlainText()
        for index in (position - 1, position):
            if 0 <= index < len(text) and not text[index].isspace():
                return text[index]
        return self.CARET_PROBE_GLYPH

    def _caret_ink_center(self) -> float:
        """字形墨迹的垂直中线相对行顶的偏移（行顶由 cursorRect 给出）。"""
        metrics = self.fontMetrics()
        ink = metrics.tightBoundingRect(self._caret_glyph())
        if ink.isEmpty():
            ink = metrics.tightBoundingRect(self.CARET_PROBE_GLYPH)
        return self._caret_line_ascent() + (ink.top() + ink.bottom()) / 2.0

    # ── 占位文字的墨迹中线（量出来，不靠推）─────────────────────
    # 空输入时那行字是 Qt 按样式表里的字体自己画的：`self.font()` 拿到的是控件
    # 字体，两者未必同一个（QSS 的 font-family/font-size 落到绘制上，控件字体却
    # 可能还是旧的），于是 `tightBoundingRect` 推出来的墨迹中线会和真画出来的差
    # 一两像素——用户看到的就是"光标条比文字高半截"。
    # 所以这里直接把控件画一遍，扫像素求墨迹中线；结果按「字体+占位串+视口尺寸」
    # 缓存，只在状态变化时重量一次。
    def _ink_measure_key(self):
        viewport = self.viewport()
        return (self.font().toString(), self.placeholderText(), viewport.width(),
                viewport.height(), self._content_inset, self.devicePixelRatioF())

    @staticmethod
    def _ink_rows(image) -> list[int]:
        """扫出一张图里"和底色不同"的行号。"""
        raw = bytes(image.constBits())
        stride = image.bytesPerLine()
        span = image.width() * 4
        # 整行整行地比，前提是底色是平的：背景一旦有渐变，每一行都会被算成墨迹。
        corner = image.pixel(0, 0)
        probes = [(x, y) for x in (0, image.width() // 2, image.width() - 2)
                  for y in (0, image.height() - 1)]
        if any(image.pixel(x, y) != corner for x, y in probes):
            return []
        background = raw[:4] * image.width()   # 左上角像素当底色
        return [y for y in range(image.height())
                if raw[y * stride:y * stride + span] != background]

    def _measure_placeholder_ink(self) -> None:
        previous = self._ink_center
        self._ink_key = self._ink_measure_key()
        self._ink_center = None
        if not self.document().isEmpty() or not self.placeholderText():
            return
        viewport = self.viewport()
        if viewport.width() <= 1 or viewport.height() <= 1:
            return
        # 按逻辑像素画一遍就够：Qt 的 render 不跟 DPR 缩放，放大画布只会把内容
        # 留在左上角，量出来的行号还得再除回去——多此一举，反而引入半像素误差。
        image = QImage(viewport.size(), QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.black)
        # 量的这一遍不能把光标条自己画进去，否则整列墨迹会把行范围撑满。
        self._measuring = True
        try:
            viewport.render(image)
        finally:
            self._measuring = False
        rows = self._ink_rows(image)
        if not rows:
            return
        # 行号是像素下标，墨迹占的是 [rows[0], rows[-1]+1) 这一段，中线要按这个取；
        # 直接 (首+尾)/2 会系统性地偏低半像素。
        self._ink_center = (rows[0] + rows[-1] + 1) / 2.0
        if self._ink_center != previous:
            # 量完立刻重画一帧，别等下一次闪烁才把光标条挪到位。
            self._caret_layer.update()

    def _ensure_placeholder_ink_measured(self) -> None:
        if (self.isVisible() and not self._measuring
                and self.document().isEmpty() and self.placeholderText()
                and self._ink_key != self._ink_measure_key()):
            self._measure_placeholder_ink()

    def _schedule_ink_measure(self) -> None:
        if not self._ink_timer.isActive():
            self._ink_timer.start()

    def _caret_rect(self):
        if not self._caret_should_show():
            return None
        box = self.cursorRect()
        if box.height() <= 0:
            return None
        height = float(box.height())
        center = box.top() + self._caret_ink_center()
        # 空输入时以占位文字真画出来的墨迹中线为准；还没量到就先按度量画，
        # 量完的那一帧再对齐（计时器 0ms，肉眼看不到跳）。
        if self.document().isEmpty() and self.placeholderText():
            if self._ink_key != self._ink_measure_key():
                self._schedule_ink_measure()
            elif self._ink_center is not None:
                center = self._ink_center
        return QRectF(float(box.x()), center - height / 2.0, self.CARET_WIDTH, height)

    def _caret_device_rect(self, rect: QRectF):
        """把光标条换算成物理像素整数格：`(left, top, width, height)`，单位是设备像素。

        1 逻辑像素在 1.5x / 2.25x 屏上是 1.5 / 2.25 个物理像素，边缘落在半格上
        就会被摊成一列满、一列半亮，上下端还可能差一行——放大看就是"毛边"。
        按设备像素取整之后再画，才是齐的整两列。

        左边再退一格：原生光标关不掉（`setCursorWidth(0)` 时 Qt 仍按最小 1 个
        物理像素画，而且常画在 `cursorRect.x()` 偏左半格的位置），退这一格才能把
        它整个盖在自绘条下面，不会在旁边露出第二根。
        """
        ratio = self.devicePixelRatioF() or 1.0
        left = round(rect.left() * ratio) - 1
        width = max(1, round(rect.width() * ratio))
        center = (rect.top() + rect.height() / 2.0) * ratio
        half = max(0.5, round(rect.height() * ratio) / 2.0)
        # 原生光标从行盒顶开始画，有时还比行盒再高出一两格。自绘条按墨迹中线摆，
        # 顶边常常落在原生光标下面，顶上就露出一小截（用户截图里那道台阶）。
        # 顶边不够高就在**两头对称**补长：既盖住原生那根，中线又不动。
        line_top = round(self.cursorRect().top() * ratio) - 1
        if line_top < center - half:
            half = center - line_top
        height = max(1, round(half * 2))
        # 中线落在半格上时高度取奇数、落在整格上时取偶数，`top` 才能是整数，
        # 光标条的中线才会和墨迹中线严丝合缝（否则总要差半像素）。
        if (height % 2 == 1) != (abs(center - round(center)) > 0.25):
            height += 1
        top = round(center - height / 2.0)
        return left, top, width, height, ratio

    def _sync_caret_layer(self):
        """浮层铺满视口；每次都 raise 一下，免得被别的子控件压到下面。"""
        layer = getattr(self, "_caret_layer", None)
        if layer is None:
            return
        layer.setGeometry(self.viewport().rect())
        layer.raise_()
        layer.show()

    def set_attachment_drop_surface(self, surface):
        """Let the entire composer, including its margins and toolbar, receive files."""
        if self._attachment_drop_surface is not None:
            self._set_attachment_drop_active(False)
            self._attachment_drop_surface.removeEventFilter(self)
        self._attachment_drop_surface = surface
        surface.setAcceptDrops(True)
        surface.installEventFilter(self)

    @staticmethod
    def _has_attachment(source):
        return source.hasImage() or any(url.isLocalFile() for url in source.urls())

    def _can_attach(self):
        return (self.isEnabled() and not self.isReadOnly()
                and (self.attachments_enabled is None or self.attachments_enabled()))

    def _set_attachment_drop_active(self, active):
        surface = self._attachment_drop_surface
        if surface is not None and bool(surface.property("attachmentDropActive")) != active:
            surface.setProperty("attachmentDropActive", active)
            surface.update()

    def _handle_attachment_drag(self, event):
        if event.type() == QEvent.Type.DragLeave:
            self._set_attachment_drop_active(False)
            event.accept()
            return True
        if not self._has_attachment(event.mimeData()):
            self._set_attachment_drop_active(False)
            return False
        # Attachment imports always copy; never let a source remove the file.
        if not self._can_attach() or not (event.possibleActions() & Qt.DropAction.CopyAction):
            self._set_attachment_drop_active(False)
            event.ignore()
            return True
        if event.type() == QEvent.Type.Drop:
            self._set_attachment_drop_active(False)
            self.insertFromMimeData(event.mimeData())
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self._set_attachment_drop_active(True)
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        return True

    def canInsertFromMimeData(self, source):
        if self._has_attachment(source):
            return self._can_attach()
        return super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if self._has_attachment(source) and not self._can_attach():
            return
        if source.hasUrls():
            paths = [url.toLocalFile() for url in source.urls() if url.isLocalFile()]
            if paths:
                self.filesAttached.emit(paths)
                return
        if source.hasImage():
            self.imageAttached.emit(source.imageData())
            return
        super().insertFromMimeData(source)

    def dragEnterEvent(self, event):
        if not self._handle_attachment_drag(event):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if not self._handle_attachment_drag(event):
            super().dragMoveEvent(event)

    def dragLeaveEvent(self, event):
        self._set_attachment_drop_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        if not self._handle_attachment_drag(event):
            super().dropEvent(event)

    def _restore_placeholder_palette(self):
        """Restore the current theme's placeholder after QSS style changes."""
        palette = self.palette()
        tone = theme.token_color("faint")
        if palette.color(QPalette.ColorRole.PlaceholderText) != tone:
            palette.setColor(QPalette.ColorRole.PlaceholderText, tone)
            self.setPalette(palette)

    def setPlaceholderText(self, text):
        self._idle_placeholder = text
        self._sync_placeholder()

    def _sync_placeholder(self):
        super().setPlaceholderText("" if self._is_composing or not self.document().isEmpty() else self._idle_placeholder)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        # 拖选途中焦点被抢走（切窗口等）：停掉自动滚动的拍子，别留一个
        # 在后台继续滚滚动条的定时器。
        self._set_app_filter(False)
        self._end_drag_selection()
        self._is_composing = False
        self._caret_on = False
        self._native_caret_on = False
        self._sync_placeholder()
        self._caret_layer.update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in _PROMPT_FILTER_EVENTS:
            return False
        viewport = self.viewport()
        if kind == QEvent.Type.MouseMove:
            if watched is viewport:
                # 给 mouseMoveEvent 打标记：这条移动确实经过了视口转发，且局部坐标
                # 与全局坐标对得上。合成移动（拖动中滚动条把手等几何变化触发的那条）
                # 虽然也发到视口，但局部坐标是窗口系的（实测 y 偏了整个视口高度），
                # mapFromGlobal 对不上——不能当拖动位置用。
                mapped = viewport.mapFromGlobal(event.globalPosition().toPoint())
                local = event.position().toPoint()
                self._drag_via_viewport = (abs(mapped.x() - local.x()) <= 1
                                           and abs(mapped.y() - local.y()) <= 1)
                return super().eventFilter(watched, event)
            return False
        if kind == QEvent.Type.Resize:
            if watched is self.window():
                # The window-height cap can change without a change in text width.
                self.sync_height()
            return super().eventFilter(watched, event) if watched is viewport else False
        if kind in _PROMPT_DROP_EVENTS:
            if watched is self._attachment_drop_surface and self._handle_attachment_drag(event):
                return True
            return super().eventFilter(watched, event) if watched is viewport else False
        # Blank glass surfaces and labels do not normally take keyboard focus.
        # Clicking them must still stop the editor's blinking caret.
        if (kind == QEvent.Type.MouseButtonPress and self.hasFocus()
                and belongs_to(self.window(), watched)
                and watched is not self and not self.isAncestorOf(watched)):
            self.clearFocus()
        return super().eventFilter(watched, event) if watched is viewport else False

    def inputMethodQuery(self, query):
        result = super().inputMethodQuery(query)
        if query == Qt.InputMethodQuery.ImCursorRectangle and isinstance(result, (QRect, QRectF)):
            # `setCursorWidth(0)` keeps Qt's native caret minimal, but leaves
            # `ImCursorRectangle` empty (`width == 0`), so Qt skips mapping it
            # through `inputItemTransform()` and anchors the OS IME popup at
            # the window top-left. Include `viewport().pos()` for `_content_inset`.
            offset = self.viewport().pos()
            return QRectF(
                result.x() + offset.x(),
                result.y() + offset.y(),
                max(1.0, float(result.width())),
                max(1.0, float(result.height())),
            )
        return result

    def inputMethodEvent(self, event):
        # IME preedit is not document text yet, but is already visible input.
        self._is_composing = bool(event.preeditString())
        if self._is_composing or event.commitString():
            super().setPlaceholderText("")
        super().inputMethodEvent(event)
        self._sync_placeholder()
        self._refresh_caret()

    def event(self, event):
        # Tab never reaches keyPressEvent while tabChangesFocus is on, so the
        # slash-command completion has to happen here.
        if (event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Tab
                and not event.modifiers()
                and not self._is_composing
                and self._complete_command()):
            event.accept()
            return True
        result = super().event(event)
        if event.type() in {QEvent.Type.Polish, QEvent.Type.StyleChange}:
            # QSS also sets PlaceholderText to the foreground; restore its
            # quieter semantic color after polishing.
            self._restore_placeholder_palette()
        return result

    def keyPressEvent(self, event):
        if event.text() and event.text().isprintable():
            super().setPlaceholderText("")
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            ctrl_mode = getattr(self, "send_shortcut", "enter") == "ctrl_enter"
            mods = event.modifiers()
            if (bool(mods & Qt.KeyboardModifier.ControlModifier) if ctrl_mode
                    else not (mods & Qt.KeyboardModifier.ShiftModifier)):
                self.submitted.emit()
                event.accept()
            else:
                super().keyPressEvent(event)
        elif (event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)
              and self._at_history_edge(event.key())
              and self._navigate_history(event.key())):
            event.accept()
            return
        else:
            super().keyPressEvent(event)

    def _at_history_edge(self, key):
        cursor = QTextCursor(self.textCursor())
        move = QTextCursor.MoveOperation.Up if key == Qt.Key.Key_Up else QTextCursor.MoveOperation.Down
        return not cursor.movePosition(move)

    def _complete_command(self):
        """Tab completes the leading slash command token without clobbering other text."""
        provider = self.completion_provider
        if provider is None:
            return False
        cursor = self.textCursor()
        if cursor.hasSelection():
            return False
        text = self.toPlainText()
        if "\n" in text:
            return False
        pos = cursor.position()
        before = text[:pos]
        after = text[pos:]
        stripped_all = text.lstrip(" \t")
        if stripped_all.startswith("/") and not any(char.isspace() for char in stripped_all):
            candidates = provider(text)
            if not candidates:
                return False
            token_start = len(text) - len(stripped_all)
            cursor.beginEditBlock()
            cursor.setPosition(token_start)
            cursor.setPosition(len(text), QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText(f"/{candidates[0].name} ")
            cursor.endEditBlock()
            self.setTextCursor(cursor)
            return True
        stripped = before.lstrip(" \t")
        if not stripped.startswith("/") or any(char.isspace() for char in stripped):
            return False
        if after and not after[0].isspace():
            return False
        candidates = provider(before)
        if not candidates:
            return False
        token_start = len(before) - len(stripped)
        suffix = "" if after.startswith(" ") else " "
        cursor.beginEditBlock()
        cursor.setPosition(token_start)
        cursor.setPosition(pos, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(f"/{candidates[0].name}{suffix}")
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def reset_history_navigation(self):
        """Clear recalled prompt history state when the draft changes or is submitted."""
        self._history_index = None
        self._history_draft = ""

    def _on_text_changed_history(self):
        if not self._navigating_history:
            self.reset_history_navigation()

    def _set_history_text(self, text: str):
        self._navigating_history = True
        try:
            self.setPlainText(text)
        finally:
            self._navigating_history = False
        self.moveCursor(self.textCursor().MoveOperation.End)

    def _navigate_history(self, key):
        """Up/Down recall previously sent prompts, like the terminal client."""
        history = list(self.history)
        if not history:
            return False
        if key == Qt.Key.Key_Up:
            if self._history_index is None:
                self._history_draft = self.toPlainText()
                self._history_index = len(history) - 1
            elif self._history_index > 0:
                self._history_index -= 1
            else:
                return True
        else:
            if self._history_index is None:
                return False
            if self._history_index >= len(history) - 1:
                self._history_index = None
                self._set_history_text(self._history_draft)
                return True
            self._history_index += 1
        self._set_history_text(history[self._history_index])
        return True


TOP_BAR_HEIGHT = 58
class TopBar(QWidget):
    """各主题共用的顶部栏：面包屑、运行状态和窗口操作。

    有壁纸时先绘制同位置的背景，再叠主题底色，保持顶部与内容区的壁纸连续。
    这里只是内容区表头（标题 + 右侧开关），**不承担窗口拖动/双击最大化**：
    标题栏只有最上面那条 `WindowCommandBar`，否则在这一行空白处按下也会
    把窗口从最大化状态拽下来，看着像"莫名缩小"。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(TOP_BAR_HEIGHT)
        self._header_backdrop_cache = None

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_opaque_attribute()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._header_backdrop_cache = None
        self._sync_opaque_attribute()

    def _shows_chat_panel(self) -> bool:
        window = self.window()
        stack = getattr(window, "main_stack", None)
        chat = getattr(window, "chat_panel", None)
        return stack is not None and chat is not None and stack.currentWidget() is chat

    def _paint_divider(self, painter, *, divider: bool = False, divider_color=None):
        """TopBar omits the static bottom hairline divider across all pages."""
        if not divider:
            return
        from codepulse.desktop.theme.desktop_ui import draw_hairline

        painter.save()
        ratio = painter.device().devicePixelRatioF() or 1.0
        draw_hairline(painter, 0, self.height() - 1 / ratio, self.width(), color=divider_color)
        painter.restore()

    def _sync_opaque_attribute(self) -> bool:
        window = self.window()
        bg = getattr(window, "_background_pixmap", None)
        has_wallpaper = bg is not None and not bg.isNull()
        effects_active = bool(getattr(window, "_wallpaper_effects_active", False))
        radius = window_corner_radius(self)
        curved = bool(radius) and surface_has_curves(window_surface_path(self))
        opaque = (not curved) and (
            has_wallpaper or effects_active or QColor(theme.token("topbar")).alpha() == 255
        )
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)
        return opaque

    def _paint_header_backdrop(self, painter, window, *, effects_active: bool, has_wallpaper: bool, curved: bool):
        from .surface import paint_effects_header
        if effects_active and paint_effects_header(self, painter, divider=False):
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, curved)
        if not curved:
            rect = QRectF(self.rect())
            if has_wallpaper:
                painter.save()
                origin = self.mapTo(window, QPoint(0, 0))
                painter.translate(-origin.x(), -origin.y())
                window._paint_background_image(painter)
                painter.restore()
                veil = QColor(theme.token("topbar"))
                veil.setAlpha(246 if theme.is_dark() else 242)
                painter.fillRect(rect, veil)
            else:
                painter.fillRect(rect, QColor(theme.token("topbar")))
            return
        surface = window_surface_path(self)
        if has_wallpaper:
            painter.save()
            painter.setClipPath(surface)
            origin = self.mapTo(window, QPoint(0, 0))
            painter.translate(-origin.x(), -origin.y())
            window._paint_background_image(painter)
            painter.restore()
            veil = QColor(theme.token("topbar"))
            veil.setAlpha(246 if theme.is_dark() else 242)
            painter.fillPath(surface, veil)
        else:
            painter.fillPath(surface, QColor(theme.token("topbar")))

    def paintEvent(self, event):
        window = self.window()
        divider = False
        bg = getattr(window, "_background_pixmap", None)
        has_wallpaper = bg is not None and not bg.isNull()
        effects_active = bool(getattr(window, "_wallpaper_effects_active", False))
        radius = window_corner_radius(self)
        curved = bool(radius) and surface_has_curves(window_surface_path(self))
        opaque = (not curved) and (
            has_wallpaper or effects_active or QColor(theme.token("topbar")).alpha() == 255
        )
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)

        with QPainter(self) as painter:
            if not effects_active and not has_wallpaper and not curved:
                painter.fillRect(event.rect(), QColor(theme.token("topbar")))
                self._paint_divider(painter, divider=divider)
                return

            fading = bool(getattr(window, "_background_fade_start", 0.0))
            if (has_wallpaper or effects_active) and not fading and self.width() > 0 and self.height() > 0:
                dpr = self.devicePixelRatioF() or 1.0
                origin = self.mapTo(window, QPoint(0, 0))
                bg_painter = getattr(window, "_paint_background_image", None)
                bg_painter_id = id(getattr(bg_painter, "__func__", bg_painter))
                anim = theme.animation_enabled()
                key = (
                    self.width(), self.height(), dpr, origin.x(), origin.y(),
                    theme.current(), anim,
                    bg.cacheKey() if bg is not None else 0,
                    getattr(window, "_background_cache_key", None),
                    effects_active, curved, bg_painter_id,
                )
                cached = self._header_backdrop_cache
                if cached is None or cached[0] != key:
                    pixmap = QPixmap(max(1, math.ceil(self.width() * dpr)),
                                     max(1, math.ceil(self.height() * dpr)))
                    pixmap.setDevicePixelRatio(dpr)
                    pixmap.fill(Qt.GlobalColor.transparent)
                    with QPainter(pixmap) as cache_painter:
                        self._paint_header_backdrop(
                            cache_painter, window,
                            effects_active=effects_active,
                            has_wallpaper=has_wallpaper,
                            curved=curved,
                        )
                    bg_painter = getattr(window, "_paint_background_image", None)
                    key = (
                        self.width(), self.height(), dpr, origin.x(), origin.y(),
                        theme.current(), theme.animation_enabled(),
                        bg.cacheKey() if bg is not None else 0,
                        getattr(window, "_background_cache_key", None),
                        effects_active, curved,
                        id(getattr(bg_painter, "__func__", bg_painter)),
                    )
                    self._header_backdrop_cache = (key, pixmap)
                    cached_pixmap = pixmap
                else:
                    cached_pixmap = cached[1]
                dirty = event.rect()
                if not dirty.isEmpty():
                    src = QRectF(dirty.x() * dpr, dirty.y() * dpr,
                                 dirty.width() * dpr, dirty.height() * dpr)
                    painter.drawPixmap(QRectF(dirty), cached_pixmap, src)
                self._paint_divider(painter, divider=divider)
                return

            self._paint_header_backdrop(
                painter, window,
                effects_active=effects_active,
                has_wallpaper=has_wallpaper,
                curved=curved,
            )
            self._paint_divider(painter, divider=divider)

