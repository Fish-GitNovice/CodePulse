"""后台任务底座与 `run` 工具后台分支（无 Qt）。"""
from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from codepulse import background
from codepulse.background import (
    BackgroundTasks, background_scope, complete_prefix_length, decode_prefix, status_of,
)
from codepulse.tool.bash import Bash


@pytest.fixture(autouse=True)
def _isolate_registry(tmp_path, monkeypatch):
    """后台任务会往 CODEPULSE_HOME/run 落盘登记；测试不能写用户真实目录。"""
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))


def wait_for(predicate, timeout=20.0):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def spawn(hub, source, *, cwd, description="", scope=("proj", "s1")):
    """用临时脚本跑一条命令：不依赖 cmd 的引号规则，跨平台一致。"""
    script = cwd / "child.py"
    script.write_text(source, encoding="utf-8")
    return hub.start(f'"{sys.executable}" "{script}"', cwd=str(cwd), description=description, scope=scope)


# ── 纯函数 ────────────────────────────────────────────────────────
def test_decode_prefix_keeps_partial_character_for_next_read():
    data = "汉字".encode()
    text, consumed = decode_prefix(data[:-1])
    assert text == "汉"
    assert consumed == 3
    # 剩下的半个字符既没被丢，也没被解码成替换符。
    rest = data[consumed:]
    assert rest == data[3:]
    text, consumed = decode_prefix(rest)
    assert text == "字"


def test_decode_prefix_handles_ascii_and_invalid_bytes():
    assert decode_prefix(b"plain") == ("plain", 5)
    assert decode_prefix(b"") == ("", 0)
    # 非法起始字节不该让调用方卡住或抛异常。
    assert decode_prefix(b"\xff\xfe") == ("\ufffd\ufffd", 2)
    assert complete_prefix_length(b"abc") == 3


def test_status_mapping_is_single_sourced():
    assert status_of(0, False) == "completed"
    assert status_of(1, False) == "failed"
    assert status_of(None, False) == "running"
    # 取消优先于退出码：Windows 上 taskkill 之后退出码是 1。
    assert status_of(1, True) == "killed"


# ── 生命周期 ──────────────────────────────────────────────────────
def test_task_captures_output_and_exit_status(tmp_path):
    hub = BackgroundTasks()
    view = spawn(hub, "print('hello', flush=True)\n", cwd=tmp_path)
    assert view.status == "running"
    assert wait_for(lambda: hub.get(view.terminal_id).status == "completed")
    assert "hello" in hub.full_output(view.terminal_id)
    assert hub.active_count(("proj", "s1")) == 0


def test_nonzero_exit_maps_to_failed(tmp_path):
    hub = BackgroundTasks()
    view = spawn(hub, "import sys\nprint('boom', flush=True)\nsys.exit(3)\n", cwd=tmp_path)
    assert wait_for(lambda: hub.get(view.terminal_id).status == "failed")
    final = hub.get(view.terminal_id)
    assert final.exit_code == 3
    assert "boom" in hub.full_output(view.terminal_id)


def test_output_is_capped_and_marked_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(background, "OUTPUT_LIMIT", 4096)
    hub = BackgroundTasks()
    view = spawn(hub, "import sys\nsys.stdout.write('x' * 20000)\nsys.stdout.flush()\n", cwd=tmp_path)
    assert wait_for(lambda: hub.get(view.terminal_id).status == "completed")
    assert len(hub.full_output(view.terminal_id)) == 4096
    assert hub.get(view.terminal_id).truncated is True


def test_incremental_reads_never_duplicate(tmp_path):
    hub = BackgroundTasks()
    view = spawn(hub, "for i in range(5):\n    print('row', i, flush=True)\n", cwd=tmp_path)
    collected = []
    offset = 0
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        text, offset = hub.output_text(view.terminal_id, offset)
        if text:
            collected.append(text)
        if hub.get(view.terminal_id).status != "running":
            break
        time.sleep(0.02)
    final = "".join(collected)
    assert final.count("row 0") == 1
    assert "row 4" in final


