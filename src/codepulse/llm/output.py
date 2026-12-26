"""Local output contracts, independent of a model vendor's JSON dialect."""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import json
import math
import re

from .errors import LLMError


class OutputFormatError(LLMError):
    """A complete answer failed the requested output contract."""


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 对象包含重复字段")
        result[key] = value
    return result


def _constant(_value: str) -> object:
    raise ValueError("JSON 不能包含 NaN 或 Infinity")


def _float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError('JSON 数值超出有限范围')
    return parsed


@dataclass(frozen=True)
class OutputContract:
    """Explicit schemas are for trusted callers; chat inference only requires JSON.

    Fences can be removed only around one fully valid JSON value. Never extract
    a convenient object from prose, execute code, guess fields, or fix values.
    """

    schema: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if self.schema is not None:
            from jsonschema import Draft202012Validator
            object.__setattr__(self, 'schema', deepcopy(self.schema))
            Draft202012Validator.check_schema(self.schema)
            # Validation is deliberately offline: external references in a
            # caller-supplied schema must not trigger network retrieval.
            def check_refs(value: object) -> None:
                if isinstance(value, dict):
                    for key, item in value.items():
                        if key in {'$ref', '$dynamicRef'} and isinstance(item, str) and not item.startswith('#'):
                            raise ValueError('输出 schema 只支持本地引用')
                        check_refs(item)
                elif isinstance(value, list):
                    for item in value:
                        check_refs(item)
            check_refs(self.schema)

    @property
    def reminder(self) -> str:
        text = '最终正文只返回一个合法 JSON 值，不加代码围栏、前言或结语；不要用代码代替结果。'
        if self.schema is not None:
            text += '\nJSON 必须符合以下 schema：' + json.dumps(self.schema, ensure_ascii=False)
        return text

    def validate(self, text: str) -> str:
        value = text.strip()
        fenced = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', value, re.DOTALL | re.IGNORECASE)
        if fenced:
            value = fenced.group(1).strip()
        try:
            parsed = json.loads(value, object_pairs_hook=_object, parse_constant=_constant, parse_float=_float)
        except (ValueError, TypeError, RecursionError) as exc:
            raise OutputFormatError('回复不是完整、无歧义的 JSON') from exc
        if self.schema is not None:
            from jsonschema import Draft202012Validator, ValidationError
            from referencing import Registry
            try:
                Draft202012Validator(self.schema, registry=Registry()).validate(parsed)
            except ValidationError as exc:
                # Keep diagnostics bounded and avoid echoing sensitive values.
                raise OutputFormatError('JSON 不符合约定的字段或类型') from exc
        return value


def _direct_instructions(text: str) -> str:
    instructions = re.sub(r'```.*?```', '', text, flags=re.DOTALL)
    instructions = re.sub(r'''"[^"\n]*"|'[^'\n]*'|“[^”]*”|「[^」]*」|`[^`]*`''', '', instructions)
    return '\n'.join(line for line in instructions.splitlines() if not line.lstrip().startswith('>'))


def updated_output_contract(previous: OutputContract | None, text: str) -> OutputContract | None:
    replacement = infer_output_contract(text)
    if replacement is not None:
        return replacement
    if re.search(r'(?:取消|不要|不再|不用|无需)(?:输出|返回|使用)?\s*JSON|(?:只输出|改为|改成|只返回)纯文本'
                 r'|\b(?:cancel|drop|no longer|do not use)\s+(?:the\s+)?JSON\b|\bplain text only\b',
                 _direct_instructions(text), re.I):
        return None
    return previous


def infer_output_contract(text: str) -> OutputContract | None:
    """Conservative opt-in from direct instructions, never from tool results.

    Quoted material and code examples are data. Do not infer schemas or alter
    normal prose, requests for code blocks, or explanations of JSON itself.
    """
    instructions = _direct_instructions(text)
    for clause in re.split(r'[。！？!?;；\n]', instructions):
        exclusion = re.sub(r'(?:不加|不要|不使用|不用|没有|no|without)\s*(?:Markdown\s*)?(?:代码块|代码围栏|code fences?)', '', clause, flags=re.I)
        if re.search(r'代码块|代码围栏|示例|解释\s*JSON|翻译|举例|比如|例如|如果|\b(?:example|explain|translate|if)\b', exclusion, re.I):
            continue
        match = re.search(r'(?:只|仅)(?:输出|返回|给出)\s*(?:约定的|指定的|最终的)?\s*JSON\b'
                     r'|(?:输出|返回)\s*JSON\s*[:：]'
                     r'|\b(?:only\s+(?:output|return)\s+JSON|(?:output|return)\s+only\s+JSON|JSON\s+only)\b', clause, re.I)
        if match and not re.search(r'(?:不要|不必|无需|禁止|别|not)\s*$', clause[:match.start()], re.I):
            return OutputContract()
    return None
