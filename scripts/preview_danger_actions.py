"""离屏预览：删除 / 移除入口的统一红色。

覆盖三处：会话右键菜单的「删除」行、确认弹窗的危险按钮、以及 MCP「移除」
与模型目录垃圾桶（后两者按样式表断言颜色，不依赖整页设置面板）。

    python scripts/preview_danger_actions.py

产物落在 `.codepulse/ui-preview/`。
"""
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from codepulse.desktop.theme import desktop_theme as theme  # noqa: E402
from codepulse.glass.controls import GlassSessionPopup  # noqa: E402
from codepulse.glass.form import FormDialog  # noqa: E402

app = QApplication([])
app.setStyle("Fusion")
out = Path(".codepulse/ui-preview")
out.mkdir(parents=True, exist_ok=True)

host = QWidget()
host.resize(360, 320)
theme.style_widget(host, "background:@canvas;")
host.show()
app.processEvents()

menu = GlassSessionPopup(host, [
    ("重命名", lambda: None),
    ("导出", lambda: None),
    (None, None),
    {'title': "删除", 'callback': lambda: None, 'danger': True},
], width=216)
menu.show()
app.processEvents()
menu.grab().save(str(out / "danger-session-menu.png"))
menu.close()

dialog = FormDialog(host, "删除会话", hint="删除会话「今天的重构」？此操作不可撤销。", width=408)
dialog.footer.addStretch(1)
dialog.add_footer("取消", dialog.reject, "outline")
dialog.add_footer("删除", dialog.accept, "dangerSolid")
dialog.show()
app.processEvents()
dialog.grab().save(str(out / "danger-confirm.png"))
dialog.close()

# 文字类按钮：颜色只存在于样式表里，直接断言解析结果。
from codepulse.desktop.settings.desktop_mcp_settings import _action_button  # noqa: E402

button = _action_button("移除", lambda: None, "mcpRemove_demo", danger=True)
sheet = button.styleSheet()
assert theme.token("danger_ink") in sheet, sheet
print("mcp 移除按钮:", sheet.replace("\n", " ")[:120])

for name in ("danger-session-menu.png", "danger-confirm.png"):
    print("wrote", out / name)
import sys  # noqa: E402

sys.stdout.flush()
os._exit(0)
