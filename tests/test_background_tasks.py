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
