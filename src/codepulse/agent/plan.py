"""Session-local planning metadata, independent from business verification."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Literal, cast

from ..permission.sandbox import PathSandbox
from ..stream.canonical import PlanSet

StepStatus = Literal['pending', 'in_progress', 'completed']


@dataclass(frozen=True)
class Step:
    title: str
    status: StepStatus = 'pending'


@dataclass(frozen=True)
class PlanDoc:
    steps: tuple[Step, ...]
    revision: int = 1
    explanation: str = ''

    @classmethod
    def parse(cls, value: object) -> PlanDoc:
        if not isinstance(value, dict) or set(value) - {'steps', 'revision', 'explanation'}:
            raise ValueError('计划必须包含 steps，可选 revision 和 explanation。')
        revision = value.get('revision', 1)
        if type(revision) is not int or revision < 1:
            raise ValueError('计划版本必须为正整数。')
        raw = value.get('steps')
        if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
            raise ValueError('计划须包含 1–12 个可验证步骤。')
        steps = []
        for item in raw:
            if not isinstance(item, dict) or set(item) != {'title', 'status'}:
                raise ValueError('每个步骤只能包含 title 和 status。')
            title, status = item['title'], item['status']
            if not isinstance(title, str) or not title.strip() or len(title) > 200:
                raise ValueError('步骤标题须为 1–200 字的非空文本。')
            if not isinstance(status, str) or status not in {'pending', 'in_progress', 'completed'}:
                raise ValueError('步骤状态仅支持 pending / in_progress / completed。')
            steps.append(Step(title.strip(), cast(StepStatus, status)))
        if len({step.title for step in steps}) != len(steps):
            raise ValueError('计划步骤不能重名。')
        if sum(step.status == 'in_progress' for step in steps) > 1:
            raise ValueError('同一时间最多有一个正在执行的步骤。')
        explanation = value.get('explanation', '')
        if not isinstance(explanation, str) or len(explanation) > 1000:
            raise ValueError('计划说明不得超过 1000 字。')
        return cls(tuple(steps), revision, explanation.strip())

    def payload(self) -> dict[str, Any]:
        return {'steps': [{'title': step.title, 'status': step.status} for step in self.steps],
                'revision': self.revision, 'explanation': self.explanation}

    def to_event(self) -> PlanSet:
        return {'t': 'plan.set', 'steps': [{'title': step.title, 'status': step.status} for step in self.steps]}

    def render(self) -> str:
        return json.dumps(self.payload(), ensure_ascii=False, separators=(',', ':'))


class PlanExplanationRequired(ValueError):
    """A structural change to a saved plan requires an explanation."""


class PlanStore:
    def __init__(self, root: str | Path, session: str) -> None:
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', session):
            raise ValueError('计划会话标识无效。')
        self.session = session
        self.sandbox = PathSandbox(root)
        self.relative = f'.codepulse/plans/{session}.json'

    def _path(self) -> Path:
        path = self.sandbox.resolve(self.relative)
        if not self.sandbox.contains(path):
            raise ValueError('计划路径不在项目目录内。')
        return Path(path)

    def load(self) -> PlanDoc | None:
        path = self._path()
        try:
            with path.open('rb') as stream:
                raw = stream.read(32_769)
        except FileNotFoundError:
            return None
        if len(raw) > 32_768:
            raise ValueError('已保存的计划超过大小限制。')
        return PlanDoc.parse(json.loads(raw.decode('utf-8')))

    @contextmanager
    def rewinding(self, payload: dict[str, Any] | None) -> Iterator[None]:
        """Roll the plan back together with the transcript, including on write failure."""
        from ..mutations import file_lock
        path = self._path()
        with file_lock(path):
            before = self.load()
            target = PlanDoc.parse(payload) if payload is not None else None
            if before == target:
                yield
                return
            if target is None:
                path.unlink(missing_ok=True)
            else:
                self.save(target)
            try:
                yield
            except BaseException:
                if before is None:
                    path.unlink(missing_ok=True)
                else:
                    self.save(before)
                raise

    def update(self, args: dict[str, Any]) -> PlanDoc:
        from ..mutations import file_lock

        with file_lock(self._path()):
            previous = self.load()
            doc = PlanDoc.parse({**args, 'revision': previous.revision + 1 if previous else 1})
            if (previous and not doc.explanation
                    and tuple(s.title for s in previous.steps) != tuple(s.title for s in doc.steps)):
                raise PlanExplanationRequired('改变计划步骤或顺序时，须用 explanation 说明改动原因。')
            self.save(doc)
            return doc

    def save(self, doc: PlanDoc) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Revalidate after directory creation; plan files cannot follow an
        # existing symlink out of the workspace, including a symlinked parent.
        path = self._path()
        from ..mutations import atomic_write

        atomic_write(path, json.dumps(doc.payload(), ensure_ascii=False))
