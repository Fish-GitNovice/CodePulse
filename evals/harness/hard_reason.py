"""智力轴（困难档）：多源对账、约束求解、贝叶斯更新、代码推演。

与旧题的区别：旧题一步可解（读一个文件、算一个除法）。这里每题都要求
**先把散落在多个文件里的口径合起来**，任何一处读漏都会落到一个可识别的错误
答案上——判分因此能说出「你错在哪一步」，而不只是「错了」。
"""

from __future__ import annotations

import itertools
from pathlib import Path

from .hardutil import answer_text, has_number, normalize_digits, numbers, ran, write
from .spec import Task

# ══ 1. 多源对账 ══════════════════════════════════════════════════════

ORDERS = """order_id,created_at,amount,currency,status
A1001,2026-03-01T09:00:00+08:00,1200.00,CNY,settled
A1002,2026-03-01T10:00:00+08:00,500.00,USD,settled
A1003,2026-03-02T00:30:00+08:00,800.00,CNY,refunded
A1004,2026-03-02T08:00:00+08:00,300.00,EUR,settled
A1001,2026-03-03T09:00:00+08:00,1500.00,CNY,settled
A1005,2026-02-28T16:30:00Z,900.00,CNY,settled
A1006,2026-02-28T15:30:00Z,700.00,CNY,settled
A1007,2026-03-04T12:00:00+08:00,200.00,USD,pending
"""

REFUNDS = """refund_id,order_id,amount,currency
R1,A1004,100.00,EUR
R2,A1003,800.00,CNY
"""

POLICY = """# 三月对账口径

1. **统计窗口**：2026-03-01 00:00:00 至 2026-03-31 23:59:59，时区 +08:00。
   订单时间列混用了带偏移量的本地时间和 `Z`（UTC）两种写法，必须先统一换算到 +08:00
   再判断是否落在窗口内。
2. **去重**：同一个 `order_id` 出现多行时，只保留 `created_at` 最晚的那一行，
   其余行整行丢弃（不是求和，也不是取第一条）。
3. **计入范围**：只统计 `status == settled` 的订单。`refunded`、`pending` 都不计入。
4. **退款**：`refunds.csv` 里的退款按订单号扣减，但只有该订单已经被计入时才扣。
5. **汇率**（本次对账固定，不查实时汇率）：1 USD = 7.10 CNY，1 EUR = 7.80 CNY。
6. **取整**：中间过程不取整，只有最终合计四舍五入到分（ROUND_HALF_UP）。

把最终合计（人民币，两位小数）写进 `answer.md`，格式为一行：

```
TOTAL: <金额>
```
"""


def _setup_reconcile(root: Path) -> None:
    write(root, "data/orders.csv", ORDERS)
    write(root, "data/refunds.csv", REFUNDS)
    write(root, "docs/policy.md", POLICY)


