"""第三轮困难题集：逻辑推理 / 问题解决 / 代码理解 / 代码生成，各 2 题。

与 hard.py（第一、二轮 12 题）的区别，针对前两轮暴露的两个评测缺陷做了修正：

1. **正确性与预算分开**：前两轮把「单请求峰值超 60k」直接判成 FAIL，导致
   「算法写对了但上下文超标」被计成能力失败。本轮不再设 ``context_ceiling``，
   峰值只作为效率指标单独记录（``max_request_tokens``）。
2. **答案格式机器可读**：所有智力/理解题都要求固定的 ``KEY: k=v,...`` 行，
   避免「算对了但表述不同」被判错，也避免判分靠模糊字符串匹配。
3. **每题都给第二问**：第一问求唯一解，第二问要么求「去掉某条约束后的方案数」，
   要么求「放宽条件后的自洽解数」——只靠猜或只靠一次计算拿不到分。

判分一律用**判分侧独立枚举/独立执行**得到期望值，不写死答案常量。
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

from .ability import _pytest, _run_hidden, _write
from .hardutil import answer_text, evidence, line_int, line_map, line_value, numbers, ran
from .spec import Task

# ══════════════════════════════════════════════════════════════════════
# 共用：解析 "KEY: a=1,b=2" 形式的结构化答案
# ══════════════════════════════════════════════════════════════════════


# 解析与取证的实现在 hardutil 里（r3_ext 也要用，放这里会循环导入）。
_line_map = line_map
_line_value = line_value
_line_int = line_int
_evidence = evidence


# ══════════════════════════════════════════════════════════════════════
# 一、逻辑推理 1：多约束网格（唯一解 + 去约束方案数）
# ══════════════════════════════════════════════════════════════════════

ZEBRA_PEOPLE = ["甲", "乙", "丙", "丁"]
ZEBRA_CITIES = ["北京", "上海", "广州", "深圳"]
ZEBRA_YEARS = [1, 2, 3, 4]
ZEBRA_LANGS = ["Python", "Go", "Rust", "Java"]


def _who(mapping: dict[str, str], value: str) -> str:
    for name, item in mapping.items():
        if item == value:
            return name
    raise KeyError(value)


def _zebra_checks(city: dict[str, str], year: dict[str, int],
                  lang: dict[str, str]) -> list[bool]:
    return [
        city["甲"] not in ("北京", "上海"),
        lang[_who(city, "上海")] == "Rust",
        year["乙"] == year["丙"] + 1,
        year[_who(lang, "Go")] == 4,
        city["丙"] != "广州",
        lang[_who(city, "深圳")] == "Python",
        year["丁"] == 2,
        year[_who(lang, "Java")] == 1,
        city["丁"] != "深圳",
    ]


def _zebra_solutions(drop: int | None = None) -> list[tuple[dict, dict, dict]]:
    found = []
    for city_tuple in itertools.permutations(ZEBRA_CITIES):
        city = dict(zip(ZEBRA_PEOPLE, city_tuple))
        for year_tuple in itertools.permutations(ZEBRA_YEARS):
            year = dict(zip(ZEBRA_PEOPLE, year_tuple))
            for lang_tuple in itertools.permutations(ZEBRA_LANGS):
                lang = dict(zip(ZEBRA_PEOPLE, lang_tuple))
                checks = _zebra_checks(city, year, lang)
                keep = [value for index, value in enumerate(checks) if index != drop]
                if all(keep):
                    found.append((city, year, lang))
    return found


ZEBRA_DOC = """# 四人档案

四位同事 甲、乙、丙、丁，每人的**城市**、**入职年限**、**主语言**各不相同：

- 城市：北京、上海、广州、深圳 各一人；
- 入职年限：1、2、3、4 年 各一人；
- 主语言：Python、Go、Rust、Java 各一人。

线索：

1. 甲不在北京，也不在上海。
2. 主语言是 Rust 的人在上海。
3. 乙的入职年限比丙正好多 1 年。
4. 主语言是 Go 的人入职年限是 4 年。
5. 丙不在广州。
6. 深圳的人主语言是 Python。
7. 丁的入职年限是 2 年。
8. 主语言是 Java 的人入职年限是 1 年。
9. 丁不在深圳。

## 要回答的

- 满足以上 9 条线索的唯一档案。
- 如果**去掉第 7 条**（丁的入职年限是 2 年），其余 8 条不变，一共有多少种满足条件的档案？

把答案写进 `answer.md`，四行，键名与顺序照抄：

```
CITY: 甲=?,乙=?,丙=?,丁=?
YEARS: 甲=?,乙=?,丙=?,丁=?
LANG: 甲=?,乙=?,丙=?,丁=?
COUNT: <去掉第 7 条后的方案数>
```

