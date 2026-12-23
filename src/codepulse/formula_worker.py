"""Isolated, time-bounded arithmetic check; never load workbook references."""
from __future__ import annotations

import contextlib
import json
import re
import sys

# A deliberately bounded set: no external data, macros, custom or network functions.
FUNCTIONS = frozenset('SUM AVERAGE MIN MAX COUNT COUNTA COUNTBLANK IF IFS IFERROR IFNA AND OR NOT '
                      'ROUND ROUNDUP ROUNDDOWN INT MOD ABS SQRT POWER SUMIF SUMIFS COUNTIF COUNTIFS '
                      'AVERAGEIF AVERAGEIFS VLOOKUP HLOOKUP INDEX MATCH CHOOSE LEN LEFT RIGHT MID '
                      'TRIM UPPER LOWER CONCATENATE CONCAT TEXT VALUE ISNUMBER ISTEXT ISBLANK '
                      'TRUE FALSE PI SIN COS TAN EXP LN LOG LOG10 MEDIAN STDEV STDEV.S VAR VAR.S '
                      'DATE YEAR MONTH DAY HOUR MINUTE SECOND'.split())


MAX_FORMULA_RESULT_CHARS = 4_096
MAX_CONCAT_CHAIN = 4
_CELL_KEY_RE = re.compile(r"^(?:'\[BOOK\.XLSX\][^[\]!]{1,64}'!)?[A-Z]{1,3}\d{1,5}$")


def _expression(formula: str) -> str:
    # Doubled quotes in Excel strings become adjacent empty literals.
    return re.sub(r'"[^"]*"', '""', formula).upper()


def _concat_cost(expression: str) -> int:
    # Count joins, including nested calls and multi-argument CONCAT. Array
    # expansion cannot be bounded by counting operators alone.
    cost = expression.count('&')
    calls: list[bool] = []
    for match in re.finditer(r'\bCONCAT(?:ENATE)?\s*\(|[(),;]', expression):
        token = match[0]
        if token.endswith('('):
            calls.append(token != '(')
        elif token == ')':
            if calls:
                calls.pop()
        elif calls and calls[-1]:
            cost += 1
    if (cost or 'CONCAT' in expression) and any(op in expression for op in ':{}'):
        return MAX_CONCAT_CHAIN + 1
    return cost


def _validate_formula(formula: object) -> str | None:
    if not isinstance(formula, str) or len(formula) > 2000:
        return '不支持数组或超长公式'
    # Strip string literals before checking references/functions.
    expression = _expression(formula)
    names = re.findall(r'([A-Z_][A-Z0-9_.]*)\s*\(', expression)
    if set(names) - FUNCTIONS or any(char in expression for char in '[]|'):
        return '含未支持的函数、外部引用或结构化引用'
    if re.search(r'\$?[A-Z]{1,3}:\$?[A-Z]{1,3}|\d+:\d+', expression):
        return '整行或整列范围需要专用表格引擎核验'
    for column, row in re.findall(r'(?<![A-Z0-9_])\$?([A-Z]{1,3})\$?(\d+)', expression):
        number = 0
        for char in column:
            number = number * 26 + ord(char) - 64
        if int(row) > 5000 or number > 128:
            return '公式引用范围超出核算预算'
    return None


def calculate(payload):
    try:
        import formulas
    except ImportError:
        return {'status': 'unverified', 'reason': '需要安装可选依赖 codepulse[documents]（pip install "codepulse[documents]"）以启用表格公式核算'}
    if not isinstance(payload, dict) or not isinstance(payload.get('cells'), dict) or not isinstance(payload.get('targets'), list):
        return {'status': 'unverified', 'reason': '公式核算参数格式无效'}
    cells, targets = payload['cells'], payload['targets']
    if len(cells) > 5000 or len(targets) > 200:
        return {'status': 'unverified', 'reason': '超过核算预算'}
    if any(not isinstance(target, str) for target in targets):
        return {'status': 'unverified', 'reason': '公式目标单元格格式无效'}
    target_set = set(targets)
    concat_cost = 0
    for key in cells:
        if not isinstance(key, str) or not _CELL_KEY_RE.fullmatch(key):
            return {'status': 'unverified', 'reason': '工作表名称或单元格引用含非法字符'}
    for target in dict.fromkeys(targets):
        if target not in cells:
            return {'status': 'unverified', 'reason': '公式目标单元格不存在'}
        reason = _validate_formula(cells[target])
        if reason is not None:
            return {'status': 'unverified', 'reason': reason}
        concat_cost += _concat_cost(_expression(cells[target]))
        if concat_cost > MAX_CONCAT_CHAIN:
            return {'status': 'unverified', 'reason': '链式或范围文本拼接超出核算安全预算'}
    for key, value in cells.items():
        if key in target_set:
            continue
        if isinstance(value, str) and value.lstrip().startswith('='):
            return {'status': 'unverified', 'reason': '非目标单元格不允许包含公式'}
    # complete=False is essential: no filesystem/network resolution of missing refs.
    model = formulas.ExcelModel().from_dict({key: '#EMPTY' if value is None else value for key, value in cells.items()})
    solution = model.finish(complete=False).calculate()
    results = []
    for target in targets:
        entry = {'cell': target, 'status': 'unresolved', 'value': None}
        value = solution.get(target)
        if value is not None and value.value.size == 1:
            item = value.value.item()
            if hasattr(item, 'item'):
                item = item.item()
            if item is None or type(item) in (str, int, float, bool):
                if isinstance(item, str) and len(item) > MAX_FORMULA_RESULT_CHARS:
                    item = item[:MAX_FORMULA_RESULT_CHARS]
                entry.update(status='calculated', value=item)
            else:
                entry.update(status='error', value=str(item))
        results.append(entry)
    return {'status': 'checked' if all(item['status'] == 'calculated' for item in results) else 'partial', 'results': results}


if __name__ == '__main__':
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = calculate(json.load(sys.stdin))
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    except Exception:
        print(json.dumps({'status': 'unverified', 'reason': '公式无法核算，可能包含不支持的结构或循环依赖'}, ensure_ascii=True))