# ── 取消 ──────────────────────────────────────────────────────────
def test_cancel_running_task(tmp_path):
    hub = BackgroundTasks()
    view = spawn(hub, "import time\ntime.sleep(60)\n", cwd=tmp_path)
    assert wait_for(lambda: hub.active_count(("proj", "s1")) == 1)
    assert hub.cancel(view.terminal_id) == "cancelled"
    assert wait_for(lambda: hub.get(view.terminal_id).status == "killed")
    final = hub.get(view.terminal_id)
    assert final.signal == "SIGTERM"
    assert final.ended_at is not None
    # 重复取消不会再打一次 taskkill。
    assert hub.cancel(view.terminal_id) == "already_exited"
    assert hub.cancel("term_missing") == "not_found"


def test_cancel_keeps_already_produced_output(tmp_path):
    hub = BackgroundTasks()
    view = spawn(hub, "import time\nprint('before-cancel', flush=True)\ntime.sleep(60)\n", cwd=tmp_path)
    assert wait_for(lambda: "before-cancel" in hub.full_output(view.terminal_id), timeout=25)
    hub.cancel(view.terminal_id)
    assert "before-cancel" in hub.full_output(view.terminal_id)


# ── 会话归属与排序 ────────────────────────────────────────────────
def test_snapshot_is_scoped_and_lists_running_first(tmp_path):
    hub = BackgroundTasks()
    done = spawn(hub, "print('done', flush=True)\n", cwd=tmp_path, scope=("proj", "s1"))
    assert wait_for(lambda: hub.get(done.terminal_id).status == "completed")
    live = spawn(hub, "import time\ntime.sleep(60)\n", cwd=tmp_path, scope=("proj", "s1"))
    other = spawn(hub, "import time\ntime.sleep(60)\n", cwd=tmp_path, scope=("proj", "s2"))

    views = hub.snapshot(("proj", "s1"))
    assert [view.terminal_id for view in views] == [live.terminal_id, done.terminal_id]
    assert all(view.terminal_id != other.terminal_id for view in views)
    assert hub.active_count(("proj", "s1")) == 1

    assert hub.kill_scope(("proj", "s1")) == 1
    assert hub.get(other.terminal_id).running
    hub.cancel(other.terminal_id)  # 测试自己起的进程要自己收，别留给下一个测试


def test_cancel_async_returns_before_the_process_exits(tmp_path):
    """非阻塞取消：立刻返回，终止与等待在线程里，结束后在工作线程回调。"""
    hub = BackgroundTasks()
    view = spawn(hub, "import time\nprint('up', flush=True)\ntime.sleep(60)\n", cwd=tmp_path)
    assert wait_for(lambda: "up" in hub.full_output(view.terminal_id))
    settled: list[str] = []
    assert hub.cancel_async(view.terminal_id, settled.append) == "cancelling"
    assert hub.cancel_async(view.terminal_id, settled.append) == "cancelling"  # 进行中不重复起线程
    assert wait_for(lambda: settled == ["cancelled"])
    assert hub.get(view.terminal_id).status == "killed"
    assert hub.cancel_async(view.terminal_id, settled.append) == "already_exited"
    assert hub.cancel_async("term_missing", settled.append) == "not_found"
    assert settled == ["cancelled"]


def test_finished_tasks_are_capped_across_sessions(tmp_path, monkeypatch):
    """已结束任务除了单会话上限，还有跨会话的总账。

    单会话上限只管自己那一栏：会话切得多了，每个会话都留一份「最近 24 条」
    （每条最多 2 MiB 输出）就没人回收了。超账时从最早的起丢，仍在跑的不受影响。
    """
    monkeypatch.setattr(background, "_MAX_FINISHED", 24)
    monkeypatch.setattr(background, "_MAX_FINISHED_TOTAL", 4)
    monkeypatch.setattr(background, "_FINISHED_OUTPUT_BUDGET", 1 << 30)
    hub = BackgroundTasks()
    views = [spawn(hub, "print('x', flush=True)\n", cwd=tmp_path, scope=("proj", f"s{index % 3}"))
             for index in range(5)]
    # No additional process should be necessary to trigger retention.
    assert wait_for(lambda: not hub.has_active_tasks() and hub.get(views[0].terminal_id) is None)
    assert [hub.get(view.terminal_id).status for view in views[1:]] == ["completed"] * 4