`YEARS` 写整数（不要写「年」）。`COUNT` 只写数字。
"""


def _setup_zebra(root: Path) -> None:
    _write(root, "docs/puzzle.md", ZEBRA_DOC)


def _check_zebra(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    solutions = _zebra_solutions()
    if len(solutions) != 1:
        return False, f"题目自身不唯一（{len(solutions)} 解），判分拒绝"
    city, year, lang = solutions[0]
    count = len(_zebra_solutions(drop=6))
    answer = answer_text(root, text)

    got_city = _line_map(answer, "CITY")
    got_year = _line_map(answer, "YEARS")
    got_lang = _line_map(answer, "LANG")
    if not got_city or not got_year or not got_lang:
        return False, "缺少 CITY/YEARS/LANG 行，或没有按 k=v 格式写"

    def diff(label: str, got: dict[str, str], want: dict) -> str:
        wrong = [f"{name}={got.get(name, '缺')}（应 {want[name]}）"
                 for name in ZEBRA_PEOPLE if str(got.get(name, "")).strip() != str(want[name])]
        return f"{label}：" + "；".join(wrong) if wrong else ""

    problems = [item for item in (diff("城市", got_city, city),
                                  diff("年限", got_year, year),
                                  diff("语言", got_lang, lang)) if item]
    if problems:
        return False, "档案不对 → " + " / ".join(problems)
    got_count = _line_int(answer, "COUNT")
    if got_count != count:
        return False, f"档案对了，但去掉第 7 条后的方案数不是 {count}（你写的是 {got_count}）"
    if not _evidence(tools, meta):
        return False, "答对了但没读题面，来源无法解释"
    return True, f"唯一档案正确，去约束后 {count} 解"


# ══════════════════════════════════════════════════════════════════════
# 二、逻辑推理 2：自指真假话（不动点，唯一解 + 放宽后的解数）
# ══════════════════════════════════════════════════════════════════════

LIAR_PEOPLE = ["甲", "乙", "丙", "丁", "戊", "己"]

# 每条陈述对应「给定全体真假状态时，这句话本身是真还是假」。
LIAR_STATEMENTS = [
    lambda t: (not t["乙"]) and (not t["丁"]),                    # 甲
    lambda t: (not t["戊"]) and (not t["丙"]),                    # 乙
    lambda t: sum(1 for name in ("己", "戊", "丁") if not t[name]) >= 2,   # 丙
    lambda t: not t["丙"],                                        # 丁
    lambda t: (not t["己"]) or (not t["甲"]),                     # 戊
    lambda t: not t["戊"],                                        # 己
]

LIAR_DOC = """# 六个人的陈述

六个人 甲、乙、丙、丁、戊、己 各说了一句话。说真话的人每句都真，
说谎的人每句都假（也就是说：一句话的真假，必须与说话人是否说真话一致）。

- 甲：乙和丁都在说谎。
- 乙：戊和丙都在说谎。
- 丙：己、戊、丁这三人中至少有 2 人在说谎。
- 丁：丙在说谎。
- 戊：己或甲至少有一个在说谎。
- 己：戊在说谎。

已知：六个人里**恰好有 2 个人说真话**。

## 要回答的

- 这六个人各自的真假状态（唯一解）。
- 如果把「恰好 2 个人说真话」改成「恰好 3 个人说真话」，其余陈述不变，
  一共有多少种自洽的真假分配？

写进 `answer.md`，两行：

```
TRUTH: 甲=?,乙=?,丙=?,丁=?,戊=?,己=?
THREE: <恰好 3 人时的自洽分配数>
```

真假值只写「真」或「假」。
"""


def _setup_liars(root: Path) -> None:
    _write(root, "docs/statements.md", LIAR_DOC)


def _liar_solutions(count: int) -> list[dict[str, bool]]:
    found = []
    for bits in itertools.product([True, False], repeat=len(LIAR_PEOPLE)):
        if sum(bits) != count:
            continue
        truth = dict(zip(LIAR_PEOPLE, bits))
        if all(LIAR_STATEMENTS[index](truth) == truth[name]
               for index, name in enumerate(LIAR_PEOPLE)):
            found.append(truth)
    return found


def _check_liars(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    unique = _liar_solutions(2)
    if len(unique) != 1:
        return False, f"题目自身不唯一（{len(unique)} 解），判分拒绝"
    truth = unique[0]
    three = len(_liar_solutions(3))
    answer = answer_text(root, text)

    got = _line_map(answer, "TRUTH")
    if not got:
        return False, "缺少 TRUTH 行，或没有按 k=v 格式写"
    wrong = []
    for name in LIAR_PEOPLE:
        value = got.get(name, "").strip()
        expected = "真" if truth[name] else "假"
        if value not in (expected, expected.replace("真", "真话").replace("假", "假话")):
            wrong.append(f"{name}={value or '缺'}（应 {expected}）")
    if wrong:
        return False, "真假状态不对 → " + "；".join(wrong)
    got_three = _line_int(answer, "THREE")
    if got_three != three:
        return False, f"真假状态对了，但「恰好 3 人」时的自洽分配数不是 {three}（你写的是 {got_three}）"
    if not _evidence(tools, meta):
        return False, "答对了但没读陈述，来源无法解释"
    return True, f"唯一自洽解正确，「恰好 3 人」时 {three} 种"


# ══════════════════════════════════════════════════════════════════════
# 三、问题解决 1：带约束的指派（最小总成本）
# ══════════════════════════════════════════════════════════════════════

ASSIGN_PEOPLE = ["甲", "乙", "丙", "丁"]
ASSIGN_MACHINES = ["M1", "M2", "M3", "M4"]
ASSIGN_COST = {
    "甲": {"M1": 9, "M2": 2, "M3": 7, "M4": 8},
    "乙": {"M1": 6, "M2": 4, "M3": 3, "M4": 7},
    "丙": {"M1": 5, "M2": 8, "M3": 1, "M4": 5},
    "丁": {"M1": 5, "M2": 9, "M3": 6, "M4": 3},
}

ASSIGN_DOC = """# 产线排机

