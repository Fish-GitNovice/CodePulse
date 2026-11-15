"""桌面端性能基准：把"慢不慢"变成可复现的数字。

用法::

    .venv/Scripts/python.exe scripts/bench_desktop.py            # 全部指标
    .venv/Scripts/python.exe scripts/bench_desktop.py --profile  # 顺带打热点

口径：

* 走 offscreen 平台，窗口不上屏，只量 GUI 线程的真实工作量；
* 用户目录指到临时目录，不读不写 ``~/.codepulse``；
* 模型清单用假 provider 覆盖，不联网。

输出是一行 JSON + 一张人读表，方便前后对比（改动前跑一次，改完再跑）。
"""

from __future__ import annotations

import argparse
import cProfile
import json
import os
import pstats
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-sandbox")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", action="store_true", help="用 cProfile 打窗口构造热点")
    parser.add_argument("--json", default="", help="把结果写到这个路径")
    parser.add_argument("--no-hold", action="store_true",
                        help="对照组：关掉批量恢复时挂起排版控制器（优化前的行为）")
    args = parser.parse_args()

    profiler = cProfile.Profile() if args.profile else None
    if profiler is not None:
        profiler.enable()

    result: dict[str, float] = {}
    home = Path(tempfile.mkdtemp(prefix="codepulse-bench-"))
    os.environ["CODEPULSE_HOME"] = str(home)

    if args.no_hold:
        from codepulse.desktop.theme import desktop_scaling

        desktop_scaling.controller = lambda app=None: None

    t = time.perf_counter()
    from PySide6.QtCore import QEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    result["import_pyside_ms"] = _ms(t)

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)

    t = time.perf_counter()
    from codepulse.desktop import desktop_glass

    result["import_ui_ms"] = _ms(t)

    project = Path(tempfile.mkdtemp(prefix="codepulse-proj-"))
    providers = [SimpleNamespace(name="local", model="bench-model")]
    desktop_glass.load = lambda _path: SimpleNamespace(providers=providers)

    t = time.perf_counter()
    window = desktop_glass.SilverDesktopApp(project)
    window.user_config_path = home / "config.yaml"
    result["window_build_ms"] = _ms(t)

    t = time.perf_counter()
    window.show()
    app.processEvents()
    QTest.qWait(60)
    app.processEvents()
    result["first_paint_ms"] = _ms(t)

    # ── 流式追加：2000 个 8 字符增量，走真实 append_text 路径 ──────────
    transcript = window.transcript  # type: ignore[attr-defined]
    chunk = "流式渲染的一个片段"[:8]
    rounds = 2000
    t = time.perf_counter()
    transcript.start_message("assistant", "")
    for _ in range(rounds):
        transcript.append_text(chunk)
    app.processEvents()
    stream_ms = _ms(t)
    result["stream_total_ms"] = stream_ms
    result["stream_per_chunk_us"] = round(stream_ms * 1000 / rounds, 2)

    # ── 实时流式（真实路径）：busy=True 时由定时器合并刷新 ────────────
    transcript.set_busy(True)
    message = transcript.start_message("assistant", "")
    t = time.perf_counter()
    for i in range(rounds):
        transcript.append_text(chunk)
        if i % 50 == 49:
            app.processEvents()  # 模拟事件循环每帧回来一次
    app.processEvents()
    result["stream_live_total_ms"] = _ms(t)
    result["stream_live_per_chunk_us"] = round(result["stream_live_total_ms"] * 1000 / rounds, 2)
    message.set_generating(False)
    transcript.set_busy(False)

    # ── 长会话恢复：走真实的 restore_batch（历史装载路径） ────────────
    t = time.perf_counter()
    with transcript.restore_batch():
        for i in range(300):
            transcript.start_message("user", f"第 {i} 条消息，用来压滚动区的行距与高度缓存。")
    app.processEvents()
    result["restore_300_ms"] = _ms(t)

    # ── 离屏页（编辑重试 fork）：只建尾部窗口，不整档重放 ────────────
    from codepulse.agent import Message
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_conversations import INITIAL_VIEWPORT_RECORDS

    fork_conversation = Conversation.from_messages([
        Message(role="user" if index % 2 == 0 else "assistant",
                content=f"第 {index} 条，用来压离屏页的整档回放。\n\n" + "正文。" * 30)
        for index in range(300)])
    fork_page = type(transcript)(window.stage)
    fork_page.hide()
    fork_page.setGeometry(transcript.geometry())
    fork_page.apply_appearance(window._appearance_preferences)
    t = time.perf_counter()
    tail_start = window.conversation_view.replay_tail_page(
        fork_page, fork_conversation, record_limit=INITIAL_VIEWPORT_RECORDS)
    result["fork_replay_300_ms"] = _ms(t)
    result["fork_replay_rows"] = len(fork_page.messages)
    result["fork_replay_start"] = tail_start
    fork_page.deleteLater()

    # 点击「编辑并重试」那一帧的阻塞：构建是 6 ms 分片的，调用必须立刻返回，
    # 剩下的行由 `_tail_timer` 推进（实测 265 → 0.1 ms）。
    click_page = type(transcript)(window.stage)
    click_page.hide()
    click_page.setGeometry(transcript.geometry())
    click_page.apply_appearance(window._appearance_preferences)
    t = time.perf_counter()
    window.conversation_view.begin_tail_page(
        click_page, fork_conversation, record_limit=INITIAL_VIEWPORT_RECORDS)
    result["fork_click_ms"] = _ms(t)
    window.conversation_view._settle_tail_restore(page=click_page)
    click_page.deleteLater()

    # ── 重排：改窗口高度会触发全体行重算 ─────────────────────────────
    sizes = []
    for h in (900, 700, 820):
        t = time.perf_counter()
        window.resize(1200, h)
        app.processEvents()
        sizes.append(_ms(t))
    result["resize_ms_median"] = round(statistics.median(sizes), 1)

    # ── 首屏之外：一次完整抓帧（含所有自绘控件） ─────────────────────
    t = time.perf_counter()
    window.grab()
    result["grab_ms"] = _ms(t)

    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()

    if profiler is not None:
        profiler.disable()
        pstats.Stats(profiler).sort_stats("tottime").print_stats(15)

    width = max(len(k) for k in result)
    for k, v in result.items():
        print(f"{k:<{width}}  {v}")
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
