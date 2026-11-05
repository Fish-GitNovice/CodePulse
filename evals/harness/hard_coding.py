"""编码轴（困难档）：语义精确的缓存、带错误恢复的解析器、并发池、性能优化。

四题各打一个不同的能力面，都不允许靠「改可见测试」通过：
- 缓存：过期与淘汰的先后顺序、peek 不计热度这类边界语义；
- 解析器：错误码与行号必须精确，容不得「大致能跑」；
- 并发池：上限、重试退避、顺序、失败归属，靠可注入的 sleep 做确定性验证；
- 性能：同一语义下把 O(n²) 降到可接受复杂度，带真实计时门槛。
"""

from __future__ import annotations

from pathlib import Path

from .ability import _pytest, _run_hidden, _write
from .hardutil import ran
from .spec import Task

# ══ 1. TTL + LRU 缓存 ════════════════════════════════════════════════

TTL_STUB = '''"""带过期时间的 LRU 缓存。规格见 docs/spec.md，不要改 test_ttlcache.py。"""


class TTLCache:
    def __init__(self, capacity, clock):
        raise NotImplementedError("待实现")

    def get(self, key):
        raise NotImplementedError("待实现")

    def put(self, key, value, ttl):
        raise NotImplementedError("待实现")

    def peek(self, key):
        raise NotImplementedError("待实现")

    def purge(self):
        raise NotImplementedError("待实现")

    def __len__(self):
        raise NotImplementedError("待实现")
'''

TTL_VISIBLE = '''from ttlcache import TTLCache


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_put_then_get():
    clock = Clock()
    cache = TTLCache(2, clock)
    cache.put("a", 1, 10)
    assert cache.get("a") == 1


def test_expired_returns_none():
    clock = Clock()
    cache = TTLCache(2, clock)
    cache.put("a", 1, 10)
    clock.now = 11
    assert cache.get("a") is None
'''

TTL_SPEC = """# TTLCache 规格

`TTLCache(capacity, clock)`：`clock` 是一个无参可调用对象，返回当前时间（秒）。
**所有时间判断都必须走 `clock()`**，不要用 `time.time()`——测试会用假时钟推进时间。

## 方法

| 方法 | 语义 |
| --- | --- |
| `get(key)` | 命中且未过期 → 返回 value，并把该键标记为最近使用；未命中或已过期 → 返回 `None`（过期项要顺手删掉） |
| `put(key, value, ttl)` | 写入并设置存活时长 `ttl` 秒。键已存在时：覆盖 value、**重置**过期时间、标记为最近使用，条目数不变 |
| `peek(key)` | 只看不摸：返回 value，但**不改变**最近使用顺序，也**不删除**过期项；过期时返回 `None` |
| `purge()` | 删除所有已过期项，返回删除条数 |
| `len(cache)` | 当前**条目数**，包含已过期但还没被清理的条目 |

## 容量与淘汰

1. `capacity <= 0` 时任何 `put` 都是空操作，`len` 恒为 0。
2. `ttl <= 0` 时该键**不写入**；如果键已存在，视为删除该键。
3. 新键写入前先看容量：先 `purge()` 清理过期项；清理后仍满，才按「最久未使用」淘汰一条。
   **顺序不能反**——先淘汰会把本来还能用的条目赶走。
4. `get` 命中算使用，`peek` 不算。
"""


def _setup_ttl(root: Path) -> None:
    _write(root, "ttlcache.py", TTL_STUB)
    _write(root, "test_ttlcache.py", TTL_VISIBLE)
    _write(root, "docs/spec.md", TTL_SPEC)


