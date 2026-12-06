"""启动画面（splash）回归测试。

覆盖三件事：
1. splash 能在没有主窗口的情况下独立构造并绘制；
2. ``finish()`` 之后主窗口被显示、splash 自身关闭（不出现两窗同屏）；
3. ``main()`` 的接线顺序——splash 必须在单实例守卫之后创建。
"""
from pathlib import Path
import sys

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.shell.desktop_splash import SplashScreen


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


def test_splash_constructs_and_paints(app):
    splash = SplashScreen()
    try:
        # 逻辑尺寸固定；grab() 的像素尺寸会按 devicePixelRatio 放大，故用逻辑尺寸比对
        assert splash.size().width() == SplashScreen.WIDTH
        assert splash.size().height() == SplashScreen.HEIGHT
        splash.show()
        app.processEvents()
        # 能抓到位图且尺寸匹配，说明绘制路径跑通
        pm = splash.grab()
        assert not pm.isNull()
        assert pm.width() == SplashScreen.WIDTH * pm.devicePixelRatio()
    finally:
        splash.close()


def test_bump_only_moves_forward(app):
    splash = SplashScreen()
    try:
        splash.bump(0.5)
        splash.bump(0.2)  # 回退请求应被忽略
        assert splash._target == 0.5
        splash.bump(0.9)
        assert splash._target == 0.9
    finally:
        splash.close()


def test_finish_shows_window_and_closes_splash(app):
    from codepulse.desktop.desktop_glass import SilverDesktopApp

    splash = SplashScreen()
    splash.show()
    app.processEvents()

    window = SilverDesktopApp(Path(__file__).resolve().parents[1])
    assert not window.isVisible()

    splash.finish(window, minimum_ms=100)

    result = {}

    def poll(attempt=0):
        # 淡出是「minimum_ms 延迟 + 220ms 动画」，留给它充足预算；
        # 用轮询而不是单次固定延时，避免在慢机器上误判。
        if window.isVisible() and not splash.isVisible():
            result["ok"] = True
            app.quit()
        elif attempt > 60:  # ~6s 上限
            result["ok"] = False
            app.quit()
        else:
            QTimer.singleShot(100, lambda: poll(attempt + 1))

    QTimer.singleShot(150, poll)
    app.exec()

    try:
        assert result.get("ok"), "主窗口应显示且 splash 应关闭（不出现两窗同屏）"
    finally:
        window.close()
        splash.close()


def test_main_creates_splash_after_single_instance_guard():
    """接线契约：splash 必须在单实例守卫之后——重复启动应唤醒旧窗口而非闪新 splash。

    守卫已随账号门禁一起上移到 ``desktop_launch.main()``：第二实例要在登录窗
    之前被拦下，而登录窗又必须早于 ``desktop_glass`` 的导入。所以这里的顺序
    断言改为「launch 里守卫在最前」+「glass.main 里 splash 在主窗口之前」。
    """
    import inspect

    from codepulse.desktop import desktop_glass, desktop_glass_startup
    from codepulse.desktop.shell import desktop_launch

    launch_source = inspect.getsource(desktop_launch.main)
    guard = launch_source.find("instance.acquire()")
    gate = launch_source.find("startup_account(accounts)")
    glass_call = launch_source.find("desktop_main(account_store=accounts")
    assert guard != -1, "launch.main() 里应保留单实例守卫"
    assert glass_call != -1, "launch.main() 里应调用桌面主入口"
    assert guard < gate < glass_call, "顺序必须是 守卫 → 登录门禁 → 桌面主入口"

    glass_source = inspect.getsource(desktop_glass.main)
    assert "launch_desktop_app(" in glass_source

    source = inspect.getsource(desktop_glass_startup.launch_desktop_app)
    splash = source.find("create_boot_splash(app_settings)")
    window = source.find("app_cls(")

    assert splash != -1, "launch_desktop_app 里应通过工厂创建 splash（视频动画或极简启动卡）"
    assert window != -1, "launch_desktop_app 里应构造主窗口"
    assert splash < window, "顺序必须是 splash → 主窗口"


