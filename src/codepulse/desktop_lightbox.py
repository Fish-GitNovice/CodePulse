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

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from . import desktop_theme as theme
from .desktop_attachments import image_pixmap

# 卡片圆角。比对话框的 12 略大一点：没有边框以后，圆角是卡片唯一的轮廓线索。
CARD_RADIUS = 13
# 卡片到窗口边缘的最小留白；窗口很大时按短边比例再放宽，免得图贴边显得局促。
MIN_MARGIN = 36
MARGIN_RATIO = 0.055
# 阴影：用多层同心圆角矩形叠出来，比 QGraphicsDropShadowEffect 少一层离屏缓冲，
# 也不会在透明子控件上踩到 effect 的裁剪问题。
SHADOW_SPREAD = 22
SHADOW_STEPS = 13
SHADOW_DY = 8
SHADOW_ALPHA = {theme.LIGHT: 3, theme.DARK: 5}
# 遮罩：浅色档几乎不压——看图时背景还该是背景（图二那种"图片浮在页面上"的观感），
# 分层交给卡片阴影；深色档必须压重，否则浅色截图和壁纸糊在一起。
VEIL_ALPHA = {theme.LIGHT: 10, theme.DARK: 120}
# 图片边缘的细描边：浅色截图压在浅色底上时，全靠这一像素分开。
CARD_BORDER = {theme.LIGHT: QColor(0, 0, 0, 26), theme.DARK: QColor(255, 255, 255, 28)}


class ImageLightbox(QWidget):
    """整窗图片浮层。构造后由 :func:`preview_image` 摆好几何并显示。"""

    def __init__(self, host: QWidget, pixmap: QPixmap):
        super().__init__(host)
        self.setObjectName("imageLightbox")
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._host = host
        self._source = pixmap
        self._scaled: QPixmap | None = None
        self._scaled_key: tuple | None = None
        # 关闭以后把焦点还回去：灯箱是从输入区的缩略图点开的，退出时用户通常
        # 还想接着打字，不该被浮层顺手夺走焦点。
        self._previous_focus = QApplication.focusWidget()
        host.installEventFilter(self)

    # ---------------------------------------------------------------- 几何

    def _margin(self) -> int:
        short = min(self.width(), self.height())
        margin = max(MIN_MARGIN, round(short * MARGIN_RATIO))
        # 窗口很小的时候别让留白把图片挤成一条线。
        return max(8, min(margin, short // 4))

    def card_rect(self) -> QRectF:
        """图片卡片的矩形（已对齐到整数像素，避免圆角描边发虚）。"""
        pixmap = self._source
        if pixmap is None or pixmap.isNull():
            return QRectF()
        ratio = max(1.0, pixmap.devicePixelRatio())
        source_w = pixmap.width() / ratio
        source_h = pixmap.height() / ratio
        if source_w < 1 or source_h < 1:
            return QRectF()
        margin = self._margin()
        available_w = self.width() - 2 * margin
        available_h = self.height() - 2 * margin
        if available_w < 1 or available_h < 1:
            return QRectF()
        scale = min(1.0, available_w / source_w, available_h / source_h)
        width = max(1, round(source_w * scale))
        height = max(1, round(source_h * scale))
        return QRectF(round((self.width() - width) / 2), round((self.height() - height) / 2),
                      width, height)

    def _scaled_pixmap(self, card: QRectF) -> QPixmap:
        ratio = max(1.0, self.devicePixelRatioF())
        key = (round(card.width()), round(card.height()), round(ratio * 100))
        if self._scaled is not None and self._scaled_key == key:
            return self._scaled
        target = (max(1, round(card.width() * ratio)), max(1, round(card.height() * ratio)))
        scaled = self._source.scaled(target[0], target[1], Qt.AspectRatioMode.IgnoreAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
        scaled.setDevicePixelRatio(ratio)
        self._scaled, self._scaled_key = scaled, key
        return scaled

    # ---------------------------------------------------------------- 绘制

    def paintEvent(self, event):
        card = self.card_rect()
        key = theme.DARK if theme.is_dark() else theme.LIGHT
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.fillRect(self.rect(), QColor(0, 0, 0, VEIL_ALPHA[key]))
            if card.isEmpty():
                return
            self._paint_shadow(painter, card, key)
            scaled = self._scaled_pixmap(card)
            path = QPainterPath()
            path.addRoundedRect(card, CARD_RADIUS, CARD_RADIUS)
            painter.save()
            painter.setClipPath(path)
            painter.fillRect(card, theme.token_color("sheet", "#ffffff"))
            painter.drawPixmap(card, scaled, QRectF(scaled.rect()))
            painter.restore()
            # 描边内缩半像素：1px 的线正好压在一个像素上，不然会跨两列发虚。
            edge = QPainterPath()
            edge.addRoundedRect(card.adjusted(.5, .5, -.5, -.5), CARD_RADIUS, CARD_RADIUS)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(CARD_BORDER[key], 1))
            painter.drawPath(edge)

    def _paint_shadow(self, painter: QPainter, card: QRectF, key: str) -> None:
        color = QColor(0, 0, 0)
        color.setAlpha(SHADOW_ALPHA[key])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        for step in range(SHADOW_STEPS, 0, -1):
            spread = SHADOW_SPREAD * step / SHADOW_STEPS
            painter.drawRoundedRect(card.adjusted(-spread, -spread + SHADOW_DY, spread, spread + SHADOW_DY),
                                    CARD_RADIUS + spread, CARD_RADIUS + spread)

    # ---------------------------------------------------------------- 交互

    def mousePressEvent(self, event):
        # 图片以外（含四周遮罩）按下即退。卡片内不拦：以后要加缩放/拖动也留得住。
        if not self.card_rect().contains(event.position()):
            self.dismiss()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.dismiss()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        # 不接这一下的话，事件会被 ignore 后向上冒到对话区：浮层挡着看不见，
        # 关掉以后才发现背景被滚走了。
        event.accept()

    def mouseDoubleClickEvent(self, event):
        event.accept()

    def contextMenuEvent(self, event):
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._scaled, self._scaled_key = None, None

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
    lightbox = ImageLightbox(host, pixmap)
    host._image_lightbox = lightbox
    lightbox.setGeometry(host.rect())
    lightbox.show()
    lightbox.raise_()
    lightbox.setFocus(Qt.FocusReason.PopupFocusReason)
    return lightbox
