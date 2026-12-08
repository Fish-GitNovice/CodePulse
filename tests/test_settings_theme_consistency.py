"""Settings, provider forms and wallpaper controls share the selected palette."""

from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtCore import QEvent, QSize
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QListWidget, QPushButton, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_preferences_ui import category_row


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def write_config(project):
    from codepulse.config import project_config_path

    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "providers:\n"
        "  - use: deepseek\n"
        "    api_key: sk-test\n"
        "    model: deepseek-chat\n",
        encoding="utf-8")
    return path


def worker_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate()
            if t.name == "codepulse-worker" and t.is_alive()]


@pytest.fixture
def window(qapp, tmp_path):
    # 与第一轮同一套前提：窗口**从启动就是深色档**。设置窗与其子窗的"恒白"
    # 只有在这个前提下才有意义（浅色档下它们本来就是白的）。
    settings = desktop_glass.SilverDesktopApp._make_settings()
    settings.setValue("preferences/theme", "dark")
    settings.sync()
    project = tmp_path / "proj"
    write_config(project)
    client = desktop_glass.SilverDesktopApp(project)
    client.show()
    qapp.processEvents()
    assert theme.is_dark(), "夹具前提：窗口应当以深色档启动"
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    # `closeEvent` 里的 worker 循环收尾是**异步**的（SessionEnd + Hook 收口最长
    # ~2.5s，主线程的 join 上限 3.5s）。把残余线程等干净再交还给 conftest 的
    # `_no_leaked_worker_thread` 守卫——否则上一个用例的残影会被算成这个用例的
    # 泄漏，表现就是"单跑绿、连跑红"的随机失败。等不干净时守卫照样会报。
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline and worker_threads():
        QApplication.processEvents()
        time.sleep(0.02)


