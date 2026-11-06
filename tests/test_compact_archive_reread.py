"""归档回读不再二次归档：长链任务里这条循环会把上下文自己喂满。"""
import pytest
from codepulse.compact import new_session_runtime
from codepulse.compact.layer1 import ARCHIVE_REREAD_LIMIT, offload_and_snip
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock


def _read_round(tool_id: str, path, content: str) -> list[Message]:
    return [Message('assistant', '', tool_uses=[ToolUseBlock(tool_id, 'read', {'path': str(path)})]),
            Message('user', '', tool_results=[ToolResultBlock(tool_id, content)])]


@pytest.mark.parametrize('relative', [False, True])
def test_reading_own_archive_does_not_create_another_archive(tmp_path, relative):
    runtime = new_session_runtime(tmp_path)
    archive = runtime.tool_results_dir / 'orig'
    big = 'row\n' * 20_000
    archive.write_text(big, encoding='utf-8')

    path = archive.relative_to(tmp_path) if relative else archive
    prepared, spilled = offload_and_snip(_read_round('r1', path, big), runtime)

    text = prepared[1].tool_results[0].content
    assert spilled == 1
    assert '不再生成新的归档副本' in text
    assert len(text) < len(big)
    # 只保留原始那一份归档，没有出现"归档的归档"
    assert [item.name for item in runtime.tool_results_dir.iterdir()] == ['orig']


def test_repeated_archive_reads_stop_returning_content(tmp_path):
    runtime = new_session_runtime(tmp_path)
    archive = runtime.tool_results_dir / 'orig'
    big = 'row\n' * 20_000
    archive.write_text(big, encoding='utf-8')

    messages = []
    for index in range(ARCHIVE_REREAD_LIMIT):
        messages.extend(_read_round(f'r{index}', archive, big))

    prepared, spilled = offload_and_snip(messages, runtime)

    bodies = [block.content for message in prepared for block in message.tool_results]
    assert spilled == len(bodies) == ARCHIVE_REREAD_LIMIT
    assert all('不再生成新的归档副本' in body for body in bodies[:ARCHIVE_REREAD_LIMIT - 1])
    # 达到阈值后只回指针：正文不再跟着历史一起增长
    assert '已停止回传正文' in bodies[-1]
    assert len(bodies[-1]) < 400


@pytest.mark.parametrize('relative', [False, True])
def test_reading_an_ordinary_large_file_still_spills_to_disk(tmp_path, relative):
    runtime = new_session_runtime(tmp_path)
    source = tmp_path / 'data.csv'
    big = 'a,b\n' * 40_000
    source.write_text(big, encoding='utf-8')

    path = source.relative_to(tmp_path) if relative else source
    prepared, spilled = offload_and_snip(_read_round('r1', path, big), runtime)

    text = prepared[1].tool_results[0].content
    assert spilled == 1
    assert '完整内容已保存到：' in text
    assert any(item.name.startswith('r1') for item in runtime.tool_results_dir.iterdir())
