"""Three-category settings retain working defaults without exposing advanced UI."""
from dataclasses import replace

from PySide6.QtWidgets import QListWidget, QLineEdit, QSpinBox, QStackedWidget, QWidget

from codepulse.desktop_settings_widgets import FontSizeChoice, SettingRow
from test_desktop_redesign import app, window, settle


def test_only_common_settings_are_shown_and_hidden_values_survive_edits(window):
    window._apply_settings(replace(window.preferences, max_iterations=17, scrollbar_width=22, glass_opacity=47))
    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')
    assert [nav.item(i).text() for i in range(nav.count())] == ['通用设置', '模型', '工具']
    assert page.findChild(QStackedWidget, 'settingsContents').count() == 4
    # 轮次上限是例外：它会直接决定"任务能不能做完"，必须让用户改得到；
    # 其余外观/排版细项仍然不暴露。
    for name in ('appearance_scrollbar_width', 'appearance_glass_opacity',
                 'appearance_chat_font_family', 'typographySpecimen', 'wallpaperFit'):
        assert page.findChild(QWidget, name) is None
    page.findChild(FontSizeChoice, 'appearance_chat_font_size').setValue(18)
    assert window.preferences.max_iterations == 17
    assert window.preferences.scrollbar_width == 22
    assert window.preferences.glass_opacity == 47


def test_max_iterations_control_edits_the_limit(window):
    """设置里的「自动执行轮次上限」要能改、能落盘、能回读。"""
    window._open_settings_now()
    page = window._settings_dialog
    rounds = page.findChild(QSpinBox, 'settingsMaxIterations')
    assert rounds is not None
    assert rounds.value() == window.preferences.max_iterations
    # 默认上限必须够写一个项目：25 轮那种量级会让长任务半路停下。
    assert rounds.value() >= 100
    rounds.setValue(600)
    settle(window)
    assert window.preferences.max_iterations == 600
    page.reject()
    window._open_settings_now()
    assert window._settings_dialog.findChild(QSpinBox, 'settingsMaxIterations').value() == 600


def test_size_dropdown_follows_into_input_and_persists(window):
    # 字号下拉改的是正文字号，输入框与正文同字号（其余 input.font 断言均锁此契约，
    # 见 test_font_styles / test_appearance_sync / test_code_card_layout）。
    message = window._start_message('assistant', '会话内容。')
    window.input.setPlainText('输入框内容')
    window._open_settings_now()
    page = window._settings_dialog
    choice = page.findChild(FontSizeChoice, 'appearance_chat_font_size')
    assert [choice.itemData(i) for i in range(choice.count())] == list(range(12, 25))
    choice.setValue(20)
    settle(window)
    assert message.body.font().pixelSize() == 20
    assert window.input.font().pixelSize() == 20
    assert window.preferences.chat_font_size == 20
    page.reject()
    window._open_settings_now()
    assert window._settings_dialog.findChild(FontSizeChoice, 'appearance_chat_font_size').value() == 20


def test_search_reaches_each_category_and_clears_removed_options(window):
    window._open_settings_now()
    page = window._settings_dialog
    search = page.findChild(QLineEdit, 'settingsSearch')
    nav = page.findChild(QListWidget, 'settingsCategories')
    for query, index in (('字号', 0), ('模型', 1), ('get_weather', 2)):
        search.setText(query)
        settle(window)
        assert nav.currentRow() == index
    search.setText('壁纸')
    settle(window)
    assert not any(row.isVisible() for row in page.findChildren(SettingRow))
    search.clear()
    nav.setCurrentRow(0)
    settle(window)
    assert page.findChild(FontSizeChoice, 'appearance_chat_font_size').isVisible()
