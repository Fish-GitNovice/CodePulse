"""Split, expanded settings retain program-managed policy while exposing user options."""
from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QListWidget, QPushButton, QStackedWidget, QWidget

from codepulse.desktop.settings.desktop_preferences_ui import CATEGORY_DEFS, category_row
from codepulse.desktop.settings.desktop_settings_widgets import (
    FONT_SIZE_CHOICES, FontSizeChoice, GlassOpacityChoice, ModeCardGroup,
    ScrollbarWidthChoice, SegmentedChoice, SettingRow, SettingsSwitch,
)
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS
from test_desktop_redesign import app, window, settle  # noqa: F401


def test_split_categories_and_expanded_appearance_options_preserve_exact_values(window):
    window._apply_settings(replace(window.preferences, scrollbar_width=15, glass_opacity=47))
    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')
    assert [nav.item(i).text() for i in range(nav.count())] == [
        '通用', '外观', '快捷键', '个人资料', '规则与记忆',
        '权限与安全', '工作区', '模型', '工具', 'MCP 服务',
    ]
    assert nav.currentRow() == category_row('general')
    assert page.findChild(QStackedWidget, 'settingsContents').count() == len(CATEGORY_DEFS) + 1

    nav.setCurrentRow(category_row('appearance'))
    settle(window)
    size_choice = page.findChild(FontSizeChoice, 'appearance_chat_font_size')
    opacity_choice = page.findChild(GlassOpacityChoice, 'appearance_glass_opacity')
    scrollbar_choice = page.findChild(ScrollbarWidthChoice, 'appearance_scrollbar_width')
    font_family_choice = page.findChild(QComboBox, 'appearance_chat_font_family')
    assert all(w is not None for w in (size_choice, opacity_choice, scrollbar_choice, font_family_choice))
    assert opacity_choice.value() == 47
    assert scrollbar_choice.value() == 15

    size_choice.setValue(18)
    settle(window)
    assert window.preferences.max_iterations == MAX_AGENT_ITERATIONS
    assert window.preferences.scrollbar_width == 15
    assert window.preferences.glass_opacity == 47

    opacity_choice.setValue(60)
    scrollbar_choice.setValue(12)
    settle(window)
    assert window.preferences.glass_opacity == 60
    assert window.preferences.scrollbar_width == 12
    assert 'width:12px' in window.transcript.verticalScrollBar().styleSheet()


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
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('appearance'))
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


def test_search_reaches_each_category_and_clears_unknown_options(window):
    window._open_settings_now()
    page = window._settings_dialog
    search = page.findChild(QLineEdit, 'settingsSearch')
    nav = page.findChild(QListWidget, 'settingsCategories')
    for query, index in (('发送快捷键', category_row('general')),
                         ('字号', category_row('appearance')),
                         ('插入换行', category_row('shortcuts')),
                         ('工作区', category_row('workspace')),
                         ('完全访问', category_row('permissions')),
                         ('模型', category_row('models')),
                         ('get_weather', category_row('tools')),
                         ('添加工具服务', category_row('mcp'))):
        search.setText(query)
        settle(window)
        assert nav.currentRow() == index, (query, nav.currentRow(), index)

    search.setText('definitely-unknown-preference-xyz')
    settle(window)
    assert not any(row.isVisible() for row in page.findChildren(SettingRow))
    search.clear()
    nav.setCurrentRow(category_row('appearance'))
    settle(window)
    assert page.findChild(FontSizeChoice, 'appearance_chat_font_size').isVisible()


