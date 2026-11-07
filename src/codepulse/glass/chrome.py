"""窗口框架控件：会话列表、composer 输入框与顶栏。"""
from __future__ import annotations

import math

from PySide6.QtCore import QDateTime, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QApplication, QListWidget, QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatPlainTextEdit
from .dialog import belongs_to
from .surface import window_corner_radius, window_surface_path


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
        QApplication.instance().installEventFilter(self)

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
        self._is_composing = False
        self._sync_placeholder()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and watched is self.window():
            # The window-height cap can change without a change in text width.
            self.sync_height()
        if (watched is self._attachment_drop_surface and event.type() in {
                QEvent.Type.DragEnter, QEvent.Type.DragMove,
                QEvent.Type.DragLeave, QEvent.Type.Drop}):
            if self._handle_attachment_drag(event):
                return True
        # Blank glass surfaces and labels do not normally take keyboard focus.
        # Clicking them must still stop the editor's blinking caret.
        if (event.type() == QEvent.Type.MouseButtonPress and self.hasFocus()
                and belongs_to(self.window(), watched)
                and watched is not self and not self.isAncestorOf(watched)):
            self.clearFocus()
        return super().eventFilter(watched, event)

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
        elif event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not self._navigate_history(event.key()):
            super().keyPressEvent(event)
        else:
            super().keyPressEvent(event)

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

    def set_busy(self, busy: bool) -> None:
        """模型是否处于工作状态。切到 True 启动动效，切回 False 平滑淡回静态线。"""
        busy = bool(busy)
        if busy == self._busy:
            return
        self._busy = busy
        self._busy_target_spread = 1.0 if busy else 0.0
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
        # Only the bottom divider moves. Repainting the whole header at 60 Hz
        # also redraws its wallpaper and child controls during a long task.
        self.update(0, max(0, self.height() - 3), self.width(), 3)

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

    def _paint_busy_line(self, painter):
        """A fine divider with a short, monochrome running indicator."""
        painter.save()
        y = self.height() - 1
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        draw_hairline(painter, 0, y, self.width())
        if self._busy_spread > .004:
            tone = theme.token_color("ink")
            tone.setAlpha(round(180 * self._busy_spread))
            painter.setPen(QPen(tone, 2))
            length = min(140, self.width() * .16)
            x = (self._busy_phase % 1) * (self.width() + length) - length
            painter.drawLine(QPointF(x, y), QPointF(x + length, y))
        painter.restore()

    def paintEvent(self, event):
        window = self.window()
        with QPainter(self) as painter:
            from .surface import paint_effects_header
            if paint_effects_header(self, painter):
                self._paint_busy_line(painter)
                return
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            # 顶栏贴着窗口上缘，必须沿窗口外形填充：矩形填充会把窗口的
            # 左上/右上圆角盖成直角。
            surface = window_surface_path(self)
            has_wallpaper = not window._background_pixmap.isNull()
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
            self._paint_busy_line(painter)

