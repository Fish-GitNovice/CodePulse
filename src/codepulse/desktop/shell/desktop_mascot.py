"""桌面伙伴「大肥鱼」：进入界面时的入场动画 + 眨眼 + 随机小动作。

形象取自仓库里已有的 `assets/model-logos/deepseek.svg`——那条蓝色胖鲸鱼
（网上俗称"蓝色大肥鱼"）。这里不引入任何新位图：鲸鱼本体是矢量描边，
用主题色做渐变填充；眼睛、腮红、气泡、动作全部由 QPainter 现画，
所以任意 DPI 都清晰，切主题也不用换素材。

三条设计原则（对应"不要闪、不要错乱"）：

* **颜色只在 paintEvent 里取**。`theme.token_color()` / `theme.is_dark()`
  每次绘制现读，主题切换后 `refresh_widgets()` 触发一次重绘就同步，
  不存在"缓存的旧颜色"。唯一的缓存是着色后的鲸鱼位图，键里带主题档位。
* **一个动作播完才排下一个**。状态机同一时刻只有一个身体动作 + 一个眨眼
  叠加，不会出现两个动画抢同一组变换导致抖动。
* **不画背景、不抢鼠标**。控件本身透明、`WA_TransparentForMouseEvents`，
  只画鲸鱼和气泡，父控件内容原样透出来；空闲时定时器停掉，不空转。

动作池刻意做成"轻、短、不重复"：眨眼 160ms，其余 420~900ms，两次之间
随机停 3~6 秒，且**不会连续播同一个**（`_pick` 里排除上一个）。
"""
from __future__ import annotations

import math
import random
from pathlib import Path

from codepulse.desktop import ASSETS

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px

WHALE_SVG = ASSETS / "model-logos" / "deepseek.svg"

# 鲸鱼眼睛在字形外框里的归一化位置：取自 SVG 里那个圆形孔洞（512px 渲染下
# 孔洞圆心 (273, 247)，字形框 16..496）。两只眼睛在它左右拉开，做成 Q 版。
# 间距要留够：太近的话闭眼时两道弧线会连成一撇胡子（早期版本就是这样）。
# 右眼刻意落在鲸鱼自带的那个透明"水滴眼窝"正中，把孔洞整个盖住。
EYE_LEFT = (0.450, 0.462)
EYE_RIGHT = (0.602, 0.478)
EYE_RADIUS = 0.076
# 眼睛底下先垫一层身体色，盖掉字形自带的透明孔洞（不然深色主题下会透出
# 画布色，看着像眼眶发黑）。
EYE_BACKING = 1.24

# 动作时长（毫秒）。眨眼短、身体动作中等——节奏比启动动画轻得多。
BLINK_MS = 160
MOTIONS = {
    "bob": 760,       # 上下轻轻浮一下
    "wiggle": 620,    # 左右摆尾
    "hop": 520,       # 小跳
    "squash": 420,    # 压扁回弹
    "bubble": 900,    # 吐个泡泡
    "peek": 700,      # 歪头看一眼
}
IDLE_GAP_MS = (3200, 6200)
BLINK_GAP_MS = (2600, 5400)
ENTER_MS = 900
# 画布/内容比：小跳、摆尾、歪头都会把鲸鱼推出内容框，画布留 1.5 倍才不会
# 在控件边缘被裁掉（裁掉的尾巴看着像画坏了）。`fit_side()` 靠它反推尺寸。
CANVAS_RATIO = 1.5
MIN_SIDE = 48
MAX_SIDE = 96
# 伙伴贴窗口左下角时留的边距。
CORNER_MARGIN = 14


def _ease_out_cubic(t: float) -> float:
    return 1 - (1 - t) ** 3


def _ease_in_out(t: float) -> float:
    return 4 * t ** 3 if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def fit_side(gap: int) -> int:
    """给定角落里的可用宽度，返回最大的鲸鱼尺寸；放不下返回 0。

    画布是 `side*CANVAS_RATIO` 见方，鲸鱼本体居中占 `side`——所以本体右缘
    在画布左缘往右 `(CANVAS_RATIO+1)/2*side` 处。窗口窄的时候按这个反推，
    比"整块画布都得塞进去"能多挤出 25% 的尺寸。
    """
    usable = max(0, gap - CORNER_MARGIN)
    side = int(usable / ((CANVAS_RATIO + 1) / 2))
    if side < MIN_SIDE:
        return 0
    return min(side, MAX_SIDE)


