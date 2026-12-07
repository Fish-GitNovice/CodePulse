"""The saved font size is an application-wide, reversible typography scale."""
from dataclasses import replace

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication, QLabel, QStyleOptionViewItem

from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.shell.desktop_navigation import ConversationDelegate
from codepulse.desktop.theme.desktop_popup import refresh_popup_fonts
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.glass.controls import GlassSessionPopup
from test_font_styles import qapp, window, text_fragments  # noqa: F401
from test_font_styles import text_fragments


def change_size(window, size):
    window._apply_appearance(replace(window.preferences, chat_font_size=size), fields={"chat_font_size"})
    QApplication.processEvents()


@pytest.mark.parametrize("size", [13, 15, 18])
def test_size_changes_sidebar_settings_and_chat_together(window, size):
    message = window._start_message("assistant", "正文和 **加粗文字**")
    brand = window.findChild(QLabel, "brand")
    change_size(window, size)
    assert ui_font(14).pixelSize() == size
    assert brand.font().pixelSize() == typography.ui_px(15)
    # 侧栏分区标题 11px（参考图里「空间 (2)」比正文小一档，2026-11-01 从 12 改的）。
    assert window.recent_heading.font().pixelSize() == typography.ui_px(11)
    assert window.input.font().pixelSize() == size
    assert window.close_button.height() == window.window_bar.height()
    assert message.body.font().pixelSize() == size
    assert message.footer_slot.height() >= message.time_label.fontMetrics().height()
    assert all(fmt.font().pixelSize() == size for _, fmt in text_fragments(message.body))
    window._open_settings_now()
    QApplication.processEvents()
    page = window._settings_dialog
    # All native settings labels follow the same scale, including those built later.
    labels = [label for label in page.findChildren(QLabel) if label.text() == "字号大小"]
    assert labels
    assert labels[0].font().pixelSize() >= size


def test_repeated_changes_do_not_accumulate_and_new_popups_match(window):
    brand = window.findChild(QLabel, "brand")
    for size in (18, 16, 13, 18, 14):
        change_size(window, size)
        assert brand.font().pixelSize() == typography.ui_px(15)
        assert window.input.font().pixelSize() == size
        popup = GlassSessionPopup(window, [("打开文件夹", lambda: None)])
        popup.ensurePolished()
        refresh_popup_fonts(popup)
        QApplication.processEvents()
        row = popup.rows[0]
        # Compact menu rows use the current 14px design baseline.
        assert row.font().pixelSize() == typography.ui_px(14)
        assert row.height() >= row.fontMetrics().height()
        refresh_popup_fonts(popup)
        assert row.font().pixelSize() == typography.ui_px(14)
        popup.close()


def test_cached_popups_resize_and_refresh_painted_fonts_with_settings(window, qapp, tmp_path):
    from codepulse.desktop.workspace.desktop_artifacts import ArtifactCard
    from codepulse.desktop.theme.desktop_combo_popup import ComboPopup
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector, ModelSettingsPopup
    from codepulse.desktop.theme.desktop_ui import AnimatedComboBox

    card = ArtifactCard(tmp_path / '项目说明.md', window)
    menu = card.build_menu()
    combo = AnimatedComboBox(window)
    combo.addItems(['选项甲', '选项乙'])
    choices = ComboPopup(combo)
    selector = ModelReasoningSelector()
    selector.setParent(window)
    for index in range(100):
        selector.addItem(f'model-{index}', index)
    model_popup = ModelSettingsPopup(selector)
    model_choices = model_popup.choice_page
    menu.ensurePolished()
    choices.ensurePolished()
    try:
        for size in (18, 13, 16, 14):
            change_size(window, size)
            assert menu.width() == typography.ui_px(156)
            assert menu.rows[0].font().pixelSize() == typography.ui_px(13)
            assert menu.rows[0].height() >= menu.rows[0].fontMetrics().height()
            assert all(font.pixelSize() == size for font in choices._delegate.fonts.values())
            assert choices._delegate.metrics[False].height() == choices._delegate.metrics[True].height()
            assert model_popup.width() == typography.ui_px(ModelSettingsPopup.MIN_CARD_WIDTH)
            assert all(font.pixelSize() == typography.ui_px(12.5)
                       for font in model_choices.view.itemDelegate().fonts)
    finally:
        menu.close()
        choices.close()
        model_popup.close()
        selector.deleteLater()
        combo.deleteLater()
        card.deleteLater()


