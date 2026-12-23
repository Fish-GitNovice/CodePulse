"""全项目评审 P1 修复的回归测试（docs/project-review.md §2）。

覆盖：
- P1-1 TUI 回滚错误地访问不存在的 context_manager（AttributeError 崩溃）
- P1-2 压缩不减少上下文时仍然替换历史（上下文反而膨胀）
- P1-3 切换工作区不重载配置（仍用上一个项目的 provider / 偏好）
- P1-4 子进程创建窗口内被取消导致进程树泄漏
- P1-5 上游 5xx 被当作终态失败，而不是可重试的 NetworkError
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import anthropic as _anthropic
import httpx
import openai as _openai
import pytest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.hook import executor
from codepulse.llm import Message, Request
from codepulse.llm.anthropic_provider import AnthropicProvider
from codepulse.llm.errors import LLMError, NetworkError, TRANSIENT_STATUS, UpstreamError
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.llm.openai_provider import OpenAIProvider
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS


# ── P1-1 TUI 回滚：清零 auto-compact 熔断计数 ───────────────────

def test_rewind_resets_auto_compact_fuse_via_context_runtime():
    """旧代码读 self.context_manager（App 上根本不存在）→ AttributeError 崩屏。

    这里用一个不含 context_manager 属性的桩：一旦代码再回去访问它就会立刻失败。
    """
    from codepulse.tui.app import CodePulseApp

    calls: list[object] = []
    stub = SimpleNamespace(
        file_history=SimpleNamespace(rewind=lambda index, restore_files: ({}, [])),
        conversation=SimpleNamespace(replace_messages=lambda messages: calls.append("replayed")),
        context_runtime=SimpleNamespace(
            session_id="session-1",
            auto_compact=SimpleNamespace(succeeded=lambda: calls.append("fuse-reset")),
        ),
        _resume_session=lambda session_id: calls.append(("resume", session_id)),
        query_one=lambda *args, **kwargs: SimpleNamespace(write=lambda block: calls.append("log")),
    )

    asyncio.run(CodePulseApp._apply_rewind(stub, 0, "conversation"))

    assert calls[0] == "replayed"
    assert calls[1] == "fuse-reset"
    assert calls[2] == ("resume", "session-1")


def test_rewind_does_nothing_without_a_choice():
    from codepulse.tui.app import CodePulseApp

    calls: list[object] = []
    stub = SimpleNamespace(
        file_history=SimpleNamespace(rewind=lambda *a, **k: calls.append("rewound")),
        conversation=SimpleNamespace(),
        context_runtime=SimpleNamespace(),
        _resume_session=lambda session_id: calls.append("resumed"),
        query_one=lambda *args, **kwargs: SimpleNamespace(write=lambda block: None),
    )

    CodePulseApp._handle_rewind(stub, None)

    assert calls == []


# ── P1-2 压缩必须真的减少上下文 ─────────────────────────────────

class _UnreachableProvider:
    """任何一次请求都算失败：用于验证"压根不该发请求"的早退分支。"""

    name = "unreachable"
    model = "unreachable"
    context_window = 100_000

    def __init__(self) -> None:
        self.requests = 0

    async def stream(self, request):
        self.requests += 1
        raise AssertionError("早退分支不应请求摘要")
        yield  # pragma: no cover - 让函数成为 async generator


def test_compact_skips_when_retention_window_covers_everything(tmp_path, monkeypatch):
    """全部消息都落在保留窗口内时没有可总结的历史：花钱之前直接放弃。

    「摘要 + 完整历史」恒大于完整历史，压缩不可能腾出空间；新语义在发起
    摘要请求（全应用最贵的一次）之前就早退，并把原因如实写进 last_error。
    """
    provider = _UnreachableProvider()
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    conv = Conversation([Message("user", "hi"), Message("assistant", "ok")])
    before = list(conv.history)

    summary_calls = []

    async def spy_summary(messages):
        summary_calls.append(len(messages))
        return "任务目标、约束与待办。"

    monkeypatch.setattr(manager, "request_summary", spy_summary)

    changed = asyncio.run(manager.acompact(conv, []))

    assert changed is False
    assert summary_calls == []
    assert provider.requests == 0
    assert conv.history == before
    assert "需要完整保留" in manager.last_error
    assert runtime.auto_compact.consecutive_failures == 0
    archives = runtime.root / ".codepulse" / "sessions" / runtime.session_id / "compactions"
    assert not archives.exists()


def test_compact_aborts_when_summary_is_larger_than_what_it_replaces(tmp_path, monkeypatch):
    """摘要本身比被裁掉的历史还长 → 放弃替换（这正是中小会话反复膨胀的根因）。"""
    provider = _UnreachableProvider()
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    conv = Conversation()
    for _ in range(40):
        conv.add_user("u" * 6000)
    before = list(conv.history)
    before_chars = sum(len(message.content) for message in before)

    async def bloated_summary(messages):
        return "S" * (before_chars + 5_000)

    monkeypatch.setattr(manager, "request_summary", bloated_summary)

    changed = asyncio.run(manager.acompact(conv, []))

    assert changed is False
    assert conv.history == before
    assert "已放弃" in manager.last_error
    archives = runtime.root / ".codepulse" / "sessions" / runtime.session_id / "compactions"
    assert not archives.exists()


def test_emergency_compaction_preserves_history_when_summary_grows(tmp_path, monkeypatch):
    """紧急压缩也要在提交前确认确实缩小了上下文，失败后仍能重试。"""
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(_UnreachableProvider(), runtime)
    conv = Conversation([Message("user", f"旧输入 {i}：" + "u" * 14000) if i % 2 == 0
                         else Message("assistant", "a" * 14000)
                         for i in range(6)] + [Message("user", "latest request")])
    before = list(conv.history)

    async def bloated_summary(messages):
        return "S" * (sum(len(m.content) for m in before) + 5_000)

    monkeypatch.setattr(manager, "request_summary", bloated_summary)

    changed = asyncio.run(manager.acompact(conv, [], reason="emergency"))

    assert changed is False
    assert conv.history == before and conv.compactions == 0
    assert "不小于原上下文" in manager.last_error
    assert not (runtime.session_dir / "compactions").exists()

    async def short_summary(messages):
        return "旧输入的简短摘要。"

    monkeypatch.setattr(manager, "request_summary", short_summary)
    assert asyncio.run(manager.acompact(conv, [], reason="emergency"))
    assert conv.compactions == 1
    assert conv.history[0].content.startswith("<context-summary>")
    assert conv.history[-1].content == "latest request"


def test_compact_bails_before_summarizing_when_only_the_active_turn_exists(tmp_path, monkeypatch):
    """整个历史就是当前活跃轮（start == 0）：连紧急压缩也不发摘要请求。

    「摘要 + 完整历史」恒大于完整历史，替换不可能腾出空间；此时如实早退
    比假装压缩过更诚实，也省下全应用最贵的一次请求。Agent 复核预算时会把
    last_error 原样带给用户，提示该做的是缩减输入而不是重试压缩。
    """
    provider = _UnreachableProvider()
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime)
    conv = Conversation([Message("user", "hi")])

    async def spy_summary(messages):
        raise AssertionError("早退分支不应请求摘要")

    monkeypatch.setattr(manager, "request_summary", spy_summary)

    changed = asyncio.run(manager.acompact(conv, [], reason="emergency"))

    assert changed is False
    assert conv.history[0].content == "hi"
    assert "需要完整保留" in manager.last_error
    assert runtime.auto_compact.consecutive_failures == 0


def test_compact_still_replaces_when_it_really_shrinks(tmp_path):
    """守卫不能误伤真实的收缩：正常路径依旧替换并归档。"""
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(_UnreachableProvider(), runtime)
    conv = Conversation()
    for index in range(60):
        conv.add_user(f"turn-{index}-" + "u" * 6000)
        conv.add_assistant("a" * 6000)

    async def short_summary(messages):
        return "任务目标、约束与待办。"

    manager.request_summary = short_summary

    changed = asyncio.run(manager.acompact(conv, []))

    assert changed is True
    assert manager.last_error == ""
    assert conv.history[0].content.startswith("<context-summary>")


# ── P1-3 切换工作区必须重载配置 ────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def _make_project(root: Path, *, model: str, context_window: int, iterations: int) -> Path:
    from codepulse import preferences as preferences_module

    (root / ".codepulse").mkdir(parents=True, exist_ok=True)
    # 项目自带 config.yaml：切换项目要重载它，而不是沿用上一个项目/全局默认的设置。
    (root / ".codepulse" / "config.yaml").write_text(
        "providers:\n  - name: placeholder\n    protocol: openai\n    api_key: k\n    model: m\n",
        encoding="utf-8",
    )
    preferences_module.save_preferences(
        root / ".codepulse" / "settings.yaml",
        preferences_module.Preferences(max_iterations=iterations),
    )
    return root


def test_switching_project_reloads_providers_but_keeps_app_level_preferences(qapp, monkeypatch, tmp_path):
    """切项目要重载**项目数据**（config.yaml 里的 provider 列表、上下文窗口），
    但**偏好**是应用级的，必须留在原地。

    用户报过：切到 lab-agent 后"整个界面变成之前的"——模型、权限、工具开关、
    主题跟着那个项目的 `.codepulse/settings.yaml` 一起被换掉。所以这里 beta 的
    settings.yaml 写着别的值，切过去之后不能生效。max_iterations 已收归程序
    管理（runtime_policy），项目 yaml 里的任何值都不该泄漏进窗口。
    """
    alpha = _make_project(tmp_path / "alpha", model="model-a", context_window=120_000, iterations=60)
    beta = _make_project(tmp_path / "beta", model="model-b", context_window=300_000, iterations=40)

    catalogs = {
        alpha.resolve(): [ProviderConfig(name="alpha", protocol="openai", api_key="k",
                                         model="model-a", context_window=120_000)],
        beta.resolve(): [ProviderConfig(name="beta", protocol="openai", api_key="k",
                                        model="model-b", context_window=300_000)],
    }

    def fake_load(path, **_kwargs):
        return SimpleNamespace(providers=catalogs[Path(path).parent.parent.resolve()])

    monkeypatch.setattr(desktop_glass, "load", fake_load)
    window = desktop_glass.SilverDesktopApp(alpha)
    window.show()
    qapp.processEvents()
    try:
        assert window.providers[0].model == "model-a"
        assert window.max_iterations == MAX_AGENT_ITERATIONS
        assert window.context_window == 120_000
        assert window.provider_menu.count() == 1

        window._set_project(beta, opened=True)

        # 项目数据跟着项目走。
        assert window.providers[0].model == "model-b"
        assert window.provider_menu.count() == 1
        assert window.provider_menu.currentData() == "beta"
        assert window.context_window == 300_000
        assert window.preferences_path == beta.resolve() / ".codepulse" / "settings.yaml"
        assert window.skill_executor.config.model == "model-b"
        # 偏好不跟着项目走（beta 文件里的 40 不该生效）；轮次上限始终是程序策略值。
        assert window.max_iterations == MAX_AGENT_ITERATIONS
        assert window.show_usage is True
    finally:
        window.close()
        window.deleteLater()
        QApplication.processEvents()


def test_reselecting_the_same_project_keeps_the_current_session(qapp, monkeypatch, tmp_path):
    """同一个目录重复 set_project 属于 no-op：不应清空会话或重载偏好。"""
    alpha = _make_project(tmp_path / "alpha", model="model-a", context_window=120_000, iterations=25)
    catalogs = {alpha.resolve(): [ProviderConfig(name="alpha", protocol="openai", api_key="k",
                                                 model="model-a", context_window=120_000)]}
    monkeypatch.setattr(desktop_glass, "load",
                        lambda path, **_kwargs: SimpleNamespace(
                            providers=catalogs[Path(path).parent.parent.resolve()]))

    window = desktop_glass.SilverDesktopApp(alpha)
    try:
        window.session_id = "kept-session"
        window._set_project(alpha, opened=False)
        assert window.session_id == "kept-session"
    finally:
        window.close()
        window.deleteLater()
        QApplication.processEvents()


# ── P1-4 创建窗口内被取消也要回收进程树 ─────────────────────────

def test_spawn_protected_reaps_process_when_cancelled_mid_spawn(monkeypatch):
    """在"进程已创建、await 未返回"的窗口里取消，仍必须等 spawn 出结果并回收。"""
    async def run():
        gate = asyncio.Event()
        reaped: list[object] = []

        class FakeProcess:
            pid = 4242
            returncode = None

        async def slow_spawn():
            # 模拟 create_subprocess_* 的窗口期：协程挂起时 OS 进程已经存在。
            await gate.wait()
            return FakeProcess()

        async def fake_terminate(process):
            reaped.append(process)

        monkeypatch.setattr(executor, "_terminate", fake_terminate)

        task = asyncio.ensure_future(executor._spawn_protected(slow_spawn()))
        await asyncio.sleep(0)
        task.cancel()
        asyncio.get_running_loop().call_later(0.02, gate.set)

        with pytest.raises(asyncio.CancelledError):
            await task

        return reaped

    reaped = asyncio.run(run())
    assert len(reaped) == 1
    assert reaped[0].pid == 4242


def test_spawn_protected_returns_process_normally(monkeypatch):
    async def run():
        class FakeProcess:
            pid = 7
            returncode = None

        async def spawn():
            return FakeProcess()

        return await executor._spawn_protected(spawn())

    process = asyncio.run(run())
    assert process.pid == 7


def test_spawn_failure_propagates_without_reaping(monkeypatch):
    """spawn 自身失败（OSError）时没有可回收的句柄：原异常必须原样抛出。"""
    async def run():
        reaped: list[object] = []

        async def broken_spawn():
            raise OSError("no such file")

        async def fake_terminate(process):
            reaped.append(process)

        monkeypatch.setattr(executor, "_terminate", fake_terminate)
        with pytest.raises(OSError):
            await executor._spawn_protected(broken_spawn())
        return reaped

    assert asyncio.run(run()) == []


# ── P1-5 上游 5xx 必须可重试 ───────────────────────────────────

def _openai_error(status: int):
    request = httpx.Request("POST", "https://upstream.test/v1/chat/completions")
    return _openai.APIStatusError("upstream failure", response=httpx.Response(status, request=request), body=None)


def _anthropic_error(status: int):
    request = httpx.Request("POST", "https://upstream.test/v1/messages")
    return _anthropic.APIStatusError("upstream failure", response=httpx.Response(status, request=request), body=None)


def _config(protocol: str) -> ProviderConfig:
    return ProviderConfig(name="t", protocol=protocol, api_key="k", model="gpt-5.5")


def _boom_openai_compat(error):
    class _Completions:
        async def create(self, **kwargs):
            raise error

    provider = OpenAICompatProvider(_config("openai-compat"))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    return provider


def _boom_openai(error):
    class _Responses:
        async def create(self, **kwargs):
            raise error

    provider = OpenAIProvider(_config("openai"))
    provider._client = SimpleNamespace(responses=_Responses())
    return provider


def _boom_anthropic(error):
    def _stream(**kwargs):
        raise error

    provider = AnthropicProvider(_config("anthropic"))
    provider._client = SimpleNamespace(messages=SimpleNamespace(stream=_stream))
    return provider


BUILDERS = {
    "openai-compat": (_boom_openai_compat, _openai_error),
    "openai": (_boom_openai, _openai_error),
    "anthropic": (_boom_anthropic, _anthropic_error),
}


@pytest.mark.parametrize("protocol", sorted(BUILDERS))
@pytest.mark.parametrize("status", sorted(TRANSIENT_STATUS))
def test_transient_upstream_status_maps_to_retryable_network_error(protocol, status):
    build, make_error = BUILDERS[protocol]
    provider = build(make_error(status))

    async def drain():
        return [event async for event in provider.stream(Request(messages=[Message(role="user", content="hi")]))]

    with pytest.raises(NetworkError) as caught:
        asyncio.run(drain())
    assert str(status) in str(caught.value)
    # 5xx 是上游故障，不是本地网络问题：文案不能打成"网络错误"，
    # 也不能替 Agent 承诺"将自动重试"（重试耗尽后那句话就是假的）。
    assert isinstance(caught.value, UpstreamError)
    assert "将自动重试" not in str(caught.value)


@pytest.mark.parametrize("protocol", sorted(BUILDERS))
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_non_transient_status_stays_terminal(protocol, status):
    """4xx 属于终态错误：不能被误判成可重试，否则会无意义地重试到耗尽。"""
    build, make_error = BUILDERS[protocol]
    provider = build(make_error(status))

    async def drain():
        return [event async for event in provider.stream(Request(messages=[Message(role="user", content="hi")]))]

    with pytest.raises(LLMError) as caught:
        asyncio.run(drain())
    assert not isinstance(caught.value, NetworkError)


def test_transient_status_set_covers_gateway_overload_and_timeouts():
    """与两家官方 SDK 的可重试集合对齐：5xx/529 + 408 超时 + 409 并发冲突。"""
    assert TRANSIENT_STATUS == frozenset({408, 409, 500, 502, 503, 504, 529})
