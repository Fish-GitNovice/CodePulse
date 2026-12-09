"""Card-based setup for image and video generation (ComfyUI / model service).

图片与视频各是一张**状态卡片**：平时只露一行摘要（图标、名称、方式徽标、
连接状态、地址），点「配置」才在卡片内部展开表单。地址框和「连接并保存」
合成一个输入组，页面上不再出现两块孤零零的深色大按钮。
"""
from __future__ import annotations

import asyncio
import time
from copy import deepcopy

from PySide6.QtCore import (QEasingCurve, QEvent, QPointF, QRectF, QSize, Qt, QThread,
                            QVariantAnimation, Signal, Slot)
from PySide6.QtGui import QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QApplication, QBoxLayout, QFileDialog,
                               QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.media.comfyui_image import (WorkflowUnavailable, auth_fields, discover_settings,
                                     probe, read_workflow, settings_from_workflow,
                                     split_credentials, validate_settings, validate_workflow)
from codepulse.config import ConfigError
from codepulse.desktop.settings.desktop_provider_editor import (
    FeedbackLabel,
    action,
    field_label,
    finish_qthread_before_quit,
)
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, draw_chevron, ui_font
from codepulse.media.image_generation import ImageGenerationError


def _validate(settings, media):
    if media == "video":
        from codepulse.media.comfyui_video import validate_settings as validate
    else:
        validate = validate_settings
    validate(settings, require_ready=True)


class WorkflowDiscovery(QThread):
    """连一次服务，顺手把工作流推断出来。

    `kind` 把两种失败分开：`unreachable` 是真的连不上（网络/端口/密码），
    `workflow` 是已经连上了、只是这台服务没有可复用的工作流。后者不该显示
    「连接失败」——那会把用户推去查防火墙，而他要做的是导入一张工作流。
    """

    settings_ready = Signal(object, str, str)

    def __init__(self, address, media="image", *, existing=None, auth=None):
        # The page can close while a bounded request is in flight.
        super().__init__(QApplication.instance())
        self.address = address
        self.media = media
        self.auth = auth
        self.existing = deepcopy(existing)
        QApplication.instance().aboutToQuit.connect(self.finish_before_quit)

    @Slot()
    def finish_before_quit(self):
        finish_qthread_before_quit(self)

    def run(self):
        try:
            if self.existing is not None:
                # Reconnecting must not replace a working graph or its defaults
                # with an unrelated job from the server's shared history.
                asyncio.run(probe(self.address, auth=self.auth))
                settings = self.existing
            else:
                settings = asyncio.run(discover_settings(self.address, media=self.media, auth=self.auth))
        except WorkflowUnavailable as exc:
            self.settings_ready.emit(None, str(exc), "workflow")
        except (ConfigError, ImageGenerationError) as exc:
            self.settings_ready.emit(None, str(exc), "unreachable")
        except Exception:
            self.settings_ready.emit(None, "连接失败，请检查服务地址和 ComfyUI 运行状态后重试。",
                                     "unreachable")
        else:
            self.settings_ready.emit(settings, "", "ok")


class LatencyProbe(QThread):
    """「测速」：只读地敲一次 system_stats，顺便量一下往返毫秒数。"""

    result = Signal(bool, str, int)

    def __init__(self, address, auth=None):
        super().__init__(QApplication.instance())
        self.address = address
        self.auth = auth
        QApplication.instance().aboutToQuit.connect(self.finish_before_quit)

    @Slot()
    def finish_before_quit(self):
        finish_qthread_before_quit(self)

    def run(self):
        started = time.monotonic()
        try:
            message = asyncio.run(probe(self.address, auth=self.auth))
        except (ConfigError, ImageGenerationError) as exc:
            self.result.emit(False, str(exc), 0)
        except Exception:
            self.result.emit(False, "连接失败，请检查服务地址和 ComfyUI 运行状态后重试。", 0)
        else:
            self.result.emit(True, message, max(1, int((time.monotonic() - started) * 1000)))