def _palette() -> dict[str, QColor]:
    """按当前主题档位取色。深色档用亮一档的蓝，浅色档压深，保证对比度。"""
    if theme.is_dark():
        return {
            "top": QColor("#7f9bff"),
            "bottom": QColor("#3a58e0"),
            "eye": QColor("#0b0d14"),
            "sclera": QColor("#f4f7ff"),
            "blush": QColor(255, 138, 158, 150),
            "bubble": QColor(228, 240, 255, 210),
        }
    return {
        "top": QColor("#4a72ff"),
        "bottom": QColor("#2340c0"),
        "eye": QColor("#0a0c12"),
        "sclera": QColor("#ffffff"),
        "blush": QColor(255, 120, 145, 120),
        "bubble": QColor(110, 150, 255, 220),
    }


class MascotView(QWidget):
    """左下角的鲸鱼伙伴。透明、不吃鼠标、空闲不耗 CPU。"""

    def __init__(self, parent=None, *, size: int | None = None, seed: int | None = None):
        super().__init__(parent)
        self._side = size or ui_px(96)
        # 画布比内容大一圈：小跳、摆尾这些动作会把鲸鱼推出内容框，留出余量
        # 才不会在控件边缘被裁掉（裁掉的尾巴看起来像画坏了）。
        self._canvas = int(round(self._side * CANVAS_RATIO))
        self.setFixedSize(self._canvas, self._canvas)
        # 伙伴是装饰：鼠标事件穿透到下面的对话区，不挡选择、不挡滚动。
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._renderer = QSvgRenderer(str(WHALE_SVG)) if WHALE_SVG.exists() else None
        self._glyph = QImage()
        self._glyph_key: tuple | None = None

        self._clock = QElapsedTimer()
        self._clock.start()
        self._motion: tuple[str, int] | None = None   # (名字, 起始 ms)
        self._blink_start: int | None = None
        self._bubbles: list[list[float]] = []
        self._pose = {"dx": 0.0, "dy": 0.0, "rot": 0.0, "sx": 1.0, "sy": 1.0, "alpha": 1.0}
        self._eye_open = 1.0
        self._last_motion: str | None = None
        self._entered = False

        self._rng = random.Random(seed)
        self._ticker = QTimer(self)
        self._ticker.setInterval(16)
        self._ticker.timeout.connect(self._tick)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.timeout.connect(self._idle_motion)
        self._blink = QTimer(self)
        self._blink.setSingleShot(True)
        self._blink.timeout.connect(self.blink)

    # ---- 对外接口 -----------------------------------------------------

    def set_side(self, side: int) -> None:
        """改尺寸（窗口宽度变了）。着色位图按尺寸缓存，改了要重画。"""
        side = max(1, int(side))
        if side == self._side:
            return
        self._side = side
        self._canvas = int(round(side * CANVAS_RATIO))
        self.setFixedSize(self._canvas, self._canvas)
        self.update()

    @property
    def side(self) -> int:
        return self._side

    def enter(self) -> None:
        """进入界面时的入场：从左侧游进来，落定后眨一下眼。

        只在窗口第一次显示时调；重复调用会被忽略，免得切会话又游一遍。
        """
        if self._entered:
            return
        self._entered = True
        self.play("enter")
        QTimer.singleShot(ENTER_MS + 260, self, self.blink)
        self._schedule_idle()

    def play(self, name: str) -> None:
        """播一个身体动作（同名动作会重头播）。"""
        if name == "enter":
            self._motion = ("enter", self._clock.elapsed())
            self._eye_open = 0.0
        elif name in MOTIONS:
            self._motion = (name, self._clock.elapsed())
            self._last_motion = name
        else:
            raise ValueError(f"未知动作 {name!r}")
        self._ticker.start()
        self.update()

    def blink(self) -> None:
        """眨眼：单独一层，不和身体动作互斥（走路时也会眨）。"""
        self._blink_start = self._clock.elapsed()
        self._ticker.start()
        self._blink_timer_restart()
        self.update()

    def pause(self) -> None:
        """窗口隐藏/最小化时停掉所有定时器。"""
        self._ticker.stop()
        self._idle.stop()
        self._blink.stop()

    def resume(self) -> None:
        """窗口重新出现：不重播入场，只把空闲调度接上。"""
        if self._entered:
            self._schedule_idle()

    @property
    def active_motion(self) -> str | None:
        return self._motion[0] if self._motion else None

    @property
    def eye_open(self) -> float:
        return self._eye_open

    # ---- 调度 ---------------------------------------------------------

    def _schedule_idle(self) -> None:
        if not self.isVisible():
            return
        self._idle.start(self._rng.randint(*IDLE_GAP_MS))

    def _blink_timer_restart(self) -> None:
        if not self.isVisible():
            return
        self._blink.start(self._rng.randint(*BLINK_GAP_MS))

    def _idle_motion(self) -> None:
        if self._motion is None:
            self.play(self._pick())
        self._schedule_idle()

    def _pick(self) -> str:
        """随机挑一个动作，**排除上一个**——连着两次同一个动作很出戏。"""
        pool = [name for name in MOTIONS if name != self._last_motion]
        return self._rng.choice(pool)

    # ---- 心跳 ---------------------------------------------------------

    def _tick(self) -> None:
        now = self._clock.elapsed()
        busy = False

        if self._motion is not None:
            name, started = self._motion
            duration = ENTER_MS if name == "enter" else MOTIONS[name]
            t = min(1.0, (now - started) / duration)
            self._pose = self._pose_for(name, t)
            if name == "enter":
                self._eye_open = 0.0 if t < 0.75 else (t - 0.75) / 0.25
            if name == "bubble" and not self._bubbles:
                # 三颗泡泡错开起跳（负进度=还没冒出来），升起来才有先后感。
                self._bubbles = [[-0.30, 0.82], [-0.14, 1.0], [0.02, 1.15]]
            if t >= 1.0:
                self._motion = None
                if name != "enter":
                    self._pose = self._pose_for("rest", 0.0)
            else:
                busy = True

        if self._blink_start is not None:
            t = (now - self._blink_start) / BLINK_MS
            if t >= 1.0:
                self._blink_start = None
            else:
                # 0→1 闭眼，1→0 睁眼，用 cos 做柔和的闭合曲线。
                self._eye_open = abs(math.cos(math.pi * t))
                busy = True

        if self._bubbles:
            self._bubbles = [[t + 0.02, a] for t, a in self._bubbles if t + 0.02 < 1.0]
            busy = True

        if not busy and self._motion is None:
            self._ticker.stop()
        self.update()

    def _pose_for(self, name: str, t: float) -> dict[str, float]:
        rest = {"dx": 0.0, "dy": 0.0, "rot": 0.0, "sx": 1.0, "sy": 1.0, "alpha": 1.0}
        if name == "rest":
            return rest
        if name == "enter":
            ease = _ease_out_cubic(t)
            rest["dx"] = -self._side * 1.2 * (1 - ease)
            rest["alpha"] = ease
            rest["rot"] = -10 * (1 - ease)
            rest["dy"] = 6 * math.sin(math.pi * ease)
            return rest
        if name == "bob":
            rest["dy"] = -self._side * 0.10 * math.sin(math.pi * t)
            return rest
        if name == "wiggle":
            rest["rot"] = 5 * math.sin(2 * math.pi * t) * (1 - t * 0.3)
            return rest
        if name == "hop":
            rest["dy"] = -self._side * 0.18 * math.sin(math.pi * t)
            rest["sy"] = 1 - 0.08 * math.sin(math.pi * t)
            rest["sx"] = 1 + 0.06 * math.sin(math.pi * t)
            return rest
        if name == "squash":
            squash = math.sin(math.pi * t)
            rest["sy"] = 1 - 0.14 * squash
            rest["sx"] = 1 + 0.10 * squash
            rest["dy"] = self._side * 0.03 * squash
            return rest
        if name == "peek":
            ease = _ease_in_out(t)
            rest["rot"] = -7 * math.sin(math.pi * ease)
            rest["dx"] = -self._side * 0.05 * math.sin(math.pi * ease)
            return rest
        return rest

    # ---- 绘制 ---------------------------------------------------------

    def _ensure_glyph(self) -> None:
        """按 (尺寸, 主题档位) 缓存着色后的鲸鱼位图。主题一变键就变，自动重建。"""
        dark = theme.is_dark()
        key = (self._side, self.devicePixelRatioF(), dark)
        if key == self._glyph_key and not self._glyph.isNull():
            return
        self._glyph_key = key
        if self._renderer is None or not self._renderer.isValid():
            self._glyph = QImage()
            return
        ratio = self.devicePixelRatioF()
        pixels = max(1, int(round(self._side * ratio)))
        image = QImage(pixels, pixels, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # 字形只占 24×24 视口的一部分（左右各留 ~4% 空白），按视口整块渲染，
        # 眼睛位置才能用同一套归一化坐标算。
        self._renderer.render(painter, QRectF(0, 0, pixels, pixels))
        colors = _palette()
        gradient = QLinearGradient(0, 0, 0, pixels)
        gradient.setColorAt(0.0, colors["top"])
        gradient.setColorAt(1.0, colors["bottom"])
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(image.rect(), gradient)
        painter.end()
        image.setDevicePixelRatio(ratio)
        self._glyph = image

    def paintEvent(self, event):
        if self._renderer is None:
            return
        self._ensure_glyph()
        if self._glyph.isNull():
            return
        colors = _palette()
        pose = self._pose
        side = self._side
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setOpacity(pose["alpha"])
            painter.translate(self._canvas / 2 + pose["dx"], self._canvas / 2 + pose["dy"])
            painter.rotate(pose["rot"])
            painter.scale(pose["sx"], pose["sy"])
            painter.translate(-side / 2, -side / 2)

            painter.drawImage(QRectF(0, 0, side, side), self._glyph)
            self._paint_face(painter, colors, side)
            self._paint_bubbles(painter, colors, side)

    def _paint_face(self, painter: QPainter, colors: dict[str, QColor], side: float) -> None:
        radius = side * EYE_RADIUS
        backing = radius * EYE_BACKING
        openness = max(0.0, min(1.0, self._eye_open))
        # 垫底用**和鲸鱼本体同一个竖渐变**（不是取某个点的平均色）：渐变一模
        # 一样，铺上去除了盖住透明孔洞之外完全看不出来。
        body = QLinearGradient(0, 0, 0, side)
        body.setColorAt(0.0, colors["top"])
        body.setColorAt(1.0, colors["bottom"])
        for cx, cy in (EYE_LEFT, EYE_RIGHT):
            x = cx * side
            y = cy * side
            # 盖掉字形自带的透明孔洞（不然深色主题下会透出画布色，像眼眶发黑）。
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(body)
            painter.drawEllipse(QPointF(x, y), backing, backing)
            if openness > 0.18:
                # 睁眼：白眼球 + 深色瞳孔 + 一点高光，Q 版但不用位图。
                eye = QRectF(x - radius, y - radius * openness, radius * 2, radius * 2 * openness)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(colors["sclera"])
                painter.drawEllipse(eye)
                pupil = radius * 0.52
                painter.setBrush(colors["eye"])
                painter.drawEllipse(QPointF(x, y), pupil, pupil * max(0.35, openness))
                painter.setBrush(QColor(255, 255, 255, 200))
                painter.drawEllipse(QPointF(x - pupil * 0.32, y - pupil * 0.38),
                                    pupil * 0.28, pupil * 0.28)
            else:
                # 闭眼：一道向上的弧线，比"压扁成一条线"更像在笑。
                # 弧宽只取 1.7 倍半径，两只眼睛各画各的，不会连成一撇。
                pen = QPen(colors["eye"], max(1.6, radius * 0.28))
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                path = QRectF(x - radius * 0.85, y - radius * 0.42, radius * 1.7, radius * 0.84)
                painter.drawArc(path, 200 * 16, 140 * 16)

        # 腮红：两小团，透明度低，深色档也不会发脏。位置压在眼睛正下方一点点，
        # 太低会落到白肚皮的透明孔上，一半粉一半黑，看着像糊了一块。
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(colors["blush"])
        for cx, cy in (EYE_LEFT, EYE_RIGHT):
            painter.drawEllipse(QPointF(cx * side, cy * side + radius * 1.42),
                                radius * 0.60, radius * 0.32)

    def _body_color_at(self, y_norm: float) -> QColor:
        """鲸鱼身体竖渐变在 y_norm 处的颜色（调色板自检/测试用）。"""
        colors = _palette()
        t = max(0.0, min(1.0, y_norm))
        top, bottom = colors["top"], colors["bottom"]
        return QColor(
            round(top.red() + (bottom.red() - top.red()) * t),
            round(top.green() + (bottom.green() - top.green()) * t),
            round(top.blue() + (bottom.blue() - top.blue()) * t),
        )

    def _paint_bubbles(self, painter: QPainter, colors: dict[str, QColor], side: float) -> None:
        """从头顶冒泡泡。

        起点刻意选在**头顶偏左**（鲸鱼朝左，这里既压不到眼睛也压不到白肚皮，
        早先从左下方冒的那版会被误读成"多了一只眼睛"）。终点还在画布余量里，
        所以泡泡飘出内容框也不会被裁掉。
        """
        if not self._bubbles:
            return
        for progress, scale in self._bubbles:
            if progress <= 0.0:
                continue
            fade = 1 - progress
            color = QColor(colors["bubble"])
            color.setAlphaF(color.alphaF() * fade)
            pen = QPen(QColor(color.red(), color.green(), color.blue(), int(color.alpha() * 0.95)),
                       max(1.0, side * 0.011))
            painter.setPen(pen)
            painter.setBrush(QColor(color.red(), color.green(), color.blue(),
                                    int(color.alpha() * 0.30)))
            x = side * (0.30 - 0.15 * progress + 0.035 * math.sin(progress * 6.4 + scale * 5.0))
            y = side * (0.15 - 0.34 * progress)
            r = side * (0.026 + 0.028 * progress) * scale
            painter.drawEllipse(QPointF(x, y), r, r)

    # ---- 生命周期 -----------------------------------------------------

    def showEvent(self, event):
        super().showEvent(event)
        # 第一次真正上屏（父窗口也显示了）才游进来；之后显隐只接回空闲调度，
        # 免得每切一次会话又游一遍。
        if self._entered:
            self.resume()
        else:
            self.enter()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.pause()

    def closeEvent(self, event):
        self.pause()
        super().closeEvent(event)


__all__ = ["MascotView", "MOTIONS", "BLINK_MS", "ENTER_MS"]
