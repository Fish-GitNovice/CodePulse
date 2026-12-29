"""Reasoning effort is independent of the legacy output-length preference.

Protocol references:
https://api-docs.deepseek.com/guides/thinking_mode
https://developers.openai.com/api/docs/guides/reasoning
https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/output_config_param.py
"""
from copy import deepcopy
from dataclasses import dataclass, replace
import re
import os


REASONING_LEVELS = ("low", "high", "max")
REASONING_TITLES = {"low": "Low", "high": "High", "max": "Max"}

# 档位在"思考预算"方言里的份额：推理 token 与正文共用 max_tokens，越高给思考越多，
# 但始终给正文留四分之一——否则一次长思考就能把正文挤成空回复。
THINKING_SHARE = {"low": 0.25, "high": 0.5, "max": 0.75}
MIN_THINKING_BUDGET = 2_048
MIN_ANSWER_BUDGET = 2_048


def _mapping(value):
    return dict(value) if isinstance(value, dict) else {}


def _model(config):
    return str(getattr(config, 'model', '')).lower().split('/')[-1]


def _deepseek_toggle(config):
    slug = _canonical_deepseek_slug(_model(config))
    return bool(re.match(r'^deepseek-v4(?:[.\-_]|$)', slug)) or slug in {'deepseek-pro', 'deepseek-flash'}


def _dashscope_effort(config):
    """Qwen 3.8 quantizes budgets to low/medium/xhigh; send those values directly."""
    return (getattr(config, 'provider', '') == 'dashscope'
            and getattr(config, 'protocol', '') == 'openai-compat'
            and bool(re.match(r'qwen3\.8-(?:max|plus|flash|omni|\d+(?:\.\d+)?[bt])(?:-|$)', _model(config))))


def _dashscope_toggle(config):
    return (getattr(config, 'provider', '') == 'dashscope'
            and getattr(config, 'protocol', '') == 'openai-compat'
            and (budget_dialect(config) or _dashscope_effort(config) or _deepseek_toggle(config)))


def _uses_enable_thinking(config):
    """DashScope 系列与显式配置为 budget 方言的兼容端点均使用 enable_thinking 开关。"""
    return _dashscope_toggle(config) or budget_dialect(config)


def _dashscope_default_thinking(config):
    # Unlike Qwen 3.5+, the Plus/Flash aliases and Kimi 2.5/2.6 default to off.
    return not _model(config).startswith(('qwen-plus', 'qwen-flash', 'kimi-k2.5', 'kimi-k2.6'))


def budget_dialect(config):
    """该模型用 ``thinking_budget`` 表达思考长度，而不是 effort 枚举。

    Only known hybrid chat families qualify by default; explicit
    ``reasoning_dialect="budget"`` acts as a configurable override for
    unrecognized ``openai-compat`` models.
    Qwen 3.8 uses effort controls to avoid budgets collapsing into the same tier.
    Reference: https://help.aliyun.com/zh/model-studio/deep-thinking
    """
    if getattr(config, 'protocol', '') != 'openai-compat':
        return False
    explicit_dialect = str(getattr(config, 'reasoning_dialect', '') or '').strip().lower()
    if explicit_dialect == 'effort':
        return False
    if explicit_dialect == 'budget':
        return True
    if getattr(config, 'provider', '') != 'dashscope':
        return False
    model = _model(config)
    if '/' in str(getattr(config, 'model', '')) or _dashscope_effort(config):
        return False
    if model.startswith('qwen-plus-'):
        snapshot = model.removeprefix('qwen-plus-').replace('-', '')
        if snapshot.isdigit() and (len(snapshot) != 8 or snapshot < '20250428'):
            return False
    return bool(re.fullmatch(
        r'(?:qwen3\.[567]-(?:max|plus|flash)(?:-(?:preview|latest|\d+))*'
        r'|qwen3(?:\.[567])?-\d+(?:\.\d+)?[bt](?:-a\d+b)?(?:-thinking)?(?:-\d+)?'
        r'|qwen3-vl-\d+b(?:-a\d+b)?-thinking(?:-\d+)?'
        r'|qwen-(?:plus|flash)(?:-(?:latest|\d+))*'
        r'|glm-(?:4\.[567]|5(?:\.\d+)?)(?:-(?:air|flash|\d+))*'
        r'|kimi-k(?:2\.[567]|3(?:\.\d+)?)(?:-code)?(?:-\d+)?)', model))


def _thinking_budget_bounds(config) -> tuple[int, int]:
    """返回预算方言模型的 (最小预算, 最大预算) 约束，避免超出各厂商阈值。"""
    model = _model(config)
    if model.startswith(('glm-', 'kimi-k')):
        return (MIN_THINKING_BUDGET, 32_768)
    if re.match(r'qwen3\.[567](?:-|$)', model):
        return (MIN_THINKING_BUDGET, 81_920)
    if model.startswith(('qwen-plus', 'qwen-flash', 'qwen3-')):
        return (MIN_THINKING_BUDGET, 38_912)
    return (MIN_THINKING_BUDGET, 32_768)


