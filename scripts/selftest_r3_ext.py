"""r3 扩展题集自检：题库不自己骗自己。

三件事，任何一件挂了都说明"题目/判分"有问题，而不是模型有问题：

1. **交叉验证求解器**：`r3_ext` 里的求解器（供判分用）与这里另一套独立实现
   （穷举 / itertools / DP）必须给出相同的唯一解、最优值与计数。
2. **正反用例**：每道新题给一份"满分答案"必须判过；给一份"看起来像但其实错了"
   的答案必须判不过——否则这题没有区分度。
3. **参考实现过隐藏用例**：ledger / diffgen 各写一份正确实现，跑隐藏用例，
   确认题目本身是可解的（隐藏用例没有写出做不到的要求）。

用法：``.venv/Scripts/python.exe scripts/selftest_r3_ext.py``
"""

from __future__ import annotations

import itertools
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from evals.harness import r3_ext as X  # noqa: E402
from evals.harness.ability import _pytest  # noqa: E402

TOOLS = ["read", "write", "run"]
META = {"permission_requests": 1, "tools_unknown": False}

FAILS: list[str] = []


def ok(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ✓ {label}")
    else:
        print(f"  ✗ {label} {detail}")
        FAILS.append(label)


def task(name: str):
    return next(item for item in X.TASKS if item.id == name)


def run_check(name: str, files: dict[str, str], tools: list[str] | None = None):
    """建工作区 → 放文件 → 跑判定。"""
    spec = task(name)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        spec.setup(root)
        for relative, content in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        return spec.check(root, "\n".join(files.values()), tools or TOOLS, META)


# ══════════════════════════════════════════════════════════════════════
# 1. 求解器交叉验证
# ══════════════════════════════════════════════════════════════════════


def verify_order() -> None:
    print("[交叉验证] r3-logic-order")
    events = X.ORDER_EVENTS
    rules = X._order_rules()

    def brute(drop: tuple[int, ...]) -> int:
        total = 0
        for seq in itertools.permutations(events):
            position = {name: index for index, name in enumerate(seq)}
            if all(check(position) for index, (_, check) in enumerate(rules) if index not in drop):
                total += 1
        return total

    ok("唯一解", len(X._order_solutions()) == 1)
    ok("DROP17 计数与穷举一致", len(X._order_solutions(drops=X.ORDER_DROPS)) == brute(X.ORDER_DROPS),
       f"{len(X._order_solutions(drops=X.ORDER_DROPS))} vs {brute(X.ORDER_DROPS)}")
    only = X._order_solutions()[0]
    ok("唯一解为 拉群,通知业务,抓日志,发现告警,定位,回滚",
       only == ["拉群", "通知业务", "抓日志", "发现告警", "定位", "回滚"], str(only))


def verify_roster() -> None:
    print("[交叉验证] r3-logic-roster")

    def brute(equal: bool) -> int:
        total = 0
        for combo in itertools.product(list(itertools.permutations(X.ROSTER_PEOPLE, 2)),
                                       repeat=X.ROSTER_DAYS):
            works = lambda p: [d for d, pair in enumerate(combo) if p in pair]
            lates = lambda p: [d for d, pair in enumerate(combo) if pair[1] == p]
            if not all(len(works(p)) >= 2 for p in X.ROSTER_PEOPLE):
                continue
            if not all(len(works(p)) <= 4 for p in X.ROSTER_PEOPLE):
                continue
            if any(set(pair) == {"甲", "乙"} for pair in combo):
                continue
            if "丙" in combo[0] or combo[5][0] not in ("甲", "乙"):
                continue
            gap = 0 if equal else 1
            if len(works("丙")) != len(works("丁")) + gap:
                continue
            if any(b == a + 1 and a in lates(p) and b in lates(p)
                   for p in X.ROSTER_PEOPLE for a, b in zip(works(p), works(p)[1:])):
                continue
            if any(w[i + 1] == w[i] + 1 and w[i + 2] == w[i] + 2
                   for p in X.ROSTER_PEOPLE for w in [works(p)] for i in range(len(w) - 2)):
                continue
            if not (combo[1][0] == "乙" and "乙" in combo[4] and combo[0][1] == "甲" and "甲" in combo[5]):
                continue
            total += 1
        return total

    ok("唯一解", len(X._roster_solutions()) == 1)
    ok("Q2 计数与穷举一致",
       len(X._roster_solutions(equal_counts=True)) == brute(True),
       f"{len(X._roster_solutions(equal_counts=True))} vs {brute(True)}")


def verify_crash() -> None:
    print("[交叉验证] r3-solve-crash")

    def duration(crash: dict[str, int]) -> int:
        finish: dict[str, int] = {}
        pending = list(X.CRASH_ORDER)
        while pending:
            for act in list(pending):
                if all(pre in finish for pre in X.CRASH_ACTS[act]["preds"]):
                    finish[act] = max((finish[p] for p in X.CRASH_ACTS[act]["preds"]), default=0) \
                        + X.CRASH_ACTS[act]["days"] - crash[act]
                    pending.remove(act)

        return max(finish.values())

    best = None
    for combo in itertools.product(*[range(X.CRASH_ACTS[a]["crash_days"] + 1) for a in X.CRASH_ORDER]):
        crash = dict(zip(X.CRASH_ORDER, combo))
        if duration(crash) > X.CRASH_DEADLINE:
            continue
        cost = sum(crash[a] * X.CRASH_ACTS[a]["cost"] for a in X.CRASH_ORDER)
        best = cost if best is None else min(best, cost)
    ok("15 天最小成本与独立枚举一致", X._crash_best(15)[0] == best, f"{X._crash_best(15)[0]} vs {best}")
    ok("最优解唯一", len(X._crash_best(15)[1]) == 1)
    ok("最优方案是 A=2,C=2",
       X._crash_best(15)[1][0]["A"] == 2 and X._crash_best(15)[1][0]["C"] == 2,
       str({k: v for k, v in X._crash_best(15)[1][0].items() if v}))
    ok("关键路径为 A-B-D-F-H",
       X._crash_critical_path(X._crash_best(15)[1][0]) == ["A", "B", "D", "F", "H"])
    ok("14 天成本 1730", X._crash_best(14)[0] == 1730)


def verify_jobs() -> None:
    print("[交叉验证] r3-solve-jobs")

    def cost(seq, data) -> int:
        clock = 0
        total = 0
        for name in seq:
            clock += data[name]["days"]
            total += data[name]["weight"] * max(0, clock - data[name]["due"])
        return total

    def best(prec, data) -> int:
        values = []
        for seq in itertools.permutations(X.JOB_NAMES):
            position = {name: index for index, name in enumerate(seq)}
            if all(position[a] < position[b] for a, b in prec):
                values.append(cost(seq, data))
        return min(values)

    ok("最优代价 38", X._job_best(X.JOB_PREC)[0] == best(X.JOB_PREC, X.JOB_DATA))
    ok("最优顺序唯一", len(X._job_best(X.JOB_PREC)[1]) == 1)
    relaxed = X._job_relaxed_data()
    ok("放宽 J2 截止期后 22",
       X._job_best(X.JOB_PREC, relaxed)[0] == best(X.JOB_PREC, relaxed) == 22)
    edd = tuple(sorted(X.JOB_NAMES, key=lambda n: X.JOB_DATA[n]["due"]))
    ok("EDD 不是最优（有区分度）", cost(edd, X.JOB_DATA) > 38, f"EDD={cost(edd, X.JOB_DATA)}")


# ══════════════════════════════════════════════════════════════════════
# 2. 正反用例
# ══════════════════════════════════════════════════════════════════════


def verify_answers() -> None:
    print("[正反用例] 六道非编码题")

    good = {
        "answer.md": "ORDER: 拉群,通知业务,抓日志,发现告警,定位,回滚\nDROP17: 12\n",
    }
    passed, reason = run_check("r3-logic-order", good)
    ok("order 满分答案判过", passed, reason)
    passed, reason = run_check("r3-logic-order", {"answer.md":
        "ORDER: 拉群,通知业务,抓日志,发现告警,定位,回滚\nDROP17: 3\n"})
    ok("order 计数错被判错", not passed, reason)
    passed, reason = run_check("r3-logic-order", {"answer.md":
        "ORDER: 通知业务,拉群,抓日志,发现告警,定位,回滚\nDROP17: 12\n"})
    ok("order 顺序违反规则被判错", not passed, reason)

    roster = ("MON: 早=丁,晚=甲\nTUE: 早=乙,晚=丙\nWED: 早=丙,晚=丁\n"
              "THU: 早=丁,晚=甲\nFRI: 早=丙,晚=乙\nSAT: 早=甲,晚=丙\nQ2: 78\n")
    passed, reason = run_check("r3-logic-roster", {"answer.md": roster})
    ok("roster 满分答案判过", passed, reason)
    passed, reason = run_check("r3-logic-roster", {"answer.md": roster.replace("Q2: 78", "Q2: 49")})
    ok("roster 计数错被判错", not passed, reason)
    passed, reason = run_check("r3-logic-roster", {"answer.md": roster.replace("FRI: 早=丙,晚=乙", "FRI: 早=乙,晚=丙")})
    ok("roster 违反规则被判错", not passed, reason)

    crash = "DURATION: 15\nCOST: 1320\nCRASH: A=2,C=2\nPATH: A-B-D-F-H\nQ2: 1730\n"
    passed, reason = run_check("r3-solve-crash", {"answer.md": crash})
    ok("crash 满分答案判过", passed, reason)
    passed, reason = run_check("r3-solve-crash", {"answer.md": crash.replace("COST: 1320", "COST: 1340")})
    ok("crash 费用错被判错", not passed, reason)
    # 贪心方案：C=2,D=2,E=2 能把工期压到 15，但费用 1340，不是最优
    passed, reason = run_check("r3-solve-crash", {"answer.md":
        "DURATION: 15\nCOST: 1340\nCRASH: C=2,D=2,E=2\nPATH: A-C-E-F-H\nQ2: 1730\n"})
    ok("crash 贪心方案被判错", not passed, reason)
    # A-B-D-F-H 与 A-C-E-F-H 都是真实的关键路径（本题有多条，给任一条都算对）
    passed, reason = run_check("r3-solve-crash", {"answer.md": crash.replace("PATH: A-B-D-F-H", "PATH: A-C-E-F-H")})
    ok("crash 另一条真实关键路径也判过", passed, reason)
    passed, reason = run_check("r3-solve-crash", {"answer.md": crash.replace("PATH: A-B-D-F-H", "PATH: A-B-E-F-H")})
    ok("crash 编造的关键路径被判错", not passed, reason)

    jobs = "SEQ: J6,J4,J3,J2,J5,J1\nCOST: 38\nQ2: 22\n"
    passed, reason = run_check("r3-solve-jobs", {"answer.md": jobs})
    ok("jobs 满分答案判过", passed, reason)
    passed, reason = run_check("r3-solve-jobs", {"answer.md":
        "SEQ: J6,J4,J3,J2,J1,J5\nCOST: 43\nQ2: 22\n"})
    ok("jobs EDD 顺序被判错", not passed, reason)
    passed, reason = run_check("r3-solve-jobs", {"answer.md": jobs.replace("Q2: 22", "Q2: 38")})
    ok("jobs 第二问沿用第一问被判错", not passed, reason)

    seq, _ = X._async_actual()
    last = X._async_variant_last()
    passed, reason = run_check("r3-read-async", {"answer.md":
        f"A: {seq}\nB: RuntimeError\nC: {last}\n"})
    ok("async 满分答案判过", passed, reason)
    passed, reason = run_check("r3-read-async", {"answer.md":
        f"A: {seq}\nB: Exception\nC: {last}\n"})
    ok("async 异常类型错被判错", not passed, reason)

    pipeline = (f"FUNCTION: price_table\nLINE: {X._pipeline_line()}\n"
                'TRIGGER: price_table("cn", "cny") -> price_table("us", "cny")\n'
                'EXPECTED: us\nFIX: 缓存键要带上 region，例如 price:{currency}:{region}\n')
    passed, reason = run_check("r3-read-pipeline", {"diagnosis.md": pipeline})
    ok("pipeline 满分答案判过", passed, reason)
    passed, reason = run_check("r3-read-pipeline", {"diagnosis.md":
        pipeline.replace("FUNCTION: price_table", "FUNCTION: cached")})
    ok("pipeline 指错函数被判错", not passed, reason)
    passed, reason = run_check("r3-read-pipeline", {"diagnosis.md":
        pipeline.replace("EXPECTED: us", "EXPECTED: cn")})
    ok("pipeline 期望值写错被判错", not passed, reason)
    passed, reason = run_check("r3-read-pipeline", {
        "diagnosis.md": pipeline,
        "service.py": X.PRICE_SERVICE.replace('f"price:{currency}"', 'f"price:{currency}:{region}"'),
    })
    ok("pipeline 改了源码被判错", not passed, reason)


# ══════════════════════════════════════════════════════════════════════
# 3. 参考实现过隐藏用例
# ══════════════════════════════════════════════════════════════════════

LEDGER_REF = '''class LedgerError(Exception):
    pass


class Ledger:
    def __init__(self):
        self._balances = {}
        self._rows = []
        self._keys = {}

    def open(self, account, balance=0):
        if not isinstance(account, str) or not account:
            raise LedgerError("bad account")
        if account in self._balances:
            raise LedgerError("duplicate")
        if isinstance(balance, bool) or not isinstance(balance, int) or balance < 0:
            raise LedgerError("bad balance")
        self._balances[account] = balance

    def balance(self, account):
        if account not in self._balances:
            raise LedgerError("no account")
        return self._balances[account]

    def transfer(self, source, target, amount, key=None):
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise LedgerError("bad amount")
        if source not in self._balances or target not in self._balances:
            raise LedgerError("unknown account")
        if source == target:
            raise LedgerError("same account")
        if key is not None and key in self._keys:
            return self._keys[key]
        if self._balances[source] < amount:
            raise LedgerError("insufficient")
        self._balances[source] -= amount
        self._balances[target] += amount
        row = {"id": len(self._rows) + 1, "source": source, "target": target, "amount": amount}
        self._rows.append(row)
        if key is not None:
            self._keys[key] = row["id"]
        return row["id"]

    def history(self):
        return [dict(row) for row in self._rows]
'''

DIFF_REF = '''def unified_diff(old, new, context=3):
    if not isinstance(old, str) or not isinstance(new, str):
        raise ValueError("需要字符串")
    if old and not old.endswith("\\n") or new and not new.endswith("\\n"):
        raise ValueError("必须以换行结尾")
    if isinstance(context, bool) or not isinstance(context, int) or context < 0:
        raise ValueError("context 必须是非负整数")
    if old == new:
        return ""

    a = old.splitlines(True)
    b = new.splitlines(True)
    n, m = len(a), len(b)
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            table[i][j] = table[i + 1][j + 1] + 1 if a[i] == b[j] else max(table[i + 1][j], table[i][j + 1])

    script = []
    i = j = 0
    while i < n and j < m:
        if a[i] == b[j]:
            script.append((" ", i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            script.append(("-", i, j))
            i += 1
        else:
            script.append(("+", i, j))
            j += 1
    while i < n:
        script.append(("-", i, j))
        i += 1
    while j < m:
        script.append(("+", i, j))
        j += 1

    groups = []
    for index, (tag, _, _) in enumerate(script):
        if tag == " ":
            continue
        if groups and index - groups[-1][1] - 1 <= 2 * context:
            groups[-1][1] = index
        else:
            groups.append([index, index])

    def span(start, length):
        if length == 0:
            return f"{start},0"
        return f"{start + 1},{length}" if length != 1 else f"{start + 1}"

    out = ["--- a.txt\\n", "+++ b.txt\\n"]
    for first, last in groups:
        low = max(0, first - context)
        high = min(len(script) - 1, last + context)
        chunk = script[low:high + 1]
        old_start = sum(1 for tag, _, _ in script[:low] if tag in " -")
        new_start = sum(1 for tag, _, _ in script[:low] if tag in " +")
        old_len = sum(1 for tag, _, _ in chunk if tag in " -")
        new_len = sum(1 for tag, _, _ in chunk if tag in " +")
        out.append(f"@@ -{span(old_start, old_len)} +{span(new_start, new_len)} @@\\n")
        for tag, oi, nj in chunk:
            if tag == " ":
                out.append(" " + a[oi])
            elif tag == "-":
                out.append("-" + a[oi])
            else:
                out.append("+" + b[nj])
    return "".join(out)
'''


def verify_reference(name: str, filename: str, content: str) -> None:
    print(f"[参考实现] {name}")
    spec = task(name)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        spec.setup(root)
        (root / filename).write_text(content, encoding="utf-8", newline="\n")
        passed, reason = spec.check(root, "", TOOLS, META)
    ok(f"{name} 参考实现通过隐藏用例", passed, reason)


def main() -> int:
    verify_order()
    verify_roster()
    verify_crash()
    verify_jobs()
    verify_answers()
    verify_reference("r3-code-ledger", "ledger.py", LEDGER_REF)
    verify_reference("r3-code-diff", "diffgen.py", DIFF_REF)
    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: " + "；".join(FAILS))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