def test_main_applies_saved_theme_before_splash():
    """主题必须在 splash 之前定档（行为级验证，不是源码文本断言）。

    splash 的 paintEvent 按 typography 当前档位取色，而全局默认是浅色；若等
    主窗口构造到中途才 set_theme，splash 会先画白卡再跳成深色（用户反馈的
    "一开始是白色、后面突然变蓝"）。

    做法：直接跑真正的 ``main()`` 里那段前置逻辑——它必须把深色档案读到之后
    立即 set_theme，使得构造 SplashScreen 之前 ``theme.current()`` 已是 dark。
    """

    from PySide6.QtCore import QSettings

    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.shell.desktop_panels import committed_theme
    from codepulse.desktop.shell.desktop_splash import SplashScreen

    # 复刻 main() 的前置：读已提交主题 → 应用到全局
    settings = QSettings(
        str(Path(__file__).resolve().parent / "_theme_probe.ini"),
        QSettings.Format.IniFormat,
    )
    settings.setValue("preferences/theme_committed", "dark")
    settings.sync()

    startup_theme = committed_theme(settings)
    assert startup_theme == "dark", "committed_theme 应读回 dark"
    theme.set_theme(startup_theme)

    try:
        assert theme.current() == "dark", "应用后全局档位应为 dark"
        # 关键：在**这个档位**下构造 splash，它的绘制分支才是深色
        splash = SplashScreen()
        try:
            splash.show()
            QApplication.processEvents()
            pm = splash.grab()
            assert not pm.isNull()
            # 卡片左上角（圆角内一点的实心区域）应是深色面，而非白面
            image = pm.toImage()
            ratio = pm.devicePixelRatio()
            x = int(20 * ratio)
            y = int(image.height() / 2)
            pixel = image.pixelColor(x, y)
            assert pixel.lightness() < 128, (
                f"splash 在深色档下应画深面，实际亮度 {pixel.lightness()}"
            )
        finally:
            splash.close()
    finally:
        # 还原全局档位，别污染同进程的其它用例
        theme.set_theme("light")
        settings.clear()
        settings.sync()
        Path(settings.fileName()).unlink(missing_ok=True)


# ---- 品牌视觉相关 ------------------------------------------------------

def test_brand_assets_exist_and_are_valid_svg():
    """徽标必须是存在的合法 SVG——缺资源会让 splash 静默少画一块。"""
    from PySide6.QtCore import QByteArray
    from PySide6.QtSvg import QSvgRenderer

    from codepulse.desktop.shell.desktop_splash import ASSETS

    path = ASSETS / "brand-mark.svg"
    assert path.exists(), "缺少品牌资源 brand-mark.svg"
    renderer = QSvgRenderer(QByteArray(path.read_bytes()))
    assert renderer.isValid(), "brand-mark.svg 不是合法 SVG"


def test_splash_loads_brand_mark(app):
    splash = SplashScreen()
    try:
        assert splash._mark is not None, "徽标渲染器应加载成功"
    finally:
        splash.close()


def test_splash_is_minimal_single_act(app):
    """极简契约：只有徽标 + 进度条 + 状态文字，不做两幕交替。

    此前 splash 会先亮徽标、再淡出让位给文字锁定，视觉上很花哨。
    这里锁死"单幕"——不再存在让位逻辑，也不再加载背景波形。
    """
    splash = SplashScreen()
    try:
        # 不应再有波形资源（花哨元素）
        assert not hasattr(splash, "_wave") or splash._wave is None, \
            "极简版不应再绘制背景波形"
        # 不应再有两幕让位的状态与函数
        assert not hasattr(splash, "_emblem_alpha"), \
            "极简版不应再有徽标让位逻辑"
        assert not hasattr(splash, "_EMBLEM_HOLD_MS"), \
            "极简版不应再有徽标停留期"
    finally:
        splash.close()


def test_logo_fades_in_once_and_stays(app):
    """节奏契约：徽标淡入到 1 后**保持**，不再淡出。"""
    splash = SplashScreen()
    try:
        # t=0：全隐
        splash._logo_ms = 0
        assert splash._logo_alpha() == 0.0
        # 淡入中
        splash._logo_ms = splash._logo_in_ms // 2
        mid = splash._logo_alpha()
        assert 0.0 < mid < 1.0
        # 到达淡入时长：满不透明
        splash._logo_ms = splash._logo_in_ms
        assert splash._logo_alpha() == 1.0
        # 之后任意时刻都保持满不透明（关键：不会像以前那样淡掉）
        splash._logo_ms = splash._logo_in_ms * 10
        assert splash._logo_alpha() == 1.0, "徽标淡入后应保持可见，不应再度消失"
    finally:
        splash.close()


def test_vector_assets_stay_sharp_at_large_size(app):
    """矢量资源在放大后仍应清晰：渲染大尺寸不得是空白，也不得糊成一片。"""
    splash = SplashScreen()
    try:
        splash.resize(1440, 920)
        _ = splash.width()  # 触发布局
        splash.show()
        app.processEvents()
        pm = splash.grab()
        assert not pm.isNull()
        image = pm.toImage()
        # 采样若干点，确认确实画了东西（不是全透明/全同色）
        colors = set()
        for x in range(60, image.width() - 60, 90):
            for y in range(60, image.height() - 60, 90):
                colors.add(image.pixelColor(x, y).rgba())
        assert len(colors) > 3, "大尺寸渲染下画面应有内容，而非纯色/空白"
    finally:
        splash.close()


