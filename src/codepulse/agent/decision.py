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

    @classmethod
    def parse(cls, data: object) -> 'Clarification':
        if not isinstance(data, dict):
            raise ValueError('追问必须为对象')
        if set(data)-{'question', 'missing_information', 'reason', 'options'}:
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

    def redundant_value(self, user_text: str) -> str | None:
        # Repeated values represent genuinely same-named objects (e.g. two
        # districts). A name alone cannot resolve those candidates.
        values = [option['value'] for option in self.options]
        if len(values) < 2 or len(set(values)) != len(values):
            return None
        found = [value for value in values if mentions(user_text, value)]
        return found[0] if len(found) == 1 else None

    def render(self) -> str:
        if not self.options:
            return self.question
        return self.question+'\n\n'+'\n'.join(f'{i}. {option["label"]}'
                                               for i, option in enumerate(self.options, 1))
