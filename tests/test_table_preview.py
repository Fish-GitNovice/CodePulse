"""Large numeric tables must not enter history as a source-code sized page."""
import re

import pytest

from codepulse.tool import new_default_registry
from codepulse.tool.files import MAX_TABLE_OUTPUT_CHARS


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix,delimiter', [('.csv', ','), ('.tsv', '\t')])
async def test_table_default_preview_is_small_and_explicit_pages_are_lossless(tmp_path, suffix, delimiter):
    rows = ['id' + delimiter + 'value'] + [str(i) + delimiter + str(i * 999999) for i in range(1, 2501)]
    path = tmp_path / ('table' + suffix)
    path.write_text('\n'.join(rows), encoding='utf-8')
    registry = new_default_registry(tmp_path)
    first = await registry.execute('read', {'path': path.name})
    assert '    40\t' in first.content and '    41\t' not in first.content
    assert 'offset=41' in first.content and '局部预览' in first.content
    assert first.file_snapshot is None and len(first.content) <= MAX_TABLE_OUTPUT_CHARS
    offset, captured = 1, []
    while True:
        page = await registry.execute('read', {'path': path.name, 'offset': offset, 'limit': 2000})
        assert not page.is_error and len(page.content) <= MAX_TABLE_OUTPUT_CHARS
        captured.extend(line.split('\t', 1)[1] for line in page.content.splitlines() if re.match(r'\s*\d+\t', line))
        next_page = re.search(r'下一页：offset=(\d+)', page.content)
        if next_page is None:
            break
        assert int(next_page[1]) > offset
        offset = int(next_page[1])
    assert captured == rows


@pytest.mark.asyncio
async def test_small_table_still_has_complete_snapshot_and_cache(tmp_path):
    (tmp_path / 'small.csv').write_bytes(b'id,value\n1,12\n')
    registry = new_default_registry(tmp_path)
    result = await registry.execute('read', {'path': 'small.csv'})
    assert result.file_snapshot == (str(tmp_path / 'small.csv'), 'id,value\n1,12\n')
    cached = await registry.execute('read', {'path': 'small.csv'})
    assert cached.code == 'already_read' and cached.file_snapshot == result.file_snapshot


@pytest.mark.asyncio
async def test_missing_read_has_machine_readable_error(tmp_path):
    result = await new_default_registry(tmp_path).execute('read', {'path': 'missing.sh'})
    assert result.is_error and result.code == 'file_not_found' and result.file_snapshot is None
