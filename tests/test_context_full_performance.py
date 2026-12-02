"""上下文快满时的两条 GUI 线程成本：用量读数与项目路径解析。

自动压缩只在上下文逼近窗口上限时发生，而它换来的第一件事是"历史被整体替换"。
替换会把增量计数作废，于是**下一次**读用量（上下文环刷新、状态栏、气泡）要重扫
一遍全历史——那一次正好落在压缩刚结束的时刻，是整轮里最不该再卡一下的位置。

侧栏刷新是另一条：每刷一次会为每一行问一次项目名与置顶键，而每次都走
``Path.resolve()``（Windows 上是一次 ``GetFinalPathNameByHandle`` 系统调用）。
它按「工作区数 × 会话数」增长，实测一份 150 个工作区的档案单次刷新 52 ms。

两条都在这里钉住：不靠"跑得快"，靠"不再重复做同一件事"。
"""
from pathlib import Path
import time

import pytest
from PySide6.QtWidgets import QApplication, QWidget

import codepulse.conversation as conversation_module
from codepulse.conversation import Conversation, _message_units
from codepulse.desktop.shell.desktop_panels import ContextRing
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.session import projects as project_module
from codepulse.session.projects import ProjectRegistry, resolved_path


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def _turn(index: int) -> list[Message]:
    call = ToolUseBlock(f"call-{index}", "read", {"path": f"src/page_{index}.py"})
    return [
        Message(role="user", content=f"第 {index} 轮：把列表页的卡片高度改掉。" * 6),
        Message(role="assistant", content="先核对样式表与栅格。" * 40, tool_uses=[call]),
        Message(role="user", content="",
                tool_results=[ToolResultBlock(call.tool_use_id, "行内容：卡片高度写死在样式表里。" * 400)]),
        Message(role="assistant", content="改完了，差异如下。" * 40),
    ]


def near_full_conversation(turns: int = 28) -> Conversation:
    messages = [message for index in range(turns) for message in _turn(index)]
    conversation = Conversation(history=messages)
    # 打开会话时 loader 线程会称一次；这里照着做，进入用例时缓存是热的。
    conversation.estimate_tokens()
    return conversation


class _Host(QWidget):
    """ContextRing 只要求宿主是 QWidget 且带那几个用量字段。"""

    def __init__(self, conversation):
        super().__init__()
        self.conversation = conversation
        self.context_window = 200_000
        self.cache_read_tokens = 0
        self.total_input_tokens = 0
        self.show_usage = True


def _count_units(monkeypatch):
    calls = []
    original = conversation_module._message_units

    def counted(message):
        calls.append(message)
        return original(message)

    monkeypatch.setattr(conversation_module, "_message_units", counted)
    return calls, original


def test_replacing_history_leaves_the_token_total_warm(monkeypatch):
    conversation = near_full_conversation()
    assert conversation.estimate_tokens() > 100_000
    conversation.replace_messages(conversation.history[-8:])

    calls, original = _count_units(monkeypatch)
    started = time.perf_counter()
    used = conversation.estimate_tokens()
    elapsed = (time.perf_counter() - started) * 1000

    assert calls == [], "历史刚替换完，读用量不该再扫一遍全历史"
    assert used == sum(original(message) for message in conversation.history)
    # 宽松上限：只用来抓"又变成全量扫描"这种回归，不是跑分。
    assert elapsed < 5, f"替换后的用量读数花了 {elapsed:.1f} ms"


def test_append_after_replacement_stays_incremental(monkeypatch):
    """就地称过之后，追加仍要走在原处累加，而不是整份重算。"""
    conversation = near_full_conversation(turns=6)
    conversation.replace_messages(conversation.history[-4:])
    conversation.add_user("再补一句需求。" * 50)

    calls, original = _count_units(monkeypatch)
    used = conversation.units()
    assert calls == []
    assert used == sum(original(message) for message in conversation.history)


def test_context_ring_reads_the_meter_without_walking_history(qapp, monkeypatch):
    conversation = near_full_conversation()
    host = _Host(conversation)
    ring = ContextRing(host)
    try:
        conversation.replace_messages(conversation.history[-12:])
        calls, _ = _count_units(monkeypatch)
        ring.refresh()
        assert calls == []
        assert 0 < ring.used < ring.window_tokens
        assert ring.ratio() <= 1.0
    finally:
        ring.deleteLater()
        host.deleteLater()


def test_context_ring_tints_ring_and_percentage_by_usage_tier(qapp):
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.theme import desktop_theme as theme

    host = _Host(near_full_conversation())
    host.context_window = 100_000
    ring = ContextRing(host)
    ring.setProperty("composerCompact", True)
    before = theme.current()
    theme.set_theme("light")
    try:
        colors = {}
        for pct in (18.8, 51.1, 90.1, 96.5):
            ring.refresh(used=int(pct * 1000))
            colors[pct] = ring._colour().name()
            img = QImage(ring.width() * 2, ring.height() * 2, QImage.Format.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(2.0)
            img.fill(QColor("#ffffff"))
            ring.render(img)
            # 右侧百分比文字区域必须带对应语义色（不再全灰）
            text_pixels = [
                img.pixelColor(x, y)
                for y in range(img.height())
                for x in range(int(img.width() * 0.45), img.width())
                if img.pixelColor(x, y).red() < 240 or img.pixelColor(x, y).blue() < 240
            ]
            assert text_pixels
            if pct >= 50:
                assert any(abs(c.red() - c.blue()) > 30 for c in text_pixels), (pct, colors[pct])
        assert len(set(colors.values())) == 4
        assert colors[90.1] == "#ac830b"
    finally:
        theme.set_theme(before)
        ring.deleteLater()
        host.deleteLater()


class _Settings:
    """ProjectRegistry 只需要 QSettings 那四个方法。"""

    def __init__(self):
        self.values: dict[str, object] = {}

    def value(self, key, default=None, **_kwargs):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def remove(self, key):
        self.values.pop(key, None)

    def sync(self):
        pass


def test_project_lookups_resolve_each_path_once(monkeypatch, tmp_path):
    project = tmp_path / "shop"
    project.mkdir()
    project_module._resolved_cache.clear()
    registry = ProjectRegistry(_Settings(), project)

    calls = []
    original = Path.resolve

    def counted(self, *args, **kwargs):
        calls.append(str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    for _ in range(5):
        registry.display_name(project)
        registry.metadata_key(project)
        registry.is_removed(project)

    assert len(calls) <= 1, f"15 次查项目名走了 {len(calls)} 次 resolve"
    assert resolved_path(project) is resolved_path(project)


def test_different_projects_keep_separate_identities():
    project_module._resolved_cache.clear()
    first = Path("C:/work/a")
    second = Path("C:/work/b")
    assert resolved_path(first) != resolved_path(second)
    assert ProjectRegistry.metadata_key(first) != ProjectRegistry.metadata_key(second)
