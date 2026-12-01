"""刷新图标的转圈反馈：点下去就转，真正加载完才落定。

工具条上的刷新/重载图标都是 `QPushButton` + `QIcon`：点下去除了图标按下的底色，
没有任何"我在做事"的反馈，慢一点的重读（git 变更、Chromium 重载网页）看起来就像
没点中。这里给按钮挂一个旋转器：按下开始转，`ready()` 返回真（后台任务真的结束）
才收尾——不是按固定时长转一圈，任务没完就一直转。

旋转**不能**拿静态位图去转：18px 的图标只有 27 个物理像素，`QPainter` 旋转一张
位图会让弧线和箭头立刻糊成毛边（这也是设计稿对比里"视频更精致清晰"的来源）。
每帧把 `<g transform="rotate(θ 12 12)">` 包进 SVG 再按当前 dpr 重新栅格，任何角度
都是同一套矢量描边；缓停只走到下一个整圈，图标最终停在正位，不歪着。

只依赖 theme 包（`svg_icon` + `desktop_theme`），不 import 工作台，避免与
`desktop_workspace` 成环；图标主体由调用方以 SVG 字符串传入。
"""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QIcon
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.svg_icon import render_svg, wrap_body

# 60fps 的帧间隔。刷新按钮只有 26px，重画一张 27px 的矢量图比一次样式表重绘还便宜。
FRAME_MS = 16
# 一整圈的时间。快到让人看出"它在转"，慢到每一帧的弧线位置都分得清（约 0.52s/圈）。
REV_MS = 520.0
# 任务瞬间完成时也要让人看见它在转：这段时间内不落定，约半圈多一点。
FLOOR_MS = 420
# 兜底：回调丢了（线程被取消、页面卡死）也不能永远转下去。
CEILING_MS = 15000
# 缓停：每帧吃掉剩余角度的 30%，最少 2°——最后几度不会拖成慢动作。
SETTLE_RATIO = 0.30
SETTLE_MIN = 2.0
# 逐帧位图缓存上限：按整度缓存，一圈 360 张，换色/换 dpr 时清空重来。
FRAME_CACHE_LIMIT = 400


class IconSpinner(QObject):
    """挂在图标按钮上的旋转器：`start()` 开始转，`ready()` 为真后缓停到正位。"""

    def __init__(self, button, body, *, icon_size=18, color_role="muted", restore=None):
        super().__init__(button)
        self._button = button
        self._body = body
        self._size = max(1, int(icon_size))
        self._role = color_role
        self._restore = restore
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._angle = 0.0
        self._target = 0.0
        self._phase = ""
        self._ready = None
        self._on_settle = None
        self._started = 0.0
        self._floor = FLOOR_MS / 1000.0
        self._ceiling = CEILING_MS / 1000.0
        self._frames: dict[tuple[int, str, float], object] = {}

    # ── 对外 ──────────────────────────────────────────────
    @property
    def spinning(self) -> bool:
        return self._phase != ""

    def start(self, ready=None, *, floor_ms=FLOOR_MS, ceiling_ms=CEILING_MS, on_settle=None):
        """开始转。`ready()` 每一帧都会被问一次，返回真就开始缓停。

        `on_settle` 在落定那一刻跑一次：需要"刷新完再说"的回执（状态条、提示）
        都挂在这里，而不是按下按钮就喊"已刷新"。

        这里**不**看 `theme.animation_enabled()`：那个开关管的是壁纸特效，默认
        关着；而转圈是"我在做事"的状态指示，关掉特效的人更需要它。
        """
        if not isValid(self._button):
            return
        self._ready = ready
        self._on_settle = on_settle
        self._started = time.monotonic()
        self._floor = max(0.0, float(floor_ms) / 1000.0)
        self._ceiling = max(self._floor, float(ceiling_ms) / 1000.0)
        self._angle = 0.0
        self._phase = "spin"
        self._paint(0.0)
        if not self._timer.isActive():
            self._timer.start()

    def stop(self):
        """立刻落定（不再转，图标回到正位）。"""
        if self._phase:
            self._finish()

    # ── 动画 ──────────────────────────────────────────────
    def _tick(self):
        if not isValid(self._button) or not self._button.isVisible():
            # 按钮被藏起来（切标签页、收起面板）时没人看得到转圈：别再占着 60fps。
            self._finish()
            return
        if self._phase == "spin":
            elapsed = time.monotonic() - self._started
            self._angle += 360.0 * FRAME_MS / REV_MS
            if elapsed >= self._ceiling or (elapsed >= self._floor and self._is_ready()):
                self._phase = "settle"
                self._target = math.ceil(self._angle / 360.0) * 360.0
                if self._target <= self._angle:
                    self._finish()
                    return
        elif self._phase == "settle":
            gap = self._target - self._angle
            if gap <= 0.5:
                self._finish()
                return
            self._angle += max(SETTLE_MIN, gap * SETTLE_RATIO)
        else:
            self._timer.stop()
            return
        self._paint(self._angle)

    def _is_ready(self):
        if self._ready is None:
            return True
        try:
            return bool(self._ready())
        except Exception:
            # 判据自己炸了（控件已销毁之类）就当任务结束：转圈不能因此永远转下去。
            return True

    def _finish(self):
        self._timer.stop()
        self._phase = ""
        self._angle = 0.0
        self._target = 0.0
        self._frames.clear()
        if isValid(self._button) and self._restore is not None:
            try:
                self._restore()
            except RuntimeError:
                pass
        on_settle, self._on_settle = self._on_settle, None
        if on_settle is not None:
            try:
                on_settle()
            except RuntimeError:
                pass

    # ── 绘制 ──────────────────────────────────────────────
    def _paint(self, angle):
        degree = int(round(angle)) % 360
        color = theme.token(self._role)
        try:
            dpr = round(float(self._button.devicePixelRatioF()) or 1.0, 2)
        except RuntimeError:
            return
        key = (degree, color, dpr)
        pixmap = self._frames.get(key)
        if pixmap is None:
            if degree:
                body = f'<g transform="rotate({degree} 12 12)">{self._body}</g>'
            else:
                body = self._body
            pixmap = render_svg(wrap_body(body, color), dpr=dpr,
                                width=self._size, height=self._size, cache=False)
            if len(self._frames) >= FRAME_CACHE_LIMIT:
                self._frames.clear()
            self._frames[key] = pixmap
        self._button.setIcon(QIcon(pixmap))


def attach_spinner(button, body, *, icon_size=18, color_role="muted", restore=None):
    """给按钮挂一个旋转器，并记在按钮上供 `spinner_for()` 取回。"""
    spinner = IconSpinner(button, body, icon_size=icon_size, color_role=color_role,
                          restore=restore)
    button._icon_spinner = spinner
    return spinner


def spinner_for(widget):
    """取按钮上的旋转器；不是图标工具按钮（或已经销毁）就给 None。"""
    if widget is None or not isValid(widget):
        return None
    spinner = getattr(widget, "_icon_spinner", None)
    return spinner if isinstance(spinner, IconSpinner) else None
