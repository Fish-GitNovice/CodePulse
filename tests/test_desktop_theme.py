"""桌面主题（浅色 / 深色 / 跟随系统）的取色与切换。

这里的硬约束是**浅色档一个像素都不能变**——浅色外观是逐轮对着用户截图调出来的，
所以改造后的取色入口在浅色档必须原样返回字面量。深色档才允许做映射。
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography


@pytest.fixture(autouse=True)
def _restore_light_theme():
    """调色板是模块级全局：跑完必须还原，否则会污染同进程的其它用例。"""
    yield
    theme.set_theme(theme.LIGHT)


# ── 调色板本身 ────────────────────────────────────────────────

@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_group_divider_stands_out_from_the_popup_surface(mode):
    """弹层里的分组线必须比卡面**亮**够，否则整块菜单读成一整片。

    深色档曾经直接复用 `border`（#2a2a2c）画菜单分隔线，而卡面是 `sheet`
    （#2c2c2e）——差 2 个灰阶，肉眼完全看不见（用户 2026-11-02 截图：右键菜单
    没有层次）。分组线是"卡面内部"的线，方向必须朝上抬，不能跟着外轮廓往深走。
    """
    theme.set_theme(mode)
    surface = theme.token_color('sheet').lightness()
    divider = theme.token_color('divider').lightness()
    gap = abs(divider - surface)
    # 方向由档位决定：浅色档卡面是白的，线只能往深走；深色档反过来，线要比卡面亮。
    if mode == theme.DARK:
        assert divider > surface, f"深色档分组线落在卡面下：divider {divider} / sheet {surface}"
    assert gap >= 10, f"{mode} 档分组线只差 {gap} 个灰阶，肉眼读不出分组"


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize('ratio', [1., 1.25, 1.5, 2.])
def test_separators_match_sidebar_color_and_single_physical_pixel(mode, ratio):
    from codepulse.desktop.theme.desktop_ui import draw_hairline

    theme.set_theme(mode)
    image = QImage(round(40 * ratio), round(16 * ratio), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        draw_hairline(painter, 0, 5, 40)
    painted = [image.pixelColor(10, y) for y in range(image.height())
               if image.pixelColor(10, y).alpha()]
    assert painted == [theme.token_color('sidebar_border')]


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
    from codepulse.desktop.chat import desktop_chat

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
    dark_title = window.chat_title.palette().color(QPalette.ColorRole.WindowText)
    assert theme.is_dark() is True
    assert typography.INK == typography.DARK_INK

    window.apply_theme(theme.LIGHT)
    assert theme.is_dark() is False
    assert theme.current() == theme.LIGHT
    # The window's metrics stylesheet stays fixed; bounded chrome branches
    # change colors without repolishing every offscreen historical widget.
    assert window.styleSheet() == dark_sheet
    assert window.chat_title.palette().color(QPalette.ColorRole.WindowText) != dark_title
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
    for choice, effective in ((theme.DARK, theme.DARK), (theme.LIGHT, theme.LIGHT),
                              (theme.SYSTEM, theme.LIGHT), (theme.SYSTEM, theme.DARK),
                              (theme.LIGHT, theme.LIGHT), (theme.DARK, theme.DARK)):
        scheme["value"] = effective
        assert window.apply_theme(choice) == effective
        QApplication.processEvents()
        window._layout_stage()
        QApplication.processEvents()
        assert all(item.isVisible() for item in (window.window_controls,
                                                 window.file_workspace.toggle_button))
        # 顶栏右侧那几枚按钮与面包屑末尾的「●」已整组删除（见 desktop_glass 注释）。
        assert not any(hasattr(window, name) for name in
                       ("share_button", "spark_badge", "more_button", "crumb_dot",
                        "crumb_project"))
        assert chrome._timer.isActive()
        geometry = tuple((item.x(), item.y(), item.width(), item.height()) for item in
                         (window.topbar, window.window_controls,
                          window.file_workspace.toggle_button))
        if reference_geometry is None:
            reference_geometry = geometry
        assert geometry == reference_geometry


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_shared_top_chrome_updates_sidebar_toggle(window, chosen):
    window.apply_theme(chosen)
    chrome = window.reference_chrome
    # 顶栏的执行状态胶囊（“就绪 / 运行中”）已按用户要求删除。
    assert not hasattr(chrome, "state"), "顶栏状态胶囊又被加回来了"
    # 顶栏的「■ 停止」已按用户要求去掉，停止入口只剩输入栏那一枚
    # （`send_controls` → `stop_button`），别再在顶栏加回来。
    assert not hasattr(chrome, "stop"), "顶栏的停止按钮又被加回来了"
    window.side_toggle.click()
    QApplication.processEvents()
    window._layout_stage()
    assert window.navigation_sidebar.is_collapsed()
    assert window.left_rail.isVisible()
    assert window.side_toggle.isVisible()
    window.side_toggle.click()
    QApplication.processEvents()
    window._layout_stage()
    assert not window.navigation_sidebar.is_collapsed()


def test_header_theme_action_round_trips_while_settings_are_open(window):
    """Theme lives in the header, commits immediately, and survives closing settings."""
    from codepulse.desktop.shell import desktop_panels
    from theme_actions import choose_theme

    assert window._apply_settings(replace(window.preferences, theme=theme.LIGHT),
                                  changed_fields={"theme"})
    assert theme.is_dark() is False

    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    assert dialog.findChild(desktop_panels.QComboBox, "settingsTheme") is None
    choose_theme(window, theme.DARK)
    QApplication.processEvents()
    assert theme.is_dark() is True                  # 即时生效

    # 关页不回滚：设置项即改即存，没有"取消"这一步。
    dialog.reject()
    QApplication.processEvents()
    assert theme.is_dark() is True
    assert window.preferences.theme == theme.DARK


def test_settings_accept_persists_the_chosen_theme(window, tmp_path):
    """Accepting unrelated settings must preserve the header's committed theme."""
    from codepulse.desktop.shell import desktop_panels
    from theme_actions import choose_theme

    assert window._apply_settings(replace(window.preferences, theme=theme.LIGHT),
                                  changed_fields={"theme"})
    window._open_settings_now()
    QApplication.processEvents()
    assert window._settings_dialog.findChild(desktop_panels.QComboBox, "settingsTheme") is None
    choose_theme(window, theme.DARK)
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
    assert dark & 0xFF == 23              # R —— 低字节
    assert dark >> 8 & 0xFF == 23         # G
    assert dark >> 16 & 0xFF == 23        # B
    assert dark >> 24 & 0xFF == 48        # A —— 深色档要压得更实
    assert light >> 24 & 0xFF == 16       # 浅色档维持原来那个几乎全透明的值
    assert light == 0x10F5F3F2            # 浅色档就是改造前那个字面量，一个 bit 都不能变


