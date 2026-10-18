"""Settings surfaces follow light, dark and system modes without losing drafts."""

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

def test_settings_window_renders_dark_with_the_app(window):
    dialog = open_settings(window)
    QApplication.processEvents()
    assert light_fraction(dialog.grab().toImage()) < .15


def test_settings_subtree_is_not_a_forced_light_island(window):
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop_settings_style import ROOT_PROPERTY, palette
    dialog = open_settings(window)
    assert dialog.property(ROOT_PROPERTY)
    widgets = [dialog, *dialog.findChildren(QWidget)]
    assert len(widgets) > 40
    assert all(w.property(theme.LIGHT_ISLAND_PROPERTY) is not True for w in widgets)
    assert all(w.property("lightIsland") is not True for w in widgets)
    label = next(label for label in dialog.findChildren(QLabel) if label.text() == "工具权限")
    assert palette()["text"] in label.styleSheet()


def choose_mode(dialog, mode):
    from codepulse.desktop_settings_widgets import ThemeChoice
    button = dialog.findChild(ThemeChoice, "themeChoice_" + mode)
    assert button is not None
    button.click()
    QApplication.processEvents()
    assert button.isChecked()


def test_theme_choices_update_the_existing_page_and_controls(window):
    from PySide6.QtWidgets import QSpinBox, QComboBox
    from codepulse.desktop_settings_style import palette
    dialog = open_settings(window)
    spinner = dialog.findChild(QSpinBox, "settingsMaxIterations")
    spinner.setValue(9)
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        choose_mode(dialog, mode)
        assert theme.current() == mode
        assert palette()["shell"] in dialog.styleSheet()
        combo = dialog.findChild(QComboBox, "settingsPermission")
        assert palette()["field"] in combo.styleSheet()
        assert dialog.findChild(QSpinBox, "settingsMaxIterations") is spinner
        assert spinner.value() == 9
        theme.refresh_widgets(window)
        assert palette()["shell"] in dialog.styleSheet()
    assert light_fraction(dialog.grab().toImage()) > .75


def test_cancel_restores_the_committed_theme(window):
    dialog = open_settings(window)
    choose_mode(dialog, theme.LIGHT)
    dialog.reject()
    QApplication.processEvents()
    assert window.preferences.theme == theme.DARK
    assert theme.current() == theme.DARK
    assert window.side.isVisible()


def test_system_mode_follows_live_system_changes(window, monkeypatch):
    from PySide6.QtWidgets import QComboBox
    from codepulse.desktop_settings_style import palette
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
        assert dialog.findChild(QComboBox, "settingsTheme").currentData() == theme.SYSTEM
    choose_mode(dialog, theme.LIGHT)
    scheme["tier"] = theme.DARK
    window._on_system_scheme_changed()
    assert theme.current() == theme.LIGHT


def test_preview_text_keeps_contrast_when_switching_modes(window):
    from PySide6.QtGui import QTextCursor
    dialog = open_settings(window)
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        choose_mode(dialog, mode)
        for sample in window._settings_builder._appearance_samples:
            cursor = QTextCursor(sample.body.document())
            cursor.movePosition(QTextCursor.MoveOperation.NextCharacter)
            lightness = cursor.charFormat().foreground().color().lightness()
            assert (lightness < 120) if mode == theme.LIGHT else (lightness > 180)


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
