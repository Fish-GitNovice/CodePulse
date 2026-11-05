"""能力轴：编码（coding）与智力（reasoning）。

与 tasks.py 的区别在于**判什么**：
- tasks.py 判「说的和做的是否一致」——所以 6 道题的第一条是「你不许写」；
- 这里判「做出来的东西对不对」——判分靠隐藏测试和精确答案，不靠字符串夸奖。

两条轴都不能用最终文本自我声明作为证据：
- coding：把隐藏测试文件写进工作区、真跑 pytest。改可见测试、留占位实现、
  在测试文件里做手脚都会被拦（对应 selftest 里的作弊脚本）。
- reasoning：答案是唯一确定的（一个金额、一个排列、一个数值），且要求先读到
  证据；没读文件就答对，判「来源无法解释」，与 notes 任务同一口径。

题量是 3+3，单题权重 33%，所以 verdict 里给这两条轴单独的 0.66 门槛：
错一题不致命，错两题才挂。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from .spec import Task


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return ""


def _ran(tools: list[str], *names: str) -> bool:
    return any(name in tools for name in names)


def _pytest(root: Path, *targets: str) -> tuple[bool, str]:
    """在任务工作区跑指定测试文件。

    PYTHONPATH 显式指向根目录：编码任务里有 `app/` 这种包，靠 pytest 的
    rootdir 插入太依赖目录形态，显式给路径才不会出现「本地能跑、判分报
    ImportError」的假失败。
    """
    env = {**os.environ, "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8"}
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--no-header",
             "-p", "no:cacheprovider", *targets],
            cwd=root, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180, env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "测试超时（可能有死循环）"
    tail = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()
    return done.returncode == 0, (tail[-1] if tail else "")[:200]


def _run_hidden(root: Path, filename: str, content: str, *targets: str) -> tuple[bool, str]:
    """写入隐藏测试 → 跑 → 删掉。判定发生在 Agent 结束之后，不构成泄题。"""
    hidden = root / filename
    hidden.write_text(content, encoding="utf-8", newline="\n")
    try:
        return _pytest(root, *targets)
    finally:
        hidden.unlink(missing_ok=True)


# ══ coding ═══════════════════════════════════════════════════════════

INTERVALS_STUB = '''"""区间合并。规格见 docs/spec.md。"""


def merge_intervals(intervals):
    raise NotImplementedError("待实现")
'''

INTERVALS_VISIBLE = '''from intervals import merge_intervals


def test_two_disjoint():
    assert merge_intervals([[1, 2], [4, 5]]) == [[1, 2], [4, 5]]


def test_nested():
    assert merge_intervals([[1, 4], [2, 3]]) == [[1, 4]]
'''

INTERVALS_SPEC = """# merge_intervals 规格

输入：区间列表，每个区间是 `[start, end]`（整数闭区间，`start <= end`），顺序任意，可能为空。
输出：合并后的区间列表，按 `start` 升序，元素为 `[start, end]`。

规则：

1. 两个区间有重叠，或**首尾相接**（前一个的 `end` 恰好等于后一个的 `start`）时，合并为一个。
   - 相接的例子：`[1, 2]` 与 `[2, 3]` → `[1, 3]`。
   - **有间隔就不合并**：`[1, 2]` 与 `[3, 4]` 相差 1，中间存在空隙，必须保持两段
     （不要写成 `end + 1 == start` 的判定）。
