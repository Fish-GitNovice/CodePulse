"""Capture the model settings page: cards, inline editor, provider popup, model picker."""
from pathlib import Path
import os
import sys

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'scripts'))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font

theme = sys.argv[1] if len(sys.argv) > 1 else 'dark'
sandbox = isolate_desktop_settings(theme=theme, copy_current=False)
project = sandbox / 'add-model-preview'
project.mkdir()
desktop_glass.SilverDesktopApp._restore_project_view = lambda self: None
app = QApplication([])
app.setStyle('Fusion')
load_bundled_fonts()
app.setFont(text_font(14))
window = desktop_glass.SilverDesktopApp(project)
window.user_config_path = sandbox / 'unused-config.yaml'
window.resize(1280, 860)
window.show()
app.processEvents()
QTest.qWait(40)

window._open_settings_now()
assert window._settings_dialog is not None
from PySide6.QtWidgets import QListWidget
window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(1)
app.processEvents()
QTest.qWait(40)

output = root / '.codepulse/ui-preview/add-model'
output.mkdir(parents=True, exist_ok=True)
page = window._settings_builder._models_page


def shot(widget, name):
    app.processEvents()
    QTest.qWait(30)
    widget.grab().save(str(output / f'{theme}-{name}.png'))
    print('saved', output / f'{theme}-{name}.png')


# 1) 设置页：提供商卡片 + 虚线添加槽
shot(window._settings_dialog, '1-page')

# 2) 「添加模型提供商」：页面内联展开的灰色面板
page._add()
app.processEvents()
QTest.qWait(80)
panel = page._editor_dialog
assert panel is not None, '内联面板应当展开'


def page_scroll(target=None):
    from PySide6.QtWidgets import QScrollArea
    widget = (target or page._editor_dialog).parentWidget()
    while widget is not None and not isinstance(widget, QScrollArea):
        widget = widget.parentWidget()
    return widget


page_scroll().verticalScrollBar().setValue(0)
app.processEvents()
QTest.qWait(60)
shot(window._settings_dialog, '2-inline')
shot(panel, '2-panel')

# 2b) 模型目录有多行时的样子（参考稿的「模型 ID + 显示名称 + › + 垃圾桶」）
editor = page._editor
editor._selected_models = ['qwen3.6-flash', 'qwen3.7-max', 'glm-5.2', 'deepseek-v4-pro-0813']
editor._render_models()
app.processEvents()
QTest.qWait(40)
page_scroll().verticalScrollBar().setValue(0)
app.processEvents()
QTest.qWait(30)
shot(panel, '2-panel-models')

# 2c) 展开其中一行的「更多设置」
more = editor._models.findChildren(QPushButton, 'providerModelMore')
if more:
    more[0].setChecked(True)
    app.processEvents()
    QTest.qWait(40)
    shot(panel, '2-panel-detail')

# 2d) 展开「自定义设置」
editor._custom_toggle.setChecked(True)
app.processEvents()
QTest.qWait(40)
shot(panel, '2-panel-custom-section')
editor._custom_toggle.setChecked(False)

# 3) 提供商下拉展开：搜索框 + 分组 + logo + 选中绿勾
combo = editor._preset
combo.showPopup()
app.processEvents()
QTest.qWait(60)
popup = combo._choice_popup
assert popup is not None, '提供商下拉弹层应当打开'
shot(popup, '3-popup')
popup._search.edit.setText('通义')
app.processEvents()
QTest.qWait(60)
shot(popup, '3-popup-search')
popup.close()
app.processEvents()

# 4) 切到「自定义模型 API」：Provider ID / 地址 / 协议 / 密钥 / 模型目录
panel.set_mode('custom')
editor._id.setText('my-gateway')
editor._base_url.setText('https://gateway.example/v1')
editor._api_key.setText('sk-offline-preview')
editor._model.setCurrentText('my-model')
editor._add_model()
# 窗口/上限在模型行的展开区里（每个模型各一份）。
editor._capacity_fields[('my-model', 'context_window')].setText('131072')
editor._capacity_fields[('my-model', 'max_output_tokens')].setText('16384')
editor._models.findChildren(QPushButton, 'providerModelMore')[-1].setChecked(True)
app.processEvents()
QTest.qWait(40)
shot(panel, '4-custom')

# 5) 「选择要添加的模型」多选弹窗
from codepulse.desktop.settings.desktop_model_catalog_picker import ModelPickerDialog
picker = ModelPickerDialog(
    window._settings_dialog,
    candidates=['deepseek.v3-v1:0', 'deepseek.v3.2', 'anthropic.claude-opus-4-5-v1:0',
                'amazon.nova-pro-v1:0', 'kimi-k2-0905-preview'],
    title='选择要添加的模型')
picker.show()
app.processEvents()
QTest.qWait(60)
shot(picker, '5-picker')
picker.reject()

page._close_editor()
app.processEvents()
QTest.qWait(40)

# 6) 编辑一条已存在的连接：面板带着已有模型展开
page._edit(0)
app.processEvents()
QTest.qWait(80)
edit_panel = page._editor_dialog
if edit_panel is not None:
    page_scroll(edit_panel).verticalScrollBar().setValue(0)
    app.processEvents()
    QTest.qWait(40)
    shot(edit_panel, '6-edit')
page._close_editor()

window._settings_dialog.done(0)
window.close()
print('done')
# 脚本局部变量还握着弹窗/表单的 Python 包装，解释器退出时 Qt 已拆掉对应的
# C++ 对象，收尾事件过滤器会踩空。产物已经落盘，这里直接结束进程。
os._exit(0)