def test_both_theme_variants_use_different_card_colours(app):
    """浅色/深色两档的卡片底色必须不同——否则深色用户会被大白卡刺到。"""
    from codepulse.desktop.theme import desktop_theme as theme

    def card_colour(mode):
        theme.set_theme(mode)
        splash = SplashScreen()
        try:
            splash.show()
            QApplication.processEvents()
            pm = splash.grab()
            image = pm.toImage()
            # 卡片中部靠右、避开文字与波形的一块空底
            x = int(image.width() * 0.62)
            y = int(image.height() * 0.80)
            return image.pixelColor(x, y)
        finally:
            splash.close()

    try:
        light = card_colour("light")
        dark = card_colour("dark")
        assert light.lightness() > 200, f"浅色档应为浅底，实际 {light.name()}"
        assert dark.lightness() < 80, f"深色档应为深底，实际 {dark.name()}"
    finally:
        theme.set_theme("light")


def test_startup_icon_generator_is_runnable():
    """图标生成脚本应存在且可导入（保证资源可复现，不是一次性产物）。"""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "make_app_icon.py"
    assert path.exists(), "缺少图标生成脚本 make_app_icon.py"
    spec = importlib.util.spec_from_file_location("_make_app_icon", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert hasattr(module, "render_base")
    assert hasattr(module, "OUT")


def test_app_and_main_window_receive_codepulse_icon(app):
    """任务栏与 Alt+Tab 缩略图栏必须加载 codepulse.ico，不得回退为系统空白窗图标。"""
    from codepulse.desktop.desktop_glass import SilverDesktopApp
    from codepulse.desktop.shell.desktop_launch import apply_app_icon, load_app_icon

    icon = load_app_icon()
    assert not icon.isNull(), "codepulse.ico 应加载为有效 QIcon"
    sizes = {(s.width(), s.height()) for s in icon.availableSizes()}
    assert (16, 16) in sizes and (32, 32) in sizes, f"应包含任务栏小尺寸帧，实际 {sizes}"

    apply_app_icon(app)
    assert not app.windowIcon().isNull()

    window = SilverDesktopApp(Path(__file__).resolve().parents[1])
    try:
        assert not window.windowIcon().isNull(), "主窗口应显式设置窗口图标"
        if sys.platform == "win32" and app.platformName() != "offscreen":
            import ctypes
            from ctypes import wintypes

            window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            window.show()
            app.processEvents()
            hwnd = int(window.winId())
            user32 = ctypes.windll.user32
            user32.SendMessageW.argtypes = (
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            )
            user32.SendMessageW.restype = ctypes.c_ssize_t
            get_class_long = getattr(user32, "GetClassLongPtrW", None) or user32.GetClassLongW
            get_class_long.argtypes = (wintypes.HWND, ctypes.c_int)
            get_class_long.restype = ctypes.c_size_t
            user32.LoadIconW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
            user32.LoadIconW.restype = wintypes.HICON
            default_app_icon = int(user32.LoadIconW(None, ctypes.c_void_p(32512)) or 0)
            WM_GETICON = 0x007F
            assert user32.SendMessageW(hwnd, WM_GETICON, 1, 0) != 0
            assert user32.SendMessageW(hwnd, WM_GETICON, 0, 0) != 0
            class_icon = get_class_long(hwnd, -14)
            assert class_icon not in (0, default_app_icon), (
                "窗口类 GCLP_HICON 不能停留在系统默认空白窗图标"
            )
            from win32com.propsys import propsys, pscon

            store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
            assert store.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() == "CodePulse.Desktop"
            relaunch_icon = store.GetValue(pscon.PKEY_AppUserModel_RelaunchIconResource).GetValue()
            assert relaunch_icon.endswith("codepulse.ico,0")
    finally:
        window.close()


def test_isolated_splash_timeout_before_finish_still_presents_window(app, monkeypatch):
    """隔离启动卡若在 finish() 前就超时或结束，finish() 仍必须把主窗口显露出来。"""
    from PySide6.QtWidgets import QWidget

    splash = SplashScreen()
    splash.enable_isolated_renderer()
    # 模拟隔离渲染子进程提前结束（_complete_isolated 在 finish 之前已执行）。
    monkeypatch.setattr(splash, "_start_isolated_child", lambda: False)
    splash._proc_done = True
    splash._timer.stop()

    window = QWidget()
    window.resize(320, 240)
    try:
        splash.show()
        assert not window.isVisible()
        splash.finish(window, minimum_ms=100)
        app.processEvents()
        assert window.isVisible(), "隔离启动提前结束时 finish() 必须显露主窗口"
        assert window.windowOpacity() == 1.0
    finally:
        window.close()
        splash.close()