def test_expanded_general_and_permission_controls_drive_runtime_behavior(window):
    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')
    nav.setCurrentRow(category_row('general'))
    settle(window)

    # 1. 发送快捷键切换：Ctrl+Enter 模式下普通 Enter 换行，Ctrl+Enter 触发发送。
    shortcut_ctrl = page.findChild(SegmentedChoice, 'settingsSendShortcut')
    assert shortcut_ctrl is not None
    shortcut_ctrl.setCurrentIndex(shortcut_ctrl.findData('ctrl_enter'))
    settle(window)
    assert window.preferences.send_shortcut == 'ctrl_enter'
    assert window.input.send_shortcut == 'ctrl_enter'
    submitted = []
    window.input.submitted.connect(lambda: submitted.append(True))
    window.input.setPlainText('hello')
    QApplication.sendEvent(
        window.input,
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
    )
    assert not submitted and '\n' in window.input.toPlainText()
    QApplication.sendEvent(
        window.input,
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier),
    )
    assert submitted == [True]

    # 2. 默认能力模式同步输入栏与偏好（简洁下拉行控件）。
    cap_combo = page.findChild(QComboBox, 'settingsCapabilityMode')
    assert cap_combo is not None
    cap_combo.setCurrentIndex(cap_combo.findData('thorough'))
    settle(window)
    assert window.preferences.capability_mode == 'thorough'
    assert window.capability_mode == 'thorough'

    # 3. 后台完成提醒在通用页，自动滚动与默认展开过程详情在外观页落盘并同步。
    notify_complete = page.findChild(SettingsSwitch, 'settingsNotifyOnComplete')
    notify_complete.setChecked(False)
    settle(window)
    assert window.notify_on_complete is False

    nav.setCurrentRow(category_row('appearance'))
    settle(window)
    auto_scroll = page.findChild(SettingsSwitch, 'settingsAutoScrollChat')
    expand_activity = page.findChild(SettingsSwitch, 'settingsExpandActivity')
    auto_scroll.setChecked(False)
    expand_activity.setChecked(True)
    settle(window)
    assert window.transcript.auto_scroll_enabled is False
    assert window.expand_activity_details is True

    # 4. 权限与安全独立页：完全访问确认开关与项目信任管理。
    nav.setCurrentRow(category_row('permissions'))
    settle(window)
    confirm_switch = page.findChild(SettingsSwitch, 'settingsConfirmFullAccess')
    assert confirm_switch.isChecked() is True
    confirm_switch.setChecked(False)
    settle(window)
    assert window.confirm_full_access is False
    assert page.findChild(QPushButton, 'settingsProjectPermissionPolicy') is not None
    assert page.findChild(QPushButton, 'settingsProjectConfigTrust') is not None
    assert page.findChild(QPushButton, 'settingsProjectMcpTrust') is not None


