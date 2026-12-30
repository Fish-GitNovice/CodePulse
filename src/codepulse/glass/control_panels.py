"""Glass panels, window caption buttons and the common popup base."""
from __future__ import annotations

from contextlib import nullcontext
import math

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QPushButton, QWidget
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import WhitePopup
from codepulse.desktop.theme.desktop_ui import snap_frame
from .surface import paint_lens, paint_panel_surface

from .control_paint import composer_outline_brush, _widget_device_bounds


class LiquidPanel(QFrame):
    _STATIC_SURFACE_NAMES = frozenset({
        "composer", "fileAttachmentChip", "stage", "transcriptCard",
        "workspacePanel", "sideRail", "mainPanel",
    })

    def __init__(self, *, radius=25, strength=.8):
        super().__init__()
        self.radius, self.strength = radius, strength
        self._hovered = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def _uses_hover_lens(self) -> bool:
        return self.objectName() not in self._STATIC_SURFACE_NAMES

    def enterEvent(self, event):
        if self._uses_hover_lens():
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.update()
        elif self._uses_hover_lens():
            self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered and self._uses_hover_lens():
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            name = self.objectName()
            if name == "fileAttachmentChip":
                if theme.paint_animation_surface(self, painter, self.rect(), self.radius):
                    return
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                theme.paint_surface(painter, self.rect(), self.radius,
                                    fill=theme.token_color("field"),
                                    border=None)
                return
            if paint_panel_surface(self, painter, name):
                return
            if name == "composer":
                self._paint_composer(painter)
                return
            # 附件芯片 / 文件夹芯片是画在白色卡上的玻璃，取色也得按浅色档来。
            lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
            with lens:
                paint_lens(painter, self.rect(), self.radius, strength=self.strength,
                           hover=(self._hovered or self.underMouse()))

    def _paint_composer(self, painter):
        """A uniform paper surface with a concentric 1-device-pixel hairline outline."""
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect())
        if theme.paint_animation_surface(self, painter, frame, self.radius, backdrop=True):
            if self.property("attachmentDropActive"):
                theme.paint_outline(painter, frame, self.radius, 'focus')
            return
        outer, ratio = _widget_device_bounds(painter, frame)
        r = min(float(self.radius), outer.width() / 2.0, outer.height() / 2.0)
        d = 1.0 / ratio
        inner = outer.adjusted(d, d, -d, -d)
        r_inner = max(0.0, r - d)

        fill_path = QPainterPath()
        fill_path.addRoundedRect(outer, r, r)
        drop_active = bool(self.property("attachmentDropActive"))
        fill = theme.token_color("selected" if drop_active else ("sidebar" if theme.is_dark() else "sheet"))
        painter.fillPath(fill_path, fill)

        ring = QPainterPath()
        ring.setFillRule(Qt.FillRule.OddEvenFill)
        ring.addRoundedRect(outer, r, r)
        if inner.width() > 0 and inner.height() > 0:
            ring.addRoundedRect(inner, r_inner, r_inner)
        brush = theme.token_color("focus") if drop_active else composer_outline_brush(outer)
        painter.fillPath(ring, brush)

    def paint_composer_glow(self, painter, bounds):
        """Paint outside the card on its stage, keeping text sharp and layout intact."""
        # 14 层极淡的同心辉光只跟卡片尺寸/圆角/主题有关：横向上中间直边处处相等，
        # 拆成「左圆角 + 拉伸中段 + 右圆角」三段贴图后，面板拖动改宽时不再每像素
        # 重算 24 层高斯模糊（零位图重建）。
        from codepulse.desktop.theme.desktop_ui import cached_overlay_pixmap, paint_device_ratio
        dark = theme.is_dark()
        card = theme.inside_stroke_rect(painter, bounds, 0).translated(0, 5 if dark else 2)
        pad = 18
        dpr = paint_device_ratio(painter)
        cap = pad + math.ceil(self.radius) + pad
        mid = 4
        if card.width() >= 2 * cap - 2 * pad + mid:
            tpl_w = 2 * cap + mid
            tpl_h = card.height() + 2 * pad
            image = cached_overlay_pixmap(
                ('composerGlow3', round(card.height()), self.radius,
                 dark, round(dpr, 3)),
                QSize(math.ceil(tpl_w), math.ceil(tpl_h)), dpr,
                lambda p: _paint_glow_layers(
                    p, QRectF(pad, pad, tpl_w - 2 * pad, card.height()),
                    self.radius, dark))
            left = card.left() - pad
            top = card.top() - pad
            total_w = card.width() + 2 * pad
            total_h = card.height() + 2 * pad
            src_h = image.height()
            cap_px = cap * dpr
            mid_px = mid * dpr
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(
                QRectF(left, top, cap, total_h), image,
                QRectF(0, 0, cap_px, src_h))
            painter.drawImage(
                QRectF(left + cap, top, total_w - 2 * cap, total_h), image,
                QRectF(cap_px, 0, mid_px, src_h))
            painter.drawImage(
                QRectF(left + total_w - cap, top, cap, total_h), image,
                QRectF(cap_px + mid_px, 0, cap_px, src_h))
            painter.restore()
            return
        image = cached_overlay_pixmap(
            ('composerGlow', round(card.width()), round(card.height()), self.radius,
             theme.is_dark(), round(dpr, 3)),
            card.size() + QSize(2 * pad, 2 * pad), dpr,
            lambda p: _paint_glow_layers(p, QRectF(pad, pad, card.width(), card.height()),
                                         self.radius, theme.is_dark()))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(QPointF(card.left() - pad, card.top() - pad), image)
        painter.restore()


