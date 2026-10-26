"""A reviewable, revision-bound approval for repository permission files."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout

from . import desktop_theme as theme
from .desktop_typography import ui_px
from .glass.dialog import GlassDialog


class PermissionConfigDialog(GlassDialog):
    def __init__(self, parent, rules, policy):
        super().__init__(parent)
        self.setWindowTitle("项目权限配置")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.rules, self.policy = rules, policy
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(14)
        title = QLabel("确认项目权限配置")
        theme.style_widget(title, "color:@ink; font-size:17px; font-weight:700; background:transparent;")
        layout.addWidget(title)
        description = QLabel("未信任时只有拒绝规则生效。信任后，下列允许规则和额外目录才会生效；规则允许的命令使用当前系统账号执行，不是系统级隔离。配置改动后需重新确认。")
        description.setWordWrap(True)
        layout.addWidget(description)
        source = QLabel(str(policy.path))
        source.setTextFormat(Qt.TextFormat.PlainText)
        source.setWordWrap(True)
        layout.addWidget(source)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlainText(policy.summary or "当前配置没有扩权规则。")
        self.details.setMinimumHeight(180)
        theme.style_widget(self.details,
            "QPlainTextEdit { background:@field; color:@ink; border:1px solid @border; border-radius:8px; padding:10px; }")
        layout.addWidget(self.details, 1)
        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        theme.style_widget(self.error, "color:@danger; background:transparent;")
        self.error.hide()
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        self.revoke_button = QPushButton("撤销此配置授权")
        self.revoke_button.setEnabled(policy.scope in rules.trust.approvals())
        self.revoke_button.clicked.connect(self._revoke)
        actions.addWidget(self.revoke_button)
        actions.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.trust_button = QPushButton("信任上述配置")
        self.trust_button.setEnabled(policy.pending)
        self.trust_button.clicked.connect(self._trust)
        actions.addWidget(self.trust_button)
        layout.addLayout(actions)
        self.refresh_typography()

    def refresh_typography(self):
        self.layout().invalidate()
        self.resize(min(ui_px(620), max(360, self.parentWidget().width()-48)), ui_px(430))

    def _trust(self):
        try:
            self.rules.trust_config(self.policy.scope, self.policy.fingerprint)
        except (OSError, ValueError) as exc:
            self.error.setText(str(exc))
            self.error.show()
            self.trust_button.setEnabled(False)
            return
        self._refresh_runtime()
        self.accept()

    def _revoke(self):
        try:
            self.rules.revoke_config(self.policy.scope)
        except (OSError, ValueError) as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self._refresh_runtime()
        self.accept()

    def _refresh_runtime(self):
        live = getattr(self.parentWidget(), "live_permission", None)
        if live is not None and live.cwd == self.rules.cwd:
            live.reload_rules()