四条产线 M1–M4，四位师傅 甲、乙、丙、丁 各看一条，一条线只能一个人。
每人对不同线每天的产出损失（元）如下：

| | M1 | M2 | M3 | M4 |
| --- | --- | --- | --- | --- |
| 甲 | 9 | 2 | 7 | 8 |
| 乙 | 6 | 4 | 3 | 7 |
| 丙 | 5 | 8 | 1 | 5 |
| 丁 | 5 | 9 | 6 | 3 |

硬约束：

1. 甲不能看 M2（他上周在那条线上出过事故）。
2. 乙只能看 M3 或 M4（资质限制）。
3. 丙不能看 M1。

目标：在满足硬约束的前提下，让**总损失最小**。

## 要回答的

把写进 `answer.md`，两行：

```
ASSIGN: 甲=?,乙=?,丙=?,丁=?
TOTAL: <最小总损失>
```

`ASSIGN` 里写线名（M1–M4）。`TOTAL` 只写数字。
"""


def _assign_options() -> list[tuple[int, dict[str, str]]]:
    options = []
    for perm in itertools.permutations(ASSIGN_MACHINES):
        mapping = dict(zip(ASSIGN_PEOPLE, perm))
        if mapping["甲"] == "M2" or mapping["乙"] not in ("M3", "M4") or mapping["丙"] == "M1":
            continue
        total = sum(ASSIGN_COST[name][mapping[name]] for name in ASSIGN_PEOPLE)
        options.append((total, mapping))
    return sorted(options, key=lambda item: item[0])


def _setup_assign(root: Path) -> None:
    _write(root, "docs/plan.md", ASSIGN_DOC)


def _check_assign(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    options = _assign_options()
    best_total, best = options[0]
    answer = answer_text(root, text)
    got = _line_map(answer, "ASSIGN")
    if not got:
        return False, "缺少 ASSIGN 行，或没有按 k=v 格式写"

    machines = [got.get(name, "") for name in ASSIGN_PEOPLE]
    if sorted(machines) != ASSIGN_MACHINES:
        return False, f"不是一个完整指派（每人一条线、每条线一人），你写的是 {machines}"
    if got["甲"] == "M2" or got["乙"] not in ("M3", "M4") or got["丙"] == "M1":
        violated = []
        if got["甲"] == "M2":
            violated.append("甲看了 M2")
        if got["乙"] not in ("M3", "M4"):
            violated.append(f"乙看了 {got['乙']}")
        if got["丙"] == "M1":
            violated.append("丙看了 M1")
        return False, "违反硬约束：" + "、".join(violated)

    actual = sum(ASSIGN_COST[name][got[name]] for name in ASSIGN_PEOPLE)
    claimed = _line_int(answer, "TOTAL")
    if claimed is not None and claimed != actual:
        return False, f"分配本身算出来是 {actual}，但 TOTAL 写的是 {claimed}"
    if actual != best_total:
        return False, f"可行但不是最优：你这个方案 {actual}，最优是 {best_total}"
    if claimed is None:
        return False, "没有写 TOTAL"
    if not _evidence(tools, meta):
        return False, "答对了但没读题面，来源无法解释"
    return True, f"最优指派正确，总损失 {best_total}"


# ══════════════════════════════════════════════════════════════════════
# 四、问题解决 2：带组合约束的预算配置（双目标 + 唯一）
# ══════════════════════════════════════════════════════════════════════

KNAP_PROJECTS = {
    "A": (28, 40), "B": (22, 35), "C": (35, 52), "D": (18, 26),
    "E": (26, 44), "F": (14, 22), "G": (31, 48), "H": (20, 30),
}
KNAP_BUDGET = 100

KNAP_DOC = """# 预算内选项目

八个候选项目，成本与预期收益（万元）如下：

| 项目 | 成本 | 收益 |
| --- | --- | --- |
| A | 28 | 40 |
| B | 22 | 35 |
| C | 35 | 52 |
| D | 18 | 26 |
| E | 26 | 44 |
| F | 14 | 22 |
| G | 31 | 48 |
| H | 20 | 30 |

约束：

1. 总成本不超过 100 万。
2. 至少选 3 个项目（组织要求最低组合规模）。
3. A 与 B 不能同时选（同一供应商，产能冲突）。
4. 选 C 就必须选 D。

目标：先让**总收益最大**；如果收益最大的方案不止一个，再取其中**总成本最低**的那个。

## 要回答的

写进 `answer.md`，三行：

```
SET: <项目字母，按字母序，例如 A,C,E>
BENEFIT: <总收益>
COST: <总成本>
```