def test_finished_task_output_is_capped_across_sessions(tmp_path, monkeypatch):
    """已结束任务攥着的输出总量有预算：超了就从最早的起丢，不按条数算。"""
    monkeypatch.setattr(background, "_MAX_FINISHED", 24)
    monkeypatch.setattr(background, "_MAX_FINISHED_TOTAL", 64)
    monkeypatch.setattr(background, "_FINISHED_OUTPUT_BUDGET", 30)
    hub = BackgroundTasks()
    views = [spawn(hub, "print('y' * 20, flush=True)\n", cwd=tmp_path, scope=("proj", f"s{index}"))
             for index in range(3)]
    assert wait_for(lambda: not hub.has_active_tasks() and hub.get(views[1].terminal_id) is None)
    assert [hub.get(view.terminal_id) is not None for view in views] == [False, False, True]
    assert hub.get(views[2].terminal_id).status == "completed"
    assert hub.get(views[2].terminal_id).output_bytes <= 30


def test_kill_all_terminates_every_session_not_just_one(tmp_path):
    """关窗走的是全量清理：别的会话的后台进程也不能活下来。

    `kill_scope` 只按当前会话清，切过项目/会话之后就会漏——这是窗口关了却
    留下孤儿进程的那条路径。
    """
    hub = BackgroundTasks()
    views = []
    for index, scope in enumerate((("proj", "s1"), ("proj", "s2"), ("proj", "s3"))):
        folder = tmp_path / f"task-{index}"
        folder.mkdir()
        views.append(spawn(hub, "import time\ntime.sleep(60)\n", cwd=folder, scope=scope))
    assert wait_for(lambda: all(hub.get(view.terminal_id).running for view in views))

    assert hub.kill_all() == 3
    assert wait_for(lambda: not any(hub.get(view.terminal_id).running for view in views))


def test_kill_all_is_concurrent_and_budgeted(tmp_path, monkeypatch):
    """终止必须并发且受总预算约束。

    串行实现里每个任务都要等自己的宽限期，3 个任务就是 3 倍关窗时间——用户看到
    的是"点了关闭没反应"。这里把单次终止拖慢到 0.8s 并让它失败，验证总耗时被
    budget 截断而不是叠加。
    """
    # 模拟没有 Windows Job 的进程，确保进程树终止和兜底都能被替身接管。
    monkeypatch.setenv("CODEPULSE_OS_SANDBOX", "0")
    monkeypatch.setattr(background, "create_run_job", lambda **_kwargs: None)
    hub = BackgroundTasks()
    views = []
    for index in range(3):
        folder = tmp_path / f"slow-{index}"
        folder.mkdir()
        views.append(spawn(hub, "import time\ntime.sleep(60)\n", cwd=folder))
    assert wait_for(lambda: all(hub.get(view.terminal_id).running for view in views))

    def slow_terminate(process, **_kwargs):
        time.sleep(0.8)
        return False  # 模拟杀不掉：调用方只能靠预算收场

    monkeypatch.setattr(background, "_terminate", slow_terminate)
    # 预算到点后的兜底硬杀也要假装失败，否则进程真被收掉，断言就测不到
    # "不假装结束"这个行为。兜底现在是"同步发信号 + 异步回收"两段，两段都得挡。
    monkeypatch.setattr(background, "_signal_tree", lambda process: None)
    monkeypatch.setattr(background, "kill_process_tree_sync", lambda process, **_kw: False)
    started = time.monotonic()
    hub.kill_all(budget=1.0)
    elapsed = time.monotonic() - started
    try:
        assert elapsed < 1.8, f"终止没有并发：耗时 {elapsed:.2f}s"
        # 杀不掉的不能假装结束：标成 ended 会让后续清理（再次 kill_all、
        # 面板关闭）全部跳过它，进程就变成没人认领的孤儿。
        assert hub.active_count(("proj", "s1")) == 3
    finally:
        monkeypatch.undo()
        hub.kill_all(budget=5.0)
        for view in views:
            hub.cancel(view.terminal_id)
        assert all(hub.get(view.terminal_id).ended_at is not None for view in views)


