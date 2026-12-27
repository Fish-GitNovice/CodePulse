"""图片灯箱：缩略图点开以后，图片自己就是一张浮在整窗上的圆角卡片。

为什么不再用 `GlassDialog`：对话框那一圈玻璃边框里塞了三样看图时纯属干扰的东西
——顶部一行文件名、底部一颗「关闭」按钮、以及把图片围起来的表单式留白。看图时
用户要的是"图就是主角"，退出的方式也该是"点一下旁边"，而不是去够右下角。

改成**覆盖主窗口的子控件**以后，遮罩和图片画在同一层：

* 点击落在卡片外 = 落在本控件内、但不在卡片矩形里，直接关掉，不需要全局事件
  过滤器去猜"这一下点到了谁"；
* 卡片几何只由窗口尺寸和图片原始尺寸决定，窗口缩放时跟着重算（`resizeEvent`）；
* 图片**不放大**——截图放大只会糊，小图居中反而更干净；大图按可用区等比缩到装得下。

圆角裁的是图片本身，不再套一层 padding：观感就是"图片自己是卡片"，浅色截图的
白底直接充当卡片底色；PNG 的透明区露出 `sheet` 色，不会透出壁纸。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QHBoxLayout, QLabel, QPushButton, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, paint_popup_shadow, popup_open
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.chat.desktop_attachments import image_pixmap
from codepulse.font_catalog import UI_FONT_STACK
from codepulse.glass.surface import surface_has_curves, window_surface_path

# 原图完整展示，不切圆角（避免小图或贴边内容被圆角裁掉）。
CARD_RADIUS = 0
# 卡片到窗口边缘的最小留白、比例及大图最大展示尺寸，避免高分截图把整个主窗口盖满。
MIN_MARGIN = 48
MARGIN_RATIO = 0.14
MAX_CARD_WIDTH = 960
MAX_CARD_HEIGHT = 640
# 遮罩：亮色与暗色都适度压暗背景，让居中图片卡片更聚焦。
VEIL_ALPHA = {theme.LIGHT: 96, theme.DARK: 144}
# 图片边缘的细描边：与全项目弹窗统一的极细轮廓（浅色近 #efefef）。
CARD_BORDER = {theme.LIGHT: QColor(0, 0, 0, 16), theme.DARK: QColor(255, 255, 255, 22)}
ZOOM_MIN = 0.25
ZOOM_MAX = 4.0
ZOOM_STEP = 0.25


class _ZoomGlyphButton(QPushButton):
    """缩放胶囊内像素对齐的 `−` / `+` 按钮，保证高分屏细线居中锐利。"""

    def __init__(self, kind: str, callback, parent: QWidget):
        super().__init__("", parent)
        self._kind = kind
        sz = ui_px(28)
        self.setFixedSize(sz, sz)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("放大图片" if kind == "plus" else "缩小图片")
        self.setToolTip("放大" if kind == "plus" else "缩小")
        self.clicked.connect(callback)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.isEnabled():
                if self.isDown():
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(theme.token_color("selected"))
                    p.drawEllipse(QRectF(self.rect()).adjusted(2, 2, -2, -2))
                elif self.underMouse():
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(theme.token_color("hover"))
                    p.drawEllipse(QRectF(self.rect()).adjusted(2, 2, -2, -2))
            color = theme.token_color("ink" if self.isEnabled() else "muted")
            pen = QPen(color, 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            arm = ui_px(4) + 0.5
            p.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
            if self._kind == "plus":
                p.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))


class _LightboxZoomPill(QWidget):
    """底部居中的胶囊缩放栏（−  100%  +）。"""

    def __init__(self, on_zoom_out, on_zoom_in, on_reset, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("lightboxZoomPill")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._pad = ui_px(10)
        h = ui_px(36)

        row = QHBoxLayout(self)
        row.setContentsMargins(self._pad + ui_px(6), self._pad, self._pad + ui_px(6), self._pad)
        row.setSpacing(ui_px(4))

        self.zoom_out_btn = _ZoomGlyphButton("minus", on_zoom_out, self)
        self.pct_label = QLabel("100%", self)
        self.pct_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pct_label.setFixedWidth(ui_px(48))
        self.pct_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pct_label.setToolTip("重置为 100%")
        font = QFont(UI_FONT_STACK[0])
        font.setFamilies(list(UI_FONT_STACK))
        font.setPixelSize(max(11, ui_px(12)))
        font.setWeight(QFont.Weight.Medium)
        self.pct_label.setFont(font)
        self.zoom_in_btn = _ZoomGlyphButton("plus", on_zoom_in, self)

        row.addWidget(self.zoom_out_btn)
        row.addWidget(self.pct_label)
        row.addWidget(self.zoom_in_btn)
        self.setFixedSize(ui_px(138) + self._pad * 2, h + self._pad * 2)
        self._on_reset = on_reset
        self.sync_theme()

    def sync_theme(self) -> None:
        self.pct_label.setStyleSheet(
            f"background:transparent; border:none; color:{theme.token('ink')};"
        )
        self.update()

    def set_zoom(self, zoom: float) -> None:
        self.pct_label.setText(f"{round(zoom * 100)}%")
        self.zoom_out_btn.setEnabled(zoom > ZOOM_MIN + 1e-6)
        self.zoom_in_btn.setEnabled(zoom < ZOOM_MAX - 1e-6)
        self.zoom_out_btn.update()
        self.zoom_in_btn.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.pct_label.geometry().contains(event.position().toPoint()):
            self._on_reset()
        event.accept()

    def paintEvent(self, event):
        surface = QRectF(self.rect()).adjusted(self._pad, self._pad, -self._pad, -self._pad)
        radius = surface.height() / 2.0
        key = theme.DARK if theme.is_dark() else theme.LIGHT
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            paint_popup_shadow(p, surface, radius, ring=max(6, self._pad - 1), peak=22.0 if theme.is_dark() else 14.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(theme.token_color("sheet", "#ffffff"))
            p.drawRoundedRect(surface, radius, radius)
            theme.paint_outline(p, surface, radius, CARD_BORDER[key])


class ImageLightbox(QWidget):
    """整窗图片浮层。构造后由 :func:`preview_image` 摆好几何并显示。"""

    def __init__(self, host: QWidget, pixmap: QPixmap, *, name: str = ""):
        super().__init__(host)
        self.setObjectName("imageLightbox")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._host = host
        self._source = pixmap
        self._name = name or "图片.png"
        self._context_menu = None
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._drag_origin: QPointF | None = None
        self._pan_origin = QPointF(0.0, 0.0)
        self._scaled: QPixmap | None = None
        self._scaled_key: tuple | None = None
        # 关闭以后把焦点还回去：灯箱是从输入区的缩略图点开的，退出时用户通常
        # 还想接着打字，不该被浮层顺手夺走焦点。
        self._previous_focus = QApplication.focusWidget()
        self.zoom_pill = _LightboxZoomPill(
            lambda: self.step_zoom(-ZOOM_STEP),
            lambda: self.step_zoom(ZOOM_STEP),
            lambda: self.set_zoom(1.0),
            self,
        )
        self.zoom_pill.set_zoom(self._zoom)
        host.installEventFilter(self)

    # ---------------------------------------------------------------- 缩放与几何

    def set_zoom(self, zoom: float) -> None:
        clamped = round(max(ZOOM_MIN, min(ZOOM_MAX, float(zoom))), 2)
        if abs(clamped - self._zoom) < 1e-4:
            return
        self._zoom = clamped
        if self._zoom <= 1.0:
            self._pan = QPointF(0.0, 0.0)
        else:
            self._pan = self._clamp_pan(self._pan)
        self._scaled, self._scaled_key = None, None
        self.zoom_pill.set_zoom(self._zoom)
        self.update()

    def step_zoom(self, delta: float) -> None:
        self.set_zoom(round((self._zoom + delta) / ZOOM_STEP) * ZOOM_STEP)

    def _base_size(self) -> tuple[int, int]:
        pixmap = self._source
        if pixmap is None or pixmap.isNull():
            return 0, 0
        ratio = max(1.0, pixmap.devicePixelRatio())
        source_w = pixmap.width() / ratio
        source_h = pixmap.height() / ratio
        if source_w < 1 or source_h < 1:
            return 0, 0
        margin = self._margin()
        available_w = min(self.width() - 2 * margin, MAX_CARD_WIDTH)
        available_h = min(self.height() - 2 * margin, MAX_CARD_HEIGHT)
        if available_w < 1 or available_h < 1:
            return 0, 0
        scale = min(1.0, available_w / source_w, available_h / source_h)
        return max(1, round(source_w * scale)), max(1, round(source_h * scale))

    def _clamp_pan(self, pan: QPointF) -> QPointF:
        base_w, base_h = self._base_size()
        if base_w <= 0 or base_h <= 0:
            return QPointF(0.0, 0.0)
        w = round(base_w * self._zoom)
        h = round(base_h * self._zoom)
        max_dx = max(0.0, (w - self.width()) / 2.0 + 32.0)
        max_dy = max(0.0, (h - self.height()) / 2.0 + 32.0)
        return QPointF(max(-max_dx, min(max_dx, pan.x())), max(-max_dy, min(max_dy, pan.y())))

    def _place_zoom_pill(self) -> None:
        pw, ph = self.zoom_pill.width(), self.zoom_pill.height()
        x = round((self.width() - pw) / 2.0)
        y = max(0, self.height() - ph - ui_px(14))
        self.zoom_pill.move(x, y)
        self.zoom_pill.raise_()

    def _margin(self) -> int:
        short = min(self.width(), self.height())
        margin = max(MIN_MARGIN, round(short * MARGIN_RATIO))
        # 窗口很小的时候别让留白把图片挤成一条线。
        return max(8, min(margin, short // 4))

    def card_rect(self) -> QRectF:
        """图片卡片的矩形（已对齐到整数像素，避免圆角描边发虚）。"""
        base_w, base_h = self._base_size()
        if base_w <= 0 or base_h <= 0:
            return QRectF()
        width = max(1, round(base_w * self._zoom))
        height = max(1, round(base_h * self._zoom))
        pan = self._clamp_pan(self._pan) if self._zoom > 1.0 else QPointF(0.0, 0.0)
        return QRectF(
            round((self.width() - width) / 2.0 + pan.x()),
            round((self.height() - height) / 2.0 + pan.y()),
            width,
            height,
        )

    def _scaled_pixmap(self, card: QRectF) -> QPixmap:
        ratio = max(1.0, self.devicePixelRatioF())
        key = (round(card.width()), round(card.height()), round(ratio * 100))
        if self._scaled is not None and self._scaled_key == key:
            return self._scaled
        target_w = max(1, round(card.width() * ratio))
        target_h = max(1, round(card.height() * ratio))
        # 小于等于原图物理尺寸时直接展示原图，不做二次拉伸模糊。
        if target_w >= self._source.width() and target_h >= self._source.height():
            self._scaled, self._scaled_key = self._source, key
            return self._source
        scaled = self._source.scaled(target_w, target_h, Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
        scaled.setDevicePixelRatio(ratio)
        self._scaled, self._scaled_key = scaled, key
        return scaled

    # ---------------------------------------------------------------- 绘制

    def _surface_path(self) -> QPainterPath:
        """与宿主窗口圆角廓形一致的绘制路径（最大化/直角窗口退回矩形）。"""
        host = self._host or self.parentWidget()
        if host is not None and callable(getattr(host, "_window_path", None)):
            return window_surface_path(self)
        path = QPainterPath()
        rect = QRectF(self.rect())
        radius = 0
        if (
            host is not None
            and host.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            and not (host.isMaximized() or host.isFullScreen())
        ):
            radius = int(getattr(host, "corner_radius", 0) or 0)
        if radius > 0:
            path.addRoundedRect(rect, radius, radius)
        else:
            path.addRect(rect)
        return path

    def paintEvent(self, event):
        card = self.card_rect()
        key = theme.DARK if theme.is_dark() else theme.LIGHT
        host = self._host or self.parentWidget()
        surface = self._surface_path()
        translucent_host = (
            host is not None and host.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            # 按宿主圆角廓形压暗背景：避免首帧或无 WindowBorder 的圆角宿主在四角露出直角黑边。
            if translucent_host:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
            painter.fillPath(surface, QColor(0, 0, 0, VEIL_ALPHA[key]))
            if card.isEmpty():
                return
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            if surface_has_curves(surface):
                painter.setClipPath(surface)
            self._paint_shadow(painter, card)
            scaled = self._scaled_pixmap(card)
            path = QPainterPath()
            path.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
            painter.save()
            painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
            painter.fillRect(card, theme.token_color("sheet", "#ffffff"))
            painter.drawPixmap(card, scaled, QRectF(scaled.rect()))
            painter.restore()
            # 框线走形状内侧：1 物理像素整格落在卡片里，外侧不留半条线。
            theme.paint_outline(painter, card, CARD_RADIUS, CARD_BORDER[key])

    def _paint_shadow(self, painter: QPainter, card: QRectF) -> None:
        # 与所有弹层同一支投影画笔（环 12 / 坠 3 / 峰 26）：灯箱卡是大图浮层，
        # 边缘读起来必须和菜单、悬浮卡是同一档轻晕（2026-11-21）。
        paint_popup_shadow(painter, card, CARD_RADIUS)

    # ---------------------------------------------------------------- 交互

    def mousePressEvent(self, event):
        # 图片与底部缩放胶囊以外（四周遮罩）按下即退；放大后按住图片可拖拽平移。
        if event.button() == Qt.MouseButton.LeftButton:
            if not self.card_rect().contains(event.position()):
                self.dismiss()
            elif self._zoom > 1.0:
                self._drag_origin = event.position()
                self._pan_origin = QPointF(self._pan)
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None:
            delta = event.position() - self._drag_origin
            self._pan = self._clamp_pan(self._pan_origin + delta)
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag_origin is not None:
            self._drag_origin = None
            self.setCursor(Qt.CursorShape.ArrowCursor)
        event.accept()

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Escape, Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.dismiss()
            return
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.step_zoom(ZOOM_STEP)
            return
        if key == Qt.Key.Key_Minus:
            self.step_zoom(-ZOOM_STEP)
            return
        if key == Qt.Key.Key_0:
            self.set_zoom(1.0)
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        # 接住滚轮防止穿透到底层对话区；滚动同时调整图片缩放倍率。
        delta = event.angleDelta().y()
        if delta > 0:
            self.step_zoom(ZOOM_STEP)
        elif delta < 0:
            self.step_zoom(-ZOOM_STEP)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.card_rect().contains(event.position()):
            self.set_zoom(1.0 if self._zoom != 1.0 else 1.5)
        event.accept()

    def contextMenuEvent(self, event):
        # 只在图片卡片上给右键菜单：点卡片外仍是"关灯箱"的舞台，不弹菜单。
        if not self.card_rect().contains(event.pos()):
            event.accept()
            return
        self._close_context_menu()
        menu = self.build_context_menu()
        self._context_menu = menu
        menu.adjustSize()
        position = event.globalPos()
        screen = QApplication.screenAt(position) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        # 与文本/工作台右键菜单同一口径：减掉 POPUP_MARGIN 透明投影环，让卡面贴着光标。
        menu.move(
            max(bounds.left(), min(position.x() - POPUP_MARGIN, bounds.right() - menu.width())),
            max(bounds.top(), min(position.y() - POPUP_MARGIN, bounds.bottom() - menu.height())),
        )
        menu.show()
        event.accept()

    def build_context_menu(self):
        from codepulse.glass.controls import GlassSessionPopup

        menu = GlassSessionPopup(self, [
            {'title': '复制图片', 'callback': self.copy_image},
            {'title': '图片另存为…', 'callback': self.save_image},
        ], width=None, compact=True)
        menu.setObjectName('imageLightboxMenu')
        return menu

    def _close_context_menu(self):
        menu = getattr(self, '_context_menu', None)
        if popup_open(menu):
            menu.close()
        self._context_menu = None

    def _set_status(self, text: str) -> None:
        setter = getattr(self._host, '_set_status', None)
        if callable(setter):
            setter(text, timeout_ms=2200)

    def copy_image(self) -> None:
        """复制原图（不是当前缩放后的显示帧）。"""
        QApplication.clipboard().setImage(self._source.toImage())
        self._set_status('已复制图片')

    def save_image(self) -> None:
        """按原图尺寸另存；默认文件名用来源名，扩展名缺失时补 .png。"""
        if self._host is None:
            return
        suggested = self._name if Path(self._name).suffix else f'{self._name}.png'
        target, _ = QFileDialog.getSaveFileName(self._host, "图片另存为", suggested)
        if not target:
            return
        if not self._source.save(target):
            self._set_status('保存图片失败')
            return
        self._set_status('图片已保存')

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._scaled, self._scaled_key = None, None
        self._place_zoom_pill()

    def eventFilter(self, watched, event):
        if watched is self._host:
            if event.type() == QEvent.Type.Resize:
                self.setGeometry(self._host.rect())
            elif event.type() in (QEvent.Type.Hide, QEvent.Type.Close):
                self.dismiss()
        return False

    def dismiss(self) -> None:
        """关闭并把自己从宿主上摘干净（重复调用安全）。"""
        self.close()

    def closeEvent(self, event):
        self._close_context_menu()
        host, self._host = self._host, None
        if host is not None:
            host.removeEventFilter(self)
            if getattr(host, "_image_lightbox", None) is self:
                host._image_lightbox = None
        super().closeEvent(event)
        previous, self._previous_focus = self._previous_focus, None
        if previous is not None:
            # 延到下一轮再还焦点：此刻浮层还没真正隐藏，Qt 会在隐藏时把焦点
            # 转给下一个控件，立刻设置会被它覆盖。
            QTimer.singleShot(0, lambda widget=previous: _restore_focus(widget))
        self.deleteLater()


def _restore_focus(widget) -> None:
    try:
        if widget.isVisible():
            widget.setFocus(Qt.FocusReason.OtherFocusReason)
    except RuntimeError:
        # 控件可能在这期间已经被销毁（会话切换、附件芯片重建）。
        pass


def _host_of(parent) -> QWidget | None:
    """取覆盖目标。

    不能用 `parent.window()` 硬调：桌面端有控件自己挂了 `window` 属性（遮蔽了
    QWidget 的同名方法），一调就 TypeError，而 Qt 只会打一行日志继续跑。
    """
    if parent is None:
        return None
    try:
        host = parent.window()
    except TypeError:
        host = getattr(parent, "window", parent)
    return host if isinstance(host, QWidget) else parent


def preview_image(image, parent) -> ImageLightbox | None:
    """在 `parent` 所属窗口上打开图片灯箱；同一窗口同时只留一个。"""
    host = _host_of(parent)
    if host is None:
        return None
    pixmap = image_pixmap(image)
    if pixmap.isNull():
        return None
    existing = getattr(host, "_image_lightbox", None)
    if existing is not None:
        existing.dismiss()
    dismiss = getattr(host, "_dismiss_top_level_overlays", None)
    if callable(dismiss):
        dismiss(exclude="lightbox", close_settings=True)
    lightbox = ImageLightbox(host, pixmap, name=str(getattr(image, "name", "") or ""))
    host._image_lightbox = lightbox
    lightbox.setGeometry(host.rect())
    lightbox._place_zoom_pill()
    lightbox.show()
    lightbox.raise_()
    lightbox.setFocus(Qt.FocusReason.PopupFocusReason)
    return lightbox