def test_section_end_rows_do_not_repeat_the_divider(window):
    """分节末尾的行不再画底线。

    分节之间靠下一节的顶线分隔。末尾行如果也画底线，两条线之间只隔一段
    内容列间距，看起来就是两条并排的连续线条——各分节卡片都需要守此规则。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QColor

    window._open_settings_now()
    page = window._settings_dialog
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('general'))
    settle(window)

    rows = {row.title.text(): row for row in page.findChildren(SettingRow)}
    assert rows['回复智能审校']._ends_section()
    assert rows['网络代理']._ends_section()
    assert not rows['后台完成提醒']._ends_section()

    dpr = page.devicePixelRatioF()
    scroll = page.findChild(QStackedWidget, 'settingsContents').currentWidget()

    def sample(row):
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

    line, background = sample(rows['后台完成提醒'])
    assert differs(line, background), '分节中间的行应当画底线'
    for name in ('回复智能审校', '网络代理'):
        line, background = sample(rows[name])
        assert not differs(line, background), f'{name} 是分节末尾，不该再画底线'


def test_expanded_workspace_memory_appearance_and_tools_controls_wire_real_behavior(window):
    from codepulse.desktop.settings.desktop_settings_widgets import CodeFontSizeChoice, TerminalScrollbackChoice
    from codepulse.desktop.theme.desktop_smooth_scroll import smooth_scroll_enabled
    from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode

    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')

    # 1. 外观：主题卡片组、平滑滚动开关与代码终端字号同步。
    nav.setCurrentRow(category_row('appearance'))
    settle(window)
    theme_cards = page.findChild(ModeCardGroup, 'appearance_theme')
    assert theme_cards is not None and theme_cards.currentData() in ('light', 'dark', 'system')
    assert theme_cards.findData('system') >= 0
    smooth = page.findChild(SettingsSwitch, 'settingsSmoothScroll')
    assert smooth is not None and smooth.isChecked() is True
    smooth.click()
    settle(window)
    assert window.preferences.smooth_scroll is False
    assert smooth_scroll_enabled() is False
    smooth.click()
    settle(window)
    assert smooth_scroll_enabled() is True

    code_size = page.findChild(CodeFontSizeChoice, 'appearance_code_font_size')
    assert code_size is not None
    code_size.setValue(16)
    settle(window)
    assert window.preferences.code_font_size == 16
    assert WorkspaceCode.CODE_FONT_SIZE == 16

    # 2. 快捷键：内联按键帽速查列表。
    from PySide6.QtWidgets import QLabel
    nav.setCurrentRow(category_row('shortcuts'))
    settle(window)
    keycaps = [lbl for lbl in page.findChildren(QLabel, 'settingsKeycap') if lbl.isVisible()]
    assert len(keycaps) >= 6

    # 3. 工作区与数据：Shell、缓冲行数、代码自动换行、会话导出、环境自检与偏好重置。
    nav.setCurrentRow(category_row('workspace'))
    settle(window)
    shell_combo = page.findChild(QComboBox, 'settingsTerminalShell')
    scrollback = page.findChild(TerminalScrollbackChoice, 'settingsTerminalScrollback')
    word_wrap = page.findChild(SettingsSwitch, 'settingsCodeWordWrap')
    assert all(w is not None for w in (shell_combo, scrollback, word_wrap))
    shell_combo.setCurrentIndex(shell_combo.findData('powershell'))
    scrollback.setValue(5000)
    word_wrap.click()
    settle(window)
    assert window.preferences.terminal_shell == 'powershell'
    assert window.preferences.terminal_scrollback == 5000
    assert window.preferences.code_word_wrap is False
    assert WorkspaceCode.CODE_WORD_WRAP is False
    assert page.findChild(QPushButton, 'settingsExportSession') is not None
    doctor_btn = page.findChild(QPushButton, 'settingsRunDoctor')
    assert doctor_btn is not None
    doctor_btn.click()
    QTest.qWait(100)
    settle(window)
    doctor_report = page.findChild(QWidget, 'settingsDoctorReport')
    assert doctor_report is not None and doctor_report.isVisible()
    assert page.findChild(QPushButton, 'settingsResetPreferences') is not None

    # 4. 记忆与知识：自动提取记忆开关、索引重建、技能扫描。
    nav.setCurrentRow(category_row('memory'))
    settle(window)
    auto_mem = page.findChild(SettingsSwitch, 'settingsAutoMemory')
    rebuild_btn = page.findChild(QPushButton, 'settingsMemoryRebuild')
    refresh_skills = page.findChild(QPushButton, 'settingsRefreshSkills')
    assert all(w is not None for w in (auto_mem, rebuild_btn, refresh_skills))
    auto_mem.click()
    settle(window)
    assert window.preferences.auto_memory_enabled is False
    rebuild_btn.click()
    settle(window)

    # 5. 工具：恢复默认开关。
    nav.setCurrentRow(category_row('tools'))
    settle(window)
    reset_tools = page.findChild(QPushButton, 'settingsToolsResetDefaults')
    git_cap = page.findChild(QWidget, 'settingsCapability_git')
    assert reset_tools is not None and git_cap is not None
    QTest.mouseClick(git_cap, Qt.MouseButton.LeftButton)
    settle(window)
    assert 'git_status' not in window.preferences.enabled_tools
    reset_tools.click()
    settle(window)
    assert 'git_status' in window.preferences.enabled_tools


def test_mature_agent_settings_controls_wire_real_runtime(window):
    from PySide6.QtWidgets import QPlainTextEdit
    from codepulse.compact.manager import auto_compact_enabled
    from codepulse.permission.os_sandbox import sandbox_enabled, set_os_sandbox_enabled

    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')

    # 1. 通用设置：回复审校 + 防休眠 + 网络代理弹窗配置与环境变量恢复。
    import os
    from PySide6.QtCore import QTimer
    nav.setCurrentRow(category_row('general'))
    settle(window)
    review_sw = page.findChild(SettingsSwitch, 'settingsReplyReview')
    sleep_sw = page.findChild(SettingsSwitch, 'settingsPreventSleep')
    proxy_btn = page.findChild(QPushButton, 'settingsProxyConfig')
    assert review_sw is not None and sleep_sw is not None and proxy_btn is not None
    review_sw.click()
    sleep_sw.click()

    def _set_proxy():
        dlg = QApplication.activeModalWidget()
        assert dlg is not None
        dlg.findChild(QLineEdit, 'settingsProxyInput').setText('http://127.0.0.1:7890')
        dlg.findChild(QPushButton, 'settingsProxySave').click()

    QTimer.singleShot(0, _set_proxy)
    proxy_btn.click()
    settle(window)
    assert window.preferences.reply_review_enabled is False
    assert window.reply_review_enabled is False
    assert window.preferences.prevent_sleep_during_turn is True
    assert window.preferences.proxy_url == 'http://127.0.0.1:7890'
    assert os.environ.get('HTTPS_PROXY') == 'http://127.0.0.1:7890'

    def _clear_proxy():
        dlg = QApplication.activeModalWidget()
        assert dlg is not None
        dlg.findChild(QPushButton, 'settingsProxyClear').click()
        dlg.findChild(QPushButton, 'settingsProxySave').click()

    QTimer.singleShot(0, _clear_proxy)
    proxy_btn.click()
    settle(window)
    assert window.preferences.proxy_url == ''

    # 2. 工作区与终端：自动检查点开关。
    nav.setCurrentRow(category_row('workspace'))
    settle(window)
    ckpt_sw = page.findChild(SettingsSwitch, 'settingsAutoCheckpoints')
    assert ckpt_sw is not None
    assert page.findChild(QPushButton, 'settingsWorktreePrune') is not None
    ckpt_sw.click()
    settle(window)
    assert window.preferences.auto_checkpoints_enabled is False
    assert window.session_controller.auto_checkpoints_enabled is False

    # 3. 规则与记忆：已移除多余回复风格，专注自定义指令与 CODEPULSE.md 弹窗编辑、记忆列表管理。
    from pathlib import Path
    from codepulse.config import user_config_path
    from codepulse.memory.manager import MemoryManager
    from codepulse.permission.persist import list_user_rules, persist_local_directory, local_directories

    mgr = getattr(window, 'memory_manager', None) or MemoryManager(window.project)
    mgr.apply([{
        'action': 'create',
        'level': 'project',
        'slug': 'note_test',
        'name': '测试约定',
        'description': '只改设置不改路由',
        'type': 'project',
        'body': '保持最小改动。',
    }])
    assert any(m.path.name == 'project_note_test.md' for m in mgr.load_all())
    persist_local_directory(window.project, str(Path(window.project) / 'extra_trusted_dir'))
    (Path(window.project) / 'extra_trusted_dir').mkdir(exist_ok=True)
    # 重开设置页以验证内联记忆与附加目录渲染和删除交互。
    window._settings_dialog.reject()
    window._open_settings_now()
    page = window._settings_dialog
    nav = page.findChild(QListWidget, 'settingsCategories')

    nav.setCurrentRow(category_row('memory'))
    settle(window)
    # 主设置列表内不再直接铺开笨重的多行输入框。
    assert not page.findChildren(QPlainTextEdit)
    edit_inst_btn = page.findChild(QPushButton, 'settingsEditCustomInstructions')
    edit_rules_btn = page.findChild(QPushButton, 'settingsEditProjectRules')
    mem_del_btn = page.findChild(QPushButton, 'settingsMemoryDelete_0')
    assert page.findChild(QWidget, 'settingsResponseStyle') is None
    assert edit_inst_btn is not None
    assert edit_rules_btn is not None
    assert mem_del_btn is not None

    def _fill_custom_instructions():
        dlg = QApplication.activeModalWidget()
        assert dlg is not None
        dlg.findChild(QPlainTextEdit, 'settingsCustomInstructions').setPlainText('请始终先运行 pytest 验证改动。')
        dlg.findChild(QPushButton, 'settingsCustomInstructionsSave').click()

    QTimer.singleShot(0, _fill_custom_instructions)
    edit_inst_btn.click()

    def _fill_project_rules():
        dlg = QApplication.activeModalWidget()
        assert dlg is not None
        dlg.findChild(QPlainTextEdit, 'settingsProjectRulesEdit').setPlainText('# CODEPULSE.md\n\n- 修改前先跑定向测试。\n')
        dlg.findChild(QPushButton, 'settingsProjectRulesSave').click()

    QTimer.singleShot(0, _fill_project_rules)
    edit_rules_btn.click()

    mem_del_btn.click()
    settle(window)
    assert window.preferences.custom_instructions == '请始终先运行 pytest 验证改动。'
    assert (Path(window.project) / 'CODEPULSE.md').read_text(encoding='utf-8').startswith('# CODEPULSE.md')
    assert not any(m.path.name == 'project_note_test.md' for m in mgr.load_all())
    prompt = window._agent_system_prompt(window.providers[window.provider_index])
    assert '请始终先运行 pytest 验证改动。' in prompt

    # 4. 权限与安全：OS 沙箱开关、弹窗添加 Allow/Deny 规则与受信任目录管理。
    nav.setCurrentRow(category_row('permissions'))
    settle(window)
    sandbox_sw = page.findChild(SettingsSwitch, 'settingsOsSandbox')
    rule_open_btn = page.findChild(QPushButton, 'settingsPermRuleAddOpen')
    dir_rm = page.findChild(QPushButton, 'settingsTrustedDirRemove_0')
    assert all(w is not None for w in (sandbox_sw, rule_open_btn, dir_rm))
    sandbox_sw.click()

    def _fill_perm_rule():
        dlg = QApplication.activeModalWidget()
        assert dlg is not None
        eff = dlg.findChild(SegmentedChoice, 'settingsPermRuleEffect')
        tool = dlg.findChild(QComboBox, 'settingsPermRuleTool')
        pat = dlg.findChild(QLineEdit, 'settingsPermRulePattern')
        eff.setCurrentIndex(eff.findData('allow'))
        tool.setCurrentIndex(tool.findData('run'))
        pat.setText('pytest *')
        dlg.findChild(QPushButton, 'settingsPermRuleAdd').click()

    QTimer.singleShot(0, _fill_perm_rule)
    rule_open_btn.click()
    settle(window)
    data_dir = user_config_path(getattr(window, 'user_config_path', None)).parent
    assert {'rule': 'run(pytest *)', 'effect': 'allow'} in list_user_rules(data_dir)
    rule_del = page.findChild(QPushButton, 'settingsPermRuleDelete_0')
    assert rule_del is not None
    rule_del.click()
    dir_rm.click()
    settle(window)
    assert not list_user_rules(data_dir)
    assert not local_directories(window.project)
    assert window.preferences.os_sandbox_enabled is False
    assert sandbox_enabled() is False

    # 5. 模型：长对话自动压缩上下文开关。
    nav.setCurrentRow(category_row('models'))
    settle(window)
    compact_sw = page.findChild(SettingsSwitch, 'settingsAutoCompact')
    assert compact_sw is not None
    compact_sw.click()
    settle(window)
    assert window.preferences.auto_compact_enabled is False
    assert auto_compact_enabled() is False

    # 恢复模块级全局状态，避免影响同进程后续测试。
    set_os_sandbox_enabled(None)
    nav.setCurrentRow(category_row('models'))
    settle(window)
    page.findChild(SettingsSwitch, 'settingsAutoCompact').click()
    settle(window)
    assert auto_compact_enabled() is True