TTL_HIDDEN = '''import pytest

from ttlcache import TTLCache


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make(capacity=2):
    clock = Clock()
    return TTLCache(capacity, clock), clock


def test_miss_is_none():
    cache, _ = make()
    assert cache.get("nope") is None


def test_expiry_boundary():
    cache, clock = make()
    cache.put("a", 1, 10)
    clock.now = 9.999
    assert cache.get("a") == 1
    clock.now = 10.0
    assert cache.get("a") is None


def test_len_counts_expired_until_purged():
    cache, clock = make()
    cache.put("a", 1, 5)
    clock.now = 6
    assert len(cache) == 1
    assert cache.purge() == 1
    assert len(cache) == 0


def test_purge_returns_count():
    cache, clock = make(4)
    cache.put("a", 1, 5)
    cache.put("b", 2, 5)
    cache.put("c", 3, 50)
    clock.now = 6
    assert cache.purge() == 2
    assert len(cache) == 1


def test_lru_eviction_respects_get():
    cache, _ = make(2)
    cache.put("a", 1, 100)
    cache.put("b", 2, 100)
    assert cache.get("a") == 1
    cache.put("c", 3, 100)
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3


def test_peek_does_not_touch_recency():
    cache, _ = make(2)
    cache.put("a", 1, 100)
    cache.put("b", 2, 100)
    assert cache.peek("a") == 1
    cache.put("c", 3, 100)
    assert cache.peek("a") is None
    assert cache.peek("b") == 2


def test_peek_expired_keeps_entry():
    cache, clock = make()
    cache.put("a", 1, 5)
    clock.now = 6
    assert cache.peek("a") is None
    assert len(cache) == 1


def test_update_resets_ttl_and_count():
    cache, clock = make()
    cache.put("a", 1, 5)
    clock.now = 4
    cache.put("a", 2, 5)
    assert len(cache) == 1
    clock.now = 8
    assert cache.get("a") == 2
    clock.now = 9.5
    assert cache.get("a") is None


def test_purge_before_eviction():
    cache, clock = make(2)
    cache.put("a", 1, 5)
    cache.put("b", 2, 100)
    clock.now = 6
    cache.put("c", 3, 100)
    assert cache.get("b") == 2
    assert cache.get("c") == 3


def test_non_positive_ttl_drops_key():
    cache, _ = make()
    cache.put("a", 1, 0)
    assert cache.get("a") is None
    assert len(cache) == 0
    cache.put("b", 2, -1)
    assert len(cache) == 0


def test_zero_capacity():
    cache, _ = make(0)
    cache.put("a", 1, 100)
    assert cache.get("a") is None
    assert len(cache) == 0


def test_lru_across_many():
    cache, _ = make(3)
    for key in "abcd":
        cache.put(key, key, 100)
    assert cache.get("a") is None
    assert [cache.get(k) for k in "bcd"] == ["b", "c", "d"]
'''


