"""Capture the actual conversation widgets, without a network or live profile writes."""
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile

from PySide6.QtCore import QTimer, QPoint, QRect
from PySide6.QtGui import QFontInfo
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).parent))
from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.tool import Result


mode = 'dark' if 'dark' in sys.argv else 'light'
narrow = 'narrow' in sys.argv
greeting = 'greeting' in sys.argv
sandbox = tempfile.TemporaryDirectory(prefix='codepulse-conversation-')
root = Path(sandbox.name)
project = root / 'CodePulse'
project.mkdir()
isolate_desktop_settings(theme=mode, copy_current=False, directory=root / 'profile')
app = QApplication([])
app.setStyle('Fusion')
desktop_glass.load = lambda _: SimpleNamespace(providers=[SimpleNamespace(name='本地模型', model='test-model')])
window = desktop_glass.SilverDesktopApp(project)
window.resize(940, 740) if narrow else window.resize(1370, 930)
window.navigation_sidebar.hide()
window.show()
window._set_chat_mode(True)
window._set_chat_title('对话排版预览')

window._start_message('user', '你好' if greeting else '你能不能参考一下成熟的 agent 工具', '你 · 10:24')
reply = window._start_message('assistant')
if greeting:
    reply.append('你好！很高兴见到你。\n\n趁着你招呼的空档，我想先跟你混个脸熟——毕竟以后要长期搭档，总得有个称呼。你想怎么叫我？还有，我该怎么称呼你？\n\n当然，如果你手头已经有活儿要干，直接说事也行。今天有什么我可以帮你的？')
    reply.add_activity().finish(elapsed_seconds=8)
else:
    reply.append('可以。我会先看成熟 Agent 工具如何组织会话、项目上下文、执行过程和变更检查，再把适合 CodePulse 的部分落实到界面。')
    reply.stream.tool(ToolEvent('read', 'read_image', {'path': 'reference.png'}, ToolPhase.END, Result('图像已读取', False)), immediate=True)
    reply.append('会话负责推进任务，执行记录可以展开检查；文件与差异在旁侧核对，模型和权限靠近输入区。设置保持紧凑，让当前值和生效方式一眼可见。')
    reply.stream.tool(ToolEvent('edit', 'edit', {'path': 'desktop/chat/desktop_chat.py'}, ToolPhase.END, Result('已完成编辑', False)), immediate=True)
    reply.stream.tool(ToolEvent('run', 'run', {'command': 'python -m pytest'}, ToolPhase.END, Result('检查通过', False)), immediate=True)
    reply.append('现在继续校正黑白模式和窄窗口下的排版，检查文字大小、气泡高度和消息间距。')
    reply.activity.finish(elapsed_seconds=15)
    window._start_message('user', '这下看出大小区别了吗', '你 · 10:25')
    reply2 = window._start_message('assistant', '看出来了。正文统一采用常规字重，缩小字号与气泡内边距，保留居中的阅读栏。**加粗只用于需要强调的内容。**')
    reply2.add_activity().finish(elapsed_seconds=8)


def capture():
    window._layout_stage()
    window.transcript.verticalScrollBar().setValue(0)
    app.processEvents()
    out = Path('.codepulse/ui-preview/conversation').resolve()
    out.mkdir(parents=True, exist_ok=True)
    scale = window.devicePixelRatioF()
    name = f'{mode}-' + ('narrow' if narrow else 'desktop') + ('-greeting' if greeting else '') + f'-{scale:g}x'
    frame = window.grab()
    frame.save(str(out / f'{name}.png'))
    origin = window.transcript.mapTo(window, QPoint())
    scale = frame.devicePixelRatio()
    frame.copy(QRect(round(origin.x()*scale), round(origin.y()*scale),
                     round(window.transcript.width()*scale), round(window.transcript.height()*scale))).save(str(out / f'{name}-chat.png'))
    font = QFontInfo(reply.body.font())
    print(f'{out / name}: font={font.family()}, px={reply.body.font().pixelSize()}, weight={font.weight()}, dpr={scale}', flush=True)
    print(f'column={window.transcript.viewport().width()}, composer={window.composer.width()}, bubble={window.transcript.messages[0].user_bubble.size()}', flush=True)
    window.close()
    app.quit()


QTimer.singleShot(800, capture)
app.exec()
