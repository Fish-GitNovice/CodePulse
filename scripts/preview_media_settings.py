"""Capture the multimodal (image + video) generation section of the models page.

Usage: python scripts/preview_media_settings.py [light|dark]
"""
from pathlib import Path
import os
import sys

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListWidget, QScrollArea

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'scripts'))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font

theme = sys.argv[1] if len(sys.argv) > 1 else 'light'
sandbox = isolate_desktop_settings(theme=theme, copy_current=False)
project = sandbox / 'media-preview'
project.mkdir()
desktop_glass.SilverDesktopApp._restore_project_view = lambda self: None
app = QApplication([])
app.setStyle('Fusion')
load_bundled_fonts()
app.setFont(text_font(14))
window = desktop_glass.SilverDesktopApp(project)
window.user_config_path = sandbox / 'unused-config.yaml'
window.resize(1280, 900)
window.show()
app.processEvents()
QTest.qWait(40)

window._open_settings_now()
assert window._settings_dialog is not None
from codepulse.desktop.settings.desktop_preferences_ui import category_row
window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('models'))
app.processEvents()
QTest.qWait(60)

output = root / '.codepulse/ui-preview/media-settings'
output.mkdir(parents=True, exist_ok=True)
page = window._settings_builder._models_page

card = page.comfyui_settings
card.set_configuration({"backend": "comfyui", "comfyui": {
    "base_url": "http://172.20.24.94:8188",
    "workflow": {"3": {"class_type": "KSampler", "inputs": {}}},
    "bindings": {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"},
    "output_node": "9", "timeout": 600,
}})
page.video_settings.set_configuration({"backend": "comfyui", "comfyui": {
    "base_url": "http://172.20.24.94:8188",
    "workflow": {"3": {"class_type": "KSampler", "inputs": {}}},
    "bindings": {"prompt": "6.text"}, "output_node": "9", "timeout": 3600,
}})
app.processEvents()
QTest.qWait(80)

scroll = None
widget = page._overview
while widget is not None and not isinstance(widget, QScrollArea):
    widget = widget.parentWidget()
scroll = widget
assert scroll is not None


def shot(name, target=None):
    app.processEvents()
    QTest.qWait(50)
    widget = target or window._settings_dialog
    widget.grab().save(str(output / f'{theme}-{name}.png'))
    print('saved', output / f'{theme}-{name}.png')


def scroll_to_section():
    scroll.ensureWidgetVisible(card, 0, 40)
    app.processEvents()
    QTest.qWait(60)


scroll_to_section()
shot('1-section')
shot('1-cards', card.parentWidget())

card.set_drawer_open(False)
page.video_settings.set_drawer_open(False)
app.processEvents()
QTest.qWait(200)
shot('2-collapsed')

# 视频抽屉展开（地址跟随图片节点，输入框锁住）
page.video_settings.set_drawer_open(True)
app.processEvents()
QTest.qWait(200)
scroll_to_section()
shot('3-video-open')

# 图片地址改了但还没保存：琥珀色「待保存」+ 输入组边框高亮
page.video_settings.set_drawer_open(False)
card.set_drawer_open(True)
card.server.setText('http://192.168.1.51:8188')
app.processEvents()
QTest.qWait(200)
scroll_to_section()
shot('4-dirty')

# 地址里连着账号密码一起粘进来：凭据搬进「访问认证」，地址框只留干净地址
card.server.setText('https://alice:s3cret@192.168.1.51:8188')
app.processEvents()
QTest.qWait(200)
scroll_to_section()
shot('4b-auth')

# 图片走「模型服务」：抽屉里换成模型选择 + 保存按钮
card.backend.setCurrentIndex(card.backend.findData('openai'))
app.processEvents()
QTest.qWait(200)
shot('5-model-service')

# 「测速」对不可达地址：红点 + 连接失败 + 反馈条
card.backend.setCurrentIndex(card.backend.findData('comfyui'))
card.server.setText('http://127.0.0.1:9')
card.check_connection()
for _ in range(800):
    app.processEvents()
    QTest.qWait(20)
    if card._probe is None:
        break
print('probe state:', card.state.text(), '|', card.status.text())
scroll_to_section()
shot('6-probe-failed')

# 窄窗：两列字段应该自动竖排
window._settings_dialog.resize(720, 760)
app.processEvents()
QTest.qWait(200)
scroll_to_section()
shot('7-narrow')

window._settings_dialog.done(0)
window.close()
print('done')
os._exit(0)
