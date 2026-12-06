"""窗口框架控件：会话列表、composer 输入框与顶栏。"""
from __future__ import annotations

import math

from PySide6.QtCore import QDateTime, QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPalette, QPixmap, QTextCursor
from PySide6.QtWidgets import QApplication, QListWidget, QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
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
        # 不按下鼠标也要收 MouseMove，否则悬停卡只在拖拽时才更新。
        self.viewport().setMouseTracking(True)
        self._hovered_item = None

    def viewportEvent(self, event):
        kind = event.type()
        if kind == QEvent.Type.MouseMove:
            item = self.itemAt(event.position().toPoint())
            if item is None:
                if self._hovered_item is not None:
                    self._hovered_item = None
                    self._hovered_rect = None
                    self.hoverCleared.emit()
            else:
                row = self.visualItemRect(item)
                mapped = QRect(self.viewport().mapTo(self.window(), row.topLeft()), row.size())
                # 只在行或其窗口位置变化时上报：行内移动本就不重建卡片，每次
                # 移动都发信号只是白做一次信号编组。位置变了（缩放/滚动）仍要
                # 重发，下游靠新的 row_rect 重摆悬停卡。
                if item is not self._hovered_item or mapped != self._hovered_rect:
                    self._hovered_item = item
                    self._hovered_rect = mapped
                    self.rowHovered.emit(item, mapped)
        elif kind == QEvent.Type.Leave:
            self.hoverCleared.emit()
        if (theme.is_dark() or self.property("compactConversation")) and event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            item = self.itemAt(event.position().toPoint())
            if item is not None:
                row = self.visualItemRect(item)
                menu_rect = getattr(self.itemDelegate(), 'menu_rect', None)
                target = (menu_rect(row, self.indexFromItem(item)) if callable(menu_rect)
                          else QRectF(row).adjusted(row.width()-36, 0, 0, 0))
                if target.contains(event.position()):
                    self.menuRequested.emit(event.position().toPoint())
                    event.accept()
                    return True
        if event.type() == QEvent.Type.ContextMenu:
            self.menuRequested.emit(event.pos())
            event.accept()
            return True
        return super().viewportEvent(event)


