"""液态玻璃控件：面板、按钮、权限/模型弹窗与下拉选择器。"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from PySide6.QtCore import (
    QPoint, QPointF, Property, QRect, QRectF,
    QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QCursor, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QPushButton, QScrollArea, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import ui_px, set_ui_height
from codepulse.desktop.theme.desktop_popup import (
    MENU_ROW_STYLE, POPUP_MARGIN, POPUP_MAX_WIDTH, POPUP_MUTED, POPUP_ROW_HEIGHT, POPUP_RULE,
    PopupToggle, WhitePopup, popup_font, popup_open,
)
from codepulse.desktop.theme.desktop_tooltip import TIP_SIDE_PROPERTY
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.desktop.theme.desktop_ui import (
    ChevronAnimator, HoverSuppressionMixin, KeyboardFocusMixin, elide, ui_font,
)
from .surface import ASSETS_DIR, label, paint_lens, paint_panel_surface, permission_icon

# 有可发送内容时加深蓝底；空输入等未就绪状态仍使用下方的浅色禁用样式。
# 浅色档维持原来那枚天蓝；深色档跟着新的中性色板走，用 @accent 的靛蓝，
# 免得整窗只剩这一处是"另一种蓝"。
SEND_FILL = QColor("#4f86e8")
SEND_FILL_HOVER = QColor("#3b73d4")
# 空输入时发送钮仍是一枚**看得见的**圆底：箭头用卡片色挖空，读起来是「还没
# 东西可发」。以前禁用态直接取 `field`，和 composer 卡片几乎同色，按钮在
# 空态下等于消失。
SEND_IDLE_DARK = QColor("#4b5e82")
SEND_IDLE_LIGHT = QColor("#cdd2d9")

# composer 卡片那一圈细线。深色档**不能**直接取 `@border`：它是 #2a2a2c，比
# 卡面 `@sheet`(#2c2c2e) 还暗两阶——线确实画了，但和卡面同色，屏幕上等于没线
# （用户 2026-11-03 截图：输入框没有边缘）。这跟深色 `@divider` 当初从
# `@border` 里独立出来是同一个毛病，取值也照它的口径：比卡面亮一档（#3f3f43，
# 灰阶差 19），刚好读成"这儿有一条边"，再亮就变成一道实线框。
# 浅色档沿用原来的 #e2e2e2——中性灰，不用带蓝调的 `@border`（白底上会泛冷色）。
COMPOSER_OUTLINE_DARK = QColor("#3f3f43")
COMPOSER_OUTLINE_LIGHT = QColor("#e2e2e2")


def composer_outline() -> QColor:
    """composer 卡片描边色：跟着当前档位走。"""
    return COMPOSER_OUTLINE_DARK if theme.is_dark() else COMPOSER_OUTLINE_LIGHT


def send_fill(hover: bool = False) -> QColor:
    """发送圆底的填充色：深色档取语义 accent，浅色档沿用天蓝。"""
    if theme.is_dark():
        return theme.token_color("accent_strong" if hover else "accent")
    return SEND_FILL_HOVER if hover else SEND_FILL

# composer 工具条上的裸选择器统一用同一套内边距。文字/图标作为一组在胶囊里
# 居中，避免「均匀」「完全访问」这类短标签贴着左边、看上去歪歪扭扭。
FLAT_SELECTOR_PAD = 10
FLAT_SELECTOR_ICON = 16
FLAT_SELECTOR_ICON_GAP = 6
FLAT_SELECTOR_ARROW = 16
# 字宽取整/字距会让「刚好等于 sizeHint」的文本被省略号截掉，留几像素余量。
FLAT_SELECTOR_SLACK = 4


class LiquidPanel(QFrame):
    def __init__(self, *, radius=25, strength=.8):
        super().__init__()
        self.radius, self.strength = radius, strength

    def paintEvent(self, event):
        with QPainter(self) as painter:
            name = self.objectName()
            if name == "fileAttachmentChip":
                if theme.paint_animation_surface(self, painter, self.rect(), self.radius):
                    return
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("field") if theme.is_dark() else QColor("#f2f2f2"))
                painter.drawRoundedRect(QRectF(self.rect()), self.radius, self.radius)
                return
            if paint_panel_surface(self, painter, name):
                return
            if name == "composer":
                self._paint_composer(painter)
                return
            # 附件芯片 / 文件夹芯片是画在白色卡上的玻璃，取色也得按浅色档来。
            lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
            with lens:
                paint_lens(painter, self.rect(), self.radius, strength=self.strength, hover=self.underMouse())

    def _paint_composer(self, painter):
        """A uniform paper surface with a fine, neutral outline."""
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect())
        if theme.paint_animation_surface(self, painter, frame, self.radius, backdrop=True):
            if self.property("attachmentDropActive"):
                theme.paint_outline(painter, frame, self.radius, 'focus')
            return
        fill = theme.token_color("sheet")
        theme.paint_surface(painter, frame, self.radius, border=None, fill=fill)
        if self.property("attachmentDropActive"):
            theme.paint_surface(painter, frame, self.radius,
                                fill=theme.token_color("selected"), border="focus")
        else:
            theme.paint_outline(painter, frame, self.radius, composer_outline())

    def paint_composer_glow(self, painter, bounds):
        """Paint outside the card on its stage, keeping text sharp and layout intact."""
        # 14 层极淡的同心辉光只跟卡片尺寸/圆角/主题有关：动态壁纸模式下舞台
        # 每帧重绘都要重画一遍，先渲成位图再贴。
        from codepulse.desktop.theme.desktop_ui import cached_overlay_pixmap, paint_device_ratio
        card = theme.inside_stroke_rect(painter, bounds, 0).translated(0, 2)
        pad = 11  # 覆盖最外层 spread = 14 × .75 = 10.5 的外扩。
        dpr = paint_device_ratio(painter)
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
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    shadow = theme.token_color("shadow")
    shadow.setAlpha(3 if dark else 1)
    painter.setBrush(shadow)
    for step in range(14, 0, -1):
        spread = step * .75
        painter.drawRoundedRect(card.adjusted(-spread, -spread, spread, spread),
                                radius + spread, radius + spread)


class LiquidButton(QPushButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._clicked_hover = False
        self._hover_reset_timer = None
        self.pressed.connect(self._hold_clicked_hover)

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
                from codepulse.desktop.settings.desktop_settings_style import palette
                colors = palette()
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
            if name in {"send", "stop"}:
                # 圆钮铺满 34px 的按钮盒：空态那枚浅底也要有存在感，否则工具条
                # 右端只剩一根悬空的箭头。
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                painter.setPen(Qt.PenStyle.NoPen)
                if name == "stop":
                    painter.setBrush(theme.token_color("danger"))
                elif not self.isEnabled():
                    painter.setBrush(SEND_IDLE_DARK if theme.is_dark() else SEND_IDLE_LIGHT)
                else:
                    painter.setBrush(send_fill(self.underMouse() or self.isDown()))
                painter.drawRoundedRect(area, area.height()/2, area.height()/2)
                ink = (theme.token_color("accent_ink") if self.isEnabled()
                       else theme.token_color("sheet"))
                pen = QPen(ink, 1.8)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                if name == "stop":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.token_color("accent_ink"))
                    painter.drawRoundedRect(QRectF(x-4.5, y-4.5, 9, 9), 1, 1)
                else:
                    painter.drawLine(QPointF(x, y+6), QPointF(x, y-6))
                    painter.drawLine(QPointF(x-4.5, y-1.5), QPointF(x, y-6))
                    painter.drawLine(QPointF(x+4.5, y-1.5), QPointF(x, y-6))
                return
            elif name == "addAttachment":
                # 参考图里「＋」是裸图标：静止时没有灰色圆底，只保留点击/悬停反馈。
                active = self._clicked_hover or self.underMouse()
                if active:
                    # 悬停底也吸到设备像素网格上：圆边才不会出现半格灰。
                    area = theme.inside_stroke_rect(painter, self.rect(), 0)
                    radius = min(area.width(), area.height()) / 2
                    theme.paint_surface(painter, area, radius, border=None,
                                        fill=theme.token_color("selected" if self._clicked_hover
                                                               else "hover"))
                pen = QPen(theme.token_color("ink" if self.isEnabled() else "faint"), 1.55)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                painter.drawLine(QPointF(x-5.5, y), QPointF(x+5.5, y))
                painter.drawLine(QPointF(x, y-5.5), QPointF(x, y+5.5))
                return
            elif name == "sidebarNewChat" or name == "sidebarUtility" \
                    or (name == "projectButton" and self.property("sidebarProject")):
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                center = area.center()
                if name == "sidebarNewChat":
                    fill = theme.token_color("accent_strong" if self.underMouse() or self.isDown() else "accent")
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 7, 7)
                    ink = theme.token_color("accent_ink")
                    pen = QPen(ink, 1.7)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    x, y = 15.0, center.y()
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
                    painter.drawLine(center+QPointF(-4.5, 0), center+QPointF(4.5, 0))
                    painter.drawLine(center+QPointF(0, -4.5), center+QPointF(0, 4.5))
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


def button(text, callback, name="", width=None):
    item = LiquidButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        item.setObjectName(name)
    if width:
        item.setFixedWidth(width)
    item.clicked.connect(callback)
    return item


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
        area = QRectF(window.rect()).adjusted(-.5, -.5, .5, .5)
        path = QPainterPath()
        path.addRoundedRect(area, radius, radius)
        path.translate(-origin.x(), -origin.y())
        bounds = QPainterPath()
        bounds.addRect(QRectF(self.rect()))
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


def flat_button(text, callback, name, *, size=None, focus_policy=Qt.FocusPolicy.NoFocus):
    """顶栏和面板工具栏共用的扁平按钮（普通 QPushButton）。

    顶栏是不透明实体条：``LiquidButton`` 那套 paint_lens 玻璃透镜压上去会显脏，
    所以这里交给样式表画（描边胶囊 / 悬停块），主题切换由 ``style_widget`` 负责。
    """
    if name in {"windowButton", "closeButton"}:
        item = CaptionButton(text)
    else:
        item = QPushButton(text)
    item.setObjectName(name)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFocusPolicy(focus_policy)
    if name not in {"windowButton", "closeButton"}:
        # Toolbars share the ordinary button states. A checked action keeps
        # its behavior without leaving a selected tile behind the icon.
        theme.style_widget(item,
            'QPushButton { background:transparent; border:0; border-radius:6px; padding:0; color:@muted; }'
            'QPushButton:hover, QPushButton:focus { background:@hover; color:@ink; }'
            'QPushButton:pressed { background:@selected; }'
            'QPushButton:disabled { background:transparent; color:@faint; }')
    if size is not None:
        item.setFixedSize(size, size)
    if callback is not None:
        item.clicked.connect(callback)
    return item


class GlassChoiceRow(QPushButton):
    def __init__(self, popup, index, title, description, icon=""):
        super().__init__(popup)
        self.popup, self.index = popup, index
        self.title, self.description = title, description
        self.icon = icon
        self.title_font = popup_font(14, 500)
        self.selected_title_font = popup_font(14, 700)
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        width = popup.choice_width - 2*(POPUP_MARGIN+6) - 20
        bounds = QFontMetricsF(self.detail_font).boundingRect(
            QRectF(0, 0, width, 1000), int(Qt.TextFlag.TextWordWrap), description)
        self.setFixedHeight(max(ui_px(48), ui_px(32) + round(bounds.height())) if description else ui_px(POPUP_ROW_HEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setToolTip(title + ("\n" + description if description else ""))
        self.clicked.connect(lambda: popup.choose(index))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            selected = self.popup.selector.currentIndex() == self.index
            if selected or self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover" if self.underMouse() or self.hasFocus() else "selected"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 5, 5)
            # 强调色只留给「完全访问权限」这一档（高风险提示）：选中它整行走橙色，
            # 其余档位无论是否选中一律普通黑，选中与否只靠右侧的勾选标记区分。
            selected = self.popup.selector.currentIndex() == self.index
            highlight = selected and self.popup.selector.itemData(self.index) == "bypassPermissions"
            accent = theme.token_color("warning" if highlight else "ink")
            title_color = accent
            left = 10
            if self.icon:
                painter.drawPixmap(left + 1, ui_px(4) + (ui_px(24)-18)//2 if self.description else (self.height()-18)//2,
                                   permission_icon(self.icon,
                                                   theme.accent() if highlight else typography.INK,
                                                   dpr=self.devicePixelRatioF()))
                left += 24
            painter.setFont(self.selected_title_font if selected else self.title_font)
            painter.setPen(title_color)
            typography.draw_text_centred(
                painter,
                QRectF(left, ui_px(4) if self.description else 0, self.width()-left-33,
                       ui_px(24) if self.description else self.height()),
                self.title)
            if self.description:
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                # 说明与图标左缘对齐，不缩进到标题那一列（参考图就是这个排布），
                # 顺带把整行宽度都让给长句，避免「可不受限制地访问…」被截断。
                painter.drawText(QRectF(10, ui_px(28), self.width()-20, self.height()-ui_px(30)),
                                 int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap),
                                 self.description)
            if selected:
                x, y = self.width()-22, ui_px(18) if self.description else self.height()/2
                painter.setPen(QPen(accent, 1.5))
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.popup.choose(self.index)
        else:
            super().keyPressEvent(event)


class GlassPopup(WhitePopup):
    """玻璃弹层基类。

    不再自己拦"再点触发器"的那一下：`WhitePopup.mousePressEvent` 统一按
    `trigger` 判断并设 `WA_NoMouseReplay`，对所有弹层生效（这里原先只认
    `QPushButton` 作触发器，选择器那种自绘控件就漏掉了）。
    """


class GlassChoicePopup(GlassPopup):
    corner_radius = 12

    def __init__(self, selector):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.selector = selector
        detail_metrics = QFontMetricsF(popup_font(13))
        content_width = max((detail_metrics.horizontalAdvance(item[2]) for item in selector.items), default=0)
        minimum = 260 if selector.heading == "工具权限" else 240
        self.choice_width = min(ui_px(POPUP_MAX_WIDTH), max(ui_px(minimum), round(content_width)+2*(POPUP_MARGIN+6)+22))
        self.setFont(control_font(15))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+7, POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(5)
        heading = label(selector.heading, "muted")
        heading.setContentsMargins(10, 0, 0, 0)
        theme.style_widget(heading, "color:@muted; font-size:13px;")
        layout.addWidget(heading)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(3)
        self.rows = []
        for index, (title, _data, description, icon, _short) in enumerate(selector.items):
            row = GlassChoiceRow(self, index, title, description, icon)
            self.rows.append(row)
            choices.addWidget(row)
        self.scroll.setWidget(content)
        content.setAutoFillBackground(False)
        row_height = sum(row.height() for row in self.rows)+3*max(0, len(self.rows)-1)
        self.scroll.setFixedHeight(min(330, row_height))
        layout.addWidget(self.scroll)
        self.setFixedWidth(self.choice_width)
        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus()

    def choose(self, index):
        self.selector.setCurrentIndex(index)
        self.close()
        self.selector.setFocus()

    def keyPressEvent(self, event):
        current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            target = 0 if event.key() == Qt.Key.Key_Home else len(self.rows)-1 if event.key() == Qt.Key.Key_End else (current+(1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


class GlassAddRow(QPushButton):
    def __init__(self, icon, title, english, detail, callback, parent):
        super().__init__(parent)
        self.title, self.english, self.detail = title, english, detail
        self.title_font = popup_font(14, 500)
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        self.setIcon(QIcon(str(ASSETS_DIR / f"add-{icon}.svg")))
        set_ui_height(self, 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setToolTip(detail)
        self.clicked.connect(lambda: parent.choose(callback))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 5, 5)
            painter.setPen(theme.token_color("accent"))
            painter.setFont(typography.control_font(19))
            typography.draw_text_centred(painter, QRectF(12, 0, 22, self.height()), "+",
                                         Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            painter.setFont(self.title_font)
            painter.setPen(theme.color(typography.INK))
            typography.draw_text_centred(painter, QRectF(42, 0, self.width()-54, self.height()), self.title)
            title_width = painter.fontMetrics().horizontalAdvance(self.title)
            painter.setPen(theme.color(typography.MUTED))
            # Action names and their descriptions carry the meaning; no decorative bilingual labels.
            if self.detail:
                painter.setFont(self.detail_font)
                detail_width = painter.fontMetrics().horizontalAdvance(self.detail)
                left = max(42 + title_width + 12, self.width()-detail_width-15)
                width = max(0, self.width()-left-15)
                detail = painter.fontMetrics().elidedText(self.detail, Qt.TextElideMode.ElideRight, width)
                typography.draw_text_centred(painter, QRectF(left, 0, width, self.height()), detail,
                                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


class GlassAddPopup(GlassPopup):
    corner_radius = 12

    def __init__(self, owner, actions, width, heading="添加"):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(min(ui_px(POPUP_MAX_WIDTH), width))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*([POPUP_MARGIN+6]*4))
        layout.setSpacing(2)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(12, 0, 0, 0)
        theme.style_widget(heading_label, "color:@muted; font-size:14px;")
        set_ui_height(heading_label, 24)
        layout.addWidget(heading_label)
        self.rows = []
        for icon, title, english, detail, callback in actions:
            row = GlassAddRow(icon, title, english, detail, callback, self)
            layout.addWidget(row)
            self.rows.append(row)
        self.setFixedHeight(2*(POPUP_MARGIN+6) + ui_px(24) + len(self.rows)*ui_px(36) + len(self.rows)*2)

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[0].setFocus()

    def choose(self, callback):
        self.close()
        callback()

    def closeEvent(self, event):
        owner = self.parentWidget().window()
        if getattr(owner, "_add_menu", None) is self:
            owner._add_menu = None
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down}:
            current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), 0)
            self.rows[(current + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)].setFocus()
            event.accept()
            return
        super().keyPressEvent(event)


class MenuRow(QPushButton):
    """菜单行：勾选态在右侧自绘对勾。

    `QPushButton` 只有一个左图标，勾不能走 `setIcon`（会顶掉左边那个类型图标），
    所以背景和文字交给 QSS 画，勾在这一层补。
    """

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.isChecked():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(theme.token_color('ink_soft'), 1.7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            right, middle = self.width()-13, self.height()/2
            path = QPainterPath()
            path.moveTo(right-9.5, middle+.4)
            path.lineTo(right-6.4, middle+3.5)
            path.lineTo(right-1.2, middle-3.2)
            painter.drawPath(path)


class GlassSessionPopup(GlassAddPopup):
    # 灰底（行的悬停/焦点底色）要"比白卡小一圈"才好看：34 高 + 6px 内缩时灰块几乎
    # 糊满整张白卡，用户连提两次「灰底可以小点」。行高 28、四周留白 10px——灰块
    # 明显缩进白卡内沿，白边读起来像画框，文字上下仍各有 7px 余量不至于挤。
    ROW_HEIGHT = 28
    INSET = 10

    def __init__(self, owner, actions, width=216):
        """`actions` 每项三种写法：

        * `(标题, 回调)`——最常用，`(None, None)` 是分隔线；
        * 字典——`title` + 可选 `callback` / `icon` / `enabled` / `checked` / `info`，
          文件预览那种"带图标、有禁用项、有勾选态、还有一行只读信息"的菜单用；
        * 两种可以混着写。
        """
        GlassPopup.__init__(self, owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(ui_px(width))
        layout = QVBoxLayout(self)
        inset = POPUP_MARGIN + self.INSET
        layout.setContentsMargins(inset, inset, inset, inset)
        layout.setSpacing(3)
        self.rows = []
        for entry in actions:
            if isinstance(entry, dict):
                self._add_entry(layout, entry)
                continue
            title, callback = entry
            if title is None:
                self._add_rule(layout)
                continue
            self._add_row(layout, title, callback)
        self.adjustSize()

    def _add_rule(self, layout):
        """分组线：一条 1px 的 `divider`，上下各留 4px。

        以前用 `@hairline`——那是"比卡面更深"的分隔缝色，深色档下卡面 #2c2c2e、
        hairline #232325，比卡面还暗，压上去等于没画，整张弹窗读成一整块（用户
        2026-11-02 截图）。分组线要**比卡面亮**才读得出层次，所以单独取 `divider`。
        上下再加 4px：只靠 3px 的行距，线会贴着上下两行的灰底，分组感出不来。
        """
        layout.addSpacing(4)
        rule = QFrame(self)
        rule.setFixedHeight(1)
        theme.style_widget(rule, "background:@divider; border:none;")
        layout.addWidget(rule)
        layout.addSpacing(4)

    def _add_entry(self, layout, entry):
        if entry.get('info'):
            info = label(entry['title'], 'muted')
            info.setFixedHeight(24)
            info.setContentsMargins(12, 0, 12, 0)
            theme.style_widget(info, "color:@muted; font-size:13px;")
            layout.addWidget(info)
            return
        self._add_row(layout, entry['title'], entry.get('callback'), icon=entry.get('icon'),
                      enabled=entry.get('enabled', True), checked=entry.get('checked'),
                      danger=entry.get('danger', False))

    def _add_row(self, layout, title, callback, icon=None, enabled=True, checked=None,
                 danger=False):
        row = MenuRow(title, self)
        set_ui_height(row, self.ROW_HEIGHT)
        row.setFont(control_font(14))
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        # 删除/移除这类不可逆动作统一红字：菜单里最容易被误点的一项，颜色是
        # 唯一来得及的提示。悬停底色同步换成淡红，和普通项的灰底区分开。
        # 追加在 `MENU_ROW_STYLE` 之后——同优先级下后写的规则生效。
        style = MENU_ROW_STYLE
        if danger:
            style += ("QPushButton { color: @danger_ink; }\n"
                      "QPushButton:hover, QPushButton:focus { background: @danger_soft; }\n"
                      "QPushButton:disabled { color: @faint; }\n")
        theme.style_widget(row, style)
        if icon is not None:
            row.setIcon(icon)
            row.setIconSize(QSize(16, 16))
        if checked is not None:
            row.setCheckable(True)
            row.setChecked(bool(checked))
        row.setEnabled(bool(enabled))
        if callback is not None:
            row.clicked.connect(lambda _checked=False, fn=callback: self.choose(fn))
        layout.addWidget(row)
        self.rows.append(row)
        return row

    def closeEvent(self, event):
        # 顶栏菜单的锚点状态记在窗口上（`_topbar_menu` 每次重新登记），收起时
        # 一并清掉——留着已销毁的包装对象会让锚点永远开不出菜单。
        parent = self.parentWidget()
        owner = parent.window() if parent is not None else None
        try:
            if owner is not None and getattr(owner, "_topbar_popup", None) is self:
                owner._topbar_popup = None
        except RuntimeError:      # 窗口已经销毁，没有残留可清
            pass
        super().closeEvent(event)


class GlassSelector(KeyboardFocusMixin, HoverSuppressionMixin, QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, heading):
        super().__init__()
        self.heading = heading
        self.hover_tip = {
            "工具权限": "更改权限",
            "选择模型": "更改模型",
            "能力模式": "更改能力模式",
        }.get(heading, heading)
        self.items = []
        self._current = -1
        self._icon = ""
        self.compact = False
        self.popup = None
        self._chevron = ChevronAnimator(self)
        self._chevron.changed.connect(self.update)
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(heading)
        # 气泡固定在胶囊**正上方**（用户给的参考图四）。不写这一句的话走默认规则
        # （下半部弹上方），结果是同一件事——但显式声明让"这个组件固定在哪儿"变成
        # 代码里读得出来的事实，而不是靠锚点位置倒推出来的巧合。
        self.setProperty(TIP_SIDE_PROPERTY, "above")
        self.clicked.connect(self.showPopup)
        # 「再点一次就收起」交给 PopupToggle：键盘/重放/直接投递三种路径行为一致。
        self.popup_toggle = PopupToggle.attach(
            self, lambda: popup_open(self.popup), self._dismiss_popup)

    def _dismiss_popup(self):
        if self.popup is not None:
            self.popup.close()

    def addItem(self, title, data=None, description="", icon="", short=""):
        """登记一个候选项。`short` 是折叠态胶囊上的短名，缺省与标题相同。"""
        self.items.append((title, data, description, icon, short or title))
        if self._current < 0:
            self.setCurrentIndex(0)

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self._current

    def currentData(self):
        return self.items[self._current][1] if self._current >= 0 else None

    def itemData(self, index):
        return self.items[index][1]

    def clear(self):
        """Drop every item so the selector can be refilled.

        Used when the workspace changes and the provider list is rebuilt.
        """
        if self.popup is not None:
            self.popup.close()
            self.popup = None
        self.items.clear()
        self._current = -1
        self._icon = ""
        self.setText("")
        self.setToolTip("")
        self.setAccessibleDescription("")
        self.updateGeometry()
        self.update()

    def setCurrentIndex(self, index):
        if not 0 <= index < len(self.items) or index == self._current:
            return
        self._current = index
        title, _data, description, icon, short = self.items[index]
        self._icon = icon
        self.setText(short)
        self._update_selection_tip()
        self.updateGeometry()
        self.update()
        self.currentIndexChanged.emit(index)

    def set_compact(self, compact):
        """Change presentation without changing selection or popup behavior."""
        compact = bool(compact)
        if compact == self.compact:
            return
        self.compact = compact
        self._update_selection_tip()
        self.updateGeometry()
        self.update()

    def _selection_summary(self):
        return self.text()

    def _update_selection_tip(self):
        summary = self._selection_summary()
        self.setToolTip(f"{self.hover_tip}：{summary}" if self.compact and summary else self.hover_tip)
        self.setAccessibleDescription(summary)

    def sizeHint(self):
        return QSize(32, 32) if self.compact else self.expanded_size_hint()

    def expanded_size_hint(self):
        """Measure labels independently of the current responsive state."""
        if self.property("composerFlat"):
            # 宽度用实际绘制字体（14px）计算，和 paintEvent 保持一致；否则
            # sizeHint 多出来的几十像素会全部堆在文字右边，看起来像没对齐。
            font = ui_font(14, 500)
            text = round(QFontMetricsF(font).horizontalAdvance(self.text()))
            icon = FLAT_SELECTOR_ICON + FLAT_SELECTOR_ICON_GAP if self._icon else 0
            if self.property("composerSuffix"):
                # 能力档位是模型名后的灰色后缀：不画箭头，左右留白对称。
                extra = FLAT_SELECTOR_PAD * 2
                minimum = 56
            elif self.property("hideArrow"):
                extra = FLAT_SELECTOR_PAD * 2 + icon
                minimum = 85
            else:
                extra = FLAT_SELECTOR_PAD * 2 + icon + FLAT_SELECTOR_ARROW
                minimum = 85
            return QSize(min(300, max(minimum, text + extra + FLAT_SELECTOR_SLACK)), 30)
        # 带图标时左侧要多留图标与间距；箭头那侧本来就含在余量里。
        extra = 66 if self._icon else 44
        return QSize(min(300, max(85, self.fontMetrics().horizontalAdvance(self.text()) + extra)), 30)

    @Property(float)
    def arrowAngle(self):
        return self._chevron.angle

    def _set_popup_open(self, is_open):
        self._chevron.set_open(is_open)

    def paintEvent(self, event):
        """Selectors share the editing surface semantic palette."""
        self._paint_selector(event)

    def _paint_selector(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            flat = bool(self.property("composerFlat"))
            suffix = bool(self.property("composerSuffix"))
            hover = not self._hover_suppressed and self.underMouse()
            active = hover or self.paints_keyboard_focus() or self.popup is not None
            if not flat:
                paint_lens(painter, self.rect(), 8, strength=1.08 if hover else .94,
                           hover=self.paints_keyboard_focus())
            elif active:
                # 参考图的工具栏是裸文字/裸图标：静止时不画胶囊底，只留悬停反馈。
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height()/2, area.height()/2)
            # 带图标的选择器（权限档位）只在「完全访问权限」档走强调色，与弹层规则一致；
            # 其余档位普通黑，避免用户误以为橙=选中态。
            # 回复期间禁用切换仅锁定操作，当前权限档位的强调色仍需保留。
            accent = self.currentData() == "bypassPermissions"
            hide_arrow = bool(self.property("hideArrow"))
            label_font = ui_font(14, 500)
            painter.setFont(label_font)
            metrics = QFontMetricsF(label_font)
            if accent:
                ink = theme.color(theme.accent())
            elif suffix or self.property("mutedLabel"):
                ink = theme.token_color("ink_soft" if active else "muted")
            else:
                ink = theme.token_color("ink" if self.isEnabled() else "muted")
            painter.setPen(ink)

            if self.compact:
                if self._icon:
                    painter.drawPixmap((self.width() - FLAT_SELECTOR_ICON) // 2,
                                       (self.height() - FLAT_SELECTOR_ICON) // 2,
                                       permission_icon(self._icon, ink.name(), FLAT_SELECTOR_ICON,
                                                       dpr=self.devicePixelRatioF()))
                return

            icon_space = FLAT_SELECTOR_ICON + FLAT_SELECTOR_ICON_GAP if self._icon else 0
            arrow_space = 0 if (suffix or hide_arrow) else FLAT_SELECTOR_ARROW
            if flat:
                # 先在可用的文字宽度里做省略，再把「图标 + 文字」这个整体
                # 放进胶囊中央。短标签（如「均匀」）不会再被挤到左边。
                available = self.width() - FLAT_SELECTOR_PAD * 2 - icon_space - arrow_space
                text = elide(self.text(), label_font, available)
                shown = metrics.horizontalAdvance(text)
                if suffix:
                    if self._icon:
                        group = icon_space + shown
                        icon_left = max(FLAT_SELECTOR_PAD, round((self.width() - group) / 2))
                        text_left = icon_left + icon_space
                    else:
                        icon_left = text_left = max(FLAT_SELECTOR_PAD, round((self.width() - shown) / 2))
                    text_width = self.width() - text_left
                elif hide_arrow:
                    group = icon_space + shown
                    icon_left = max(FLAT_SELECTOR_PAD, round((self.width() - group) / 2))
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left
                else:
                    icon_left = FLAT_SELECTOR_PAD
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left - FLAT_SELECTOR_PAD - arrow_space
            else:
                left = 4 if suffix else 6
                icon_left = left
                if self._icon:
                    left += 22
                trailing = 4 if suffix else 6 if hide_arrow else 22
                text_left = left
                text_width = self.width() - left - trailing
                text = elide(self.text(), label_font, text_width)
            if self._icon:
                painter.drawPixmap(icon_left, (self.height() - FLAT_SELECTOR_ICON) // 2,
                                   permission_icon(self._icon,
                                                   theme.accent() if accent else theme.token("muted"),
                                                   FLAT_SELECTOR_ICON, dpr=self.devicePixelRatioF()))
            typography.draw_text_centred(painter, QRectF(text_left, 0, max(1, text_width), self.height()), text)
            if suffix or hide_arrow:
                return
            x = self.width() - FLAT_SELECTOR_PAD - 5 if flat else self.width() - 13
            y = self.height() / 2
            from codepulse.desktop.theme.desktop_ui import draw_chevron

            draw_chevron(painter, QPointF(x, y), size=3.2,
                         color=theme.token_color("faint"), direction="down",
                         angle=self._chevron.angle)

    def _create_popup(self):
        return GlassChoicePopup(self)

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = self._create_popup()
        anchor = self.mapToGlobal(QPoint(0, 0))
        available = self.screen().availableGeometry()
        x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
        x = max(available.left()+8, min(x, available.right()-self.popup.width()-8))
        y = anchor.y()-self.popup.height()-8
        if y < available.top()+8:
            y = anchor.y()+self.height()+8
        y = max(available.top()+8, min(y, available.bottom()-self.popup.height()-8))
        self.popup.move(x, y)
        self.popup.show()
        self._set_popup_open(True)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.showPopup()
        else:
            super().keyPressEvent(event)

    def changeEvent(self, event):
        if not self.isEnabled() and self.popup is not None:
            self.popup.close()
        super().changeEvent(event)

