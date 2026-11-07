"""Offline captures of content-aware response layouts; no model requests."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.preferences import Preferences


SOURCE = '''## 调整回复排版

解释用自然段，需要执行的步骤用列表，只有需要逐项核对的内容才使用表格。

1. 先说明结论和依据。
2. 再根据内容选择清楚、易读的展示方式。

### 参数说明

| 参数 | 说明 |
| --- | --- |
| 字号 | 只调整会话内容，表格会跟随字号重新排版。 |
| 工作区 | 为当前项目提供文件和会话上下文。 |
| 权限 | 控制工具执行时的授权方式。 |

### 方案对比

| 维度 | 本地运行 | 托管服务 |
| --- | --- | --- |
| 适用场景 | 本地调试与个人开发 | 远程访问与多人协作 |
| 维护方式 | 自行管理运行环境 | 统一部署并管理服务 |
| 主要取舍 | 环境灵活，需要自行维护 | 使用方便，需要维护服务配置 |

### 数据展示

以下数值仅用于排版演示。

| 阶段 | 请求数 | 平均耗时 | 成功率 |
| --- | --- | --- | --- |
| 准备 | 12 | 45 ms | 100% |
| 执行 | 128 | 860 ms | 98% |
| 验证 | 36 | 240 ms | 100% |
| 汇总 | 176 | 625 ms | 99% |
'''


def main():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    output = Path('.codepulse/ui-preview/response-layouts').resolve()
    output.mkdir(parents=True, exist_ok=True)
    for mode, width, size in [('light', 1120, 16), ('dark', 1120, 16), ('light', 640, 24)]:
        theme.set_theme(mode)
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        host.setObjectName('layoutPreview')
        host.setStyleSheet(f'QWidget#layoutPreview {{background:{theme.token("canvas")};}}')
        layout = QVBoxLayout(host)
        layout.setContentsMargins(24, 24, 24, 24)
        row = ChatMessage('assistant', '')
        layout.addWidget(row)
        layout.addStretch()
        host.resize(width, 900)
        host.show()
        row.set_width(width - 48)
        row.apply_appearance(Preferences(theme=mode, chat_font_size=size))
        row.append(SOURCE)
        row.stream.finish()
        for _ in range(8):
            app.processEvents()
        host.resize(width, row.height() + 48)
        for _ in range(4):
            app.processEvents()
        path = output / f'{mode}-{width}-{size}.png'
        host.grab().save(str(path))
        print(path)
        host.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
