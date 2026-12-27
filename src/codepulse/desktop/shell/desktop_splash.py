"""CodePulse 启动动画（splash screen）— 「高奢艺廊浮雕 · 120fps 精准同步」。

专为「切光棱方（Machined Split Cube）」打造的 120fps 原生矢量动效（360 × 320，圆角 28px）：
  · 高性能离屏底板缓存：三段雪花石膏/黑曜石材质、微米级陶瓷/阳极氧化颗粒、
    顶置漫射柔光、极微等轴精密刻度盘与双倒角玻璃细边按 (主题, 尺寸, DPR) 离屏缓存
    为 HiDPI QPixmap，每帧零重复开销；
  · 零卡顿路径与时间轴：对称激光蓝图线框在构造期预采样为折线查找表（避免逐帧
    百余次贝塞尔弧长求值），配合 8ms PreciseTimer + QElapsedTimer 双时钟驱动；
    进度由宿主上报的真实启动阶段驱动（不按固定时长自己爬），等待期间用已填充段
    里的扫光 + 工作室微光呼吸表示"还在推进"，永不冻帧；
  · 四乐章雕塑级编排（progress 0.0 → 1.0）：
      1. 0.00 → 0.28：精密等轴工程辅助线与双锋激光线框对称勾勒；
      2. 0.14 → 0.54：三面沿 30° 等轴方向微缩放丝滑聚拢、磁吸锁合；
      3. 0.45 → 0.94：切缝核心光晕点亮、丝绸流光掠过切面、双重六边形光韵舒展消散；
      4. 等待与收束：等待期间维持极克制的工作室微光呼吸，就绪后于 1.00 归于静谧并淡出。
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import random
import sys
import threading

from codepulse.desktop import ASSETS

from PySide6.QtCore import (
    QByteArray, QEasingCurve, QElapsedTimer, QObject, QPointF, QProcess,
    QProcessEnvironment, QPropertyAnimation, QRectF, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap,
    QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid


# —— 温润雪花石膏（浅色）与阳极氧化黑曜石（深色）双主题色阶 ——
LIGHT_BG_TOP = QColor(0xFE, 0xFE, 0xFD)
LIGHT_BG_MID = QColor(0xF6, 0xF5, 0xF1)
LIGHT_BG_BOT = QColor(0xEC, 0xEB, 0xE6)
LIGHT_INK = QColor(0x1C, 0x1C, 0x22)
LIGHT_SUB = QColor(0x84, 0x83, 0x8A)
SLOGAN_GREY = QColor(0x84, 0x83, 0x8A)

DARK_BG_TOP = QColor(0x1A, 0x1B, 0x20)
DARK_BG_MID = QColor(0x11, 0x12, 0x16)
DARK_BG_BOT = QColor(0x09, 0x0A, 0x0D)
DARK_INK = QColor(0xF4, 0xF4, 0xF7)
DARK_SUB = QColor(0x7E, 0x7E, 0x8A)
DARK_SLOGAN = QColor(0x7E, 0x7E, 0x8A)

# 兼容常量导出
BG_TOP = LIGHT_BG_TOP
BG_MID = LIGHT_BG_MID
BG_BOT = LIGHT_BG_BOT

# 预计算单位六边形顶点方向（-90° 起每 60° 一点）
_HEX_UNIT_DIRS: tuple[tuple[float, float], ...] = tuple(
    (math.cos(math.radians(-90.0 + k * 60.0)), math.sin(math.radians(-90.0 + k * 60.0)))
    for k in range(6)
)

# —— 两条互不相干的时间轴 ——
# 上一版把动画编排和进度条绑在同一个 ``_progress`` 上，是个错误：进度条改成真实
# 阶段驱动后是「跳一下、停几秒」，动画跟着它走就变成「猛冲一段、冻结几秒」，
# 看起来完全不像动画。现在彻底拆开：
#
# * ``_anim_ms``：动画**自己的**时间轴，按墙钟匀速播完 ``ANIM_DURATION_MS``，
#   之后进入呼吸待机。线框勾勒 → 三面聚拢 → 切缝流光 → 光韵，一气呵成。
# * ``_progress``：进度条，**真实进度**，只由宿主上报的阶段（``bump``）决定。
#   长度不在两个阶段之间自己爬——那正是旧版「爬到 95% 然后死等 10 秒」的成因。
#
# ``BUMP_SETTLE_MS``：宿主每上报一个新阶段，进度条用临界阻尼弹簧追上去的稳定时间
# （约 95% 落位）。弹簧起步加速、接近目标自然减速，落点没有顿挫——匀速追赶是
# 「起步全速、到点硬刹」，看着就是窜上去。
# ``HOLD_CEILING``：宿主还没调 ``finish()`` 时进度不允许越过它，最后一小段只在
# 真正就绪时走完，避免出现「看起来快完了却卡住」的假象。
# ``FINISH_SETTLE_MS``：收尾段弹簧的稳定时间，比等待段略从容。
# ``SHIMMER_PERIOD_MS``：等待期间一道流光扫过整条线的周期。
ANIM_DURATION_MS = 2800.0
BUMP_SETTLE_MS = 420.0
HOLD_CEILING = 0.97
FINISH_SETTLE_MS = 520.0
SHIMMER_PERIOD_MS = 1400.0


def _clamp01(x: float) -> float:
    return 0.0 if x <= 0.0 else (1.0 if x >= 1.0 else x)


def _ease_out_cubic(t: float) -> float:
    t = _clamp01(t)
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out_sine(t: float) -> float:
    t = _clamp01(t)
    return 0.5 - 0.5 * math.cos(math.pi * t)


def _rounded_iso_hex(cx: float, cy: float, radius: float, corner: float) -> QPainterPath:
    """构造与切缝立方体同构的 30° 精密微圆角等轴六边形轮廓路径。"""
    pts = [QPointF(cx + radius * dx, cy + radius * dy) for dx, dy in _HEX_UNIT_DIRS]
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


def _sample_polyline(path: QPainterPath, segments: int = 96) -> tuple[QPointF, ...]:
    """在构造期一次性按弧长采样平滑路径为点列，彻底消除每帧 pointAtPercent 开销。"""
    return tuple(path.pointAtPercent(i / segments) for i in range(segments + 1))


def _trace_polyline(pts: tuple[QPointF, ...], fraction: float) -> tuple[QPainterPath, QPointF | None]:
    """从预采样点列按比例截取平滑子路径，并返回精确笔锋末点。"""
    f = _clamp01(fraction)
    if f <= 0.001 or not pts:
        return QPainterPath(), None
    n = len(pts) - 1
    pos = f * n
    idx = min(n - 1, int(pos))
    frac = pos - idx
    sub = QPainterPath()
    sub.moveTo(pts[0])
    for pt in pts[1:idx + 1]:
        sub.lineTo(pt)
    a, b = pts[idx], pts[idx + 1]
    tip = QPointF(a.x() + (b.x() - a.x()) * frac, a.y() + (b.y() - a.y()) * frac)
    sub.lineTo(tip)
    return sub, tip


def _build_wireframe_halves() -> tuple[QPainterPath, QPainterPath, QPainterPath]:
    """构建自顶角对称向下勾勒的左/右等轴轮廓路径与中轴微棱（200 × 200 坐标系）。"""
    left_wire = QPainterPath()
    left_wire.moveTo(100.00, 28.60)
    left_wire.lineTo(41.55, 61.75)
    left_wire.quadTo(37.65, 64.00, 37.65, 68.50)
    left_wire.lineTo(37.65, 129.50)
    left_wire.quadTo(37.65, 136.00, 43.28, 139.25)
    left_wire.lineTo(95.60, 169.40)
    left_wire.quadTo(98.10, 170.85, 100.00, 170.85)

    right_wire = QPainterPath()
    right_wire.moveTo(100.00, 28.60)
    right_wire.lineTo(158.45, 61.75)
    right_wire.quadTo(162.35, 64.00, 162.35, 68.50)
    right_wire.lineTo(162.35, 129.50)
    right_wire.quadTo(162.35, 136.00, 156.72, 139.25)
    right_wire.lineTo(104.40, 169.40)
    right_wire.quadTo(101.90, 170.85, 100.00, 170.85)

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


def _build_micro_grain() -> QPixmap:
    """生成 64×64 极细陶瓷/阳极金属颗粒瓦片，仅在离屏缓存底板时贴一次。"""
    rng = random.Random(20261202)
    img = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(0, 0, 0, 0))
    for y in range(64):
        for x in range(64):
            v = rng.randint(108, 148)
            img.setPixelColor(x, y, QColor(v, v, v, 6))
    return QPixmap.fromImage(img)


class SplashScreen(QWidget):
    """艺廊级雕塑启动卡：缓存 120fps 底板 + 无停滞主时间轴 + 高奢切光编排。"""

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

        # 进度条（0.0 → 1.0）：真实进度，只由宿主上报的阶段驱动。
        self._progress = 0.0
        self._target = 0.0
        # 动画编排（0.0 → 1.0）：**独立时钟**，按墙钟匀速播完 ANIM_DURATION_MS。
        # 绝不跟进度条共用——进度条会「跳一下停几秒」，动画跟着它走就会卡顿。
        self._anim_ms = 0.0
        self._message = "正在启动…"
        self._duration_ms = 600.0
        self._finishing = False
        # 进度条弹簧速度（每毫秒进度增量）：跨阶段连续继承，换目标时速度不突变。
        self._progress_rate = 0.0
        self._fade_scheduled = False
        self._window = None
        self._forced_dark: bool | None = None

        # 可选独立子进程渲染：主进程加载主窗口期间，子进程独享 120fps 事件循环，彻底零卡顿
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
        wire_l, wire_r, wire_y = _build_wireframe_halves()
        self._wire_pts_l = _sample_polyline(wire_l, 96)
        self._wire_pts_r = _sample_polyline(wire_r, 96)
        self._wire_pts_y = _sample_polyline(wire_y, 64)
        self._grain = _build_micro_grain()
        self._card_cache: dict[tuple[bool, int, int, float], QPixmap] = {}

        # 高精度单调时钟 + 8ms PreciseTimer（全链路 120Hz 步进，含入场与淡出）
        self._clock = QElapsedTimer()
        self._last_ms: int | None = None
        self._ambient_ms = 0.0
        self._ambient_blend = 1.0
        self._enter_fade_ms: float | None = None
        self._exiting = False
        self._exit_start_ms: float | None = None
        self._exit_duration_ms = 260.0
        self._on_fade_finished = None

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(8)
        self._timer.timeout.connect(self._tick)

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(240)
        self._fade.setEasingCurve(QEasingCurve.Type.OutQuart)
        self._fade_reveal_connected = False
        self._window_presented = False

        self._center_on_screen()

    # ---- 对外接口 ----------------------------------------------------

    def enable_isolated_renderer(self) -> None:
        """启用独立子进程高刷渲染（仅桌面实机启动调用，避免主窗口构造阻塞动画）。"""
        self._isolated = True

    def show(self) -> None:
        if self._isolated:
            if self._proc_done:
                return
            if self._proc is not None or self._start_isolated_child():
                self._timer.stop()
                return
            # 子进程启动失败则无缝回退到进程内绘制
            self._isolated = False
        # 展示前先预热离屏底板并重置单调时钟，避免首帧现场绘制引起的前几帧抖动
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        self._card_pixmap(self._is_dark(), self.width(), self.height(), dpr)
        super().show()
        self._clock.restart()
        self._last_ms = 0
        if not self._timer.isActive():
            self._timer.start()

    def isVisible(self) -> bool:
        if self._isolated and self._proc is not None:
            return not self._proc_done
        return super().isVisible()

    def set_message(self, text: str) -> None:
        self._message = text

    def bump(self, to: float, message: str | None = None) -> None:
        """上报一个真实启动阶段（0..1）；进度条在 弹簧缓动追上它。

        只升不降：回退请求被忽略（``finish()`` 之前不会倒退，宿主也用不着报
        更小的值）。进度**不会**因为时间流逝而自己前进——那正是旧实现"爬到
        95% 然后死等"的成因。
        """
        self._target = max(self._target, min(1.0, float(to)))
        if message is not None:
            self._message = message
        if self._isolated and self._proc is not None:
            self._send_child({"cmd": "bump", "to": self._target})

    def finish(self, window, *, minimum_ms: int = 600) -> None:
        """主窗口已就绪：先在启动卡后方静默完成首帧绘制 → 走完最后一段 → 丝滑淡出。

        ``minimum_ms`` 只作为收尾段的速率分母（越大收尾越从容），不再充当"启动卡
        至少展示多久"——进度条已经反映真实进度，启动快就不该被硬拖 3.8 s。
        """
        self.bump(1.0, "就绪")
        self._window = window
        self._finishing = True
        self._duration_ms = float(max(100, minimum_ms))
        if self._isolated:
            if self._proc is not None and not self._proc_done:
                self._handoff_isolated()
            else:
                # 隔离渲染在 finish() 之前已结束或超时：直接兜底显露主窗口，防止主窗永久不可见。
                self._present_main_window(window)
                super().close()
            return
        # 淡出统一交给 _tick：它会等「进度走满 + 动画播完」两个条件都满足。
        # 这里只保证定时器在跑。
        if not self._fade_scheduled and not self._timer.isActive():
            self._timer.start()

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
        guard.setInterval(20000)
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
        """在启动卡走完最后一段动画期间，让主窗口以 opacity=0.0 彻底隐形完成首帧布局与重绘。"""
        window = self._window
        if window is not None and not window.isVisible():
            window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            window.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            window.setWindowOpacity(0.0)
            window.show()
        if self._proc_guard is not None:
            self._proc_guard.start(12000)
        # 给主窗口 50ms 完成 showEvent / 首帧布局沉淀，再让子进程走丝滑淡出，避免交棒抢占
        QTimer.singleShot(50, self, lambda: self._send_child({"cmd": "finish"}))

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
                # 立刻先在启动卡下方渐显主窗口，让主窗先实起来，再由启动卡自身淡出，避免露出桌面
                self._present_main_window(self._window)
            elif event == "done":
                self._complete_isolated()

    def _on_child_error(self, _error) -> None:
        self._complete_isolated()

    def _on_child_finished(self, *_args) -> None:
        self._complete_isolated()

    def _present_main_window(self, window) -> None:
        """无缝显露已预绘完成的主窗口（幂等，防止 fading 与 done 重复触发）。"""
        if window is None or not isValid(window) or self._window_presented:
            return
        self._window_presented = True
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        window.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        use_fade = (
            not window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            and self._duration_ms >= 400
        )
        if window.isMinimized():
            window.showNormal()
        elif not window.isVisible():
            if use_fade:
                window.setWindowOpacity(0.0)
            window.show()
        window.raise_()
        window.activateWindow()
        editor = getattr(window, "input", None)
        if editor is not None:
            editor.setFocus()
        if use_fade:
            fade_timer = QTimer(window)
            fade_timer.setTimerType(Qt.TimerType.PreciseTimer)
            fade_timer.setInterval(8)
            fade_clock = QElapsedTimer()
            fade_clock.start()
            start_alpha = float(window.windowOpacity())

            def _step_reveal() -> None:
                if not isValid(window):
                    fade_timer.stop()
                    return
                u = _clamp01(fade_clock.elapsed() / 190.0)
                eased = _ease_out_cubic(u)
                window.setWindowOpacity(start_alpha + (1.0 - start_alpha) * eased)
                if u >= 1.0:
                    fade_timer.stop()
                    fade_timer.deleteLater()

            fade_timer.timeout.connect(_step_reveal)
            window._splash_reveal_anim = fade_timer
            fade_timer.start()
        else:
            window.setWindowOpacity(1.0)

    def _complete_isolated(self) -> None:
        if self._proc_done:
            return
        self._proc_done = True
        if self._proc_guard is not None:
            self._proc_guard.stop()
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
        """离屏预渲染静谧艺廊卡面（材质渐变 + 微颗粒 + 柔光舞台 + 精密刻度 + 双倒角细边）。"""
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
        if p.isActive():
            try:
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

                # 2) 左上工作室柔光 + 徽标后方雾化聚光托盘 + 精密等轴刻度环 + 隐约颗粒
                p.save()
                p.setClipPath(path)

                keylight = QRadialGradient(QPointF(w * 0.26, h * 0.10), max(w, h) * 0.84)
                if dark:
                    keylight.setColorAt(0.0, QColor(255, 255, 255, 26))
                    keylight.setColorAt(0.42, QColor(225, 228, 244, 8))
                    keylight.setColorAt(1.0, QColor(255, 255, 255, 0))
                else:
                    keylight.setColorAt(0.0, QColor(255, 255, 255, 238))
                    keylight.setColorAt(0.55, QColor(255, 255, 255, 82))
                    keylight.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(rect, keylight)

                stage_cx = w * 0.5
                stage_cy = h * 0.445
                mark_size = min(138.0, h * 0.43)
                plinth = QRadialGradient(QPointF(stage_cx, stage_cy), min(w, h) * 0.36)
                if dark:
                    plinth.setColorAt(0.0, QColor(255, 255, 255, 20))
                    plinth.setColorAt(0.56, QColor(255, 255, 255, 5))
                    plinth.setColorAt(1.0, QColor(255, 255, 255, 0))
                else:
                    plinth.setColorAt(0.0, QColor(255, 255, 255, 195))
                    plinth.setColorAt(0.62, QColor(255, 255, 255, 48))
                    plinth.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(rect, plinth)

                # 极克制的精密天文台微刻度（4% 不透明度，环圈本身由动画时钟对称扫合）
                dial_r = mark_size * 0.55
                tick_col = QColor(255, 255, 255, 18) if dark else QColor(20, 20, 28, 16)
                p.setPen(QPen(tick_col, 0.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                for dx, dy in _HEX_UNIT_DIRS:
                    p.drawLine(
                        QPointF(stage_cx + (dial_r - 2.0) * dx, stage_cy + (dial_r - 2.0) * dy),
                        QPointF(stage_cx + (dial_r + 3.0) * dx, stage_cy + (dial_r + 3.0) * dy),
                    )

                # 微米级表面颗粒（消除 8bit 渐变带并带来哑光质感）
                p.drawTiledPixmap(rect, self._grain)
                p.restore()

                # 3) 精密双倒角玻璃细边
                inner_rect = rect.adjusted(1.0, 1.0, -1.0, -1.0)
                inner_path = QPainterPath()
                inner_path.addRoundedRect(inner_rect, self.RADIUS - 1.0, self.RADIUS - 1.0)
                inner_rim = QLinearGradient(0.0, 0.0, w * 0.45, float(h))
                if dark:
                    inner_rim.setColorAt(0.0, QColor(255, 255, 255, 48))
                    inner_rim.setColorAt(0.36, QColor(255, 255, 255, 15))
                    inner_rim.setColorAt(1.0, QColor(255, 255, 255, 6))
                else:
                    inner_rim.setColorAt(0.0, QColor(255, 255, 255, 244))
                    inner_rim.setColorAt(0.45, QColor(255, 255, 255, 104))
                    inner_rim.setColorAt(1.0, QColor(255, 255, 255, 38))
                p.setPen(QPen(inner_rim, 1.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(inner_path)

                outer_rim = QLinearGradient(0.0, 0.0, 0.0, float(h))
                if dark:
                    outer_rim.setColorAt(0.0, QColor(255, 255, 255, 30))
                    outer_rim.setColorAt(1.0, QColor(255, 255, 255, 12))
                else:
                    outer_rim.setColorAt(0.0, QColor(0, 0, 0, 14))
                    outer_rim.setColorAt(1.0, QColor(0, 0, 0, 26))
                p.setPen(QPen(outer_rim, 1.0))
                p.drawPath(path)
            finally:
                p.end()
        if len(self._card_cache) > 6:
            self._card_cache.clear()
        self._card_cache[key] = pm
        return pm

    # ---- 绘制 --------------------------------------------------------

    def paintEvent(self, event):
        p = QPainter(self)
        if not p.isActive():
            return
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

            w, h = self.width(), self.height()
            dark = self._is_dark()
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

            # 1) 极速贴上离屏缓存底板
            p.drawPixmap(0, 0, self._card_pixmap(dark, w, h, dpr))

            # 2) 两条独立时间轴：动画用 anim（匀速播完一遍后进入呼吸），进度条用 prog（真实阶段）
            prog = _clamp01(self._progress)
            anim = _clamp01(self._anim_ms / ANIM_DURATION_MS)
            self._paint_dial_arc(p, w, h, dark, anim)
            self._paint_echoes(p, w, h, dark, anim)
            self._paint_logo(p, w, h, dark, anim)
            self._paint_progress(p, w, h, dark, prog)
        finally:
            p.end()

    def _is_dark(self) -> bool:
        if self._forced_dark is not None:
            return self._forced_dark
        from codepulse.desktop.theme import desktop_typography as typography

        return typography.INK == typography.DARK_INK

    def _paint_dial_arc(self, p: QPainter, w: int, h: int, dark: bool, anim: float):
        """精密天文台刻度环自正上方对称匀速扫合（0.00→0.38），成环后退居极克制背衬。"""
        stage_cx = w * 0.5
        stage_cy = h * 0.445
        dial_r = min(138.0, h * 0.43) * 0.55
        arc_u = _ease_in_out_sine(_clamp01(anim / 0.38))
        if arc_u <= 0.004:
            return
        settle = _clamp01((anim - 0.36) / 0.25)
        alpha = round((19 - 8 * settle) * _ease_out_cubic(_clamp01(anim / 0.12))) if dark else round((16 - 6 * settle) * _ease_out_cubic(_clamp01(anim / 0.12)))
        if alpha <= 0:
            return
        col = QColor(255, 255, 255, alpha) if dark else QColor(20, 20, 28, alpha)
        p.save()
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(col, 0.85, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        rect = QRectF(stage_cx - dial_r, stage_cy - dial_r, dial_r * 2.0, dial_r * 2.0)
        span = round(180.0 * 16.0 * arc_u)
        if span >= 180 * 16 - 2:
            p.drawEllipse(QPointF(stage_cx, stage_cy), dial_r, dial_r)
        else:
            p.drawArc(rect, 90 * 16, span)
            p.drawArc(rect, 90 * 16, -span)
        p.restore()

    def _paint_echoes(self, p: QPainter, w: int, h: int, dark: bool, anim: float):
        """双重同构等轴六边形光韵：雾化柔光背衬 + 锐利矢量轮廓，100% 时归于静谧。"""
        stage_cx = w * 0.5
        stage_cy = h * 0.445
        base_r = min(138.0, h * 0.43) * 0.375

        rings: list[tuple[float, float, float, bool]] = []
        for start_p, end_p, peak_scale, stroke_w, draw_halo in (
            (0.56, 0.94, 1.00, 1.10, True),
            (0.64, 0.99, 0.56, 0.85, False),
        ):
            if start_p < anim < end_p:
                u = (anim - start_p) / (end_p - start_p)
                rings.append((u, peak_scale, stroke_w, draw_halo))

        # 动画播完一遍后、宿主还没就绪：维持呼吸光韵证明"还在干活"，finish 时随
        # _ambient_blend 平滑衰减。判据是「动画已播完 + 宿主未就绪」——两段编排光韵
        # 走完才接呼吸，不会叠在一起打架。
        if self._waiting_for_host and self._ambient_blend > 0.01 and anim >= 0.98:
            env_in = _ease_out_cubic(_clamp01((anim - 0.98) / 0.02)) * self._ambient_blend
            ambient_u = ((self._ambient_ms % 2400.0) / 2400.0)
            rings.append((ambient_u, 0.68 * env_in, 1.0, True))

        for u, peak_scale, stroke_w, draw_halo in rings:
            rt = _ease_out_cubic(u)
            fade = (max(0.0, math.sin(math.pi * u)) ** 1.50) * peak_scale
            rad = base_r + base_r * 0.64 * rt
            hex_alpha = round((34 if dark else 24) * fade)
            if hex_alpha <= 0:
                continue
            hex_path = _rounded_iso_hex(stage_cx, stage_cy, rad, corner=rad * 0.105)
            p.setBrush(Qt.BrushStyle.NoBrush)

            if draw_halo:
                halo_col = QColor(255, 255, 255, round(hex_alpha * 0.22)) if dark else QColor(24, 24, 32, round(hex_alpha * 0.18))
                p.setPen(QPen(halo_col, 3.8))
                p.drawPath(hex_path)

            hex_grad = QLinearGradient(
                stage_cx - rad, stage_cy - rad, stage_cx + rad, stage_cy + rad,
            )
            if dark:
                hex_grad.setColorAt(0.0, QColor(255, 255, 255, min(255, round(hex_alpha * 1.55))))
                hex_grad.setColorAt(0.50, QColor(240, 240, 248, hex_alpha))
                hex_grad.setColorAt(1.0, QColor(255, 255, 255, round(hex_alpha * 0.22)))
            else:
                hex_grad.setColorAt(0.0, QColor(22, 22, 28, min(255, round(hex_alpha * 1.45))))
                hex_grad.setColorAt(0.50, QColor(28, 28, 36, hex_alpha))
                hex_grad.setColorAt(1.0, QColor(22, 22, 28, round(hex_alpha * 0.20)))
            p.setPen(QPen(hex_grad, stroke_w))
            p.drawPath(hex_path)

    def _paint_logo(self, p: QPainter, w: int, h: int, dark: bool, anim: float):
        """四段高奢编排：蓝图辅助线与双锋线框 → 磁吸微缩合拢 → 切缝点亮流光 → 静谧呼吸。"""
        alpha = max(self._logo_alpha(), _ease_out_cubic(anim / 0.28))
        if alpha <= 0.004:
            return

        cx = w * 0.5
        mark_size = min(138.0, h * 0.43)
        base_cy = h * 0.445

        # 阶段 1：0.00 → 0.32 顶角起笔对称激光匀滑勾勒，在三面合拢后柔隐退场
        wire_draw = _ease_in_out_sine(_clamp01(anim / 0.32))
        wire_fade = 1.0 - _ease_in_out_sine(_clamp01((anim - 0.36) / 0.24))

        # 阶段 2：0.14 → 0.60 三面沿各自 30° 等轴方向匀滑聚拢并精准锁合
        conv = _clamp01((anim - 0.14) / 0.46)
        top_t = _ease_out_cubic(_clamp01(conv / 0.84))
        left_t = _ease_out_cubic(_clamp01((conv - 0.08) / 0.86))
        right_t = _ease_out_cubic(_clamp01((conv - 0.16) / 0.84))

        # 单一正弦连续呼吸微浮，消除双正弦叠加造成的起伏不均
        breath_env = _ease_in_out_sine(_clamp01((anim - 0.50) / 0.16)) * self._ambient_blend
        float_dy = -2.6 * math.sin(self._ambient_ms * 0.0020) * breath_env
        scale = 0.92 + 0.08 * _ease_out_cubic(_clamp01(anim / 0.60))
        emblem_cy = base_cy + float_dy

        # 1) 双层柔和环境遮蔽投影（随实体显现度与微浮高度实时联动）
        shadow_y = base_cy + mark_size * 0.455
        lift = max(0.0, -float_dy / 3.2)
        solid_presence = _clamp01(0.35 * top_t + 0.35 * left_t + 0.30 * right_t)
        if solid_presence > 0.01:
            p.save()
            p.setPen(Qt.PenStyle.NoPen)

            amb_rx = mark_size * (0.45 + 0.04 * lift) * scale
            amb_ry = max(7.0, mark_size * 0.115)
            amb_a = round((26 if not dark else 74) * solid_presence * (1.0 - 0.16 * lift))
            amb = QRadialGradient(QPointF(cx, shadow_y + 1.5), amb_rx)
            amb.setColorAt(0.0, QColor(12, 12, 18, amb_a))
            amb.setColorAt(0.55, QColor(12, 12, 18, round(amb_a * 0.34)))
            amb.setColorAt(1.0, QColor(12, 12, 18, 0))
            p.setBrush(amb)
            p.drawEllipse(QPointF(cx, shadow_y + 1.5), amb_rx, amb_ry)

            core_rx = mark_size * (0.21 + 0.02 * lift) * scale
            core_ry = max(3.5, mark_size * 0.048)
            core_a = round((34 if not dark else 90) * solid_presence * (1.0 - 0.20 * lift))
            core = QRadialGradient(QPointF(cx, shadow_y), core_rx)
            core.setColorAt(0.0, QColor(8, 8, 14, core_a))
            core.setColorAt(0.65, QColor(8, 8, 14, round(core_a * 0.24)))
            core.setColorAt(1.0, QColor(8, 8, 14, 0))
            p.setBrush(core)
            p.drawEllipse(QPointF(cx, shadow_y), core_rx, core_ry)
            p.restore()

        # 2) 进入 200 × 200 精密矢量空间绘制蓝图 + 三面雕塑 + 切缝火彩
        p.save()
        p.translate(cx, emblem_cy)
        vec_scale = (mark_size * scale) / 200.0
        p.scale(vec_scale, vec_scale)
        p.translate(-100.0, -100.0)

        # —— 2.0 精密等轴工程辅助线与对称激光线框（0.00 → 0.52） ——
        if wire_draw > 0.005 and wire_fade > 0.005:
            p.save()
            # 极淡的三轴工程构造参考线（-90°, 30°, 150°）
            guide_env = _ease_out_cubic(_clamp01(anim / 0.16)) * wire_fade
            if guide_env > 0.01:
                g_col = QColor(255, 255, 255, round(24 * guide_env)) if dark else QColor(28, 28, 36, round(20 * guide_env))
                p.setPen(QPen(g_col, 0.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                for ang_deg in (-90.0, 30.0, 150.0):
                    rad = math.radians(ang_deg)
                    r_len = 86.0 * (0.45 + 0.55 * guide_env)
                    p.drawLine(
                        QPointF(100.0 - r_len * 0.35 * math.cos(rad), 100.0 - r_len * 0.35 * math.sin(rad)),
                        QPointF(100.0 + r_len * math.cos(rad), 100.0 + r_len * math.sin(rad)),
                    )

            w_grad = QLinearGradient(36.0, 28.0, 164.0, 172.0)
            wa_hi = round((172 if dark else 120) * wire_fade)
            wa_lo = round((56 if dark else 38) * wire_fade)
            if dark:
                w_grad.setColorAt(0.0, QColor(255, 255, 255, wa_hi))
                w_grad.setColorAt(1.0, QColor(200, 204, 218, wa_lo))
            else:
                w_grad.setColorAt(0.0, QColor(24, 24, 32, wa_hi))
                w_grad.setColorAt(1.0, QColor(72, 72, 86, wa_lo))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(w_grad, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            sub_l, tip_l = _trace_polyline(self._wire_pts_l, wire_draw)
            sub_r, tip_r = _trace_polyline(self._wire_pts_r, wire_draw)
            p.drawPath(sub_l)
            p.drawPath(sub_r)

            y_draw = _ease_out_cubic(_clamp01((anim - 0.08) / 0.22))
            if y_draw > 0.01:
                y_col = QColor(255, 255, 255, round(wa_hi * 0.58)) if dark else QColor(32, 32, 40, round(wa_hi * 0.52))
                p.setPen(QPen(y_col, 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                sub_y, _ = _trace_polyline(self._wire_pts_y, y_draw)
                p.drawPath(sub_y)

            # 双层铂金笔锋光点（仅在 0.00→0.28 勾勒进行时点亮）
            if anim < 0.28:
                tip_env = math.sin(math.pi * _clamp01(anim / 0.28))
                for tip in (tip_l, tip_r):
                    if tip is None:
                        continue
                    tg = QRadialGradient(tip, 8.5)
                    tc = QColor(255, 255, 255, round((185 if dark else 120) * tip_env)) if dark else QColor(30, 30, 38, round(105 * tip_env))
                    tg.setColorAt(0.0, tc)
                    tg.setColorAt(0.35, QColor(tc.red(), tc.green(), tc.blue(), round(tc.alpha() * 0.42)))
                    tg.setColorAt(1.0, QColor(tc.red(), tc.green(), tc.blue(), 0))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(tg)
                    p.drawEllipse(tip, 8.5, 8.5)
            p.restore()

        # 工作室主高光随进度与持续微光时钟柔顺漂移，finish 时平滑衰减至零
        amb_drift = math.sin(self._ambient_ms * 0.0016) * 3.6 * self._ambient_blend
        drift_x = 12.0 * math.sin(math.pi * anim) + amb_drift
        drift_y = 4.0 * math.sin(math.pi * anim) + amb_drift * 0.35

        # 切缝液态流光与全切面掠光：0.54→0.94 主掠光（随动画播一遍）；
        # 动画播完后、宿主未就绪期间，循环轻柔呼应
        slit_u = -1.0
        slit_strength = 1.0
        if 0.54 <= anim <= 0.94:
            slit_u = _ease_in_out_sine((anim - 0.54) / 0.40)
        elif anim >= 0.98 and self._ambient_blend > 0.01:
            cycle = (self._ambient_ms % 2200.0) / 2200.0
            if cycle <= 0.72:
                slit_u = _ease_in_out_sine(cycle / 0.72)
                slit_strength = 0.72 * self._ambient_blend

        # —— 2A. 左侧立面（沿左下 30° 轴 24px 舒展微缩放归位） ——
        if left_t > 0.004:
            p.save()
            p.setOpacity(left_t)
            p.translate(-20.8 * (1.0 - left_t), 12.0 * (1.0 - left_t))
            f_scale = 0.91 + 0.09 * left_t
            p.translate(100.0, 100.0)
            p.scale(f_scale, f_scale)
            p.translate(-100.0, -100.0)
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
                sx = 8.0 + 190.0 * slit_u
                sheen_l = QLinearGradient(sx - 28.0, 58.0, sx + 28.0, 168.0)
                sheen_l.setColorAt(0.0, QColor(255, 255, 255, 0))
                sheen_l.setColorAt(0.5, QColor(255, 255, 255, round((68 if dark else 58) * slit_strength)))
                sheen_l.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(32.0, 60.0, 72.0, 114.0), sheen_l)
                p.restore()
            p.restore()

        # —— 2B. 右下切面（沿右下 30° 轴 24px 舒展归位，精准留出 18.5px 建筑切缝） ——
        if right_t > 0.004:
            p.save()
            p.setOpacity(right_t)
            p.translate(20.8 * (1.0 - right_t), 12.0 * (1.0 - right_t))
            f_scale = 0.91 + 0.09 * right_t
            p.translate(100.0, 100.0)
            p.scale(f_scale, f_scale)
            p.translate(-100.0, -100.0)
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
                sx = 8.0 + 190.0 * slit_u
                sheen_r = QLinearGradient(sx - 26.0, 82.0, sx + 26.0, 172.0)
                sheen_r.setColorAt(0.0, QColor(255, 255, 255, 0))
                sheen_r.setColorAt(0.5, QColor(255, 255, 255, round((62 if dark else 54) * slit_strength)))
                sheen_r.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(98.0, 80.0, 68.0, 96.0), sheen_r)
                p.restore()

            lip_grad = QLinearGradient(100.0, 118.5, 162.0, 82.5)
            if dark:
                lip_grad.setColorAt(0.0, QColor(62, 62, 72, 64))
                lip_grad.setColorAt(0.55, QColor(168, 168, 184, 164))
                lip_grad.setColorAt(1.0, QColor(226, 226, 236, 224))
            else:
                lip_grad.setColorAt(0.0, QColor(180, 180, 194, 70))
                lip_grad.setColorAt(0.55, QColor(218, 218, 228, 180))
                lip_grad.setColorAt(1.0, QColor(246, 246, 250, 240))
            p.setPen(QPen(lip_grad, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(101.2, 117.8), QPointF(160.6, 83.5))
            p.restore()

        # —— 2C. 顶面冠盖（沿正上方垂直轴 24px 舒展微缩放落位） ——
        if top_t > 0.004:
            p.save()
            p.setOpacity(top_t)
            p.translate(0.0, -24.0 * (1.0 - top_t))
            f_scale = 0.91 + 0.09 * top_t
            p.translate(100.0, 100.0)
            p.scale(f_scale, f_scale)
            p.translate(-100.0, -100.0)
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
                top_glow.setColorAt(0.0, QColor(255, 255, 255, 155))
                top_glow.setColorAt(0.55, QColor(255, 255, 255, 36))
                top_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
            else:
                top_glow.setColorAt(0.0, QColor(255, 255, 255, 118))
                top_glow.setColorAt(0.55, QColor(255, 255, 255, 26))
                top_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillPath(self._top_path, top_glow)

            if 0.0 <= slit_u <= 1.0:
                p.save()
                p.setClipPath(self._top_path)
                sx = 8.0 + 190.0 * slit_u
                sheen = QLinearGradient(sx - 30.0, 26.0, sx + 30.0, 102.0)
                sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
                sheen.setColorAt(0.5, QColor(255, 255, 255, round((128 if dark else 108) * slit_strength)))
                sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.fillRect(QRectF(28.0, 22.0, 144.0, 86.0), sheen)
                p.restore()
            p.restore()

        # —— 2D. 锁合后切缝核心光晕 + 精微棱线高光 + 切缝液态流光火彩 ——
        lock_alpha = min(top_t, left_t, right_t)
        if lock_alpha > 0.25:
            p.save()
            p.setOpacity(lock_alpha)

            # 锁合瞬间在切缝内绽放一次极克制的珍珠柔光（0.45 → 0.68）
            if 0.45 <= anim <= 0.68:
                bloom_u = (anim - 0.45) / 0.23
                bloom_env = max(0.0, math.sin(math.pi * bloom_u)) ** 1.3
                caustic = QRadialGradient(QPointF(126.0, 99.0), 30.0)
                caustic_a = round((58 if dark else 26) * bloom_env)
                caustic.setColorAt(0.0, QColor(255, 255, 255, caustic_a))
                caustic.setColorAt(0.5, QColor(240, 244, 255, round(caustic_a * 0.26)))
                caustic.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(caustic)
                p.drawEllipse(QPointF(126.0, 99.0), 30.0, 20.0)

            ridge_peak = round((238 if dark else 210) * (0.84 + 0.16 * math.sin(math.pi * anim)))
            ridge = QLinearGradient(39.0, 64.5, 100.0, 100.0)
            ridge.setColorAt(0.0, QColor(255, 255, 255, ridge_peak))
            ridge.setColorAt(0.68, QColor(255, 255, 255, round(ridge_peak * 0.46)))
            ridge.setColorAt(1.0, QColor(255, 255, 255, 34))
            p.setPen(QPen(ridge, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(38.9, 64.7), QPointF(100.0, 100.0))

            if 0.0 <= slit_u <= 1.0:
                pulse_env = math.sin(math.pi * slit_u) * slit_strength
                for (x0, y0, x1, y1, width, scale_a) in (
                    (101.2, 117.8, 160.6, 83.5, 2.3, 1.00),
                    (101.2, 99.4, 160.2, 65.4, 1.45, 0.60),
                ):
                    seg_a = max(0.0, slit_u - 0.28)
                    seg_b = min(1.0, slit_u + 0.18)
                    ax = x0 + (x1 - x0) * seg_a
                    ay = y0 + (y1 - y0) * seg_a
                    bx = x0 + (x1 - x0) * seg_b
                    by = y0 + (y1 - y0) * seg_b
                    slit_beam = QLinearGradient(ax, ay, bx, by)
                    beam_a = round((255 if dark else 245) * pulse_env * scale_a)
                    slit_beam.setColorAt(0.0, QColor(255, 255, 255, 0))
                    slit_beam.setColorAt(0.62, QColor(255, 255, 255, beam_a))
                    slit_beam.setColorAt(1.0, QColor(255, 255, 255, 0))
                    p.setPen(QPen(slit_beam, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(QPointF(ax, ay), QPointF(bx, by))

                px = 101.2 + (160.6 - 101.2) * slit_u
                py = 117.8 + (83.5 - 117.8) * slit_u
                spark_r = 13.0 if dark else 10.5
                spark = QRadialGradient(QPointF(px, py), spark_r)
                spark_a = round((145 if dark else 124) * pulse_env)
                spark.setColorAt(0.0, QColor(255, 255, 255, spark_a))
                spark.setColorAt(0.45, QColor(255, 255, 255, round(spark_a * 0.30)))
                spark.setColorAt(1.0, QColor(255, 255, 255, 0))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(spark)
                p.drawEllipse(QPointF(px, py), spark_r, spark_r)

            p.restore()

        p.restore()

    def _paint_progress(self, p: QPainter, w: int, h: int, dark: bool, prog: float):
        """底部**一条** 2px 进度线：长度 = 真实进度，等待期间一道流光从头扫到尾。

        只有一条线：不再画「全宽暗轨道 + 局部亮填充」两层（那在录屏里读成两条线），
        不再在填充段里叠一段宽渐变（那会把一条线切成明暗几截），也不再画端点光晕
        （那是个独立的小圆点）。整条线亮度均匀，流光只提亮、不改变线长。

        **几何一律吸附物理像素。** 任何落在半像素上的边缘都会被抗锯齿摊成一串
        半透明台阶——放大看左端就是一截发虚的灰头。这里把 x / y / 宽 / 高全部
        ``round`` 到物理像素再画。

        **两端圆润，且线高取偶数物理像素。** 线是一个胶囊（两端半圆）。但 2 逻辑像素
        在 150% 下只有 3 物理像素，半圆半径 1.5 物理像素只够过渡 1 列像素——实测端头
        就是「124/208/124」，肉眼看仍是方头。要真正读出圆润，线高必须给到 4 物理像素
        以上（半径 2px 才过渡得出弧）。所以线高按**物理像素取偶数**（150% 下是 4px
        = 2.67 逻辑像素），宁可在 100% 屏上略粗一点，也不能在高分屏上退化成方头。
        """
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

        def snap(v: float) -> float:
            """把逻辑坐标吸附到最近的物理像素边界。"""
            return round(v * dpr) / dpr

        track_w = snap(min(140.0, w * 0.39))
        # 线高：物理像素取偶数且不低于 4，圆头才过渡得出弧；100% 屏上是 4 逻辑像素。
        phys_h = max(4, int(round(2.0 * dpr)))
        if phys_h % 2:
            phys_h += 1
        track_h = phys_h / dpr
        track_x = snap((w - track_w) * 0.5)
        # 以原来 2 逻辑像素线的中心为基准重新居中，加粗后不会整体下移
        track_y = snap(h - 38.0 - (track_h - 2.0) * 0.5)

        fill_w = max(0.0, snap(track_w * prog))
        if fill_w <= 0.0:
            return

        line_rect = QRectF(track_x, track_y, fill_w, track_h)
        # 胶囊：半径 = 高度的一半；填充还很短时半径跟着收缩，避免圆角互相吃掉
        radius = min(track_h * 0.5, fill_w * 0.5)
        capsule = QPainterPath()
        capsule.addRoundedRect(line_rect, radius, radius)

        p.setPen(Qt.PenStyle.NoPen)
        # 整条线一个纯色：没有渐隐、没有端点光晕。
        if dark:
            ink = QColor(244, 244, 250, 236)
        else:
            ink = QColor(24, 24, 30, 220)
        p.setBrush(ink)
        p.drawPath(capsule)

        # 一道流光从线头扫到线尾并循环：只提亮、不压暗、不改线长。
        # 亮色主题下线是深墨色，流光用「更浅的墨」而不是纯白——纯白会把线挖断。
        # 裁剪走胶囊轮廓，流光不会溢出圆润的两端。
        if self._waiting_for_host:
            sweep = (self._ambient_ms % SHIMMER_PERIOD_MS) / SHIMMER_PERIOD_MS
            band = snap(min(30.0, max(12.0, fill_w * 0.30)))
            head = track_x - band + (fill_w + 2.0 * band) * sweep
            p.save()
            p.setClipPath(capsule)
            glow = QLinearGradient(head - band, track_y, head, track_y)
            if dark:
                peak = QColor(255, 255, 255, 255)
            else:
                peak = QColor(132, 132, 152, 255)
            clear = QColor(peak.red(), peak.green(), peak.blue(), 0)
            glow.setColorAt(0.0, clear)
            glow.setColorAt(0.70, peak)
            glow.setColorAt(1.0, peak)
            p.setBrush(glow)
            p.drawRect(QRectF(head - band, track_y, band, track_h))
            p.restore()

    # ---- 动画时钟（120Hz 真实时间步进 + 无冻结渐近推进） -----------------

    def _logo_alpha(self) -> float:
        t = self._logo_ms
        if t <= 0:
            return 0.0
        if t >= self._logo_in_ms:
            return 1.0
        return _ease_out_cubic(t / self._logo_in_ms)

    @property
    def _waiting_for_host(self) -> bool:
        """宿主还没调 ``finish()``：这段时间用呼吸光韵和扫光证明"还在干活"。"""
        return not self._finishing and not self._exiting

    def _tick(self):
        if not self._clock.isValid():
            self._clock.start()
            self._last_ms = 0
            dt_ms = 8.0
        else:
            now = self._clock.elapsed()
            dt_ms = float(now - self._last_ms) if self._last_ms is not None else 8.0
            self._last_ms = now
            dt_ms = max(1.0, min(28.0, dt_ms))

        self._ambient_ms += dt_ms
        # 动画时间轴独立匀速推进，绝不受进度条的「跳一下停几秒」影响
        self._anim_ms += dt_ms

        if self._exiting:
            if self._exit_start_ms is None:
                self._exit_start_ms = self._ambient_ms
            elapsed_exit = self._ambient_ms - self._exit_start_ms
            # 前 75ms 保持启动卡满不透明，让下层主窗口先平滑显露到位的底面，随后 200ms 丝滑淡出
            hold_ms = 75.0 if self._duration_ms >= 400.0 else 0.0
            if elapsed_exit < hold_ms:
                self.setWindowOpacity(1.0)
                self.update()
                return
            u = _clamp01((elapsed_exit - hold_ms) / max(40.0, self._exit_duration_ms))
            self.setWindowOpacity(max(0.0, (1.0 - u) ** 2.4))
            if u >= 1.0:
                self._exiting = False
                self._timer.stop()
                cb = self._on_fade_finished
                if cb is not None:
                    self._on_fade_finished = None
                    cb()
                self._reveal()
            return

        if self._enter_fade_ms is not None:
            eu = _clamp01(self._ambient_ms / self._enter_fade_ms)
            self.setWindowOpacity(_ease_out_cubic(eu))
            if eu >= 1.0:
                self._enter_fade_ms = None
                self.setWindowOpacity(1.0)

        if self._finishing and self._ambient_blend > 0.0:
            self._ambient_blend = max(0.0, self._ambient_blend - dt_ms / 360.0)

        # 临界阻尼弹簧的**解析解**（闭式），不是欧拉积分：欧拉在 ω·dt 较大时会发散
        # （实测第一帧就直接冲到目标），解析解无条件稳定，dt 再大也只是步子粗。
        # x 是「距目标的差距」，v 是它的变化率。
        #
        # ω 单位是 **1/ms**（dt 也是 ms）：临界阻尼 95% 落位 ≈ 4.74/ω，所以
        # ω = 4.74 / settle_ms ≈ 0.011。写错成 1000/settle_ms 会让 exp(-ω·dt)
        # 变成 exp(-19)——一帧就收敛，等于没有缓动。
        def spring(x: float, v: float, settle_ms: float, dt: float) -> tuple[float, float]:
            omega = 4.74 / settle_ms
            e = math.exp(-omega * dt)
            c = x + (v + omega * x) * dt
            return e * c, e * (v - omega * (v + omega * x) * dt)

        if not self._finishing:
            # 真实阶段驱动：进度只在宿主上报了新阶段时才前进，追到位就停在那里——
            # 不谎报、也不「爬到 95% 再死等」。
            #
            # 追赶用**临界阻尼弹簧**而不是「gap / 240ms 匀速」：匀速追赶是起步就全速、
            # 到点硬刹停，看起来就是「窜上去」；临界阻尼起步加速、接近目标时自然减速，
            # 落点没有顿挫。``_progress_rate`` 是弹簧速度，跨阶段连续继承，不会因为
            # 换了目标而速度突变。
            ceiling = min(HOLD_CEILING, self._target)
            gap = ceiling - self._progress
            if gap > 1e-5 or abs(self._progress_rate) > 1e-5:
                gap, rate = spring(gap, -self._progress_rate, BUMP_SETTLE_MS, dt_ms)
                self._progress = ceiling - gap
                self._progress_rate = -rate
                if self._progress > ceiling:
                    # 不许越过宿主报的真实阶段
                    self._progress = ceiling
                    self._progress_rate = min(0.0, self._progress_rate)
            else:
                self._progress = ceiling
                self._progress_rate = 0.0
        else:
            # 收尾同样走弹簧，速度从等待段连续继承过来——``finish()`` 那一刻不会
            # 从静止突然起步，也不会把等待段的速度清零后重新猛冲。
            gap = 1.0 - self._progress
            if gap > 1e-5 or self._progress_rate > 1e-5:
                gap, rate = spring(gap, -self._progress_rate, FINISH_SETTLE_MS, dt_ms)
                self._progress = min(1.0, 1.0 - gap)
                self._progress_rate = -rate
            else:
                self._progress = 1.0
                self._progress_rate = 0.0

        # 同步推进 _logo_ms（跟动画时钟走，与三面合拢段 0.00→0.48 保持一致）
        if self._logo_ms < self._logo_in_ms:
            anim_u = _clamp01(self._anim_ms / ANIM_DURATION_MS)
            target_logo_ms = round(min(1.0, anim_u / 0.48) * self._logo_in_ms)
            self._logo_ms = max(self._logo_ms, min(self._logo_in_ms, target_logo_ms))

        # 进度抵达 100% **且**动画已播完，才短暂停驻后丝滑淡出——动画没播完就淡出
        # 会把开场编排截断，那比多等几百毫秒难看得多。
        anim_done = self._anim_ms >= ANIM_DURATION_MS
        if self._finishing and self._progress >= 1.0 and anim_done and not self._fade_scheduled:
            self._schedule_fade()

        self.update()

    def _schedule_fade(self):
        self._fade_scheduled = True
        pause_ms = 45 if self._duration_ms >= 400 else 16
        QTimer.singleShot(pause_ms, self, self._fade_out)

    def _fade_out(self):
        if self._exiting:
            return
        self._exiting = True
        self._exit_start_ms = self._ambient_ms
        self._exit_duration_ms = 240.0 if self._duration_ms >= 400 else 120.0
        if not self._timer.isActive():
            self._timer.start()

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

    from codepulse.desktop.shell.desktop_launch import (
        apply_app_icon, apply_windows_window_icon, configure_windows_app_id,
    )

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.argtypes = ()
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel32.SetPriorityClass.restype = wintypes.BOOL
            # 略微提升启动卡独立渲染进程优先级，避免主进程拉起 Chromium 时被抢占掉帧
            kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00008000)
        except Exception:  # noqa: BLE001
            pass

    configure_windows_app_id()
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv[:1])
    apply_app_icon(app)

    splash = SplashScreen()
    splash._forced_dark = (args.theme == "dark")
    apply_app_icon(None, splash)
    splash._duration_ms = 600.0
    splash.setWindowOpacity(0.0)
    splash._enter_fade_ms = 220.0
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
    splash._on_fade_finished = _emit_done

    bridge = _StdinBridge()

    def _on_cmd(payload: dict) -> None:
        cmd = payload.get("cmd")
        if cmd == "bump":
            splash.bump(float(payload.get("to", 0.0)))
        elif cmd == "finish":
            splash.bump(1.0)
            splash._finishing = True
            # 淡出交给 _tick：等「进度走满 + 动画播完」都满足再走。
        elif cmd == "close":
            splash._timer.stop()
            splash.close()
            app.quit()

    bridge.command.connect(_on_cmd)
    bridge.start()

    splash.show()
    apply_windows_window_icon(splash)
    # 进度条由宿主上报的真实阶段驱动（bump）；这里**不**预先爬到 0.95——那会让
    # 进度条在主窗口构造的十几秒里变成一条死线。宿主上屏时会 bump(0.15)。
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(_run_child_splash(sys.argv[1:]))


__all__ = ["SplashScreen"]