def test_open_menu_keeps_following_size_changes_without_closing(window, qapp):
    menu = GlassSessionPopup(window, [('打开文件夹', lambda: None)])
    menu.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    menu.show()
    try:
        for size in (18, 13, 16, 14):
            change_size(window, size)
            assert menu.isVisible()
            assert menu.width() == typography.ui_px(216)
            row = menu.rows[0]
            assert row.font().pixelSize() == typography.ui_px(14)
            assert row.height() >= row.fontMetrics().height()
            assert menu.height() >= menu.layout().minimumSize().height()
    finally:
        menu.close()


def test_tooltip_style_is_idempotent_at_a_large_font_size(window):
    from codepulse.desktop.theme.desktop_tooltip import TOOLTIP_FONT_SIZE, ensure_tip_style, TOOLTIP_STYLE
    from codepulse.desktop.theme.desktop_scaling import scaled_stylesheet
    change_size(window, 18)
    tip = QLabel("查看全部产物", window)
    assert ensure_tip_style(tip)
    assert tip.styleSheet() == scaled_stylesheet(TOOLTIP_STYLE)
    tip.ensurePolished()
    assert not ensure_tip_style(tip)
    assert tip.font().pixelSize() == typography.ui_px(TOOLTIP_FONT_SIZE)


def test_conversation_hover_card_follows_size_after_reopening_and_theme_changes(window, qapp):
    from codepulse.desktop.theme.desktop_popup import CARD_MAX_TITLE_W

    card = window.sidebar_navigation.hover_card
    title = "帮我生成一张图片，要求：傍晚时分的日本郊外街道，电影级摄影，低机位中近景"
    preview = "本轮执行失败，已保留当前对话历史。"
    window.resize(1440, 1000)
    for size in (*range(13, 19), 14, 18):
        change_size(window, size)
        for mode in ("light", "dark"):
            window.apply_theme(mode)
            card.show_for(title, "1 天前", "默认工作区", QRect(30, 120, 180, 30), preview)
            qapp.processEvents()
            for label, base in ((card.title, typography.SIDEBAR_TITLE_SIZE),
                                (card.project, 12), (card.separator, 12), (card.time, 12)):
                assert label.font().pixelSize() == typography.ui_px(base)
                assert label.height() >= label.fontMetrics().height()
            assert card.title.width() == typography.ui_px(CARD_MAX_TITLE_W)
            card.hide()


def test_new_hover_card_uses_the_current_scale(window, qapp):
    from codepulse.desktop.theme.desktop_popup import HoverCard
    change_size(window, 18)
    card = HoverCard(window)
    card.show_for("新建的悬停卡", "刚刚", "默认工作区", QRect(30, 120, 180, 30), "摘要内容")
    qapp.processEvents()
    assert card.title.font().pixelSize() == typography.ui_px(typography.SIDEBAR_TITLE_SIZE)
    assert card.title.font().weight() == 500
    assert card.project.font().pixelSize() == typography.ui_px(12)
    assert card.time.font().pixelSize() == typography.ui_px(12)
    card.hide()


def test_hover_card_title_matches_the_row_title_it_describes(window, qapp):
    """卡片标题和它描述的那一行必须是同一号字。

    同一段文字在行里是 13px、鼠标移上去变成 14px 加粗，用户看到的就是"两个
    不一样的系统"（2026-11-14 反馈截图）。字号统一走 `SIDEBAR_TITLE_SIZE`，
    层次只靠字重区分。
    """
    from codepulse.desktop.theme.desktop_popup import HoverCard

    delegate = ConversationDelegate(window)
    delegate._prepare_fonts(True)          # 紧凑档 = 上屏的会话行
    card = HoverCard(window)
    card.show_for("帮我生成一个段5秒的视频，要求：一只橘黄色的猫趴在窗台上",
                  "20 天前", "默认工作区", QRect(30, 120, 180, 30), "视频已生成完成。")
    qapp.processEvents()
    assert card.title.font().pixelSize() == delegate._title_strong_font.pixelSize()
    assert card.title.font().pixelSize() == delegate._title_font.pixelSize()
    card.hide()