def test_wallpaper_backdrop_follows_the_theme_and_stays_opaque():
    """没有背景图（或图读不出来）时，那整片底色以前写死浅灰。

    注意别拿 fit 模式的留白来测：那条带子是照片自己的模糊延伸铺出来的
    （`compose_background` 里 `mode == "fit"` 那一段），衬底色根本露不出来。
    """
    from codepulse.desktop.theme.desktop_wallpaper import compose_background

    theme.set_theme(theme.LIGHT)
    light = compose_background(QPixmap(), QSize(200, 120), "fit").toImage().pixelColor(5, 5)
    theme.set_theme(theme.DARK)
    dark = compose_background(QPixmap(), QSize(200, 120), "fit").toImage().pixelColor(5, 5)

    assert light.alpha() == 255 and dark.alpha() == 255
    assert light.lightness() > dark.lightness()


def test_wallpaper_preview_mat_and_cache_follow_the_theme(qapp):
    """预览卡片的衬底 + 位图缓存都要认档位；缓存不带档位就等于没切。"""
    from codepulse.desktop.theme.desktop_wallpaper import WallpaperCanvas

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


def test_rendered_assistant_text_recolors_on_theme_switch(window):
    """Existing rich-text fragments carry explicit ink; switching back to light
    must not leave a dark-mode reply unreadably pale on the light canvas."""
    window._set_chat_mode(True)
    message = window._start_message("assistant", "这段正文必须跟着主题换色。")
    window.apply_theme(theme.DARK)
    window.apply_theme(theme.LIGHT)
    QApplication.processEvents()
    cursor = message.body.textCursor()
    cursor.setPosition(0)
    cursor.movePosition(cursor.MoveOperation.NextCharacter, cursor.MoveMode.KeepAnchor)
    assert cursor.charFormat().foreground().color().name() == typography.LIGHT_INK
