"""Three desktop permission modes: default, restrained acceptEdits, and full access."""
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QVBoxLayout

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.theme.desktop_typography import control_font, ui_px
from codepulse.glass.controls import GlassSelector
from codepulse.permission.settings import MODE_DESCRIPTIONS


PERMISSION_CHOICES = (
    ("默认", "default", MODE_DESCRIPTIONS['default'], "permission-default"),
    ("允许编辑", "acceptEdits", MODE_DESCRIPTIONS['acceptEdits'], "permission-approve"),
    ("完全访问", "bypassPermissions", MODE_DESCRIPTIONS['bypassPermissions'], "permission-full"),
)
PERMISSION_SHORT_TITLES = {
    "default": "默认权限",
    "acceptEdits": "允许编辑",
    "bypassPermissions": "完全访问",
}

# 桌面端已恢复克制的「允许编辑」档位（自动修改工作区源码并运行已信任项目测试，
# 敏感配置写入与其他命令仍先确认），消除默认到完全访问的陡峭悬崖。
LEGACY_PERMISSION_MODES: frozenset[str] = frozenset()

# 弹层文案区约 228px（每行约 17 字）：三档说明都收在三行内、末行接近写满。
# 折成五行带短尾的旧文案用户已经打回过一次；加字前先跑
# test_permission_hint_stays_three_lines_with_a_full_tail。
PERMISSION_HINTS = {
    "default": ("当前为默认权限。项目内读取和网页查询自动执行，其余先确认；"
                "命令以当前账号执行，不是系统级隔离。"),
    "acceptEdits": ("允许编辑：自动修改项目文件并运行受信任测试，敏感配置与其余命令"
                    "先确认；当前账号执行，非系统隔离。"),
    "bypassPermissions": ("完全访问：联网和操作电脑文件，拒绝规则与危险命令拦截仍有效；"
                          "命令以当前账号执行，不是系统级隔离。"),
}


def desktop_permission_mode(mode):
    return "default" if mode in LEGACY_PERMISSION_MODES else mode


def legacy_permission_notice(mode) -> str:
    """保留兼容入口；当前三个桌面档位均直接可用。"""
    if mode not in LEGACY_PERMISSION_MODES:
        return ""
    return ("桌面对话中该旧权限档位已不可用，当前按「默认」权限运行（改动仍会先确认）。")


class PermissionPopup(WhitePopup):
    corner_radius = 12

    def __init__(self, selector):
        super().__init__(selector)
        self.selector = selector
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+6,
                                  POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(6)
        self.description = QLabel()
        self.description.setTextFormat(Qt.TextFormat.PlainText)
        self.description.setWordWrap(True)
        self.description.setFont(control_font(12))
        self.description.setContentsMargins(6, 0, 6, 0)
        theme.style_widget(self.description, "color:@muted; font-size:12px; background:transparent; border:none;")
        layout.addWidget(self.description)
        divider = QFrame()
        divider.setFixedHeight(1)
        theme.style_widget(divider, "background:@border; border:none;")
        layout.addWidget(divider)
        edit_row = QHBoxLayout()
        edit_row.setContentsMargins(6, 0, 6, 0)
        edit_row.setSpacing(16)
        edit_title = QLabel("允许编辑")
        edit_title.setFont(control_font(13))
        theme.style_widget(edit_title, "color:@ink; font-size:13px; background:transparent; border:none;")
        edit_row.addWidget(edit_title)
        edit_row.addStretch()
        self.edit_switch = SettingsSwitch()
        self.edit_switch.setAccessibleName("允许编辑")
        self.edit_switch.setChecked(selector.currentData() == "acceptEdits")
        self.edit_switch.toggled.connect(self._request_edit_mode)
        edit_row.addWidget(self.edit_switch)
        layout.addLayout(edit_row)
        row = QHBoxLayout()
        row.setContentsMargins(6, 0, 6, 0)
        row.setSpacing(16)
        title = QLabel("完全访问")
        title.setFont(control_font(13))
        theme.style_widget(title, "color:@ink; font-size:13px; background:transparent; border:none;")
        row.addWidget(title)
        row.addStretch()
        self.switch = SettingsSwitch()
        self.switch.setAccessibleName("完全访问")
        self.switch.setChecked(selector.currentData() == "bypassPermissions")
        self.switch.toggled.connect(self._request_mode)
        row.addWidget(self.switch)
        layout.addLayout(row)
        self.setFixedWidth(ui_px(244))
        self.sync_mode()
        self._fit_height()

    def _fit_height(self):
        # word-wrap 的 QLabel 高度依赖宽度，`adjustSize()` 走的 sizeHint 通道
        # 拿到的是未换行的高度，描述最后一行会被硬裁掉；按固定宽度走
        # heightForWidth 才准（desktop_popup 的卡片同样绕开 adjustSize）。
        self.setFixedHeight(self.layout().totalHeightForWidth(self.minimumWidth()))

    def _request_edit_mode(self, enabled):
        if enabled:
            self.selector.select_mode("acceptEdits")
        elif self.selector.currentData() == "acceptEdits":
            self.selector.select_mode("default")
        self.sync_mode()

    def _request_mode(self, enabled):
        if enabled:
            self.sync_mode()
            self.selector.request_full_access()
        else:
            self.selector.select_mode("default")

    def sync_mode(self):
        mode = self.selector.currentData()
        edit_mode = mode == "acceptEdits"
        full_access = mode == "bypassPermissions"
        with QSignalBlocker(self.edit_switch):
            self.edit_switch.setChecked(edit_mode)
        with QSignalBlocker(self.switch):
            self.switch.setChecked(full_access)
        # 三档说明都是定稿的三行版（见 PERMISSION_HINTS），别在这里临时加字。
        self.description.setText(PERMISSION_HINTS.get(mode, PERMISSION_HINTS["default"]))
        # 模式文案长度不同，切换后要按新文案重新适配弹层高度。
        self._fit_height()

    def showEvent(self, event):
        super().showEvent(event)
        self.switch.setFocus(Qt.FocusReason.PopupFocusReason)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.switch.toggle()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


