"""第二轮审计：设置界面配色的**一致性**。

第一轮解决的是"主界面深色时，设置窗必须是白的"。第二轮要保证的是：**同一块
白面板里，所有控件用的是同一套白底配色**，不再有孤岛式的异类。回归这几条：

- 「添加 / 编辑模型」表单窗也是恒白面板——它挂在设置窗底下，漏了它就成了
  "白控件压在深灰底上"（用户截图里那块雾面灰的由来）；
- 服务商列表走**登记模板**而不是裸 `setStyleSheet`——裸调用不随面板翻档，
  主题刷新时会原地留一块浅灰；
- 白底复选框要**显式画指示器**——样式表一接管 `QCheckBox`，Qt 就不再画默认
  指示器，只剩一个孤零零的"✓"；
- 壁纸编辑器的取景框衬底也要翻浅色，否则白面板正中挖出一块深色框；
- 选中态色板全应用共用一支强调色浅色调，别的地方是 `#e2edfb`，设置分类不
  该是另一支中性灰。
"""

from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtCore import QEvent, QSize
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QListWidget, QWidget

from codepulse import desktop_glass, desktop_models, desktop_panels
from codepulse import desktop_theme as theme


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


def unmarked(root) -> list[str]:
    """整棵子树里没有拿到浅色面板标记的控件（返回可读名字）。"""
    widgets = [root, *root.findChildren(QWidget)]
    return [w.objectName() or type(w).__name__ for w in widgets
            if w.property(theme.LIGHT_ISLAND_PROPERTY) is not True]


def sample_picture() -> QPixmap:
    picture = QPixmap(200, 150)
    picture.fill(QColor("#cc3366"))
    return picture


# ── 子窗也是恒白面板 ──────────────────────────────────────────

def test_provider_form_dialog_is_a_light_island(window):
    """「添加 / 编辑模型」表单窗整棵子树都登记成浅色面板。

    它挂在设置窗底下（`parent=window`），漏了这一步就是深色底 + 白色输入框。
    """
    form = desktop_models.ProviderForm(window, existing=[], editing=None)
    try:
        assert len(form.dialog.findChildren(QWidget)) > 25, "表单窗应当构建出足够多的控件"
        missing = unmarked(form.dialog)
        assert not missing, f"这些控件没被登记成浅色面板：{missing[:8]}"
    finally:
        form.dialog.close()
        form.dialog.deleteLater()
        QApplication.processEvents()


def test_wallpaper_editor_is_a_light_island(window):
    """壁纸编辑器（外观 → 调整大小与位置）同样恒白，且主次按钮有明确角色。"""
    editor = desktop_panels.WallpaperEditor(window, window, sample_picture(), 1.2, .5, .5)
    try:
        missing = unmarked(editor.dialog)
        assert not missing, f"这些控件没被登记成浅色面板：{missing[:8]}"
        roles = {button.text(): button.objectName()
                 for button in editor.dialog.findChildren(desktop_glass.LiquidButton)}
        assert roles.get("应用") == "settingsPrimary"
        assert roles.get("取消") == "settingsGhost"
    finally:
        editor.dialog.close()
        editor.dialog.deleteLater()
        QApplication.processEvents()


# ── 服务商列表：登记模板，不裸贴样式表 ────────────────────────

def test_provider_picker_registers_a_light_template(window):
    """服务商列表必须是**登记过模板**的白面板控件。

    裸 `setStyleSheet` 的版本在主题刷新时会原地留一块浅灰——正是用户截图里
    那块"雾面灰板子"。所以这里查三件事：模板登记了、模板是浅色变体、刷新后
    不会被翻深。
    """
    form = desktop_models.ProviderForm(window, existing=[], editing=None)
    try:
        listing = form.dialog.findChild(QListWidget, "modelProviderPicker")
        assert listing is not None, "表单窗里应当有服务商列表"
        template = listing.property(theme.STYLE_TEMPLATE_PROPERTY)
        assert template, "服务商列表必须登记模板（裸 setStyleSheet 不随面板翻档）"
        assert template == desktop_models._picker_style(light=True)
        assert "#ffffff" in template and "#d3dae2" in template
        assert template != desktop_models._picker_style(), "浅色变体不能和玻璃变体相同"

        theme.refresh_widgets(window)
        QApplication.processEvents()
        assert listing.styleSheet() == template, "主题刷新把服务商列表翻档了"
    finally:
        form.dialog.close()
        form.dialog.deleteLater()
        QApplication.processEvents()