class PromptEdit(ChatPlainTextEdit):
    submitted = Signal()
    filesAttached = Signal(list)
    imageAttached = Signal(object)
    # 高度变了要通知外层重排：输入框是手动 setGeometry 定位的，
    # 自己长高不会自动把 composer 往上顶。
    heightChanged = Signal()

    # 单行时的高度，和改前的 `setFixedHeight(43)` 一致 —— 空态外观不能变。
    BASE_HEIGHT = 43
    # 最多长到这么多行，再多就交给滚动条。取 12 行是按参考界面（约 10 行仍完整可见）
    # 留一点余量；真正的上限还受窗口高度 45% 约束，小窗口不会把对话区挤没。
    MAX_VISIBLE_LINES = 12

    def __init__(self, parent=None):
        super().__init__(parent)
        self._idle_placeholder = ""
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
        self._height = self.BASE_HEIGHT
        # Text changes and IME preedit can invalidate block layouts several
        # times in one input event. Measure once after Qt has settled them;
        # changing geometry inside those notifications makes the composer jump.
        self._height_timer = QTimer(self)
        self._height_timer.setSingleShot(True)
        self._height_timer.setInterval(0)
        self._height_timer.timeout.connect(self._update_height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFixedHeight(self._height)
        self.textChanged.connect(self._sync_placeholder)
        self.textChanged.connect(self.sync_height)
        # 自动换行折出来的行不会触发 textChanged，只会让文档尺寸变，得单独听。
        self.document().documentLayout().documentSizeChanged.connect(self.sync_height)
        self._init_drag_selection()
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
        if self.hasFocus():
            self._set_app_filter(True)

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
        pitch = max(self.fontMetrics().height(), self.fontMetrics().lineSpacing())
        grown = self.BASE_HEIGHT + max(0, self.MAX_VISIBLE_LINES - 1) * pitch
        window = self.window()
        # 小窗口里不能让输入框把对话区挤没：最多占窗口高度的 45%。
        room = int((window.height() if window is not None else 0) * .45)
        return grown if room <= 0 else max(self.BASE_HEIGHT, min(grown, room))

    def target_height(self):
        # Wrapped lines advance by lineSpacing, which can exceed glyph height.
        # Using glyph height underallocates and repeatedly toggles scrolling.
        pitch = max(1, self.fontMetrics().height(), self.fontMetrics().lineSpacing())
        maximum = self._max_height()
        limit = 1 + math.ceil((maximum - self.BASE_HEIGHT) / pitch)
        wanted = self.BASE_HEIGHT + max(0, self._visual_line_count(limit) - 1) * pitch
        return max(self.BASE_HEIGHT, min(wanted, maximum))

    def sync_height(self, *_):
        if not self._height_timer.isActive():
            self._height_timer.start()

    def _update_height(self):
        wanted = self.target_height()
        if wanted != self._height:
            self._height = wanted
            self.setFixedHeight(wanted)
            self.heightChanged.emit()

    def resizeEvent(self, event):
        # 宽度变了，自动换行的折行数就变了，高度要跟着重算。
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.sync_height()
        if event.size().height() != event.oldSize().height() and self.hasFocus():
            self.ensureCursorVisible()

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
        self._sync_placeholder()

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

    def inputMethodEvent(self, event):
        # IME preedit is not document text yet, but is already visible input.
        self._is_composing = bool(event.preeditString())
        if self._is_composing or event.commitString():
            super().setPlaceholderText("")
        super().inputMethodEvent(event)
        self._sync_placeholder()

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
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.submitted.emit()
            event.accept()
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
        """Tab completes the first matching slash command when one applies."""
        provider = self.completion_provider
        if provider is None:
            return False
        candidates = provider(self.toPlainText())
        if not candidates:
            return False
        self.setPlainText(f"/{candidates[0].name} ")
        self.moveCursor(self.textCursor().MoveOperation.End)
        return True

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
                self.setPlainText(self._history_draft)
                self.moveCursor(self.textCursor().MoveOperation.End)
                return True
            self._history_index += 1
        self.setPlainText(history[self._history_index])
        self.moveCursor(self.textCursor().MoveOperation.End)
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
        self._init_busy_line()

    # ---- 底部状态线（空闲=静态线；模型工作=橙黄色脉动）----------------

    # 静止色：深色档是暗金，浅色档是中性灰（与旧观感一致）
    _IDLE_DARK = QColor(181, 138, 23, 235)
    _IDLE_LIGHT = QColor(193, 198, 205)

    # 橙黄暖色色带，首尾同色以便无缝循环。
    _WORK_BAND = (
        (0.00, 245, 158, 11),
        (0.25, 255, 181, 46),
        (0.50, 250, 204, 21),
        (0.75, 255, 181, 46),
        (1.00, 245, 158, 11),
    )

    _PULSE_MS = 2600          # 一次呼吸的默认周期（心跳感，约 23 次/分）
    _HUE_LOOP = 2             # 色相在可视宽度内循环的圈数
    # 横向流动与呼吸共用同一个相位推进量，但走速不同：流走一整轮彩色
    # （色相循环一圈）需要 FLOW_RATIO 倍的呼吸周期。取 1.0 即"一呼一吸
    # 正好让暖色色带流过一轮"，节奏统一且不会快得晃眼。
    _FLOW_RATIO = 1.0

    def _init_busy_line(self):
        """初始化状态线的动画状态。默认静止，避免未工作时空烧 CPU。"""
        self._busy = False
        self._busy_phase = 0.0        # 0..1 呼吸相位
        self._busy_spread = 0.0       # 当前彩度（0=暗金 → 1=亮橙黄）
        self._busy_target_spread = 0.0
        self._pulse_ms = self._PULSE_MS   # 当前脉动周期（可随能力模式调整）
        self._timer = QTimer(self)
        self._timer.setInterval(16)   # ~60fps
        self._timer.timeout.connect(self._on_busy_tick)
        self._last_tick_ms = 0
        self._last_beam_span = None
        self._last_busy_paint_ms = 0

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_opaque_attribute()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._header_backdrop_cache = None
        self._sync_opaque_attribute()

    def set_busy(self, busy: bool) -> None:
        """模型是否处于工作状态。切到 True 启动动效，切回 False 平滑淡回静态线。"""
        busy = bool(busy)
        if busy == self._busy:
            return
        self._busy = busy
        self._busy_target_spread = 1.0 if busy else 0.0
        self._sync_opaque_attribute()
        if busy and not self._timer.isActive():
            self._last_tick_ms = QDateTime.currentMSecsSinceEpoch()
            self._timer.start()
        self.update()

    def set_pulse_speed(self, pulse_ms: int) -> None:
        """调整脉动周期（毫秒）。越小越快。

        只改周期、不重置相位，所以切换档位时线上的呼吸是"继续往下走、
        只是变快/变慢"，不会突然跳一下。非法值（<=0）忽略。
        """
        try:
            pulse_ms = int(pulse_ms)
        except (TypeError, ValueError):
            return
        if pulse_ms <= 0 or pulse_ms == self._pulse_ms:
            return
        self._pulse_ms = pulse_ms

    def pulse_speed(self) -> int:
        """当前脉动周期（毫秒），供测试与外部读取。"""
        return self._pulse_ms

    def is_busy(self) -> bool:
        return self._busy

    def _on_busy_tick(self):
        """推进呼吸与流动。刻意挂在自己身上，窗口销毁随之停止，无需外部清理。"""
        now = QDateTime.currentMSecsSinceEpoch()
        dt = now - self._last_tick_ms
        self._last_tick_ms = now
        if dt <= 0:
            dt = self._timer.interval()
        # 相位推进：用真实时间差而不是"每帧加固定量"，掉帧时节奏不漂
        self._busy_phase = (self._busy_phase + dt / self._pulse_ms) % 1.0

        # 彩度指数缓动：淡入稍慢、淡出稍快
        k = 0.12 if self._busy_target_spread > self._busy_spread else 0.16
        self._busy_spread += (self._busy_target_spread - self._busy_spread) * k

        if not self._busy and self._busy_spread < 0.004:
            # 已经淡回静态线，停表省电
            self._busy_spread = 0.0
            self._timer.stop()
        window = self.window()
        if (self.parentWidget() is not None and not self.isVisible()) or (
            window is not None and window is not self and window.isMinimized()
        ):
            return
        # When scrolled/live HTML preview is running and shimmer opacity has
        # settled, pace divider repaints to ~30Hz and invalidate only the moving
        # beam span (inset from outer 2px borders when possible) so parent glass
        # frames and adjacent WorkspaceEdge do not repaint every 16ms.
        transcript = getattr(window, "transcript", None) if window is not None else None
        scrolling = bool(transcript is not None and hasattr(transcript, "is_scrolling") and transcript.is_scrolling())
        preview_page = getattr(getattr(window, "file_workspace", None), "_html_preview_page", None) if window is not None else None
        live_html = bool(preview_page is not None and preview_page.isVisible() and not getattr(preview_page, "_unloaded", True))
        if (scrolling or live_html) and abs(self._busy_target_spread - self._busy_spread) < 0.02 and self._busy:
            if self._last_busy_paint_ms and (now - self._last_busy_paint_ms) < (48 if scrolling else 30):
                return
        self._last_busy_paint_ms = now
        w = self.width()
        y_top = max(0, self.height() - 4)
        length = min(140.0, w * 0.16)
        x = (self._busy_phase % 1.0) * (w + length) - length
        new_left = max(0, int(x) - 2)
        new_right = min(w, int(x + length) + 3)
        prev = getattr(self, "_last_beam_span", None)
        self._last_beam_span = (new_left, new_right)
        if prev is not None and not (new_left == 0 and prev[0] == 0 and new_right == w):
            dirty_left = max(0, min(prev[0], new_left))
            dirty_right = min(w, max(prev[1], new_right))
            # Avoid touching MainPanelFrame's 2px side borders when beam is clear inside.
            if dirty_left > 2 and dirty_right < w - 2:
                self.update(dirty_left, y_top, max(1, dirty_right - dirty_left), 4)
                return
        # Only the bottom divider moves. Repainting the whole header at 60 Hz
        # also redraws its wallpaper and child controls during a long task.
        self.update(0, y_top, w, 4)

    @staticmethod
    def _breath_brightness(phase: float) -> float:
        """呼吸亮度曲线：0..1 的余弦，谷底仍保持可见。

        抽成静态方法是为了能被测试直接调用——否则测试只能照抄一遍公式，
        源码改了测试也不知道（那种测试等于没有）。
        """
        breath = 0.5 - 0.5 * math.cos(phase * 2 * math.pi)
        return 0.62 + 0.38 * breath

    @staticmethod
    def _work_color_at(t: float) -> tuple[int, int, int]:
        """在橙黄色带上按 t 取样（线性插值）。

        ``t`` 不加取模——1.0 必须落在色带**末尾那一档**（与 0.0 同色，
        靠色表本身闭环），这样"首尾闭合"才是色表真的做到了，而不是
        被取模掩盖。调用方自行传入想要的 t。
        """
        band = TopBar._WORK_BAND
        for i in range(len(band) - 1):
            p0, *c0 = band[i]
            p1, *c1 = band[i + 1]
            if p0 <= t <= p1:
                span = p1 - p0
                k = 0.0 if span <= 0 else (t - p0) / span
                return tuple(round(a + (b - a) * k) for a, b in zip(c0, c1))
        # 越界时退回端点，避免抛异常
        return band[-1][1:] if t >= band[-1][0] else band[0][1:]

    def _shows_chat_panel(self) -> bool:
        window = self.window()
        stack = getattr(window, "main_stack", None)
        chat = getattr(window, "chat_panel", None)
        return stack is not None and chat is not None and stack.currentWidget() is chat

    def _paint_busy_line(self, painter, *, divider: bool = True, ink=None, divider_color=None):
        """A fine divider with a short, monochrome running indicator."""
        painter.save()
        if divider:
            from codepulse.desktop.theme.desktop_ui import draw_hairline
            ratio = painter.device().devicePixelRatioF() or 1.0
            draw_hairline(painter, 0, self.height() - 1 / ratio, self.width(), color=divider_color)
        if self._busy_spread > .004 and not getattr(self, "_suppress_busy_grab", False):
            tone = QColor(ink) if ink is not None else theme.token_color("ink")
            tone.setAlpha(round(180 * self._busy_spread))
            length = min(140, self.width() * .16)
            x = (self._busy_phase % 1) * (self.width() + length) - length
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.fillRect(QRectF(x, max(0.0, self.height() - 2.0), length, 2.0), tone)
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
        divider = not self._shows_chat_panel()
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
                self._paint_busy_line(painter, divider=divider)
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
                self._paint_busy_line(painter, divider=divider)
                return

            self._paint_header_backdrop(
                painter, window,
                effects_active=effects_active,
                has_wallpaper=has_wallpaper,
                curved=curved,
            )
            self._paint_busy_line(painter, divider=divider)