class _MediaGlyph(QWidget):
    """36px 圆角图标：图片 / 视频两种线性图形，跟着主题色走，不引外部资源。"""

    def __init__(self, kind="image", parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(36, 36)

    def paintEvent(self, event):
        tone = "positive" if self.kind == "image" else "accent"
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color(tone + "_soft"))
            painter.drawRoundedRect(QRectF(0, 0, 36, 36), 10, 10)
            pen = QPen(theme.token_color(tone), 1.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if self.kind == "image":
                painter.drawRoundedRect(QRectF(9.5, 11, 17, 14), 2.6, 2.6)
                painter.drawPolyline([QPointF(11, 22.4), QPointF(15.2, 17.6),
                                      QPointF(18.2, 20.6), QPointF(20.8, 18),
                                      QPointF(25, 22.4)])
                painter.drawEllipse(QPointF(21.4, 15), 1.15, 1.15)
            else:
                painter.drawRoundedRect(QRectF(9, 12, 12.5, 12), 2.6, 2.6)
                painter.drawPolyline([QPointF(21.5, 17.4), QPointF(26.5, 14.2),
                                      QPointF(26.5, 21.8), QPointF(21.5, 18.6)])


class _StatusDot(QLabel):
    """连接状态点：绿=已连上，琥珀=有改动没保存，红=连不上，灰=没配。"""

    TONES = {"ok": "live", "warn": "warning", "fail": "danger_ink", "idle": "faint"}

    def __init__(self, parent=None):
        super().__init__("●", parent)
        self.setFont(ui_font(9, 400))
        self.setFixedWidth(12)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_state("idle")

    def set_state(self, tone):
        theme.style_widget(self, "color:@" + self.TONES.get(tone, "faint") + "; font-size:9px;")


class _Ellipsis(QLabel):
    """一行放不下就省略的文本；完整内容留在 tooltip 里。

    `padding` 是样式表给这个标签留的内边距（徽标是 8px），算可用宽度时要扣掉，
    否则省略号会顶到边框上。`minimumSizeHint` 故意压到很小：布局只有被允许把
    控件压窄，才会走到"省略"这条路上——否则 Qt 会直接把文字切掉半个字。
    """

    def __init__(self, text="", parent=None, *, padding=0):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._padding = padding
        self._full = text
        self.setMinimumWidth(self._padding * 2 + 10)
        self._apply()

    def full_text(self):
        return self._full

    def setText(self, text):
        self._full = str(text)
        self.updateGeometry()
        self._apply()

    def sizeHint(self):
        """按**完整**文字报宽度：不按当前显示的省略稿报，否则会一路缩下去。"""
        metrics = QFontMetrics(self.font())
        return QSize(metrics.horizontalAdvance(self._full) + self._padding * 2 + 2,
                     super().sizeHint().height())

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QSize(min(hint.width(), self._padding * 2 + 10), hint.height())

    def _apply(self):
        width = self.width() - self._padding * 2
        if width <= 8:
            # 还没排版：先摆原文，等 resizeEvent 再收敛。
            super().setText(self._full)
            self.setToolTip("")
            return
        elided = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(1, width - 2))
        super().setText(elided)
        self.setToolTip(self._full if elided != self._full else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply()


class _EndpointField(QFrame):
    """地址输入组：输入框与「连接并保存」拼成一块，按钮贴在右端。

    以前按钮是输入框下面一个独立的深色大块，两张卡片并排时页面上像挂了两块
    黑砖。并进输入组以后，一行就交代完"填哪儿 + 存"。
    """

    def __init__(self, line, parent=None):
        super().__init__(parent)
        self.setObjectName("mediaEngineEndpoint")
        self.line = line
        box = QHBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        box.addWidget(line, 1)
        line.installEventFilter(self)

    def add_action(self, button):
        self.layout().addWidget(button, 0)

    def set_inherited(self, inherited):
        self._repolish("inherited", bool(inherited))

    def _repolish(self, name, value):
        if self.property(name) == value:
            return
        self.setProperty(name, value)
        self.style().unpolish(self)
        self.style().polish(self)

    def eventFilter(self, watched, event):
        if watched is self.line and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._repolish("focused", event.type() == QEvent.Type.FocusIn)
        return False


class _DisclosureButton(QPushButton):
    """「配置 / 收起」：文字与边框走样式表，右侧箭头自己画，展开时转 180°。"""

    def __init__(self, text="配置", parent=None):
        super().__init__(text, parent)
        self.setObjectName("mediaEngineToggle")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(34)
        self._angle = 0.0
        self._animation = QVariantAnimation(self)
        self._animation.setDuration(160)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.valueChanged.connect(self._turn)

    def _turn(self, value):
        self._angle = float(value)
        self.update()

    def set_open(self, opened, *, animate=True):
        target = 180.0 if opened else 0.0
        if not animate or self._angle == target:
            self._angle = target
            self.update()
            return
        self._animation.stop()
        self._animation.setStartValue(self._angle)
        self._animation.setEndValue(target)
        self._animation.start()

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            draw_chevron(painter, QPointF(self.width() - 14, self.height() / 2),
                         size=3.2, color=theme.token("muted"), angle=self._angle)


class _AddressLine(QLineEdit):
    """地址框：离开焦点时把视图退回开头。

    隧道地址（`https://xxx.ts.net/<id>`）比输入框宽，`setText` 和打字都会把光标
    留在末尾，框里只剩 `.../5XRqVDchn` 这一截。用户想核对协议头和域名时看不到，
    会以为自己没填 `https://`。失焦说明看完了，退回开头。
    """

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.setCursorPosition(0)


class _WrapFeedback(FeedbackLabel):
    """抽屉里的反馈条要按“换行之后”的高度报尺寸。

    `QLabel` 开了 wordWrap 以后 `sizeHint()` 仍按单行算，父布局于是只给一行半的
    高度——三行文案的下半截就被裁掉了。这里把 `heightForWidth` 的结果并进
    `sizeHint`，拿到真实宽度后重新报一次几何。
    """

    def sizeHint(self):
        hint = super().sizeHint()
        if self.width() <= 0:
            return hint
        # QLabel 的 sizeHint 对 wordWrap 是保守值（常常按两行给），而
        # heightForWidth 才算得准。两个数不一致时，布局会拿 sizeHint 排版、
        # 再拿 minimumHeight 压缩，结果就是提示条矮一截、下面的按钮被裁掉。
        needed = self.heightForWidth(self.width())
        return QSize(hint.width(), needed) if needed > 0 else hint

    def set_state(self, state, text):
        super().set_state(state, text)
        self._fit_height()

    def _fit_height(self):
        if self.width() <= 0:
            return
        needed = self.heightForWidth(self.width())
        if needed > 0 and self.minimumHeight() != needed:
            # 光改 sizeHint 不够：卡片是固定高度，父布局照着 sizeHint 给，而
            # QLabel 的 sizeHint 在宽度未定时算不出换行行数。把"这个宽度下真正
            # 需要的高度"钉成 minimumHeight，父级就必须让出地方，按钮才不会被裁。
            self.setMinimumHeight(needed)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_height()


class _RevealToggle(QToolButton):
    """密码框右端的睁眼/闭眼：点一下把密码显示成明文，再点回去。

    自绘而不是贴图标资源：设置页里所有小图形（媒体图标、抽屉箭头、状态点）
    都是画出来的，跟主题色走，缩放时不会糊。
    """

    def __init__(self, field, parent=None):
        super().__init__(parent)
        self.field = field
        self.setObjectName("mediaEngineReveal")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedWidth(32)
        self.setToolTip("显示密码")
        self.clicked.connect(self._toggle)

    def _toggle(self):
        revealing = self.field.echoMode() == QLineEdit.EchoMode.Password
        self.field.setEchoMode(QLineEdit.EchoMode.Normal if revealing
                               else QLineEdit.EchoMode.Password)
        self.setToolTip("隐藏密码" if revealing else "显示密码")
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.underMouse() and self.isEnabled():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(QRectF(2, 7, self.width() - 4, self.height() - 14), 7, 7)
            tone = theme.token_color("muted" if self.isEnabled() else "disabled")
            pen = QPen(tone, 1.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            center_x, center_y = self.width() / 2, self.height() / 2
            path = QPainterPath()
            if self.field.echoMode() == QLineEdit.EchoMode.Normal:
                # 睁眼：上下两道弧合成一只眼，中间一个瞳孔。
                path.moveTo(center_x - 7.5, center_y)
                path.quadTo(center_x, center_y - 6, center_x + 7.5, center_y)
                path.quadTo(center_x, center_y + 6, center_x - 7.5, center_y)
                painter.drawPath(path)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(tone)
                painter.drawEllipse(QPointF(center_x, center_y), 1.8, 1.8)
            else:
                # 闭眼：一条下弯的弧就够了，加睫毛反而糊成一团。
                path.moveTo(center_x - 7.5, center_y - 1)
                path.quadTo(center_x, center_y + 5.5, center_x + 7.5, center_y - 1)
                painter.drawPath(path)


class _AdaptiveFields(QWidget):
    """两列字段；列宽不够时自动改成上下排，窄窗口里也不会把地址挤成一条缝。"""

    def __init__(self, left, right, *, threshold=500, parent=None):
        super().__init__(parent)
        self.threshold = threshold
        self.box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(12)
        self.box.addWidget(left, 5)
        self.box.addWidget(right, 7)
        self._stacked = False

    def resizeEvent(self, event):
        stacked = self.width() < self.threshold
        if stacked != self._stacked:
            self._stacked = stacked
            self.box.setDirection(QBoxLayout.Direction.TopToBottom if stacked
                                  else QBoxLayout.Direction.LeftToRight)
            self.box.setStretch(0, 0 if stacked else 5)
            self.box.setStretch(1, 0 if stacked else 7)
        super().resizeEvent(event)


class MediaEngineSection(QWidget):
    """「多模态生成引擎」一节：标题 + 地址联动开关 + 两张引擎卡片。"""

    sync_toggled = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(12)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        title = QLabel("多模态生成引擎")
        title.setObjectName("mediaEngineSectionTitle")
        head.addWidget(title)
        sync_label = QLabel("视频复用图片 ComfyUI 地址")
        sync_label.setFont(ui_font(12, 400))
        sync_label.setProperty("preserveTypography", True)
        theme.style_widget(sync_label, "font-size:12px; font-weight:400; color:@muted;")
        self.sync = SettingsSwitch()
        self.sync.setObjectName("mediaEngineSync")
        self.sync.setAccessibleName("视频复用图片 ComfyUI 地址")
        self.sync.setToolTip("共用地址")
        self.sync.toggled.connect(self.sync_toggled)
        head.addStretch()
        head.addWidget(sync_label, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.sync, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(head)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(10)
        box.addLayout(self.body)

    def add_card(self, card):
        self.body.addWidget(card)

    def set_shared(self, shared):
        """按已保存的配置回填开关，不触发用户回调。"""
        self.sync.blockSignals(True)
        self.sync.setChecked(bool(shared))
        self.sync.blockSignals(False)


class ComfyUISettings(QFrame):
    def __init__(self, defaults, on_save, parent=None, *, media="image", model_combo=None):
        super().__init__(parent)
        self.media = media
        self.media_label = "视频" if media == "video" else "图片"
        self.setObjectName("comfyuiVideoSettings" if media == "video" else "comfyuiImageSettings")
        self.on_save = on_save
        self._settings = {}
        self._discovery = None
        self._probe = None
        self._revision = 0
        self._probe_revision = 0
        self._inherited = False
        self._splitting = False
        self._model_combo = model_combo
        # 哪个地址上已经确认"连得上但缺工作流"；空串表示没有这个结论。
        self._workflow_missing_at = ""

        card = QVBoxLayout(self)
        card.setContentsMargins(0, 0, 0, 0)
        card.setSpacing(0)
        card.addWidget(self._build_head())

        self.details = self._build_drawer()
        card.addWidget(self.details)
        # 卡片高度只听内容的：抽屉收起后外层布局要晚一两帧才把高度改回来，
        # 这期间多出来的空间必须落到这里，否则会被表头吃掉 —— 表头一被撑满
        # 整张高卡，徽标就成了竖长灰块、图标掉行、摘要被顶到底，看着就是"跳一下"。
        card.addStretch(1)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self.backend.currentIndexChanged.connect(self._backend_changed)
        self.backend.currentIndexChanged.connect(self._edited)
        self.server.textChanged.connect(self._edited)
        self.server.textChanged.connect(self._absorb_credentials)
        self.auth_user.textChanged.connect(self._edited)
        self.auth_password.textChanged.connect(self._edited)
        self.server.returnPressed.connect(self.auto_configure)
        self.drawer_toggle.clicked.connect(self.toggle_drawer)
        # 两张卡片默认都收起：打开设置时只给一行摘要，需要改地址/工作流再手动展开。
        self.set_drawer_open(False, animate=False)
        self.set_configuration(defaults)

    # ── 组装 ──────────────────────────────────────────────

    def _build_head(self):
        head = QWidget()
        head.setObjectName("mediaEngineHead")
        row = QHBoxLayout(head)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(12)
        row.addWidget(_MediaGlyph("video" if self.media == "video" else "image"),
                      0, Qt.AlignmentFlag.AlignVCenter)

        self._copy = QWidget()
        copy = QVBoxLayout(self._copy)
        copy.setContentsMargins(0, 0, 0, 0)
        copy.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self.title = QLabel("视频生成" if self.media == "video" else "图片生成")
        self.title.setObjectName("mediaEngineTitle")
        self.title.setProperty("settingsWeight", 500)
        title_row.addWidget(self.title)
        # 徽标和联动徽标都可能被挤：宽度不够时先省略文字，再整块收起来，
        # 绝不让文字被切掉半个字。
        self.badge = _Ellipsis("ComfyUI · 本机或局域网", padding=9)
        self.badge.setObjectName("mediaEngineBadge")
        self.badge.setMinimumWidth(52)
        title_row.addWidget(self.badge)
        self.share_pill = _Ellipsis("复用图片节点", padding=9)
        self.share_pill.setObjectName("mediaEngineShare")
        self.share_pill.setVisible(False)
        title_row.addWidget(self.share_pill)
        title_row.addStretch()
        copy.addLayout(title_row)

        state_row = QHBoxLayout()
        state_row.setContentsMargins(0, 0, 0, 0)
        state_row.setSpacing(6)
        self.dot = _StatusDot()
        state_row.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.state = QLabel("未配置")
        self.state.setObjectName("mediaEngineState")
        self.state.setProperty("mediaTone", "idle")
        state_row.addWidget(self.state)
        self.separator = QLabel("·")
        self.separator.setObjectName("mediaEngineSeparator")
        state_row.addWidget(self.separator)
        self.endpoint = _Ellipsis("")
        self.endpoint.setObjectName("mediaEngineAddress")
        state_row.addWidget(self.endpoint, 1)
        self.latency = QLabel("")
        self.latency.setObjectName("mediaEngineLatency")
        state_row.addWidget(self.latency)
        copy.addLayout(state_row)
        row.addWidget(self._copy, 1)

        self.ping_button = QPushButton("测速")
        self.ping_button.setObjectName("mediaEnginePing")
        self.ping_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ping_button.setMinimumHeight(34)
        self.ping_button.setToolTip("测速")
        self.ping_button.clicked.connect(self.check_connection)
        row.addWidget(self.ping_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.drawer_toggle = _DisclosureButton("配置")
        self.drawer_toggle.setAccessibleName("配置" + self.title.text())
        row.addWidget(self.drawer_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        return head

    def _build_drawer(self):
        details = QFrame()
        details.setObjectName("mediaEngineDrawer")
        drawer = QVBoxLayout(details)
        drawer.setContentsMargins(16, 16, 16, 16)
        drawer.setSpacing(12)

        # 图片走"模型服务"时，选的是聊天模型清单里的哪一条。
        self._model_row = QWidget()
        model_box = QVBoxLayout(self._model_row)
        model_box.setContentsMargins(0, 0, 0, 0)
        model_box.setSpacing(6)
        model_box.addWidget(field_label("图片生成使用"))
        if self._model_combo is not None:
            model_box.addWidget(self._model_combo)
        self._model_row.setVisible(False)
        drawer.addWidget(self._model_row)

        self.backend = AnimatedComboBox()
        self.backend.setObjectName("imageGenerationBackend")
        if self.media == "image":
            self.backend.addItem("模型服务", "openai")
        self.backend.addItem("ComfyUI · 本机或局域网", "comfyui")
        self._method_field = QWidget()
        method = QVBoxLayout(self._method_field)
        method.setContentsMargins(0, 0, 0, 0)
        method.setSpacing(6)
        method.addWidget(field_label("视频生成方式" if self.media == "video" else "图片生成方式"))
        method.addWidget(self.backend)
        if self.media == "video":
            # 视频目前只有 ComfyUI 一种后端，摆一个只有一项的下拉没有意义。
            self.backend.hide()
            self._method_field.hide()

        self.server = _AddressLine()
        self.server.setObjectName("comfyuiVideoServerAddress" if self.media == "video" else "comfyuiServerAddress")
        self.server.setPlaceholderText("http://192.168.1.50:8188")
        self.endpoint_field = _EndpointField(self.server)
        self.auto_button = QPushButton("连接并保存")
        self.auto_button.setObjectName("mediaEngineConnect")
        self.auto_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_button.setToolTip("读取工作流")
        self.auto_button.clicked.connect(self.auto_configure)
        self.endpoint_field.add_action(self.auto_button)
        self._address_field = QWidget()
        address = QVBoxLayout(self._address_field)
        address.setContentsMargins(0, 0, 0, 0)
        address.setSpacing(6)
        address.addWidget(field_label("服务地址"))
        address.addWidget(self.endpoint_field)

        self._fields = _AdaptiveFields(self._method_field, self._address_field)
        drawer.addWidget(self._fields)

        # ComfyUI 开了访问密码（basic auth）时，光有地址只会拿到 401。
        # 用户名/密码单独一行，不塞进地址里：摘要行、配置文件、tooltip 都不会漏密码。
        self._auth_field = QWidget()
        auth_box = QVBoxLayout(self._auth_field)
        auth_box.setContentsMargins(0, 0, 0, 0)
        auth_box.setSpacing(6)
        auth_box.addWidget(field_label("访问认证（未开密码可留空）"))
        auth_row = QHBoxLayout()
        auth_row.setContentsMargins(0, 0, 0, 0)
        auth_row.setSpacing(10)
        suffix = "video" if self.media == "video" else "image"
        self.auth_user = QLineEdit()
        self.auth_user.setObjectName(f"comfyui{suffix.title()}AuthUser")
        self.auth_user.setPlaceholderText("用户名")
        self.auth_password = QLineEdit()
        self.auth_password.setObjectName(f"comfyui{suffix.title()}AuthPassword")
        self.auth_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.auth_password.setPlaceholderText("密码")
        self.auth_password.setToolTip("支持环境变量")
        self.reveal = _RevealToggle(self.auth_password)
        # 两栏都套上地址组那层白底边框，否则一边有框一边没框会看着没对齐。
        self.user_box = _EndpointField(self.auth_user)
        self._password_box = _EndpointField(self.auth_password)
        self._password_box.add_action(self.reveal)
        auth_row.addWidget(self.user_box, 1)
        auth_row.addWidget(self._password_box, 1)
        auth_box.addLayout(auth_row)
        drawer.addWidget(self._auth_field)

        self.save_button = action("保存生图方式", self.save, primary=True)
        self.save_button.hide()
        save_row = QHBoxLayout()
        save_row.setContentsMargins(0, 0, 0, 0)
        save_row.addWidget(self.save_button)
        save_row.addStretch()
        drawer.addLayout(save_row)

        self.status = _WrapFeedback()
        drawer.addWidget(self.status)

        # 自动推断不出工作流时的出口：手动导入 ComfyUI 导出的 API JSON。
        # 平时不占版面，只有真的需要用户选文件时才露出来。
        self.import_button = QPushButton("导入工作流")
        self.import_button.setObjectName("mediaEngineImport")
        self.import_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.import_button.setMinimumHeight(32)
        self.import_button.setToolTip("导入工作流")
        self.import_button.clicked.connect(self.import_workflow)
        self.import_button.hide()
        import_row = QHBoxLayout()
        import_row.setContentsMargins(0, 0, 0, 0)
        import_row.addWidget(self.import_button)
        import_row.addStretch()
        drawer.addLayout(import_row)
        return details

    # ── 折叠 ──────────────────────────────────────────────

    def set_drawer_open(self, opened, *, animate=True):
        self.details.setVisible(bool(opened))
        self.drawer_toggle.setText("收起" if opened else "配置")
        self.drawer_toggle.set_open(bool(opened), animate=animate)
        # 抽屉一展开，下面「图片生成方式」下拉就写着同样的内容，徽标纯属复述；
        # 收起时才需要它把"这张卡连的是哪种引擎"补上。
        self.badge.setVisible(not opened)
        self._fit_share_pill()
        self._settle_layout()

    def _settle_layout(self):
        """当场把挂起的布局跑完，别等下一帧。

        抽屉一隐藏，卡片高度要等「卡片 → 本节 → 内容列 → 滚动区」这一串
        布局逐层跑完才收得回去，而每层各占一个事件循环：中间那几帧卡片还是
        展开时的高度，下面那张卡被吊在半空，然后"啪"地弹上去 —— 用户说的
        "老是跳一下"就是这个。把挂起的 LayoutRequest 连续发掉（每发一轮
        才解锁下一层），同一帧里就收敛，画面上不再出现中间态。
        """
        if not self.isVisible():
            # 还没上屏（构造期、离屏测试）没有"中间帧"要保护，别去动别人的布局。
            return
        # 高度是从内往外长的：抽屉里多了一行提示、或者提示换行变多了，得先让
        # 抽屉自己的尺寸失效，卡片、本节、内容列、滚动区才会依次让步。只发
        # LayoutRequest 不动 updateGeometry，父级会拿着旧的 sizeHint 把内容裁掉。
        widget = self.details
        window = self.window()
        while widget is not None:
            widget.updateGeometry()
            if widget is window:
                break
            widget = widget.parentWidget()
        for _ in range(6):
            QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)

    def toggle_drawer(self, *_):
        self.set_drawer_open(self.details.isHidden())

    # ── 摘要行 ────────────────────────────────────────────

    @property
    def workflow(self):
        return self._settings.get("workflow", {})

    def saved_address(self):
        address = self._settings.get("base_url", "")
        return address.rstrip("/") if isinstance(address, str) else ""

    def saved_auth(self):
        """已保存的认证两行（视频联动时用来补齐同一个服务的凭据）。"""
        return {key: self._settings[key] for key in ("auth_user", "auth_password")
                if self._settings.get(key)}

    def _auth_matches_saved(self):
        """只改密码没改地址时，摘要行也要显示「待保存」。"""
        saved = {}
        for key, value in self.saved_auth().items():
            if isinstance(value, str):
                saved[key] = value.strip() if key == "auth_user" else value
        return auth_fields(self._form_auth()) == saved

    def auth_text(self):
        """表单里当前的认证原文；联动时按原样搬给视频卡片，不做校验。"""
        return self.auth_user.text(), self.auth_password.text()

    def set_auth_text(self, user, password):
        self.auth_user.setText(user or "")
        self.auth_password.setText(password or "")

    def _set_tone(self, tone, text):
        self.dot.setVisible(tone != "idle")
        if tone != "idle":
            self.dot.set_state(tone)
        if self.state.text() != text:
            self.state.setText(text)
        if self.state.property("mediaTone") != tone:
            self.state.setProperty("mediaTone", tone)
            self.state.style().unpolish(self.state)
            self.state.style().polish(self.state)

    @staticmethod
    def _relabel(label, text):
        """文字没变就别碰：每次改地址都会走这里，省一次重新排版。"""
        if label.full_text() != text:
            label.setText(text)

    def _workflow_missing(self):
        """当前地址下是否已经确认"连得上但没有可复用的工作流"。

        结论绑在地址上：换个地址就作废，改认证不算——凭据不影响"这台服务没有
        工作流"这个事实，重连一次才知道新凭据行不行。
        """
        if not self._workflow_missing_at:
            return False
        return split_credentials(self.server.text().strip())[0] == self._workflow_missing_at

    def _refresh_summary(self):
        if not hasattr(self, "endpoint"):
            return
        if self.backend.currentData() != "comfyui":
            self._relabel(self.badge, "模型服务")
            model = self._model_combo.currentText() if self._model_combo is not None else ""
            self._relabel(self.endpoint, model or "尚未选择模型")
            self.latency.hide()
            self.import_button.hide()
            self._set_tone("idle", "已配置" if model else "未选择")
            return
        self.latency.show()
        self._relabel(self.badge, "ComfyUI · 本机或局域网")
        address = self.server.text().strip()
        self._relabel(self.endpoint, address or "尚未填写服务地址")
        saved = self.saved_address()
        if not address:
            self._set_tone("idle", "未配置")
        elif saved and address.rstrip("/") == saved and self._auth_matches_saved():
            # 「存过了」不等于「连得上」：这里用中性色，绿点只留给真正探测通过的
            # 那一刻（_probe_result），否则两种绿在界面上分不出差别。
            self._set_tone("idle", "已保存")
        else:
            self._set_tone("warn", "待保存")
        # 连通性结论比"存没存"更值得占住状态位：服务是通的、只是缺工作流时，
        # 用户下一步是导入，不该被「待保存」顶掉，导入入口也不能一改认证就消失。
        missing = self._workflow_missing()
        if self.import_button.isHidden() == missing:
            # 只在可见性真的翻转时收一次布局：这条路径被每次按键调用。
            self.import_button.setVisible(missing)
            self._settle_layout()
        if missing:
            self._set_tone("warn", "已连接 · 待导入工作流")

    def refresh_model_row(self):
        """「图片生成使用」只在"模型服务 + 真有两个以上可选模型"时露脸。"""
        comfyui = self.backend.currentData() == "comfyui"
        available = self._model_combo is not None and not self._model_combo.isHidden()
        self._model_row.setVisible(not comfyui and available)
        self._refresh_summary()

    def set_inherited(self, inherited):
        """视频地址跟随图片节点时锁住输入框，并挂上「复用图片节点」徽标。"""
        self._inherited = bool(inherited)
        for field in (self.server, self.auth_user, self.auth_password):
            field.setEnabled(not self._inherited)
        self.server.setToolTip("同图片地址" if self._inherited else "")
        self.endpoint_field.set_inherited(self._inherited)
        self.user_box.set_inherited(self._inherited)
        self._password_box.set_inherited(self._inherited)
        self.reveal.setEnabled(not self._inherited)
        self._fit_share_pill()

    def _fit_share_pill(self):
        """摘要行放得下才挂「复用图片节点」，窄窗口里先把它收起来。"""
        if not (self._inherited and self.media == "video"):
            self.share_pill.setVisible(False)
            return
        available = self._copy.width()
        needed = (self.title.sizeHint().width() + self.share_pill.sizeHint().width() + 24)
        if not self.badge.isHidden():
            needed += self.badge.sizeHint().width()
        self.share_pill.setVisible(available <= 1 or available >= needed)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_share_pill()

    def set_configuration(self, defaults):
        self._edited()
        settings = defaults.get("comfyui", {})
        self._settings = deepcopy(settings) if isinstance(settings, dict) else {}
        try:
            validate_workflow(self.workflow)
        except ConfigError:
            self._settings["workflow"] = {}
        address = self._settings.get("base_url", "")
        self.server.setText(address if isinstance(address, str) else "")
        # setText 会把光标留在末尾，长地址一上来就卷到右侧，`https://` 看不见，
        # 看着像没填协议头。回填是程序写的，不是打字，光标归零让开头露出来。
        self.server.setCursorPosition(0)
        self.auth_user.setText(str(self._settings.get("auth_user") or ""))
        self.auth_password.setText(str(self._settings.get("auth_password") or ""))
        self.backend.setCurrentIndex(max(0, self.backend.findData(defaults.get("backend", "openai"))))
        self.latency.setText("")
        self._backend_changed()

    def _backend_changed(self, *_):
        comfyui = self.backend.currentData() == "comfyui"
        if self.media == "image":
            self._method_field.setVisible(True)
        self._address_field.setVisible(comfyui)
        self._auth_field.setVisible(comfyui)
        self.save_button.setVisible(not comfyui)
        self.ping_button.setVisible(comfyui)
        self.refresh_model_row()
        self.status.clear()
        # 换「生成方式」也会改抽屉高度（地址组/模型行二选一），同样别留中间帧。
        self._settle_layout()

    def _edited(self, *_):
        self._revision += 1
        self.latency.setText("")
        self._refresh_summary()
        if not self.import_button.isHidden():
            # 导入按钮在场时，改认证/改地址都会让摘要文字长度变一次，抽屉可能
            # 多出或少掉一行。平时没有这个按钮，就别为每次按键去动整页布局。
            self._settle_layout()

    # ── 保存 / 连接 ───────────────────────────────────────

    def _absorb_credentials(self, text):
        """地址里粘了 `user:pass@host` 就搬进认证框，地址框只留干净地址。

        整条复制粘贴是最常见的用法，让用户自己去拆两处很容易漏。拆完地址
        立刻重写成干净形式，摘要行和保存下来的配置里都不会出现密码。
        """
        if self._splitting:
            return
        address, auth = split_credentials(text)
        if not auth:
            return
        self._splitting = True
        try:
            self.server.setText(address)
            self.server.setCursorPosition(0)
            self.auth_user.setText(auth[0])
            self.auth_password.setText(auth[1])
        finally:
            self._splitting = False

    def _form_auth(self):
        """当前表单里的凭据对；两处都空就是没有认证。"""
        user = self.auth_user.text().strip()
        password = self.auth_password.text()
        if not user and not password.strip():
            return None
        return (user, password)

    def configuration(self):
        settings = deepcopy(self._settings)
        address, embedded = split_credentials(self.server.text().strip())
        settings["base_url"] = address.strip().rstrip("/")
        settings.pop("auth_user", None)
        settings.pop("auth_password", None)
        settings.update(auth_fields(self._form_auth() or embedded))
        backend = self.backend.currentData()
        if backend == "comfyui":
            _validate(settings, self.media)
        return {"backend": backend, "comfyui": settings}

    def save(self):
        try:
            configuration = self.configuration()
        except ConfigError as exc:
            self.status.setText(str(exc))
            return False
        if self.on_save(configuration) is False:
            self.status.setText("保存失败，请检查配置文件或重新打开设置后重试。" +
                                (" " + self.status.text() if self.status.text() else ""))
            return False
        self.status.setText("视频生成设置已保存。" if self.media == "video" else "生图方式已保存。")
        return True

    def import_workflow(self):
        """手动导入 ComfyUI 的 API 工作流 JSON。

        自动推断依赖服务端历史，而 `/history` 只活在 ComfyUI 进程内存里——重启
        就空，新装的服务更是从来没有。这条路径不碰服务端，纯本地把 JSON 变成配置，
        所以历史为空也有可走的路。
        """
        address, embedded = split_credentials(self.server.text().strip())
        if not address:
            self.status.set_state("fail", "请先填写 ComfyUI 服务地址，再导入工作流。")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 ComfyUI API 工作流", "", "ComfyUI API 工作流 (*.json);;所有文件 (*)")
        if not path:
            return
        try:
            workflow = read_workflow(path)
            settings = settings_from_workflow(address, workflow, media=self.media,
                                              auth=self._form_auth() or embedded)
        except (ConfigError, ImageGenerationError) as exc:
            self.import_button.show()
            self.status.set_state("warn" if isinstance(exc, WorkflowUnavailable) else "fail", str(exc))
            return
        previous = self._settings
        self._settings = deepcopy(settings)
        if not self.save():
            self._settings = previous
            self._refresh_summary()
            self.import_button.show()
            return
        self._workflow_missing_at = ""
        self._set_tone("idle", "已保存工作流")
        self.import_button.hide()
        self.status.set_state(
            "ok", f"工作流已导入并保存，可以直接让 Agent 生成{self.media_label}了。")
        self._settle_layout()

    def auto_configure(self):
        if self._discovery is not None or self.backend.currentData() != "comfyui":
            return
        existing = None
        try:
            configuration = self.configuration()["comfyui"]
            if configuration["base_url"] == self._settings.get("base_url", "").rstrip("/"):
                existing = configuration
        except ConfigError:
            pass
        address, embedded = split_credentials(self.server.text().strip())
        self.auto_button.setEnabled(False)
        self.auto_button.setText("连接中…")
        self._set_tone("warn", "连接中")
        self.status.setText("正在连接并自动配置…")
        self._discovery_revision = self._revision
        self._discovery = thread = WorkflowDiscovery(
            address, self.media, existing=existing, auth=self._form_auth() or embedded)
        thread.settings_ready.connect(self._discovery_result)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @Slot(object, str, str)
    def _discovery_result(self, settings, message, kind):
        thread = self._discovery
        self._discovery = None
        self.auto_button.setEnabled(True)
        self.auto_button.setText("连接并保存")
        if (thread is None or self._discovery_revision != self._revision
                or thread.address != self.server.text().strip()
                or self.backend.currentData() != "comfyui"):
            self._refresh_summary()
            self.status.setText("设置已变更，未应用自动配置结果。请重新连接。")
            return
        if settings is None:
            # 结论绑定在地址上，随后的「改认证」不该把这个结论清掉。
            self._workflow_missing_at = thread.address if kind == "workflow" else ""
            self._refresh_summary()
            if kind == "workflow":
                # 服务是通的，只是没有可复用的工作流。报「连接失败」会把人推去查
                # 防火墙和端口，而他要做的只是导一张工作流进来。
                self.status.set_state("warn", message)
            else:
                self._set_tone("fail", "连接失败")
                self.status.set_state("fail", message)
            self._settle_layout()
            return
        self._workflow_missing_at = ""
        self.import_button.hide()
        previous = self._settings
        self._settings = deepcopy(settings)
        revision = self._revision
        if self.save():
            self._set_tone("ok", "已连接")
            self.status.setText("已连接并自动保存配置，可以直接让 Agent 生成" + self.media_label + "。")
        elif self._revision == revision:
            # A save conflict may already have reloaded a newer configuration.
            self._settings = previous
            self._refresh_summary()
        else:
            self._refresh_summary()
            self.status.setText("设置已变更，未应用自动配置结果。请重新连接。")

    def check_connection(self):
        if self._probe is not None:
            return
        address, embedded = split_credentials(self.server.text().strip())
        if not address:
            self._refresh_summary()
            self.status.setText("请先填写 ComfyUI 服务地址。")
            return
        self.ping_button.setEnabled(False)
        self._set_tone("warn", "测试中")
        self._probe_revision = self._revision
        self._probe = thread = LatencyProbe(address, self._form_auth() or embedded)
        thread.result.connect(self._probe_result)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @Slot(bool, str, int)
    def _probe_result(self, ok, message, milliseconds):
        thread = self._probe
        self._probe = None
        self.ping_button.setEnabled(True)
        if (thread is None or self._probe_revision != self._revision
                or thread.address != self.server.text().strip()
                or self.backend.currentData() != "comfyui"):
            self._refresh_summary()
            return
        if ok:
            self.latency.setText(f"({milliseconds}ms)")
            self._set_tone("ok", "已连接")
            self.status.set_state("ok", message)
        else:
            self.latency.setText("")
            self._refresh_summary()
            self._set_tone("fail", "连接失败")
            self.status.set_state("fail", message)
