"""桌面主题（浅色 / 深色 / 跟随系统）的取色与切换。

这里的硬约束是**浅色档一个像素都不能变**——浅色外观是逐轮对着用户截图调出来的，
所以改造后的取色入口在浅色档必须原样返回字面量。深色档才允许做映射。
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass, desktop_theme as theme, desktop_typography as typography


@pytest.fixture(autouse=True)
def _restore_light_theme():
    """调色板是模块级全局：跑完必须还原，否则会污染同进程的其它用例。"""
    yield
    theme.set_theme(theme.LIGHT)


# ── 调色板本身 ────────────────────────────────────────────────

def test_light_mode_returns_literals_untouched():
    theme.set_theme(theme.LIGHT)
    assert theme.color(238, 243, 250) == QColor(238, 243, 250)
    assert theme.color(255, 255, 255, 108) == QColor(255, 255, 255, 108)
    assert theme.color("#a626a4") == QColor("#a626a4")
    css = "QFrame { background: rgba(255,255,255,195); color: #202124; }"
    assert theme.css(css) == css                   # 浅色档是恒等映射


def test_dark_mode_swaps_text_colours():
    theme.set_theme(theme.DARK)
    assert typography.INK == typography.DARK_INK
    assert typography.MUTED == typography.DARK_MUTED
    assert typography.ERROR == typography.DARK_ERROR
    theme.set_theme(theme.LIGHT)
    assert typography.INK == typography.LIGHT_INK


def test_dark_mode_turns_white_surfaces_dark():
    theme.set_theme(theme.DARK)
    surface = theme.color(255, 255, 255, 252)
    assert surface.red() < 128 and surface.green() < 128 and surface.blue() < 128
    # 近白高光保留白色，但透明度被压到不刺眼。
    highlight = theme.color(255, 255, 255, 215)
    assert highlight.red() == 255 and highlight.alpha() < 215


def test_dark_mode_keeps_a_black_title_readable():
    """`#000000` 是"最重的墨色"，深色档必须翻成浅色，否则直接隐形。"""
    theme.set_theme(theme.DARK)
    converted = theme.css("color:#000000;")
    assert QColor(converted.split(":")[1].rstrip(";")).lightness() > 128


def test_mapping_is_idempotent():
    """同一个字符串被套两层（重复 apply）不能再被映射一次。"""
    theme.set_theme(theme.DARK)
    once = theme.color(238, 243, 250)
    assert theme.color(once.red(), once.green(), once.blue(), once.alpha()) == once
    css = "background: rgba(255,255,255,195);"
    assert theme.css(theme.css(css)) == theme.css(css)


def test_pinned_card_border_and_toggle_lighten_in_dark():
    """摘要卡的描边要比卡面亮一档、置顶开关的选中底不再是浅蓝。"""
    theme.set_theme(theme.DARK)
    surface = theme.color(255, 255, 255)
    border = theme.color(224, 225, 228)
    assert border.lightness() > surface.lightness()
    toggle = theme.color(237, 243, 255, 255)
    assert toggle.lightness() < 128
    theme.set_theme(theme.LIGHT)
    assert theme.color(224, 225, 228) == QColor(224, 225, 228)


def test_accent_is_the_only_orange_and_lightens_in_dark():
    theme.set_theme(theme.LIGHT)
    light = QColor(theme.accent())
    theme.set_theme(theme.DARK)
    dark = QColor(theme.accent())
    assert light.lightness() < 160 < dark.lightness()   # 深色档提亮，免得压在深底上发暗
    assert light != dark


# 字符串取色点是**具名语义色**：语法高亮、上下文环状态色、按钮色。
# 这些必须精确查表，不能交给"近白即实体面"那类规则。
NAMED_LITERALS = (
    "#a626a4", "#c18401", "#4078f2", "#986801", "#50a14f", "#9da5b4",   # 代码高亮
    "#b4233b", "#c78a3b", "#6c85cc",                                    # 上下文环状态
    "#2874e5", "#3b82f6", "#d3dae3", "#23456a", "#aeb2b8", "#82909d",   # 按钮 / 输入框 / 描边
    # 置顶摘要卡（卡内文字 / 图标 / 行数 / 选中态，跟主题翻档）
    "#73767b", "#91959a", "#a5a7aa", "#94b7fb",
    "#4386ff", "#313740", "#00ae54", "#df2626",
)


def test_named_literals_follow_the_theme():
    """`color("#rrggbb")` 曾经直接 `QColor(str)` —— 深色档原样返回浅色档的字面量。"""
    theme.set_theme(theme.LIGHT)
    light = {name: theme.color(name).name() for name in NAMED_LITERALS}
    theme.set_theme(theme.DARK)
    unchanged = [name for name in NAMED_LITERALS if theme.color(name).name() == light[name]]
    assert unchanged == []


def test_already_themed_values_pass_through_unchanged():
    """画代码里到处是 `theme.color(typography.INK)`；深色档下不能被再映射一次。"""
    theme.set_theme(theme.DARK)
    for value in (typography.INK, typography.MUTED, typography.ERROR, theme.accent()):
        assert theme.color(value).name() == value.lower()


def test_unknown_literals_are_left_alone():
    """查不到就原样放过：调用方写死字符串时通常已经确认两档都成立。"""
    theme.set_theme(theme.DARK)
    assert theme.color("#3f3f3f").name() == "#3f3f3f"      # 深色提示气泡：两档都成立
    assert theme.color("#123456").name() == "#123456"


def test_code_highlights_stay_readable_on_the_dark_card():
    """深色档的语法高亮要有足够对比度——浅色档的紫/棕在深卡片上只有 1.6~2.6。"""
    from codepulse import desktop_chat

    def luminance(colour: QColor) -> float:
        channels = []
        for value in (colour.redF(), colour.greenF(), colour.blueF()):
            channels.append(value / 12.92 if value <= .03928 else ((value + .055) / 1.055) ** 2.4)
        return .2126 * channels[0] + .7152 * channels[1] + .0722 * channels[2]

    theme.set_theme(theme.DARK)
    card = theme.color(235, 246, 255, 246)                 # 代码卡片的深色底
    background = luminance(card)
    for kind, literal in desktop_chat.CODE_COLORS.items():
        colour = theme.color(literal)
        foreground = luminance(colour)
        ratio = (max(foreground, background) + .05) / (min(foreground, background) + .05)
        assert ratio >= 3.0, f"{kind} {literal} → {colour.name()} 对比度只有 {ratio:.2f}"


@pytest.mark.parametrize("current", [theme.LIGHT, theme.DARK])
def test_resolve_preserves_current_scheme_when_probing_fails(current):
    """系统探测暂时失败不能把已经生效的深色档切回浅色。"""
    class Broken:
        def styleHints(self):
            raise RuntimeError("no style hints here")

    theme.set_theme(current)
    assert theme.resolve(theme.SYSTEM, app=Broken()) == current
    assert theme.resolve(theme.LIGHT, app=Broken()) == theme.LIGHT
    assert theme.resolve(theme.DARK, app=Broken()) == theme.DARK


@pytest.mark.parametrize("current", [theme.LIGHT, theme.DARK])
def test_resolve_preserves_current_scheme_when_system_returns_unknown(current):
    application = SimpleNamespace(styleHints=lambda: SimpleNamespace(
        colorScheme=lambda: Qt.ColorScheme.Unknown))
    theme.set_theme(current)
    assert theme.resolve(theme.SYSTEM, app=application) == current
    assert theme.resolve(theme.LIGHT, app=application) == theme.LIGHT
    assert theme.resolve(theme.DARK, app=application) == theme.DARK


# ── 切到界面上 ───────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def test_apply_theme_retints_stylesheets_and_paint(window):
    """切主题必须同时改到"样式表"与"绘制代码"两条路径。"""
    window.apply_theme(theme.DARK)
    dark_sheet = window.styleSheet()
    dark_status_sheet = window.status.styleSheet()
    assert theme.is_dark() is True
    assert typography.INK == typography.DARK_INK

    window.apply_theme(theme.LIGHT)
    assert theme.is_dark() is False
    assert theme.current() == theme.LIGHT
    # 主窗口用的是登记过模板的那份样式表：必须真的换了内容。
    assert window.styleSheet() != dark_sheet
    assert window.status.styleSheet() != dark_status_sheet
    assert typography.INK == typography.LIGHT_INK


def test_apply_theme_is_a_no_op_when_the_scheme_did_not_change(window):
    """档位没变就整体跳过——设置窗每次保存都会走到这里，长会话下一趟要 ~280ms。"""
    window.apply_theme(theme.LIGHT)
    window.apply_theme(theme.LIGHT)
    # 把样式表抹掉再"切"到同一个档位：因为是短路返回，不该被恢复。
    window.setStyleSheet("")
    window.apply_theme(theme.LIGHT)
    assert window.styleSheet() == ""


def test_top_chrome_keeps_the_reference_layout_across_all_theme_choices(window, monkeypatch):
    """切换选项与系统配色时，顶部结构和几何一致，配色仍跟随主题。"""
    scheme = {"value": theme.LIGHT}
    original_resolve = theme.resolve
    monkeypatch.setattr(theme, "resolve", lambda name, app=None:
                        scheme["value"] if name == theme.SYSTEM else original_resolve(name, app=app))
    chrome = window.reference_chrome
    reference_geometry = None
    sheets = {}
    for choice, effective in ((theme.DARK, theme.DARK), (theme.LIGHT, theme.LIGHT),
                              (theme.SYSTEM, theme.LIGHT), (theme.SYSTEM, theme.DARK),
                              (theme.LIGHT, theme.LIGHT), (theme.DARK, theme.DARK)):
        scheme["value"] = effective
        assert window.apply_theme(choice) == effective
        QApplication.processEvents()
        window._layout_stage()
        QApplication.processEvents()
        assert all(item.isVisible() for item in (chrome.state, chrome.stop, chrome.execution,
                                                 window.window_controls))
        assert all(item.isHidden() for item in (window.share_button, window.spark_badge,
                                                window.more_button, window.crumb_dot))
        assert window.topbar.findChildren(desktop_glass.QLabel, "crumbSep")[-1].isHidden()
        assert chrome._brand_row.indexOf(window.side_toggle) >= 0
        assert chrome._timer.isActive()
        geometry = tuple((item.x(), item.y(), item.width(), item.height()) for item in
                         (window.topbar, chrome.state, chrome.stop, window.window_controls,
                          chrome.execution))
        if reference_geometry is None:
            reference_geometry = geometry
        assert geometry == reference_geometry
        sheets[effective] = (chrome.state.styleSheet(), chrome.stop.styleSheet(),
                             chrome.execution.styleSheet(), chrome.execution_text.styleSheet(),
                             window.min_button.styleSheet())
    assert all(light != dark for light, dark in zip(sheets[theme.LIGHT], sheets[theme.DARK]))


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_shared_top_chrome_updates_status_stop_and_sidebar_toggle(window, chosen, monkeypatch):
    window.apply_theme(chosen)
    chrome = window.reference_chrome
    window.busy = True
    chrome.sync()
    assert "运行中" in chrome.state.text()
    assert "正在执行" in chrome.execution_text.text()
    assert chrome.stop.isEnabled()
    called = []
    monkeypatch.setattr(window, "stop", lambda: called.append(True))
    chrome.stop.click()
    assert called == [True]
    window._pending_prompt = "等待中的请求"
    chrome.sync()
    assert "仍在等待" in chrome.state.text()
    window._pending_prompt = None
    window.busy = False
    window.showing_chat = True
    chrome.sync()
    assert "已完成" in chrome.state.text()
    assert "已完成" in chrome.execution_text.text()
    assert not chrome.stop.isEnabled()
    window.side_toggle.click()
    QApplication.processEvents()
    window._layout_stage()
    assert window.side.isHidden()
    assert chrome._header.indexOf(window.side_toggle) == 0
    assert window.side_toggle.isVisible()
    window.side_toggle.click()
    QApplication.processEvents()
    window._layout_stage()
    assert not window.side.isHidden()
    assert chrome._brand_row.indexOf(window.side_toggle) >= 0


def test_theme_setting_round_trips_through_the_settings_dialog(window):
    """设置窗里的主题下拉框要能读能写；取消要回到打开前的档位。

    先把偏好钉成浅色，否则「跟随系统」解析成什么取决于跑测试的机器，
    断言就成了环境相关的。
    """
    from codepulse import desktop_panels

    assert window._apply_settings(replace(window.preferences, theme=theme.LIGHT),
                                  changed_fields={"theme"})
    assert theme.is_dark() is False

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    box = dialog.findChild(desktop_panels.QComboBox, "settingsTheme")
    assert box is not None
    choices = [name for _title, name in theme.THEME_CHOICES]
    assert [box.itemData(row) for row in range(box.count())] == choices
    assert box.currentData() == theme.LIGHT

    box.setCurrentIndex(choices.index(theme.DARK))
    QApplication.processEvents()
    assert theme.is_dark() is True                  # 实时预览

    # 取消：主题要回到打开前的档位，不能留在预览的那一档。
    dialog.reject()
    QApplication.processEvents()
    assert theme.is_dark() is False
    assert window.preferences.theme != theme.DARK


def test_settings_accept_persists_the_chosen_theme(window, tmp_path):
    """保存路径：`_collect()` 必须真的把下拉框的值写进 Preferences。"""
    from codepulse import desktop_panels

    assert window._apply_settings(replace(window.preferences, theme=theme.LIGHT),
                                  changed_fields={"theme"})
    window._open_settings_now()
    QApplication.processEvents()
    box = window._settings_dialog.findChild(desktop_panels.QComboBox, "settingsTheme")
    box.setCurrentIndex([name for _title, name in theme.THEME_CHOICES].index(theme.DARK))
    QApplication.processEvents()

    window._settings_dialog.accept()
    QApplication.processEvents()
    assert window.preferences.theme == theme.DARK
    assert theme.is_dark() is True
    saved = desktop_panels.load_window_preferences(window.project, len(window.providers))
    assert saved.theme == theme.DARK


# ── 「跟随系统」要真跟着系统动 ───────────────────────────────
# `resolve()` 是"被问才读一次"的接口：系统在应用运行期间切深浅色时它不会自己被
# 叫醒。所以「跟随系统」档必须额外挂一个 `colorSchemeChanged` 监听，否则它只是
# 一句"启动时读了一次系统配色"的谎话。

def test_system_scheme_listener_is_installed(window):
    if theme.system_scheme_changed(QApplication.instance()) is None:
        pytest.skip("这个 Qt 版本没有 QStyleHints.colorSchemeChanged")
    assert window._system_scheme_signal is not None


def test_system_scheme_change_is_ignored_when_a_tier_is_chosen_explicitly(window, monkeypatch):
    """显式选了浅色 / 深色的人，系统换配色不该被硬拽过去。"""
    calls = []
    original = window.apply_theme

    def apply(name):
        calls.append(name)
        return original(name)

    monkeypatch.setattr(window, "apply_theme", apply)
    for name in (theme.LIGHT, theme.DARK):
        assert window._apply_settings(replace(window.preferences, theme=name),
                                      changed_fields={"theme"})
        calls.clear()
        window._on_system_scheme_changed()
        assert theme.current() == name
        assert calls == []
    assert calls == []


def test_system_scheme_change_is_followed_in_system_mode(window, monkeypatch):
    """「跟随系统」档位下，系统换成深色就得跟着变深。"""
    scheme = {"tier": theme.LIGHT}
    original = theme.resolve
    monkeypatch.setattr(theme, "resolve", lambda name, **kwargs:
                        scheme["tier"] if name == theme.SYSTEM else original(name, **kwargs))
    assert window._apply_settings(replace(window.preferences, theme=theme.SYSTEM),
                                  changed_fields={"theme"})
    assert theme.is_dark() is False

    scheme["tier"] = theme.DARK
    window._on_system_scheme_changed()
    assert theme.is_dark() is True


# ── 亚克力着色与壁纸衬底 ─────────────────────────────────────
# 这两处都不挂在控件上，`refresh_widgets()` 那套"存模板、重设样式表"对它们无效，
# 得各自把档位算进去。

def test_acrylic_tint_follows_the_theme_and_packs_abgr():
    """tint 是塞给 DWM 的 0xAABBGGRR；拼错字节序在浅色档几乎看不出来。"""
    theme.set_theme(theme.LIGHT)
    light = desktop_glass.acrylic_tint()
    theme.set_theme(theme.DARK)
    dark = desktop_glass.acrylic_tint()

    assert light != dark
    assert dark & 0xFF == 20              # R —— 低字节
    assert dark >> 8 & 0xFF == 23         # G
    assert dark >> 16 & 0xFF == 28        # B
    assert dark >> 24 & 0xFF == 48        # A —— 深色档要压得更实
    assert light >> 24 & 0xFF == 16       # 浅色档维持原来那个几乎全透明的值
    assert light == 0x10F5F3F2            # 浅色档就是改造前那个字面量，一个 bit 都不能变


def test_wallpaper_backdrop_follows_the_theme_and_stays_opaque():
    """没有背景图（或图读不出来）时，那整片底色以前写死浅灰。

    注意别拿 fit 模式的留白来测：那条带子是照片自己的模糊延伸铺出来的
    （`compose_background` 里 `mode == "fit"` 那一段），衬底色根本露不出来。
    """
    from codepulse.desktop_wallpaper import compose_background

    theme.set_theme(theme.LIGHT)
    light = compose_background(QPixmap(), QSize(200, 120), "fit").toImage().pixelColor(5, 5)
    theme.set_theme(theme.DARK)
    dark = compose_background(QPixmap(), QSize(200, 120), "fit").toImage().pixelColor(5, 5)

    assert light.alpha() == 255 and dark.alpha() == 255
    assert light.lightness() > dark.lightness()


def test_wallpaper_preview_mat_and_cache_follow_the_theme(qapp):
    """预览卡片的衬底 + 位图缓存都要认档位；缓存不带档位就等于没切。"""
    from codepulse.desktop_wallpaper import WallpaperCanvas

    photo = QPixmap(120, 180)
    photo.fill(QColor("#254b74"))
    canvas = WallpaperCanvas(photo, QSize(1280, 720))
    canvas.resize(640, 400)
    canvas.show()
    qapp.processEvents()

    theme.set_theme(theme.LIGHT)
    canvas.repaint()
    light_key, light_mat = canvas._preview_key, canvas.grab().toImage().pixelColor(2, 2)
    theme.set_theme(theme.DARK)
    canvas.repaint()
    dark_mat = canvas.grab().toImage().pixelColor(2, 2)

    # (2,2) 在视口上方那条留白里（视口高 360、上下各让出 20），取样点与 dpr 无关。
    assert light_mat.lightness() > dark_mat.lightness()
    assert canvas._preview_key != light_key
    assert theme.current() in canvas._preview_key
    canvas.close()


def test_window_backdrop_cache_invalidates_when_the_theme_changes(window):
    """主窗口那份背景位图同样缓存了衬底色，key 不带档位就会一直留着浅色留白。"""
    background = QPixmap(64, 48)
    background.fill(QColor(25, 88, 155))
    window._background_pixmap = background
    window.apply_theme(theme.LIGHT)
    window._background_cache_key = None
    surface = QPixmap(400, 300)                  # 要留住引用：临时 QPixmap 先析构会崩
    with QPainter(surface) as painter:
        window._paint_background_image(painter)
    light_key = window._background_cache_key
    assert light_key is not None

    window.apply_theme(theme.DARK)
    with QPainter(surface) as painter:
        window._paint_background_image(painter)
    assert window._background_cache_key != light_key


# ── 白色岛：composer 恒白，取色要能按浅色档临时翻 ──────────────

def test_light_surface_flips_the_palette_only_inside_the_scope():
    """深色档里 `light_surface()` 把取色压成浅色档，退出必须还原。

    typography.INK / MUTED / ERROR 是 `set_dark()` 改写的另一份模块级副本，
    所以必须和 `_dark` 一起翻、一起还原——漏了哪一半都会出现"半深半浅"。
    """
    theme.set_theme(theme.DARK)
    outside = theme.color(typography.INK).name()
    assert outside == typography.DARK_INK
    with theme.light_surface():
        assert not theme.is_dark()
        assert typography.INK == typography.LIGHT_INK
        assert theme.color(typography.INK).name() == typography.LIGHT_INK
        assert theme.accent() == "#e0602c", "白卡上的「完全访问」高亮要用浅色档的橙"
    assert theme.is_dark(), "作用域退出后必须还原全局档位"
    assert theme.color(typography.INK).name() == outside
    assert theme.accent() == "#f1d451"


def test_light_surface_nests_and_restores():
    theme.set_theme(theme.DARK)
    with theme.light_surface():
        with theme.light_surface():
            assert not theme.is_dark()
        assert not theme.is_dark()
    assert theme.is_dark()


def test_light_surface_is_a_noop_in_light_mode():
    theme.set_theme(theme.LIGHT)
    with theme.light_surface():
        assert theme.color(typography.INK).name() == typography.LIGHT_INK
        assert theme.accent() == "#e0602c"
    assert not theme.is_dark()
