"""模型/推理等级弹层验收截图：推理等级页不该带品牌图案。

Usage: PREVIEW_THEME=dark|light python scripts/preview_reasoning_levels.py
产物落 `.codepulse/ui-preview/reasoning-levels/<theme>.png`。
"""
import os
import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector, ModelSettingsPopup
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.glass.controls import GlassSelector

MODE = os.environ.get("PREVIEW_THEME", "dark")

app = QApplication(sys.argv)
app.setStyle("Fusion")
app.setFont(text_font(14))
theme.set_theme(MODE, app=app)

selector = ModelReasoningSelector()
for index, name in enumerate(("deepseek-chat", "claude-sonnet-4-5", "gpt-5.1", "qwen3.8-max")):
    selector.addItem(name, index)
selector.setCurrentIndex(0)

effort = GlassSelector("推理等级")
for level in ("low", "high", "max"):
    effort.addItem(level.capitalize(), level)
effort.setCurrentIndex(2)
selector.bind_reasoning(effort)

popup = ModelSettingsPopup(selector)
selector.popup = popup
popup.show()
app.processEvents()
popup.open_choices(popup.rows[1])
app.processEvents()

out = Path(".codepulse/ui-preview/reasoning-levels")
out.mkdir(parents=True, exist_ok=True)
target = out / f"{MODE}.png"
popup.grab().save(str(target))

page = popup.choice_page
icons = [row.icon_name for row in getattr(page, "rows", []) if getattr(row, "show_logo", True)]
print(f"{target}  show_logo={page.show_logo} 带图案的行={icons}", flush=True)

# 对照组：模型清单仍要保留品牌标识。
popup.show_main_page()
popup.open_choices(popup.rows[0])
app.processEvents()
popup.grab().save(str(out / f"{MODE}-models.png"))
print(f"模型页 show_logo={popup.choice_page.show_logo}", flush=True)

popup.close()
os._exit(0 if not icons and popup.choice_page.show_logo else 1)