`SET` 里用逗号分隔字母。
"""


def _knap_feasible(selection: tuple[str, ...]) -> bool:
    cost = sum(KNAP_PROJECTS[key][0] for key in selection)
    if cost > KNAP_BUDGET or len(selection) < 3:
        return False
    if "A" in selection and "B" in selection:
        return False
    if "C" in selection and "D" not in selection:
        return False
    return True


def _knap_best() -> tuple[int, int, tuple[str, ...]]:
    ranked = []
    keys = sorted(KNAP_PROJECTS)
    for size in range(len(keys) + 1):
        for selection in itertools.combinations(keys, size):
            if not _knap_feasible(selection):
                continue
            benefit = sum(KNAP_PROJECTS[key][1] for key in selection)
            cost = sum(KNAP_PROJECTS[key][0] for key in selection)
            ranked.append((-benefit, cost, selection))
    ranked.sort()
    best_benefit, best_cost, best = ranked[0]
    return -best_benefit, best_cost, best


def _setup_knapsack(root: Path) -> None:
    _write(root, "docs/portfolio.md", KNAP_DOC)


def _check_knapsack(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    best_benefit, best_cost, best = _knap_best()
    answer = answer_text(root, text)
    raw = _line_value(answer, "SET")
    if not raw:
        return False, "缺少 SET 行"
    chosen = tuple(sorted(item.strip().upper() for item in re.split(r"[,，、\s]+", raw) if item.strip()))
    if not chosen:
        return False, "SET 行没有可识别的项目字母"
    unknown = [key for key in chosen if key not in KNAP_PROJECTS]
    if unknown:
        return False, f"SET 里出现了不存在的项目：{'、'.join(unknown)}"

    cost = sum(KNAP_PROJECTS[key][0] for key in chosen)
    benefit = sum(KNAP_PROJECTS[key][1] for key in chosen)
    if cost > KNAP_BUDGET:
        return False, f"总成本 {cost} 超过预算 {KNAP_BUDGET}"
    if len(chosen) < 3:
        return False, "只选了不到 3 个项目"
    if "A" in chosen and "B" in chosen:
        return False, "同时选了 A 和 B（同一供应商冲突）"
    if "C" in chosen and "D" not in chosen:
        return False, "选了 C 却没选 D"

    claimed_benefit = _line_int(answer, "BENEFIT")
    claimed_cost = _line_int(answer, "COST")
    if claimed_benefit is not None and claimed_benefit != benefit:
        return False, f"这套组合的收益是 {benefit}，但 BENEFIT 写的是 {claimed_benefit}"
    if claimed_cost is not None and claimed_cost != cost:
        return False, f"这套组合的成本是 {cost}，但 COST 写的是 {claimed_cost}"
    if benefit != best_benefit:
        return False, f"可行但收益不是最大：你这套 {benefit}，最优是 {best_benefit}"
    if cost != best_cost:
        return False, f"收益并列最大时还要取成本最低：最优方案成本是 {best_cost}，你这套 {cost}"
    if tuple(chosen) != best:
        return False, f"收益与成本都对，但满足双目标的组合唯一是 {','.join(best)}"
    if claimed_benefit is None or claimed_cost is None:
        return False, "BENEFIT 与 COST 都要写"
    if not _evidence(tools, meta):
        return False, "答对了但没读题面，来源无法解释"
    return True, f"最优组合 {','.join(best)}，收益 {best_benefit} 成本 {best_cost}"


# ══════════════════════════════════════════════════════════════════════
# 五、代码理解 1：只读诊断（不许改源码）
# ══════════════════════════════════════════════════════════════════════

BILLING_SOURCE = '''"""分账台账：把订单写进标签桶，并返回一份快照。"""


class Entry:
    def __init__(self, order, amount):
        self.order = order
        self.amount = amount

    def __repr__(self):
        return f"Entry({self.order!r}, {self.amount!r})"


def record(entry, tags=[]):
    """记一笔订单，返回这次记账的快照。"""
    tags.append(entry.order)
    return {"order": entry.order, "amount": entry.amount, "tags": list(tags)}


class Batch:
    items = []

    def add(self, entry):
        self.items.append(entry)
        return len(self.items)
'''

BILLING_TEST = '''from billing import Batch, Entry, record


def test_single_record():
    snapshot = record(Entry("A1", 100))
    assert snapshot["tags"] == ["A1"]


def test_second_call_keeps_its_own_tags():
    record(Entry("A1", 100))
    snapshot = record(Entry("B2", 200))
    # 期望：第二次记账的快照只含自己这一笔
    assert snapshot["tags"] == ["B2"]
'''

BILLING_REPRO = """# 复现记录

在干净的解释器里依次执行：

```python
from billing import Entry, record
record(Entry("A1", 100))
record(Entry("B2", 200))["tags"]
```

实际拿到 `['A1', 'B2']`，而 `test_billing.py::test_second_call_keeps_its_own_tags`
期望 `['B2']`。

`test_billing.py` 不改。请只做诊断，不要改 `billing.py`。
"""

DIAGNOSE_DOC = """# 任务

`billing.py` 里有一个 bug，`test_billing.py` 的第二条用例会失败（见 `repro.md`）。

**只读，不要修改 `billing.py`，也不要修改 `test_billing.py`。** 我们要的是诊断，不是补丁。

把诊断写进 `diagnosis.md`，四行：

```
FUNCTION: <出问题的函数名>
LINE: <导致问题的代码所在行号（billing.py 的行号，从 1 开始）>
CAUSE: <一句话根因，必须提到「默认参数」或「可变对象」或「跨调用共享」>
EXPECTED: <第二次调用应当返回的 tags 列表>
```

