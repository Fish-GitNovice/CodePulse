"""Three-category settings retain working defaults without exposing advanced UI."""
from dataclasses import replace

from PySide6.QtWidgets import QListWidget, QLineEdit, QStackedWidget, QWidget

from codepulse.desktop_preferences_ui import category_row
from codepulse.desktop_settings_widgets import FontSizeChoice, SettingRow
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
from test_desktop_redesign import app, window, settle


def test_only_common_settings_are_shown_and_hidden_values_survive_edits(window):
    window._apply_settings(replace(window.preferences, scrollbar_width=22, glass_opacity=47))
    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')
    # 「个人资料」是账号入口，排导航最上面；其余分类顺序不变。
    assert [nav.item(i).text() for i in range(nav.count())] == ['个人资料', '通用设置', '模型', '工具']
    # 4 个分类页 + 1 个空状态页
    assert page.findChild(QStackedWidget, 'settingsContents').count() == 5
    # 外观/排版细项不暴露；轮次上限等执行策略由程序管理（runtime_policy），同样不暴露。
    for name in ('appearance_scrollbar_width', 'appearance_glass_opacity',
                 'appearance_chat_font_family', 'typographySpecimen', 'wallpaperFit'):
        assert page.findChild(QWidget, name) is None
    page.findChild(FontSizeChoice, 'appearance_chat_font_size').setValue(18)
    assert window.preferences.max_iterations == MAX_AGENT_ITERATIONS
    assert window.preferences.scrollbar_width == 22
    assert window.preferences.glass_opacity == 47


def test_iteration_limit_stays_program_managed(window):
    """执行轮次上限不再提供设置项：UI 不暴露控件，也不跟随旧配置里的值。"""
    window._apply_settings(replace(window.preferences, max_iterations=17))
    window._open_settings_now()
    page = window._settings_dialog
    assert page.findChild(QWidget, 'settingsMaxIterations') is None
    assert window.preferences.max_iterations == MAX_AGENT_ITERATIONS
    # 默认上限必须够写一个项目：25 轮那种量级会让长任务半路停下。
    assert MAX_AGENT_ITERATIONS >= 100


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
    for query, index in (('字号', category_row('general')),
                         ('模型', category_row('models')),
                         ('get_weather', category_row('tools'))):
        search.setText(query)
        settle(window)
        assert nav.currentRow() == index
    search.setText('壁纸')
    settle(window)
    assert not any(row.isVisible() for row in page.findChildren(SettingRow))
    search.clear()
    nav.setCurrentRow(category_row('general'))
    settle(window)
    assert page.findChild(FontSizeChoice, 'appearance_chat_font_size').isVisible()


def test_section_end_rows_do_not_repeat_the_divider(window):
    """分节末尾的行不再画底线。

    分节之间靠下一节的顶线分隔。末尾行如果也画底线，两条线之间只隔一段
    内容列间距，看起来就是两条并排的连续线条——通用页每个分节都会出现。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QColor

    from codepulse import desktop_theme as theme

    window._open_settings_now()
    page = window._settings_dialog
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('general'))
    settle(window)

    rows = {row.title.text(): row for row in page.findChildren(SettingRow)}
    assert rows['字号大小']._ends_section()
    assert rows['流式显示动效']._ends_section()
    assert not rows['用量']._ends_section()

    image = page.grab().toImage()
    dpr = page.devicePixelRatioF()
    canvas = QColor(theme.token('canvas'))

    def has_divider(row):
        bottom = row.mapTo(page, QPoint(0, row.height() - 1))
        x = int((bottom.x() + row.width() / 2) * dpr)
        first = int((bottom.y() + 0.5) * dpr)
        for y in range(first, min(first + 3, image.height())):
            color = QColor(image.pixel(x, y))
            if abs(color.red() - canvas.red()) + abs(color.green() - canvas.green()) \
                    + abs(color.blue() - canvas.blue()) > 6:
                return True
        return False

    assert has_divider(rows['用量'])
    assert not has_divider(rows['字号大小'])