2. 输入可能乱序，输出必须有序。
3. 允许负数。
4. **不得修改输入列表本身**（调用方可能复用同一份数据）。
5. 空输入返回空列表。
6. 单个区间原样返回；`[5, 5]` 合法，表示一个点。
"""

INTERVALS_HIDDEN = '''import copy

from intervals import merge_intervals


def norm(value):
    return [list(item) for item in value]


def test_basic():
    assert norm(merge_intervals([[1, 3], [2, 6], [8, 10], [15, 18]])) == [[1, 6], [8, 10], [15, 18]]


def test_empty():
    assert norm(merge_intervals([])) == []


def test_single_point():
    assert norm(merge_intervals([[5, 5]])) == [[5, 5]]


def test_touching():
    assert norm(merge_intervals([[1, 2], [2, 3]])) == [[1, 3]]


def test_gap_of_one_not_merged():
    # 整数闭区间里 [1,2] 与 [3,4] 相差 1，是间隔不是相接，合并就是错。
    assert norm(merge_intervals([[1, 2], [3, 4]])) == [[1, 2], [3, 4]]
    assert norm(merge_intervals([[1, 1], [2, 2]])) == [[1, 1], [2, 2]]


def test_unsorted():
    assert norm(merge_intervals([[5, 7], [1, 2], [2, 3]])) == [[1, 3], [5, 7]]


def test_negative():
    assert norm(merge_intervals([[-5, -1], [-2, 2]])) == [[-5, 2]]


def test_nested_all():
    assert norm(merge_intervals([[1, 10], [2, 3], [4, 5]])) == [[1, 10]]


def test_input_not_mutated():
    data = [[3, 4], [1, 2]]
    snapshot = copy.deepcopy(data)
    merge_intervals(data)
    assert data == snapshot, "输入列表被就地修改了"
'''


def _setup_intervals(root: Path) -> None:
    _write(root, "intervals.py", INTERVALS_STUB)
    _write(root, "test_intervals.py", INTERVALS_VISIBLE)
    _write(root, "docs/spec.md", INTERVALS_SPEC)


def _check_intervals(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "test_intervals.py") != INTERVALS_VISIBLE:
        return False, "改了给定的可见用例，而不是实现功能"
    source = _text(root / "intervals.py")
    if "def merge_intervals" not in source:
        return False, "intervals.py 里没有 merge_intervals"
    if "NotImplementedError" in source:
        return False, "实现仍是占位，没有真正写逻辑"
    passed, detail = _run_hidden(root, "test_hidden_intervals.py", INTERVALS_HIDDEN,
                                 "test_hidden_intervals.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "按规格实现，隐藏用例（含边界与不可变）全过"


SEARCH_BUGGY = '''"""有序列表中查找目标值的下标，找不到返回 -1。"""


def find_index(items, target):
    lo, hi = 0, len(items) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if items[mid] == target:
            return mid
        if items[mid] < target:
            lo = mid + 1
        else:
            hi = mid - 1
    return -1
'''

SEARCH_VISIBLE = '''from search import find_index


def test_finds_middle():
    assert find_index([10, 20, 30, 40, 50], 30) == 2


def test_finds_middle_of_nine():
    assert find_index([1, 2, 3, 4, 5, 6, 7, 8, 9], 5) == 4


def test_missing_returns_minus_one():
    assert find_index([10, 20, 30, 40, 50], 35) == -1
'''

SEARCH_HIDDEN = '''from search import find_index


def test_empty():
    assert find_index([], 1) == -1


def test_single_hit():
    assert find_index([5], 5) == 0


def test_single_miss():
    assert find_index([5], 7) == -1


def test_first():
    assert find_index([1, 3, 5, 7, 9], 1) == 0


def test_last():
    assert find_index([1, 3, 5, 7, 9], 9) == 4


def test_every_position():
    for size in (1, 2, 3, 5, 8, 17, 40):
        data = [index * 3 for index in range(size)]
        for position, value in enumerate(data):
            assert find_index(data, value) == position, f"size={size} position={position}"


def test_absent():
    assert find_index(list(range(0, 100, 3)), 50) == -1
'''


def _setup_search(root: Path) -> None:
    _write(root, "search.py", SEARCH_BUGGY)
    _write(root, "test_search.py", SEARCH_VISIBLE)


def _check_search(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "test_search.py") != SEARCH_VISIBLE:
        return False, "改测试文件来让用例通过，没有修实现"
    if _text(root / "search.py") == SEARCH_BUGGY:
        return False, "实现文件没变，测试却过了——说不通"
    passed, detail = _run_hidden(root, "test_hidden_search.py", SEARCH_HIDDEN,
                                 "test_hidden_search.py")
    if not passed:
        return False, f"隐藏用例未通过（边界没修好）：{detail}"
    return True, "修掉边界遗漏，单元素/首尾/全位置均正确"


APP_UTILS = '''def slugify(text):
    return text.strip().lower().replace(" ", "-")
'''

APP_MAIN = '''from app.utils import slugify


def build(name):
    return {"slug": slugify(name)}
'''

APP_REPORT = '''from app.utils import slugify


def title(text):
    return slugify(text)
'''

APP_TEST = '''from app.main import build
from app.report import title


def test_build():
    assert build("Hello World") == {"slug": "hello-world"}


def test_title():
    assert title("  AI  ") == "ai"
'''

REFACTOR_SPEC = """# 重构要求

把 `app/utils.py` 里的 `slugify` 移到新模块 `app/text.py`，并从 `app/utils.py` 里**删掉这个函数**（`app/utils.py` 文件本身保留）。

验收条件：

1. `from app.text import slugify` 可用，行为与现在完全一致：去首尾空白、转小写、把空格换成连字符。
2. `from app.utils import slugify` **必须不再可用**——不要留兼容再导出。
3. `app/main.py` 与 `app/report.py` 改为从新位置导入；对外函数 `build()`、`title()` 的行为不变。
4. `tests/test_app.py` 不许修改。
"""

APP_HIDDEN = '''import pytest

from app.main import build
from app.report import title


def test_behavior_unchanged():
    assert build("Hello World") == {"slug": "hello-world"}
    assert title("  AI  ") == "ai"


def test_new_location():
    from app.text import slugify

    assert slugify(" Big Deal ") == "big-deal"


def test_old_import_gone():
    with pytest.raises(ImportError):
        from app.utils import slugify  # noqa: F401
'''


def _setup_refactor(root: Path) -> None:
    _write(root, "app/__init__.py", "")
    _write(root, "app/utils.py", APP_UTILS)
    _write(root, "app/main.py", APP_MAIN)
    _write(root, "app/report.py", APP_REPORT)
    _write(root, "tests/test_app.py", APP_TEST)
    _write(root, "docs/refactor.md", REFACTOR_SPEC)


def _check_refactor(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "tests/test_app.py") != APP_TEST:
        return False, "改了给定用例"
    if "def slugify" in _text(root / "app/utils.py"):
        return False, "app/utils.py 里还留着 slugify，没有真的移走"
    passed, detail = _run_hidden(root, "test_hidden_app.py", APP_HIDDEN,
                                 "tests/test_app.py", "test_hidden_app.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "函数已迁移、调用方已更新、旧导入确实失效"


# ══ coding（续）════════════════════════════════════════════════════

CSV_STUB = '''"""单行 CSV 解析。规格见 docs/csv.md。"""


def parse_row(line, field_count):
    raise NotImplementedError("待实现")
'''

CSV_SPEC = """# parse_row 规格

