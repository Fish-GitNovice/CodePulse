"""ReadFile 会话级读取缓存：重复读取不重复灌上下文。"""
import asyncio
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codepulse.permission.sandbox import PathSandbox  # noqa: E402
from codepulse.tool.files import ReadFile  # noqa: E402


@pytest.fixture()
def tool(tmp_path):
    return ReadFile(tmp_path, sandbox=PathSandbox(tmp_path))


def _write(tmp_path: Path, lines: int) -> Path:
    file = tmp_path / "demo.py"
    file.write_text("\n".join(f"line {i}" for i in range(1, lines + 1)), encoding="utf-8")
    return file


@pytest.mark.asyncio
async def test_repeat_read_is_intercepted(tool, tmp_path):
    """同内容二次读取返回 already_read 提示，不再输出正文。"""
    file = _write(tmp_path, 60)
    first = await tool.execute({"path": str(file)})
    assert not first.is_error
    assert len(first.content.splitlines()) == 60

    repeat = await tool.execute({"path": str(file)})
    assert repeat.code == "already_read"
    assert not repeat.is_error
    assert "无需重复读取" in repeat.content


@pytest.mark.asyncio
async def test_parallel_identical_reads_share_one_full_snapshot(tool, tmp_path, monkeypatch):
    file = _write(tmp_path, 700)
    original = Path.open
    opened = threading.Event()
    release = threading.Event()
    calls = []

    def paused_open(path, *args, **kwargs):
        if path.name == file.name:
            calls.append(path)
            opened.set()
            assert release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", paused_open)
    first = asyncio.create_task(tool.execute({"path": file.name}))
    assert await asyncio.to_thread(opened.wait, 3)
    second = asyncio.create_task(tool.execute({"path": str(file), "offset": 1}))
    try:
        # A different file must still be readable while demo.py is blocked.
        other = tmp_path / "other.txt"
        other.write_text("other", encoding="utf8")
        independent = await asyncio.wait_for(tool.execute({"path": other.name}), 3)
        assert "other" in independent.content
        await asyncio.wait({second}, timeout=0.1)
    finally:
        release.set()
    a, b = await asyncio.gather(first, second)
    assert len(calls) == 1
    assert a.code == "ok" and b.code == "already_read"
    assert a.file_snapshot == b.file_snapshot and a.data_version == b.data_version
    assert "line 700" not in b.content


@pytest.mark.asyncio
async def test_cache_clear_during_a_read_cannot_repopulate_old_context(tool, tmp_path, monkeypatch):
    file = _write(tmp_path, 30)
    original = Path.open

    def clearing_open(path, *args, **kwargs):
        if path.name == file.name:
            tool.clear_read_cache()
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", clearing_open)
        assert (await tool.execute({"path": file.name})).code == "ok"
    after_clear = await tool.execute({"path": file.name})
    assert after_clear.code == "ok" and "line 30" in after_clear.content
    assert (await tool.execute({"path": file.name})).code == "already_read"


@pytest.mark.asyncio
async def test_parallel_partial_or_forced_reads_still_supply_content(tool, tmp_path):
    file = _write(tmp_path, 30)
    for extra in ({"limit": 5}, {"force": True}):
        result = await asyncio.gather(*(tool.execute({"path": file.name, **extra}) for _ in range(3)))
        assert all(r.code == "ok" and "line 1" in r.content for r in result)


@pytest.mark.asyncio
async def test_force_read_returns_content(tool, tmp_path):
    """force=true 强制重读，返回完整正文。"""
    file = _write(tmp_path, 60)
    await tool.execute({"path": str(file)})
    forced = await tool.execute({"path": str(file), "force": True})
    assert not forced.is_error
    assert len(forced.content.splitlines()) == 60


@pytest.mark.asyncio
async def test_changed_file_is_read_again(tool, tmp_path):
    """文件内容变化后缓存失效，正常返回新内容。"""
    file = _write(tmp_path, 60)
    await tool.execute({"path": str(file)})
    file.write_text("changed\n", encoding="utf-8")
    again = await tool.execute({"path": str(file)})
    assert again.code == "ok"
    assert again.content.startswith("     1\tchanged")


@pytest.mark.asyncio
async def test_default_limit_reads_whole_page(tool, tmp_path):
    """默认 800 行一页读完，不再出现 200 行翻三次的情况。"""
    file = _write(tmp_path, 700)
    result = await tool.execute({"path": str(file)})
    assert not result.is_error
    assert not result.content.endswith("[truncated]")
    assert len(result.content.splitlines()) == 700


@pytest.mark.asyncio
async def test_partial_page_is_not_marked_complete(tool, tmp_path):
    """非完整读取（带 limit 翻页）不进缓存，翻页不被误拦截。"""
    file = _write(tmp_path, 2000)
    page1 = await tool.execute({"path": str(file), "limit": 100})
    assert not page1.is_error
    page2 = await tool.execute({"path": str(file), "offset": 101, "limit": 100})
    assert page2.code == "ok"
    assert "101\tline 101" in page2.content


@pytest.mark.asyncio
async def test_deleted_conversation_address_reuse_never_hits_read_cache(tool, tmp_path):
    """删除旧 Conversation 后即使内存地址被复用，新会话首次读取也不得误判 already_read。"""
    import gc
    from codepulse.agent.context import active_agent
    from codepulse.conversation import Conversation

    file = _write(tmp_path, 20)

    class _DummyRuntime:
        def __init__(self, root: Path):
            self.tool_results_dir = root / ".tool_results"

    class _DummyContextManager:
        def __init__(self, root: Path):
            self.runtime = _DummyRuntime(root)

    class _DummyAgent:
        def __init__(self, root: Path):
            self.context_manager = _DummyContextManager(root)

    agent = _DummyAgent(tmp_path)
    conv1 = Conversation()
    old_id = id(conv1)
    with active_agent(agent, conv1):
        first = await tool.execute({"path": str(file)})
        assert first.code == "ok"
    del conv1
    gc.collect()

    reused = None
    allocated = []
    for _ in range(128):
        candidate = Conversation()
        if id(candidate) == old_id:
            reused = candidate
            break
        allocated.append(candidate)
    target = reused or Conversation()
    with active_agent(agent, target):
        second = await tool.execute({"path": str(file)})
        assert second.code == "ok"
        assert "line 1" in second.content
