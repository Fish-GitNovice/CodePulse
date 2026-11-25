"""Grounded clarification validation and explicit turn outcomes.

This module never guesses intent from punctuation and never chooses a fuzzy
entity match on the user's behalf. It validates a structured clarification.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..entities import mentions


@dataclass(frozen=True)
class Clarification:
    question: str
    missing_information: str
    reason: str
    options: tuple[dict[str, str], ...] = ()
    questions: tuple['Clarification', ...] = ()

    @property
    def items(self) -> tuple['Clarification', ...]:
        """Return every sub-question in order (length 1 for classic single prompts)."""
        return self.questions if self.questions else (self,)

    @classmethod
    def _parse_single(cls, data: object) -> 'Clarification':
        if not isinstance(data, dict):
            raise ValueError('追问必须为对象')
        if set(data) - {'question', 'missing_information', 'reason', 'options'}:
            raise ValueError('包含未知的追问字段')
        for key in ('question', 'missing_information', 'reason'):
            if not isinstance(data.get(key), str) or not 1 <= len(data[key].strip()) <= 1000:
                raise ValueError(f'{key} 必须为 1–1000 字符的非空字符串')
        options = data.get('options', [])
        if not isinstance(options, list) or len(options) == 1 or len(options) > 8:
            raise ValueError('options 应省略、为空，或包含 2–8 个真实选项')
        for option in options:
            if (not isinstance(option, dict) or set(option) != {'label', 'value'}
                    or any(not isinstance(option.get(k), str) or not 1 <= len(option[k].strip()) <= 300
                           for k in ('label', 'value'))):
                raise ValueError('每个选项必须包含非空 label 与用户原名 value')
        if len({(o['label'].strip(), o['value'].strip()) for o in options}) != len(options):
            raise ValueError('不能重复同一个选项制造歧义')
        question, missing_information, reason = (str(data[key].strip()) for key in ('question', 'missing_information', 'reason'))
        return cls(question, missing_information, reason,
                   tuple({'label': o['label'].strip(), 'value': o['value'].strip()} for o in options))

    @classmethod
    def parse(cls, data: object) -> 'Clarification':
        if not isinstance(data, dict):
            raise ValueError('追问必须为对象')
        if 'questions' in data:
            if set(data) != {'questions'}:
                raise ValueError('包含未知的追问字段')
            raw_items = data['questions']
            if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 4:
                raise ValueError('questions 必须包含 1–4 个追问项')
            parsed = tuple(cls._parse_single(item) for item in raw_items)
            if len({item.question.casefold() for item in parsed}) != len(parsed):
                raise ValueError('同一批追问不能重复同一个问题')
            if len(parsed) == 1:
                return parsed[0]
            first = parsed[0]
            return cls(first.question, first.missing_information, first.reason, first.options, parsed)
        return cls._parse_single(data)

    def _single_redundant_value(self, user_text: str) -> str | None:
        # Repeated values represent genuinely same-named objects (e.g. two
        # districts). A name alone cannot resolve those candidates.
        values = [option['value'] for option in self.options]
        if len(values) < 2 or len(set(values)) != len(values):
            return None
        found = [value for value in values if mentions(user_text, value)]
        return found[0] if len(found) == 1 else None

    def redundant_value(self, user_text: str) -> str | None:
        items = self.items
        if len(items) == 1:
            return items[0]._single_redundant_value(user_text)
        found = [item._single_redundant_value(user_text) for item in items]
        return found[0] if all(value is not None for value in found) else None

    def render(self) -> str:
        if not self.questions:
            if not self.options:
                return self.question
            return self.question + '\n\n' + '\n'.join(f'{i}. {option["label"]}'
                                                       for i, option in enumerate(self.options, 1))
        sections = []
        for idx, item in enumerate(self.questions, 1):
            sections.append(f'【问题 {idx}/{len(self.questions)}】{item.render()}')
        return '\n\n'.join(sections)