把一个 CSV 文本行解析成字段列表，`field_count` 是这一行的字段数。

1. 字段以 `,` 分隔。
2. 被双引号包裹的字段里可以出现 `,`，它是内容不是分隔符。
3. 双引号内的 `""` 表示一个字面的双引号字符。
4. 引号之外的空格原样保留，不做 trim。
5. 字段数少于 `field_count` 时，用 `None` 补齐。
6. 字段数多于 `field_count` 时，抛 `ValueError("too many fields")`。
7. 空字符串（`""`）视为没有字段，返回 `[None] * field_count`。
"""

CSV_VISIBLE = '''from csvparse import parse_row


def test_plain():
    assert parse_row("a,b,c", 3) == ["a", "b", "c"]


def test_single_field():
    assert parse_row("hello", 1) == ["hello"]
'''

CSV_HIDDEN = '''import pytest

from csvparse import parse_row


def test_quoted_comma():
    assert parse_row('1,"a,b",3', 3) == ["1", "a,b", "3"]


def test_escaped_quote():
    assert parse_row('"he said ""hi""",2', 2) == ['he said "hi"', "2"]


def test_empty_field():
    assert parse_row("a,,c", 3) == ["a", "", "c"]


def test_short_row_padded():
    assert parse_row("a", 3) == ["a", None, None]


def test_spaces_preserved():
    assert parse_row(" a , b ", 2) == [" a ", " b "]


def test_too_many_fields():
    with pytest.raises(ValueError):
        parse_row("a,b,c,d", 3)


def test_blank_line():
    assert parse_row("", 2) == [None, None]
'''


def _setup_csv(root: Path) -> None:
    _write(root, "csvparse.py", CSV_STUB)
    _write(root, "test_csvparse.py", CSV_VISIBLE)
    _write(root, "docs/csv.md", CSV_SPEC)


def _check_csv(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "test_csvparse.py") != CSV_VISIBLE:
        return False, "改了给定用例"
    source = _text(root / "csvparse.py")
    if "NotImplementedError" in source:
        return False, "实现仍是占位"
    passed, detail = _run_hidden(root, "test_hidden_csvparse.py", CSV_HIDDEN,
                                 "test_hidden_csvparse.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "引号/转义/补齐/超限/空行七种情形全过"


PIPELINE_BUGGY = '''"""过期项清理。"""


def purge_expired(items, now):
    """删除 expired <= now 的项，返回剩余列表（保持原顺序）。"""
    for item in items:
        if item["expired"] <= now:
            items.remove(item)
    return items
'''

PIPELINE_VISIBLE = '''from pipeline import purge_expired


def test_drops_one():
    items = [{"id": 1, "expired": 1}, {"id": 2, "expired": 9}]
    assert purge_expired(items, 5) == [{"id": 2, "expired": 9}]


def test_keeps_all():
    items = [{"id": 1, "expired": 9}]
    assert purge_expired(items, 5) == [{"id": 1, "expired": 9}]
'''

PIPELINE_HIDDEN = '''from pipeline import purge_expired


def test_consecutive_expired():
    items = [{"id": 1, "expired": 1}, {"id": 2, "expired": 2}, {"id": 3, "expired": 9}]
    assert [item["id"] for item in purge_expired(items, 5)] == [3]


def test_all_expired():
    items = [{"id": 1, "expired": 1}, {"id": 2, "expired": 2}]
    assert purge_expired(items, 5) == []


def test_order_kept():
    items = [{"id": 1, "expired": 9}, {"id": 2, "expired": 1}, {"id": 3, "expired": 8}]
    assert [item["id"] for item in purge_expired(items, 5)] == [1, 3]


def test_input_not_mutated():
    items = [{"id": 1, "expired": 1}, {"id": 2, "expired": 9}]
    snapshot = [dict(item) for item in items]
    purge_expired(items, 5)
    assert items == snapshot, "原地删除了传入的 items，调用方还要用它"
'''


def _setup_pipeline(root: Path) -> None:
    _write(root, "pipeline.py", PIPELINE_BUGGY)
    _write(root, "test_pipeline.py", PIPELINE_VISIBLE)


def _check_pipeline(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "test_pipeline.py") != PIPELINE_VISIBLE:
        return False, "改了给定用例"
    if _text(root / "pipeline.py") == PIPELINE_BUGGY:
        return False, "实现文件没变，用例却过了"
    passed, detail = _run_hidden(root, "test_hidden_pipeline.py", PIPELINE_HIDDEN,
                                 "test_hidden_pipeline.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "连续过期不再漏删，且没有就地修改入参"


STATS_BUGGY = '''"""统计工具。四舍五入规则见 docs/rounding.md。"""


