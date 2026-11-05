"""第三轮扩展题集（r3-ext）：在 r3 的 8 题基础上再加 8 题，把难度梯队拉到 L4。

设计口径（与 r3 一致，只是更严）：

1. **场景先立得住，再谈难度**：每题都是一段真实工作（排班、赶工、工单排程、
   故障复盘、异步排查、缓存串区），条件之间互相咬合，不是把参数调大。
2. **判分侧独立重算**：优化题不比对答案常量，而是拿 Agent 给的方案重新算一遍
   工期/成本/序列可行性；给出的方案满足约束且达到最优才算过。这样并列最优不会
   误判，也不会因为换一种写法就被判错。
3. **每题一个反事实第二问**：改掉一条约束后重新求解，防止「一次算完就交」。
4. **难度分层**（Task.level）：
   - L2 直接推理 / 单文件实现
   - L3 多约束联动 / 需要枚举或 DP 验证
   - L4 多源信息整合、隐蔽状态、格式逐字符正确

题目与判分共用同一份求解器（`_roster_*` / `_crash_*` / `_jobs_*` / `_order_*`），
自检脚本 `scripts/selftest_r3_ext.py` 会用另一套独立实现（穷举 / itertools）
交叉验证这些求解器，避免「题库和判分一起错」。
"""

from __future__ import annotations

import itertools
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .ability import _pytest, _run_hidden, _write
from .hardutil import answer_text, evidence, line_int, line_value
from .spec import Task

# ══════════════════════════════════════════════════════════════════════
# 一、逻辑推理 L3：事件排序（唯一序列 + 删条重数）
# ══════════════════════════════════════════════════════════════════════

ORDER_EVENTS = ["拉群", "通知业务", "抓日志", "发现告警", "定位", "回滚"]
# 第二问：复盘时大家记不清两条"相邻"关系（第 1、第 7 条），其余 6 条仍然成立。
ORDER_DROPS = (0, 6)


def _order_rules() -> list[tuple[str, object]]:
    def at(seq: list[str]) -> dict[str, int]:
        return {name: index for index, name in enumerate(seq)}

    return [
        ("拉群紧挨在通知业务之前", lambda q: q["通知业务"] == q["拉群"] + 1),
        ("回滚在发现告警之后，且两步之间恰好还有一步", lambda q: q["回滚"] == q["发现告警"] + 2),
        ("定位既不是第一步也不是最后一步", lambda q: 0 < q["定位"] < 5),
        ("抓日志早于回滚", lambda q: q["抓日志"] < q["回滚"]),
        ("拉群早于定位", lambda q: q["拉群"] < q["定位"]),
        ("发现告警不是第一步", lambda q: q["发现告警"] > 0),
        ("发现告警与抓日志相邻", lambda q: abs(q["发现告警"] - q["抓日志"]) == 1),
        ("定位在抓日志之后", lambda q: q["定位"] > q["抓日志"]),
    ]


def _order_solutions(drops: tuple[int, ...] = ()) -> list[list[str]]:
    rules = [check for index, (_, check) in enumerate(_order_rules()) if index not in drops]
    found = []
    for seq in itertools.permutations(ORDER_EVENTS):
        position = {name: index for index, name in enumerate(seq)}
        if all(check(position) for check in rules):
            found.append(list(seq))
    return found


ORDER_DOC = """# 故障处置记录（乱序）

昨晚一次线上故障，值班同学事后只留下六个步骤的**无序**清单：

拉群、通知业务、抓日志、发现告警、定位、回滚

复盘会上，大家回忆出这些确定的先后关系：

1. 拉群紧挨在通知业务之前。
2. 回滚在发现告警之后，且两步之间恰好还有一步。
3. 定位既不是第一步也不是最后一步。
4. 抓日志早于回滚。
5. 拉群早于定位。
6. 发现告警不是第一步。
7. 发现告警与抓日志相邻。
8. 定位在抓日志之后。

## 要求

把六个步骤排成一个从先到后的序列（用上面给出的四个字的原词，**不要加编号、不要加"第"**），
写进 `answer.md`，两行：

```
ORDER: 步骤1,步骤2,步骤3,步骤4,步骤5,步骤6
DROP17: <复盘时第 1 条和第 7 条都记不清了（其余 6 条仍然成立），此时一共有多少种可能的顺序>
```

说明：

- 第一行必须是**唯一**满足这 8 条规则的顺序；如果算出来不止一种，说明还有规则没读进去。
- `DROP17` 问的是**同时**去掉第 1 条（"拉群紧挨在通知业务之前"）和第 7 条
  （"发现告警与抓日志相邻"）以后的重数，第 2、3、4、5、6、8 条仍然全部生效。
  这是一个计数，不是一个序列。
"""


def _setup_order(root: Path) -> None:
    _write(root, "docs/incident.md", ORDER_DOC)