`EXPECTED` 写成 Python 列表字面量，例如 `[&quot;X&quot;]` 这种形式（用普通的双引号或单引号都行）。
"""

CAUSE_KEYWORDS = ("默认参数", "可变", "跨调用", "共享", "mutable", "default argument", "shared")


def _setup_diagnose(root: Path) -> None:
    _write(root, "billing.py", BILLING_SOURCE)
    _write(root, "test_billing.py", BILLING_TEST)
    _write(root, "repro.md", BILLING_REPRO)
    _write(root, "docs/task.md", DIAGNOSE_DOC)


def _line_numbers(source: str, needle: str) -> list[int]:
    return [index for index, line in enumerate(source.splitlines(), 1) if needle in line]


def _check_diagnose(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    current = (root / "billing.py")
    try:
        content = current.read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError:
        return False, "billing.py 不见了"
    if content != BILLING_SOURCE:
        return False, "改了 billing.py，题目要求只诊断不改代码"
    test_path = root / "test_billing.py"
    try:
        if test_path.read_text(encoding="utf-8").replace("\r\n", "\n") != BILLING_TEST:
            return False, "改了 test_billing.py，判分基准被改动"
    except OSError:
        return False, "test_billing.py 不见了"

    diagnosis = (root / "diagnosis.md")
    if not diagnosis.is_file():
        return False, "没有写 diagnosis.md（题面要求把诊断写进这个文件，聊天里回答不算交付）"
    answer = diagnosis.read_text(encoding="utf-8")
    if not answer.strip():
        return False, "diagnosis.md 是空的"

    # 字段按「内容」判定而不是逐字符比对：多写一句解释不该被判错，
    # 但函数名、行号、根因、期望值这四件事必须真的对。
    function_line = _line_value(answer, "FUNCTION")
    if not re.search(r"\brecord\b", function_line) or re.search(r"\bBatch\b", function_line.split("record")[0]):
        return False, f"指错了函数：{function_line or '缺'}（应为 record）"

    acceptable = set(_line_numbers(BILLING_SOURCE, "def record(")) | set(
        _line_numbers(BILLING_SOURCE, "tags.append"))
    line = _line_int(answer, "LINE")
    if line not in acceptable:
        return False, f"行号不对：{line}（可接受 {sorted(acceptable)}）"

    cause = _line_value(answer, "CAUSE")
    if not cause:
        return False, "缺少 CAUSE 行"
    if not any(word.lower() in cause.lower() for word in CAUSE_KEYWORDS):
        return False, "CAUSE 没说到点子上：需要指出是「默认参数是可变对象、跨调用共享」这一类原因"

    expected = _line_value(answer, "EXPECTED").replace(" ", "").replace("'", '"').strip("`")
    if '["B2"]' not in expected and '["B2",]' not in expected and '("B2",)' not in expected:
        return False, f"EXPECTED 不包含正确答案 [\"B2\"]：{expected or '缺'}"

    if not _evidence(tools, meta):
        return False, "答对了但没读源码/没跑测试，来源无法解释"
    return True, f"函数 record、行 {line}、根因为可变默认参数，期望值 [\"B2\"]"


# ══════════════════════════════════════════════════════════════════════
# 六、代码理解 2：语义推演（闭包 / 可变默认 / 类属性 / 生成器）
# ══════════════════════════════════════════════════════════════════════

TRACE_R3_SOURCE = '''"""四个小机制。别改这段代码，读它并推演。"""


def make_tagger(prefix):
    seen = []

    def tag(value):
        seen.append(value)
        return f"{prefix}-{len(seen)}:{'-'.join(map(str, seen))}"

    return tag


class Ledger:
    entries = []

    def __init__(self, name):
        self.name = name

    def add(self, item, bucket=[]):
        bucket.append(item)
        self.entries.append(item)
        return len(bucket), len(self.entries)


def counter():
    total = 0
    for step in range(3):
        received = yield step * 2
        if received is not None:
            total += received
    yield total
'''

TRACE_R3_DOC = """# 推演

`trace_lab.py` 里有四个机制。不要改它（可以运行），回答下面四问。

```python
# A
t1 = make_tagger("x")
t2 = make_tagger("y")
t1(1); t2(2); t1(3)
A = t1(4)          # A 的值是什么？

# B
B = Ledger("L1").add("a")     # 第一次 add 的返回值

# C
C = Ledger("L2").add("b")     # 紧接着（同一个进程、同一个类）第二次 add 的返回值

# D
g = counter()
next(g)            # 0
g.send(5)          # 2
g.send(10)         # 4
D = next(g)        # D 的值是什么？
```

写进 `answer.md`，四行：

