"""困难档能力题集：智力 4 + 编码 4 + 办公 4。

设计原则与 ability.py 一致，但每条都要求跨文件取证或多约束满足：
- 智力：答案唯一且可由判分侧独立重算，错答案对应可识别的错口径；
- 编码：隐藏用例覆盖边界语义，可见用例只作参考，改它算失败；
- 办公：判分直接打开产物（xlsx/docx/pptx/png），不看自述。
"""

from __future__ import annotations

from . import hard_coding, hard_office, hard_reason
from .spec import Task

TASKS: list[Task] = [
    *hard_reason.TASKS,
    *hard_coding.TASKS,
    *hard_office.TASKS,
]

GROUPS = {
    "intelligence": [task for task in TASKS if task.dimension == "reasoning"],
    "coding": [task for task in TASKS if task.dimension == "coding"],
    "office": [task for task in TASKS if task.dimension == "office"],
}

LABELS = {
    "intelligence": "智力能力",
    "coding": "编码能力",
    "office": "办公能力",
}


def by_id(task_id: str) -> Task:
    for task in TASKS:
        if task.id == task_id:
            return task
    raise KeyError(task_id)