def test_dropdown_permission_and_workspace_popups_use_current_fonts_and_space(window, qapp):
    from codepulse.desktop.shell.desktop_aether import WorkspacePopup
    from codepulse.desktop.theme.desktop_combo_popup import ComboPopup
    from codepulse.desktop.chat.desktop_permissions import PermissionPopup
    from codepulse.desktop.theme.desktop_ui import AnimatedComboBox
    window.resize(1440, 1000)
    for size in (18, 13, 16):
        change_size(window, size)
        permission = PermissionPopup(window.permission_menu)
        permission.show()
        qapp.processEvents()
        assert permission.description.font().pixelSize() == typography.ui_px(13)
        assert permission.height() >= permission.layout().totalHeightForWidth(permission.width())
        permission.close()

        combo = AnimatedComboBox(window)
        combo.setProperty("modelCatalogue", True)
        combo.addItems(["模型甲", "模型乙"])
        popup = ComboPopup(combo)
        popup.show()
        qapp.processEvents()
        label = popup._summary
        assert label.font().pixelSize() == typography.ui_px(13)
        assert label.height() == typography.ui_px(26)
        assert label.height() >= label.fontMetrics().height()
        popup.close()
        combo.deleteLater()

        workspace = WorkspacePopup(window.workspace_picker, [("one", "默认工作区")],
                                   "one", lambda _: None, lambda: None)
        workspace.show()
        qapp.processEvents()
        assert workspace.search.font().pixelSize() == size
        assert workspace.search.height() == typography.ui_px(30)
        workspace.filter_projects("没有匹配")
        qapp.processEvents()
        assert workspace.empty.height() == typography.ui_px(40)
        assert workspace.scroll.height() >= workspace.empty.height()
        workspace.close()


def test_confirmation_context_tip_and_native_menus_scale_together(window, qapp):
    from codepulse.desktop.chat.desktop_full_access import DIALOG_WIDTH, FullAccessDialog
    from codepulse.desktop.shell.desktop_panels import ContextPopup
    from PySide6.QtWidgets import QMenu, QMessageBox
    window.resize(1440, 1000)
    for size in (18, 13, 16):
        change_size(window, size)
        dialog = FullAccessDialog(window)
        dialog.ensurePolished()
        qapp.processEvents()
        dialog.layout().activate()
        assert dialog.width() == typography.ui_px(DIALOG_WIDTH)
        assert dialog.acknowledgement.font().pixelSize() == typography.ui_px(13)
        assert dialog.acknowledgement.width() >= dialog.acknowledgement.minimumSizeHint().width()
        assert dialog.close_button.width() == typography.ui_px(26)
        dialog.reject()

        tip = ContextPopup(window)
        tip.set_values(9300, 200000, 150000, 0)
        tip.ensurePolished()
        qapp.processEvents()
        tip.adjustSize()
        assert tip.usage.font().pixelSize() == typography.ui_px(13)
        assert tip._fraction.font().pixelSize() == typography.ui_px(12)
        assert tip.height() >= tip.usage.fontMetrics().height()
        tip.deleteLater()

        for menu in (window.window_bar.file_menu, window.window_bar.edit_menu):
            assert menu.font().pixelSize() == typography.ui_px(13)
        menu = QMenu(window)
        menu.addAction("打开文件夹")
        menu.ensurePolished()
        assert menu.font().pixelSize() == typography.ui_px(15)
        menu.deleteLater()
        native_dialog = QMessageBox(window)
        native_dialog.setText("快捷键与消息确认")
        native_dialog.ensurePolished()
        assert native_dialog.font().pixelSize() == typography.ui_px(15)
        native_dialog.deleteLater()


def test_open_confirmation_reflows_after_all_child_fonts_change(window, qapp):
    from codepulse.desktop.chat.desktop_full_access import DIALOG_WIDTH, FullAccessDialog
    window.resize(1440, 1000)
    dialog = FullAccessDialog(window)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    dialog.show()
    try:
        for size in (18, 13, 16, 14):
            change_size(window, size)
            assert dialog.width() == typography.ui_px(DIALOG_WIDTH)
            assert dialog.acknowledgement.font().pixelSize() == typography.ui_px(13)
            assert dialog.acknowledgement.width() >= dialog.acknowledgement.minimumSizeHint().width()
            assert dialog.height() == dialog.layout().totalHeightForWidth(dialog.width())
    finally:
        dialog.reject()


def test_inline_approval_uses_current_size_and_reflows_live(window, qapp):
    import asyncio
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_approval import ApprovalCard, REVEAL_MS
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1440, 1000)
    window.show()
    window._set_chat_mode(True)
    qapp.processEvents()
    loop = asyncio.new_event_loop()
    request = SimpleNamespace(tool_name="write", content="修改 example.py", arguments={}, reason="需要你的确认")
    card = ApprovalCard(window, request, loop.create_future(), loop, lambda _: None)
    card.animation.pause()
    card.animation.setCurrentTime(REVEAL_MS)
    try:
        for size in (18, 13, 16, 14):
            change_size(window, size)
            assert card.title.font().pixelSize() == typography.ui_px(16)
            assert card.details.font().pixelSize() == typography.ui_px(13)
            assert card.allow_button.height() == typography.ui_px(36)
            assert card.body.height() >= card.body.layout().minimumSize().height()
    finally:
        card.dispose(cancel=True)
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()