class PermissionSelector(GlassSelector):
    _composer_pill = True

    def __init__(self):
        super().__init__("工具权限")
        self.confirmation_dialog = None
        self.policy_dialog = None
        self._auto_reviewed: set = set()
        self.setProperty("mutedLabel", True)
        for title, mode, description, icon in PERMISSION_CHOICES:
            self.addItem(title, mode, description, icon, PERMISSION_SHORT_TITLES[mode])

    def select_mode(self, mode: str) -> bool:
        for index in range(self.count()):
            if self.itemData(index) == mode:
                self.setCurrentIndex(index)
                return True
        return False

    def _create_popup(self):
        return PermissionPopup(self)

    def review_pending(self, automatic=False):
        """打开待确认的项目权限配置。

        自动入口只在项目存在扩权配置时触发，且每个项目每次运行最多一次：
        用户取消后仍可用 `/permission policies` 或设置里的「查看配置」
        再次查看，不会反复弹窗。
        """
        if not self.isEnabled() or getattr(self.window(), "busy", False):
            return
        if automatic:
            try:
                project = self.window().project.resolve()
            except (OSError, RuntimeError):
                return
            if project in self._auto_reviewed:
                return
            from codepulse.permission.review import pending_scopes
            from codepulse.permission.rule import RuleSet
            if not pending_scopes(RuleSet(self.window().project)):
                return
            self._auto_reviewed.add(project)
        self.request_policy_review()

    def request_full_access(self):
        if not self.isEnabled() or self.currentData() == "bypassPermissions":
            return
        if not getattr(self.window(), "confirm_full_access", True):
            self._dismiss_popup()
            self.select_mode("bypassPermissions")
            return
        if self.confirmation_dialog is not None:
            self.confirmation_dialog.raise_()
            return
        self._dismiss_popup()
        from codepulse.desktop.chat.desktop_full_access import FullAccessDialog
        dialog = FullAccessDialog(self.window())
        self.confirmation_dialog = dialog
        dialog.finished.connect(self._full_access_finished)
        dialog.open()

    def _full_access_finished(self, result):
        self.confirmation_dialog = None
        if result == QDialog.DialogCode.Accepted and self.isEnabled():
            self.select_mode("bypassPermissions")
        self.setFocus()

    def request_policy_review(self, scope=None):
        if not self.isEnabled():
            return
        from codepulse.permission.rule import RuleSet
        rules = RuleSet(self.window().project)
        policies = rules.policies
        if isinstance(scope, str):
            policies = [item for item in policies if item.scope == scope]
        if not policies:
            self.window()._set_status("当前项目没有可查看的权限配置文件。", timeout_ms=3600)
            return
        if self.policy_dialog is not None:
            self.policy_dialog.raise_()
            return
        self._dismiss_popup()
        from codepulse.desktop.settings.desktop_permission_trust import PermissionConfigDialog
        policy = next((item for item in policies if item.pending), policies[0])
        self.policy_dialog = PermissionConfigDialog(self.window(), rules, policy)
        self.policy_dialog.finished.connect(self._policy_finished)
        self.policy_dialog.open()

    def _policy_finished(self, _result):
        self.policy_dialog = None
        self.setFocus()

    def changeEvent(self, event):
        super().changeEvent(event)
        if not self.isEnabled() and self.confirmation_dialog is not None:
            self.confirmation_dialog.reject()
        if not self.isEnabled() and self.policy_dialog is not None:
            self.policy_dialog.reject()

    def setCurrentIndex(self, index):
        super().setCurrentIndex(index)
        if self.popup is not None:
            self.popup.sync_mode()
