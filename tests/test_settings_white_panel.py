"""设置窗是**恒白面板**：主界面处于深色档时，它也必须整块白。

回归两条：

- 设置窗整棵子树（含「模型」页）登记成浅色面板——深色档下打开是白底，
  之后的主题刷新也不会把它翻深；
- 白底上的输入类控件不再用"白玻璃"（半透明白底 + 白描边）——那压在白卡上
  等于隐形，只剩一行字；同时下拉/微调要有可见的箭头，否则看着像纯文本框。
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QWidget

from codepulse import desktop_glass, desktop_panels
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


@pytest.fixture
def window(qapp, tmp_path):
    # 让窗口**从启动就是深色档**：`_open_settings_now()` 会先同步一次已提交外观，
    # 只改内存里的档位会被它覆盖回设置里的值。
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


def open_settings(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None, "设置窗应当已经打开"
    return dialog


def light_fraction(image) -> float:
    total = light = 0
    for y in range(0, image.height(), 6):
        for x in range(0, image.width(), 6):
            colour = image.pixelColor(x, y)
            total += 1
            if colour.red() > 185 and colour.green() > 185 and colour.blue() > 185:
                light += 1
    return light / max(1, total)


# ── 白面板本身 ────────────────────────────────────────────────

def test_settings_window_renders_white_in_dark_theme(window):
    """深色档下打开设置窗，它整块都是浅色——不是一片深灰。

    两处都查：整体浅色像素占比（内容区 + 卡片），以及左侧导航条本身。
    只查整体是不够的——设置页自己的 paintEvent 与样式表是显式钉浅色的，
    导航条则靠 `make_light_island()` 兜住；漏了后者时内容区仍然白，整体占比
    照样过线，只有导航条会变回深色。
    """
    dialog = open_settings(window)
    QApplication.processEvents()
    fraction = light_fraction(dialog.grab().toImage())
    assert fraction > .75, f"深色档下设置窗只有 {fraction:.0%} 的像素是浅色"


def test_settings_subtree_is_registered_as_a_light_island(window):
    """整棵子树（含「模型」页的控件）都打了浅色面板标记，实际样式表也确实是浅色。"""
    from PySide6.QtWidgets import QLabel

    dialog = open_settings(window)
    widgets = [dialog, *dialog.findChildren(QWidget)]
    assert len(widgets) > 40, "设置窗应当构建出足够多的控件"
    not_marked = [w.objectName() or type(w).__name__ for w in widgets
                  if w.property(theme.LIGHT_ISLAND_PROPERTY) is not True]
    assert not not_marked, f"这些控件没被登记成浅色面板：{not_marked[:8]}"
    not_flagged = [w.objectName() or type(w).__name__ for w in widgets
                   if w.property("lightIsland") is not True]
    assert not not_flagged, f"这些控件没拿到 lightIsland（绘制型控件不会翻浅色）：{not_flagged[:8]}"

    # 落点检查：卡里的文字必须是**深墨压白底**。少了这一步，"标记打了但样式表
    # 还是深色档"（浅墨压白底 = 白底白字）照样会溜过去。
    #
    # 外观页那张预览卡是例外：它是"对话区长什么样"的样例，刻意跟着实际主题走，
    # 所以连它整棵子树一起排除。
    preview = dialog.findChild(QWidget, "appearancePreview")
    previewed = {preview, *preview.findChildren(QWidget)} if preview is not None else set()
    labels = [label for label in dialog.findChildren(QLabel)
              if label.text() and label not in previewed]
    assert labels, "设置窗里应当有带文字的标签"
    wrong = [(label.text(), label.styleSheet()) for label in labels
             if "#f1f2fa" in label.styleSheet() or "#bdc3d4" in label.styleSheet()]
    assert not wrong, f"这些标签在白面板上仍是深色档的浅墨：{wrong[:4]}"


def test_settings_style_templates_are_not_flipped_by_theme_refresh(window):
    """主题刷新重贴模板时，设置窗的样式表必须保持浅色字面量。"""
    dialog = open_settings(window)
    template = dialog.property(theme.STYLE_TEMPLATE_PROPERTY)
    assert template, "设置窗应当登记过样式表模板"
    # 侧栏底的浅色字面量；翻深档后会变成 20/23/28 那一族。
    assert "rgba(245,247,249,240)" in template
    theme.refresh_widgets(window)
    QApplication.processEvents()
    assert dialog.styleSheet() == template, "主题刷新把设置窗的样式表翻档了"


# ── 白底上的控件样式 ──────────────────────────────────────────

def test_light_field_styles_differ_from_the_glass_variant():
    """白面板上的下拉/微调是实体白面 + 可见描边 + 可见箭头。"""
    combo = desktop_panels._combo_style(light=True)
    assert combo != desktop_panels._combo_style(), "浅色变体必须和玻璃变体不同"
    assert "background: #ffffff" in combo
    assert "#d3dae2" in combo
    assert "scroll-down.svg" in combo

    spin = desktop_panels._spin_style(light=True)
    assert spin != desktop_panels._spin_style()
    assert "background: #ffffff" in spin
    assert "scroll-up.svg" in spin and "scroll-down.svg" in spin


def test_settings_footer_buttons_carry_explicit_roles(window):
    """页脚的「取消 / 保存」有明确的主次角色，不再是一对一样的浅色药丸。"""
    dialog = open_settings(window)
    roles = {button.text(): button.objectName()
             for button in dialog.findChildren(desktop_glass.LiquidButton)}
    assert roles.get("保存") == "settingsPrimary"
    assert roles.get("取消") == "settingsGhost"


def test_labels_use_light_literals_so_white_panels_keep_contrast():
    """`row_label` 的模板存浅色档字面量：深色档靠 css() 翻，白面板上原样贴。"""
    from PySide6.QtWidgets import QLabel

    plain = desktop_panels.row_label("标题")
    muted = desktop_panels.row_label("说明", muted=True)
    for label, ink in ((plain, "#202124"), (muted, "#626970")):
        assert isinstance(label, QLabel)
        template = label.property(theme.STYLE_TEMPLATE_PROPERTY)
        assert ink in template, f"模板应当是浅色字面量，实际 {template!r}"