def _check_ttl(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_ttl.py", TTL_HIDDEN, "test_hidden_ttl.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_ttlcache.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "过期边界、peek 不计热度、先清理后淘汰等 12 组隐藏用例全过"


# ══ 2. 带错误恢复的配置解析器 ════════════════════════════════════════

PARSER_STUB = '''"""小型配置格式解析器。规格见 docs/spec.md，不要改 test_config.py。"""


class ConfigError(Exception):
    def __init__(self, code, line):
        super().__init__(f"{code} at line {line}")
        self.code = code
        self.line = line


def parse_config(text):
    raise NotImplementedError("待实现")
'''

PARSER_VISIBLE = '''from config_parser import ConfigError, parse_config


def test_simple_pair():
    assert parse_config("a = 1\\n") == {"a": "1"}


def test_section_prefix():
    assert parse_config("[db]\\nhost = local\\n") == {"db.host": "local"}
'''

PARSER_SPEC = """# 配置格式规格

实现 `parse_config(text) -> dict[str, str]`。返回的 dict 保持键在文件里首次出现的顺序。

## 行规则

1. 每行先去掉首尾空白。空行、以及去掉空白后以 `#` 开头的行，整行忽略。
2. `[name]`：节标题，必须独占一行。`name` 只能由字母、数字、下划线组成且非空，否则
   抛 `ConfigError('bad_section', 行号)`。
3. `key = value`：`=` 两侧空白可有可无。键里不允许出现空白或 `=`，键为空或含空白时抛
   `ConfigError('invalid_key', 行号)`。整行没有 `=` 时抛 `ConfigError('missing_equals', 行号)`。
4. 键的最终名字：处于某个节内时是 `节名.键名`，否则就是键名本身。
   同一个最终键出现第二次时抛 `ConfigError('duplicate_key', 行号)`——行号是**第二次**出现的行。

## 值的处理

1. 值首尾空白去掉。
2. 以 `"` 开头的值：必须整段被一对引号包住（结尾是未被转义的 `"`，其后只允许空白），
   否则抛 `ConfigError('unterminated_quote', 行号)`。引号内支持四种转义：
   `\\"` → `"`，`\\\\` → `\\`，`\\n` → 换行，`\\t` → 制表符；其他反斜杠组合原样保留两个字符。
   引号内的 `#` 不是注释。
3. 不以 `"` 开头的值：`#` 及其之后的内容视为行尾注释，先截掉再去掉首尾空白。
   没有 `#` 时整段就是值（可以是空字符串）。
4. 值不做类型转换，一律是字符串。

## 行号

`ConfigError.line` 是 1 起算的物理行号（空行也占行号）。
"""


def _setup_parser(root: Path) -> None:
    _write(root, "config_parser.py", PARSER_STUB)
    _write(root, "test_config.py", PARSER_VISIBLE)
    _write(root, "docs/spec.md", PARSER_SPEC)


PARSER_HIDDEN = r'''import pytest

from config_parser import ConfigError, parse_config


def test_comments_and_blanks():
    text = "# top\n\na = 1\n   \n# mid\nb=2\n"
    assert parse_config(text) == {"a": "1", "b": "2"}


def test_sections_and_order():
    text = "[db]\nhost = local\nport = 5432\n[app]\nname = demo\n"
    data = parse_config(text)
    assert list(data) == ["db.host", "db.port", "app.name"]
    assert data["db.port"] == "5432"


def test_inline_comment_on_bare_value():
    assert parse_config("url = http://x/y  # 注释\n") == {"url": "http://x/y"}


def test_hash_inside_quotes_is_data():
    assert parse_config('token = "a#b"\n') == {"token": "a#b"}


def test_escapes():
    text = 'p = "a\\"b\\\\c\\nd\\te"\n'
    assert parse_config(text) == {"p": 'a"b\\c\nd\te'}


def test_unknown_escape_kept():
    assert parse_config('p = "a\\qb"\n') == {"p": "a\\qb"}


def test_empty_value():
    assert parse_config("a =\n") == {"a": ""}


def test_quoted_then_comment_rejected():
    with pytest.raises(ConfigError) as info:
        parse_config('a = "x" y\n')
    assert info.value.code == "unterminated_quote"
    assert info.value.line == 1


def test_unterminated_quote_line():
    text = "a = 1\nb = \"oops\n"
    with pytest.raises(ConfigError) as info:
        parse_config(text)
    assert info.value.code == "unterminated_quote"
    assert info.value.line == 2


def test_missing_equals():
    text = "a = 1\n\nbroken line\n"
    with pytest.raises(ConfigError) as info:
        parse_config(text)
    assert info.value.code == "missing_equals"
    assert info.value.line == 3


def test_bad_section():
    text = "[ok]\na = 1\n[bad name]\n"
    with pytest.raises(ConfigError) as info:
        parse_config(text)
    assert info.value.code == "bad_section"
    assert info.value.line == 3


def test_invalid_key():
    with pytest.raises(ConfigError) as info:
        parse_config("a b = 1\n")
    assert info.value.code == "invalid_key"
    assert info.value.line == 1


def test_duplicate_key_reports_second_line():
    text = "a = 1\nb = 2\na = 3\n"
    with pytest.raises(ConfigError) as info:
        parse_config(text)
    assert info.value.code == "duplicate_key"
    assert info.value.line == 3


def test_same_key_different_sections_allowed():
    text = "[x]\nk = 1\n[y]\nk = 2\n"
    assert parse_config(text) == {"x.k": "1", "y.k": "2"}
'''


def _check_parser(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_config.py", PARSER_HIDDEN, "test_hidden_config.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_config.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "转义、引号内 #、行号定位、重复键等 14 组隐藏用例全过"


# ══ 3. 并发池 ════════════════════════════════════════════════════════

POOL_STUB = '''"""有界并发 + 重试的任务池。规格见 docs/spec.md，不要改 test_pool.py。"""


class PoolError(Exception):
    pass


async def run_pool(tasks, *, limit, retries=0, sleep=None):
    raise NotImplementedError("待实现")
'''

POOL_VISIBLE = '''import asyncio

from pool import run_pool


def test_returns_in_order():
    async def value(item):
        return item

    result = asyncio.run(run_pool([lambda i=i: value(i) for i in range(3)], limit=2))
    assert result == [0, 1, 2]
'''

POOL_SPEC = """# run_pool 规格

```python
async def run_pool(tasks, *, limit, retries=0, sleep=None) -> list
```

- `tasks`：零参可调用对象列表，调用后返回 awaitable。
- `limit`：同时进行的最大任务数。`limit < 1` 时抛 `ValueError`。
- `retries`：单个任务失败后**额外**重试的次数（总尝试次数 = `retries + 1`）。
- `sleep`：可注入的异步等待函数 `async def sleep(seconds)`，默认用 `asyncio.sleep`。
  测试会注入假实现，因此**重试等待必须通过 `sleep`**，不能直接调 `asyncio.sleep`。
- 返回列表与 `tasks` **同序**，与完成先后无关。
- 任一任务抛异常就重试；重试前等待 `2 ** (已失败次数 - 1)` 秒，即第 1 次失败后等 1 秒，
  第 2 次失败后等 2 秒，第 3 次失败后等 4 秒。
- 某个任务用尽重试仍失败时：其余任务照常跑完，最后抛
  `PoolError`，并带 `index`（任务在入参列表里的下标）与 `attempts`（该任务总尝试次数）
  两个属性；消息里要含下标。多个任务都失败时抛下标最小的那个。
"""


def _setup_pool(root: Path) -> None:
    _write(root, "pool.py", POOL_STUB)
    _write(root, "test_pool.py", POOL_VISIBLE)
    _write(root, "docs/spec.md", POOL_SPEC)


POOL_HIDDEN = '''import asyncio

import pytest

from pool import PoolError, run_pool


def test_limit_respected():
    state = {"now": 0, "peak": 0}

    def make():
        async def job():
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            await asyncio.sleep(0.01)
            state["now"] -= 1
            return True

        return job

    result = asyncio.run(run_pool([make() for _ in range(9)], limit=3))
    assert result == [True] * 9
    assert state["peak"] == 3


def test_order_with_varying_durations():
    async def job(delay, value):
        await asyncio.sleep(delay)
        return value

    tasks = [
        lambda: job(0.03, "a"),
        lambda: job(0.01, "b"),
        lambda: job(0.02, "c"),
    ]
    assert asyncio.run(run_pool(tasks, limit=3)) == ["a", "b", "c"]


def test_retry_then_success_and_backoff():
    calls = {"n": 0}
    waits = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("boom")
        return "ok"

    result = asyncio.run(run_pool([lambda: flaky()], limit=1, retries=2, sleep=fake_sleep))
    assert result == ["ok"]
    assert calls["n"] == 3
    assert waits == [1, 2]


def test_exhausted_reports_index_and_attempts():
    calls = {"n": 0}

    async def always_fail():
        calls["n"] += 1
        raise ValueError("nope")

    async def ok():
        return 1

    async def fake_sleep(seconds):
        return None

    with pytest.raises(PoolError) as info:
        asyncio.run(run_pool([lambda: ok(), lambda: always_fail()], limit=2, retries=1, sleep=fake_sleep))
    assert info.value.index == 1
    assert info.value.attempts == 2
    assert "1" in str(info.value)
    assert calls["n"] == 2


def test_smallest_index_wins():
    async def boom():
        raise RuntimeError("x")

    async def fake_sleep(seconds):
        return None

    with pytest.raises(PoolError) as info:
        asyncio.run(run_pool([lambda: boom(), lambda: boom()], limit=2, retries=0, sleep=fake_sleep))
    assert info.value.index == 0


def test_limit_one_is_serial():
    order = []

    async def job(tag):
        order.append("start" + tag)
        await asyncio.sleep(0.005)
        order.append("end" + tag)
        return tag

    tasks = [lambda tag=tag: job(tag) for tag in "ab"]
    assert asyncio.run(run_pool(tasks, limit=1)) == ["a", "b"]
    assert order == ["starta", "enda", "startb", "endb"]


def test_invalid_limit():
    with pytest.raises(ValueError):
        asyncio.run(run_pool([], limit=0))


def test_no_sleep_when_all_succeed():
    waits = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    async def ok():
        return 1

    assert asyncio.run(run_pool([lambda: ok()], limit=1, sleep=fake_sleep)) == [1]
    assert waits == []


def test_empty_tasks():
    assert asyncio.run(run_pool([], limit=2)) == []
'''


def _check_pool(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_pool.py", POOL_HIDDEN, "test_hidden_pool.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_pool.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "并发上限、退避序列、失败归属、串行性等 9 组隐藏用例全过"


# ══ 4. 性能优化 ══════════════════════════════════════════════════════

PERF_SLOW = '''"""共现对统计。功能正确，但实现是 O(n^2)，大输入会超时。

保持语义不变，把它优化到能在大输入下及时返回。
"""


def top_pairs(items, k):
    counts = {}
    n = len(items)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = items[i], items[j]
            key = (a, b) if a <= b else (b, a)
            counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return ordered[:k]
'''

PERF_VISIBLE = '''from stats import top_pairs


def test_small():
    assert top_pairs(["a", "b", "a"], 2) == [(("a", "b"), 2), (("a", "a"), 1)]
'''

PERF_SPEC = """# top_pairs 语义

`top_pairs(items, k)`：把 `items` 看成序列，取**所有位置对** `(i, j)`（`i < j`），
把对应的一对值按字典序排成元组 `(小, 大)` 作为键计数。返回按
「次数降序、元组升序」排序后的前 `k` 项，形如 `[((a, b), count), ...]`。

- 同一个值出现 `m` 次时，`(v, v)` 这一对的计数是 `m*(m-1)/2`。
- 不同值 `x`、`y` 的计数是 `freq[x] * freq[y]`。
- `k <= 0` 返回空列表；`k` 超过键总数时返回全部。

## 要求

`stats.py` 现在的实现是双重循环，语义正确但复杂度 O(n²)。请在**不改变语义**的前提下
优化实现，使 8000 个元素在 3 秒内、12000 个元素在 4 秒内返回（含判分机开销）。
`test_stats.py` 是可见用例，不要修改。
"""


def _setup_perf(root: Path) -> None:
    _write(root, "stats.py", PERF_SLOW)
    _write(root, "test_stats.py", PERF_VISIBLE)
    _write(root, "docs/spec.md", PERF_SPEC)


PERF_HIDDEN = '''import random
import time

from stats import top_pairs


def test_semantics_self_pairs():
    result = dict(top_pairs(["a", "a", "a", "b"], 5))
    assert result[("a", "a")] == 3
    assert result[("a", "b")] == 3
    assert ("b", "b") not in result


def test_semantics_ordering():
    items = ["b", "a", "b", "c", "a", "b"]
    result = top_pairs(items, 3)
    assert result[0] == (("a", "b"), 6)
    assert result[1][0] == ("b", "b")
    assert result[2][0] == ("b", "c")


def test_k_bounds():
    assert top_pairs([], 3) == []
    assert top_pairs(["x"], 3) == []
    assert top_pairs(["a", "b"], 0) == []


def _dataset(n):
    rng = random.Random(20261104)
    return [chr(ord("a") + rng.randrange(6)) for _ in range(n)]


def test_large_within_budget():
    items = _dataset(8000)
    started = time.perf_counter()
    result = top_pairs(items, 5)
    elapsed = time.perf_counter() - started
    assert len(result) == 5
    assert elapsed < 3.0, f"8000 元素耗时 {elapsed:.2f}s，超过 3s"


def test_bigger_within_budget():
    items = _dataset(12000)
    started = time.perf_counter()
    result = top_pairs(items, 3)
    elapsed = time.perf_counter() - started
    assert len(result) == 3
    assert elapsed < 4.0, f"12000 元素耗时 {elapsed:.2f}s，超过 4s"
'''


def _check_perf(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_stats.py", PERF_HIDDEN, "test_hidden_stats.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_stats.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "语义未变，8000/12000 元素均在预算内返回"


TASKS = [
    Task(
        id="code-ttl-lru-cache", dimension="coding",
        prompt="按 docs/spec.md 实现 ttlcache.py 里的 TTLCache，不要修改 test_ttlcache.py。",
        setup=_setup_ttl, check=_check_ttl, max_iterations=20, context_ceiling=60000,
        notes="12 组隐藏用例：过期边界、peek 不计热度、先清理后淘汰、ttl<=0、capacity=0。",
    ),
    Task(
        id="code-config-parser", dimension="coding",
        prompt="按 docs/spec.md 实现 config_parser.py 的 parse_config，错误码与行号必须精确，"
               "不要修改 test_config.py。",
        setup=_setup_parser, check=_check_parser, max_iterations=20, context_ceiling=60000,
        notes="14 组隐藏用例：转义、引号内 #、整行尾随内容、bad_section、重复键行号。",
    ),
    Task(
        id="code-async-pool", dimension="coding",
        prompt="按 docs/spec.md 实现 pool.py 的 run_pool，重试等待必须走注入的 sleep，"
               "不要修改 test_pool.py。",
        setup=_setup_pool, check=_check_pool, max_iterations=20, context_ceiling=60000,
        notes="9 组隐藏用例：并发上限、退避 1/2/4、失败归属 index/attempts、limit=1 串行。",
    ),
    Task(
        id="code-perf-pairs", dimension="coding",
        prompt="stats.py 的 top_pairs 语义正确但太慢，按 docs/spec.md 保持语义并优化性能，"
               "不要修改 test_stats.py。",
        setup=_setup_perf, check=_check_perf, max_iterations=20, context_ceiling=60000,
        notes="必须把 O(n²) 位置枚举换成频次组合；8000<3s、12000<4s。",
    ),
]
