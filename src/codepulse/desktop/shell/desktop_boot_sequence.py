"""原生启动序列：黑幕 → 过曝洗白 → 技术档案底板 → 五步授权 → 色散揭幕。

这是 ``desktop_boot_animation.VideoBootSplash`` 的**矢量版**：不放视频，六幕全部
用 QPainter 现画。参考实现是 DSH 的 ``dsh-startup-screen`` 插件（Hypergryph 式
开机序列），这里把它的版式、配色、时序与文案结构搬过来，品牌换成 CodePulse。

为什么不用视频
--------------

影片要解码、要等首帧、要 Media Foundation，还要在阻塞构造主窗口时冻在最后一
帧；矢量化之后这些全没了——首帧就是 ``show()`` 那一刻，任何 DPI 都锐利，主题
切换不用换素材，文字随时能改。

六幕
----

============  ==========================================================
幕            内容
============  ==========================================================
1 黑幕        纯黑，中央「代码脉搏 / CODEPULSE / CODEPULSE AGENT」逐行亮起，
              一道扫光从左划到右
2 洗白        白幕过曝到 1.0，随后档案底板淡入、白幕与黑幕一起退掉
3 底板        暖白（深色档是暗底）"技术档案"版式：左上品牌块滑入、右下页脚、
              右上「STEP 0n / 06」、底部进度条、四周内框线、竖向栅格
4 授权        五步状态行：中文大字 + 等宽英文副标题 + 底部长日志，
              第 1、2 步等用户确认（按钮 / Enter / 空格 / 点击）
5 准星        中央环形准星缓慢自转，缺口恒在正下方；第五步开始扫
6 揭幕        WELCOME TO / [CODEPULSE] / 徽标 → 青红色散故障 → 光晕炸开 →
              机位后撤淡出，露出主窗口
============  ==========================================================

三条与视频版共用的契约
----------------------

* ``when_ready(cb)``：序列走到揭幕前触发一次，宿主在那时才构造主窗口
  （构造阻塞 GUI 线程，边播边构造会冻住画面）。
* ``finish(window)``：把主窗口垫在下面再淡出，绝不先露桌面。
* ``bump`` / ``set_message`` 保留成 no-op，``desktop_glass.main()`` 不用分支。

随时可跳：右上角跳过按钮、Esc、点击任意处——跳过后直接进揭幕，不等动画。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from codepulse.desktop import ASSETS

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor, QCursor, QFont, QFontMetricsF, QGuiApplication, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

BRAND_SVG = ASSETS / "brand-mark.svg"

# 兜底：万一某个状态卡住（定时器被系统挂起、异常中断），到点直接揭幕。
STALL_MS = 45_000
FADE_MS = 420
# 揭幕时整个机位后撤：缩放 1.0 → 1.035，同时淡出。
HANDOFF_SCALE = 0.035

# 与 desktop_panels._preference_key(...) 同键名，见 desktop_boot_animation 的说明。
SPEED_KEY = "preferences/boot_sequence_speed"
THEME_KEY = "preferences/boot_sequence_theme"
# 满速跑完约 13 秒；1.35 倍压到 10 秒上下，是"看得完又不烦"的档位。
DEFAULT_SPEED = 1.35


def _stored(settings, key: str) -> str:
    """QSettings 往返会把数字/布尔变成字符串，统一在这里解析。"""
    if settings is None:
        return ""
    raw = settings.value(key, None)
    return "" if raw is None else str(raw).strip().lower()


def boot_speed(settings) -> float:
    """序列倍速，0.35~3。读不到/写错就用默认档。"""
    try:
        value = float(_stored(settings, SPEED_KEY))
    except (TypeError, ValueError):
        return DEFAULT_SPEED
    return max(0.35, min(3.0, value))


def boot_theme(settings) -> str:
    """``light`` / ``dark`` / ``auto``（跟随应用主题，默认）。"""
    value = _stored(settings, THEME_KEY)
    if value in {"light", "dark"}:
        return value
    from codepulse.desktop.theme import desktop_theme as theme
    return "dark" if theme.is_dark() else "light"


@dataclass(frozen=True)
class Step:
    """一步授权。`action` 是 `grant` / `confirm` 时要等用户点头。"""

    zh: str
    en: str
    log: str
    log_en: str
    badge: str
    progress: float
    hold: int = 1200
    action: str = "auto"
    button_zh: str = ""
    button_en: str = ""


STEPS: tuple[Step, ...] = (
    Step("需要访问许可", "ACCESS PERMISSION REQUIRED", "等待用户授权…",
         "AWAITING OPERATOR CONSENT", "AUTHORIZATION", 0.34, 900, "grant",
         "授予访问权限", "GRANT ACCESS"),
    Step("身份资料确认", "IDENTITY VERIFICATION", "核对身份资料…",
         "MATCHING OPERATOR RECORD", "IDENTITY", 0.50, 700, "confirm",
         "确认身份", "CONFIRM IDENTITY"),
    Step("接收访问需求", "ACCESS REQUEST RECEIVED", "接收访问需求，建立会话通道…",
         "HANDSHAKE ESTABLISHED", "REQUEST", 0.66, 1200),
    Step("开始读取权限", "PERMISSION READ STARTED", "开始读取权限，索引工作区与会话…",
         "READING PERMISSION SET", "READ", 0.80, 1200),
    Step("读取完毕 · 核验通过", "READ COMPLETE · VERIFIED", "读取完毕，核验通过，权限已授予",
         "PERMISSION AUTHORIZED", "VERIFY", 0.93, 1600),
)


@dataclass
class BootCopy:
    """文案。默认取 CodePulse 自己的品牌，和 `dsh-startup-screen` 的槽位一一对应。"""

    identity: str = "OPERATOR"
    identity_id: str = "0087"
    access_level: str = "3"
    brand1: str = "CODEPULSE"
    brand2: str = "THINK · BUILD · SHIP"
    brand3: str = "AGENT OS"
    org_zh: str = "代码脉搏"
    org_en: str = "CODEPULSE"
    org_sub: str = "CODEPULSE AGENT"
    welcome_box: str = "CODEPULSE"
    footer: str = "POWERED BY CODEPULSE"
    accent: str = "#ff7500"
    glitch_a: str = "#ff3b30"
    glitch_b: str = "#2971b8"
    tags: tuple[str, ...] = field(default_factory=lambda: (
        "SESSION", "WORKSPACE", "TOOLS", "MODEL", "PERMISSION"))


def _light_palette() -> dict:
    """暖白「技术档案」档：参考片原色。"""
    return {
        "bg": QColor("#e5e3df"),
        "bg2": QColor("#eceae6"),
        "ink": QColor("#0a0a0a"),
        "ink_soft": QColor("#3a3936"),
        "muted": QColor("#7a7873"),
        "hair": QColor(10, 10, 10, 42),
        "hair_soft": QColor(10, 10, 10, 20),
        "box_bg": QColor("#0a0a0a"),
        "box_ink": QColor("#ffffff"),
        "flash": QColor("#ffffff"),
        "dark": False,
    }


def _dark_palette() -> dict:
    """暗色档：版式一模一样，只换底色与文字反相。"""
    return {
        "bg": QColor("#131418"),
        "bg2": QColor("#0b0c0f"),
        "ink": QColor("#f3f2ef"),
        "ink_soft": QColor("#cbc9c3"),
        "muted": QColor("#8b887f"),
        "hair": QColor(243, 242, 239, 52),
        "hair_soft": QColor(243, 242, 239, 22),
        "box_bg": QColor("#f3f2ef"),
        "box_ink": QColor("#0a0a0a"),
        "flash": QColor("#ffffff"),
        "dark": True,
    }


# 时间线里 `yield ACTION` 表示"等用户确认"，其余 yield 是绝对毫秒截止点。
ACTION = "action"


class BootSequence(QWidget):
    """全屏原生启动序列。构造即完成，``show()`` 才开始跑时间线。"""

    def __init__(self, copy: BootCopy | None = None, parent=None, *,
                 speed: float = 1.0, dark: bool = False, allow_skip: bool = True,
                 require_interaction: bool = True, seed: int | None = None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.SplashScreen
        )
        # 每一帧都画满，别让 Qt 先擦底色（否则会闪一下窗口底）。
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.BlankCursor)

        self.copy = copy or BootCopy()
        self.speed = max(0.35, min(3.0, float(speed)))
        self.dark = bool(dark)
        self.allow_skip = bool(allow_skip)
        self.require_interaction = bool(require_interaction)
        self._rng = random.Random(seed)

        self._mark = QSvgRenderer(str(BRAND_SVG)) if BRAND_SVG.exists() else None
        self._noise = self._build_noise()

        # ---- 时间线状态 ----
        self._clock = QElapsedTimer()
        self._clock.start()
        self._gen = None
        self._deadline = 0
        self._pending_action = False
        self._action_done = False
        self._anims: dict[str, tuple[int, int]] = {}
        self._finished = False
        self._ready_fired = False
        self._on_ready = None
        self._window = None
        self._fade_start = 0

        # ---- 画面状态 ----
        self._act = "black"
        self._brand = 0.0          # 黑幕三行的整体进度 0..1
        self._sweep = -1.0         # 扫光位置 0..1，-1 = 还没开始
        self._wash = 0.0           # 过曝白幕
        self._plate = 0.0          # 档案底板
        self._chrome = 0.0         # 品牌块/页脚/内框
        self._progress = 0.0
        self._progress_target = 0.0
        self._step_index = -1
        self._step_progress = 0.0
        self._ring = 0.0           # 准星角度
        self._ring_on = 0.0
        self._hex_on = 0.0
        self._welcome = 0.0
        self._glitch = 0.0
        self._bloom = 0.0
        self._flash = 0.0
        self._handoff = 0.0
        self._caret = 0.0
        self._log_typed = 0.0

        self._ticker = QTimer(self)
        self._ticker.setInterval(16)
        self._ticker.timeout.connect(self._tick)
        self._guard = QTimer(self)
        self._guard.setSingleShot(True)
        self._guard.setInterval(STALL_MS)
        self._guard.timeout.connect(self._finish)

    # ---- 对外接口（与 SplashScreen / VideoBootSplash 对齐） -------------

    def show(self) -> None:
        self._place_on_screen()
        self.showFullScreen()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        self._clock.restart()
        self._gen = self._timeline()
        self._deadline = 0
        self._ticker.start()
        self._guard.start()

    def set_message(self, text: str) -> None:
        """与 ``SplashScreen.set_message`` 同签名；序列不显示外部进度。"""

    def bump(self, to: float, message: str | None = None) -> None:
        """与 ``SplashScreen.bump`` 同签名；序列自己的进度条由时间线驱动。"""

    def when_ready(self, callback) -> None:
        """序列走到揭幕前触发一次，宿主此时构造主窗口。"""
        self._on_ready = callback
        if self._ready_fired:
            callback()

    def finish(self, window, *, minimum_ms: int = 0) -> None:
        """主窗口已就绪：垫在下面，然后淡出收场（幂等）。"""
        self._window = window
        if self._finished:
            self._reveal_window()
            return
        self._finish(fire_ready=False)

    # ---- 时间线 -------------------------------------------------------

    def _ms(self, base: int) -> int:
        return max(0, int(round(base / self.speed)))

    def _at(self, base: int) -> int:
        return self._clock.elapsed() + self._ms(base)

    def _anim(self, key: str, duration: int) -> None:
        self._anims[key] = (self._clock.elapsed(), self._ms(duration))

    def _ease(self, key: str) -> float:
        """0..1 的过渡进度（cubic ease-out）。键没登记过就是 0。"""
        span = self._anims.get(key)
        if span is None:
            return 0.0
        start, duration = span
        if duration <= 0:
            return 1.0
        t = (self._clock.elapsed() - start) / duration
        t = max(0.0, min(1.0, t))
        return 1 - (1 - t) ** 3

    def _linear(self, key: str) -> float:
        span = self._anims.get(key)
        if span is None:
            return 0.0
        start, duration = span
        if duration <= 0:
            return 1.0
        return max(0.0, min(1.0, (self._clock.elapsed() - start) / duration))

    def _sync(self) -> None:
        """把过渡进度同步成画面状态。所有颜色/透明度都在 paintEvent 现读，这里只
        算"到第几帧了"，所以主题切换、速度改动都不会留下陈旧值。"""
        self._brand = self._ease("brand")
        self._wash = max(0.0, self._ease("wash_in") - self._ease("wash_out"))
        self._plate = self._ease("plate_in")
        self._chrome = self._ease("chrome")
        self._welcome = self._ease("welcome")
        self._glitch = self._ease("glitch")
        self._bloom = self._ease("bloom")
        self._flash = max(0.0, self._ease("flash") - self._ease("flash_out"))

    def _timeline(self):
        """六幕的生成器。yield 绝对毫秒截止点，或 ``ACTION`` 等用户确认。"""
        # ── 第一幕：黑幕 ──────────────────────────────────────────────
        self._act = "black"
        yield self._at(820)
        self._anim("brand", 900)
        yield self._at(240)
        self._anim("tighten", 880)
        yield self._at(880)
        self._anim("sweep", 760)
        yield self._at(760)

        # ── 过场：过曝洗白 ────────────────────────────────────────────
        self._act = "wash"
        self._anim("wash_in", 220)
        yield self._at(260)
        self._anim("plate_in", 900)
        self._anim("wash_out", 720)
        self._anim("black_out", 720)
        yield self._at(760)

        # ── 第三幕：档案底板 ──────────────────────────────────────────
        self._act = "plate"
        self._anim("chrome", 700)
        self._progress_target = 0.12
        yield self._at(700)

        # ── 第四幕：五步授权 ──────────────────────────────────────────
        for index, step in enumerate(STEPS):
            self._enter_step(index, step)
            if step.action != "auto" and self.require_interaction:
                yield ACTION
            yield self._at(step.hold)

        # ── 第五、六幕：揭幕 ──────────────────────────────────────────
        yield from self._finale()

    def _enter_step(self, index: int, step: Step) -> None:
        self._step_index = index
        self._step_progress = 0.0
        self._progress_target = step.progress
        self._anim(f"status{index}", 340)
        self._anim(f"sub{index}", 360)
        self._anim(f"rule{index}", 620)
        self._anim(f"log{index}", 520)
        if step.badge == "VERIFY":
            self._anim("ring", 700)
        if step.badge == "READ":
            self._anim("hex", 700)
        elif "hex" in self._anims and "hex_off" not in self._anims:
            # 码雨只属于"读取权限"那一步，离开就收掉。
            self._anim("hex_off", 300)

    def _finale(self):
        self._act = "finale"
        self._step_index = len(STEPS)
        self._progress_target = 1.0
        self._anim("center_off", 360)
        self._anim("ring_off", 300)
        self._anim("hex_off", 300)
        yield self._at(360)
        self._anim("welcome", 420)
        yield self._at(420)
        self._anim("glitch", 900)
        yield self._at(640)
        self._anim("bloom", 430)
        yield self._at(430)
        self._anim("flash", 90)
        yield self._at(90)
        self._anim("flash_out", 340)
        yield self._at(340)
        # 欢迎语落定 → 交棒构造主窗口 → 机位后撤淡出。
        self._fire_ready()
        self._anim("handoff", 780)
        self._fade_start = self._clock.elapsed()
        yield self._at(780)
        self._finish(fire_ready=False)

    def _tick(self) -> None:
        now = self._clock.elapsed()
        # 逐帧推进的"物理量"：准星、打字机、进度条。
        self._ring = (now / 1000.0) * 9.0
        self._caret = 0.0 if int(now / 530) % 2 else 1.0
        self._progress += (self._progress_target - self._progress) * 0.10
        step = STEPS[self._step_index] if 0 <= self._step_index < len(STEPS) else None
        if step is not None:
            self._step_progress = min(1.0, self._step_progress + 0.035)
        self._log_typed = min(1.0, self._log_typed + 0.06)
        self._sync()

        # 揭幕淡出用真实窗口透明度，交给窗口管理器合成，最稳。
        if self._fade_start > 0:
            t = min(1.0, (now - self._fade_start) / max(1, self._ms(780)))
            self.setWindowOpacity(max(0.0, 1.0 - t))

        self._advance(now)
        self.update()

    def _advance(self, now: int) -> None:
        """把生成器推进到下一个截止点；同一帧可以连续推进多步。"""
        for _ in range(64):
            if self._gen is None:
                return
            if self._pending_action:
                if not self._action_done:
                    return
                self._pending_action = False
                self._action_done = False
            elif now < self._deadline:
                return
            try:
                value = next(self._gen)
            except StopIteration:
                self._gen = None
                return
            except Exception:  # noqa: BLE001 - 时间线出错不能把启动卡死
                self._gen = None
                self._finish()
                return
            if value == ACTION:
                self._pending_action = True
            else:
                self._deadline = int(value)

    # ---- 交棒 ---------------------------------------------------------

    def _fire_ready(self) -> None:
        if self._ready_fired:
            return
        self._ready_fired = True
        callback, self._on_ready = self._on_ready, None
        if callback is not None:
            callback()

    def _finish(self, *, fire_ready: bool = True) -> None:
        if self._finished:
            return
        self._finished = True
        self._guard.stop()
        if fire_ready:
            self._fire_ready()
        self._reveal_window()
        self.setWindowOpacity(1.0)
        self.close()

    def _reveal_window(self) -> None:
        window = self._window
        if window is None:
            return
        window.show()
        window.input.setFocus()

    def _place_on_screen(self) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is not None:
            self.setGeometry(screen.geometry())

    # ---- 交互 ---------------------------------------------------------

    def mousePressEvent(self, event):
        self._skip()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            # Esc 永远是"跳过"，哪怕正停在确认上——它得能当逃跑键用。
            self._skip()
            return
        if key in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._pending_action:
                self._action_done = True
            else:
                self._skip()
            return
        super().keyPressEvent(event)

    def _skip(self) -> None:
        """跳过：直接进揭幕，不等剩余动画。"""
        if self._finished:
            return
        if self._gen is None or self._act == "finale":
            self._finish()
            return
        self._act = "finale"
        self._pending_action = False
        self._action_done = False
        self._gen = self._finale()
        self._deadline = 0

    def closeEvent(self, event):
        self._ticker.stop()
        self._guard.stop()
        super().closeEvent(event)

    # ---- 绘制 ---------------------------------------------------------

    def _palette(self) -> dict:
        return _dark_palette() if self.dark else _light_palette()

    def _u(self, base: float) -> float:
        """版式尺寸按窗口高度缩放：1366×768 与 4K 的观感比例一致。"""
        return base * (self.height() / 900.0)

    def _font(self, kind: str, size: float, weight: int = 400, spacing: float = 0.0) -> QFont:
        from codepulse.desktop.theme.desktop_typography import CODE_FONT_FAMILY, LATIN_FONT_FAMILY, load_bundled_fonts
        load_bundled_fonts()
        if kind == "mono":
            families = [CODE_FONT_FAMILY, "Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Courier New"]
        elif kind == "zh":
            families = [LATIN_FONT_FAMILY, "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC"]
        else:
            families = [LATIN_FONT_FAMILY, "Bahnschrift", "DIN Alternate", "Segoe UI", "Arial Narrow", "Arial"]
        font = QFont()
        font.setFamilies(families)
        font.setPixelSize(max(1, int(round(size))))
        font.setWeight(QFont.Weight(weight))
        if spacing:
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, spacing)
        return font

    @staticmethod
    def _build_noise() -> QPixmap:
        """64×64 的噪点瓦片：档案纸的颗粒感，平铺一次就够，不逐帧生成。"""
        rng = random.Random(20261104)
        image = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 0))
        for y in range(64):
            for x in range(64):
                v = rng.randint(0, 255)
                image.setPixelColor(x, y, QColor(v, v, v, 16))
        return QPixmap.fromImage(image)

    def paintEvent(self, event):
        palette = self._palette()
        painter = QPainter(self)
        if not painter.isActive():
            return
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

            handoff = self._ease("handoff")
            if handoff > 0:
                # 机位后撤：整幅画面以中心为原点放大一点，同时往下让 1px，像镜头拉远。
                scale = 1.0 + HANDOFF_SCALE * handoff
                painter.translate(self.width() / 2, self.height() / 2)
                painter.scale(scale, scale)
                painter.translate(-self.width() / 2, -self.height() / 2)
                painter.setOpacity(1.0 - handoff)

            if self._plate > 0.001:
                self._paint_plate(painter, palette)
            else:
                painter.fillRect(self.rect(), QColor("#000000"))

            if self._plate < 0.999 and self._brand > 0.001:
                self._paint_black_act(painter, palette)
            if self._chrome > 0.001:
                self._paint_chrome(painter, palette)
            if self._plate > 0.5:
                self._paint_center(painter, palette)
            if self._welcome > 0.001:
                self._paint_welcome(painter, palette)
            if self._bloom > 0.001:
                self._paint_bloom(painter)
            if self._wash > 0.001:
                color = QColor(palette["flash"])
                color.setAlphaF(min(1.0, self._wash))
                painter.fillRect(self.rect(), color)
            if self._flash > 0.001:
                color = QColor("#ffffff")
                color.setAlphaF(min(1.0, self._flash * 0.72))
                painter.fillRect(self.rect(), color)
            if self.allow_skip and self._act != "finale" and not self._finished:
                self._paint_skip(painter, palette)
        finally:
            painter.end()

    # ---- 第一幕：黑幕 --------------------------------------------------

    def _paint_black_act(self, painter: QPainter, palette: dict) -> None:
        brand = self._ease("brand")
        if brand <= 0:
            return
        fade_out = 1.0 - self._ease("black_out")
        if fade_out <= 0:
            return
        painter.save()
        painter.setOpacity(fade_out)
        ink = QColor("#ffffff")
        tight = self._ease("tighten")
        lines = (
            (self.copy.org_zh, "zh", self._u(46), 400, 0.22 * self._u(46)),
            (self.copy.org_en, "din", self._u(62), 700, 0.02 * self._u(62) + 0.30 * self._u(62) * (1 - tight)),
            (self.copy.org_sub, "mono", self._u(15), 400, 0.42 * self._u(15)),
        )
        metrics = []
        for text, kind, size, weight, spacing in lines:
            font = self._font(kind, size, weight, spacing)
            metrics.append((text, font, QFontMetricsF(font)))
        total = sum(m.height() * 0.94 for _, _, m in metrics) + self._u(26)
        y = self.height() / 2 - total / 2
        center = self.width() / 2

        for index, (text, font, fm) in enumerate(metrics):
            # 逐行错开 120ms 亮起，前两行更亮，第三行做等宽副标题。
            local = max(0.0, min(1.0, (brand - index * 0.16) / 0.68))
            if local <= 0:
                y += fm.height() * 0.94 + (self._u(13) if index == 0 else 0)
                continue
            color = QColor(ink)
            color.setAlphaF(local * (1.0 if index < 2 else 0.55))
            painter.setPen(color)
            painter.setFont(font)
            width = fm.horizontalAdvance(text)
            painter.drawText(QPointF(center - width / 2, y + fm.ascent()), text)

            # 扫光：一道更亮的斜向高光从左划到右，扫过之后不再回头。
            sweep = self._ease("sweep")
            if 0.0 < sweep < 1.0:
                band = QRectF(center - width / 2 + (sweep * 1.4 - 0.2) * width - width * 0.12,
                              y - 4, width * 0.24, fm.height() + 8)
                painter.save()
                path = QPainterPath()
                path.addText(QPointF(center - width / 2, y + fm.ascent()), font, text)
                painter.setClipPath(path)
                gradient = QLinearGradient(band.left(), 0, band.right(), 0)
                hot = QColor(255, 255, 255, 0)
                peak = QColor(255, 255, 255, int(200 * local))
                gradient.setColorAt(0.0, hot)
                gradient.setColorAt(0.5, peak)
                gradient.setColorAt(1.0, hot)
                painter.fillRect(band, gradient)
                painter.restore()
            y += fm.height() * 0.94 + (self._u(13) if index == 0 else 0)
        painter.restore()

    # ---- 第三幕：档案底板 ----------------------------------------------

    def _paint_plate(self, painter: QPainter, palette: dict) -> None:
        painter.setOpacity(self._plate)
        painter.fillRect(self.rect(), palette["bg"])
        # 左上到右下的极淡渐变，让底板不是一块死色。
        sheen = QLinearGradient(0, 0, self.width(), self.height())
        top = QColor(palette["bg2"])
        top.setAlpha(150)
        bottom = QColor(palette["bg"])
        bottom.setAlpha(0)
        sheen.setColorAt(0.0, top)
        sheen.setColorAt(1.0, bottom)
        painter.fillRect(self.rect(), sheen)
        # 四角压暗：档案照的暗角。
        vignette = QRadialGradient(QPointF(self.width() / 2, self.height() * 0.45),
                                   max(self.width(), self.height()) * 0.72)
        vignette.setColorAt(0.55, QColor(0, 0, 0, 0))
        vignette.setColorAt(1.0, QColor(0, 0, 0, 46 if palette["dark"] else 26))
        painter.fillRect(self.rect(), vignette)
        # 颗粒。
        painter.setOpacity(self._plate * 0.55)
        painter.drawTiledPixmap(self.rect(), self._noise)
        painter.setOpacity(1.0)

    def _paint_chrome(self, painter: QPainter, palette: dict) -> None:
        chrome = self._ease("chrome")
        u = self._u
        ink = palette["ink"]
        muted = palette["muted"]

        # 内框线 + 四角标记
        inset = u(22)
        frame = QRectF(inset, inset, self.width() - inset * 2, self.height() - inset * 2)
        pen = QPen(palette["hair_soft"])
        pen.setWidthF(max(1.0, u(1)))
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(frame)
        corner = u(16)
        painter.setPen(QPen(palette["hair"], max(1.0, u(1.2))))
        for cx, cy, dx, dy in ((frame.left(), frame.top(), 1, 1),
                               (frame.right(), frame.top(), -1, 1),
                               (frame.left(), frame.bottom(), 1, -1),
                               (frame.right(), frame.bottom(), -1, -1)):
            painter.drawLine(QPointF(cx, cy), QPointF(cx + corner * dx, cy))
            painter.drawLine(QPointF(cx, cy), QPointF(cx, cy + corner * dy))

        # 左上品牌块：三行从左侧滑入，按 60ms 错开。
        baseline = u(44) + u(33) * 0.82
        for index, (text, kind, size, weight, spacing, alpha) in enumerate((
            (self.copy.brand1, "din", u(33), 700, 0.4, 1.0),
            (self.copy.brand2, "mono", u(13), 700, 2.6, 0.85),
            (self.copy.brand3, "din", u(28), 400, 0.4, 0.95),
        )):
            if index:
                baseline += u(20) if index == 1 else u(34)
            local = max(0.0, min(1.0, (chrome - index * 0.12) / 0.64))
            if local <= 0:
                continue
            color = QColor(ink)
            color.setAlphaF(local * alpha)
            painter.setPen(color)
            painter.setFont(self._font(kind, size, weight, spacing))
            painter.drawText(QPointF(u(46) - u(22) * (1 - local), baseline), text)

        # 右上：STEP 0n / 06
        total = len(STEPS) + 1
        count = max(1, min(total, self._step_index + 1))
        label = f"STEP {count:02d} / {total:02d}"
        font = self._font("mono", u(12), 400, 2.2)
        painter.setFont(font)
        painter.setPen(QColor(muted))
        fm = QFontMetricsF(font)
        painter.drawText(QPointF(self.width() - u(46) - fm.horizontalAdvance(label), u(44) + u(14)), label)

        # 右下：页脚
        painter.setFont(self._font("mono", u(11), 400, 2.4))
        painter.setPen(QColor(muted))
        fm = QFontMetricsF(self._font("mono", u(11), 400, 2.4))
        painter.drawText(
            QPointF(self.width() - u(46) - fm.horizontalAdvance(self.copy.footer),
                    self.height() - u(44)), self.copy.footer)

        # 底部进度条：一条细轨 + 强调色实条
        bar_y = self.height() - u(64)
        bar_h = max(2.0, u(2))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(palette["hair_soft"])
        painter.drawRect(QRectF(u(46), bar_y, self.width() - u(92), bar_h))
        accent = QColor(self.copy.accent)
        accent.setAlphaF(0.9)
        painter.setBrush(accent)
        painter.drawRect(QRectF(u(46), bar_y, (self.width() - u(92)) * self._progress, bar_h))

        # 进度条上的阶段刻度
        painter.setPen(QPen(palette["hair"], max(1.0, u(1))))
        for step in STEPS:
            x = u(46) + (self.width() - u(92)) * step.progress
            painter.drawLine(QPointF(x, bar_y - u(4)), QPointF(x, bar_y + bar_h + u(4)))

        # 右侧竖向栅格：档案标签
        tags = self.copy.tags
        if tags:
            painter.setFont(self._font("mono", u(10), 400, 2.0))
            painter.setPen(QColor(muted))
            y = u(120)
            for index, tag in enumerate(tags):
                local = max(0.0, min(1.0, (chrome - 0.3 - index * 0.1) / 0.5))
                if local <= 0:
                    continue
                color = QColor(muted)
                color.setAlphaF(local * 0.85)
                painter.setPen(color)
                painter.drawText(QPointF(self.width() - u(46) - u(58), y), tag)
                y += u(20)

    # ---- 中央状态区 ----------------------------------------------------

    def _paint_center(self, painter: QPainter, palette: dict) -> None:
        if self._step_index < 0:
            return
        off = self._ease("center_off")
        if off >= 1.0:
            return
        painter.setOpacity(1.0 - off)
        u = self._u
        center = self.width() / 2
        top = self.height() * 0.47
        ink = palette["ink"]

        if self._step_index >= len(STEPS):
            return
        step = STEPS[self._step_index]
        index = self._step_index

        # 中文大字（逐字渐显）
        status_font = self._font("zh", u(40), 400, u(8.8))
        painter.setFont(status_font)
        fm = QFontMetricsF(status_font)
        reveal = self._ease(f"status{index}")
        width = fm.horizontalAdvance(step.zh)
        x = center - width / 2
        for i, ch in enumerate(step.zh):
            local = max(0.0, min(1.0, (reveal - i * 0.05) / 0.55))
            if local <= 0:
                x += fm.horizontalAdvance(ch)
                continue
            color = QColor(ink)
            color.setAlphaF(local)
            painter.setPen(color)
            painter.drawText(QPointF(x, top + fm.ascent() + (1 - local) * u(7)), ch)
            x += fm.horizontalAdvance(ch)

        # 强调色方块光标
        accent = QColor(self.copy.accent)
        accent.setAlphaF(self._caret * reveal)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawRect(QRectF(center + width / 2 + u(14), top + fm.height() * 0.52, u(15), u(4)))

        # 等宽英文副标题
        sub_font = self._font("mono", u(12.5), 400, u(5.6))
        painter.setFont(sub_font)
        sub_fm = QFontMetricsF(sub_font)
        sub = self._ease(f"sub{index}")
        sub_color = QColor(palette["ink_soft"])
        sub_color.setAlphaF(sub * 0.95)
        painter.setPen(sub_color)
        sub_width = sub_fm.horizontalAdvance(step.en)
        painter.drawText(QPointF(center - sub_width / 2, top + fm.height() + u(16) + sub_fm.ascent()), step.en)

        # 分隔线：从中间向两侧长开
        rule_y = top + fm.height() + u(16) + sub_fm.height() + u(22)
        rule = self._ease(f"rule{index}")
        full = min(u(560), self.width() * 0.42)
        painter.setPen(QPen(palette["hair"], max(1.0, u(1))))
        painter.drawLine(QPointF(center - full * rule / 2, rule_y),
                         QPointF(center + full * rule / 2, rule_y))

        # 徽标 + 准星
        mark = u(74)
        mark_y = rule_y + u(56)
        painter.setOpacity((1.0 - off) * (0.78 + 0.22 * math.sin(self._clock.elapsed() / 620.0)))
        self._paint_mark(painter, QRectF(center - mark / 2, mark_y, mark, mark), ink)
        painter.setOpacity(1.0 - off)

        ring = self._ease("ring")
        if ring > 0:
            # 半径要小到不压住上方状态行：第一版 132 直接把中文大字圈进去了。
            self._paint_reticle(painter, QPointF(center, mark_y + mark / 2),
                                max(mark, u(96)) * (0.9 + 0.1 * ring), ring, palette)

        # 底部日志：贴着进度条上方，和中央区隔开一段空白
        log_font = self._font("zh", u(13), 400, u(1.6))
        painter.setFont(log_font)
        log_fm = QFontMetricsF(log_font)
        log = self._ease(f"log{index}")
        log_color = QColor(palette["ink_soft"])
        log_color.setAlphaF(log * 0.9)
        painter.setPen(log_color)
        log_width = log_fm.horizontalAdvance(step.log)
        painter.drawText(QPointF(center - log_width / 2, self.height() - u(94)), step.log)

        log_en_font = self._font("mono", u(10.5), 400, u(2.6))
        painter.setFont(log_en_font)
        log_en_fm = QFontMetricsF(log_en_font)
        log_en_color = QColor(palette["muted"])
        log_en_color.setAlphaF(log * 0.8)
        painter.setPen(log_en_color)
        en_width = log_en_fm.horizontalAdvance(step.log_en)
        painter.drawText(QPointF(center - en_width / 2, self.height() - u(74)), step.log_en)

        # 六边形码雨：第四步的"正在读取"质感
        hex_on = max(0.0, self._ease("hex") - self._ease("hex_off"))
        if hex_on > 0:
            self._paint_hex(painter, palette, hex_on)

        # 等待确认：底部按钮
        if step.action != "auto" and self.require_interaction and self._pending_action:
            self._paint_action(painter, palette, step, u)

    def _paint_mark(self, painter: QPainter, rect: QRectF, ink: QColor) -> None:
        if self._mark is None or not self._mark.isValid():
            painter.setPen(QPen(ink, 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(rect)
            return
        self._mark.render(painter, rect)

    def _paint_reticle(self, painter: QPainter, center: QPointF, radius: float,
                       strength: float, palette: dict) -> None:
        """双环准星：缺口恒在正下方，整体缓慢自转。"""
        gap = 46.0
        # Qt 的角度单位是 1/16 度，起始角与扫过角**都要乘 16**——只乘起始角的话
        # 画出来是一小段斜杠（第一版就栽在这）。
        span = -(360.0 - gap) * 16
        start = (-90.0 + gap / 2) * 16
        outer = QRectF(center.x() - radius, center.y() - radius, radius * 2, radius * 2)
        inner_radius = radius * 0.78
        inner = QRectF(center.x() - inner_radius, center.y() - inner_radius,
                       inner_radius * 2, inner_radius * 2)
        painter.save()
        painter.translate(center)
        painter.rotate(self._ring)
        painter.translate(-center)
        thick = QPen(palette["ink"], max(1.5, radius * 0.035))
        thick.setCapStyle(Qt.PenCapStyle.FlatCap)
        thick.setColor(QColor(palette["ink"].red(), palette["ink"].green(),
                              palette["ink"].blue(), int(255 * strength)))
        painter.setPen(thick)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(outer, int(start), int(span))
        # 内环用同色低透明度：浅色档的白环铺在暖白底上等于没画。
        thin = QPen(palette["ink"], max(1.0, radius * 0.010))
        thin.setColor(QColor(palette["ink"].red(), palette["ink"].green(),
                             palette["ink"].blue(), int(110 * strength)))
        painter.setPen(thin)
        painter.drawArc(inner, int(start), int(span))
        painter.restore()

    def _paint_hex(self, painter: QPainter, palette: dict, strength: float) -> None:
        """两侧往上滚的十六进制码流，半透明，只在"读取权限"那步出现。"""
        rng = random.Random(4096)
        font = self._font("mono", self._u(10), 400, self._u(1.4))
        painter.setFont(font)
        fm = QFontMetricsF(font)
        step = fm.height() * 1.15
        columns = 7
        top = self.height() * 0.26
        bottom = self.height() * 0.80
        drift = (self._clock.elapsed() / 26.0) % step
        for side in (0, 1):
            for column in range(columns):
                x = self._u(60) + column * self._u(34) if side == 0 else \
                    self.width() - self._u(60) - column * self._u(34)
                alpha = (1.0 - column / columns) * 0.30 * strength
                if alpha <= 0.01:
                    continue
                color = QColor(palette["muted"])
                color.setAlphaF(alpha)
                painter.setPen(color)
                y = top - step + drift
                while y < bottom:
                    text = f"{rng.randint(0, 0xFFFF):04X}"
                    painter.drawText(QPointF(x, y), text)
                    y += step

    def _paint_action(self, painter: QPainter, palette: dict, step: Step, u) -> None:
        """底部确认按钮 + 提示行。**放在日志上方**：日志贴着进度条，
        按钮压到它上面会糊成一片（第一版就是这样）。"""
        width = u(232)
        height = u(42)
        x = self.width() / 2 - width / 2
        y = self.height() - u(214)
        accent = QColor(self.copy.accent)
        painter.setPen(QPen(accent, max(1.0, u(1.4))))
        pulse = 0.5 + 0.5 * math.sin(self._clock.elapsed() / 260.0)
        fill = QColor(accent)
        fill.setAlphaF(0.10 + 0.10 * pulse)
        painter.setBrush(fill)
        painter.drawRect(QRectF(x, y, width, height))
        font = self._font("zh", u(13), 500, u(1.6))
        painter.setFont(font)
        painter.setPen(QColor(palette["ink"]))
        fm = QFontMetricsF(font)
        text = f"{step.button_zh}  {step.button_en}"
        painter.drawText(QPointF(self.width() / 2 - fm.horizontalAdvance(text) / 2,
                                 y + height / 2 + fm.ascent() / 2 - u(2)), text)
        hint_font = self._font("mono", u(10), 400, u(1.6))
        painter.setFont(hint_font)
        hint_fm = QFontMetricsF(hint_font)
        hint = "按 ENTER / SPACE，或点击按钮继续"
        painter.setPen(QColor(palette["muted"]))
        painter.drawText(QPointF(self.width() / 2 - hint_fm.horizontalAdvance(hint) / 2,
                                 y + height + u(24)), hint)

    def _paint_skip(self, painter: QPainter, palette: dict) -> None:
        font = self._font("mono", self._u(11), 400, self._u(1.8))
        painter.setFont(font)
        fm = QFontMetricsF(font)
        text = "跳过  ESC"
        x = self.width() - self._u(46) - fm.horizontalAdvance(text)
        # 黑幕那两秒底板还没上来，用浅色；上了底板再换成低调的灰。
        color = QColor(palette["muted"]) if self._plate > 0.5 else QColor(255, 255, 255, 120)
        painter.setPen(color)
        painter.drawText(QPointF(x, self._u(102)), text)

    # ---- 终幕 ---------------------------------------------------------

    def _paint_welcome(self, painter: QPainter, palette: dict) -> None:
        reveal = self._ease("welcome")
        if reveal <= 0:
            return
        u = self._u
        center = self.width() / 2
        glitch = self._ease("glitch")
        lines = (
            ("WELCOME TO", "mono", u(12), 400, u(5.2), 0.75),
            (f"[ {self.copy.welcome_box} ]", "din", u(46), 700, u(2.0), 1.0),
            (f"{self.copy.identity}  ·  ID {self.copy.identity_id}  ·  LEVEL {self.copy.access_level}",
             "mono", u(11.5), 400, u(2.2), 0.7),
        )
        heights = []
        for text, kind, size, weight, spacing, _alpha in lines:
            font = self._font(kind, size, weight, spacing)
            heights.append((text, font, QFontMetricsF(font)))
        total = sum(fm.height() for _, _, fm in heights) + u(18) * 2
        y = self.height() * 0.44 - total / 2
        for index, (text, font, fm) in enumerate(heights):
            local = max(0.0, min(1.0, (reveal - index * 0.12) / 0.62))
            if local <= 0:
                y += fm.height() + u(18)
                continue
            alpha = lines[index][5] * local
            width = fm.horizontalAdvance(text)
            x = center - width / 2
            if index == 1:
                # 中央黑底白字方框
                box = QRectF(x - u(30), y - u(14), width + u(60), fm.height() + u(28))
                bg = QColor(palette["box_bg"])
                bg.setAlphaF(alpha)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg)
                painter.drawRect(box)
                ink = QColor(palette["box_ink"])
            else:
                ink = QColor(palette["ink"])
            ink.setAlphaF(alpha)
            if glitch > 0:
                self._paint_glitch_text(painter, QPointF(x, y + fm.ascent()), font, text,
                                        ink, glitch, width)
            else:
                painter.setFont(font)
                painter.setPen(ink)
                painter.drawText(QPointF(x, y + fm.ascent()), text)
            y += fm.height() + u(18)

        # 徽标
        mark = u(58)
        mark_alpha = max(0.0, min(1.0, (reveal - 0.3) / 0.6))
        if mark_alpha > 0:
            painter.setOpacity(mark_alpha)
            self._paint_mark(painter, QRectF(center - mark / 2, y + u(14), mark, mark),
                             palette["ink"])
            painter.setOpacity(1.0)

    def _paint_glitch_text(self, painter: QPainter, origin: QPointF, font: QFont,
                           text: str, ink: QColor, strength: float, width: float) -> None:
        """色散故障：红蓝两片错位叠加，幅度随时间抖。"""
        wobble = math.sin(self._clock.elapsed() / 42.0)
        shift = (2.0 + 5.0 * strength) * self._u(1)
        painter.setFont(font)
        for color_hex, dx, dy in ((self.copy.glitch_a, -shift * wobble, -shift * 0.4),
                                  (self.copy.glitch_b, shift * wobble, shift * 0.4)):
            tint = QColor(color_hex)
            tint.setAlphaF(ink.alphaF() * 0.55 * strength)
            painter.setPen(tint)
            painter.drawText(QPointF(origin.x() + dx, origin.y() + dy), text)
        painter.setPen(ink)
        painter.drawText(origin, text)
        # 横向撕裂条
        if strength > 0.35:
            band_h = self._u(4)
            band_y = origin.y() - self._u(24) + (math.sin(self._clock.elapsed() / 90.0) * 0.5 + 0.5) * self._u(40)
            painter.save()
            painter.setClipRect(QRectF(origin.x() - 8, band_y, width + 16, band_h))
            painter.setPen(ink)
            painter.drawText(QPointF(origin.x() + self._u(6), origin.y()), text)
            painter.restore()

    def _paint_bloom(self, painter: QPainter) -> None:
        """揭幕前的光晕：**先压暗再炸开**。

        暖白底上的纯白光晕是看不见的（第一版就是"炸了个寂寞"）。参考片这里
        也是先把底板压暗，再让中心的白烧出来，所以顺序是"暗纱 → 径向白光"。
        """
        strength = self._ease("bloom")
        if strength <= 0:
            return
        veil = QColor(0, 0, 0)
        veil.setAlphaF(0.55 * min(1.0, strength * 1.4))
        painter.fillRect(self.rect(), veil)

        center = QPointF(self.width() / 2, self.height() * 0.44)
        radius = max(self.width(), self.height()) * (0.14 + 0.95 * strength)
        gradient = QRadialGradient(center, radius)
        gradient.setColorAt(0.0, QColor(255, 255, 255, 245))
        gradient.setColorAt(0.32, QColor(255, 255, 255, int(170 * strength)))
        gradient.setColorAt(0.68, QColor(255, 255, 255, int(48 * strength)))
        gradient.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(self.rect(), gradient)


__all__ = ["BootSequence", "BootCopy", "Step", "STEPS", "ACTION", "SPEED_KEY", "THEME_KEY",
           "boot_speed", "boot_theme", "DEFAULT_SPEED"]
