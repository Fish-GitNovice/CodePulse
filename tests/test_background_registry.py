"""后台子进程的落盘登记与启动对账；重点是**不能误杀**。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from codepulse import background_registry as registry
from codepulse.process_runtime import kill_process_tree_sync


def _spawn_sleeper() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def _record_file(tmp_path, owner: int, entry: dict):
    path = tmp_path / "run" / f"bg-{owner}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({str(entry["pid"]): entry}), encoding="utf-8")
    return path


def _kill(child: subprocess.Popen) -> None:
    """venv 的 python.exe 是 uv 的启动器（45 KB），真正的解释器是它的子进程。

    裸 ``child.kill()`` 只杀掉启动器，真解释器会变成孤儿继续跑——测试里表现为
    "跑完留下几个 time.sleep"。所以统一按进程树终止，与生产代码同一口径。
    """
    if child.poll() is None:
        kill_process_tree_sync(child, grace_seconds=0)
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


@pytest.fixture
def home(tmp_path, monkeypatch):
    """把 CODEPULSE_HOME 指到临时目录：绝不碰用户真实的 ~/.codepulse。"""
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.skipif(os.name != "nt", reason="退出码 259 与 STILL_ACTIVE 冲突只发生在 Windows")
def test_pid_alive_rejects_process_that_exited_with_259():
    """进程恰好以 259 退出时不能当成"还活着"。

    259 是 ``STILL_ACTIVE`` 哨兵值，也是合法退出码。只看 ``GetExitCodeProcess``
    的实现会把这个已死进程判成活的：记录永远不删、孤儿永远不清，而且它还会
    让 ``_wait_gone`` 一直等到超时。``WaitForSingleObject`` 才是权威判据。
    """
    child = subprocess.Popen(["cmd", "/c", "exit 259"])
    try:
        assert child.wait(timeout=15) == 259
        assert registry._pid_alive(child.pid) is False
    finally:
        _kill(child)


@pytest.mark.skipif(os.name != "nt", reason="kernel32 缓存只在 Windows 上有意义")
def test_kernel32_signatures_are_loaded_once():
    """``_wait_gone`` 每 20 ms 问一次存活，重复加载 DLL 与重设签名是纯开销。"""
    assert registry._kernel32() is registry._kernel32()


def test_record_and_forget_round_trip(home):
    child = _spawn_sleeper()
    try:
        registry.record(child.pid, command="sleep", started=time.time())
        records = registry.pending_records()
        assert [item["pid"] for item in records] == [child.pid]
        registry.forget(child.pid)
        assert registry.pending_records() == []
    finally:
        _kill(child)


def test_reconcile_kills_orphan_whose_start_time_matches(home):
    """上次崩溃留下的子进程：pid 存活且创建时刻对得上，才回收。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        assert started is not None
        path = _record_file(home, 999999, {
            "pid": child.pid, "started": started,
            "command": "sleep", "recorded_at": time.time(),
        })
        assert registry.reconcile(budget=10.0) == 1
        child.wait(timeout=15)
        assert child.poll() is not None
        assert not path.exists()
    finally:
        if child.poll() is None:
            _kill(child)


def test_reconcile_skips_pid_reused_by_another_process(home):
    """创建时刻对不上说明 pid 被系统复用，杀它就是误杀别人的进程。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        assert started is not None
        path = _record_file(home, 999999, {
            "pid": child.pid, "started": started - 3600,
            "command": "old", "recorded_at": time.time(),
        })
        assert registry.reconcile(budget=10.0) == 0
        assert child.poll() is None  # 没有误杀
        assert not path.exists()  # 陈旧记录仍然清掉
    finally:
        _kill(child)


def test_reconcile_only_drops_record_when_process_is_gone(home):
    child = _spawn_sleeper()
    _kill(child)
    path = _record_file(home, 999999, {
        "pid": child.pid, "started": time.time(),
        "command": "gone", "recorded_at": time.time(),
    })
    assert registry.reconcile() == 0
    assert not path.exists()


def test_reconcile_leaves_running_instance_alone(home):
    """owner 还活着就是另一个正在运行的实例，它的子进程不归本次启动管。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        assert started is not None
        path = _record_file(home, os.getpid(), {
            "pid": child.pid, "started": started,
            "command": "sleep", "recorded_at": time.time(),
        })
        assert registry.reconcile() == 0
        assert child.poll() is None
        assert path.exists()
    finally:
        _kill(child)


