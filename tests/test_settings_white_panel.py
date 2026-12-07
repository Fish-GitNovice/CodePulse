"""Settings surfaces follow light, dark and system modes without losing drafts."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme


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

def test_settings_window_renders_dark_with_the_app(window):
    dialog = open_settings(window)
    QApplication.processEvents()
    assert light_fraction(dialog.grab().toImage()) < .15


def test_settings_subtree_is_not_a_forced_light_island(window):
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.settings.desktop_settings_style import ROOT_PROPERTY, palette
    dialog = open_settings(window)
    assert dialog.property(ROOT_PROPERTY)
    widgets = [dialog, *dialog.findChildren(QWidget)]
    assert len(widgets) > 40
    assert all(w.property(theme.LIGHT_ISLAND_PROPERTY) is not True for w in widgets)
    assert all(w.property("lightIsland") is not True for w in widgets)
    # 「工具权限」那块已经搬到别页，这里不再点名字；取任意一个登记过模板的行标签，
    # 守的是"页面里的文字跟随当前档位调色板"，而不是"某一行标题还在"。
    styled = [label for label in dialog.findChildren(QLabel)
              if label.styleSheet() or label.property(theme.STYLE_TEMPLATE_PROPERTY)]
    assert styled, "设置页里连一个带样式的标签都没有"
    assert any(palette()["text"] in (label.styleSheet() or "") for label in styled)


def choose_mode(dialog, mode):
    from theme_actions import choose_theme
    host = dialog.parentWidget().window()
    choose_theme(host, mode)
    QApplication.processEvents()
    assert host.preferences.theme == mode


def test_theme_choices_update_the_existing_page_and_controls(window):
    from PySide6.QtWidgets import QComboBox
    from codepulse.desktop.settings.desktop_settings_style import palette
    dialog = open_settings(window)
    from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice
    spinner = dialog.findChild(FontSizeChoice, "appearance_chat_font_size")
    spinner.setValue(18)
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        choose_mode(dialog, mode)
        assert theme.current() == mode
        assert palette()["shell"] in dialog.styleSheet()
        combo = dialog.findChild(QComboBox, "settingsPermission")
        # 字段底色现在写在**页面级**样式表里（按 objectName 选中），控件自己只剩
        # 那条隐藏箭头的规则——所以查页面，而不是查控件。
        assert combo is not None and palette()["field"] in dialog.styleSheet()
        assert dialog.findChild(FontSizeChoice, "appearance_chat_font_size") is spinner
        assert spinner.value() == 18
        theme.refresh_widgets(window)
        assert palette()["shell"] in dialog.styleSheet()
    assert light_fraction(dialog.grab().toImage()) > .75


def test_closing_the_page_keeps_the_chosen_theme(window):
    """即改即存：关页不回滚，主题停在刚选的那一档。"""
    dialog = open_settings(window)
    choose_mode(dialog, theme.LIGHT)
    dialog.reject()
    QApplication.processEvents()
    assert window.preferences.theme == theme.LIGHT
    assert theme.current() == theme.LIGHT
    assert window.navigation_sidebar.isVisible()


def test_system_mode_follows_live_system_changes(window, monkeypatch):
    from PySide6.QtWidgets import QComboBox
    from codepulse.desktop.settings.desktop_settings_style import palette
    scheme = {"tier": theme.LIGHT}
    original = theme.resolve
    monkeypatch.setattr(theme, "resolve", lambda name, **kwargs:
                        scheme["tier"] if name == theme.SYSTEM else original(name, **kwargs))
    dialog = open_settings(window)
    choose_mode(dialog, theme.SYSTEM)
    for mode in (theme.DARK, theme.LIGHT, theme.DARK):
        scheme["tier"] = mode
        window._on_system_scheme_changed()
        QApplication.processEvents()
        assert theme.current() == mode
        assert palette()["shell"] in dialog.styleSheet()
        assert dialog.findChild(QComboBox, "settingsTheme") is None
        assert window.preferences.theme == theme.SYSTEM
    choose_mode(dialog, theme.LIGHT)
    scheme["tier"] = theme.DARK
    window._on_system_scheme_changed()
    assert theme.current() == theme.LIGHT


# 设置页样例预览（_appearance_samples）与页脚「取消 / 保存」都已删除：
# 前者重写为局部控件，后者由即改即存取代。两条用例的前提不存在，已删除；
# 白面板上的字色对比由本文件其余用例（row_label / 控件样式）继续守着。


# ── 白底上的控件样式 ──────────────────────────────────────────

def test_light_field_styles_differ_from_the_glass_variant():
    """白面板上的下拉/微调是实体白面 + 可见描边 + 可见箭头。"""
    combo = desktop_panels._combo_style(light=True)
    assert combo != desktop_panels._combo_style(), "浅色变体必须和玻璃变体不同"
    assert "background: #ffffff" in combo
    assert desktop_panels.LIGHT_FIELD_BORDER in combo
    assert "scroll-down.svg" in combo

    spin = desktop_panels._spin_style(light=True)
    assert spin != desktop_panels._spin_style()
    assert "background: #ffffff" in spin
    assert "scroll-up.svg" in spin and "scroll-down.svg" in spin



def test_labels_use_light_literals_so_white_panels_keep_contrast():
    """`row_label` 的模板存浅色档字面量：深色档靠 css() 翻，白面板上原样贴。"""
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.theme.desktop_typography import LIGHT_INK, LIGHT_MUTED

    plain = desktop_panels.row_label("标题")
    muted = desktop_panels.row_label("说明", muted=True)
    for label, ink in ((plain, LIGHT_INK), (muted, LIGHT_MUTED)):
        assert isinstance(label, QLabel)
        template = label.property(theme.STYLE_TEMPLATE_PROPERTY)
        assert ink in template, f"模板应当是浅色字面量，实际 {template!r}"
