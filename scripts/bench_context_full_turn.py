"""近满窗会话的 GUI 线程成本：每一条都该是"常量"，不该跟上下文长度走。

自动压缩只在上下文逼近窗口上限时发生，而它之后紧接着的那一帧最容易被拖慢：
历史被整体替换 → 增量计数作废 → 谁先读用量谁就得重扫全历史。侧栏刷新同理，
它按「工作区数 × 会话数」调 `Path.resolve()`（Windows 上是一次系统调用）。

这个脚本在一份接近 200K 窗口的合成会话上把这几个点跑一遍，给出毫秒数并与预算
比较；超出预算就以非零码退出，方便挂在 CI 或改动前后对照。

    python scripts/bench_context_full_turn.py --output output/context-full.json
    python scripts/bench_context_full_turn.py --tokens 160000 --strict
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import statistics
import tempfile
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.config import Config, ProviderConfig
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.tool import Result

# 预算按"一次绘制不该被察觉"的 16 ms 帧预算给，再留 2~3 倍余量给慢机器。
BUDGETS = {
    'meter_after_compaction_ms': 40.0,
    'sidebar_refresh_ms': 30.0,
    'per_turn_bookkeeping_ms': 40.0,
    'stream_frame_max_ms': 16.0,
    'tool_receipt_avg_ms': 60.0,
    'tail_replay_ms': 600.0,
}


def synthetic_history(target_tokens: int) -> list[Message]:
    """一份结构真实的近满窗历史：用户提问 + 带工具调用的回复 + 大段工具结果。"""
    from codepulse.conversation import _message_units

    history: list[Message] = []
    units = 0
    turn = 0
    while units < target_tokens:
        turn += 1
        call = ToolUseBlock(f'call-{turn}', 'read', {'path': f'src/listing_{turn}.py'})
        history.append(Message(role='user', content=f'第 {turn} 轮：把列表页的卡片高度与图片比例改掉。' * 6))
        history.append(Message(role='assistant', content='先核对现有实现：卡片高度写死在样式表里。' * 10,
                               tool_uses=[call]))
        history.append(Message(role='user', content='', tool_results=[
            ToolResultBlock(call.tool_use_id,
                            ''.join(f'{line:05d} | def handler(request): return render(request)\n'
                                    for line in range(120)))]))
        history.append(Message(role='assistant', content='改完了，差异如下。' * 12))
        units = sum(_message_units(message) for message in history)
    return history


def desktop_host(root: Path):
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.theme.desktop_typography import load_bundled_fonts

    load_bundled_fonts()
    project = root / 'project'
    project.mkdir()
    config = Config(providers=[ProviderConfig('offline', 'openai-compat', 'offline-key', 'offline')])
    patches = (
        patch.dict(os.environ, CODEPULSE_HOME=str(root / 'home'),
                   CODEPULSE_CACHE_DIR=str(root / 'cache')),
        patch.object(desktop_glass, 'load', lambda *args, **kwargs: config),
        patch.object(desktop_glass.SilverDesktopApp, '_make_settings', staticmethod(
            lambda: QSettings(str(root / 'settings.ini'), QSettings.Format.IniFormat))),
        patch.object(desktop_glass.SilverDesktopApp, '_general_chat_project',
                     staticmethod(lambda: root / 'general')),
        patch.object(desktop_glass.SilverDesktopApp, '_background_storage_dir',
                     staticmethod(lambda: root / 'backgrounds')),
    )
    for item in patches:
        item.start()
    host = desktop_glass.SilverDesktopApp(project)
    host.user_config_path = root / 'absent.yaml'
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(1280, 820)
    host.show()
    host._set_chat_mode(True)
    return host, [item.stop for item in patches]


def timed(fn, *, process) -> float:
    started = time.perf_counter()
    fn()
    process()
    return (time.perf_counter() - started) * 1000


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=None)
    parser.add_argument('--tokens', type=int, default=165_000)
    parser.add_argument('--tools', type=int, default=8, help='30 KB tool receipts rendered per run')
    parser.add_argument('--frames', type=int, default=40)
    parser.add_argument('--strict', action='store_true', help='exit non-zero when a budget is exceeded')
    args = parser.parse_args()

    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    with tempfile.TemporaryDirectory(prefix='codepulse-context-bench-') as temporary:
        root = Path(temporary)
        host, stop_patches = desktop_host(root)
        try:
            process = app.processEvents
            history = synthetic_history(args.tokens)
            report: dict[str, object] = {'tokens': args.tokens, 'messages': len(history)}
            host.conversation = type(host.conversation)(history=history)
            conversation = host.conversation
            host.conversation_view._view_conversation = conversation
            report['meter_tokens'] = conversation.estimate_tokens()

            report['tail_replay_ms'] = round(timed(
                lambda: host.conversation_view.replay_tail_page(host.transcript, conversation),
                process=process), 1)

            # 压缩：历史整体替换（生产中跑在 worker 线程），随后那一帧读用量（GUI 线程）。
            # 两段分开计：真正会被用户看到的是"替换之后第一帧读用量还要不要重扫历史"。
            retention = conversation.history[-16:]
            started = time.perf_counter()
            conversation.replace_messages(retention)
            replaced = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            host.context_ring.refresh()
            host._refresh_usage()
            metered = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            process()
            painted = (time.perf_counter() - started) * 1000
            report['compaction_replace_ms'] = round(replaced, 1)
            report['meter_after_compaction_ms'] = round(metered, 1)
            report['compaction_paint_ms'] = round(painted, 1)

            refresh = [timed(host._refresh_sessions, process=process) for _ in range(5)]
            report['sidebar_refresh_ms'] = round(min(refresh), 1)

            bookkeeping = [timed(lambda: (host.conversation_view.remember_current_state(),
                                          host.conversation_view._sync_reply_timestamp()),
                                 process=process) for _ in range(5)]
            report['per_turn_bookkeeping_ms'] = round(min(bookkeeping), 1)

            # 工具结果落屏（近满窗的轮次通常工具很多），随后是正文流式帧。
            row = host.transcript.start_message('assistant')
            host._layout_stage()
            row.set_generating(True)
            host.busy = True
            payload = ''.join(f'{line:05d} | 读取到的行内容，用于核对样式与栅格。\n' for line in range(900))
            receipts = []
            for index in range(args.tools):
                receipts.append(timed(lambda index=index: (
                    row.stream.tool(ToolEvent(f't{index}', 'read', {'path': f'src/page{index}.py'},
                                              ToolPhase.END, Result(payload))),
                    row.stream.flush()), process=process))
            report['tool_receipt_avg_ms'] = round(statistics.mean(receipts), 1)
            report['tool_receipt_max_ms'] = round(max(receipts), 1)

            frames = []
            for _ in range(args.frames):
                frames.append(timed(lambda: row.append('接近满窗时的增量输出，混合中文与 `code`。'), process=process))
            report['stream_frame_median_ms'] = round(statistics.median(frames), 2)
            report['stream_frame_max_ms'] = round(max(frames), 2)

            failures = [f'{name}={report[name]:.1f} ms > {budget:.0f} ms'
                        for name, budget in BUDGETS.items()
                        if name in report and report[name] > budget]
            report['budget_failures'] = failures
            text = json.dumps(report, ensure_ascii=False, indent=2)
            print(text, flush=True)
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(text, encoding='utf-8')
            if failures and args.strict:
                return 1
        finally:
            host.close()
            for stop in stop_patches:
                stop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