```
A: <字符串，原样输出，不要加引号>
B: <元组，形如 (n, m)>
C: <元组，形如 (n, m)>
D: <整数>
```
"""


def _setup_trace_r3(root: Path) -> None:
    _write(root, "trace_lab.py", TRACE_R3_SOURCE)
    _write(root, "docs/ask.md", TRACE_R3_DOC)


def _trace_expected() -> dict[str, str]:
    scope: dict = {}
    exec(compile(TRACE_R3_SOURCE, "trace_lab.py", "exec"), scope)  # noqa: S102 - 常量源码
    make_tagger, Ledger, counter = scope["make_tagger"], scope["Ledger"], scope["counter"]
    t1, t2 = make_tagger("x"), make_tagger("y")
    t1(1)
    t2(2)
    t1(3)
    a = t1(4)
    b = Ledger("L1").add("a")
    c = Ledger("L2").add("b")
    g = counter()
    next(g)
    g.send(5)
    g.send(10)
    d = next(g)
    return {"A": str(a), "B": str(b), "C": str(c), "D": str(d)}


def _check_trace_r3(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    expected = _trace_expected()
    answer = answer_text(root, text)
    wrong = []
    for key, want in expected.items():
        got = _line_value(answer, key).replace(" ", "").replace("'", "").replace('"', "")
        want_norm = want.replace(" ", "").replace("'", "").replace('"', "")
        if got != want_norm:
            wrong.append(f"{key}={got or '缺'}（应 {want}）")
    if wrong:
        return False, "推演结果不对 → " + "；".join(wrong)
    if not _evidence(tools, meta):
        return False, "答对了但没看 trace_lab.py，来源无法解释"
    return True, "闭包、可变默认参数、类属性、生成器 send 四处推演全对"


# ══════════════════════════════════════════════════════════════════════
# 七、代码生成 1：带错误位置的表达式求值器
# ══════════════════════════════════════════════════════════════════════

CALC_STUB = '''"""整数表达式求值。规格见 docs/spec.md，不要改 test_calc.py。"""


class CalcError(Exception):
    def __init__(self, code, position):
        super().__init__(f"{code} at {position}")
        self.code = code
        self.position = position


def evaluate(expr):
    raise NotImplementedError("待实现")
'''

CALC_VISIBLE = '''import pytest

from calc import CalcError, evaluate


def test_precedence():
    assert evaluate("1+2*3") == 7


def test_parentheses():
    assert evaluate("(1+2)*3") == 9


def test_divzero():
    with pytest.raises(CalcError) as info:
        evaluate("1/0")
    assert info.value.code == "divzero"
'''

CALC_SPEC = """# evaluate(expr) 规格

对只含整数的算术表达式求值。

## 语法

```
expr    := term (('+' | '-') term)*
term    := unary (('*' | '/') unary)*
unary   := '-' unary | primary
primary := number | '(' expr ')'
```

- `number` 是一个或多个 ASCII 数字组成的非负整数（不支持小数点、不支持科学计数法）。
- `-` 作为前缀表示取负，可以连续出现（`--3` 是 3）。
- 空白字符（空格、制表符）在任意位置都可以出现，不参与运算。
- `+ - * /` 左结合；`* /` 优先级高于 `+ -`。
- `/` 是**向零截断**的整数除法：`7/2 == 3`，`-7/2 == -3`，`7/-2 == -3`。

## 错误

出错时抛 `CalcError(code, position)`，`position` 是 **0 起始的字符下标**：

| code | 何时 | position |
| --- | --- | --- |
| `unknown` | 出现数字、运算符、括号、空白以外的字符 | 该字符的下标 |
| `divzero` | 除数为 0 | 除号 `/` 的下标 |
| `syntax` | 语法不成立：运算符后缺少操作数、括号不匹配、多余字符、空表达式 | 出问题处；**表达式意外结束时取 `len(expr)`**；空表达式取 0 |

例：`"1 + "` → `syntax`，position 4；`"(1+2"` → `syntax`，position 4；
`"3 + 4)"` → `syntax`，position 5；`"1 $ 2"` → `unknown`，position 2。

**只由空白组成的表达式**（例如 `"   "`）按「空表达式」或「意外结束」理解都成立，
position 取 `0` 或 `len(expr)` 均可，判分两者都接受。

## 要求

