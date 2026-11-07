"""流式渲染逐帧成本基准：确认 flush 时间是否随正文增长（O(n²) 探针）。

用法（离屏，不弹窗）:
    .venv/Scripts/python.exe scripts/bench_stream_frames.py

构造一条带 6 个代码块的长 Markdown 回答，按 ~20 字符/帧流式喂入，
每隔一段记录该窗口内每帧 flush 的平均耗时。
"""
from __future__ import annotations

import statistics
import sys
import time

from PySide6.QtCore import Qt, QEvent
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_chat import ChatMessage


def sample_answer(target_chars: int, blocks: int = 6) -> str:
    """一段真实的混合 Markdown：段落 + 列表 + 围栏代码。"""
    parts = []
    per_section = target_chars // (blocks + 1)
    words = "这是一段用于压测的说明文字，讨论流式渲染在长回答下的逐帧成本表现。"
    for index in range(blocks):
        paragraph = (f"## 小节 {index}\n\n" + words * max(1, per_section // len(words)) + "\n\n")
        parts.append(paragraph)
        lines = [f"def helper_{index}_{line}(value):" for line in range(30)]
        body = "\n".join(lines + ["    return value", "", "result = helper(value=1)"])
        parts.append(f"```python\n{body}\n```\n\n")
    return "".join(parts)


def main() -> None:
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    message = ChatMessage("assistant", "", created_at=1)
    layout.addWidget(message)
    layout.addStretch()
    host.resize(700, 900)
    host.show()
    message.set_width(640)
    message.set_generating(True)
    app.processEvents()

    answer = sample_answer(48_000)
    chunk = 20
    total = len(answer)
    frames = 0
    window: list[float] = []
    report: list[tuple[int, float]] = []
    started = time.perf_counter()

    position = 0
    while position < total:
        message.append(answer[position:position + chunk])
        position += chunk
        tick = time.perf_counter()
        message.stream.flush()
        window.append(time.perf_counter() - tick)
        frames += 1
        if frames % 250 == 0:
            report.append((frames, statistics.mean(window) * 1000))
            window.clear()

    app.processEvents()
    elapsed = time.perf_counter() - started
    print(f"总字符 {total}  帧数 {frames}  总耗时 {elapsed:.2f}s  "
          f"平均帧 {elapsed / frames * 1000:.2f}ms")
    print("帧序号 -> 该 250 帧窗口平均单帧耗时 (ms)")
    for count, mean in report:
        print(f"  {count:>5}  {mean:7.2f}")
    if len(report) >= 2:
        head, tail = report[0][1], report[-1][1]
        print(f"首窗口 {head:.2f}ms -> 尾窗口 {tail:.2f}ms  增长 {tail / max(head, 1e-9):.1f}x")

    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


if __name__ == "__main__":
    sys.exit(main())