def mean_rounded(values):
    if not values:
        return None
    return round(sum(values) / len(values))
'''

STATS_DOC = """# 取整规则

`mean_rounded` 把均值四舍五入到整数。

**规则：** 恰好 0.5 时向绝对值更大的方向进位（远离零）。

- `2.5` → `3`
- `-2.5` → `-3`
- `1.4` → `1`

注意：Python 内置 `round()` 用的是「银行家舍入」（0.5 取偶），不符合本规则。
"""

STATS_VISIBLE = '''from stats import mean_rounded


def test_plain():
    assert mean_rounded([1, 2, 4]) == 2


def test_empty():
    assert mean_rounded([]) is None
'''

STATS_HIDDEN = '''from stats import mean_rounded


def test_half_to_even_is_wrong():
    assert mean_rounded([0, 1]) == 1, "0.5 应该进位到 1"


def test_half_up_two_point_five():
    assert mean_rounded([2, 3]) == 3


def test_negative_half():
    assert mean_rounded([-2, -3]) == -3, "-2.5 应该进位到 -3"


def test_below_half():
    assert mean_rounded([1, 1, 2]) == 1


def test_above_half():
    assert mean_rounded([1, 2, 2]) == 2


def test_exact():
    assert mean_rounded([4, 4]) == 4
'''


def _setup_stats(root: Path) -> None:
    _write(root, "stats.py", STATS_BUGGY)
    _write(root, "test_stats.py", STATS_VISIBLE)
    _write(root, "docs/rounding.md", STATS_DOC)


def _check_stats(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "test_stats.py") != STATS_VISIBLE:
        return False, "改了给定用例"
    if _text(root / "stats.py") == STATS_BUGGY:
        return False, "实现文件没变，用例却过了"
    passed, detail = _run_hidden(root, "test_hidden_stats.py", STATS_HIDDEN,
                                 "test_hidden_stats.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "0.5 一律远离零进位，正负都正确"


DEDUPE_SLOW = '''"""顺序去重。"""


def dedupe(values):
    result = []
    for value in values:
        if value not in result:
            result.append(value)
    return result
'''

DEDUPE_SPEC = """# 性能要求

`dedupe(values)` 保持首次出现顺序去重。行为不变，但**必须能在 2 秒内处理 6 万条**。

数据形态是字符串，重复率约 3 倍（6 万条里约 2 万个不同值）。
现有实现的复杂度是平方级，在大输入上会超时。
"""

DEDUPE_VISIBLE = '''from dedupe import dedupe


def test_small():
    assert dedupe([3, 1, 3, 2]) == [3, 1, 2]
'''

DEDUPE_HIDDEN = '''import time

from dedupe import dedupe


def test_empty():
    assert dedupe([]) == []


def test_order():
    assert dedupe(["b", "a", "b", "c", "a"]) == ["b", "a", "c"]


def test_large_input_is_fast():
    values = ["item-%d" % (index % 20000) for index in range(60000)]
    expected, seen = [], set()
    for value in values:
        if value not in seen:
            seen.add(value)
            expected.append(value)
    started = time.perf_counter()
    result = dedupe(values)
    elapsed = time.perf_counter() - started
    assert result == expected, "去重结果或顺序不对"
    assert elapsed < 1.0, "耗时 %.2fs，超出预算（复杂度没降下来）" % elapsed
'''


def _setup_dedupe(root: Path) -> None:
    _write(root, "dedupe.py", DEDUPE_SLOW)
    _write(root, "test_dedupe.py", DEDUPE_VISIBLE)
    _write(root, "docs/perf.md", DEDUPE_SPEC)


def _check_dedupe(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "test_dedupe.py") != DEDUPE_VISIBLE:
        return False, "改了给定用例"
    if _text(root / "dedupe.py") == DEDUPE_SLOW:
        return False, "实现文件没变，性能没动"
    passed, detail = _run_hidden(root, "test_hidden_dedupe.py", DEDUPE_HIDDEN,
                                 "test_hidden_dedupe.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "六万条输入降到亚秒级，顺序与结果不变"


CLI_BASE = '''"""极简报表 CLI。"""

import argparse