def thinking_budget(config):
    """配置里已经写好的思考预算；没有就返回 None（表示模型默认值）。"""
    params = _mapping(getattr(config, 'params', None))
    extra = _mapping(params.get('extra_body'))
    value = extra.get('thinking_budget', params.get('thinking_budget'))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return None


def thinking_quota(
    level: str,
    total: int,
    *,
    min_budget: int = MIN_THINKING_BUDGET,
    max_budget: int | None = None,
) -> int:
    """档位 → 思考预算。``total`` 是本轮输出上限（思考与正文共用）。"""
    total_int = max(0, int(total))
    answer_floor = (
        min(MIN_ANSWER_BUDGET, max(512, total_int // 4))
        if total_int < min_budget + MIN_ANSWER_BUDGET
        else MIN_ANSWER_BUDGET
    )
    ceiling = max(1_024, total_int - answer_floor) if total_int > 1_024 else total_int
    if max_budget is not None:
        ceiling = min(ceiling, max(1_024, int(max_budget)))
    floor = min(int(min_budget), ceiling)
    share = THINKING_SHARE.get(level, THINKING_SHARE['high'])
    base = min(total_int, int(ceiling / THINKING_SHARE['max']))
    raw = int(round(base * share))
    if ceiling - floor >= 2_048 and raw >= 2_048:
        raw = int(round(raw / 1_024)) * 1_024
    return max(floor, min(ceiling, raw))


def reasoning_active(config) -> bool:
    """这次请求会不会真的产生推理 token。

    输出预算与采样参数都要按它判断：推理 token 算在 max_tokens 里，把预算压到
    推理都装不下，用户看到的是截断或空回复。与 ``effective_thinking`` 的区别是
    这里回答"会不会思考"，未知默认状态的兼容端点按不思考处理（除非显式配置）。
    """
    explicit = getattr(config, 'thinking', None)
    if explicit is not None:
        return explicit
    kind, effort = _controls(config)
    if kind == 'disabled' or effort == 'none':
        return False
    if kind in {'enabled', 'adaptive'} or effort is not None or thinking_budget(config):
        return True
    if _dashscope_toggle(config):
        return _dashscope_default_thinking(config)
    if _deepseek_toggle(config):
        return True
    return effective_thinking(config) is True


def _controls(config):
    """Effective raw controls; extra_body is merged last by SDK transports."""
    params = _mapping(getattr(config, 'params', None))
    extra = _mapping(params.get('extra_body'))
    thinking = _mapping(extra.get('thinking', params.get('thinking')))
    if _uses_enable_thinking(config):
        enabled = extra.get('enable_thinking', params.get('enable_thinking'))
        if isinstance(enabled, bool):
            thinking = {'type': 'enabled' if enabled else 'disabled'}
    protocol = getattr(config, 'protocol', '')
    if protocol == 'openai':
        effort = {**_mapping(params.get('reasoning')), **_mapping(extra.get('reasoning'))}.get('effort')
    elif protocol == 'anthropic':
        effort = {**_mapping(params.get('output_config')), **_mapping(extra.get('output_config'))}.get('effort')
    else:
        effort = extra.get('reasoning_effort', params.get('reasoning_effort'))
    return thinking.get('type'), effort


def _canonical_deepseek_slug(model: object) -> str:
    from .llm.validator import canonical_deepseek_slug
    return canonical_deepseek_slug(model)


def _forced_effort_reasoning(config) -> str:
    """已知强制思考（禁用报 400）且仅靠 reasoning_effort(low/high/max) 控档的兼容模型族。

    返回家族键（'glm' / 'kimi'）或空串；DashScope 预算方言保持独立，互不干扰。
    """
    if getattr(config, 'protocol', '') != 'openai-compat':
        return ""
    if budget_dialect(config):
        return ""
    model = _model(config)
    if re.match(r'^glm-5\.[34](?:-|$)', model):
        return "glm"
    if re.match(r'^kimi-k3(?:[.\-]|$)', model):
        return "kimi"
    return ""


def _glm_forced_reasoning(config) -> bool:
    """智谱官方 GLM-5.3/5.4 系列：强制思考（禁用报 400），支持 reasoning_effort low/high/max。"""
    return _forced_effort_reasoning(config) == "glm"


def can_disable_thinking(config):
    """Known mandatory-reasoning models cannot be sent an invented 'none'."""
    model = _model(config)
    if _forced_effort_reasoning(config):
        return False
    if getattr(config, 'protocol', '') == 'anthropic' or _deepseek_toggle(config):
        return True
    if model.startswith(('o1', 'o3', 'o4', 'gpt-6-astra', 'gpt-6.1-sol', 'deepseek-reasoner', 'deepseek-r1')):
        return False
    if (getattr(config, 'provider', '') == 'dashscope'
            and (model.startswith(('qwen3.8-2.4t', 'qwen3.8-2.5t', 'qwen3-vl-', 'kimi-k2.7'))
                 or '-thinking' in model)):
        return False
    if model.startswith('gpt-5') and ('-pro' in model or re.match(r'gpt-5(?:$|-(?!chat))', model)):
        return False
    return True


def effective_thinking(config):
    """Resolve explicit mode, advanced controls, then known server defaults.

    None is an unknown/inherited server state, not an instruction to disable.
    """
    explicit = getattr(config, 'thinking', None)
    if explicit is not None:
        return explicit
    kind, effort = _controls(config)
    if kind == 'disabled' or effort == 'none':
        return False
    if kind in {'enabled', 'adaptive'}:
        return True
    if getattr(config, 'protocol', '') != 'anthropic' and effort is not None:
        return True
    if _deepseek_toggle(config) or _model(config).startswith('deepseek-reasoner'):
        return True
    if _dashscope_toggle(config):
        return _dashscope_default_thinking(config)
    if not can_disable_thinking(config):
        return True
    if getattr(config, 'protocol', '') == 'anthropic' or _model(config).startswith('gpt-5.1'):
        return False
    return None


@dataclass(frozen=True)
class SamplingPolicy:
    temperature: bool = True
    top_p: bool = True
    top_p_min: float | None = None
    reason: str = ''


def sampling_policy(config):
    enabled = effective_thinking(config)
    explicit = getattr(config, 'thinking', None)
    if enabled is not True and explicit is not False and _controls(config)[1] not in (None, 'none'):
        # 只有 ``effort: none`` 的推理模型才接受 temperature/top_p；选了档位就是
        # 正在推理，哪怕模型自身默认状态未知。显式关闭思考时以用户为准。
        enabled = True
    if enabled is not True and explicit is not False and thinking_budget(config):
        enabled = True
    if _deepseek_toggle(config):
        if enabled:
            # Explicit opt-in for compatible relays with a different sampling policy.
            if os.getenv("CODEPULSE_DEEPSEEK_SAMPLING", "").lower() == "passthrough":
                return SamplingPolicy()
            return SamplingPolicy(False, True, .95, '思考模式下温度不生效；关闭思考后可调整。')
        return SamplingPolicy(True, False, reason='非思考模式下 top_p 固定为 1。')
    if enabled and not (budget_dialect(config) or _dashscope_effort(config)):
        # 预算方言（百炼通义）在思考模式下**仍然**接受 temperature/top_p，官方推荐
        # 0.6 / 0.95，不能跟着 OpenAI / Anthropic 的规则一起剥掉。
        return SamplingPolicy(False, False, reason='当前思考模式不支持自定义采样参数。')
    return SamplingPolicy()


def generation_parameters(config, *, allow_sampling=None):
    """One policy for typed fields and advanced overrides, without mutating drafts."""
    options = {}
    for name in ('temperature', 'top_p'):
        value = getattr(config, name, None)
        if value is not None:
            options[name] = value
    options.update(deepcopy(getattr(config, 'params', {}) or {}))
    extra = _mapping(options.get('extra_body'))
    policy = sampling_policy(config)
    for name, allowed in (('temperature', policy.temperature), ('top_p', policy.top_p)):
        if allow_sampling is False or not allowed:
            options.pop(name, None)
            extra.pop(name, None)
    if policy.top_p and policy.top_p_min is not None and allow_sampling is not False:
        for container in (options, extra):
            value = container.get('top_p')
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < policy.top_p_min:
                container['top_p'] = policy.top_p_min

    explicit = getattr(config, 'thinking', None)
    protocol = getattr(config, 'protocol', '')
    if _uses_enable_thinking(config):
        # These are extension fields, not keyword arguments accepted by the SDK.
        for name in ('enable_thinking', 'thinking_budget'):
            if name in options:
                extra.setdefault(name, options.pop(name))
        if 'thinking_budget' in extra:
            options.pop('reasoning_effort', None)
            extra.pop('reasoning_effort', None)
        enabled = extra.get('enable_thinking')
        if explicit is None and isinstance(enabled, bool):
            explicit = enabled
    if _deepseek_toggle(config):
        kind, _effort = _controls(config)
        if explicit is None and kind in {'enabled', 'disabled'}:
            explicit = kind == 'enabled'
        if protocol == 'openai-compat':
            raw = options.pop('thinking', None)
            if raw is not None and 'thinking' not in extra:
                extra['thinking'] = raw
        elif protocol == 'openai':
            options.pop('thinking', None)
            extra.pop('thinking', None)
    if explicit is not None:
        if explicit is False and not can_disable_thinking(config):
            raise ValueError(f'模型 {config.model} 不支持关闭思考，请选择使用模型默认或开启。')
        if _uses_enable_thinking(config):
            options.pop('thinking', None)
            extra.pop('thinking', None)
            extra['enable_thinking'] = explicit
            if budget_dialect(config) or not explicit:
                options.pop('reasoning_effort', None)
                extra.pop('reasoning_effort', None)
            elif extra.get('reasoning_effort', options.get('reasoning_effort')) == 'none':
                options.pop('reasoning_effort', None)
                extra.pop('reasoning_effort', None)
            if not explicit:
                extra.pop('thinking_budget', None)
        elif _deepseek_toggle(config) and protocol == 'openai-compat':
            options.pop('thinking', None)
            extra['thinking'] = {'type': 'enabled' if explicit else 'disabled'}
            if not explicit:
                options.pop('reasoning_effort', None)
                extra.pop('reasoning_effort', None)
            elif extra.get('reasoning_effort', options.get('reasoning_effort')) == 'none':
                options.pop('reasoning_effort', None)
                extra.pop('reasoning_effort', None)
        elif protocol == 'anthropic':
            extra.pop('thinking', None)
            if not explicit or _deepseek_toggle(config):
                options['thinking'] = {'type': 'enabled' if explicit else 'disabled'}
                if not explicit and _deepseek_toggle(config):
                    for container in (options, extra):
                        output = _mapping(container.get('output_config'))
                        output.pop('effort', None)
                        if output:
                            container['output_config'] = output
                        else:
                            container.pop('output_config', None)
        elif reasoning_options(config):
            if protocol == 'openai':
                reasoning = {**_mapping(options.get('reasoning')), **_mapping(extra.pop('reasoning', None))}
                if not explicit:
                    reasoning['effort'] = 'none'
                    reasoning.pop('summary', None)
                elif reasoning.get('effort') in (None, 'none'):
                    reasoning['effort'] = 'high'
                options['reasoning'] = reasoning
            elif protocol == 'openai-compat':
                effort = extra.pop('reasoning_effort', options.get('reasoning_effort'))
                options['reasoning_effort'] = (effort if effort not in (None, 'none') else 'high') if explicit else 'none'
        elif explicit is False and not _model(config).startswith(('gpt-4', 'gpt-3')):
            # An explicit off for an unknown compatible model must still ask
            # the endpoint to disable reasoning, rather than silently omitting it.
            # Unsupported endpoints can reject this explicit user choice.
            if protocol == 'openai':
                reasoning = {**_mapping(options.get('reasoning')), **_mapping(extra.pop('reasoning', None))}
                reasoning.pop('summary', None)
                options['reasoning'] = {**reasoning, 'effort': 'none'}
            elif protocol == 'openai-compat':
                extra.pop('reasoning_effort', None)
                options['reasoning_effort'] = 'none'
    if extra:
        options['extra_body'] = extra
    elif 'extra_body' in options:
        options.pop('extra_body')
    return options


def _inferred_reasoning_options(config):
    """按已知模型家族或显式 reasoning_dialect 推断 (UI 档位, API 值) 对。"""
    model = str(getattr(config, "model", "")).lower().split("/")[-1]
    protocol = getattr(config, "protocol", "")
    if budget_dialect(config):
        # 预算方言：档位落成 thinking_budget，API 值只是 UI 档位的占位（见
        # with_reasoning_level），因此三档全开。
        return tuple((level, level) for level in REASONING_LEVELS)
    if _dashscope_effort(config):
        return (("low", "low"), ("high", "medium"), ("max", "xhigh"))
    deepseek_slug = _canonical_deepseek_slug(model)
    if re.match(r"^deepseek-v4(?:[.\-_]|$)", deepseek_slug) or deepseek_slug in {"deepseek-pro", "deepseek-flash"}:
        return tuple((level, level) for level in REASONING_LEVELS)
    if _forced_effort_reasoning(config):
        return tuple((level, level) for level in REASONING_LEVELS)
    if protocol in {"openai", "openai-compat"}:
        if model.startswith(("gpt-5", "gpt-6")) and "chat" not in model:
            modern = model.startswith("gpt-6") or bool(re.match(r"gpt-5\.[2-9]", model))
            levels = [("low", "medium" if model.startswith("gpt-6") else "low"), ("high", "high")]
            if modern:
                levels.append(("max", "max" if model.startswith("gpt-6") else "xhigh"))
            if "-pro" in model:
                levels = [item for item in levels if item[0] != "low"]
            return tuple(levels)
        if model.startswith(("o1", "o3", "o4")) and "pro" not in model:
            return (("low", "low"), ("high", "high"))
    if protocol == "anthropic":
        # Effort and adaptive thinking are supported by the 4.6+ families.
        normal = model.replace(".", "-")
        match = re.match(r"claude-(opus|sonnet)-4-(\d+)(?:-|$)", normal)
        if match and int(match.group(2)) >= 6:
            family, minor = match.group(1), int(match.group(2))
            levels = [("low", "low"), ("high", "high")]
            if family == "opus" and minor == 7:
                levels.append(("max", "xhigh"))
            elif (family == "opus" and minor >= 6) or minor >= 8:
                levels.append(("max", "max"))
            return tuple(levels)
    if str(getattr(config, "reasoning_dialect", "") or "").strip().lower() == "effort":
        # 未识别型号显式开启 effort 方言时，走三家协议普遍兼容的 low/medium/high。
        return (("low", "low"), ("high", "medium"), ("max", "high"))
    return ()


def reasoning_options(config):
    """Return (UI level, API effort) pairs for supported or explicitly declared models.

    Unknown gateways/models keep their original configuration unless
    ``reasoning_efforts`` or ``reasoning_dialect`` is configured.
    """
    protocol = getattr(config, "protocol", "")
    if protocol not in {"openai", "openai-compat", "anthropic"}:
        return ()
    inferred = _inferred_reasoning_options(config)
    declared = tuple(getattr(config, "reasoning_efforts", ()) or ())
    effort_map = _mapping(getattr(config, "reasoning_effort_map", None))
    if declared:
        if budget_dialect(config):
            pairs = [(level, level) for level in REASONING_LEVELS if level in declared]
        elif inferred:
            inferred_map = dict(inferred)
            default_map = {"low": "low", "high": "high", "max": "high"}
            pairs = [
                (level, inferred_map.get(level, default_map[level]))
                for level in REASONING_LEVELS
                if level in declared
            ]
        else:
            # 未识别型号手动声明档位时，避免把 UI 内部的 "max" 原样发往仅认
            # low/medium/high 的兼容端点引发 400；包含 max 时映射为 low/medium/high。
            if "max" in declared and "high" in declared:
                safe_map = {"low": "low", "high": "medium", "max": "high"}
            else:
                safe_map = {"low": "low", "high": "high", "max": "high"}
            pairs = [(level, safe_map[level]) for level in REASONING_LEVELS if level in declared]
    else:
        pairs = list(inferred)
    if effort_map and not budget_dialect(config):
        pairs = [
            (
                level,
                effort_map[level].strip().lower()
                if isinstance(effort_map.get(level), str) and effort_map[level].strip()
                else api_value,
            )
            for level, api_value in pairs
        ]
    return tuple(pairs)


def reasoning_title(config, level):
    """Use stable UI labels; model-specific API values belong in request mapping."""
    return REASONING_TITLES.get(level, level)


def reasoning_level_hint(config, level="") -> str:
    """当 UI 档位与实际发送的接口 effort 值不一致时，返回可读提示；否则返回空串。"""
    if not level or budget_dialect(config):
        return ""
    api_value = dict(reasoning_options(config)).get(level, "")
    if not api_value or api_value == level:
        return ""
    return f"接口值：{api_value}"


def effective_reasoning_level(config, requested=""):
    options = reasoning_options(config)
    if not options:
        return ""
    if getattr(config, 'thinking', None) is False:
        return ''
    if requested in REASONING_LEVELS:
        return requested if requested in dict(options) else options[-1][0]
    kind, effort = _controls(config)
    if getattr(config, 'thinking', None) is not True and (kind == 'disabled' or effort == 'none'):
        return ''
    if budget_dialect(config):
        return _level_for_budget(config)
    if getattr(config, 'thinking', None) is True and effort == 'none':
        effort = None
    for level, api_value in options:
        if effort == api_value:
            return level
    if effort is not None:
        return ""
    if _deepseek_toggle(config) and effective_thinking(config):
        return "high"  # DeepSeek V4's documented default.
    return ""


def reasoning_label(config) -> str:
    """环境块用的档位标签；思考关闭或档位未声明时返回空串。

    只组合 ``effective_thinking`` 与 ``effective_reasoning_level``：档位与 API
    effort 的映射已经在那两个函数里处理完，这里不引入新判断。空串的含义是
    "这次请求没有可声明的档位"，调用侧据此整行省略，而不是让模型去猜。
    """
    if effective_thinking(config) is False:
        return ""
    level = effective_reasoning_level(config)
    return reasoning_title(config, level) if level else ""


def continuation_config(config):
    """Use low effort for routine receipts without enabling or raising thinking.

    The caller retains the original config for new evidence and diagnostics.
    Unknown dialects and explicitly smaller custom budgets pass through intact.
    """
    options = dict(reasoning_options(config))
    if not reasoning_active(config) or 'low' not in options:
        return config
    _, effort = _controls(config)
    ranks = {'none': 0, 'minimal': 1, 'low': 2, 'medium': 3, 'high': 4, 'xhigh': 5, 'max': 6}
    if not budget_dialect(config) and effort is not None:
        if not isinstance(effort, str) or effort not in ranks or ranks[effort] <= ranks.get(options['low'], 0):
            return config
    reduced = with_reasoning_level(config, 'low')
    original_budget, reduced_budget = thinking_budget(config), thinking_budget(reduced)
    if reduced_budget is not None:
        # A regular Low selection can still allow thousands of tokens. A
        # confirmed execution receipt only needs the minimum thinking budget.
        reduced_budget = min(reduced_budget, MIN_THINKING_BUDGET)
        params = deepcopy(reduced.params)
        if isinstance(params.get('extra_body'), dict):
            params['extra_body']['thinking_budget'] = reduced_budget
        elif 'thinking_budget' in params:
            params['thinking_budget'] = reduced_budget
        else:
            params.setdefault('extra_body', {})['thinking_budget'] = reduced_budget
        reduced = replace(reduced, params=params)
    if original_budget is not None and reduced_budget is not None and original_budget <= reduced_budget:
        return config
    return reduced


def _level_for_budget(config) -> str:
    """``thinking_budget`` 反推最接近的档位；没配（用模型默认）时返回空串。"""
    budget = thinking_budget(config)
    if budget is None:
        return ""
    total = _quota_total(config)
    min_budget, max_budget = _thinking_budget_bounds(config)
    return min(
        REASONING_LEVELS,
        key=lambda level: abs(
            thinking_quota(level, total, min_budget=min_budget, max_budget=max_budget) - budget
        ),
    )


def with_reasoning_level(config, requested=""):
    """Copy the config for this request; leave stored credentials/params intact."""
    options = reasoning_options(config)
    if requested not in REASONING_LEVELS or not options:
        return config
    if getattr(config, 'thinking', None) is False:
        return config
    level = effective_reasoning_level(config, requested)
    params = dict(getattr(config, "params", {}) or {})
    extra = _mapping(params.get("extra_body"))
    if budget_dialect(config):
        # Preserve server defaults unless selecting a level must explicitly
        # enable thinking; an explicit config.thinking=False still wins above.
        params.pop("reasoning_effort", None)
        extra.pop("reasoning_effort", None)
        params.pop("thinking_budget", None)
        min_budget, max_budget = _thinking_budget_bounds(config)
        extra["thinking_budget"] = thinking_quota(
            level, _quota_total(config), min_budget=min_budget, max_budget=max_budget
        )
        needs_enable = (
            _controls(config)[0] == 'disabled'
            or (getattr(config, 'provider', '') == 'dashscope' and not _dashscope_default_thinking(config))
            or getattr(config, 'provider', '') != 'dashscope'
        )
        if needs_enable:
            params.pop('enable_thinking', None)
            extra['enable_thinking'] = True
        params["extra_body"] = extra
        return replace(config, params=params)
    effort = dict(options)[level]
    protocol = config.protocol
    deepseek = _is_deepseek(config.model)
    thinking = config.thinking
    if protocol == "openai":
        params["reasoning"] = {**_mapping(extra.pop("reasoning", None)),
                               **_mapping(params.get("reasoning")), "effort": effort}
    elif protocol == "anthropic":
        params["output_config"] = {**_mapping(extra.pop("output_config", None)),
                                   **_mapping(params.get("output_config")), "effort": effort}
        extra.pop("thinking", None)
        params["thinking"] = {"type": "enabled" if deepseek else "adaptive"}
        thinking = True
    else:
        params["reasoning_effort"] = effort
        extra.pop("reasoning_effort", None)
        if _dashscope_effort(config):
            params.pop('thinking_budget', None)
            extra.pop('thinking_budget', None)
            if _controls(config)[0] == 'disabled':
                params.pop('enable_thinking', None)
                extra['enable_thinking'] = True
        elif deepseek and _dashscope_toggle(config):
            extra.pop('thinking', None)
            params.pop('thinking', None)
            extra['enable_thinking'] = True
        elif deepseek:
            extra["thinking"] = {"type": "enabled"}
    if extra:
        params["extra_body"] = extra
    else:
        params.pop("extra_body", None)
    # Keep draft sampling values; the shared effective policy decides what is sent.
    return replace(config, params=params, thinking=thinking)


# ───────── 单轮输出预算：跟随官方档位，而不是一个固定值 ─────────
# DeepSeek V4 的思考默认开启，官方口径（deepseek-recipe 的 resolve_max_tokens）
# 是三档：不思考 8192、思考 65536、思考 max effort 131072。CodePulse 原来的 4096
# 会被推理过程本身吃光——正文还没开始就撞 length，协议层抛"输出被截断"，
# 用户看到的现象是"一开思考就报错"。
from .harness_profile import is_slim

DEFAULT_OUTPUT_BUDGET = 4096           # 目录没信息、也没配置时的保守值（legacy）
SLIM_DEFAULT_OUTPUT_BUDGET = 16_384    # 现代模型的默认输出上限（slim）
DASHSCOPE_OUTPUT_BUDGET = 32_768       # 百炼通义（qwen3.6-flash）非思考轮的上限
DASHSCOPE_THINKING_OUTPUT_BUDGET = 65_536   # 思考轮：思考与正文共用这一份额度
DEEPSEEK_OUTPUT_BUDGET = 8192          # 非思考轮
DEEPSEEK_THINKING_OUTPUT_BUDGET = 65_536
DEEPSEEK_MAX_EFFORT_OUTPUT_BUDGET = 131_072
ZHIPU_THINKING_OUTPUT_BUDGET = 65_536
ZHIPU_MAX_EFFORT_OUTPUT_BUDGET = 131_072
KIMI_THINKING_OUTPUT_BUDGET = 131_072
# 未收录的兼容思考模型在运行时被证实会消耗思考 token 时，单次提升至该安全基线（仍受窗口余量约束）。
DISCOVERED_THINKING_OUTPUT_BUDGET = 65_536
MIN_OUTPUT_BUDGET = 1024

# 后台请求（记忆提取 / 压缩摘要）的默认预算：输出很短，不需要给大额度。
BACKGROUND_OUTPUT_BUDGET = 2_048
# 关不掉思考的型号（gpt-5-pro / o1 系）：思考一定会吃额度，小预算必被截断。
MANDATORY_THINKING_BUDGET = 16_384

# effort 方言没有可写的思考预算，只能用经验值估计思考占用的额度。
EFFORT_RESERVE = {"low": 4_096, "high": 8_192, "max": 16_384}


def _is_deepseek(model: object) -> bool:
    return bool(_canonical_deepseek_slug(model))


def _positive(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if int(value) > 0 else None


def _effective_context_window(config) -> int | None:
    explicit = _positive(getattr(config, "context_window", None))
    if explicit is not None:
        return explicit
    model = str(getattr(config, "model", "") or "").strip()
    if not model:
        return None
    from .llm.validator import resolve_context_window

    return resolve_context_window(None, model, getattr(config, "protocol", None))


def _quota_total(config) -> int:
    """档位 → thinking_budget 的分母。

    不能用 ``output_budget()``：它自己要通过档位推导预算，两边互相调用就成环了。
    这里只读配置与上下文窗口，口径与 ``output_budget`` 保持一致。
    """
    total = _positive(getattr(config, "max_output_tokens", None)) or DASHSCOPE_THINKING_OUTPUT_BUDGET
    window = _effective_context_window(config)
    if window:
        total = min(total, max(MIN_ANSWER_BUDGET * 4, window // 2))
    return total


def reasoning_reserve(config) -> int:
    """思考大约占掉多少输出额度；不推理时为 0。

    思考 token 与正文共用 ``max_tokens``：后台请求、快速档把预算压到一千出头时，
    模型思考完就没额度写正文，协议层直接判截断。压缩摘要与能力档位都靠这个数
    把额度抬回来。

    effort 方言没有可写的思考预算，只能估：基预算大的模型（DeepSeek 思考档
    65536）留一半给思考，上限是我们经验估计的两倍，避免把正文空间也吃掉。
    """
    if not reasoning_active(config):
        return 0
    level = effective_reasoning_level(config)
    if budget_dialect(config):
        min_budget, max_budget = _thinking_budget_bounds(config)
        return thinking_quota(
            level or "high", _quota_total(config), min_budget=min_budget, max_budget=max_budget
        )
    estimate = EFFORT_RESERVE.get(level, EFFORT_RESERVE["high"])
    return min(max(MIN_ANSWER_BUDGET, output_budget(config) // 2), estimate * 2)


def reasoning_floor(config) -> int:
    """推理轮的最低输出预算：（估计的）思考额度 + 正文最低额度。"""
    reserve = reasoning_reserve(config)
    return reserve + MIN_ANSWER_BUDGET if reserve else 0


def output_budget(config) -> int:
    """单轮输出预算：配置里钉了就用配置的，否则按模型的官方档位推导。

    四条边界：
    - 配置值一律尊重，**包括显式的 4096**——不再把 4096 当成"没配过"的哨兵，
      想写 4096 的用户拿到的就是 4096；
    - 只对 DeepSeek 与百炼通义推导。别家模型的思考成本差异太大，放大预算属于瞎猜；
    - 通义千问的思考与正文共用 max_tokens，非思考轮用小额度、思考轮用官方上限；
    - 预算不超过上下文窗口的一半——另一半要留给输入，否则请求会被 API 直接拒绝。
    """
    configured = _positive(getattr(config, "max_output_tokens", None))
    if configured is not None:
        return configured
    if budget_dialect(config) or _dashscope_effort(config):
        budget = (DASHSCOPE_THINKING_OUTPUT_BUDGET if reasoning_active(config)
                  else DASHSCOPE_OUTPUT_BUDGET)
    elif _is_deepseek(getattr(config, "model", "")):
        level = effective_reasoning_level(config)
        if level == "max":
            budget = DEEPSEEK_MAX_EFFORT_OUTPUT_BUDGET
        elif effective_thinking(config):
            budget = DEEPSEEK_THINKING_OUTPUT_BUDGET
        else:
            budget = DEEPSEEK_OUTPUT_BUDGET
    elif _forced_effort_reasoning(config) == "glm":
        level = effective_reasoning_level(config)
        budget = (ZHIPU_MAX_EFFORT_OUTPUT_BUDGET if level == "max"
                  else ZHIPU_THINKING_OUTPUT_BUDGET)
    elif _forced_effort_reasoning(config) == "kimi":
        budget = KIMI_THINKING_OUTPUT_BUDGET
    elif not can_disable_thinking(config) and reasoning_active(config):
        # 强制思考型号（o1 / gpt-5-pro / gpt-6-astra 等）前台对话同样需要兜住
        # 思考消耗，否则 4096 默认上限会在首次请求被推理吃光导致截断。
        level = effective_reasoning_level(config)
        reserve = EFFORT_RESERVE.get(level, 0)
        budget = max(MANDATORY_THINKING_BUDGET, reserve + MIN_ANSWER_BUDGET if reserve else 0)
    elif reasoning_active(config):
        level = effective_reasoning_level(config)
        reserve = EFFORT_RESERVE.get(level, EFFORT_RESERVE["high"])
        base_default = SLIM_DEFAULT_OUTPUT_BUDGET if is_slim() else DEFAULT_OUTPUT_BUDGET
        budget = max(base_default, reserve + MIN_ANSWER_BUDGET)
    else:
        budget = SLIM_DEFAULT_OUTPUT_BUDGET if is_slim() else DEFAULT_OUTPUT_BUDGET
    window = _effective_context_window(config)
    if window:
        budget = min(budget, max(MIN_OUTPUT_BUDGET, window // 2))
    return budget


def background_config(config, *, max_output_tokens=None, reset_reasoning=False):
    """后台请求（记忆提取 / 压缩摘要）用的配置：能关思考就关，关不掉就给足额度。

    后台请求的输出都很短，而思考模型会把额度花在推理上：记忆提取按 2048 下发时，
    qwen3.6 / deepseek-v4 这类默认思考的型号直接撞 length，摘要则被截断成失败。
    这里统一两条规则：
    - 支持关闭思考的推理模型：显式关闭，额度全留给正文；
    - 强制思考的型号：预算抬到推理下限之上，避免"思考完就没额度写正文"。
    """
    if reset_reasoning:
        # A cheaper summary model must not inherit the chat model's wire dialect.
        params = deepcopy(getattr(config, 'params', {}) or {})
        for container in (params, _mapping(params.get('extra_body'))):
            for name in ('reasoning', 'reasoning_effort', 'thinking', 'thinking_budget', 'enable_thinking'):
                container.pop(name, None)
            output = _mapping(container.get('output_config'))
            output.pop('effort', None)
            if output:
                container['output_config'] = output
            else:
                container.pop('output_config', None)
            if container is not params:
                if container:
                    params['extra_body'] = container
                else:
                    params.pop('extra_body', None)
        config = replace(config, thinking=None, params=params)
    budget = _positive(max_output_tokens) or BACKGROUND_OUTPUT_BUDGET
    params = deepcopy(getattr(config, "params", {}) or {})
    extra = _mapping(params.get("extra_body"))
    thinking = getattr(config, "thinking", None)
    if reasoning_active(config) and can_disable_thinking(config):
        thinking = False
        for container in (params, extra):
            for name in ("reasoning", "reasoning_effort", "thinking", "thinking_budget", "enable_thinking"):
                container.pop(name, None)
            output = _mapping(container.get("output_config"))
            output.pop("effort", None)
            if output:
                container["output_config"] = output
            else:
                container.pop("output_config", None)
        if budget_dialect(config) or _dashscope_effort(config):
            extra["enable_thinking"] = False
    elif reasoning_active(config):
        budget = max(budget, MANDATORY_THINKING_BUDGET)
    if extra:
        params["extra_body"] = extra
    else:
        params.pop("extra_body", None)
    return replace(config, max_output_tokens=budget, params=params, thinking=thinking)
