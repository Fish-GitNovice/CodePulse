"""Type gate: `mypy --strict` on the typed core packages, as a ratchet.

The type-check targets come from [tool.mypy].files in pyproject.toml.
The desktop shell is excluded because Qt uses dynamic attributes.

Why a ratchet instead of "zero errors": the checked targets in [tool.mypy].files
are tens of thousands of lines that were written before this gate existed, so a
strict run starts at a few hundred findings. Failing the build on all of them on day one would only get the job
disabled. The baseline therefore records, per file and per error code, how many
findings exist today; the gate fails when any of those counts grows, and when a
*new* file or error code appears. ``--update`` rewrites the baseline -- it is
only legitimate when the total goes down.

Usage::

    python scripts/check_types.py            # gate
    python scripts/check_types.py --update   # after removing findings
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "type-baseline.json"
with (ROOT / "pyproject.toml").open("rb") as config:
    PACKAGES = tuple(Path(item).relative_to("src/codepulse").as_posix()
                     for item in tomllib.load(config)["tool"]["mypy"]["files"])

# ``path:line: error: message  [code]``; notes and "Found N errors" are ignored.
ERROR_LINE = re.compile(r"^(?P<path>.+?):(?P<line>\d+): error: (?P<message>.*?)(?:  \[(?P<code>[\w-]+)\])?$")


def mypy_command() -> list[str]:
    executable = shutil.which("mypy")
    if executable:
        return [executable, "--config-file", str(ROOT / "pyproject.toml")]
    return [sys.executable, "-m", "mypy", "--config-file", str(ROOT / "pyproject.toml")]


def normalise(path: str) -> str:
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(ROOT)
        except ValueError:
            pass
    return candidate.as_posix()


def collect() -> tuple[Counter[str], list[str]]:
    result = subprocess.run(mypy_command(), cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    output = f"{result.stdout}\n{result.stderr}"
    counts: Counter[str] = Counter()
    unmatched: list[str] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        match = ERROR_LINE.match(line)
        if match is None:
            if " error:" in line:
                # A finding we cannot attribute to a slot: count it so the gate
                # still fails instead of silently dropping it.
                unmatched.append(line)
            continue
        code = match.group("code") or "unknown"
        counts[f"{normalise(match.group('path'))}::{code}"] += 1
    if result.returncode not in (0, 1):  # 1 = "found errors"; anything else is mypy itself failing
        raise SystemExit(f"mypy 无法完成（exit {result.returncode}）：\n{output.strip()[-2000:]}")
    if result.returncode == 1 and not counts and not unmatched:
        raise SystemExit(
            "mypy 未正常执行（返回 exit 1 且无类型报告；可能未安装 mypy，"
            "可用 `uv run --with mypy==2.4.1 python scripts/check_types.py`）：\n"
            + output.strip()[-2000:]
        )
    if result.returncode == 0 and "Success: no issues found" not in output:
        raise SystemExit(f"mypy 输出异常（未见到 Success 汇总）：\n{output.strip()[-2000:]}")
    return counts, unmatched


def read_baseline() -> dict:
    if not BASELINE.exists():
        raise SystemExit(f"缺少基线文件 {BASELINE.relative_to(ROOT)}；先跑一次 --update")
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def write_baseline(counts: Counter[str], total: int) -> None:
    payload = {
        "_comment": "只许变小：mypy --strict 在 pyproject.toml 所列目标上的存量问题。"
                    "清理后用 `python scripts/check_types.py --update` 收紧基线。",
        "command": "mypy --strict（配置见 pyproject.toml 的 [tool.mypy]）",
        "packages": list(PACKAGES),
        "total": total,
        "slots": dict(sorted(counts.items())),
    }
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="用当前结果重写基线（只应在错误变少时使用）")
    args = parser.parse_args()

    counts, unmatched = collect()
    total = sum(counts.values()) + len(unmatched)
    if args.update:
        write_baseline(counts, total)
        print(f"基线已更新：{total} 条（{len(counts)} 个 file::code 槽位）→ {BASELINE.relative_to(ROOT)}")
        if unmatched:
            print(f"注意：{len(unmatched)} 条无法归位的问题只计入总数，未写入槽位。")
        return 0

    baseline = read_baseline()
    if baseline.get("packages") != list(PACKAGES):
        raise SystemExit("类型基线的检查范围与 pyproject.toml 不一致，请核对差异后更新基线")
    slots = baseline.get("slots", {})
    regressions = []
    for slot, count in sorted(counts.items()):
        allowed = slots.get(slot, 0)
        if count > allowed:
            path, _, code = slot.partition("::")
            regressions.append(f"  {path}  [{code}]  {count} > 基线 {allowed}")
    for line in unmatched:
        regressions.append(f"  {line}")

    if regressions:
        print("类型门禁失败：以下 file::code 的问题数超过了基线（只许变少，不许变多）：")
        print("\n".join(regressions))
        print(f"\n当前 {total} 条 / 基线 {baseline.get('total', 0)} 条。"
              "先修掉新引入的问题；确实无法修时再讨论是否放宽基线。")
        return 1

    print(f"类型门禁通过：{total} 条存量（基线 {baseline.get('total', 0)} 条），没有新增。")
    if total < baseline.get("total", 0):
        print("存量已经变少，可以跑 `python scripts/check_types.py --update` 收紧基线。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