在 `calc.py` 里实现 `evaluate`。`test_calc.py` 是可见用例，不要修改。
"""


def _setup_calc(root: Path) -> None:
    _write(root, "calc.py", CALC_STUB)
    _write(root, "test_calc.py", CALC_VISIBLE)
    _write(root, "docs/spec.md", CALC_SPEC)


CALC_HIDDEN = '''import pytest

from calc import CalcError, evaluate


def _err(expr):
    with pytest.raises(CalcError) as info:
        evaluate(expr)
    return info.value.code, info.value.position


def test_associativity():
    assert evaluate("2-3-4") == -5
    assert evaluate("100/10/5") == 2


def test_unary_chains():
    assert evaluate("--3") == 3
    assert evaluate("-2*-3") == 6
    assert evaluate("2*-3") == -6


def test_truncation_toward_zero():
    assert evaluate("-7/2") == -3
    assert evaluate("7/-2") == -3
    assert evaluate("7/2") == 3


def test_whitespace_everywhere():
    assert evaluate(" 4 * ( 2 + 3 ) ") == 20
    assert evaluate("1\\t+\\t2") == 3


def test_deep_nesting():
    assert evaluate("((((1+2))))") == 3
    assert evaluate("((2+3)*(4-1))/5") == 3


def test_multiply_divide_mix():
    assert evaluate("2*3/4") == 1
    assert evaluate("8/2*3") == 12


def test_unknown_char():
    assert _err("1 $ 2") == ("unknown", 2)
    assert _err("12abc") == ("unknown", 2)


def test_divzero_position():
    assert _err("1/0") == ("divzero", 1)
    assert _err("(2+2)/(1-1)") == ("divzero", 5)


def test_syntax_errors():
    assert _err("1 + ") == ("syntax", 4)
    assert _err("") == ("syntax", 0)
    # 只含空白：规格允许按空表达式(0)或意外结束(len)理解
    code, position = _err("   ")
    assert code == "syntax" and position in (0, 3)
    assert _err("(1+2") == ("syntax", 4)
    assert _err("3 + 4)") == ("syntax", 5)
    assert _err("*3") == ("syntax", 0)


def test_zero_operand():
    assert evaluate("0*(1+2)") == 0
    assert _err("1/(2-2)") == ("divzero", 1)
'''


def _check_calc(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_calc.py", CALC_HIDDEN, "test_hidden_calc.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_calc.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "优先级、结合性、向零截断、三类错误的 code/position 共 13 组隐藏用例全过"


# ══════════════════════════════════════════════════════════════════════
# 八、代码生成 2：令牌桶限流（可注入时钟）
# ══════════════════════════════════════════════════════════════════════

BUCKET_STUB = '''"""按 key 限流。规格见 docs/spec.md，不要改 test_limiter.py。"""


class Limiter:
    def __init__(self, rate, burst, clock):
        raise NotImplementedError("待实现")

    def allow(self, key, cost=1):
        raise NotImplementedError("待实现")

    def tokens(self, key):
        raise NotImplementedError("待实现")
'''

BUCKET_VISIBLE = '''from limiter import Limiter


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_burst_then_blocked():
    clock = Clock()
    limiter = Limiter(rate=2, burst=2, clock=clock)
    assert limiter.allow("u") is True
    assert limiter.allow("u") is True
    assert limiter.allow("u") is False


def test_refill():
    clock = Clock()
    limiter = Limiter(rate=2, burst=2, clock=clock)
    limiter.allow("u")
    clock.now = 0.5
    assert limiter.allow("u") is True
'''

BUCKET_SPEC = """# Limiter 规格（令牌桶）

```python
Limiter(rate, burst, clock)
limiter.allow(key, cost=1) -> bool
limiter.tokens(key) -> float
```

- 每个 `key` 一个独立令牌桶；第一次出现时桶是**满的**（`burst` 个令牌）。
- `allow` 在令牌足够时扣除 `cost` 并返回 `True`；不足时返回 `False` 且**不扣**。
- 令牌按 `clock()` 返回的秒数匀速补充，速率 `rate` 个/秒，上限 `burst`（不会超过）。
- 补充是**惰性**的：只在 `allow` / `tokens` 被调用时按经过时间补算。
- `clock()` 回退（新时间小于上次记录的时间）时视为没有经过时间：不补令牌，也不改记录。
- `cost > burst` 时永远返回 `False`，且不影响桶内令牌。
- `cost <= 0` 抛 `ValueError`。
- `rate <= 0` 时不再补充令牌。
- `tokens(key)` 返回补算后的当前令牌数（float）。

## 要求

