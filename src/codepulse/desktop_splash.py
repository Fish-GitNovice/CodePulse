"""CodePulse 启动画面（splash screen）。

主窗口构造实测约 1.3 s、加上导入约 1.85 s，此前这段时间要么是黑窗口、
要么是"点了没反应"。这里在 ``QApplication`` 就绪后立刻显示一张极简启动卡，
主窗口构建完成再淡出切换。

**设计基调：极简。** 整张卡只有三样东西——

  · 一枚居中的品牌徽标（C 环 + 心电脉冲，纯矢量）
  · 徽标下方一行细进度条（唯一的动态元素）
  · 进度条下一行极小的状态文字

不做徽标/文字交替的两幕动画，不放标语、不放背景波形。理由：启动画面
用户只会看一两秒，元素越多越显得吵；徽标自己就足够传达"这是 CodePulse"。

设计约束：

* **不依赖主窗口**。只用到 Qt 基础件与 ``desktop_typography`` /
  ``desktop_theme`` 的取色，能在 ``SilverDesktopApp(...)`` 之前安全构造。
* **只在自己的线程里推进**。进度条走 ``QTimer``，构建主窗口那段是同步
  阻塞的，所以进度是"节拍式"前进而不是真进度——目的是让等待有反馈，
  不是精确测量。
* **淡出后再露出主窗口**。``finish()`` 先做透明度动画，期间主窗口保持
  隐藏；动画结束才 ``show()`` 并自毁，避免两个窗口同时可见的突兀感。
* **全程矢量**。徽标是 SVG，按窗口尺寸实时缩放渲染，任何 DPI /
  分辨率下都清晰（不做位图预缩放）。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import (
    QByteArray, QEasingCurve, QPropertyAnimation, QRectF, Qt, QTimer,
)
from PySide6.QtGui import (
    QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

from . import desktop_typography as typography
from .font_catalog import FONT_FAMILY, FONT_STACK


ASSETS = Path(__file__).parent / "assets"

# —— 品牌色（取自品牌图）——
BRAND_CYAN = QColor(0x29, 0xC2, 0xF5)
BRAND_BLUE = QColor(0x2F, 0x6D, 0xF6)
BRAND_INDIGO = QColor(0x3D, 0x3F, 0xF0)
BRAND_VIOLET = QColor(0x5B, 0x2B, 0xF0)
SLOGAN_GREY = QColor(0x7C, 0x86, 0x9C)
BG_TOP = QColor(0xF7, 0xFA, 0xFD)
BG_MID = QColor(0xEE, 0xF4, 0xFC)
BG_BOT = QColor(0xE6, 0xEE, 0xFB)

# —— 深色档变体：保留品牌渐变，只把底与文字换成深色 ——
DARK_BG_TOP = QColor(0x14, 0x18, 0x22)
DARK_BG_BOT = QColor(0x1B, 0x22, 0x31)
DARK_SLOGAN = QColor(0x8C, 0x97, 0xAD)


class SplashScreen(QWidget):
    """极简启动卡：居中徽标 + 细进度条 + 状态文字。"""

    WIDTH = 420
    HEIGHT = 300
    RADIUS = 22

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.SplashScreen
        )
        # 圆角外要透明，必须有 alpha 的分层窗口
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(self.WIDTH, self.HEIGHT)

        self._progress = 0.0          # 0..1
        self._target = 0.0            # 目标值，节拍式逼近
        self._message = "正在启动…"
        self._elapsed_ticks = 0

        # 徽标淡入（只做一次：0 → 1，不做让位）
        self._logo_ms = 0
        self._logo_in_ms = 260        # 淡入时长

        self._mark = self._load_svg("brand-mark.svg")

        self._timer = QTimer(self)
        self._timer.setInterval(28)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(300)
        self._fade.setEasingCurve(QEasingCurve.InCubic)
        self._fade_reveal_connected = False

        self._center_on_screen()

    # ---- 对外接口 ----------------------------------------------------

    def set_message(self, text: str) -> None:
        self._message = text
        self.update()

    def bump(self, to: float, message: str | None = None) -> None:
        """把进度目标推到 ``to``（0..1）；实际位置由定时器平滑跟随。"""
        self._target = max(self._target, min(1.0, to))
        if message is not None:
            self._message = message

    def finish(self, window, *, minimum_ms: int = 900) -> None:
        """主窗口已就绪：补齐进度 → 淡出 → 显示主窗口。

        ``minimum_ms`` 保证 splash 至少露脸这么久，免得快机器上一闪而过
        （反而更难受）。
        """
        self.bump(1.0, "就绪")
        self._window = window
        elapsed = self._timer.interval() * self._elapsed_ticks
        delay = max(200, minimum_ms - elapsed)
        QTimer.singleShot(delay, self, self._fade_out)

    # ---- 资源 --------------------------------------------------------

    @staticmethod
    def _load_svg(name: str) -> QSvgRenderer | None:
        path = ASSETS / name
        if not path.exists():
            return None
        renderer = QSvgRenderer(QByteArray(path.read_bytes()))
        return renderer if renderer.isValid() else None

    # ---- 绘制 --------------------------------------------------------

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        w, h = self.width(), self.height()
        self._paint_card(p, w, h)
        self._paint_logo(p, w, h)
        self._paint_progress(p, w, h)
        p.end()

    def _is_dark(self) -> bool:
        """按全局主题档位判定（desktop_theme.set_theme 会同步 typography）。

        启动画面跟随用户已保存的主题：浅色档用品牌图那套浅蓝白，深色档用
        协调的深色底——避免深色用户被一张大白卡刺到眼。
        """
        return typography.INK == typography.DARK_INK

    def _paint_card(self, p: QPainter, w: int, h: int):
        """圆角卡 + 顶部柔光。浅色档走品牌图的浅蓝白，深色档走深色变体。"""
        dark = self._is_dark()
        rect = QRectF(0.5, 0.5, w - 1, h - 1)
        path = QPainterPath()
        path.addRoundedRect(rect, self.RADIUS, self.RADIUS)

        grad = QLinearGradient(0, 0, w * 0.35, h)
        if dark:
            grad.setColorAt(0.0, DARK_BG_TOP)
            grad.setColorAt(1.0, DARK_BG_BOT)
        else:
            grad.setColorAt(0.0, BG_TOP)
            grad.setColorAt(0.46, BG_MID)
            grad.setColorAt(1.0, BG_BOT)
        p.fillPath(path, grad)

        # 顶部中央柔光：浅色档是白光，深色档是极淡的品牌蓝
        p.save()
        p.setClipPath(path)
        glow = QLinearGradient(0, 0, 0, h * 0.55)
        if dark:
            glow.setColorAt(0.0, QColor(80, 130, 220, 30))
            glow.setColorAt(1.0, QColor(80, 130, 220, 0))
        else:
            glow.setColorAt(0.0, QColor(255, 255, 255, 235))
            glow.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(QRectF(0, 0, w, h * 0.55), glow)
        p.restore()

        # 极细描边，让卡片从背景里"起"一点
        p.setPen(QPen(
            QColor(255, 255, 255, 22) if dark else QColor(28, 45, 90, 16),
            1.0,
        ))
        p.drawPath(path)

    def _paint_logo(self, p: QPainter, w: int, h: int):
        """居中品牌徽标：唯一的主体，淡入后定住不动。"""
        if self._mark is None:
            return
        alpha = self._logo_alpha()
        if alpha <= 0.004:
            return
        size = 112.0
        cx = w / 2.0
        cy = h / 2.0 - 26
        p.save()
        p.setOpacity(alpha)
        self._mark.render(p, QRectF(cx - size / 2, cy - size / 2, size, size))
        p.restore()

    def _paint_progress(self, p: QPainter, w: int, h: int):
        """底部细进度条 + 状态文字。"""
        left, right = 64.0, 64.0
        bar_y = h - 74.0
        bar_w = w - left - right
        bar_h = 3.0

        track = QPainterPath()
        track.addRoundedRect(QRectF(left, bar_y, bar_w, bar_h), bar_h / 2, bar_h / 2)
        p.fillPath(track, QColor(255, 255, 255, 30) if self._is_dark()
                   else QColor(46, 78, 140, 24))

        fill_w = max(bar_h, bar_w * self._progress)
        fill = QPainterPath()
        fill.addRoundedRect(QRectF(left, bar_y, fill_w, bar_h), bar_h / 2, bar_h / 2)
        grad = QLinearGradient(left, bar_y, left + bar_w, bar_y)
        grad.setColorAt(0.0, BRAND_CYAN)
        grad.setColorAt(0.55, BRAND_BLUE)
        grad.setColorAt(1.0, BRAND_VIOLET)
        p.fillPath(fill, grad)

        # 状态文字放在进度条下方，居中、极小
        mf = QFont(FONT_FAMILY)
        mf.setFamilies(list(FONT_STACK))
        mf.setPixelSize(12)
        mf.setWeight(QFont.Medium)
        p.setFont(mf)
        p.setPen(DARK_SLOGAN if self._is_dark() else SLOGAN_GREY)
        p.drawText(QRectF(0, bar_y + 14, w, 20),
                   Qt.AlignHCenter | Qt.AlignVCenter, self._message)

    # ---- 动画 --------------------------------------------------------

    def _logo_alpha(self) -> float:
        """徽标淡入：0 → 1，然后一直保持。不做让位，避免画面元素交替。"""
        t = self._logo_ms
        if t <= 0:
            return 0.0
        if t >= self._logo_in_ms:
            return 1.0
        return t / self._logo_in_ms

    def _tick(self):
        self._elapsed_ticks += 1
        if self._logo_ms < self._logo_in_ms:
            self._logo_ms = min(self._logo_in_ms,
                                self._logo_ms + self._timer.interval())

        # 向目标缓动靠近；未设目标时按"慢爬"制造持续反馈
        if self._target <= 0.0:
            goal = min(0.85, self._progress + 0.006)
        else:
            goal = self._target
        self._progress += (goal - self._progress) * 0.18
        if self._progress > 0.995 and self._target >= 1.0:
            self._progress = 1.0
        self.update()

    def _fade_out(self):
        self._fade.stop()
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        # finished 只在首次启动淡出时接一次；重复调用（理论上不会）不应重复连。
        if not self._fade_reveal_connected:
            self._fade.finished.connect(self._reveal)
            self._fade_reveal_connected = True
        self._fade.start()

    def _reveal(self):
        window = getattr(self, "_window", None)
        self._timer.stop()
        if window is not None:
            window.show()
            window.input.setFocus()
        self.close()

    def _center_on_screen(self):
        from PySide6.QtGui import QGuiApplication

        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.move(
            geo.center().x() - self.width() // 2,
            geo.center().y() - self.height() // 2,
        )


__all__ = ["SplashScreen"]