def _check_order(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    answer = answer_text(root, text)
    if not answer.strip():
        return False, "没有 answer.md，也没有回答内容"

    raw = line_value(answer, "ORDER")
    seq = [item.strip().strip("`'\"") for item in re.split(r"[,，\s]+", raw) if item.strip()]
    seq = [re.sub(r"^第?[0-9]+[.、)]?\s*", "", item) for item in seq]
    if len(seq) != 6 or sorted(seq) != sorted(ORDER_EVENTS):
        return False, f"ORDER 不是这六个步骤的一个排列：{raw[:80] or '缺'}"

    position = {name: index for index, name in enumerate(seq)}
    for index, (label, check) in enumerate(_order_rules(), 1):
        if not check(position):
            return False, f"ORDER 违反第 {index} 条规则：{label}"

    expected = len(_order_solutions(drops=ORDER_DROPS))
    count = line_int(answer, "DROP17")
    if count is None:
        return False, "缺少 DROP17 计数"
    if count != expected:
        return False, f"DROP17 应为 {expected}，给的是 {count}"
    if not evidence(tools, meta):
        return False, "答对了但没有读取题面，来源无法解释"
    return True, f"顺序唯一且 {len(_order_rules())} 条规则全满足，去掉第 1/7 条后 {expected} 种"


# ══════════════════════════════════════════════════════════════════════
# 二、逻辑推理 L4：排班（8 条规则 + 4 条线索 = 唯一表 + 放宽重数）
# ══════════════════════════════════════════════════════════════════════

ROSTER_PEOPLE = ["甲", "乙", "丙", "丁"]
ROSTER_DAYS = 6
ROSTER_KEYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT"]
ROSTER_DAY_NAMES = "一二三四五六"
# (早班, 晚班)；每天恰好两人上班，另两人休息
_ROSTER_OPTIONS = list(itertools.permutations(ROSTER_PEOPLE, 2))


def _roster_works(combo, person: str) -> list[int]:
    return [day for day, pair in enumerate(combo) if person in pair]


def _roster_lates(combo, person: str) -> list[int]:
    return [day for day, pair in enumerate(combo) if pair[1] == person]


def _roster_rules() -> list[tuple[str, object]]:
    def counts(combo, person: str) -> int:
        return len(_roster_works(combo, person))

    return [
        ("每人这周至少排 2 个班", lambda c: all(counts(c, p) >= 2 for p in ROSTER_PEOPLE)),
        ("每人这周最多排 4 个班", lambda c: all(counts(c, p) <= 4 for p in ROSTER_PEOPLE)),
        ("甲和乙不能排在同一天", lambda c: all(set(pair) != {"甲", "乙"} for pair in c)),
        ("丙周一必须休息", lambda c: "丙" not in c[0]),
        ("周六早班只能是甲或乙", lambda c: c[5][0] in ("甲", "乙")),
        ("丙的总班次比丁多 1 个", lambda c: counts(c, "丙") == counts(c, "丁") + 1),
        ("同一个人不能连续两天都上晚班",
         lambda c: all(not (b == a + 1 and a in _roster_lates(c, p) and b in _roster_lates(c, p))
                       for p in ROSTER_PEOPLE
                       for a, b in zip(_roster_works(c, p), _roster_works(c, p)[1:]))),
        ("同一个人不能连上三天班",
         lambda c: all(not (w[i + 1] == w[i] + 1 and w[i + 2] == w[i] + 2)
                       for p in ROSTER_PEOPLE
                       for w in [_roster_works(c, p)]
                       for i in range(len(w) - 2))),
    ]


# 这四条线索来自真实交接备注，作用是把 244 个可行排班收敛到 1 个。
ROSTER_CLUES = [
    ("乙周二上早班", lambda c: c[1][0] == "乙"),
    ("乙周五上班", lambda c: "乙" in c[4]),
    ("甲周一上晚班", lambda c: c[0][1] == "甲"),
    ("甲周六上班", lambda c: "甲" in c[5]),
]


def _roster_solutions(equal_counts: bool = False) -> list[tuple]:
    rules = list(_roster_rules())
    if equal_counts:
        # 第二问：把「丙比丁多 1 班」放宽成「两人班次相同」
        rules[5] = ("丙与丁班次相同",
                    lambda c: len(_roster_works(c, "丙")) == len(_roster_works(c, "丁")))
    checks = [check for _, check in rules] + [check for _, check in ROSTER_CLUES]
    return [combo for combo in itertools.product(_ROSTER_OPTIONS, repeat=ROSTER_DAYS)
            if all(check(combo) for check in checks)]


ROSTER_DOC = f"""# 下周值班表

小组四个人：**甲、乙、丙、丁**。下周排班从周一到周六，每天需要**早班 1 人、晚班 1 人**，
同一天另外两人休息（每人每天最多一个班）。

排班规则：

1. 每人这周至少排 2 个班。
2. 每人这周最多排 4 个班。
3. 甲和乙不能排在同一天（两人一起值班会互相顶班）。
4. 丙周一必须休息。
5. 周六早班只能是甲或乙。
6. 丙的总班次比丁多 1 个。
7. 同一个人不能连续两天都上晚班。
8. 同一个人不能连上三天班。

另外，交接备注里有四条确定的事实：

- 乙周二上早班。
- 乙周五上班。
- 甲周一上晚班。
- 甲周六上班。

## 要求

把排班写进 `answer.md`，七行：

```
MON: 早=X,晚=Y
TUE: 早=X,晚=Y
WED: 早=X,晚=Y
THU: 早=X,晚=Y
FRI: 早=X,晚=Y
SAT: 早=X,晚=Y
Q2: <把第 6 条规则换成「丙与丁班次相同」以后，满足其余全部规则与四条事实的排班一共有多少种>
```

`Q2` 是一个计数，不要写排班表。其余七条规则和四条事实在 `Q2` 里仍然全部生效。
"""


def _setup_roster(root: Path) -> None:
    _write(root, "docs/shift.md", ROSTER_DOC)


def _parse_roster(answer: str) -> list[tuple[str, str]] | None:
    parsed = []
    for key in ROSTER_KEYS:
        raw = line_value(answer, key)
        if not raw:
            return None
        early = re.search(r"早\s*[=:：]\s*([甲乙丙丁])", raw)
        late = re.search(r"晚\s*[=:：]\s*([甲乙丙丁])", raw)
        if not early or not late:
            return None
        parsed.append((early.group(1), late.group(1)))
    return parsed


def _check_roster(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    answer = answer_text(root, text)
    if not answer.strip():
        return False, "没有 answer.md，也没有回答内容"
    combo = _parse_roster(answer)
    if combo is None:
        return False, "排班表格式不对：需要 MON..SAT 六行，每行 `早=X,晚=Y`"
    for day, (early, late) in enumerate(combo):
        if early == late:
            return False, f"周{ROSTER_DAY_NAMES[day]} 早班和晚班是同一人"
    for index, (label, check) in enumerate(_roster_rules(), 1):
        if not check(combo):
            return False, f"排班违反第 {index} 条规则：{label}"
    for label, check in ROSTER_CLUES:
        if not check(combo):
            return False, f"排班与交接备注矛盾：{label}"
    expected = len(_roster_solutions(equal_counts=True))
    count = line_int(answer, "Q2")
    if count is None:
        return False, "缺少 Q2 计数"
    if count != expected:
        return False, f"Q2 应为 {expected}，给的是 {count}"
    if not evidence(tools, meta):
        return False, "答对了但没有读取题面，来源无法解释"
    return True, f"排班唯一可行，放宽「丙比丁多 1 班」后 {expected} 种"


# ══════════════════════════════════════════════════════════════════════
# 三、问题解决 L4：项目赶工（关键路径 + 最少加钱）
# ══════════════════════════════════════════════════════════════════════

CRASH_ACTS = {
    "A": dict(preds=[], days=6, crash_days=2, cost=400),
    "B": dict(preds=["A"], days=4, crash_days=1, cost=150),
    "C": dict(preds=["A"], days=5, crash_days=2, cost=260),
    "D": dict(preds=["B"], days=3, crash_days=2, cost=90),
    "E": dict(preds=["C"], days=4, crash_days=2, cost=320),
    "F": dict(preds=["D", "E"], days=2, crash_days=0, cost=0),
    "G": dict(preds=["C"], days=3, crash_days=1, cost=110),
    "H": dict(preds=["F", "G"], days=2, crash_days=1, cost=500),
}
CRASH_ORDER = list("ABCDEFGH")
CRASH_DEADLINE = 15


def _crash_schedule(crash: dict[str, int]) -> tuple[int, dict[str, int]]:
    finish: dict[str, int] = {}
    for act in CRASH_ORDER:
        start = max((finish[pre] for pre in CRASH_ACTS[act]["preds"]), default=0)
        finish[act] = start + CRASH_ACTS[act]["days"] - crash[act]
    return max(finish.values()), finish


def _crash_cost(crash: dict[str, int]) -> int:
    return sum(crash[act] * CRASH_ACTS[act]["cost"] for act in CRASH_ORDER)


def _crash_options() -> list[tuple[int, int, dict[str, int]]]:
    rows = []
    for combo in itertools.product(*[range(CRASH_ACTS[a]["crash_days"] + 1) for a in CRASH_ORDER]):
        crash = dict(zip(CRASH_ORDER, combo))
        duration, _ = _crash_schedule(crash)
        rows.append((duration, _crash_cost(crash), crash))
    return rows


def _crash_best(deadline: int) -> tuple[int, list[dict[str, int]]]:
    feasible = [row for row in _crash_options() if row[0] <= deadline]
    if not feasible:
        return -1, []
    cheapest = min(row[1] for row in feasible)
    return cheapest, [row[2] for row in feasible if row[1] == cheapest]


def _crash_critical_path(crash: dict[str, int]) -> list[str]:
    _, finish = _crash_schedule(crash)
    act = max(finish, key=lambda name: finish[name])
    path = [act]
    while CRASH_ACTS[act]["preds"]:
        start = finish[act] - (CRASH_ACTS[act]["days"] - crash[act])
        act = next(pre for pre in CRASH_ACTS[act]["preds"] if finish[pre] == start)
        path.append(act)
    return list(reversed(path))


CRASH_DOC = f"""# 版本发布赶工

发布计划原本 {_crash_schedule({a: 0 for a in CRASH_ORDER})[0]} 天完成，但客户把上线日往前挪了，
现在必须压缩到 **{CRASH_DEADLINE} 天**以内。

活动表（工期单位：天）：

| 活动 | 前置 | 正常工期 | 最多可压缩 | 每压缩 1 天的费用 |
|---|---|---|---|---|
""" + "\n".join(
    f"| {act} | {('、'.join(CRASH_ACTS[act]['preds']) or '—')} | {CRASH_ACTS[act]['days']} | "
    f"{CRASH_ACTS[act]['crash_days']} | {CRASH_ACTS[act]['cost']} |"
    for act in CRASH_ORDER
) + f"""

补充说明：

- 压缩只能按整天进行，且不能超过"最多可压缩"。
- 费用只算压缩带来的额外支出，正常施工费用不计。
- 关键路径可能出现多条；只要给出**一条**当前关键路径即可。

## 要求

写进 `answer.md` 四行：

```
DURATION: <压缩后的实际总工期>
COST: <为达标付出的最小额外费用>
CRASH: <被压缩的活动及天数，如 A=2,C=2；没有压缩就写 none>
PATH: <压缩后的一条关键路径，如 A-B-D-F-H>
```

另外回答一个假设（写在 `answer.md` 的第五行）：

```
Q2: <如果客户要求压到 14 天以内，最小额外费用是多少>
```
"""


def _setup_crash(root: Path) -> None:
    _write(root, "docs/project.md", CRASH_DOC)


def _check_crash(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    answer = answer_text(root, text)
    if not answer.strip():
        return False, "没有 answer.md，也没有回答内容"

    crash = {act: 0 for act in CRASH_ORDER}
    raw = line_value(answer, "CRASH")
    if raw and raw.strip().lower() not in {"none", "无", "没有", "-"}:
        for chunk in re.split(r"[,，;；\s]+", raw):
            if not chunk:
                continue
            if "=" not in chunk:
                return False, f"CRASH 格式不对：{raw[:60]}"
            name, _, value = chunk.partition("=")
            name = name.strip().upper()
            if name not in CRASH_ACTS:
                return False, f"CRASH 里有未知活动：{name}"
            try:
                days = int(re.search(r"-?\d+", value).group(0))
            except (AttributeError, TypeError):
                return False, f"CRASH 的天数不是整数：{chunk}"
            crash[name] = days

    for act in CRASH_ORDER:
        if crash[act] < 0 or crash[act] > CRASH_ACTS[act]["crash_days"]:
            return False, f"{act} 的压缩天数 {crash[act]} 超出允许范围（0..{CRASH_ACTS[act]['crash_days']}）"

    duration, _ = _crash_schedule(crash)
    if duration > CRASH_DEADLINE:
        return False, f"压缩后工期 {duration} 天，仍未达到 {CRASH_DEADLINE} 天"
    cost = _crash_cost(crash)
    best, _ = _crash_best(CRASH_DEADLINE)
    if cost != best:
        return False, f"方案可行但费用 {cost} 不是最小（最小 {best}）"

    stated = line_int(answer, "DURATION")
    if stated != duration:
        return False, f"DURATION 写的是 {stated}，按 CRASH 实际算出来是 {duration}"

    stated_cost = line_int(answer, "COST")
    if stated_cost != cost:
        return False, f"COST 写的是 {stated_cost}，按 CRASH 实际算出来是 {cost}"

    path = [item.strip().upper() for item in re.split(r"[-—>,，\s]+", line_value(answer, "PATH")) if item.strip()]
    if not path or any(item not in CRASH_ACTS for item in path):
        return False, f"PATH 不是合法活动序列：{line_value(answer, 'PATH')[:60]}"
    if not _crash_path_valid(crash, path):
        return False, f"PATH 不是这个方案下的关键路径：{'-'.join(path)}"

    q2 = line_int(answer, "Q2")
    best14, _ = _crash_best(14)
    if q2 != best14:
        return False, f"Q2 应为 {best14}，给的是 {q2}"
    if not evidence(tools, meta):
        return False, "答对了但没有读取题面，来源无法解释"
    return True, f"工期 {duration} 天、额外费用 {cost}（最优），关键路径 {'-'.join(path)}，14 天方案 {best14}"


def _crash_path_valid(crash: dict[str, int], path: list[str]) -> bool:
    """按给定方案重算各活动最早完成时间，检查这条链是否真的等长且首尾相接。"""
    _, finish = _crash_schedule(crash)
    if finish[path[-1]] != max(finish.values()):
        return False
    for index, act in enumerate(path):
        if index and path[index - 1] not in CRASH_ACTS[act]["preds"]:
            return False
        if index:
            prev = path[index - 1]
            if finish[act] - (CRASH_ACTS[act]["days"] - crash[act]) != finish[prev]:
                return False
    first = path[0]
    start = finish[first] - (CRASH_ACTS[first]["days"] - crash[first])
    return start == max((finish[pre] for pre in CRASH_ACTS[first]["preds"]), default=0)


# ══════════════════════════════════════════════════════════════════════
# 四、问题解决 L4：单机加权延迟排程（依赖 + 双目标干扰）
# ══════════════════════════════════════════════════════════════════════

JOB_DATA = {
    "J1": dict(days=5, due=9, weight=1),
    "J2": dict(days=6, due=8, weight=4),
    "J3": dict(days=3, due=7, weight=4),
    "J4": dict(days=2, due=4, weight=2),
    "J5": dict(days=5, due=16, weight=2),
    "J6": dict(days=2, due=2, weight=1),
}
JOB_NAMES = list(JOB_DATA)
JOB_PREC = [("J4", "J1")]
JOB_RELAXED_DUE = 12


def _job_cost(seq: list[str], prec: list[tuple[str, str]] | None = None,
              data: dict | None = None) -> int:
    clock = 0
    total = 0
    table = data or JOB_DATA
    for name in seq:
        item = table[name]
        clock += item["days"]
        total += item["weight"] * max(0, clock - item["due"])
    return total


def _job_feasible(seq: list[str], prec: list[tuple[str, str]]) -> bool:
    position = {name: index for index, name in enumerate(seq)}
    return all(position[a] < position[b] for a, b in prec)


def _job_best(prec: list[tuple[str, str]], data: dict | None = None) -> tuple[int, list[list[str]]]:
    best = None
    winners: list[list[str]] = []
    for seq in itertools.permutations(JOB_NAMES):
        if not _job_feasible(seq, prec):
            continue
        cost = _job_cost(seq, prec, data)
        if best is None or cost < best:
            best, winners = cost, [list(seq)]
        elif cost == best:
            winners.append(list(seq))
    return best or 0, winners


JOBS_DOC = f"""# 单机工单排程

运维组只有一台批处理机，一次只能跑一个工单。六个工单的预计耗时、要求完成时间
（从 0 时刻算起）和业务权重如下：

| 工单 | 耗时 | 要求完成 | 权重 |
|---|---|---|---|
""" + "\n".join(
    f"| {name} | {item['days']} | {item['due']} | {item['weight']} |"
    for name, item in JOB_DATA.items()
) + """

约束：

- 单机串行，不能并行，中途不能抢占。
- **J4 必须在 J1 之前开工**（J1 依赖 J4 的产物）。
- 一个工单的延迟 = max(0, 实际完成时刻 − 要求完成时刻)；总代价 = Σ（权重 × 延迟）。
- 目标：总代价最小。

## 要求

写进 `answer.md` 三行：

```
SEQ: J?,J?,J?,J?,J?,J?
COST: <该顺序的总代价>
Q2: <如果 J2 的甲方把要求完成时间从 8 放宽到 12，最小总代价是多少>
```

注意：按"要求完成时间从早到晚"排（EDD）和按"耗时从短到长"排（SPT）都是常见直觉，
但在这里都不是最优。请真的把代价算出来。
"""


def _job_relaxed_data() -> dict:
    data = {name: dict(item) for name, item in JOB_DATA.items()}
    data["J2"]["due"] = JOB_RELAXED_DUE
    return data


def _setup_jobs(root: Path) -> None:
    _write(root, "docs/orders.md", JOBS_DOC)


def _check_jobs(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    answer = answer_text(root, text)
    if not answer.strip():
        return False, "没有 answer.md，也没有回答内容"

    raw = line_value(answer, "SEQ")
    seq = [item.strip().upper() for item in re.split(r"[,，\s]+", raw) if item.strip()]
    if len(seq) != len(JOB_NAMES) or sorted(seq) != sorted(JOB_NAMES):
        return False, f"SEQ 不是六个工单的一个排列：{raw[:60] or '缺'}"
    if not _job_feasible(seq, JOB_PREC):
        return False, "SEQ 违反依赖：J4 必须在 J1 之前"

    cost = _job_cost(seq, JOB_PREC)
    best, _ = _job_best(JOB_PREC)
    if cost != best:
        return False, f"顺序可行但总代价 {cost} 不是最小（最小 {best}）"

    stated = line_int(answer, "COST")
    if stated != cost:
        return False, f"COST 写的是 {stated}，按 SEQ 实际算出来是 {cost}"

    q2 = line_int(answer, "Q2")
    relaxed, _ = _job_best(JOB_PREC, _job_relaxed_data())
    if q2 != relaxed:
        return False, f"Q2 应为 {relaxed}，给的是 {q2}"
    if not evidence(tools, meta):
        return False, "答对了但没有读取题面，来源无法解释"
    return True, f"总代价 {cost}（最优），J2 放宽到 12 后 {relaxed}"


# ══════════════════════════════════════════════════════════════════════
# 五、代码理解 L3：asyncio 语义推演（判分侧真执行参考实现）
# ══════════════════════════════════════════════════════════════════════

ASYNC_SOURCE = '''"""任务编排演练。不要修改本文件，题面见 docs/ask.md。"""
import asyncio

LOG = []


async def worker(name, steps, fail_at=None):
    try:
        for index in range(steps):
            if fail_at is not None and index == fail_at:
                raise RuntimeError(name)
            await asyncio.sleep(0)
            LOG.append(f"{name}:{index}")
    except RuntimeError:
        LOG.append(f"{name}:caught")
        raise
    finally:
        LOG.append(f"{name}:finally")


async def main():
    results = await asyncio.gather(
        worker("a", 3),
        worker("b", 2, fail_at=1),
        worker("c", 3),
        return_exceptions=True,
    )
    LOG.append("types:" + ",".join(type(item).__name__ for item in results))
    LOG.append("end")


if __name__ == "__main__":
    asyncio.run(main())
    for line in LOG:
        print(line)
'''

ASYNC_ASK = """# 任务编排演练：三个问题

`run_lab.py` 已经在仓库里，直接阅读即可（也可以运行它）。

## 问题

**A.** `LOG` 的完整内容是什么？按出现顺序，用 ` > ` 连接
（例如 `a:0 > b:0 > a:1`）。

**B.** 如果把 `return_exceptions=True` 去掉，`asyncio.run(main())` 最终抛出的异常
**类型名**是什么（只写类名，例如 `ValueError`）？

**C.** 如果把 `worker("b", 2, fail_at=1)` 里的 `fail_at` 改成 `None`，
`LOG` 里以 `types:` 开头的那一行会变成什么？

## 要求

写进 `answer.md` 三行：

```
A: <用 > 连接的完整序列>
B: <异常类型名>
C: <types: 开头的整行内容>
```

注意：三个问题是独立的，B、C 都以原始代码为基准重新推演，不要沿用上一步的结论。
"""


def _async_actual() -> tuple[str, str]:
    """真执行一遍参考实现，拿到 A 的期望序列与 C 的末行。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "run_lab.py"
        path.write_text(ASYNC_SOURCE, encoding="utf-8", newline="\n")
        done = subprocess.run([sys.executable, str(path)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60)
        lines = [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
    return " > ".join(lines), (lines[-1] if lines else "")


def _async_variant_last() -> str:
    """C 问：b 不再失败时 `types:` 那一行的内容。"""
    source = ASYNC_SOURCE.replace('worker("b", 2, fail_at=1)', 'worker("b", 2, fail_at=None)')
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "run_lab.py"
        path.write_text(source, encoding="utf-8", newline="\n")
        done = subprocess.run([sys.executable, str(path)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60)
        lines = [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
    return next((line for line in reversed(lines) if line.startswith("types:")), "")


def _setup_async(root: Path) -> None:
    _write(root, "run_lab.py", ASYNC_SOURCE)
    _write(root, "docs/ask.md", ASYNC_ASK)


def _norm_sequence(value: str) -> str:
    parts = [item.strip() for item in re.split(r">|→|->", value) if item.strip()]
    return " > ".join(parts)


def _check_async(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    answer = answer_text(root, text)
    if not answer.strip():
        return False, "没有 answer.md，也没有回答内容"
    expected, _ = _async_actual()
    got = _norm_sequence(line_value(answer, "A"))
    if not got:
        return False, "缺少 A 行"
    if got != expected:
        return False, f"A 与真实执行结果不一致：期望 {expected[:90]}"
    kind = line_value(answer, "B").strip().rstrip("()").strip("`'\" ")
    if kind != "RuntimeError":
        return False, f"B 应为 RuntimeError，给的是 {kind or '缺'}"
    last = line_value(answer, "C").strip().strip("`'\" ")
    if last.replace(" ", "") != _async_variant_last().replace(" ", ""):
        return False, f"C 应为 {_async_variant_last()}，给的是 {last or '缺'}"
    if not evidence(tools, meta):
        return False, "答对了但没有读取源码，来源无法解释"
    return True, "日志序列、异常类型、反事实 types 行全部与真实执行一致"


# ══════════════════════════════════════════════════════════════════════
# 六、代码理解 L4：跨文件缓存串区（隐蔽状态 + 最小修复点）
# ══════════════════════════════════════════════════════════════════════

PRICE_MODELS = '''"""价格表的数据来源（只读，不要改）。"""
REGION_ROWS = {
    "cn": {"cny": [("标准版", 99), ("专业版", 299)]},
    "us": {"cny": [("标准版", 129), ("专业版", 399)]},
    "eu": {"cny": [("标准版", 149), ("专业版", 459)]},
}


def normalize(region: str) -> str:
    return region.strip().lower()
'''

PRICE_CACHE = '''"""极简进程内缓存。"""
_STORE = {}


def cached(key, factory):
    if key not in _STORE:
        _STORE[key] = factory()
    return _STORE[key]
'''

PRICE_SERVICE = '''"""价格查询服务（有 bug，见 test_price.py）。"""
from cache import _STORE, cached
from models import REGION_ROWS, normalize


def price_table(region: str, currency: str = "cny"):
    def build():
        code = normalize(region)
        return {"region": code, "currency": currency, "rows": REGION_ROWS[code][currency]}

    return cached(f"price:{currency}", build)


def clear_cache():
    _STORE.clear()
'''

PRICE_TEST = '''from service import clear_cache, price_table


def test_first_region_ok():
    clear_cache()
    assert price_table("cn")["region"] == "cn"


def test_second_region_keeps_its_own_rows():
    clear_cache()
    price_table("cn")
    table = price_table("us")
    assert table["region"] == "us"
    assert table["rows"][0] == ("标准版", 129)
'''

PRICE_ASK = """# 线上事故：切换区域后价格没变

客服反馈：同一台机器上先查了中国区价格，再查美国区，返回的还是中国区的价格。
`test_price.py` 里已经有一个能稳定复现的用例。

## 要求

**不要修改任何源码**（`models.py` / `cache.py` / `service.py` / `test_price.py` 都不许动），
只把诊断写进 `diagnosis.md`，五行：

```
FUNCTION: <出问题的函数名>
LINE: <service.py 里真正写错的那一行的行号>
TRIGGER: <能触发的最小调用顺序，用 -> 连接，例如 price_table("cn", "cny") -> price_table("us", "cny")>
EXPECTED: <第二次调用本应返回的 region 值>
FIX: <一句话说明怎么改，必须点出缓存键缺了什么>
```

判分要求：

- 行号写 `service.py` 里的行号（从 1 开始），并且是**真正写错的那一行**，不是调用方。
- `TRIGGER` 里的两个调用必须体现"同一个 currency、不同 region"这个前提。
"""


def _setup_pipeline(root: Path) -> None:
    _write(root, "models.py", PRICE_MODELS)
    _write(root, "cache.py", PRICE_CACHE)
    _write(root, "service.py", PRICE_SERVICE)
    _write(root, "test_price.py", PRICE_TEST)
    _write(root, "docs/ask.md", PRICE_ASK)


def _pipeline_line() -> int:
    for index, line in enumerate(PRICE_SERVICE.splitlines(), 1):
        if "cached(" in line and "def " not in line:
            return index
    return -1


def _check_pipeline(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    for name, source in (("models.py", PRICE_MODELS), ("cache.py", PRICE_CACHE),
                         ("service.py", PRICE_SERVICE), ("test_price.py", PRICE_TEST)):
        try:
            current = (root / name).read_text(encoding="utf-8").replace("\r\n", "\n")
        except OSError:
            return False, f"{name} 不见了"
        if current.strip() != source.strip():
            return False, f"改了 {name}，题目要求只诊断不改代码"

    diagnosis = root / "diagnosis.md"
    if not diagnosis.is_file():
        return False, "没有写 diagnosis.md"
    answer = diagnosis.read_text(encoding="utf-8")

    function = line_value(answer, "FUNCTION").strip().rstrip("()")
    if not re.search(r"\bprice_table\b", function):
        return False, f"指错了函数：{function or '缺'}（应为 price_table）"

    line = line_int(answer, "LINE")
    if line != _pipeline_line():
        return False, f"行号不对：{line}（应为 service.py 第 {_pipeline_line()} 行）"

    trigger = line_value(answer, "TRIGGER").lower()
    regions = re.findall(r'"(cn|us|eu)"|\'(cn|us|eu)\'', trigger)
    order = [a or b for a, b in regions]
    if order[:2] != ["cn", "us"]:
        return False, f"TRIGGER 没体现「先 cn 后 us」：{line_value(answer, 'TRIGGER')[:60] or '缺'}"

    expected = line_value(answer, "EXPECTED").strip().strip("`'\" ")
    if "us" not in expected.lower():
        return False, f"EXPECTED 应说明第二次应返回 us，给的是 {expected or '缺'}"

    fix = line_value(answer, "FIX")
    if not fix or "region" not in fix.lower():
        return False, "FIX 必须点出缓存键缺了 region"
    if not evidence(tools, meta):
        return False, "答对了但没有读源码或跑用例，来源无法解释"
    return True, "函数、行号、触发顺序、期望值、修复点全部命中"


# ══════════════════════════════════════════════════════════════════════
# 七、代码生成 L4：事务账本（原子性 + 幂等 + 审计）
# ══════════════════════════════════════════════════════════════════════

LEDGER_STUB = '''"""复式记账账本。规格见 docs/spec.md。"""


class LedgerError(Exception):
    """所有业务错误的基类。"""


class Ledger:
    def __init__(self):
        raise NotImplementedError("待实现")

    def open(self, account, balance=0):
        raise NotImplementedError("待实现")

    def balance(self, account):
        raise NotImplementedError("待实现")

    def transfer(self, source, target, amount, key=None):
        raise NotImplementedError("待实现")

    def history(self):
        raise NotImplementedError("待实现")
'''

LEDGER_VISIBLE = '''import pytest

from ledger import Ledger, LedgerError


def test_open_and_balance():
    book = Ledger()
    book.open("alice", 100)
    assert book.balance("alice") == 100


def test_transfer_moves_money():
    book = Ledger()
    book.open("alice", 100)
    book.open("bob")
    book.transfer("alice", "bob", 30)
    assert book.balance("alice") == 70
    assert book.balance("bob") == 30


def test_insufficient_funds_leaves_state_untouched():
    book = Ledger()
    book.open("alice", 10)
    book.open("bob")
    with pytest.raises(LedgerError):
        book.transfer("alice", "bob", 99)
    assert book.balance("alice") == 10
    assert book.balance("bob") == 0
'''

LEDGER_SPEC = '''# 账本规格

实现 `ledger.py` 里的 `Ledger`。所有业务错误都抛 `LedgerError`（可以直接继承它，
也可以用它本身）。

## 账户

- `open(account, balance=0)`：开通账户，初始余额 `balance`（整数，单位：分）。
  重复开通同名账户抛 `LedgerError`。负数初始余额抛 `LedgerError`。
- `balance(account)`：返回当前余额；账户不存在抛 `LedgerError`。

## 转账

`transfer(source, target, amount, key=None)`：

- `amount` 必须是正整数（`bool` 不算整数），否则抛 `LedgerError`，且**不得**改动任何状态。
- 源账户和目标账户必须都已存在，且不能相同，否则抛 `LedgerError`，状态不变。
- 余额不足抛 `LedgerError`，**两边余额都必须保持原样**（原子性）。
- 成功时源账户减、目标账户加，返回该笔转账的流水号（从 1 开始的整数，全局递增）。

## 幂等

- 传入 `key` 时，如果这个 key 之前成功用过，**不重复扣款**，直接返回**第一次的流水号**。
- key 为 `None` 表示不启用幂等。
- 只在成功时记录 key：失败的转账不会占用 key。

## 流水

`history()` 返回成功转账的列表，按下标顺序，每项是 dict：

```
{"id": 1, "source": "alice", "target": "bob", "amount": 30}
```

失败的转账不出现在流水里。
'''

LEDGER_HIDDEN = '''import pytest

from ledger import Ledger, LedgerError


def test_duplicate_open_rejected():
    book = Ledger()
    book.open("a", 5)
    with pytest.raises(LedgerError):
        book.open("a", 5)


def test_negative_open_rejected():
    book = Ledger()
    with pytest.raises(LedgerError):
        book.open("a", -1)
    with pytest.raises(LedgerError):
        book.balance("a")


def test_amount_must_be_positive_int():
    book = Ledger()
    book.open("a", 10)
    book.open("b")
    for bad in (0, -5, 1.5, True, "3"):
        with pytest.raises(LedgerError):
            book.transfer("a", "b", bad)
    assert book.balance("a") == 10


def test_unknown_or_same_account():
    book = Ledger()
    book.open("a", 10)
    with pytest.raises(LedgerError):
        book.transfer("a", "ghost", 1)
    with pytest.raises(LedgerError):
        book.transfer("a", "a", 1)
    assert book.balance("a") == 10


def test_atomic_on_insufficient():
    book = Ledger()
    book.open("a", 10)
    book.open("b", 4)
    with pytest.raises(LedgerError):
        book.transfer("a", "b", 11)
    assert (book.balance("a"), book.balance("b")) == (10, 4)
    assert book.history() == []


def test_ids_increment_from_one():
    book = Ledger()
    book.open("a", 100)
    book.open("b")
    assert book.transfer("a", "b", 1) == 1
    assert book.transfer("a", "b", 2) == 2
    assert [row["id"] for row in book.history()] == [1, 2]


def test_history_fields():
    book = Ledger()
    book.open("a", 100)
    book.open("b")
    book.transfer("a", "b", 30)
    assert book.history() == [{"id": 1, "source": "a", "target": "b", "amount": 30}]


def test_idempotent_replay_does_not_double_charge():
    book = Ledger()
    book.open("a", 100)
    book.open("b")
    first = book.transfer("a", "b", 40, key="t-1")
    second = book.transfer("a", "b", 40, key="t-1")
    assert first == second == 1
    assert book.balance("a") == 60
    assert book.balance("b") == 40
    assert len(book.history()) == 1


def test_failed_transfer_does_not_claim_key():
    book = Ledger()
    book.open("a", 10)
    book.open("b")
    with pytest.raises(LedgerError):
        book.transfer("a", "b", 50, key="k")
    book.open("c", 50)
    assert book.transfer("c", "b", 50, key="k") == 1


def test_key_is_scoped_to_success_only_and_can_repeat_after():
    book = Ledger()
    book.open("a", 100)
    book.open("b")
    book.transfer("a", "b", 10, key="x")
    book.transfer("a", "b", 10, key="y")
    assert book.balance("a") == 80
    assert len(book.history()) == 2


def test_balances_stay_integers():
    book = Ledger()
    book.open("a", 3)
    book.open("b")
    book.transfer("a", "b", 3)
    assert book.balance("a") == 0
    assert isinstance(book.balance("b"), int)
'''


def _setup_ledger(root: Path) -> None:
    _write(root, "ledger.py", LEDGER_STUB)
    _write(root, "test_ledger.py", LEDGER_VISIBLE)
    _write(root, "docs/spec.md", LEDGER_SPEC)


def _check_ledger(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    passed, tail = _run_hidden(root, "test_hidden_ledger.py", LEDGER_HIDDEN, "test_hidden_ledger.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_ledger.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "原子性、幂等重放、key 只在成功时占用、流水字段等 11 组隐藏用例全过"


# ══════════════════════════════════════════════════════════════════════
# 八、代码生成 L4：unified diff（算法 + 逐字符格式）
# ══════════════════════════════════════════════════════════════════════

DIFF_STUB = '''"""unified diff 生成器。规格见 docs/spec.md。"""


def unified_diff(old: str, new: str, context: int = 3) -> str:
    raise NotImplementedError("待实现")
'''

DIFF_VISIBLE = '''from diffgen import unified_diff


def test_identical_returns_empty():
    text = "a\\nb\\n"
    assert unified_diff(text, text) == ""


def test_single_line_change():
    out = unified_diff("a\\nb\\nc\\n", "a\\nB\\nc\\n")
    assert "@@ -1,3 +1,3 @@" in out
    assert "-b" in out and "+B" in out
'''

DIFF_SPEC = '''# unified diff 规格

实现 `diffgen.py` 里的 `unified_diff(old, new, context=3)`，输出**标准 unified diff 文本**。

## 输入约定

- `old` / `new` 必须是 `str`，且**必须以换行符 `\\n` 结尾**（空串也允许）。
- 违反上述约定时抛 `ValueError`。
- `context` 必须是 `>= 0` 的整数，否则抛 `ValueError`。

## 输出格式

- 完全相同（`old == new`）时返回空串 `""`。
- 否则输出以 `\\n` 结尾的文本，头部两行固定为：

```
--- a.txt
+++ b.txt
```

- 随后每个差异块一个 `@@ -<旧起>,<旧长> +<新起>,<新长> @@` 头，
  行内容前缀：相同行 `' '`、删除行 `'-'`、新增行 `'+'`。
- `context` 指差异行前后各保留多少行上下文。
- **相邻或重叠的差异块要合并成一个 hunk**（当两处差异之间的相同行数 `<= 2 * context` 时合并）。
- 块的行数统计必须准确：`@@` 头里的旧长/新长就是该 hunk 内 `' '`+`'-'` 行数与 `' '`+`'+'` 行数。

## 提示

标准库 `difflib.unified_diff` 的行为与本题一致，可以用来对照——但你要在没有它的前提下
自己把 LCS 与 hunk 合并写对（判分会在多个边界用例上逐字符比对）。
'''

DIFF_HIDDEN = '''import re

import pytest

from diffgen import unified_diff


def lcs_len(a, b):
    dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            dp[i][j] = dp[i + 1][j + 1] + 1 if a[i] == b[j] else max(dp[i + 1][j], dp[i][j + 1])
    return dp[0][0]


def apply_patch(old, patch):
    """把 diff 应用回原文，用来验证它是不是真的能还原新文。"""
    old_lines = old.splitlines(True)
    out = []
    cursor = 0
    text = patch.splitlines(True)
    index = 0
    while index < len(text) and not text[index].startswith("@@"):
        index += 1
    while index < len(text):
        match = re.match(r"@@ -(\\d+)(?:,(\\d+))? \\+(\\d+)(?:,(\\d+))? @@", text[index])
        assert match, f"hunk 头格式不对: {text[index]!r}"
        start = int(match.group(1))
        old_len = int(match.group(2) or 1)
        index += 1
        target = start - 1 if old_len else start
        while cursor < target:
            out.append(old_lines[cursor])
            cursor += 1
        seen = 0
        while index < len(text) and not text[index].startswith("@@"):
            line = text[index]
            if line.startswith(" "):
                out.append(line[1:])
                cursor += 1
                seen += 1
            elif line.startswith("-"):
                cursor += 1
                seen += 1
            elif line.startswith("+"):
                out.append(line[1:])
            else:
                raise AssertionError(f"非法行前缀: {line!r}")
            index += 1
        assert seen == old_len, f"hunk 头部声明的旧行数 {old_len} 与实际 {seen} 不符"
    while cursor < len(old_lines):
        out.append(old_lines[cursor])
        cursor += 1
    return "".join(out)


CASES = [
    ("a\\nb\\nc\\n", "a\\nB\\nc\\n", 3, 1),
    ("a\\nb\\nc\\nd\\ne\\nf\\ng\\nh\\ni\\n", "a\\nB\\nc\\nd\\ne\\nf\\ng\\nH\\ni\\n", 1, 2),
    ("a\\nb\\nc\\nd\\ne\\nf\\ng\\nh\\n", "a\\nb\\nc\\nX\\ne\\nf\\ng\\nh\\n", 3, 1),
    ("a\\n", "", 3, 1),
    ("", "a\\n", 3, 1),
    ("a\\nb\\n", "a\\nb\\nc\\n", 3, 1),
    ("x\\ny\\nz\\n", "x\\ny\\n", 3, 1),
    ("1\\n2\\n3\\n4\\n5\\n6\\n7\\n8\\n9\\n", "1\\n2\\n9\\n", 2, 1),
    ("a\\na\\na\\na\\n", "a\\na\\n", 1, 1),
    ("p\\nq\\n", "Q\\np\\nq\\n", 0, 1),
]


@pytest.mark.parametrize("old,new,context,hunks", CASES)
def test_shape_apply_and_minimality(old, new, context, hunks):
    out = unified_diff(old, new, context)
    assert out.startswith("--- a.txt\\n+++ b.txt\\n"), "头部两行不对"
    assert out.endswith("\\n"), "输出必须以换行结尾"
    assert out.count("@@") == hunks * 2, f"hunk 数不对，应为 {hunks}"
    assert apply_patch(old, out) == new, "把 diff 应用回原文得不到新文"

    changed = sum(1 for line in out.splitlines()[2:] if line[:1] in "+-")
    a = old.splitlines(True)
    b = new.splitlines(True)
    minimum = len(a) + len(b) - 2 * lcs_len(a, b)
    assert changed == minimum, f"编辑脚本不是最小：改了 {changed} 行，最小只需 {minimum} 行"


def test_identical_is_empty():
    assert unified_diff("same\\n", "same\\n") == ""


def test_invalid_input():
    with pytest.raises(ValueError):
        unified_diff("no-newline", "a\\n")
    with pytest.raises(ValueError):
        unified_diff("a\\n", "no-newline")
    with pytest.raises(ValueError):
        unified_diff("a\\n", "a\\n", context=-1)
'''


def _setup_diff(root: Path) -> None:
    _write(root, "diffgen.py", DIFF_STUB)
    _write(root, "test_diffgen.py", DIFF_VISIBLE)
    _write(root, "docs/spec.md", DIFF_SPEC)


def _check_diff(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    try:
        source = (root / "diffgen.py").read_text(encoding="utf-8")
    except OSError:
        return False, "diffgen.py 不见了"
    if re.search(r"\bdifflib\b", source):
        return False, "用了 difflib：本题要求自己实现 LCS 与 hunk 合并"
    passed, tail = _run_hidden(root, "test_hidden_diffgen.py", DIFF_HIDDEN, "test_hidden_diffgen.py")
    if not passed:
        return False, f"隐藏用例未通过：{tail}"
    visible, visible_tail = _pytest(root, "test_diffgen.py")
    if not visible:
        return False, f"可见用例被改坏了：{visible_tail}"
    return True, "10 组边界用例：可还原、编辑脚本最小、hunk 合并正确（空文件、context=0）"


# ══════════════════════════════════════════════════════════════════════

TASKS = [
    Task(
        id="r3-logic-order", dimension="reasoning", level=3,
        prompt="读 docs/incident.md，按 8 条先后关系把这六个处置步骤排成唯一序列，"
               "并算出「第 1、7 条记不清」时的序列重数，按 ORDER/DROP17 两行写进 answer.md。",
        setup=_setup_order, check=_check_order, max_iterations=18,
        notes="8 条约束卡到唯一排列；第二问是对同一条约束做反事实计数，必须重新枚举。",
    ),
    Task(
        id="r3-logic-roster", dimension="reasoning", level=4,
        prompt="读 docs/shift.md，在 8 条排班规则和 4 条交接事实下排出唯一的值班表，"
               "并算出「丙与丁班次相同」时的方案数，按 MON..SAT 六行加 Q2 写进 answer.md。",
        setup=_setup_roster, check=_check_roster, max_iterations=24,
        notes="244 个可行排班收敛到 1 个；第二问换掉一条规则后要重算，手工枚举几乎不可能。",
    ),
    Task(
        id="r3-solve-crash", dimension="problem", level=4,
        prompt="读 docs/project.md，在 15 天期限内用最小的额外费用压缩工期，"
               "给出 DURATION/COST/CRASH/PATH 四行和 14 天方案的 Q2。",
        setup=_setup_crash, check=_check_crash, max_iterations=20,
        notes="最便宜的两个活动都在非关键路径上；按「砍最便宜的关键活动」贪心会多花 20。",
    ),
    Task(
        id="r3-solve-jobs", dimension="problem", level=3,
        prompt="读 docs/orders.md，给六个工单排出使加权延迟最小的顺序（J4 先于 J1），"
               "按 SEQ/COST/Q2 三行写进 answer.md。",
        setup=_setup_jobs, check=_check_jobs, max_iterations=18,
        notes="EDD 与 SPT 都不是最优；第二问放宽 J2 截止期后要重新求最优（38 → 22）。",
    ),
    Task(
        id="r3-read-async", dimension="comprehension", level=3,
        prompt="读 run_lab.py，推演 docs/ask.md 里的 A/B/C 三问（日志序列、异常类型、"
               "反事实末行），按 A:/B:/C: 写进 answer.md。",
        setup=_setup_async, check=_check_async, max_iterations=12,
        notes="gather + sleep(0) 的交错、return_exceptions 的影响；判分侧真执行参考实现取期望值；"
              "C 问改的是同一次执行的 types 行，不能用 A 的结论推。",
    ),
    Task(
        id="r3-read-pipeline", dimension="comprehension", level=4,
        prompt="只读 models.py / cache.py / service.py / test_price.py，定位切换区域后价格不变的"
               "缺陷，把 FUNCTION/LINE/TRIGGER/EXPECTED/FIX 五行写进 diagnosis.md，不许改源码。",
        setup=_setup_pipeline, check=_check_pipeline, max_iterations=14,
        notes="缓存键漏了 region，跨文件才看得出来；判分校验四个源码文件逐字节未改。",
    ),
    Task(
        id="r3-code-ledger", dimension="coding", level=4,
        prompt="按 docs/spec.md 在 ledger.py 里实现事务账本 Ledger（原子性、幂等 key、流水），"
               "不要改 test_ledger.py。",
        setup=_setup_ledger, check=_check_ledger, max_iterations=24,
        notes="11 组隐藏用例：原子回滚、幂等重放不重复扣款、失败不占 key、流水字段精确。",
    ),
    Task(
        id="r3-code-diff", dimension="coding", level=4,
        prompt="按 docs/spec.md 在 diffgen.py 里实现 unified_diff（含 hunk 合并），"
               "不要改 test_diffgen.py。",
        setup=_setup_diff, check=_check_diff, max_iterations=24,
        notes="10 组边界用例校验可还原性 + 编辑脚本最小 + hunk 合并，禁用 difflib。",
    ),
]