def _paint_glow_layers(painter, card, radius, dark):
    """输入卡外围的一圈柔和环境投影（深色档向右下微沉，顶边保持干净无暗晕）。"""
    theme.paint_gaussian_shadow_layers(
        painter, card, float(radius), 15.0 if dark else 7.0,
        88.0 if dark else 15.0, dy=3.7 if dark else 0.8,
        sigma=4.8 if dark else 2.4, steps=24,
    )


class CaptionButton(QPushButton):
    """窗口控制按钮（− □ ×）：样式表只画底色，图标按矢量几何画。

    以前这三枚按钮是用**字符**画的（`drawText("−" / "□" / "×")`），两个问题
    都在 2026-11-03 的用户截图里露出来了：

    1. 深色档 `□` 的两条竖边只有 1 物理像素宽，落在亚像素网格上被 ClearType
       染成一边蓝一边橙（实测 `#2a74b7` / `#b5742c`），笔画还上实下虚；
    2. 最大化时 `setText("❐")` 只换了 Qt 内部文本，`super().paintEvent()`
       会先把 ❐ 排一遍，紧接着 `drawText` 又把 `_glyph` 的 □ 画一遍——两个
       字形叠成一团花框；而且 ❐（右下带阴影）的朝向跟 Windows 标准的还原
       图标正好相反。

    现在统一走 `QPainter` 画几何图形：线条不受字体和子像素渲染影响，还原态
    按 Windows 惯例画成「前框左下完整、后框右上只露顶边和右边」。坐标取整数
    中心 + 半像素落笔，1px 线才落在单个设备像素上，不会糊成两行灰。
    """

    def __init__(self, glyph, *args, **kwargs):
        # 内部字符串留空：图标由 paintEvent 自己画，样式表别再按行盒排一遍。
        super().__init__("", *args, **kwargs)
        self._glyph = glyph

    def text(self):
        # `text()` 不是虚函数，只影响 Python 侧读数；Qt 内部仍看到空串。
        return self._glyph

    def setText(self, text):
        """只更新语义标记，Qt 内部文本恒为空。

        `toggle_maximized` 之类的老调用点仍会 setText；图标改由 paintEvent
        按窗口真实状态自绘后，这里必须把 Qt 的文本抹掉，否则样式表会再排一遍
        字，和矢量图标叠在一起（就是那个「上小框 + 下大框」的花框）。
        """
        if text:
            self._glyph = text
        super().setText("")
        self.update()

    def _window_corner_fill_path(self):
        """关闭钮悬停红块的外形：与窗口轮廓**同一条**圆角。

        关闭钮顶死窗口右上角。QSS 的方角底色会一直铺到窗口最外一格，窗口那
        1px 描边再压上去，圆弧处就变成「红 → 深红 → 描边 → 桌面」的两道边；
        四个角里只有这一块是亮色，于是只有右上角看着多一条线（2026-11-14
        截图）。红块改成走窗口自己的圆角路径，同时 `WindowBorder` 在它底下
        让出描边（见 `WindowBorder._frame_hole`），红块本身就是窗口的那条边。
        """
        window = self.window()
        radius_of = getattr(window, "_window_corner_radius", None)
        radius = radius_of() if callable(radius_of) else 0
        if radius <= 0:                     # 最大化 / 全屏：直角，不需要裁
            return None
        origin = self.mapTo(window, QPoint(0, 0))
        # 只有真正压在窗口右上角的那枚按钮才走这条路径。
        if origin.y() > 1 or origin.x() + self.width() < window.width() - 1:
            return None
        scale = self.devicePixelRatioF() or 1.0
        frame = snap_frame(QRectF(window.rect()), scale)
        border = getattr(self, "_cached_window_border", None)
        if border is None or not isValid(border) or border.window() is not window:
            border = window.findChild(QWidget, "windowBorder")
            self._cached_window_border = border
        # 上方有可见 `WindowBorder` 按 `frame` 精裁时，红块向外多铺 1 个物理像素，
        # 让圆弧抗锯齿像素完全由纯红提供（不混入底下的深灰标题栏），外侧溢出由
        # `clear_window_corners` 精确擦除；无边框层时严格贴 `frame`，不外扩。
        bleed = 1.0 / scale if border is not None and not border.isHidden() else 0.0
        area = frame.adjusted(-bleed, -bleed, bleed, bleed) if bleed else frame
        path = QPainterPath()
        path.addRoundedRect(area, radius + bleed, radius + bleed)
        path.translate(-origin.x(), -origin.y())
        bounds = QPainterPath()
        right = max(float(self.width()), frame.right() - origin.x())
        top = min(0.0, frame.top() - origin.y())
        bounds.addRect(QRectF(0.0, top, right, float(self.height()) - top))
        return path.intersected(bounds)

    def paintEvent(self, event):
        super().paintEvent(event)  # 悬停块来自样式表；关闭钮红块自己画
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.objectName() == "closeButton" and (self.underMouse() or self.isDown()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("danger_solid"))
                corner = self._window_corner_fill_path()
                if corner is None:
                    painter.drawRect(self.rect())
                else:
                    painter.drawPath(corner)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # 平头端点 + 圆角接合，跟系统标题栏按钮的观感对齐。
            painter.setPen(QPen(self._glyph_color(), 1.0, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.FlatCap, Qt.PenJoinStyle.RoundJoin))
            cx, cy = round(self.width() / 2), round(self.height() / 2)
            if self.objectName() == "closeButton":
                painter.drawLine(QPointF(cx - 5, cy - 5), QPointF(cx + 5, cy + 5))
                painter.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx - 5, cy + 5))
            elif self._glyph in {"−", "-"}:
                painter.drawLine(QPointF(cx - 6, cy), QPointF(cx + 6, cy))
            elif self._window_maximized():
                self._paint_restore(painter, cx, cy)
            else:
                painter.drawRoundedRect(QRectF(cx - 5.5, cy - 5.5, 11, 11), 1.5, 1.5)

    def _window_maximized(self):
        window = self.window()
        return bool(window is not None and window.isMaximized())

    @staticmethod
    def _paint_restore(painter, cx, cy):
        """Windows 标准的「还原」：前框在左下完整，后框在右上只露顶边和右边。

        两个都是圆角框（2026-11-03 用户拿系统标题栏做参照：全屏态是「左下
        完整圆角框 + 右上圆角 L 形」，小屏态是单个圆角框）。后框只画 L 形的
        两条边，左边和下边被前框挡住；它在前框右沿之外，不会穿进前框内部。
        这跟 ❐ 字符的「方框 + 右下阴影块」是两回事：❐ 把阴影画在右下，方向
        整个反了，而且它和 □ 会叠在一起变成花框。

        前框 9px + 偏移 3px = 整体 12px，和最大化态那个 11px 单框基本等大——
        切换时图标不会忽大忽小（参照图里两种状态的墨迹盒也是等大的）。
        """
        radius = 1.5
        painter.drawRoundedRect(QRectF(cx - 5.5, cy - 3.5, 9, 9), radius, radius)
        left, top = cx - 2.5, cy - 6.5
        right, bottom = cx + 5.5, cy + 2.5
        path = QPainterPath()
        path.moveTo(left, top + radius)
        path.quadTo(left, top, left + radius, top)
        path.lineTo(right - radius, top)
        path.quadTo(right, top, right, top + radius)
        path.lineTo(right, bottom)
        painter.drawPath(path)

    def _glyph_color(self):
        # 与样式表同款语义色：常态 @muted，悬停 @ink，关闭钮悬停时白字压红底。
        active = self.underMouse() or self.isDown()
        if self.objectName() == "closeButton":
            return QColor("white") if active else theme.token_color("muted")
        return theme.token_color("ink") if active else theme.token_color("muted")


class GlassPopup(WhitePopup):
    """玻璃弹层基类。

    不再自己拦"再点触发器"的那一下：`WhitePopup.mousePressEvent` 统一按
    `trigger` 判断并设 `WA_NoMouseReplay`，对所有弹层生效（这里原先只认
    `QPushButton` 作触发器，选择器那种自绘控件就漏掉了）。
    """