def open_settings(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None, "设置窗应当已经打开"
    return dialog


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_all_categories_use_one_surface_and_only_page_titles_are_bold(window, mode):
    from dataclasses import replace
    from codepulse.desktop.theme.desktop_typography import FONT_FAMILY, LATIN_FONT_FAMILY
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'})
    page = open_settings(window)
    nav = page.findChild(QListWidget, 'settingsCategories')
    for index in range(nav.count()):
        nav.setCurrentRow(index)
        if index == category_row('models'):
            window._settings_builder._models_page._add()
        QApplication.processEvents()
        for widget in page.findChildren(QWidget):
            if (not isinstance(widget, (QLabel, QPushButton)) or not widget.isVisible()
                    or widget.property('settingsFontSample')):
                continue
            # 字重只有三档：正文 400、卡片/字段标题 Medium、页面标题 700。
            # 标题按 Medium 声明，但 Windows 上的 Noto Sans SC 把 Medium 面登记成
            # 独立字面（weight 仍是 400），所以"是 Medium"要看字面名，不能只看数字。
            medium = {'providerCardTitle', 'settingsFieldLabel', 'settingsSectionLabel',
                      'mediaEngineTitle', 'mediaEngineSectionTitle'}
            font = widget.font()
            if widget.property('settingsPageHeading'):
                assert font.weight() == 700, (widget.objectName(), font.weight())
            elif widget.objectName() in medium or widget.property('settingsSectionHeading'):
                assert font.weight() == 500 or font.styleName() == 'Medium', (
                    widget.objectName(), font.weight(), font.styleName())
            else:
                assert font.weight() in (400, 500), (widget.objectName(), font.weight())
            assert font.families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
        image = page.grab().toImage()
        assert image.pixelColor(image.width()-round(24*image.devicePixelRatio()), 5) == theme.token_color('canvas')
        if index == category_row('models'):
            models = window._settings_builder._models_page
            # 「添加模型」是页面内联面板：表单挂在设置页里，页面本体仍在。
            assert models._overview.isVisible()
            assert models._editor_dialog is not None
            assert models._editor_dialog.isAncestorOf(models._editor.panel)
            assert models._editor._catalog_hint.isHidden()
            assert models._editor._status.isHidden()
            assert not page.findChildren(QWidget, 'providerModelsEmpty')
            models._close_editor()


def make_provider_editor(parent):
    from codepulse.desktop.settings.desktop_provider_editor import ProviderEditor
    from codepulse.desktop.settings.desktop_settings_style import finish_surface
    editor = ProviderEditor(parent, existing=[], on_save=lambda _: None, on_cancel=lambda: None)
    finish_surface(editor.panel, sheet=True)
    return editor


def forced_light_widgets(root) -> list[str]:
    """Settings must not leave child controls pinned to the light theme."""
    widgets = [root, *root.findChildren(QWidget)]
    return [w.objectName() or type(w).__name__ for w in widgets
            if w.property(theme.LIGHT_ISLAND_PROPERTY) is True]


def sample_picture() -> QPixmap:
    picture = QPixmap(200, 150)
    picture.fill(QColor("#cc3366"))
    return picture


# ── 子窗也是恒白面板 ──────────────────────────────────────────

def test_provider_form_dialog_follows_the_app_theme(window):
    form = make_provider_editor(window)
    try:
        assert len(form.panel.findChildren(QWidget)) > 25, "表单窗应当构建出足够多的控件"
        missing = forced_light_widgets(form.panel)
        assert not missing, f"这些控件没被登记成浅色面板：{missing[:8]}"
    finally:
        form.panel.close()
        form.panel.deleteLater()
        QApplication.processEvents()


def test_wallpaper_editor_follows_the_app_theme(window):
    editor = desktop_panels.WallpaperEditor(window, window, sample_picture(), 1.2, .5, .5)
    try:
        missing = forced_light_widgets(editor.dialog)
        assert not missing, f"这些控件没被登记成浅色面板：{missing[:8]}"
        roles = {button.text(): button.objectName()
                 for button in editor.dialog.findChildren(desktop_glass.LiquidButton)}
        assert roles.get("应用") == "settingsPrimary"
        assert roles.get("取消") == "settingsGhost"
    finally:
        editor.dialog.close()
        editor.dialog.deleteLater()
        QApplication.processEvents()


# ── 下拉弹层：弹出列表也要跟主题 ─────────────────────────────

def test_combo_popup_rules_are_part_of_the_combo_style():
    """`_combo_style` 必须带 `QComboBox QAbstractItemView` 规则。

    弹层是独立顶层窗口，`QComboBox` 那条只管闭合态；漏掉弹层规则的话，深色
    面板上一拉就是一块白底 + 浅字的列表（字色继承深档，反而更看不清）。
    """
    style = desktop_panels._combo_style(light=True)
    assert "QComboBox QAbstractItemView" in style, "弹层列表必须显式上色"
    assert "selection-background-color" in style, "选中项也要有配色"
    glass = desktop_panels._combo_style()
    assert "QComboBox QAbstractItemView" in glass
    assert glass != style, "两个档位不能共享同一份字面量（要各自走翻档）"


def test_combo_popup_container_is_recolored(window):
    """弹层**容器**（四周那圈边）不认父控件的样式表选择器，必须单独贴。"""
    from codepulse.desktop.settings.desktop_settings_style import palette, style_combo_popups

    form = make_provider_editor(window)
    try:
        style_combo_popups(form.panel)
        container = form._protocol.view().window()
        assert palette()["field"] in container.styleSheet(), "弹层容器必须贴上当前档配色"
        assert palette()["border"] in container.styleSheet()
    finally:
        form.panel.close()
        form.panel.deleteLater()
        QApplication.processEvents()


def test_nested_settings_surface_refreshes_with_the_theme(qapp):
    """嵌套的设置面（自己带 ROOT_PROPERTY 的弹窗）也要随主题重贴整表。

    `refresh_surface(root)` 遍历子树时，内部控件走模板翻档；而嵌套 root（模型
    表单弹窗）的模板被 `finish_surface` 清空了，以前没有任何分支会替它重贴
    `stylesheet(p)`——对它直接调一次外层 refresh 就会漏。真实链路里
    `refresh_widgets()` 会逐个 root 重刷，所以这条是给"直接对外层调 refresh"的
    调用方上的保险。
    """
    from codepulse.desktop.settings.desktop_settings_style import (
        DARK_PALETTE,
        LIGHT_PALETTE,
        finish_surface,
        refresh_surface,
    )

    was_dark = theme.is_dark()
    page = QWidget()
    page.setObjectName("settingsPage")
    finish_surface(page, sheet=True)
    form = make_provider_editor(page)
    page.show()
    QApplication.processEvents()
    try:
        for name, shell in (("dark", DARK_PALETTE["shell"]), ("light", LIGHT_PALETTE["shell"])):
            theme.set_theme(name)
            refresh_surface(page)
            QApplication.processEvents()
            sheet = form.panel.styleSheet()
            assert shell in sheet, f"切到 {name} 档后，嵌套弹窗的样式表应当重贴（缺 {shell}）"
            stale = LIGHT_PALETTE["shell"] if name == "dark" else DARK_PALETTE["shell"]
            # 只看"底色"：`#ffffff` 在深色档里仍是强调色按钮上的字色（`color:#ffffff`），
            # 那是正确用法。残留旧档的标志是它还被当成背景/纸面在用。
            compact = sheet.replace(" ", "")
            assert f"background:{stale}" not in compact, \
                f"切到 {name} 档后仍把旧档 shell 色 {stale} 当底色"
    finally:
        theme.set_theme("dark" if was_dark else "light")
        form.panel.close()
        form.panel.deleteLater()
        page.deleteLater()
        QApplication.processEvents()


# ── 服务商列表：登记模板，不裸贴样式表 ────────────────────────

def test_inline_provider_picker_uses_the_settings_palette(window):
    from codepulse.desktop.settings.desktop_settings_style import palette, style_combo_popups
    form = make_provider_editor(window)
    try:
        assert not form.panel.isWindow()
        assert form._preset.count() >= 2
        theme.refresh_widgets(window)
        style_combo_popups(form.panel)
        container = form._preset.view().window()
        assert palette()["field"] in container.styleSheet()
        assert not forced_light_widgets(form.panel)
    finally:
        form.panel.deleteLater()
        QApplication.processEvents()


# ── 白底控件：复选框指示器 / 壁纸预览描边 ────────────────────

def test_checkbox_indicator_is_drawn_explicitly():
    """样式表接管 `QCheckBox` 后 Qt 不再画默认指示器，必须显式画方框。

    漏掉的话深色档下只剩一个"✓"（连框都没有），白底上更是一片空白。
    """
    style = desktop_panels._check_style()
    assert "QCheckBox::indicator" in style, "必须显式声明指示器，否则 Qt 不画方框"
    assert "width: 15px" in style and "height: 15px" in style
    from codepulse.desktop.settings.desktop_settings_style import adapt_sheet, palette
    assert palette()["checked"] in adapt_sheet(style, palette())
    assert "field-check.svg" in style, "勾选态应当用白色对勾图"
    assert "background: #ffffff" in style, "未勾选态应当是白底方框"


def test_field_check_asset_exists():
    """白勾图必须真的在磁盘上——样式表里写了个不存在的 url 会静默不画。"""
    from codepulse.desktop.shell.desktop_panels import _ASSETS
    from pathlib import Path

    asset = Path(_ASSETS) / "field-check.svg"
    assert asset.is_file(), f"缺少复选框用的白勾图：{asset}"
    assert "#ffffff" in asset.read_text(encoding="utf-8")


# 背景预览缩略图（wallpaperPreview）已随设置页改版迁到「透明主题」插件配置，
# 白卡描边约定不再适用于设置页，原用例已删除。壁纸的绘制与描边由
# tests/test_desktop_wallpaper.py 覆盖。


# ── 设置页内的选中态色板共用 ──────────────────────────────────

def test_selection_palette_is_shared_across_white_panels(window):
    """设置分类和服务商列表的选中 / 悬停色保持一致。"""
    dialog = open_settings(window)
    # `SettingsDialog.build()` 返回的就是 `SettingsPage` 本身（objectName 同名），
    # 所以模板挂在 dialog 上，而不是某个子控件上。
    assert dialog.objectName() == "settingsPage"
    template = dialog.styleSheet()
    assert template

    from codepulse.desktop.settings.desktop_settings_style import palette
    editor = make_provider_editor(dialog)
    picker = editor.panel.styleSheet()
    for colour in (palette()["selected"], palette()["hover"]):
        assert colour in template, f"设置分类缺了 {colour}"
        assert colour in picker, f"服务商列表缺了 {colour}"


# ── 取景框衬底跟着浅色岛走 ────────────────────────────────────

def test_wallpaper_canvas_letterbox_follows_the_light_island(window):
    """壁纸编辑器的取景框衬底是**绘制期取色**，必须跟着浅色岛翻。

    这是第一轮漏掉的一类：样式表能靠模板钉住，但 `theme.color()` 是绘制时
    才求值的——白面板正中会挖出一块深色框。
    """
    from codepulse.desktop.theme.desktop_wallpaper import WallpaperCanvas

    canvas = WallpaperCanvas(sample_picture(), QSize(800, 600), 1., .5, .5)
    canvas.resize(400, 400)
    try:
        assert theme.is_dark(), "夹具前提：应当处于深色档"
        dark = canvas.grab().toImage().pixelColor(3, 3)
        assert dark.red() < 120, f"深色档下取景框衬底应当是深的，实际 {dark.name()}"

        theme.make_light_island(canvas)
        light = canvas.grab().toImage().pixelColor(3, 3)
        assert light.red() > 185 and light.green() > 185, \
            f"恒白面板里取景框衬底没跟着翻浅：{light.name()}"
    finally:
        canvas.deleteLater()
        QApplication.processEvents()


def test_wallpaper_canvas_preview_cache_is_invalidated_by_the_island(window):
    """预览位图里折进了主题相关的衬底，所以浅色岛也必须进缓存 key。

    不进 key 的话，先按深色档折一次位图、再打上浅色岛，`update()` 只会把旧
    位图重画一遍——白面板里留一圈深色留白。
    """
    from codepulse.desktop.theme.desktop_wallpaper import WallpaperCanvas

    canvas = WallpaperCanvas(sample_picture(), QSize(800, 600), 1., .5, .5)
    canvas.resize(400, 400)
    try:
        canvas.grab()
        first_key = canvas._preview_key
        theme.make_light_island(canvas)
        canvas.grab()
        assert canvas._preview_key != first_key, "浅色岛没有让预览缓存失效"
    finally:
        canvas.deleteLater()
        QApplication.processEvents()


def test_settings_controls_paint_uniform_1px_borders_at_150_percent_dpi(window):
    """150% 缩放下设置页按钮/卡片/输入框四边均应为均匀 1 物理像素描边，不再出现上下发虚或偏细。"""
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QComboBox, QFrame, QLineEdit

    page = open_settings(window)
    nav = page.findChild(QListWidget, 'settingsCategories')
    nav.setCurrentRow(category_row('models'))
    QApplication.processEvents()
    try:
        edit_btn = next(b for b in page.findChildren(QPushButton) if b.objectName() == 'providerEdit')
        card = next(f for f in page.findChildren(QFrame) if f.objectName() == 'providerCard')
        search = page.findChild(QLineEdit, 'settingsSearch')
        nav.setCurrentRow(category_row('general'))
        QApplication.processEvents()
        combo = page.findChild(QComboBox, 'settingsPermission')

        for widget, border_token, fill_token in (
            (edit_btn, 'border_strong', 'sheet'),
            (card, 'line_strong', 'sheet'),
            (search, 'border', 'sheet'),
            (combo, 'line', 'sheet'),
        ):
            image = QImage(int(widget.width() * 1.5), int(widget.height() * 1.5),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(1.5)
            image.fill(theme.token_color('sheet'))
            widget.render(image)
            expected_border = theme.token_color(border_token)
            expected_fill = theme.token_color(fill_token)
            cx, cy = image.width() // 2, image.height() // 2
            assert image.pixelColor(cx, 0) == expected_border
            assert image.pixelColor(cx, 1) == expected_fill
            assert image.pixelColor(cx, image.height() - 1) == expected_border
            assert image.pixelColor(cx, image.height() - 2) == expected_fill
            assert image.pixelColor(0, cy) == expected_border
            assert image.pixelColor(1, cy) == expected_fill
            assert image.pixelColor(image.width() - 1, cy) == expected_border
            assert image.pixelColor(image.width() - 2, cy) == expected_fill
    finally:
        page.reject()
        QApplication.processEvents()


def test_provider_mode_tabs_paint_active_pill_after_switching(window):
    """切换「第三方模型提供商 / 自定义模型 API」后，两个分段按钮都应绘制相同的选中底框与描边。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    from codepulse.desktop.settings.desktop_settings_style import palette as settings_palette

    page = open_settings(window)
    nav = page.findChild(QListWidget, 'settingsCategories')
    nav.setCurrentRow(category_row('models'))
    window._settings_builder._models_page._add()
    panel = window._settings_builder._models_page._editor_dialog
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and panel.graphicsEffect() is not None:
        QApplication.processEvents()
        time.sleep(0.02)
    QApplication.processEvents()
    try:
        buttons = panel.findChildren(QPushButton, 'providerMode')
        assert len(buttons) == 2
        preset_btn, custom_btn = buttons
        assert preset_btn.isChecked() and not custom_btn.isChecked()
        for btn in buttons:
            assert btn.property('_crispSurfaceBound') is True
            assert btn.testAttribute(Qt.WidgetAttribute.WA_Hover)

        def render_button(btn):
            dpr = btn.devicePixelRatioF() or 1.0
            img = QImage(round(btn.width() * dpr), round(btn.height() * dpr),
                         QImage.Format.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(dpr)
            img.fill(theme.token_color('selected'))
            btn.render(img)
            return img

        p = settings_palette()
        expected_border = QColor(p['border_strong'])
        expected_fill = QColor(p['panel'])
        expected_idle = QColor(p['selected'])

        preset_img = render_button(preset_btn)
        assert preset_img.pixelColor(preset_img.width() // 2, 0) == expected_border
        assert preset_img.pixelColor(preset_img.width() // 2, 2) == expected_fill

        custom_btn.click()
        QApplication.processEvents()
        assert custom_btn.isChecked() and not preset_btn.isChecked()

        custom_img = render_button(custom_btn)
        assert custom_img.pixelColor(custom_img.width() // 2, 0) == expected_border
        assert custom_img.pixelColor(custom_img.width() // 2, 2) == expected_fill

        preset_idle_img = render_button(preset_btn)
        assert preset_idle_img.pixelColor(preset_idle_img.width() // 2, 0) == expected_idle
        assert preset_idle_img.pixelColor(preset_idle_img.width() // 2, 2) == expected_idle
    finally:
        page.reject()
        QApplication.processEvents()