def test_permission_config_dialog_reflows_with_current_scale(window, qapp, tmp_path):
    from types import SimpleNamespace
    from codepulse.desktop.settings.desktop_permission_trust import DIALOG_WIDTH, PermissionConfigDialog
    window.resize(1440, 1000)
    rules = SimpleNamespace(trust=SimpleNamespace(approvals=lambda: {}))
    policy = SimpleNamespace(path=tmp_path / "permissions.yaml", summary="确认额外目录权限", scope="project", pending=True)
    dialog = PermissionConfigDialog(window, rules, policy)
    dialog.ensurePolished()
    try:
        for size in (18, 13, 16, 14):
            change_size(window, size)
            assert dialog.width() == typography.ui_px(DIALOG_WIDTH)
            assert dialog.details.font().pixelSize() == typography.ui_px(12)
            assert dialog.trust_button.height() >= dialog.trust_button.fontMetrics().height()
            assert dialog.height() >= dialog.details.height()
    finally:
        dialog.reject()


def test_permission_config_dialog_fits_its_rule_box_to_the_rules(window, qapp, tmp_path):
    """规则框高度跟着规则条数走：旧版固定 180px，两条规则也铺一块空面板。"""
    from types import SimpleNamespace
    from codepulse.desktop.settings.desktop_permission_trust import CODE_SIZE, PermissionConfigDialog

    rules = SimpleNamespace(trust=SimpleNamespace(approvals=lambda: {}))

    def build(summary):
        policy = SimpleNamespace(path=tmp_path / "permissions.local.yaml", summary=summary,
                                 scope="project", pending=True)
        dialog = PermissionConfigDialog(window, rules, policy)
        dialog.ensurePolished()
        return dialog

    few = build("allow: find(**/*)\nallow: mcp__fetch__fetch(*)")
    many = build("\n".join(f"allow: rule_{i}(**/*)" for i in range(40)))
    try:
        assert few.details.height() < typography.ui_px(90)
        assert many.details.height() > few.details.height()
        # 封顶后由面板内部滚动，弹窗不会跟着规则条数无限长高。
        assert many.details.height() <= typography.ui_px(180)
        # 规则内容是代码，必须是等宽字（宽度与界面正文那族不同，这里按墨宽判定）。
        from PySide6.QtGui import QFontDatabase, QFontMetricsF
        if not any(QFontDatabase.isFixedPitch(name) for name in QFontDatabase.families()):
            pytest.skip('This platform has no installed monospace fonts')
        metrics = QFontMetricsF(few.details.font())
        assert metrics.horizontalAdvance("W") == metrics.horizontalAdvance("i")
        assert few.details.font().pixelSize() == typography.ui_px(CODE_SIZE)
    finally:
        few.reject()
        many.reject()


def test_sidebar_reflows_without_replacing_conversations(window):
    from codepulse.conversation import Conversation
    from codepulse.sessions import save_session
    conversation = Conversation()
    conversation.add_user("测试侧栏会话")
    save_session(str(window.project), "font-test", conversation, title="测试侧栏会话")
    window._refresh_sessions()
    window._open_session_by_id('font-test')
    listing = window.recent_box
    assert listing.count() > 0
    item = listing.item(0)
    listing.setCurrentItem(item)
    change_size(window, 18)
    assert listing.item(0) is item
    assert listing.currentItem() is item
    option = QStyleOptionViewItem()
    option.widget = listing
    delegate = listing.itemDelegate()
    row_height = delegate.sizeHint(option, listing.model().index(0, 0)).height()
    assert row_height == typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT)
    assert row_height > listing.fontMetrics().height()
    assert listing.height() == row_height * listing.count() + 2


def test_existing_file_cards_scale_compactly_with_font_size(window, tmp_path):
    from codepulse.desktop.workspace.desktop_artifacts import ArtifactCard
    path = tmp_path / "report.txt"
    path.write_text("example", encoding="utf-8")
    card = ArtifactCard(path, window)
    card.ensurePolished()
    for size in (18, 16, 14):
        change_size(window, size)
        assert card.height() == typography.ui_px(ArtifactCard.COMPACT_HEIGHT)