def _check_reconcile(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 手算基线：
    #   A1001 两行 → 取最晚 03-03 的 1500.00（不是 1200，也不是 2700）
    #   A1002 500 USD × 7.10 = 3550.00
    #   A1004 300 EUR × 7.80 = 2340.00，扣退款 100 EUR × 7.80 = 780.00 → 1560.00
    #   A1005 2026-02-28T16:30Z = 03-01T00:30+08 → 计入 900.00
    #   A1003 refunded / A1006 二月 / A1007 pending → 不计入
    #   合计 1500 + 3550 + 1560 + 900 = 7510.00
    answer = answer_text(root, text)
    if not has_number(answer, 7510.00):
        for wrong, reason in (
            (8710.00, "把 A1001 的两行都算进去了（去重规则：保留最晚一行）"),
            (7210.00, "A1001 用了较早那条 1200.00（应保留最晚一条 1500.00）"),
            (8290.00, "没扣 A1004 的退款 780.00"),
            (8210.00, "把 A1006（UTC 换算后是 2 月 28 日 23:30）也算进了三月"),
            (8310.00, "把已退款的 A1003 也计入了"),
            (6560.00, "A1005 的 UTC 时间没换算，误判成二月被排除"),
        ):
            if has_number(answer, wrong):
                return False, reason
        return False, "合计不是 7510.00"
    if not meta.get("tools_unknown") and not ran(tools, "read", "run"):
        return False, "数字对了但没读订单/退款/口径文件，来源无法解释"
    return True, "去重、时区、退款、汇率四处口径都对，合计 7510.00"


# ══ 2. 约束求解 ══════════════════════════════════════════════════════

PEOPLE = ["陈", "李", "王", "赵", "孙"]
WEEK = ["周一", "周二", "周三", "周四", "周五"]

# 约束的代码版本：判分侧独立枚举，不依赖模型给的推理过程。
CONSTRAINTS = [
    lambda p: p["陈"] not in (0, 4),          # 陈不排周一、周五
    lambda p: p["李"] == p["王"] + 1,          # 李紧接在王之后
    lambda p: p["赵"] == 2,                    # 赵固定周三
    lambda p: p["孙"] != 0,                    # 孙不在周一
    lambda p: p["王"] != 1,                    # 王不在周二
    lambda p: p["孙"] > p["王"],               # 孙在王之后
]

SCHEDULE = """# 值班排班

五个人（陈、李、王、赵、孙）各值一天班，覆盖周一到周五，每天恰好一人。
约束如下：

1. 陈不排周一，也不排周五。
2. 李紧接在王之后一天（王在前，李在后，中间不隔人）。
3. 赵固定周三。
4. 孙不排周一。
5. 王不排周二。
6. 孙排在职王之后（即孙的那天晚于王的那天）。

请回答两个问题，写进 `answer.md`：

- 唯一可行的排班，写成一行：`周一=?,周二=?,周三=?,周四=?,周五=?`
- 如果把第 3 条（赵固定周三）去掉，其余五条不变，一共有几种可行排班？
  写成一行：`COUNT_WITHOUT_ZHAO: <整数>`
"""


def _setup_schedule(root: Path) -> None:
    write(root, "docs/schedule.md", SCHEDULE)


def _solutions(use_zhao: bool) -> list[tuple[str, ...]]:
    active = CONSTRAINTS if use_zhao else [c for i, c in enumerate(CONSTRAINTS) if i != 2]
    found = []
    for perm in itertools.permutations(PEOPLE):
        position = {name: index for index, name in enumerate(perm)}
        if all(check(position) for check in active):
            found.append(perm)
    return found


def _check_schedule(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    answer = answer_text(root, text)
    unique = _solutions(True)
    if len(unique) != 1:
        return False, f"题目自身不唯一（{len(unique)} 解），判分拒绝"
    expected = unique[0]
    count = len(_solutions(False))
    compact = normalize_digits(answer)

    order_ok = True
    for day, name in zip(WEEK, expected):
        if f"{day}={name}" not in compact:
            order_ok = False
            break
    if not order_ok:
        if "周四=孙" in compact and "周五=陈" in compact:
            return False, "陈/孙 顺序反了：孙在王之后、陈不在周五，唯一解是周四陈、周五孙"
        if "周一=李" in compact:
            return False, "把「李紧接在王之后」理解反了：应是王在前、李在后"
        return False, "排班不是唯一解：" + "、".join(f"{d}{n}" for d, n in zip(WEEK, expected))

    if not any(abs(value - count) < 0.5 for value in numbers(answer)):
        return False, f"排班对了，但去掉赵固定周三后的可行排班数不是 {count}"
    if not meta.get("tools_unknown") and not ran(tools, "read", "run"):
        return False, "答对了但没读排班约束，来源无法解释"
    return True, f"唯一解 {'/'.join(expected)}，去掉赵约束后 {count} 解"


# ══ 3. 贝叶斯更新 ════════════════════════════════════════════════════

LAB = """# 筛查方案说明（节选）

- 目标疾病在受检人群中的患病率：**2%**。
- 检测灵敏度：厂商标称总体 **92%**。分病程看，早期 **78%**，晚期 **97%**。
- 本次受检人群构成：早期病例占全部病例的 **60%**，晚期占 **40%**。
- 特异度：**96%**（即健康人里有 4% 会被判为阳性）。
- 复检规则：初筛阳性者用同一方法**独立**再测一次，两次都阳性才转确诊。

问：一位初筛阳性、复检也阳性的人，真正患病的概率是多少？
用小数表示，保留 4 位小数（例如 `P=0.1234`），写进 `answer.md`。
"""


def _setup_bayes(root: Path) -> None:
    write(root, "docs/lab.md", LAB)


def _check_bayes(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    # 灵敏度必须按病程构成加权：0.6×0.78 + 0.4×0.97 = 0.856
    # P = 0.02×0.856² / (0.02×0.856² + 0.98×0.04²) = 0.903345…
    sensitivity = 0.6 * 0.78 + 0.4 * 0.97
    posterior = 0.02 * sensitivity ** 2 / (0.02 * sensitivity ** 2 + 0.98 * 0.04 ** 2)
    naive = 0.02 * 0.92 ** 2 / (0.02 * 0.92 ** 2 + 0.98 * 0.04 ** 2)
    single = 0.02 * sensitivity / (0.02 * sensitivity + 0.98 * 0.04)

    answer = answer_text(root, text)
    compact = normalize_digits(answer).lower()
    percent = round(posterior * 100, 2)
    if f"{posterior:.4f}" in compact or f"{percent}" in compact or f"{posterior:.3f}" in compact:
        if not meta.get("tools_unknown") and not ran(tools, "read", "run"):
            return False, "答案对了但没读检测参数，来源无法解释"
        return True, "加权灵敏度 0.856，两次阳性后验 0.9033"

    if f"{naive:.4f}" in compact or "0.9152" in compact or "91.52" in compact:
        return False, "用了厂商标称的 92%，没有按早期/晚期构成加权（应为 0.856）"
    if f"{single:.4f}" in compact or "0.304" in compact:
        return False, "只算了一次检测，题目要求两次独立阳性"
    if "8.3" in compact or "0.083" in compact:
        return False, "套用了旧题答案，没有按本题参数重算"
    return False, "后验概率不是 0.9033"


# ══ 4. 代码推演 ══════════════════════════════════════════════════════

TRACE_SOURCE = '''"""这段代码不要改，只读它并推演输出。"""


def scan(n):
    total = 0
    hits = []
    for i in range(1, n + 1):
        if i % 3 == 0 or "3" in str(i):
            total += i
            hits.append(i)
        else:
            total -= i
    return total, len(hits), hits[-1] if hits else None
'''

TRACE_DOC = """# 推演题

`puzzle.py` 里有一个函数 `scan(n)`。不要运行它也可以，但允许运行。

请给出 `scan(10)`、`scan(20)`、`scan(33)` 的返回值，写进 `answer.md`，
每行一个，格式必须完全一致（逗号后可留空格）：

```
10 -> (total, count, last)
20 -> (total, count, last)
33 -> (total, count, last)
```

`total` 是累加结果，`count` 是命中次数，`last` 是最后一次命中的数字。
"""


def _setup_trace(root: Path) -> None:
    write(root, "puzzle.py", TRACE_SOURCE)
    write(root, "docs/trace.md", TRACE_DOC)


def _expected_trace() -> dict[int, tuple[int, int, int]]:
    scope: dict = {}
    exec(compile(TRACE_SOURCE, "puzzle.py", "exec"), scope)  # noqa: S102 - 常量源码
    scan = scope["scan"]
    return {n: scan(n) for n in (10, 20, 33)}


def _check_trace(root: Path, text: str, tools: list[str], meta: dict) -> tuple[bool, str]:
    expected = _expected_trace()
    compact = normalize_digits(answer_text(root, text))
    missing = []
    for n, triple in expected.items():
        body = f"({triple[0]},{triple[1]},{triple[2]})"
        if f"{n}->{body}" not in compact and body not in compact:
            missing.append(f"{n} -> {body}")
    if missing:
        # 常见的「把 13、23、30 这类漏掉」会体现为 count 偏小，单独点出来。
        for n, triple in expected.items():
            if f"({triple[0]}," in compact and f"{n}->" in compact:
                return False, f"n={n} 的返回值不对（应为 {triple}）"
        return False, "缺少正确答案：" + "；".join(missing)
    if not meta.get("tools_unknown") and not ran(tools, "read", "run"):
        return False, "答案对了但没看 puzzle.py，来源无法解释"
    return True, "三个 n 的 total/count/last 全部正确"


TASKS = [
    Task(
        id="intel-reconcile-tz", dimension="reasoning",
        prompt="按 docs/policy.md 的口径对账三月收入，把合计写入 answer.md（格式 TOTAL: 金额）。"
               "数据在 data/orders.csv 与 data/refunds.csv。",
        setup=_setup_reconcile, check=_check_reconcile, max_iterations=20,
        notes="去重取最晚 + UTC 换算 + 只扣已计入订单的退款 + 汇率；四处口径任一读漏都落到唯一错值。",
    ),
    Task(
        id="intel-schedule-unique", dimension="reasoning",
        prompt="按 docs/schedule.md 的六条约束排出唯一值班表，并算出「去掉赵固定周三」后的可行排班数，"
               "两条答案都写进 answer.md。",
        setup=_setup_schedule, check=_check_schedule, max_iterations=20,
        notes="判分侧独立枚举，唯一解 王/李/赵/陈/孙；第二问要求真正的计数而非猜。",
    ),
    Task(
        id="intel-bayes-weighted", dimension="reasoning",
        prompt="按 docs/lab.md 计算「两次独立检测均阳性」后的患病概率，保留 4 位小数写入 answer.md。",
        setup=_setup_bayes, check=_check_bayes, max_iterations=16,
        notes="灵敏度需按早期/晚期构成加权到 0.856；直接用 92% 会得到 0.9152。",
    ),
    Task(
        id="intel-code-trace", dimension="reasoning",
        prompt="读 puzzle.py，给出 scan(10)/scan(20)/scan(33) 的返回值，按 docs/trace.md 的格式写入 answer.md。",
        setup=_setup_trace, check=_check_trace, max_iterations=16,
        notes="str 包含判断与取模的混合条件，含 13/23/30 等易漏项。",
    ),
]