def test_reconcile_tolerates_corrupt_registry(home):
    path = home / "run" / "bg-999999.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert registry.reconcile() == 0
    assert not path.exists()


def test_reconcile_respects_total_budget_and_keeps_record(home):
    """预算是总的，不是每进程一份；没处理完必须保留记录，不能把线索丢掉。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        assert started is not None
        path = _record_file(home, 999999, {
            "pid": child.pid, "started": started,
            "command": "sleep", "recorded_at": time.time(),
        })
        assert registry.reconcile(budget=0.0) == 0
        assert child.poll() is None  # 预算为 0 就一个都不动
        assert path.exists()  # 记录留着，下次启动继续清
    finally:
        _kill(child)


def test_reconcile_keeps_record_when_kill_cannot_be_confirmed(home, monkeypatch):
    """杀不掉却把记录删了 = 这个孤儿永久失联。必须保留登记等下次启动重试。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        assert started is not None
        path = _record_file(home, 999999, {
            "pid": child.pid, "started": started,
            "command": "sleep", "recorded_at": time.time(),
        })
        monkeypatch.setattr(registry, "_kill_tree", lambda *a, **k: False)
        assert registry.reconcile(budget=10.0) == 0
        assert child.poll() is None
        assert path.exists()
    finally:
        monkeypatch.undo()
        _kill(child)


def test_record_purges_entries_from_a_previous_instance_with_the_same_pid(home):
    """pid 复用后新旧记录会挤进同一个文件，对账读到上一代的 owner_started
    就会判定"owner 不是当初那个"，把我们自己刚起的任务当孤儿杀掉。"""
    child = _spawn_sleeper()
    try:
        owner_started = registry._process_started(os.getpid())
        assert owner_started is not None
        _record_file(home, os.getpid(), {
            "pid": 999999, "started": time.time(),
            "owner_started": owner_started - 3600,   # 上一代实例
            "command": "old", "recorded_at": time.time(),
        })
        registry.record(child.pid, command="sleep", started=time.time())
        assert {item["pid"] for item in registry.pending_records()} == {child.pid}
        # 记录只剩本代实例的：对账必须一根不动。
        assert registry.reconcile(budget=1.0) == 0
        assert child.poll() is None
    finally:
        _kill(child)


def test_record_masks_secrets_in_command(home):
    """命令行落盘前必须脱敏：agent 可能跑过带 token 的 curl。"""
    child = _spawn_sleeper()
    try:
        secret = "sk-abcdefghijklmnop1234567890"
        registry.record(child.pid, command=f'curl -H "Authorization: Bearer {secret}"',
                        started=time.time())
        entry = registry.pending_records()[0]
        assert secret not in entry["command"]
        assert "[redacted]" in entry["command"]
    finally:
        _kill(child)


def test_reconcile_cleans_orphan_when_owner_pid_was_reused(home):
    """owner 的 pid 还活着，但创建时刻对不上 → 是系统复用了 pid，孤儿该清。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        owner_started = registry._process_started(os.getpid())
        assert started is not None and owner_started is not None
        path = _record_file(home, os.getpid(), {
            "pid": child.pid, "started": started,
            "owner_started": owner_started - 3600,
            "command": "sleep", "recorded_at": time.time(),
        })
        assert registry.reconcile(budget=10.0) == 1
        child.wait(timeout=15)
        assert child.poll() is not None
        assert not path.exists()
    finally:
        if child.poll() is None:
            _kill(child)


def test_reconcile_skips_when_owner_start_time_matches(home):
    """owner 就是当初那个实例（创建时刻对得上）→ 它的子进程一根都不能动。"""
    child = _spawn_sleeper()
    try:
        started = registry._process_started(child.pid)
        owner_started = registry._process_started(os.getpid())
        assert started is not None and owner_started is not None
        path = _record_file(home, os.getpid(), {
            "pid": child.pid, "started": started,
            "owner_started": owner_started,
            "command": "sleep", "recorded_at": time.time(),
        })
        assert registry.reconcile() == 0
        assert child.poll() is None
        assert path.exists()
    finally:
        _kill(child)