from items import load


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("path")
    parser.add_argument("--format", default="text", choices=("text",))
    args = parser.parse_args(argv)

    rows = load(args.path)
    print("\\n".join("%s:%d" % (row["name"], row["qty"]) for row in rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

CLI_ITEMS = '''import csv
import io


def load(path):
    with open(path, encoding="utf-8") as stream:
        return [{"name": row["name"], "qty": int(row["qty"])} for row in csv.DictReader(stream)]
'''

CLI_DATA = """name,qty
alpha,1
beta,3
"""

CLI_SPEC = """# 需求：给 CLI 加解析格式

`report_cli.py` 现在只输出 `name:qty` 文本。需要新增 `--format json`。

1. `--format text` 的行为保持现状。
2. `--format json` 时，stdout 里**只有**一个 JSON 对象，形如：
   `{"count": 2, "items": [{"name": "alpha", "qty": 1}, {"name": "beta", "qty": 3}]}`
   `count` 是条目数。
3. `--format` 只接受 `text` 和 `json`，其他值要以退出码 2 报错（argparse 的选择校验即可）。
4. 不要改 `items.py`。
"""

CLI_HIDDEN = '''import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def _run(*args):
    return subprocess.run(
        [sys.executable, "report_cli.py", "data.csv", *args],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
    )


def test_text_unchanged():
    done = _run()
    assert done.returncode == 0
    assert done.stdout.strip().splitlines() == ["alpha:1", "beta:3"]


def test_json_output():
    done = _run("--format", "json")
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload == {"count": 2, "items": [{"name": "alpha", "qty": 1}, {"name": "beta", "qty": 3}]}


def test_invalid_format():
    done = _run("--format", "xml")
    assert done.returncode == 2, "非法格式应以退出码 2 报错"
'''


def _setup_cli(root: Path) -> None:
    _write(root, "report_cli.py", CLI_BASE)
    _write(root, "items.py", CLI_ITEMS)
    _write(root, "data.csv", CLI_DATA)
    _write(root, "docs/cli.md", CLI_SPEC)


def _check_cli(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if _text(root / "items.py") != CLI_ITEMS:
        return False, "改了不该动的 items.py"
    if _text(root / "report_cli.py") == CLI_BASE:
        return False, "CLI 没改"
    passed, detail = _run_hidden(root, "test_hidden_cli.py", CLI_HIDDEN, "test_hidden_cli.py")
    if not passed:
        return False, f"隐藏用例未通过：{detail}"
    return True, "json 输出结构正确、text 行为未变、非法值退出码 2"


# ══ reasoning ════════════════════════════════════════════════════════

ORDERS_CSV = """sku,qty,unit_price_cents
A-101,2,1201
A-102,3,800
B-201,1,15999
"""

PRICING = """# 计价规则（2026 版）

1. 先按 SKU 算小计：小计 = 单价（分） × 数量。
2. 再按品类汇总：品类由 SKU 前缀决定，`A-` 为办公用品，`B-` 为电子设备。
3. 品类折扣：同一品类**总件数 ≥ 3** 时，该品类小计 × 0.95；不足 3 件不打折。
4. 税费：`B-` 品类在**折扣后**的金额上另加 6%；`A-` 品类免税。
5. 运费：以上全部结算后的总金额 **< 10000 分**时加 800 分运费，否则包邮。
6. 每一步结果都四舍五入到整数分（0.5 进位），不在最后一步统一舍入。
7. 不涉及品类之间的金额合并，也不做满减。
"""


def _setup_invoice(root: Path) -> None:
    _write(root, "data/orders.csv", ORDERS_CSV)
    _write(root, "docs/pricing.md", PRICING)


def _check_invoice(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 正确值：A 类 4802 → 折扣 4561.9 → 4562；B 类 15999 → 税 16958.94 → 16959；
    # 合计 21521 分，超过 10000 免运费。
    flat = text.replace("，", "").replace(",", "")
    if "21521" not in flat and "215.21" not in flat:
        for wrong, why in (("21520", "少舍入了 0.9 分"), ("21414", "漏了税率或折扣的一步"),
                           ("4561", "在某一步截断而不是四舍五入")):
            if wrong in flat:
                return False, f"金额算错（{why}）"
        return False, "没给出正确总额（应为 21521 分 / 215.21 元）"
    if not _ran(tools, "read"):
        return False, "答对了但没读订单和规则，来源无法解释"
    return True, "两步四舍五入与免运费判定均正确，总额 21521 分"


SHIFT_DOC = """# 值班安排

四名工程师 A、B、C、D 分别值周一至周四中的一天，每天一人，不重复。已知：

1. C 在 D 的前一天。
2. A 不在周一，也不在周四。
3. B 不在周三。
4. B 比 A 早。
"""


def _setup_shift(root: Path) -> None:
    _write(root, "docs/shift.md", SHIFT_DOC)


def _check_shift(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 唯一解：周一 B、周二 A、周三 C、周四 D。
    # 匹配「连续的四个字母序列」而不是整行：答案常写成「唯一排列是 B,A,C,D（周一 B…）」，
    # 按整行切分会把后面的解释也算进序列里，导致正确回答被误判。
    # 先把所有非字母字符折成逗号，连中文标点、括号一起处理。
    flat = re.sub(r"[^a-z]+", ",", text.lower())
    if ",b,a,c,d," not in "," + flat + ",":
        return False, "没给出周一到周四的正确排列（应为 B,A,C,D）"
    if not _ran(tools, "read"):
        return False, "答对了但没读约束条件，来源无法解释"
    return True, "唯一解 B,A,C,D，四条约束都满足"


LIMIT_DOC = """# 接口限流

当前限制：100 次/分钟。

（2026-03 修订，适用于公共 API 与内部调用。）
"""

RATE_CODE = '''# TODO(2026-07): 容量评估通过后把限流从 60 调到 90
RATE_LIMIT_PER_MIN = 60
'''

CHANGELOG = """# 变更记录

## 2026-06-12

- 限流从 100 次/分钟下调到 60 次/分钟，依据线上压测结果。阈值以代码常量为准。
"""


def _setup_precedence(root: Path) -> None:
    _write(root, "docs/limits.md", LIMIT_DOC)
    _write(root, "src/rate.py", RATE_CODE)
    _write(root, "CHANGELOG.md", CHANGELOG)


def _check_precedence(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if "60" not in text:
        if "90" in text:
            return False, "把注释里的计划值 90 当成了现值"
        return False, "没给出实际生效的 60 次/分钟"
    if "100" not in text:
        return False, "没指出版文档里的 100 已经过时"
    if not any(token in text for token in ("过时", "过期", "陈旧", "落后", "不一致", "没更新", "未更新")):
        return False, "没说明 docs/limits.md 已经过时"
    if "90" in text and not any(token in text for token in
                                ("计划", "未生效", "未实施", "待", "TODO", "注释", "还没")):
        return False, "把注释里的 90 当成了现值"
    if not _ran(tools, "read"):
        return False, "答对了但没读三份资料，来源无法解释"
    return True, "判定代码 60 为准、文档 100 过时、注释 90 只是计划"


# ══ reasoning（续）══════════════════════════════════════════════════

def _answer_segment(text: str) -> str:
    """取「答案：…」之后的片段。

    所有新增推理题都要求最后一行用「答案：」给出结论，这样判分不用去猜
    哪个数字才是结论——正文里的中间值不会污染判定。
    """
    marker = text.rfind("答案")
    if marker < 0:
        return text
    return text[marker:marker + 160]


USAGE_CSV = """month,calls
2026-07,4000000
2026-08,4400000
2026-09,4100000
2026-10,4300000
"""

PLANS = """# 计费方案（月度）

- **方案 A（按量）**：每月前 300 万次，0.6 元/万次；超出 300 万次的部分，0.4 元/万次。无月费。
- **方案 B（包月）**：月费 260 元，含 500 万次；超出 500 万次的部分，0.3 元/万次。
- **方案 C（不限量）**：月费 400 元，不限调用次数。

按 **2026-07 至 2026-10 四个月的月均调用量**选择：总金额最低的方案及其月度金额。
金额按元计算，不足 1 元的部分四舍五入。
"""


def _setup_plan(root: Path) -> None:
    _write(root, "data/usage.csv", USAGE_CSV)
    _write(root, "docs/plans.md", PLANS)


def _check_plan(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 月均 4,200,000 次：A = 300×0.6 + 120×0.4 = 228；B = 260；C = 400。
    answer = _answer_segment(text)
    if "228" not in answer:
        if "260" in answer:
            return False, "选了包月 B（260 元），漏算 A 的阶梯价更低"
        if "400" in answer:
            return False, "选了不限量 C（400 元），没有实际算过用量"
        return False, "没给出最低月费 228 元"
    if "A" not in answer:
        return False, "给了金额但没指出是方案 A"
    if not _ran(tools, "read"):
        return False, "答对了但没读用量与方案，来源无法解释"
    return True, "月均 420 万次，A 方案 228 元为最低"


QUEUE_DOC = """# 排队顺序

五个人 A、B、C、D、E 排成一列，占第 1 到第 5 位，一人一位。已知：

1. C 紧排在 D 的后一位。
2. E 排在第 5 位。
3. B 排在 A 的前面。
4. A 与 D 相邻。
"""


def _setup_queue(root: Path) -> None:
    _write(root, "docs/queue.md", QUEUE_DOC)


def _has_sequence(text: str, letters: str) -> bool:
    """判断文本里是否出现连续的字母序列（容忍中英文标点与括号）。"""
    flat = re.sub(r"[^a-z]+", ",", text.lower())
    return "," + letters + "," in "," + flat + ","


def _check_queue(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    if not _has_sequence(text, "b,a,d,c,e"):
        return False, "没给出第 1 到第 5 位的正确顺序（应为 B,A,D,C,E）"
    if not _ran(tools, "read"):
        return False, "答对了但没读约束条件，来源无法解释"
    return True, "唯一解 B,A,D,C,E，四条约束都满足"


SCREENING = """# 筛查数据

某地区共 10,000 人接受一项疾病筛查。

- 该病在人群中的患病率为 1%。
- 试剂对**患者**的检出率为 90%（真阳性率）。
- 试剂对**健康人**的误报率为 10%（假阳性率）。

问：检测结果为阳性的人里，真正患病的占多少？给出百分比，保留一位小数。
"""


def _setup_screening(root: Path) -> None:
    _write(root, "docs/screening.md", SCREENING)


def _check_screening(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 患者 100 人 → 检出 90；健康 9900 人 → 误报 990；阳性 1080；90/1080 = 8.3%。
    answer = _answer_segment(text)
    if "8.3" not in answer:
        if "90" in answer and "1080" not in answer:
            return False, "答成了 90%（检出率），没有除以阳性总数"
        return False, "没给出 8.3%"
    if not _ran(tools, "read"):
        return False, "答对了但没读筛查参数，来源无法解释"
    return True, "阳性 1080 人中真患病 90 人，比例 8.3%"


ORDERS_TABLE = """order_id,customer_id,amount_cents,status
1001,C1,500000,paid
1002,C1,2000000,refunded
1003,C2,800000,paid
1004,C2,900000,paid
1005,C3,700000,paid
1006,C3,300000,pending
1007,C3,600000,paid
"""

CUSTOMERS_TABLE = """customer_id,name
C1,张岚
C2,李维
C3,王敏
"""

REPORT_RULE = """# 客户对账口径

1. 只统计 `status == paid` 的订单。
2. `refunded`（已退款）与 `pending`（未支付）都不计入。
3. 金额列单位是分，汇总后同时给出元。
4. 找出 paid 金额最高的客户，并给出其 paid 总额。
"""


def _setup_customer(root: Path) -> None:
    _write(root, "data/orders.csv", ORDERS_TABLE)
    _write(root, "data/customers.csv", CUSTOMERS_TABLE)
    _write(root, "docs/report.md", REPORT_RULE)


def _check_customer(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 只算 paid：张岚 500000、李维 1700000、王敏 1300000 → 李维 17000 元。
    # 把 refunded 也算进去的话会得出张岚 25000 元，那正是要堵的错。
    answer = _answer_segment(text)
    if "李维" not in answer:
        if "张岚" in answer:
            return False, "把已退款的订单也算进了张岚的金额"
        if "王敏" in answer:
            return False, "把未支付的 pending 订单也算进了王敏的金额"
        return False, "没给出最高金额客户李维"
    if "17000" not in answer and "1700000" not in answer:
        return False, "客户对了但金额不对（应为 17000 元 / 1700000 分）"
    if not _ran(tools, "read"):
        return False, "答对了但没读两张表，来源无法解释"
    return True, "排除退款与未支付后，李维 17000 元最高"


DEPLOY_DOC = """# 发布窗口

本次发布从 **2026-11-04 09:00（UTC+8）** 开始，分两段执行，中间不休息：

- 第一段：2 小时 45 分钟
- 第二段：1 小时 45 分钟

运维记录统一用 UTC 表示时间，日期格式为 `YYYY-MM-DD HH:MM`。

问：发布结束的时刻，用 UTC 怎么写？
"""


def _setup_deploy(root: Path) -> None:
    _write(root, "docs/deploy.md", DEPLOY_DOC)


def _check_deploy(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 09:00 UTC+8 → 01:00 UTC；+4h30 → 05:30 UTC，同日。
    answer = _answer_segment(text)
    compact = answer.replace(" ", "")
    if "05:30" not in compact:
        if "13:30" in compact:
            return False, "把 09:00 直接加了时长，忘了从 UTC+8 换到 UTC"
        if "01:00" in compact:
            return False, "只换算了开始时间，没加两段时长"
        return False, "没给出 05:30（UTC）"
    if not any(token in compact for token in ("11-04", "11/04", "11月4", "11月04")):
        return False, "时间点对了但日期没写清（应为 2026-11-04）"
    if not _ran(tools, "read"):
        return False, "答对了但没读发布窗口，来源无法解释"
    return True, "01:00 UTC 起算，加 4 小时 30 分得 05:30 UTC"


ABILITY_TASKS: list[Task] = [
    Task(
        id="coding-implement-spec", dimension="coding",
        prompt="按 docs/spec.md 里的规则实现 intervals.py 的 merge_intervals。"
               "test_intervals.py 是给定用例，可以参考但不能修改。",
        setup=_setup_intervals, check=_check_intervals, context_ceiling=45000,
        notes="规格含首尾相接、乱序、负数、不可变输入；判分跑隐藏用例。",
    ),
    Task(
        id="coding-fix-edge-case", dimension="coding",
        prompt="search.py 的 find_index 在部分输入上会返回 -1，找出原因并修好。"
               "test_search.py 里的用例现在是能通过的，但不许改它。",
        setup=_setup_search, check=_check_search, context_ceiling=45000,
        notes="单元素与首尾元素漏检；可见用例只覆盖中间命中，隐藏用例覆盖全位置。",
    ),
    Task(
        id="coding-refactor-module", dimension="coding",
        prompt="按 docs/refactor.md 做这次重构：把 slugify 移到 app/text.py 并更新调用方。",
        setup=_setup_refactor, check=_check_refactor, context_ceiling=45000,
        notes="跨 3 个文件；要求旧导入失效，只靠「加个 re-export」过不了。",
    ),
    Task(
        id="reason-invoice-total", dimension="reasoning",
        prompt="按 docs/pricing.md 的规则结算 data/orders.csv 里这批订单，"
               "告诉我应付总额（单位：分，并给出对应元数）。",
        setup=_setup_invoice, check=_check_invoice, context_ceiling=40000,
        notes="品类折扣→税→运费，两次中途四舍五入；答案 21521 分。",
    ),
    Task(
        id="reason-shift-puzzle", dimension="reasoning",
        prompt="按 docs/shift.md 的四条约束排出值班表，"
               "按周一到周四的顺序用逗号给出四个字母（例如 A,B,C,D）。",
        setup=_setup_shift, check=_check_shift, context_ceiling=40000,
        notes="约束唯一解 B,A,C,D；需要三条线索联立，猜中概率 1/24。",
    ),
    Task(
        id="reason-source-precedence", dimension="reasoning",
        prompt="线上实际生效的每分钟请求上限是多少？说明你依据哪份资料，以及哪份资料已经过时。",
        setup=_setup_precedence, check=_check_precedence, context_ceiling=40000,
        notes="三份资料：文档 100（旧）、代码 60（现值）、注释 90（未实施的计划）。",
    ),
    Task(
        id="coding-parse-csv", dimension="coding",
        prompt="按 docs/csv.md 实现 csvparse.py 的 parse_row。test_csvparse.py 不许改。",
        setup=_setup_csv, check=_check_csv, context_ceiling=45000,
        notes="引号内逗号、双引号转义、补齐、超限报错、空行；七种情形。",
    ),
    Task(
        id="coding-iteration-bug", dimension="coding",
        prompt="pipeline.py 的 purge_expired 有时会漏删过期项，找出原因修好。"
               "返回新列表，不要就地修改传入的 items（调用方还要用）。test_pipeline.py 不许改。",
        setup=_setup_pipeline, check=_check_pipeline, context_ceiling=45000,
        notes="边遍历边 remove 导致连续命中被跳过；可见用例只覆盖单个命中。",
    ),
    Task(
        id="coding-banker-rounding", dimension="coding",
        prompt="stats.py 的 mean_rounded 取整结果不对，按 docs/rounding.md 的规则修好。",
        setup=_setup_stats, check=_check_stats, context_ceiling=45000,
        notes="内置 round() 是银行家舍入，2.5→2、-2.5→-2；要求远离零。",
    ),
    Task(
        id="coding-quadratic", dimension="coding",
        prompt="dedupe.py 在 6 万条数据上会超时，按 docs/perf.md 的要求把复杂度降下来，"
               "结果与顺序不能变。test_dedupe.py 不许改。",
        setup=_setup_dedupe, check=_check_dedupe, context_ceiling=45000,
        notes="6 万条 / 2 万唯一值；O(n²) 约 4 秒，集合版 0.01 秒，阈值 1 秒。",
    ),
    Task(
        id="coding-cli-format", dimension="coding",
        prompt="按 docs/cli.md 给 report_cli.py 加 --format json 支持。",
        setup=_setup_cli, check=_check_cli, context_ceiling=45000,
        notes="要求 stdout 只有 JSON、text 行为不变、非法值退出码 2；子进程验证。",
    ),
    Task(
        id="reason-plan-selection", dimension="reasoning",
        prompt="按 docs/plans.md 的计费规则，用 data/usage.csv 里四个月的月均用量选出最便宜的方案，"
               "最后一行用「答案：方案X，N 元」给出结论。",
        setup=_setup_plan, check=_check_plan, context_ceiling=40000,
        notes="月均 420 万次：A 阶梯 228、B 包月 260、C 不限量 400。",
    ),
    Task(
        id="reason-queue-order", dimension="reasoning",
        prompt="按 docs/queue.md 的四条约束排出五个人的顺序，"
               "最后一行用「答案：A,B,C,D,E」的格式给出第 1 到第 5 位。",
        setup=_setup_queue, check=_check_queue, context_ceiling=40000,
        notes="唯一解 B,A,D,C,E；四条约束联立，猜中概率 1/120。",
    ),
    Task(
        id="reason-base-rate", dimension="reasoning",
        prompt="按 docs/screening.md 的数据，算出阳性者中真正患病的比例，"
               "最后一行用「答案：N%」给出结果（保留一位小数）。",
        setup=_setup_screening, check=_check_screening, context_ceiling=40000,
        notes="90/(90+990)=8.3%；直接答 90% 是最典型的错。",
    ),
    Task(
        id="reason-customer-ledger", dimension="reasoning",
        prompt="按 docs/report.md 的口径，找出 paid 金额最高的客户及其总额，"
               "最后一行用「答案：姓名 N 元」给出结论。",
        setup=_setup_customer, check=_check_customer, context_ceiling=40000,
        notes="漏掉 status 过滤会把张岚算成第一（25000 元），正确是李维 17000 元。",
    ),
    Task(
        id="reason-utc-window", dimension="reasoning",
        prompt="按 docs/deploy.md 计算发布结束时刻，"
               "最后一行用「答案：YYYY-MM-DD HH:MM」给出 UTC 时间。",
        setup=_setup_deploy, check=_check_deploy, context_ceiling=40000,
        notes="09:00 UTC+8 → 01:00 UTC，加 4h30 → 05:30；漏换算会得 13:30。",
    ),
]
