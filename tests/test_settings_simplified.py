"""Three-category settings retain working defaults without exposing advanced UI."""
from dataclasses import replace

from PySide6.QtWidgets import QListWidget, QLineEdit, QStackedWidget, QWidget

from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.desktop.settings.desktop_settings_widgets import FONT_SIZE_CHOICES, FontSizeChoice, SettingRow
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle


def test_only_common_settings_are_shown_and_hidden_values_survive_edits(window):
    window._apply_settings(replace(window.preferences, scrollbar_width=16, glass_opacity=47))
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
    assert window.preferences.scrollbar_width == 16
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
    assert [choice.itemData(i) for i in range(choice.count())] == list(FONT_SIZE_CHOICES)
    choice.setValue(18)
    settle(window)
    assert message.body.font().pixelSize() == 18
    assert window.input.font().pixelSize() == 18
    assert window.preferences.chat_font_size == 18
    page.reject()
    window._open_settings_now()
    assert window._settings_dialog.findChild(FontSizeChoice, 'appearance_chat_font_size').value() == 18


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
    # 「壁纸」现在是真选项了（内置图 + 本地图片），改用仍然被移除的细项做这条断言：
    # 搜索命不中任何行时必须一行都不露，而不是把上一轮的结果留在屏上。
    search.setText('滚动条宽度')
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

    window._open_settings_now()
    page = window._settings_dialog
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('general'))
    settle(window)

    rows = {row.title.text(): row for row in page.findChildren(SettingRow)}
    assert rows['字号大小']._ends_section()
    assert rows['流式显示动效']._ends_section()
    assert not rows['用量']._ends_section()

    dpr = page.devicePixelRatioF()
    scroll = page.findChild(QStackedWidget, 'settingsContents').currentWidget()

    def sample(row):
        """(行末像素, 行自身底色)。

        行可能落在滚动视口下方：先滚进可视区再截图，否则采样点落到图外，
        `not has_divider(...)` 会**假通过**——面板变矮后「用量」行正好在视口外。
        底色取行内上方几个像素处，而不是固定的 canvas token：行现在落在分节
        卡片（wash）上，拿画布白当基准会把卡片底色误判成"有底线"。
        底部留 40px 而不是贴着视口边缘：滚动区底边压着一层渐隐（内容没到底时
        提示"下面还有"，见 `CenteredSettingsPage.EDGE_FADE_HEIGHT`），行末落在
        那 34px 里会被淡淡染一层，读数就不再是行自己的底色。
        """
        scroll.ensureWidgetVisible(row, 0, 80)
        vp = scroll.viewport()
        bar = scroll.verticalScrollBar()
        row_bottom_vp = row.mapTo(vp, QPoint(0, row.height())).y()
        safe_margin = 52
        if row_bottom_vp > vp.height() - safe_margin and bar.value() < bar.maximum():
            bar.setValue(min(bar.maximum(), bar.value() + row_bottom_vp - (vp.height() - safe_margin)))
        settle(window)
        image = page.grab().toImage()
        bottom = row.mapTo(page, QPoint(0, row.height() - 1))
        x = int((bottom.x() + row.width() / 2) * dpr)
        y = int((bottom.y() + 0.5) * dpr)
        assert 0 <= y < image.height() - 1, f'{row.title.text()} 没滚进可视区，采样不可信'
        background_y = int((row.mapTo(page, QPoint(0, 4)).y() + 0.5) * dpr)
        return QColor(image.pixel(x, y)), QColor(image.pixel(x, background_y))

    def differs(a, b):
        return abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue()) > 6

    line, background = sample(rows['用量'])
    assert differs(line, background), '分节中间的行应当画底线'
    for name in ('字号大小', '流式显示动效'):
        line, background = sample(rows[name])
        assert not differs(line, background), f'{name} 是分节末尾，不该再画底线'