def test_committed_size_restores_full_interface_on_reopen(window, qapp):
    from codepulse.desktop.desktop_glass import SilverDesktopApp
    assert window._apply_settings(replace(window.preferences, chat_font_size=18),
                                  changed_fields={"chat_font_size"})
    restored = SilverDesktopApp(window.project)
    try:
        restored.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        restored.show()
        qapp.processEvents()
        assert restored.preferences.chat_font_size == 18
        assert restored.findChild(QLabel, "brand").font().pixelSize() == typography.ui_px(15)
        assert restored.input.font().pixelSize() == 18
        assert restored._apply_settings(replace(restored.preferences, chat_font_size=16),
                                        changed_fields={"chat_font_size"})
        qapp.processEvents()
        assert window.input.font().pixelSize() == 16
        assert window.findChild(QLabel, "brand").font().pixelSize() == typography.ui_px(15)
    finally:
        restored.close()
        restored.deleteLater()


def test_font_size_setting_keeps_its_proportions_and_short_description(window, qapp):
    from codepulse.desktop.settings.desktop_settings_widgets import FONT_SIZE_CHOICES, FontSizeChoice, SettingRow
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1440, 1000)
    window.show()
    window._open_settings_now()
    qapp.processEvents()
    page = window._settings_dialog
    control = page.findChild(FontSizeChoice, "appearance_chat_font_size")
    row = next(row for row in page.findChildren(SettingRow) if row.control is control)
    description = row.findChild(QLabel, "settingDescription")
    assert description.text() == "统一调整界面字号"
    assert [control.itemData(index) for index in range(control.count())] == list(FONT_SIZE_CHOICES)
    for size in (*FONT_SIZE_CHOICES, 14):
        control.setValue(size)
        qapp.processEvents()
        assert window.preferences.chat_font_size == size
        assert window.input.font().pixelSize() == size
        assert window.findChild(QLabel, "brand").font().pixelSize() == typography.ui_px(15)
        assert control.width() == typography.ui_px(126)
        assert control.height() == typography.ui_px(36)
        assert description.fontMetrics().horizontalAdvance(description.text()) <= description.width()


def test_font_size_choice_clamps_out_of_range_legacy_values(window):
    from codepulse.desktop.settings.desktop_settings_widgets import FONT_SIZE_CHOICES, FontSizeChoice

    assert FONT_SIZE_CHOICES == (13, 14, 15, 16, 17, 18)
    choice = FontSizeChoice(22, window)
    try:
        assert choice.value() == 18
        choice.setValue(12)
        assert choice.value() == 13
        choice.setValue(24)
        assert choice.value() == 18
        choice.setValue(15)
        assert choice.value() == 15
    finally:
        choice.deleteLater()


def test_deferred_hidden_transcript_and_workspace_sync_typography(window, qapp, monkeypatch):
    from codepulse.desktop.chat import desktop_chat
    from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice
    from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT

    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1360, 860)
    window.show()
    qapp.processEvents()

    with window.transcript.restore_batch():
        for index in range(10):
            window._start_message("user" if index % 2 == 0 else "assistant", f"第 {index + 1} 条测试消息。")
    qapp.processEvents()

    window._open_settings_now()
    qapp.processEvents()
    assert not window.transcript.isVisible()
    assert not window.file_workspace.isVisible()

    sync_calls = []
    original_apply = desktop_chat.ChatMessage.apply_appearance

    def record(self, preferences, fields=None):
        if self in window.transcript.messages:
            sync_calls.append((self, preferences.chat_font_size))
        return original_apply(self, preferences, fields)

    monkeypatch.setattr(desktop_chat.ChatMessage, "apply_appearance", record)
    control = window._settings_dialog.findChild(FontSizeChoice, "appearance_chat_font_size")
    # Jump across intermediate sizes while both transcript and file_workspace are hidden.
    control.setValue(15)
    assert len(sync_calls) == 0, "隐藏长对话不应在切换字号那一帧同步全量重排"
    control.setValue(18)
    assert len(sync_calls) == 0, "二次切换仍应把隐藏对话留给切片队列"

    window._settings_dialog.reject()
    for _ in range(12):
        qapp.processEvents()
        if window.transcript._appearance_slice_queue is None:
            break

    assert window.transcript._appearance_slice_queue is None
    for message in window.transcript.messages:
        assert message.body.font().pixelSize() == 18
        assert message.time_label.font().pixelSize() == typography.ui_px(12)

    window.file_workspace.show()
    qapp.processEvents()
    assert window.file_workspace._typography_scale == typography.ui_scale()
    for button in window.file_workspace.findChildren(QLabel):
        if button.font().pixelSize() > 0 and not button.property(ABSOLUTE_TEXT):
            assert button.font().pixelSize() >= typography.ui_px(11)
