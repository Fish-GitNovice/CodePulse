"""Offline visual check of native plan and approval widgets with silent usage metadata."""
from pathlib import Path
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.agent import ToolEvent, ToolPhase
from codepulse.agent.plan import PlanDoc
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences


def main():
    app = QApplication([])
    app.setStyle('Fusion')
    output = Path('.codepulse/ui-preview/agent-improvements').resolve()
    output.mkdir(parents=True, exist_ok=True)
    for mode in ('light', 'dark'):
        theme.set_theme(mode)
        host = QWidget()
        host.setObjectName('improvements')
        host.setStyleSheet(f'QWidget#improvements {{ background:{theme.token("canvas")}; }}')
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        layout = QVBoxLayout(host)
        layout.setContentsMargins(28, 20, 28, 20)
        row = ChatMessage('assistant', '')
        row.apply_appearance(Preferences(theme=mode))
        layout.addWidget(row)
        layout.addStretch()
        row.set_generating(True)
        activity = row.add_activity(time.monotonic() - 15)
        row.stream.feed([PlanDoc.parse({'steps': [
            {'title': '核对当前项目的执行边界', 'status': 'completed'},
            {'title': '补齐计划、诊断和授权状态', 'status': 'in_progress'},
            {'title': '运行回归并核对界面效果', 'status': 'pending'},
        ]}).to_event(), {'t': 'usage', 'used': 18200, 'size': 128000, 'byCat': {
            'system': 3600, 'environment': 1500, 'tools': 4300, 'reminder': 800,
            'history': 6500, 'skill_block': 1500}}], immediate=True)
        row.stream.tool(ToolEvent('write', 'write', {'path': 'src/codepulse/agent/plan.py'},
                                  ToolPhase.REQUESTED, approval_status='awaiting_approval'), immediate=True)
        activity.set_activities_expanded(True)
        host.resize(880, 450)
        host.show()
        row.set_width(824)
        for _ in range(8):
            app.processEvents()
        host.grab().save(str(output / f'{mode}.png'))
        host.close()
    print(output)


if __name__ == '__main__':
    main()
