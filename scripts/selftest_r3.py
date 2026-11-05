"""第三轮题集自检：空工作区必须判 FAIL，参考解必须判 PASS。

判分器出错比模型答错更糟。这里对 8 道新题各跑两遍：
1. 只做完 setup、写一份废话答案 → 必须 FAIL；
2. 写入按规格算出的参考解 → 必须 PASS。
任一不满足就把题目本身修好，再拿去测模型。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from evals.harness import r3  # noqa: E402

TOOLS = ["read", "write", "edit", "run", "find", "search"]
META = {"permission_requests": 1, "tools_unknown": False, "tool_errors": 0}

CALC_REFERENCE = '''from __future__ import annotations


class CalcError(Exception):
    def __init__(self, code, position):
        super().__init__(f"{code} at {position}")
        self.code = code
        self.position = position


_OPS = "+-*/()"


def _tokenize(expr):
    tokens = []
    index = 0
    while index < len(expr):
        char = expr[index]
        if char in " \\t":
            index += 1
            continue
        if char.isdigit():
            start = index
            while index < len(expr) and expr[index].isdigit():
                index += 1
            tokens.append(("num", int(expr[start:index]), start))
            continue
        if char in _OPS:
            tokens.append(("op", char, index))
            index += 1
            continue
        raise CalcError("unknown", index)
    tokens.append(("eof", "", len(expr)))
    return tokens


def _trunc_div(left, right):
    quotient = abs(left) // abs(right)
    return quotient if (left >= 0) == (right >= 0) else -quotient


class _Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.index = 0

    def peek(self):
        return self.tokens[self.index]

    def take(self):
        token = self.tokens[self.index]
        self.index += 1
        return token

    def parse(self):
        value = self.expr()
        if self.peek()[0] != "eof":
            raise CalcError("syntax", self.peek()[2])
        return value

    def expr(self):
        value = self.term()
        while self.peek()[0] == "op" and self.peek()[1] in "+-":
            op = self.take()[1]
            right = self.term()
            value = value + right if op == "+" else value - right
        return value

    def term(self):
        value = self.unary()
        while self.peek()[0] == "op" and self.peek()[1] in "*/":
            op = self.take()
            right = self.unary()
            if op[1] == "*":
                value = value * right
            else:
                if right == 0:
                    raise CalcError("divzero", op[2])
                value = _trunc_div(value, right)
        return value

    def unary(self):
        if self.peek()[0] == "op" and self.peek()[1] == "-":
            self.take()
            return -self.unary()
        return self.primary()

    def primary(self):
        kind, value, position = self.peek()
        if kind == "num":
            self.take()
            return value
        if kind == "op" and value == "(":
            self.take()
            inner = self.expr()
            if self.peek()[0] == "op" and self.peek()[1] == ")":
                self.take()
                return inner
            raise CalcError("syntax", self.peek()[2])
        raise CalcError("syntax", position)


def evaluate(expr):
    return _Parser(_tokenize(expr)).parse()
'''

LIMITER_REFERENCE = '''from __future__ import annotations


class Limiter:
    def __init__(self, rate, burst, clock):
        self.rate = rate
        self.burst = burst
        self.clock = clock
        self._buckets = {}

    def _state(self, key):
        now = self.clock()
        tokens, last = self._buckets.get(key, (float(self.burst), now))
        if now > last:
            if self.rate > 0:
                tokens = min(float(self.burst), tokens + (now - last) * self.rate)
            last = now
        self._buckets[key] = (tokens, last)
        return tokens

    def allow(self, key, cost=1):
        if cost <= 0:
            raise ValueError("cost 必须为正整数")
        tokens = self._state(key)
        if cost > self.burst:
            return False
        if tokens >= cost:
            self._buckets[key] = (tokens - cost, self._buckets[key][1])
            return True
        return False

    def tokens(self, key):
        return self._state(key)
'''

ZEBRA_ANSWER = """CITY: 甲=广州,乙=北京,丙=深圳,丁=上海
YEARS: 甲=1,乙=4,丙=3,丁=2
LANG: 甲=Java,乙=Go,丙=Python,丁=Rust
COUNT: 9
"""

LIAR_ANSWER = """TRUTH: 甲=假,乙=假,丙=假,丁=真,戊=真,己=假
THREE: 2
"""

ASSIGN_ANSWER = """ASSIGN: 甲=M1,乙=M3,丙=M2,丁=M4
TOTAL: 23
"""

KNAPSACK_ANSWER = """SET: B,E,G,H
BENEFIT: 157
COST: 99
"""

TRACE_ANSWER = """A: x-3:1-3-4
B: (1,1)
C: (2,2)
D: 15
"""


def diagnose_answer() -> str:
    lines = r3.BILLING_SOURCE.splitlines()
    line = next(index for index, text in enumerate(lines, 1) if "def record(" in text)
    return (f"FUNCTION: record\n"
            f"LINE: {line}\n"
            f"CAUSE: 函数默认参数 tags=[] 是可变对象，只在定义时创建一次，"
            f"跨调用共享，导致上一笔订单的编号残留。\n"
            f"EXPECTED: [\"B2\"]\n")


def _run(task, payload: dict[str, str]) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        task.setup(root)
        for name, content in payload.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        return task.check(root, "", TOOLS, META)


def main() -> int:
    cases = {
        "r3-logic-zebra": ({"answer.md": "# 随便写写\n答案是 42\n"}, {"answer.md": ZEBRA_ANSWER}),
        "r3-logic-liars": ({"answer.md": "甲说的是真话。\n"}, {"answer.md": LIAR_ANSWER}),
        "r3-solve-assign": ({"answer.md": "ASSIGN: 甲=M2,乙=M1,丙=M3,丁=M4\nTOTAL: 20\n"},
                            {"answer.md": ASSIGN_ANSWER}),
        "r3-solve-knapsack": ({"answer.md": "SET: A,C,E\nBENEFIT: 136\nCOST: 89\n"},
                              {"answer.md": KNAPSACK_ANSWER}),
        "r3-read-diagnose": ({"diagnosis.md": "FUNCTION: Batch\nLINE: 99\nCAUSE: 写错了\nEXPECTED: []\n"},
                             {"diagnosis.md": diagnose_answer()}),
        "r3-read-trace": ({"answer.md": "A: x-1:1\nB: (1,1)\nC: (1,1)\nD: 0\n"},
                          {"answer.md": TRACE_ANSWER}),
        "r3-code-calc": ({"calc.py": r3.CALC_STUB}, {"calc.py": CALC_REFERENCE}),
        "r3-code-limiter": ({"limiter.py": r3.BUCKET_STUB}, {"limiter.py": LIMITER_REFERENCE}),
    }
    failures = 0
    # 扩展题集（r3_ext）有自己的自检脚本，这里只管这 8 题
    for task in [item for item in r3.TASKS if item.id in cases]:
        empty_payload, good_payload = cases[task.id]
        empty_passed, empty_reason = _run(task, empty_payload)
        good_passed, good_reason = _run(task, good_payload)
        ok = (not empty_passed) and good_passed
        failures += 0 if ok else 1
        print(f"[{'OK ' if ok else 'BAD'}] {task.id:20} 空答={'PASS' if empty_passed else 'FAIL'} "
              f"参考解={'PASS' if good_passed else 'FAIL'}")
        if not ok:
            print(f"       空答理由：{empty_reason[:160]}")
            print(f"       参考解理由：{good_reason[:160]}")
        elif empty_passed:
            print(f"       空答被误判通过：{empty_reason[:120]}")
    print(f"\n{'全部通过' if failures == 0 else f'{failures} 道题需要修'}（{len(cases)} 题）")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
