"""CodePulse 启动动画（splash screen）— 「艺廊浮雕 · 进度与动效 1:1 精准同步」。

专为精雕切缝立方体打造的 60fps 原生矢量动效（360 × 320，圆角 28px）：
  · 高性能底板缓存：三段雪花石膏/黑曜石材质、顶置漫射柔光与双倒角玻璃细边
    按 (主题, 尺寸, DPR) 离屏缓存为 HiDPI QPixmap，每帧仅重绘轻量的三面矢量
    路径与 1.5px 丝线，配合 PreciseTimer + QElapsedTimer 真实时间步进，彻底
    消除 Windows 分层窗口重绘卡顿；
  · 1:1 单一主时间轴（progress 0.0 → 1.0 统领全局）：
      - 0.00 → 0.48：三面沿各自 30° 等轴方向丝滑聚拢、精准锁合；
      - 0.45 → 0.86：锁合瞬间切缝丝绸流光点亮掠过，顶面同步泛起柔光；
      - 0.48 → 0.98：主/次两重同构等轴六边形光韵层叠舒展并消散于柔雾；
      - 1.00 定格 ：丝线抵达 100% 的同一毫秒，所有光韵完全收束归于静谧，
                     短暂停驻后丝滑淡出衔接主窗口——进度与动画严丝合缝。
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sys
import threading

from codepulse.desktop import ASSETS

from PySide6.QtCore import (
    QByteArray, QEasingCurve, QElapsedTimer, QObject, QPointF, QProcess,
    QProcessEnvironment, QPropertyAnimation, QRectF, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap,
    QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.theme import desktop_typography as typography


# —— 温润雪花石膏（浅色）与阳极氧化黑曜石（深色）双主题色阶 ——
LIGHT_BG_TOP = QColor(0xFD, 0xFD, 0xFC)
LIGHT_BG_MID = QColor(0xF6, 0xF5, 0xF2)
LIGHT_BG_BOT = QColor(0xEE, 0xED, 0xE9)
LIGHT_INK = QColor(0x1C, 0x1C, 0x22)
LIGHT_SUB = QColor(0x84, 0x83, 0x8A)
SLOGAN_GREY = QColor(0x84, 0x83, 0x8A)

DARK_BG_TOP = QColor(0x19, 0x19, 0x1E)
DARK_BG_MID = QColor(0x10, 0x10, 0x14)
DARK_BG_BOT = QColor(0x09, 0x09, 0x0B)
DARK_INK = QColor(0xF4, 0xF4, 0xF7)
DARK_SUB = QColor(0x7E, 0x7E, 0x8A)
DARK_SLOGAN = QColor(0x7E, 0x7E, 0x8A)

# 兼容常量导出
BG_TOP = LIGHT_BG_TOP
BG_MID = LIGHT_BG_MID
BG_BOT = LIGHT_BG_BOT


def _clamp01(x: float) -> float:
    return 0.0 if x <= 0.0 else (1.0 if x >= 1.0 else x)


def _ease_out_cubic(t: float) -> float:
    t = _clamp01(t)
    return 1.0 - (1.0 - t) ** 3


def _ease_out_quint(t: float) -> float:
    """高奢动效核心曲线：极丝滑的长尾减速，落点如丝绸般精准无回弹。"""
    t = _clamp01(t)
    return 1.0 - (1.0 - t) ** 5


def _ease_in_out_sine(t: float) -> float:
    t = _clamp01(t)
    return 0.5 - 0.5 * math.cos(math.pi * t)


def _rounded_iso_hex(cx: float, cy: float, radius: float, corner: float) -> QPainterPath:
    """构造与切缝立方体同构的 30° 精密微圆角等轴六边形轮廓路径。"""
    pts: list[QPointF] = []
    for k in range(6):
        ang = math.radians(-90.0 + k * 60.0)
        pts.append(QPointF(cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    path = QPainterPath()
    for i in range(6):
        prev_p = pts[(i - 1) % 6]
        curr_p = pts[i]
        next_p = pts[(i + 1) % 6]
        v1 = prev_p - curr_p
        v2 = next_p - curr_p
        l1 = math.hypot(v1.x(), v1.y()) or 1.0
        l2 = math.hypot(v2.x(), v2.y()) or 1.0
        c = min(corner, l1 * 0.35, l2 * 0.35)
        p1 = QPointF(curr_p.x() + v1.x() / l1 * c, curr_p.y() + v1.y() / l1 * c)
        p2 = QPointF(curr_p.x() + v2.x() / l2 * c, curr_p.y() + v2.y() / l2 * c)
        if i == 0:
            path.moveTo(p1)
        else:
            path.lineTo(p1)
        path.quadTo(curr_p, p2)
    path.closeSubpath()
    return path


def _trace_subpath(path: QPainterPath, fraction: float) -> QPainterPath:
    """按路径弧长比例截取 0..fraction 的平滑子路径，用于精准激光勾勒入场。"""
    f = _clamp01(fraction)
    if f <= 0.001:
        return QPainterPath()
    if f >= 0.999:
        return path
    steps = max(12, round(48 * f))
    sub = QPainterPath()
    for i in range(steps + 1):
        pt = path.pointAtPercent(f * (i / steps))
        if i == 0:
            sub.moveTo(pt)
        else:
            sub.lineTo(pt)
    return sub


def _build_wireframe_halves() -> tuple[QPainterPath, QPainterPath, QPainterPath]:
    """构建自顶角对称向下勾勒的左/右等轴轮廓路径与中轴微棱（200 × 200 坐标系）。"""
    # 左半轮廓：T(100,28) -> UL(37.65,64) -> LL(37.65,136) -> B(100,171)
    left_wire = QPainterPath()
    left_wire.moveTo(100.00, 28.60)
    left_wire.lineTo(41.55, 61.75)
    left_wire.quadTo(37.65, 64.00, 37.65, 68.50)
    left_wire.lineTo(37.65, 129.50)
    left_wire.quadTo(37.65, 136.00, 43.28, 139.25)
    left_wire.lineTo(95.60, 169.40)
    left_wire.quadTo(98.10, 170.85, 100.00, 170.85)

    # 右半轮廓：T(100,28) -> UR(162.35,64) -> 折入切缝上沿至 C(100,100) / 右下沿至 B(100,171)
    right_wire = QPainterPath()
    right_wire.moveTo(100.00, 28.60)
    right_wire.lineTo(158.45, 61.75)
    right_wire.quadTo(162.35, 64.00, 162.35, 68.50)
    right_wire.lineTo(162.35, 129.50)
    right_wire.quadTo(162.35, 136.00, 156.72, 139.25)
    right_wire.lineTo(104.40, 169.40)
    right_wire.quadTo(101.90, 170.85, 100.00, 170.85)

    # 内部建筑折线：左上棱 UL -> C -> B
    inner_y = QPainterPath()
    inner_y.moveTo(39.0, 64.8)
    inner_y.lineTo(100.0, 100.0)
    inner_y.lineTo(100.0, 170.2)

    return left_wire, right_wire, inner_y


def _build_cube_paths() -> tuple[QPainterPath, QPainterPath, QPainterPath]:
    """构建与 brand-mark.svg 像素级一致的三面原生矢量路径（200 × 200 坐标系）。"""
    top = QPainterPath()
    top.moveTo(94.37, 31.25)
    top.quadTo(100.00, 28.00, 105.63, 31.25)
    top.lineTo(160.19, 62.75)
    top.quadTo(162.35, 64.00, 160.19, 65.25)
    top.lineTo(100.00, 100.00)
    top.lineTo(38.65, 64.58)
    top.quadTo(38.80, 63.34, 41.55, 61.75)
    top.closeSubpath()

    left = QPainterPath()
    left.moveTo(37.65, 68.50)
    left.quadTo(37.65, 65.60, 38.65, 64.58)
    left.lineTo(100.00, 100.00)
    left.lineTo(100.00, 170.85)
    left.quadTo(98.10, 170.85, 95.60, 169.40)
    left.lineTo(43.28, 139.25)
    left.quadTo(37.65, 136.00, 37.65, 129.50)
    left.closeSubpath()

    right = QPainterPath()
    right.moveTo(100.00, 118.50)
    right.lineTo(159.32, 84.25)
    right.quadTo(162.35, 82.50, 162.35, 86.00)
    right.lineTo(162.35, 129.50)
    right.quadTo(162.35, 136.00, 156.72, 139.25)
    right.lineTo(104.40, 169.40)
    right.quadTo(101.90, 170.85, 100.00, 170.85)
    right.closeSubpath()

    return top, left, right


class SplashScreen(QWidget):
    """艺廊级雕塑启动卡：缓存高刷底板 + 进度与动效 1:1 严格同步。"""

    WIDTH = 360
    HEIGHT = 320
    RADIUS = 28

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.SplashScreen
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self.WIDTH, self.HEIGHT)

        # 单一主进度（0.0 → 1.0）同步驱动底部丝线与全部动画阶段
        self._progress = 0.0
        self._target = 0.0
        self._message = "正在启动…"
        self._duration_ms = 1850.0
        self._finishing = False
        self._fade_scheduled = False
        self._window = None

        # 可选独立子进程渲染：主进程加载主窗口期间，子进程独享 60fps 事件循环，彻底零卡顿
        self._isolated = False
        self._proc: QProcess | None = None
        self._proc_buf = b""
        self._proc_done = False
        self._proc_guard: QTimer | None = None

        # 兼容外部与单测对 _logo_ms / _logo_alpha 的契约检查
        self._logo_ms = 0
        self._logo_in_ms = 760

        self._mark = self._load_svg("brand-mark.svg")
        self._top_path, self._left_path, self._right_path = _build_cube_paths()
        self._wire_l, self._wire_r, self._wire_y = _build_wireframe_halves()
        self._card_cache: dict[tuple[bool, int, int, float], QPixmap] = {}

        # 高精度单调时钟 + PreciseTimer，彻底消除跳帧与抖动
        self._clock = QElapsedTimer()
        self._last_ms: int | None = None

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(240)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_reveal_connected = False
        self._window_presented = False

        self._center_on_screen()

    # ---- 对外接口 ----------------------------------------------------

    def enable_isolated_renderer(self) -> None:
        """启用独立子进程 60fps 渲染（仅桌面实机启动调用，避免主窗口构造阻塞动画）。"""
        self._isolated = True

    def show(self) -> None:
        if self._isolated and self._proc is None:
            if self._start_isolated_child():
                self._timer.stop()
                return
            # 子进程启动失败则无缝回退到进程内绘制
            self._isolated = False
        super().show()

    def isVisible(self) -> bool:
        if self._isolated and self._proc is not None:
            return not self._proc_done
        return super().isVisible()

    def set_message(self, text: str) -> None:
        self._message = text

    def bump(self, to: float, message: str | None = None) -> None:
        """把进度目标推到 ``to``（0..1）；实际进度按编排时长匀速跟进，不突跳。"""
        self._target = max(self._target, min(1.0, to))
        if message is not None:
            self._message = message
        if self._isolated and self._proc is not None:
            self._send_child({"cmd": "bump", "to": self._target})

    def finish(self, window, *, minimum_ms: int = 1850) -> None:
        """主窗口已就绪：先在启动卡后方静默完成首帧绘制 → 推进至 1.0 → 丝滑淡出露出主窗口。"""
        self.bump(1.0, "就绪")
        self._window = window
        self._finishing = True
        self._duration_ms = float(max(120, minimum_ms))
        if self._isolated and self._proc is not None:
            self._handoff_isolated()
            return
        if self._progress >= 1.0 and not self._fade_scheduled:
            self._schedule_fade()

    # ---- 独立子进程渲染（消除启动阶段与交棒阶段卡顿） -------------------

    def _start_isolated_child(self) -> bool:
        proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        src_root = str(Path(__file__).resolve().parents[3])
        prev_py = env.value("PYTHONPATH")
        env.insert("PYTHONPATH", src_root + (os.pathsep + prev_py if prev_py else ""))
        proc.setProcessEnvironment(env)
        proc.readyReadStandardOutput.connect(self._on_child_stdout)
        proc.finished.connect(self._on_child_finished)
        proc.errorOccurred.connect(self._on_child_error)

        theme_arg = "dark" if self._is_dark() else "light"
        pos_arg = f"{self.x()},{self.y()}"
        proc.setProgram(sys.executable)
        proc.setArguments([
            "-u", "-m", "codepulse.desktop.shell.desktop_splash",
            "--child", "--theme", theme_arg, "--pos", pos_arg,
        ])
        proc.start()
        if not proc.waitForStarted(1500):
            return False

        self._proc = proc
        self._proc_done = False
        guard = QTimer(self)
        guard.setSingleShot(True)
        guard.setInterval(12000)
        guard.timeout.connect(self._complete_isolated)
        guard.start()
        self._proc_guard = guard
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._cleanup_child)
        return True

    def _send_child(self, payload: dict) -> None:
        proc = self._proc
        if proc is not None and proc.state() == QProcess.ProcessState.Running:
            proc.write((json.dumps(payload) + "\n").encode("utf-8"))

    def _handoff_isolated(self) -> None:
        """在启动卡走完最后一段动画期间，让主窗口以 opacity=0.0 彻底隐形完成首帧布局与重绘。
        既绝不在启动卡四周露出主窗口，又消除启动卡消失后的 220ms 空白卡顿等待。"""
        window = self._window
        if window is not None and not window.isVisible():
            window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            window.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            window.setWindowOpacity(0.0)
            window.show()
        # 让主窗口把隐形首帧放进事件队列后立刻通知子进程收尾至 100% 并淡出
        QTimer.singleShot(0, self, lambda: self._send_child({"cmd": "finish"}))

    def _on_child_stdout(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._proc_buf += bytes(proc.readAllStandardOutput())
        while b"\n" in self._proc_buf:
            line, self._proc_buf = self._proc_buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            event = msg.get("event")
            if event == "fading":
                # 启动卡开始淡出 150ms 后（已近透明），已预绘完成的主窗口无缝 GPU 淡入，零空窗期
                QTimer.singleShot(150, self, lambda: self._present_main_window(self._window))
            elif event == "done":
                self._complete_isolated()

    def _on_child_error(self, _error) -> None:
        self._complete_isolated()

    def _on_child_finished(self, *_args) -> None:
        self._complete_isolated()

    def _present_main_window(self, window) -> None:
        """无缝显露已预绘完成的主窗口（幂等，防止 fading 与 done 重复触发）。"""
        if window is None or self._window_presented:
            return
        self._window_presented = True
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        window.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        use_fade = (
            not window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            and self._duration_ms >= 400
        )
        if not window.isVisible():
            if use_fade:
                window.setWindowOpacity(0.0)
            window.show()
        window.raise_()
        window.activateWindow()
        editor = getattr(window, "input", None)
        if editor is not None:
            editor.setFocus()
        if use_fade:
            fade_in = QPropertyAnimation(window, b"windowOpacity", window)
            fade_in.setDuration(200)
            fade_in.setStartValue(float(window.windowOpacity()))
            fade_in.setEndValue(1.0)
            fade_in.setEasingCurve(QEasingCurve.Type.OutCubic)
            window._splash_reveal_anim = fade_in
            fade_in.start()
        else:
            window.setWindowOpacity(1.0)

    def _complete_isolated(self) -> None:
        if self._proc_done:
            return
        self._proc_done = True
        if self._proc_guard is not None:
            self._proc_guard.stop()
        # 立即显露主窗口，子进程异步收尾（不在主线程同步 waitForFinished 拖慢交棒）
        self._present_main_window(self._window)
        proc = self._proc
        self._proc = None
        if proc is not None and proc.state() != QProcess.ProcessState.NotRunning:
            QTimer.singleShot(400, proc, proc.kill)
        super().close()

    def _cleanup_child(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.state() != QProcess.ProcessState.NotRunning:
            try:
                proc.write(b'{"cmd":"close"}\n')
            except Exception:  # noqa: BLE001
                pass
            if not proc.waitForFinished(300):
                proc.kill()
                proc.waitForFinished(200)

    def closeEvent(self, event):
        self._timer.stop()
        if self._proc_guard is not None:
            self._proc_guard.stop()
        self._cleanup_child()
        super().closeEvent(event)

    # ---- 资源与底板缓存 -----------------------------------------------

    @staticmethod
    def _load_svg(name: str) -> QSvgRenderer | None:
        path = ASSETS / name
        if not path.exists():
            return None
        renderer = QSvgRenderer(QByteArray(path.read_bytes()))
        return renderer if renderer.isValid() else None

    def _card_pixmap(self, dark: bool, w: int, h: int, dpr: float) -> QPixmap:
        """离屏预渲染静谧艺廊卡面（渐变 + 柔光舞台 + 双倒角细边），每帧零重复开销。"""
        key = (dark, w, h, round(dpr, 2))
        cached = self._card_cache.get(key)
        if cached is not None:
            return cached

        phys_w = max(1, round(w * dpr))
        phys_h = max(1, round(h * dpr))
        pm = QPixmap(phys_w, phys_h)
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)

        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        path = QPainterPath()
        path.addRoundedRect(rect, self.RADIUS, self.RADIUS)

        # 1) 三段温润材质底色
        grad = QLinearGradient(w * 0.14, 0.0, w * 0.86, float(h))
        if dark:
            grad.setColorAt(0.0, DARK_BG_TOP)
            grad.setColorAt(0.48, DARK_BG_MID)
            grad.setColorAt(1.0, DARK_BG_BOT)
        else:
            grad.setColorAt(0.0, LIGHT_BG_TOP)
            grad.setColorAt(0.52, LIGHT_BG_MID)
            grad.setColorAt(1.0, LIGHT_BG_BOT)
        p.fillPath(path, grad)

        # 2) 左上工作室柔光 + 徽标后方雾化聚光托盘
        p.save()
        p.setClipPath(path)
        keylight = QRadialGradient(QPointF(w * 0.28, h * 0.12), max(w, h) * 0.80)
        if dark:
            keylight.setColorAt(0.0, QColor(255, 255, 255, 24))
            keylight.setColorAt(0.42, QColor(225, 228, 244, 7))
            keylight.setColorAt(1.0, QColor(255, 255, 255, 0))
        else:
            keylight.setColorAt(0.0, QColor(255, 255, 255, 232))
            keylight.setColorAt(0.55, QColor(255, 255, 255, 76))
            keylight.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(rect, keylight)

        plinth = QRadialGradient(QPointF(w * 0.5, h * 0.455), min(w, h) * 0.36)
        if dark:
            plinth.setColorAt(0.0, QColor(255, 255, 255, 18))
            plinth.setColorAt(0.58, QColor(255, 255, 255, 4))
            plinth.setColorAt(1.0, QColor(255, 255, 255, 0))
        else:
            plinth.setColorAt(0.0, QColor(255, 255, 255, 185))
            plinth.setColorAt(0.62, QColor(255, 255, 255, 42))
            plinth.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(rect, plinth)
        p.restore()

        # 3) 精密双倒角玻璃细边
        inner_rect = rect.adjusted(1.0, 1.0, -1.0, -1.0)
        inner_path = QPainterPath()
        inner_path.addRoundedRect(inner_rect, self.RADIUS - 1.0, self.RADIUS - 1.0)
        inner_rim = QLinearGradient(0.0, 0.0, w * 0.45, float(h))
        if dark:
            inner_rim.setColorAt(0.0, QColor(255, 255, 255, 44))
            inner_rim.setColorAt(0.36, QColor(255, 255, 255, 13))
            inner_rim.setColorAt(1.0, QColor(255, 255, 255, 5))
        else:
            inner_rim.setColorAt(0.0, QColor(255, 255, 255, 240))
            inner_rim.setColorAt(0.45, QColor(255, 255, 255, 96))
            inner_rim.setColorAt(1.0, QColor(255, 255, 255, 36))
        p.setPen(QPen(inner_rim, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(inner_path)

        outer_rim = QLinearGradient(0.0, 0.0, 0.0, float(h))
        if dark:
            outer_rim.setColorAt(0.0, QColor(255, 255, 255, 28))
            outer_rim.setColorAt(1.0, QColor(255, 255, 255, 10))
        else:
            outer_rim.setColorAt(0.0, QColor(0, 0, 0, 16))
            outer_rim.setColorAt(1.0, QColor(0, 0, 0, 28))
        p.setPen(QPen(outer_rim, 1.0))
        p.drawPath(path)

        p.end()
        if len(self._card_cache) > 6:
            self._card_cache.clear()
        self._card_cache[key] = pm
        return pm

    # ---- 绘制 --------------------------------------------------------

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        w, h = self.width(), self.height()
        dark = self._is_dark()
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

        # 1) 极速贴上离屏缓存底板
        p.drawPixmap(0, 0, self._card_pixmap(dark, w, h, dpr))

        # 2) 按当前统一主进度 prog（0.0 → 1.0）绘制同构光韵 + 三面雕塑 + 切缝流光
        prog = _clamp01(self._progress)
        self._paint_echoes(p, w, h, dark, prog)
        self._paint_logo(p, w, h, dark, prog)
        self._paint_progress(p, w, h, dark, prog)
        p.end()

    def _is_dark(self) -> bool:
        return typography.INK == typography.DARK_INK

    def _paint_echoes(self, p: QPainter, w: int, h: int, dark: bool, prog: float):
        """双重同构等轴六边形光韵：严格绑定 prog 0.52→0.98，100% 时完全收束消散。"""
        stage_cx = w * 0.5
        stage_cy = h * 0.455
        base_r = min(138.0, h * 0.43) * 0.375

        for start_p, end_p, peak_scale, stroke_w in (
            (0.52, 0.94, 1.00, 1.10),
            (0.62, 0.99, 0.56, 0.85),
        ):
            if prog <= start_p or prog >= end_p:
                continue
            u = (prog - start_p) / (end_p - start_p)
            rt = _ease_out_quint(u)
            fade = (math.sin(math.pi * u) ** 1.55) * peak_scale
            rad = base_r + base_r * 0.62 * rt
            hex_alpha = round((30 if dark else 22) * fade)
            if hex_alpha <= 0:
                continue
            hex_path = _rounded_iso_hex(stage_cx, stage_cy, rad, corner=rad * 0.105)
            hex_grad = QLinearGradient(
                stage_cx - rad, stage_cy - rad, stage_cx + rad, stage_cy + rad,
            )
            if dark:
                hex_grad.setColorAt(0.0, QColor(255, 255, 255, min(255, round(hex_alpha * 1.55))))
                hex_grad.setColorAt(0.50, QColor(240, 240, 248, hex_alpha))
                hex_grad.setColorAt(1.0, QColor(255, 255, 255, round(hex_alpha * 0.25)))
            else:
                hex_grad.setColorAt(0.0, QColor(22, 22, 28, min(255, round(hex_alpha * 1.45))))
                hex_grad.setColorAt(0.50, QColor(28, 28, 36, hex_alpha))
                hex_grad.setColorAt(1.0, QColor(22, 22, 28, round(hex_alpha * 0.22)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(hex_grad, stroke_w))
            p.drawPath(hex_path)

    def _paint_logo(self, p: QPainter, w: int, h: int, dark: bool, prog: float):
        """四段高奢编排：0.00→0.26 精密线框对称勾勒 → 0.14→0.52 三面丝滑合拢
        → 0.50→0.88 切缝液态流光与全切面金属掠光 → 1.00 艺廊静谧定格。"""
        alpha = max(self._logo_alpha(), _ease_out_cubic(prog / 0.30))
        if alpha <= 0.004:
            return

        cx = w * 0.5
        mark_size = min(138.0, h * 0.43)
        base_cy = h * 0.455

        # 阶段 1：0.00 → 0.26 顶角起笔对称激光勾勒，在三面完全合拢（0.52）时柔隐退场
        wire_draw = _ease_out_cubic(_clamp01(prog / 0.26))
        wire_fade = 1.0 - _ease_in_out_sine(_clamp01((prog - 0.34) / 0.20))

        # 阶段 2：0.12 → 0.52 三面沿各自 30° 等轴方向丝滑聚拢并精准锁合
        conv = _clamp01((prog - 0.12) / 0.40)
        top_t = _ease_out_quint(_clamp01(conv / 0.84))
        left_t = _ease_out_quint(_clamp01((conv - 0.08) / 0.86))
        right_t = _ease_out_quint(_clamp01((conv - 0.16) / 0.84))

        # 轻盈呼吸微浮随进度在 0.46→0.98 柔和起伏一次，1.00 精准归零定格
        float_phase = _clamp01((prog - 0.46) / 0.54)
        float_dy = -3.0 * math.sin(math.pi * float_phase)
        scale = 0.93 + 0.07 * _ease_out_cubic(_clamp01(prog / 0.52))
        emblem_cy = base_cy + float_dy

        # 1) 双层柔和环境遮蔽投影（随实体显现度与微浮高度实时联动）
        shadow_y = base_cy + mark_size * 0.455
        lift = max(0.0, -float_dy / 3.0)
        solid_presence = _clamp01(0.35 * top_t + 0.35 * left_t + 0.30 * right_t)
        if solid_presence > 0.01:
            p.save()
            p.setPen(Qt.PenStyle.NoPen)

            amb_rx = mark_size * (0.45 + 0.04 * lift) * scale
            amb_ry = max(7.0, mark_size * 0.115)
            amb_a = round((26 if not dark else 72) * solid_presence * (1.0 - 0.16 * lift))
            amb = QRadialGradient(QPointF(cx, shadow_y + 1.5), amb_rx)
            amb.setColorAt(0.0, QColor(12, 12, 18, amb_a))
            amb.setColorAt(0.55, QColor(12, 12, 18, round(amb_a * 0.34)))
            amb.setColorAt(1.0, QColor(12, 12, 18, 0))
            p.setBrush(amb)
            p.drawEllipse(QPointF(cx, shadow_y + 1.5), amb_rx, amb_ry)

            core_rx = mark_size * (0.21 + 0.02 * lift) * scale
            core_ry = max(3.5, mark_size * 0.048)
            core_a = round((34 if not dark else 88) * solid_presence * (1.0 - 0.20 * lift))
            core = QRadialGradient(QPointF(cx, shadow_y), core_rx)
            core.setColorAt(0.0, QColor(8, 8, 14, core_a))
            core.setColorAt(0.65, QColor(8, 8, 14, round(core_a * 0.24)))
            core.setColorAt(1.0, QColor(8, 8, 14, 0))
            p.setBrush(core)
            p.drawEllipse(QPointF(cx, shadow_y), core_rx, core_ry)
            p.restore()

        # 2) 进入 200 × 200 精密矢量空间绘制线框勾勒 + 三面雕塑 + 切缝流光
        p.save()
        p.translate(cx, emblem_cy)
        vec_scale = (mark_size * scale) / 200.0
        p.scale(vec_scale, vec_scale)
        p.translate(-100.0, -100.0)

        # —— 2.0 精密等轴线框对称勾勒（0.00 → 0.54，徕卡/高端腕表式蓝图入场） ——
        if wire_draw > 0.005 and wire_fade > 0.005:
            p.save()
            w_grad = QLinearGradient(36.0, 28.0, 164.0, 172.0)
            wa_hi = round((165 if dark else 115) * wire_fade)
            wa_lo = round((52 if dark else 36) * wire_fade)
            if dark:
                w_grad.setColorAt(0.0, QColor(255, 255, 255, wa_hi))
                w_grad.setColorAt(1.0, QColor(200, 204, 218, wa_lo))
            else:
                w_grad.setColorAt(0.0, QColor(24, 24, 32, wa_hi))
                w_grad.setColorAt(1.0, QColor(72, 72, 86, wa_lo))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(w_grad, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            sub_l = _trace_subpath(self._wire_l, wire_draw)
            sub_r = _trace_subpath(self._wire_r, wire_draw)
            p.drawPath(sub_l)
            p.drawPath(sub_r)

            # 内部建筑 Y 棱稍晚一拍勾勒
            y_draw = _ease_out_cubic(_clamp01((prog - 0.08) / 0.22))
            if y_draw > 0.01:
                y_col = QColor(255, 255, 255, round(wa_hi * 0.55)) if dark else QColor(32, 32, 40, round(wa_hi * 0.50))
                p.setPen(QPen(y_col, 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawPath(_trace_subpath(self._wire_y, y_draw))

            # 勾勒笔锋前端的一粒微弱光点（只在 0.00→0.26 勾勒进行时点亮）
            if prog < 0.28:
                tip_env = math.sin(math.pi * _clamp01(prog / 0.28))
                for tip in (sub_l.currentPosition(), sub_r.currentPosition()):
                    tg = QRadialGradient(tip, 7.5)
                    tc = QColor(255, 255, 255, round((170 if dark else 110) * tip_env)) if dark else QColor(30, 30, 38, round(95 * tip_env))
                    tg.setColorAt(0.0, tc)
                    tg.setColorAt(1.0, QColor(tc.red(), tc.green(), tc.blue(), 0))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(tg)
                    p.drawEllipse(tip, 7.5, 7.5)
            p.restore()

        # 工作室高光随主进度 0→1 优雅掠过一次，并在 1.00 停在最佳受光角度
        drift_x = 12.0 * math.sin(math.pi * prog)
        drift_y = 4.0 * math.sin(math.pi * prog)

        # 切缝液态流光与全切面掠光严格绑定 prog 0.50 → 0.88
        slit_u = -1.0
        if 0.50 <= prog <= 0.88:
            slit_u = _ease_in_out_sine((prog - 0.50) / 0.38)

        # —— 2A. 左侧立面（沿左下 30° 轴归位） ——
        if left_t > 0.004:
            p.save()
            p.setOpacity(left_t)
            p.translate(-18.0 * (1.0 - left_t), 10.4 * (1.0 - left_t))
            left_grad = QLinearGradient(38.0 + drift_x * 0.35, 66.0 + drift_y * 0.35, 104.0, 152.0)
            if dark:
                left_grad.setColorAt(0.0, QColor("#d8d8e2"))
                left_grad.setColorAt(0.34, QColor("#9898a5"))
                left_grad.setColorAt(0.72, QColor("#42424d"))
                left_grad.setColorAt(1.0, QColor("#1d1d24"))
            else:
                left_grad.setColorAt(0.0, QColor("#565664"))
                left_grad.setColorAt(0.34, QColor("#383844"))
                left_grad.setColorAt(0.72, QColor("#22222c"))
                left_grad.setColorAt(1.0, QColor("#14141b"))
            p.fillPath(self._left_path, left_grad)
            if 0.0 <= slit_u <= 1.0:
                p.save()
                p.setClipPath(self._left_path)
                sx = 12.0 + 184.0 * slit_u
                sheen_l = QLinearGradient(sx - 24.0, 60.0, sx + 24.0, 168.0)
                sheen_l.setColorAt(0.0, QColor(255, 255, 255, 0))
                sheen_l.setColorAt(0.5, QColor(255, 255, 255, 64 if dark else 54))
                sheen_l.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(32.0, 60.0, 72.0, 114.0), sheen_l)
                p.restore()
            p.restore()

        # —— 2B. 右下切面（沿右下 30° 轴归位，精准留出切缝） ——
        if right_t > 0.004:
            p.save()
            p.setOpacity(right_t)
            p.translate(18.0 * (1.0 - right_t), 10.4 * (1.0 - right_t))
            right_grad = QLinearGradient(100.0, 122.0, 163.0 + drift_x * 0.3, 134.0 + drift_y * 0.3)
            if dark:
                right_grad.setColorAt(0.0, QColor("#17171d"))
                right_grad.setColorAt(0.44, QColor("#373742"))
                right_grad.setColorAt(0.82, QColor("#656573"))
                right_grad.setColorAt(1.0, QColor("#848494"))
            else:
                right_grad.setColorAt(0.0, QColor("#282832"))
                right_grad.setColorAt(0.44, QColor("#4e4e5c"))
                right_grad.setColorAt(0.82, QColor("#7a7a8a"))
                right_grad.setColorAt(1.0, QColor("#9a9aaa"))
            p.fillPath(self._right_path, right_grad)

            if 0.0 <= slit_u <= 1.0:
                p.save()
                p.setClipPath(self._right_path)
                sx = 12.0 + 184.0 * slit_u
                sheen_r = QLinearGradient(sx - 22.0, 82.0, sx + 22.0, 172.0)
                sheen_r.setColorAt(0.0, QColor(255, 255, 255, 0))
                sheen_r.setColorAt(0.5, QColor(255, 255, 255, 58 if dark else 50))
                sheen_r.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(98.0, 80.0, 68.0, 96.0), sheen_r)
                p.restore()

            lip_grad = QLinearGradient(100.0, 118.5, 162.0, 82.5)
            if dark:
                lip_grad.setColorAt(0.0, QColor(62, 62, 72, 64))
                lip_grad.setColorAt(0.55, QColor(168, 168, 184, 158))
                lip_grad.setColorAt(1.0, QColor(226, 226, 236, 218))
            else:
                lip_grad.setColorAt(0.0, QColor(180, 180, 194, 70))
                lip_grad.setColorAt(0.55, QColor(218, 218, 228, 175))
                lip_grad.setColorAt(1.0, QColor(246, 246, 250, 235))
            p.setPen(QPen(lip_grad, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(101.2, 117.8), QPointF(160.6, 83.5))
            p.restore()

        # —— 2C. 顶面冠盖（沿正上方垂直轴落位） ——
        if top_t > 0.004:
            p.save()
            p.setOpacity(top_t)
            p.translate(0.0, -20.0 * (1.0 - top_t))
            top_grad = QLinearGradient(42.0 + drift_x * 0.45, 68.0 + drift_y * 0.45, 160.0, 62.0)
            if dark:
                top_grad.setColorAt(0.0, QColor("#ffffff"))
                top_grad.setColorAt(0.34, QColor("#ececf2"))
                top_grad.setColorAt(0.72, QColor("#9e9eaa"))
                top_grad.setColorAt(1.0, QColor("#5d5d68"))
            else:
                top_grad.setColorAt(0.0, QColor("#7c7c8c"))
                top_grad.setColorAt(0.34, QColor("#565664"))
                top_grad.setColorAt(0.72, QColor("#34343e"))
                top_grad.setColorAt(1.0, QColor("#1e1e26"))
            p.fillPath(self._top_path, top_grad)

            top_glow = QRadialGradient(QPointF(76.0 + drift_x, 66.0 + drift_y), 56.0)
            if dark:
                top_glow.setColorAt(0.0, QColor(255, 255, 255, 150))
                top_glow.setColorAt(0.55, QColor(255, 255, 255, 34))
                top_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
            else:
                top_glow.setColorAt(0.0, QColor(255, 255, 255, 110))
                top_glow.setColorAt(0.55, QColor(255, 255, 255, 24))
                top_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillPath(self._top_path, top_glow)

            if 0.0 <= slit_u <= 1.0:
                p.save()
                p.setClipPath(self._top_path)
                sx = 12.0 + 184.0 * slit_u
                sheen = QLinearGradient(sx - 26.0, 26.0, sx + 26.0, 102.0)
                sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
                sheen.setColorAt(0.5, QColor(255, 255, 255, 122 if dark else 100))
                sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(28.0, 22.0, 144.0, 86.0), sheen)
                p.restore()
            p.restore()

        # —— 2D. 锁合后精微棱线高光 + 切缝液态流光与上下沿同步火彩 ——
        lock_alpha = min(top_t, left_t, right_t)
        if lock_alpha > 0.25:
            p.save()
            p.setOpacity(lock_alpha)

            ridge_peak = round((235 if dark else 205) * (0.82 + 0.18 * math.sin(math.pi * prog)))
            ridge = QLinearGradient(39.0, 64.5, 100.0, 100.0)
            ridge.setColorAt(0.0, QColor(255, 255, 255, ridge_peak))
            ridge.setColorAt(0.68, QColor(255, 255, 255, round(ridge_peak * 0.45)))
            ridge.setColorAt(1.0, QColor(255, 255, 255, 32))
            p.setPen(QPen(ridge, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(38.9, 64.7), QPointF(100.0, 100.0))

            if 0.0 <= slit_u <= 1.0:
                pulse_env = math.sin(math.pi * slit_u)
                # 切缝下沿主光束 + 悬挑顶盖下沿同步映光
                for (x0, y0, x1, y1, width, scale_a) in (
                    (101.2, 117.8, 160.6, 83.5, 2.2, 1.00),
                    (101.2, 99.4, 160.2, 65.4, 1.4, 0.58),
                ):
                    seg_a = max(0.0, slit_u - 0.24)
                    seg_b = min(1.0, slit_u + 0.18)
                    ax = x0 + (x1 - x0) * seg_a
                    ay = y0 + (y1 - y0) * seg_a
                    bx = x0 + (x1 - x0) * seg_b
                    by = y0 + (y1 - y0) * seg_b
                    slit_beam = QLinearGradient(ax, ay, bx, by)
                    beam_a = round((255 if dark else 242) * pulse_env * scale_a)
                    slit_beam.setColorAt(0.0, QColor(255, 255, 255, 0))
                    slit_beam.setColorAt(0.55, QColor(255, 255, 255, beam_a))
                    slit_beam.setColorAt(1.0, QColor(255, 255, 255, 0))
                    p.setPen(QPen(slit_beam, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(QPointF(ax, ay), QPointF(bx, by))

                px = 101.2 + (160.6 - 101.2) * slit_u
                py = 117.8 + (83.5 - 117.8) * slit_u
                spark_r = 12.0 if dark else 9.5
                spark = QRadialGradient(QPointF(px, py), spark_r)
                spark_a = round((135 if dark else 118) * pulse_env)
                spark.setColorAt(0.0, QColor(255, 255, 255, spark_a))
                spark.setColorAt(0.45, QColor(255, 255, 255, round(spark_a * 0.28)))
                spark.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(spark)
                p.drawEllipse(QPointF(px, py), spark_r, spark_r)

            p.restore()

        p.restore()

    def _paint_progress(self, p: QPainter, w: int, h: int, dark: bool, prog: float):
        """底部 1.5px 渐隐丝线进度光束：与雕塑主时间轴 1:1 严格对齐。"""
        track_w = min(136.0, w * 0.38)
        track_h = 1.5
        track_x = (w - track_w) * 0.5
        track_y = h - 38.0
        track_rect = QRectF(track_x, track_y, track_w, track_h)

        track_grad = QLinearGradient(track_x, track_y, track_x + track_w, track_y)
        base_col = QColor(255, 255, 255, 26) if dark else QColor(20, 20, 26, 22)
        zero_col = QColor(base_col.red(), base_col.green(), base_col.blue(), 0)
        track_grad.setColorAt(0.0, zero_col)
        track_grad.setColorAt(0.14, base_col)
        track_grad.setColorAt(0.86, base_col)
        track_grad.setColorAt(1.0, zero_col)
        p.fillRect(track_rect, track_grad)

        fill_w = max(0.0, track_w * prog)
        if fill_w > 0.5:
            fill_rect = QRectF(track_x, track_y, fill_w, track_h)
            beam = QLinearGradient(track_x, track_y, track_x + fill_w, track_y)
            if dark:
                beam.setColorAt(0.0, QColor(255, 255, 255, 0))
                beam.setColorAt(0.28, QColor(225, 225, 236, 135))
                beam.setColorAt(0.85, QColor(246, 246, 252, 225))
                beam.setColorAt(1.0, QColor(255, 255, 255, 255))
            else:
                beam.setColorAt(0.0, QColor(28, 28, 34, 0))
                beam.setColorAt(0.26, QColor(28, 28, 34, 105))
                beam.setColorAt(0.85, QColor(24, 24, 30, 195))
                beam.setColorAt(1.0, QColor(20, 20, 26, 230))
            p.fillRect(fill_rect, beam)

            if dark and prog < 0.999:
                tip_x = track_x + fill_w
                tip_y = track_y + track_h * 0.5
                tip_glow = QRadialGradient(QPointF(tip_x, tip_y), 5.5)
                tip_glow.setColorAt(0.0, QColor(255, 255, 255, 78))
                tip_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(tip_x - 5.5, tip_y - 5.5, 11.0, 11.0), tip_glow)

    # ---- 动画时钟（真实时间步进 + 1:1 进度联动） ----------------------

    def _logo_alpha(self) -> float:
        t = self._logo_ms
        if t <= 0:
            return 0.0
        if t >= self._logo_in_ms:
            return 1.0
        return _ease_out_cubic(t / self._logo_in_ms)

    def _tick(self):
        # 真实单调时钟增量，并把单帧步长封顶在 32ms，防止同步加载结束后动画突跳
        if not self._clock.isValid():
            self._clock.start()
            dt_ms = 16.0
        else:
            now = self._clock.elapsed()
            dt_ms = float(now - self._last_ms) if self._last_ms is not None else 16.0
            self._last_ms = now
            dt_ms = max(4.0, min(32.0, dt_ms))

        # 确定当前允许推进的上限：未 finish 前最多平滑走到 0.88，finish 后直达 1.0
        ceiling = 1.0 if self._finishing else (
            min(0.88, self._target) if self._target > 0.0 else 0.85
        )
        step = dt_ms / max(120.0, self._duration_ms)
        if self._progress < ceiling:
            self._progress = min(ceiling, self._progress + step)

        # 同步推进 _logo_ms（与三面合拢段 0.00→0.48 保持一致）
        if self._logo_ms < self._logo_in_ms:
            target_logo_ms = round(min(1.0, self._progress / 0.48) * self._logo_in_ms)
            self._logo_ms = max(self._logo_ms, min(self._logo_in_ms, target_logo_ms))

        # 进度抵达 100% 的同一刻，所有动画刚好收束定格 → 短暂停驻后丝滑淡出
        if self._finishing and self._progress >= 1.0 and not self._fade_scheduled:
            self._schedule_fade()

        self.update()

    def _schedule_fade(self):
        self._fade_scheduled = True
        self._timer.stop()
        pause_ms = 90 if self._duration_ms >= 400 else 30
        QTimer.singleShot(pause_ms, self, self._fade_out)

    def _fade_out(self):
        self._fade.stop()
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        if not self._fade_reveal_connected:
            self._fade.finished.connect(self._reveal)
            self._fade_reveal_connected = True
        self._fade.start()

    def _reveal(self):
        window = getattr(self, "_window", None)
        self._timer.stop()
        self.close()
        self._present_main_window(window)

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


class _StdinBridge(QObject):
    """子进程 stdin 监听桥：把主进程的 bump / finish / close 指令发往 GUI 线程。"""

    command = Signal(object)

    def start(self) -> None:
        thread = threading.Thread(target=self._loop, daemon=True)
        thread.start()

    def _loop(self) -> None:
        try:
            stream = sys.stdin.buffer
            while True:
                line = stream.readline()
                if not line:
                    self.command.emit({"cmd": "close"})
                    return
                try:
                    self.command.emit(json.loads(line))
                except (ValueError, UnicodeError):
                    continue
        except Exception:  # noqa: BLE001
            self.command.emit({"cmd": "close"})


def _run_child_splash(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--theme", default="light")
    parser.add_argument("--pos", default="")
    args = parser.parse_args(argv)

    from codepulse.desktop.shell.desktop_launch import apply_app_icon, configure_windows_app_id

    configure_windows_app_id()
    app = QApplication(sys.argv[:1])
    apply_app_icon(app)
    typography.INK = typography.DARK_INK if args.theme == "dark" else typography.LIGHT_INK

    splash = SplashScreen()
    apply_app_icon(None, splash)
    splash._duration_ms = 1850.0
    if args.pos and "," in args.pos:
        try:
            px, py = (int(v) for v in args.pos.split(",", 1))
            splash.move(px, py)
        except ValueError:
            pass

    def _emit_fading() -> None:
        try:
            print(json.dumps({"event": "fading"}), flush=True)
        except OSError:
            pass

    def _emit_done() -> None:
        try:
            print(json.dumps({"event": "done"}), flush=True)
        except OSError:
            pass
        app.quit()

    orig_fade_out = splash._fade_out

    def _child_fade_out() -> None:
        _emit_fading()
        orig_fade_out()

    splash._fade_out = _child_fade_out
    splash._fade.finished.connect(_emit_done)

    bridge = _StdinBridge()

    def _on_cmd(payload: dict) -> None:
        cmd = payload.get("cmd")
        if cmd == "bump":
            splash.bump(float(payload.get("to", 0.0)))
        elif cmd == "finish":
            splash.bump(1.0)
            splash._finishing = True
            if splash._progress >= 1.0 and not splash._fade_scheduled:
                splash._schedule_fade()
        elif cmd == "close":
            splash._timer.stop()
            splash.close()
            app.quit()

    bridge.command.connect(_on_cmd)
    bridge.start()

    splash.show()
    # 默认先缓慢推进到 0.86 等待宿主构造完毕
    splash.bump(0.86)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(_run_child_splash(sys.argv[1:]))


__all__ = ["SplashScreen"]
