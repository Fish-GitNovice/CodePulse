"""诊断「多模态生成引擎」卡片收起时"跳一下"。

现象：点「收起」后，卡片先按**旧（展开时）高度**重画一两帧，
表头被撑满整张卡 —— 徽标变成竖长灰块、图标掉到第二行、
「已配置 · 地址」被顶到底部；过一两帧才"啪"地缩回正常高度。

脚本逐帧打印卡片 / 表头 / 徽标的实际高度，并把每帧渲染结果存到
.codepulse/ui-preview/drawer-jump/，用来确认中间态是否还在。

用法：python scripts/diagnose_drawer_jump.py [image|video]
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

media = sys.argv[1] if len(sys.argv) > 1 else 'video'
out = root / '.codepulse/ui-preview/drawer-jump'
out.mkdir(parents=True, exist_ok=True)

sandbox = isolate_desktop_settings(theme='dark', copy_current=False)
project = sandbox / 'drawer-jump'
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
window._settings_dialog.findChild(QListWidget, 'settingsCategories').setCurrentRow(1)
app.processEvents()
QTest.qWait(60)

page = window._settings_builder._models_page
card = page.comfyui_settings if media == 'image' else page.video_settings
card.set_configuration({"backend": "comfyui", "comfyui": {
    "base_url": "http://172.20.24.94:8188",
    "workflow": {"3": {"class_type": "KSampler", "inputs": {}}},
    "bindings": {"prompt": "6.text"}, "output_node": "9", "timeout": 600,
}})
app.processEvents()
QTest.qWait(80)

scroll = page._overview
while scroll is not None and not isinstance(scroll, QScrollArea):
    scroll = scroll.parentWidget()
assert scroll is not None

head = card.findChild(object, 'mediaEngineHead')


def report(tag, shot=None):
    line = (f'{tag:<24} card={card.height():>4} hint={card.sizeHint().height():>4} '
            f'head={head.height():>4} badge={card.badge.height():>4}')
    print(line, flush=True)
    if shot is not None:
        card.parentWidget().grab().save(str(out / f'{media}-{shot}.png'))


def settle():
    for _ in range(6):
        app.processEvents()
        QTest.qWait(30)


# 展开 → 稳定
card.set_drawer_open(True)
settle()
scroll.ensureWidgetVisible(card, 0, 40)
settle()
report('expanded', '1-expanded')

# 收起 → 逐帧观察
card.set_drawer_open(False)
report('collapse t0', '2-collapse-t0')
for i in range(1, 5):
    app.processEvents()
    report(f'collapse t{i}', f'2-collapse-t{i}')
settle()
report('collapse settled', '3-collapsed')

# 再展开 → 逐帧观察（反方向也不能有"矮一帧再撑开"）
card.set_drawer_open(True)
report('expand t0', '4-expand-t0')
for i in range(1, 3):
    app.processEvents()
    report(f'expand t{i}', f'4-expand-t{i}')
settle()
report('expand settled', '5-expanded')

window._settings_dialog.done(0)
window.close()
print('\nsaved ->', out, flush=True)
os._exit(0)