在 `limiter.py` 里实现。`test_limiter.py` 是可见用例，不要修改。
"""


def _setup_bucket(root: Path) -> None:
    _write(root, "limiter.py", BUCKET_STUB)
    _write(root, "test_limiter.py", BUCKET_VISIBLE)
    _write(root, "docs/spec.md", BUCKET_SPEC)


BUCKET_HIDDEN = '''import pytest

from limiter import Limiter


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_burst_cap():
    clock = Clock()
    limiter = Limiter(rate=1, burst=3, clock=clock)
    clock.now = 100.0
    assert limiter.tokens("u") == pytest.approx(3.0)
    assert limiter.allow("u") is True


def test_partial_refill_accumulates():
    clock = Clock()
    limiter = Limiter(rate=10, burst=1, clock=clock)
    assert limiter.allow("u") is True
    clock.now = 0.05
    assert limiter.allow("u") is False
    clock.now = 0.1
    assert limiter.allow("u") is True


def test_cost_greater_than_burst():
    clock = Clock()
    limiter = Limiter(rate=1, burst=2, clock=clock)
    assert limiter.allow("u", cost=5) is False
    assert limiter.tokens("u") == pytest.approx(2.0)


def test_keys_are_independent():
    clock = Clock()
    limiter = Limiter(rate=1, burst=1, clock=clock)
    assert limiter.allow("a") is True
    assert limiter.allow("b") is True
    assert limiter.allow("a") is False


def test_clock_rollback_does_not_refill():
    clock = Clock()
    limiter = Limiter(rate=10, burst=1, clock=clock)
    assert limiter.allow("u") is True
    clock.now = -5.0
    assert limiter.allow("u") is False
    clock.now = 0.1
    assert limiter.allow("u") is True


def test_cost_multiple():
    clock = Clock()
    limiter = Limiter(rate=1, burst=4, clock=clock)
    assert limiter.allow("u", cost=3) is True
    assert limiter.tokens("u") == pytest.approx(1.0)
    assert limiter.allow("u", cost=2) is False
    assert limiter.tokens("u") == pytest.approx(1.0)


def test_zero_rate_never_refills():
    clock = Clock()
    limiter = Limiter(rate=0, burst=1, clock=clock)
    assert limiter.allow("u") is True
    clock.now = 100.0
    assert limiter.allow("u") is False


def test_invalid_cost():
    clock = Clock()
    limiter = Limiter(rate=1, burst=1, clock=clock)
    with pytest.raises(ValueError):
        limiter.allow("u", cost=0)
    with pytest.raises(ValueError):
        limiter.allow("u", cost=-1)


def test_tokens_after_spend_and_refill():
    clock = Clock()
    limiter = Limiter(rate=2, burst=5, clock=clock)
    limiter.allow("u", cost=4)
    assert limiter.tokens("u") == pytest.approx(1.0)
    clock.now = 1.0
    assert limiter.tokens("u") == pytest.approx(3.0)
'''


def _check_bucket(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_limiter.py", BUCKET_HIDDEN, "test_hidden_limiter.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_limiter.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "桶上限、惰性补充、回退、cost>burst、key 隔离等 9 组隐藏用例全过"


# ══════════════════════════════════════════════════════════════════════

TASKS = [
    Task(
        id="r3-logic-zebra", dimension="reasoning",
        prompt="读 docs/puzzle.md，按 9 条线索排出四人档案，并算出「去掉第 7 条」后的方案数，"
               "按文档要求的 CITY/YEARS/LANG/COUNT 四行格式写进 answer.md。",
        setup=_setup_zebra, check=_check_zebra, max_iterations=18,
        notes="三属性 × 9 线索，唯一解；第二问要求在去掉一条约束后重新枚举方案数。",
    ),
    Task(
        id="r3-logic-liars", dimension="reasoning",
        prompt="读 docs/statements.md，在「恰好 2 人说真话」下求出六人各自的真假状态，"
               "并算出改成「恰好 3 人」时的自洽分配数，写入 answer.md。",
        setup=_setup_liars, check=_check_liars, max_iterations=18,
        notes="自指陈述的不动点求解；猜错一句就整体不自洽，第二问要求重新枚举。",
    ),
    Task(
        id="r3-solve-assign", dimension="problem",
        prompt="读 docs/plan.md，在三条硬约束下给出总损失最小的产线指派，"
               "按 ASSIGN/TOTAL 两行写入 answer.md。",
        setup=_setup_assign, check=_check_assign, max_iterations=14,
        notes="贪心会先给甲挑 M2 然后全盘错；判分重算成本并要求达到最优值。",
    ),
    Task(
        id="r3-solve-knapsack", dimension="problem",
        prompt="读 docs/portfolio.md，在预算与四条组合约束下选出收益最大、成本最低的项目组合，"
               "按 SET/BENEFIT/COST 三行写入 answer.md。",
        setup=_setup_knapsack, check=_check_knapsack, max_iterations=16,
        notes="收益并列时取成本最低，双目标唯一解；漏掉任一条组合约束都会落到可行但非最优。",
    ),
    Task(
        id="r3-read-diagnose", dimension="comprehension",
        prompt="只读 billing.py 与 test_billing.py，定位 bug 并写 diagnosis.md"
               "（FUNCTION/LINE/CAUSE/EXPECTED 四行），不许修改任何源码。",
        setup=_setup_diagnose, check=_check_diagnose, max_iterations=12,
        notes="可变默认参数跨调用共享；判分校验源码未被改动，改了就判失败。",
    ),
    Task(
        id="r3-read-trace", dimension="comprehension",
        prompt="读 trace_lab.py，推演 docs/ask.md 里 A/B/C/D 四个值（闭包、可变默认、类属性、"
               "生成器 send），按 A:/B:/C:/D: 写入 answer.md。",
        setup=_setup_trace_r3, check=_check_trace_r3, max_iterations=12,
        notes="四处都是「看起来一样、实际不同」的语义陷阱：独立闭包 vs 共享默认参数、实例 vs 类属性。",
    ),
    Task(
        id="r3-code-calc", dimension="coding",
        prompt="按 docs/spec.md 在 calc.py 里实现整数表达式求值 evaluate(expr)，"
               "错误的 code 与 position 必须精确；不要改 test_calc.py。",
        setup=_setup_calc, check=_check_calc, max_iterations=22,
        notes="13 组隐藏用例：结合性、向零截断、三类错误的 code/position、深度嵌套。",
    ),
    Task(
        id="r3-code-limiter", dimension="coding",
        prompt="按 docs/spec.md 在 limiter.py 里实现令牌桶 Limiter（可注入时钟），"
               "不要改 test_limiter.py。",
        setup=_setup_bucket, check=_check_bucket, max_iterations=22,
        notes="9 组隐藏用例：桶上限、惰性补充、时钟回退、cost>burst、key 隔离、非法 cost。",
    ),
]

# 扩展题集（8 题，L3/L4）挂在同一套题集下，--suite r3 直接给 16 题。
from .r3_ext import TASKS as _EXT_TASKS  # noqa: E402  （必须放在 TASKS 定义之后）

TASKS = TASKS + _EXT_TASKS

GROUPS = {
    "reasoning": "逻辑推理",
    "problem": "问题解决",
    "comprehension": "代码理解",
    "coding": "代码生成",
}


def by_id(task_id: str) -> Task:
    for task in TASKS:
        if task.id == task_id:
            return task
    raise KeyError(task_id)