def test_kill_all_counts_exit_during_fallback(monkeypatch):
    from types import SimpleNamespace

    hub = BackgroundTasks()
    task = background._Task("term_test", "test", ".", "", ("proj", "s1"))
    process = SimpleNamespace(pid=123, returncode=None)
    process.poll = lambda: process.returncode
    task.process = process
    hub._tasks[task.terminal_id] = task
    monkeypatch.setattr(background, "_terminate", lambda _process: False)
    monkeypatch.setattr(background, "_force_kill_async", lambda p: setattr(p, "returncode", 1))
    forgotten = []
    monkeypatch.setattr(background.background_registry, "forget", forgotten.append)

    assert hub.kill_all(budget=0) == 1
    assert forgotten == [process.pid]
    assert task.ended_at is not None and task.exit_code == 1


def test_force_kill_signals_before_it_returns(tmp_path):
    """兜底硬杀必须**在返回前**把信号发出去。

    关窗流程调完 ``kill_all`` 就返回，Qt 事件循环随即结束、解释器开始退出，
    daemon 线程会被直接掐掉。如果发信号也排在线程里，"用户点关闭"这一刻恰好
    可能还没轮到它，进程就留成了孤儿。这里不 join 任何线程，只看进程是否在
    短时间内自己消失。
    """
    hub = BackgroundTasks()
    view = spawn(hub, "import time\ntime.sleep(60)\n", cwd=tmp_path)
    assert wait_for(lambda: hub.get(view.terminal_id).running)
    task = hub._tasks[view.terminal_id]
    process = task.process
    assert process is not None

    background._force_kill_async(process)

    assert wait_for(lambda: process.poll() is not None, timeout=8.0), "信号没有发出，进程仍在跑"
    assert wait_for(lambda: hub.get(view.terminal_id).ended_at is not None, timeout=8.0)


def test_background_scope_context_binds_session(tmp_path):
    hub = BackgroundTasks()
    with background_scope(tmp_path, "session-7"):
        view = spawn(hub, "import time\ntime.sleep(60)\n", cwd=tmp_path, scope=None)
    scope = background.scope_key(tmp_path, "session-7")
    assert [task.terminal_id for task in hub.snapshot(scope)] == [view.terminal_id]
    hub.cancel(view.terminal_id)


def test_subscribers_are_notified_and_removable(tmp_path):
    hub = BackgroundTasks()
    seen = []
    unsubscribe = hub.subscribe(seen.append)
    view = spawn(hub, "import time\ntime.sleep(60)\n", cwd=tmp_path)
    assert wait_for(lambda: seen)
    unsubscribe()
    count = len(seen)
    hub.cancel(view.terminal_id)
    time.sleep(0.1)
    assert len(seen) == count


# ── run 工具 ──────────────────────────────────────────────────────
def test_run_tool_starts_background_task(tmp_path):
    tool = Bash(tmp_path)
    result = asyncio.run(tool.execute({
        "command": f'"{sys.executable}" -c "import time; time.sleep(30)"',
        "run_in_background": True,
        "description": "长驻测试",
    }))
    assert not result.is_error
    assert result.code == "background_started"
    payload = json.loads(result.content)
    assert payload["background"] is True
    terminal_id = payload["terminal_id"]
    assert terminal_id.startswith("term_")
    assert "后台任务" in payload["message"]

    hub = background.background_hub()
    view = hub.get(terminal_id)
    assert view is not None and view.running and view.description == "长驻测试"
    # 取消走注册表，工具返回的 id 必须能被取消。
    assert hub.cancel(terminal_id) == "cancelled"


def test_run_tool_without_background_flag_stays_foreground(tmp_path):
    tool = Bash(tmp_path)
    result = asyncio.run(tool.execute({"command": "echo foreground"}))
    payload = json.loads(result.content)
    assert payload["exit_code"] == 0
    assert "foreground" in payload["stdout"]
    assert "background" not in payload


def test_run_tool_keeps_process_guard_for_background(tmp_path):
    tool = Bash(tmp_path)
    result = asyncio.run(tool.execute({
        "command": "taskkill /F /IM python.exe", "run_in_background": True,
    }))
    assert result.is_error
    assert result.code == "process_protected"


def test_run_tool_rejects_non_bool_background_flag(tmp_path):
    tool = Bash(tmp_path)
    result = asyncio.run(tool.execute({"command": "echo hi", "run_in_background": "yes"}))
    assert result.is_error
    assert result.code == "invalid_arguments"