# ── 白底控件：复选框指示器 / 壁纸预览描边 ────────────────────

def test_checkbox_indicator_is_drawn_explicitly():
    """样式表接管 `QCheckBox` 后 Qt 不再画默认指示器，必须显式画方框。

    漏掉的话深色档下只剩一个"✓"（连框都没有），白底上更是一片空白。
    """
    style = desktop_panels._check_style()
    assert "QCheckBox::indicator" in style, "必须显式声明指示器，否则 Qt 不画方框"
    assert "width: 15px" in style and "height: 15px" in style
    assert "#3b82f6" in style, "勾选态应当用强调色实心底"
    assert "field-check.svg" in style, "勾选态应当用白色对勾图"
    assert "background: #ffffff" in style, "未勾选态应当是白底方框"


def test_field_check_asset_exists():
    """白勾图必须真的在磁盘上——样式表里写了个不存在的 url 会静默不画。"""
    from codepulse.desktop_panels import _ASSETS
    from pathlib import Path

    asset = Path(_ASSETS) / "field-check.svg"
    assert asset.is_file(), f"缺少复选框用的白勾图：{asset}"
    assert "#ffffff" in asset.read_text(encoding="utf-8")


def test_wallpaper_preview_border_is_visible_on_white(window):
    """背景预览的描边不能再用"白玻璃"——那压在白卡上完全看不见。"""
    dialog = open_settings(window)
    preview = dialog.findChild(QLabel, "wallpaperPreview")
    assert preview is not None, "外观页应当有背景预览"
    sheet = preview.property(theme.STYLE_TEMPLATE_PROPERTY) or preview.styleSheet()
    assert "rgba(255,255,255" not in sheet, "白玻璃描边在白卡上等于隐形"
    assert "#d3dae2" in sheet, "预览框要有可见的浅灰描边"


# ── 选中态色板全应用共用 ──────────────────────────────────────

def test_selection_palette_is_shared_across_white_panels(window):
    """设置分类的选中 / 悬停色要和「模型」页服务商列表用同一支强调色浅色调。

    原来是中性灰 `#e8edf1`，是整个设置窗里唯一的异类。
    """
    dialog = open_settings(window)
    # `SettingsDialog.build()` 返回的就是 `SettingsPage` 本身（objectName 同名），
    # 所以模板挂在 dialog 上，而不是某个子控件上。
    assert dialog.objectName() == "settingsPage"
    template = dialog.property(theme.STYLE_TEMPLATE_PROPERTY)
    assert template, "设置页应当登记过样式表模板"

    picker = desktop_models._picker_style(light=True)
    for colour in ("#e2edfb", "#f1f6fc"):
        assert colour in template, f"设置分类缺了 {colour}"
        assert colour in picker, f"服务商列表缺了 {colour}"


# ── 取景框衬底跟着浅色岛走 ────────────────────────────────────

def test_wallpaper_canvas_letterbox_follows_the_light_island(window):
    """壁纸编辑器的取景框衬底是**绘制期取色**，必须跟着浅色岛翻。

    这是第一轮漏掉的一类：样式表能靠模板钉住，但 `theme.color()` 是绘制时
    才求值的——白面板正中会挖出一块深色框。
    """
    from codepulse.desktop_wallpaper import WallpaperCanvas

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
    from codepulse.desktop_wallpaper import WallpaperCanvas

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
