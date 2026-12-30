"""Liquid button rendering, interaction and animation."""
from __future__ import annotations

import time

from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QCursor, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QPushButton

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_spinner import paint_spinner, PERIOD as SPIN_PERIOD
from codepulse.desktop.theme.desktop_ui import KeyboardFocusMixin, paint_device_ratio
from .surface import paint_lens

from .control_paint import (
    _blend_color, _concentric_circle_ring, _paint_circle_ambient, _paint_circle_rim,
    _paint_send_arrow, _SQUIRCLE_UNIT_STOP_CORE, _superellipse_path,
)


class LiquidButton(KeyboardFocusMixin, QPushButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._clicked_hover = False
        self._hover_reset_timer = None
        # 「＋」↔「×」的当前角度（度）。0 = 加号，45 = 叉号，中间是过渡帧。
        self._glyph_angle = 0.0
        self._glyph_anim = None
        # 发送/停止主钮的平滑悬停、按压与唤醒微抬进度（0~1），以及解析态旋转光弧计时器。
        self._send_hover_t = 0.0
        self._send_press_t = 0.0
        self._send_wake_t = 1.0
        self._send_hover_anim = None
        self._send_press_anim = None
        self._send_wake_anim = None
        self._spin_timer = None
        self._spin_started = None
        self.pressed.connect(self._hold_clicked_hover)
        self.pressed.connect(self._on_action_pressed)
        self.released.connect(self._on_action_released)

    # ── 「＋」↔「×」旋转动画 ─────────────────────────────────────
    #
    # 「＋」绕中心转 45° 端点正好落在旧版「×」的位置（5.5/√2 ≈ 3.9），
    # 所以动画只转角度：不换笔画、不换大小，endOfTransition 不会跳变。
    # 触发点是 `menuOpen` 属性变化（`_sync_add_button_open` 唯一写入口），
    # Qt 的 setProperty 会同步派发 PropertyChange，在这里起动画就行。
    ADD_GLYPH_ANIM_MS = 240
    SEND_HOVER_ANIM_MS = 145
    SEND_PRESS_ANIM_MS = 85
    SEND_WAKE_ANIM_MS = 180
    SEND_SPIN_INTERVAL_MS = 33

    def _is_action_circle(self) -> bool:
        return self.objectName() in {"send", "stop"}

    def _animate_action_scalar(
        self,
        value_attr: str,
        anim_attr: str,
        target: float,
        duration_ms: int,
        *,
        easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic,
    ) -> None:
        anim = getattr(self, anim_attr)
        setattr(self, anim_attr, None)
        if anim is not None:
            anim.stop()
        start = float(getattr(self, value_attr))
        if not self.isVisible() or abs(target - start) < 0.005:
            setattr(self, value_attr, target)
            self.update()
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setDuration(duration_ms)
        anim.setEasingCurve(easing)

        def _step(value):
            setattr(self, value_attr, float(value))
            self.update()

        def _finish():
            if getattr(self, anim_attr) is anim:
                setattr(self, anim_attr, None)
                setattr(self, value_attr, target)
                self.update()

        anim.valueChanged.connect(_step)
        anim.finished.connect(_finish)
        setattr(self, anim_attr, anim)
        # The composer outlives every session. Release the animation and its
        # callbacks on completion and when a new draft interrupts this one.
        anim.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)

    def _reset_action_feedback(self) -> None:
        for anim_attr in ("_send_hover_anim", "_send_press_anim", "_send_wake_anim"):
            anim = getattr(self, anim_attr)
            setattr(self, anim_attr, None)
            if anim is not None:
                anim.stop()
        self._send_hover_t = 0.0
        self._send_press_t = 0.0
        self._send_wake_t = 1.0

    def _sync_action_cursor(self) -> None:
        if not self._is_action_circle():
            return
        want = Qt.CursorShape.PointingHandCursor if self.isEnabled() else Qt.CursorShape.ArrowCursor
        if self.cursor().shape() != want:
            self.setCursor(want)

    def _needs_action_spinner(self) -> bool:
        if not self.isVisible():
            return False
        return (
            self.objectName() == "send"
            and not self.isEnabled()
            and str(self.property("sendState") or "") == "preparing"
        )

    def _stop_action_spinner(self) -> None:
        if self._spin_timer is not None and self._spin_timer.isActive():
            self._spin_timer.stop()
        self._spin_started = None

    def _sync_action_spinner(self) -> None:
        if self._needs_action_spinner():
            if self._spin_started is None:
                self._spin_started = time.monotonic()
            if self._spin_timer is None:
                self._spin_timer = QTimer(self)
                self._spin_timer.setInterval(self.SEND_SPIN_INTERVAL_MS)
                self._spin_timer.timeout.connect(self._on_action_spin_tick)
            if not self._spin_timer.isActive():
                self._spin_timer.start()
        else:
            self._stop_action_spinner()

    def _on_action_spin_tick(self) -> None:
        if not self._needs_action_spinner():
            self._stop_action_spinner()
            return
        self.update()

    def _on_action_pressed(self) -> None:
        if self._is_action_circle() and self.isEnabled():
            self._animate_action_scalar("_send_press_t", "_send_press_anim", 1.0, self.SEND_PRESS_ANIM_MS)

    def _on_action_released(self) -> None:
        if self._is_action_circle():
            self._animate_action_scalar("_send_press_t", "_send_press_anim", 0.0, self.SEND_PRESS_ANIM_MS)

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.DynamicPropertyChange:
            prop = event.propertyName()
            if prop == "menuOpen":
                self._animate_add_glyph(45.0 if bool(self.property("menuOpen")) else 0.0)
            elif prop == "sendState" and self._is_action_circle():
                self._sync_action_spinner()
                self.update()
        elif kind == QEvent.Type.HoverEnter and self._is_action_circle() and self.isEnabled():
            self._animate_action_scalar("_send_hover_t", "_send_hover_anim", 1.0, self.SEND_HOVER_ANIM_MS)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._is_action_circle():
            self._animate_action_scalar("_send_hover_t", "_send_hover_anim", 0.0, self.SEND_HOVER_ANIM_MS)
            if not self.isDown() and (self._send_press_t > 0.0 or self._send_press_anim is not None):
                self._animate_action_scalar("_send_press_t", "_send_press_anim", 0.0, self.SEND_PRESS_ANIM_MS)
        return super().event(event)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.EnabledChange and self._is_action_circle():
            self._sync_action_cursor()
            if not self.isEnabled():
                self._reset_action_feedback()
            elif self.objectName() == "send" and self.isVisible():
                # 输入从空变为可发时触发箭矢微抬弹性动效（底色立即切换保证零延迟反馈）
                self._send_wake_t = 0.0
                self._animate_action_scalar(
                    "_send_wake_t", "_send_wake_anim", 1.0, self.SEND_WAKE_ANIM_MS,
                    easing=QEasingCurve.Type.OutBack,
                )
            self._sync_action_spinner()
            self.update()
        super().changeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._is_action_circle():
            self._sync_action_cursor()
            self._sync_action_spinner()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self._is_action_circle():
            self.update()

    def _animate_add_glyph(self, target):
        """把加号缓动到 `target` 角度；快速连点时从当前角度折返，不从头走。"""
        if self.objectName() != "addAttachment":
            self._glyph_angle = target
            return
        anim, self._glyph_anim = self._glyph_anim, None
        if anim is not None:
            # 先摘引用，折返时从当前角度继续。
            anim.stop()
        start = self._glyph_angle
        if abs(target - start) < .01:
            self._glyph_angle = target
            self.update()
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setDuration(self.ADD_GLYPH_ANIM_MS)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(
            lambda value: self._set_glyph_angle(float(value)))

        def _finish():
            if self._glyph_anim is anim:
                self._glyph_anim = None
                self._set_glyph_angle(target)

        anim.finished.connect(_finish)
        self._glyph_anim = anim
        anim.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)

    def _set_glyph_angle(self, angle):
        self._glyph_angle = angle
        self.update()

    def _hold_clicked_hover(self):
        if self.objectName() != "addAttachment" or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            return
        self._clicked_hover = True
        if self._hover_reset_timer is None:
            self._hover_reset_timer = QTimer(self)
            self._hover_reset_timer.setInterval(50)
            self._hover_reset_timer.timeout.connect(self._check_clicked_hover)
        self._hover_reset_timer.start()
        self.update()

    def _check_clicked_hover(self):
        # Popup grabs can emit Leave while the pointer is still over its button.
        # Track the actual pointer only while this click state is active.
        if not self.isVisible() or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._reset_clicked_hover()

    def _reset_clicked_hover(self):
        self._clicked_hover = False
        if self._hover_reset_timer is not None:
            self._hover_reset_timer.stop()
        self.update()

    def leaveEvent(self, event):
        if self._clicked_hover:
            self._check_clicked_hover()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._reset_clicked_hover()
        self._reset_action_feedback()
        self._stop_action_spinner()
        super().hideEvent(event)

    def paintEvent(self, event):
        """`lightIsland` 属性的按钮画在 composer 白卡上，墨色按浅色档取。"""
        if self.property("lightIsland"):
            with theme.light_surface():
                self._paint_button(event)
            return
        self._paint_button(event)

    def _paint_button(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            name = self.objectName()
            if name in {"windowButton", "closeButton"}:
                # Clip full-height segments to the shared outer capsule. There
                # are no inset mini-capsules or spaces between the hit areas.
                panel = self.parentWidget()
                outline = QPainterPath()
                area = theme.inside_stroke_rect(
                    painter, QRectF(panel.rect()).translated(-self.x(), -self.y()), 2.0)
                outline.addRoundedRect(area, panel.radius, panel.radius)
                painter.setClipPath(outline)
                active = self.underMouse() or self.hasFocus()
                if active:
                    painter.fillRect(self.rect(), theme.color(198, 80, 90, 145) if name == "closeButton" else theme.color(255, 255, 255, 48))
                if self.x() > 0:
                    painter.setPen(QPen(theme.color(125, 144, 162, 38), .65))
                    painter.drawLine(QPointF(.5, 5), QPointF(.5, self.height()-5))
                painter.setPen(QPen(theme.color("white" if name == "closeButton" and active else typography.INK), 1.05))
                x, y = self.width()/2, self.height()/2
                if name == "closeButton":
                    painter.drawLine(QPointF(x-4, y-4), QPointF(x+4, y+4))
                    painter.drawLine(QPointF(x+4, y-4), QPointF(x-4, y+4))
                elif self.property("windowAction") == "minimize":
                    painter.drawLine(QPointF(x-5, y+2), QPointF(x+5, y+2))
                else:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    if self.window().isMaximized():
                        painter.drawRect(QRectF(x-3, y-5, 8, 8))
                        painter.setBrush(theme.color(239, 244, 249, 95))
                        painter.drawRect(QRectF(x-5, y-3, 8, 8))
                    else:
                        painter.drawRect(QRectF(x-4.5, y-4.5, 9, 9))
                return
            if name in {"settingsPrimary", "settingsGhost"} or self.property("settingsControl"):
                colors = theme.settings_palette()
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if name == "settingsPrimary":
                    fill = colors["accent_end"] if hover else colors["accent"]
                    if self.isDown():
                        fill = colors["accent_end"]
                    if not self.isEnabled():
                        fill = colors["disabled"]
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fill))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["primary_ink"]))
                else:
                    # 与 formOutline 同一条线脚：走 `paint_surface` 让面和线共用
                    # 设备像素网格，线整格压在边界里侧——直白的
                    # `outline_pen` + `drawRoundedRect` 会往形状外溢半像素，
                    # 圆角处就虚了。
                    theme.paint_surface(
                        painter, self.rect(), 8,
                        fill=QColor(colors["selected"] if self.isDown()
                                    else colors["hover"] if hover else colors["field"]),
                        border=QColor(colors["preview_border"] if hover else colors["line_strong"]))
                    painter.setPen(QColor(colors["sub"] if self.isEnabled() else colors["disabled"]))
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                return
            form_role = self.property("formActionRole") or name
            if form_role in {"formPrimary", "formGhost", "formDanger", "formDangerSolid",
                             "formOutline"}:
                # 紧凑表单窗的底部动作条（见 glass/form.py）：主按钮走墨色实心，
                # 取消是裸文字，危险动作是淡红底 + 红字，三档各司其职。
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if not self.isEnabled():
                    # 禁用态不能继续沿用启用态（墨色实心 / 淡红底红字），否则按钮
                    # 看着还能点：权限确认框里「信任上述配置」在未变更时正是这个状态。
                    if form_role == "formPrimary":
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("line_strong"))
                        painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("faint"))
                    typography.draw_text_centred(painter, self.rect(), self.text(),
                                                 Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                    return
                if form_role == "formPrimary":
                    fill = theme.token_color("ink")
                    if self.isDown():
                        fill = fill.darker(114 if theme.is_dark() else 120)
                    elif hover:
                        fill = fill.darker(105 if theme.is_dark() else 112)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("sheet"))
                elif form_role == "formDangerSolid":
                    # 确认删除 / 清空这类不可逆动作：实心红 + 白字。
                    # 底色压到白字读得清的深度（浅色 #e5484d、深色 #bf3f4a）。
                    # 走 `paint_surface` 而不是自己 drawRoundedRect：面和线共用
                    # 同一张设备像素网格，线的圆角按 width/2 内缩，四角才不会
                    # 各露半个像素、整圈描边也不会糊成一团。
                    fill = QColor("#bf3f4a") if theme.is_dark() else QColor("#e5484d")
                    if self.isDown():
                        fill = fill.darker(112)
                    elif hover:
                        fill = fill.darker(106)
                    theme.paint_surface(painter, self.rect(), 10, fill=fill,
                                        border=fill.darker(114))
                    painter.setPen(QColor("#ffffff"))
                elif form_role == "formDanger":
                    painter.setPen(Qt.PenStyle.NoPen)
                    fill = theme.token_color("danger_soft")
                    if self.isDown() or hover:
                        fill = fill.lighter(103) if theme.is_dark() else fill.darker(103)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("danger"))
                elif form_role == "formOutline":
                    # 取消：白底 + 一圈细边。边色取 `border_strong` 而不是
                    # `line_strong`——后者压在纯白卡面上几乎看不见，按钮会读成
                    # "一行浮着的字"。字色用 ink_soft，和实心红并排时重量相当。
                    theme.paint_surface(
                        painter, self.rect(), 10,
                        fill=theme.token_color("hover" if (hover or self.isDown()) else "sheet"),
                        border=theme.token_color("border_strong"))
                    painter.setPen(theme.token_color("ink_soft"))
                else:
                    if hover or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("ink" if hover else "muted"))
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                return
            if name == "cancelEdit":
                hover = self.underMouse() and self.isEnabled()
                pressed = self.isDown() and self.isEnabled()
                dark = theme.is_dark()
                if pressed:
                    fill = theme.token_color("selected")
                    border = theme.token_color("border_strong")
                elif hover:
                    fill = theme.token_color("hover")
                    border = theme.token_color("border_strong")
                else:
                    fill = theme.token_color("sidebar_action_hover") if dark else theme.token_color("sheet")
                    border = theme.token_color("border_strong") if dark else theme.token_color("border")
                theme.paint_surface(painter, self.rect(), ui_px(8), fill=fill, border=border)
                painter.setFont(self.font())
                painter.setPen(theme.token_color("ink"))
                typography.draw_text_centred(
                    painter, QRectF(self.rect()), self.text(),
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                )
                return
            if name in {"send", "stop"}:
                self._paint_action_circle(painter, name)
                return
            elif name == "addAttachment":
                # 参考图里「＋」是裸图标：静止时没有灰色圆底，只保留点击/悬停反馈。
                # 2026-11-20 对齐原型：菜单开着时常亮一层底色、加号转「×」——
                # 这一下它是"收起"的入口，得和静止态区分开（原型 rotate-45 的同款）。
                menu_open = bool(self.property("menuOpen"))
                active = self._clicked_hover or self.underMouse() or menu_open
                if active:
                    # 悬停底与其它输入栏胶囊共用同一套 2.0 描边内缩与圆角绘制，保证高度严格一致。
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.token_color("selected" if (self._clicked_hover or menu_open)
                                                       else "composer_hover", theme.token("hover")))
                    area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                    radius = min(area.width(), area.height()) / 2.0
                    painter.drawRoundedRect(area, radius, radius)
                pen = QPen(theme.token_color("ink" if self.isEnabled() else "faint"), 1.4)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                # ＋ 和 × 是同一对笔画：绕中心转 `_glyph_angle`（0°→45° 缓动）。
                # 转到位时端点落 4.8/√2 ≈ 3.4，与「×」完全重合，动画两端都没有跳变。
                painter.save()
                ratio = painter.device().devicePixelRatioF() or 1.0
                if abs(self._glyph_angle) < 0.01:
                    cx = (round(self.width() / 2 * ratio - 0.5) + 0.5) / ratio
                    cy = (round(self.height() / 2 * ratio - 0.5) + 0.5) / ratio
                else:
                    cx, cy = self.width() / 2, self.height() / 2
                painter.translate(cx, cy)
                painter.rotate(self._glyph_angle)
                painter.drawLine(QPointF(-4.8, 0), QPointF(4.8, 0))
                painter.drawLine(QPointF(0, -4.8), QPointF(0, 4.8))
                painter.restore()
                return
            elif name == "sidebarNewChat" or name == "sidebarUtility" \
                    or (name == "projectButton" and self.property("sidebarProject")):
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                center = area.center()
                ratio = painter.device().devicePixelRatioF() or 1.0
                if name == "sidebarNewChat":
                    fill = theme.token_color("accent_strong" if self.underMouse() or self.isDown() else "accent")
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 7, 7)
                    ink = theme.token_color("accent_ink")
                    pen = QPen(ink, 1.7)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    x = (round(15.0 * ratio - 0.5) + 0.5) / ratio
                    y = (round(center.y() * ratio - 0.5) + 0.5) / ratio
                    painter.drawLine(QPointF(x-4.5, y), QPointF(x+4.5, y))
                    painter.drawLine(QPointF(x, y-4.5), QPointF(x, y+4.5))
                    painter.setFont(self.font())
                    painter.setPen(ink)
                    text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                           self.width()-40)
                    typography.draw_text_centred(painter, QRectF(29, 0, self.width()-37, self.height()), text)
                elif name == "sidebarUtility":
                    if self.underMouse() or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 6, 6)
                    pen = QPen(theme.token_color("muted" if not self.underMouse() else "ink"), 1.35)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    cx = (round(center.x() * ratio - 0.5) + 0.5) / ratio
                    cy = (round(center.y() * ratio - 0.5) + 0.5) / ratio
                    painter.drawLine(QPointF(cx - 4.5, cy), QPointF(cx + 4.5, cy))
                    painter.drawLine(QPointF(cx, cy - 4.5), QPointF(cx, cy + 4.5))
                else:
                    if self.underMouse() or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QPen(theme.token_color("ink"), 1.6))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    y = self.height()/2
                    painter.drawRoundedRect(QRectF(9, y-5, 16, 12), 2, 2)
                    painter.drawLine(QPointF(10, y-7), QPointF(16, y-7))
                    painter.drawLine(QPointF(16, y-7), QPointF(18, y-5))
                    painter.setFont(self.font())
                    text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                           self.width()-35)
                    typography.draw_text_centred(painter, QRectF(35, 0, self.width()-39, self.height()), text)
                return
            elif name == "newChat":
                # 面与线分开：线走内侧一格，不再和填充共用同一条边界路径。
                theme.paint_surface(
                    painter, self.rect(), 10,
                    fill=theme.color(246, 251, 255, 188 if self.underMouse() else 115),
                    border=theme.color(126, 169, 214, 145 if self.underMouse() else 70))
            elif name not in {"projectButton", "attachmentRemove"}:
                radius = self.height()/2 if self.property("composerRounded") else 12
                paint_lens(painter, self.rect(), radius, strength=1.12 if self.underMouse() else .8)
            painter.setFont(self.font())
            painter.setPen(theme.token_color("faint") if not self.isEnabled()
                           else theme.token_color("ink"))
            if name == "projectButton":
                inset = 39 if self.property("sidebarProject") else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-inset-12)
                typography.draw_text_centred(painter, QRectF(inset, 0, self.width()-inset-12, self.height()),
                                             text)
            else:
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)

    def _action_spin_phase(self, period: float) -> float:
        if self._spin_started is None:
            return 0.14
        return (0.14 + (time.monotonic() - self._spin_started) / period) % 1.0

    def _paint_action_circle(self, painter: QPainter, name: str) -> None:
        """绘制输入栏纯圆形精工发送 / 停止主钮。

        覆盖空输入微凹态、附件解析态、就绪丝缎态、运行中补充发送态、停止态与键盘焦点态：
        采用工作室丝缎径向光影 + 物理像素 OddEvenFill 精密内倒角切边 + 一体雕塑纤锐箭矢，
        彻底去除旧版顶部发白塑料圆弧与 125%/150% 缩放下的边缘发虚。
        """
        dark = theme.is_dark()
        enabled = self.isEnabled()
        hovered = enabled and self.underMouse()
        pressed = enabled and self.isDown()
        focused = enabled and self.paints_keyboard_focus()
        unit = typography.ui_scale()
        dpr = paint_device_ratio(painter)

        raw_hover = self._send_hover_t if self._send_hover_anim is not None else (1.0 if hovered else 0.0)
        press_t = self._send_press_t if self._send_press_anim is not None else (1.0 if pressed else 0.0)
        wake_t = self._send_wake_t if self._send_wake_anim is not None else 1.0
        if not enabled:
            raw_hover = 0.0
            press_t = 0.0
            wake_t = 1.0
        hover_t = raw_hover * (1.0 - 0.55 * press_t)

        box = min(self.width(), self.height())
        base_inset = 1.5 * unit
        base_side = max(4.0, box - base_inset * 2.0)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        outer_ring_rect = QRectF(cx - base_side / 2.0, cy - base_side / 2.0, base_side, base_side)

        focus_shrink = 2.35 * unit if focused else 0.0
        inset = base_inset + focus_shrink + 0.6 * press_t * unit
        side = max(4.0, box - inset * 2.0)
        disc = QRectF(cx - side / 2.0, cy - side / 2.0, side, side)
        glyph_scale = (side / base_side) ** 0.85
        send_state = str(self.property("sendState") or "")

        if name == "stop":
            # 平时为与输入卡同源的精工纯圆基座 + 珊瑚红迷你超椭圆内核与静谧红边；
            # 悬停平滑绽放为宝石绯红圆盘 + 纯白内核，按下沉降收敛。
            active_t = max(hover_t, press_t)
            if dark:
                n_top, n_bot = QColor("#1e212b"), QColor("#14161f")
                h_top, h_bot = QColor("#f34766"), QColor("#c81d3e")
                p_top, p_bot = QColor("#ba1b39"), QColor("#8f1128")
                rim_nt = QColor(251, 95, 118, 88)
                rim_nm = QColor(251, 95, 118, 48)
                rim_nb = QColor(251, 95, 118, 30)
                rim_ht = QColor(255, 255, 255, 108)
                rim_hm = QColor(255, 255, 255, 24)
                rim_hb = QColor(88, 8, 22, 62)
                sq_n, sq_h, sq_p = QColor("#fb5f76"), QColor("#ffffff"), QColor("#ffffff")
                glow_c = _blend_color(QColor(251, 95, 118, 18), QColor(244, 63, 94, 92), hover_t)
                shadow_dy = 0.0
            else:
                n_top, n_bot = QColor("#ffffff"), QColor("#f2f4f8")
                h_top, h_bot = QColor("#f03c5b"), QColor("#c61a3a")
                p_top, p_bot = QColor("#b41734"), QColor("#8d0f26")
                rim_nt = QColor(225, 29, 72, 54)
                rim_nm = QColor(225, 29, 72, 64)
                rim_nb = QColor(225, 29, 72, 74)
                rim_ht = QColor(255, 255, 255, 108)
                rim_hm = QColor(255, 255, 255, 24)
                rim_hb = QColor(88, 8, 22, 52)
                sq_n, sq_h, sq_p = QColor("#e11d48"), QColor("#ffffff"), QColor("#ffffff")
                glow_c = _blend_color(QColor(15, 20, 35, 26), QColor(225, 29, 72, 68), hover_t)
                shadow_dy = (0.8 - 0.4 * press_t) * unit

            if not focused and press_t < 0.65:
                _paint_circle_ambient(painter, disc, glow_c, dy=shadow_dy, spread=1.55 * unit)

            top = _blend_color(_blend_color(n_top, h_top, hover_t), p_top, press_t)
            bot = _blend_color(_blend_color(n_bot, h_bot, hover_t), p_bot, press_t)
            rad = QRadialGradient(QPointF(cx, disc.top() + side * 0.28), side * 0.78)
            rad.setColorAt(0.0, top)
            rad.setColorAt(0.62, _blend_color(top, bot, 0.45))
            rad.setColorAt(1.0, bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(
                painter, disc, dpr,
                _blend_color(rim_nt, rim_ht, active_t),
                _blend_color(rim_nb, rim_hb, active_t),
                mid_color=_blend_color(rim_nm, rim_hm, active_t),
            )

            sq = 8.4 * unit * glyph_scale * (1.0 + 0.03 * hover_t)
            sq_c = _blend_color(_blend_color(sq_n, sq_h, hover_t), sq_p, press_t)
            painter.fillPath(
                _superellipse_path(QRectF(cx - sq / 2.0, cy - sq / 2.0, sq, sq), _SQUIRCLE_UNIT_STOP_CORE),
                sq_c,
            )
        elif not enabled and send_state == "preparing":
            if dark:
                top, bot = QColor("#1d2130"), QColor("#151824")
                rim_top, rim_mid, rim_bot = (
                    QColor(125, 155, 255, 56), QColor(125, 155, 255, 24), QColor(255, 255, 255, 10)
                )
                track, arc = QColor(148, 174, 255, 34), QColor("#8eaaff")
            else:
                top, bot = QColor("#eef2fb"), QColor("#e4eaf7")
                rim_top, rim_mid, rim_bot = (
                    QColor(56, 98, 224, 24), QColor(56, 98, 224, 30), QColor(36, 72, 184, 38)
                )
                track, arc = QColor(56, 98, 224, 28), QColor("#3668f0")
            rad = QRadialGradient(QPointF(cx, cy + side * 0.06), side * 0.58)
            rad.setColorAt(0.0, top)
            rad.setColorAt(1.0, bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(painter, disc, dpr, rim_top, rim_bot, mid_color=rim_mid)

            spin_d = 13.8 * unit
            spin_rect = QRectF(cx - spin_d / 2.0, cy - spin_d / 2.0, spin_d, spin_d)
            spin_thick = 1.85 * unit
            painter.fillPath(_concentric_circle_ring(spin_rect, spin_thick), track)
            paint_spinner(
                painter,
                spin_rect,
                arc,
                self._action_spin_phase(SPIN_PERIOD),
                thickness=spin_thick,
                head=True,
            )
        elif not enabled:
            if dark:
                # 阳极氧化哑光曜石微凹圆盘：圆心略温润微透、边缘收沉 + 均匀 CNC 细切边，彻底去除廉价顶弧亮斑。
                rad = QRadialGradient(QPointF(cx, cy + side * 0.08), side * 0.58)
                rad.setColorAt(0.0, QColor("#1f222d"))
                rad.setColorAt(0.75, QColor("#1a1d26"))
                rad.setColorAt(1.0, QColor("#151720"))
                rim_top, rim_mid, rim_bot = (
                    QColor(255, 255, 255, 26), QColor(255, 255, 255, 16), QColor(255, 255, 255, 10)
                )
                glyph_color = QColor("#717991")
            else:
                rad = QRadialGradient(QPointF(cx, cy + side * 0.08), side * 0.58)
                rad.setColorAt(0.0, QColor("#f4f5f8"))
                rad.setColorAt(0.78, QColor("#eceef3"))
                rad.setColorAt(1.0, QColor("#e5e8ef"))
                rim_top, rim_mid, rim_bot = (
                    QColor(15, 23, 42, 14), QColor(15, 23, 42, 20), QColor(15, 23, 42, 28)
                )
                glyph_color = QColor("#929aaa")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(painter, disc, dpr, rim_top, rim_bot, mid_color=rim_mid)
            _paint_send_arrow(painter, cx, cy, unit, dpr, glyph_color, stroke_w=1.80, scale=glyph_scale)
        else:
            is_queue = send_state == "queue"
            if is_queue:
                if dark:
                    n_top, n_bot = QColor("#6483ff"), QColor("#3856e6")
                    h_top, h_bot = QColor("#819dff"), QColor("#4f6efa")
                    p_top, p_bot = QColor("#3a54d2"), QColor("#263cb0")
                    rim_top = QColor(255, 255, 255, round(92 + 44 * hover_t))
                    rim_mid = QColor(255, 255, 255, 24)
                    rim_bot = QColor(10, 20, 78, 62)
                    if not focused and press_t < 0.55:
                        _paint_circle_ambient(
                            painter, disc, QColor(92, 124, 255, round(66 + 48 * hover_t)),
                            dy=0.0, spread=1.55 * unit,
                        )
                else:
                    n_top, n_bot = QColor("#4780ff"), QColor("#1d4fd8")
                    h_top, h_bot = QColor("#6294ff"), QColor("#2f65ef")
                    p_top, p_bot = QColor("#1c47be"), QColor("#123292")
                    rim_top = QColor(255, 255, 255, round(92 + 40 * hover_t))
                    rim_mid = QColor(255, 255, 255, 20)
                    rim_bot = QColor(10, 24, 90, 54)
                    if not focused:
                        _paint_circle_ambient(
                            painter, disc,
                            QColor(34, 86, 220, max(0, round(54 + 24 * hover_t - 26 * press_t))),
                            dy=(0.85 - 0.45 * press_t) * unit, spread=1.35 * unit,
                        )
                glyph_color = QColor("#ffffff")
            elif dark:
                # 温润丝缎铂金瓷白圆盘：上中微亮过渡至冷银底缘，边缘锐利如切。
                n_top, n_bot = QColor("#f2f5fc"), QColor("#d8deed")
                h_top, h_bot = QColor("#ffffff"), QColor("#f0f4fd")
                p_top, p_bot = QColor("#c8d0e2"), QColor("#b3bcd1")
                rim_top = QColor(255, 255, 255, round(210 + 45 * hover_t))
                rim_mid = QColor(255, 255, 255, 62)
                rim_bot = QColor(14, 18, 34, 38)
                glyph_color = QColor("#0d0f17")
                if not focused and press_t < 0.55:
                    _paint_circle_ambient(
                        painter, disc, QColor(220, 232, 255, round(38 + 54 * hover_t)),
                        dy=0.0, spread=1.6 * unit,
                    )
            else:
                # 缎面钢琴曜石黑圆盘：天鹅绒般玄黑过渡配细银顶切边。
                n_top, n_bot = QColor("#262b38"), QColor("#11131b")
                h_top, h_bot = QColor("#3b4256"), QColor("#212635")
                p_top, p_bot = QColor("#0f1118"), QColor("#06070b")
                rim_top = QColor(255, 255, 255, round(46 + 24 * hover_t))
                rim_mid = QColor(255, 255, 255, 14)
                rim_bot = QColor(0, 0, 0, 52)
                glyph_color = QColor("#ffffff")
                if not focused:
                    _paint_circle_ambient(
                        painter, disc,
                        QColor(15, 20, 36, max(0, round(48 + 20 * hover_t - 24 * press_t))),
                        dy=(0.85 - 0.45 * press_t) * unit, spread=1.35 * unit,
                    )

            top = _blend_color(_blend_color(n_top, h_top, hover_t), p_top, press_t)
            bot = _blend_color(_blend_color(n_bot, h_bot, hover_t), p_bot, press_t)
            rad = QRadialGradient(QPointF(cx, disc.top() + side * 0.28), side * 0.78)
            rad.setColorAt(0.0, top)
            rad.setColorAt(0.62, _blend_color(top, bot, 0.45))
            rad.setColorAt(1.0, bot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(rad)
            painter.drawEllipse(disc)
            _paint_circle_rim(painter, disc, dpr, rim_top, rim_bot, mid_color=rim_mid)

            wake_lift = (1.0 - wake_t) * 1.4
            wake_scale = 0.90 + 0.10 * wake_t
            y_off = -1.0 * hover_t + 0.4 * press_t + wake_lift
            _paint_send_arrow(
                painter, cx, cy, unit, dpr, glyph_color,
                stroke_w=2.04, scale=glyph_scale * wake_scale * (1.0 + 0.03 * hover_t),
                y_offset=y_off,
            )

        if focused:
            focus_color = QColor("#7b96ff") if dark else QColor("#2a63eb")
            _paint_circle_rim(painter, outer_ring_rect, dpr, focus_color, px_width=1.45 * dpr)
