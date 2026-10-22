"""Reasoning effort is independent of the legacy output-length preference.

Protocol references:
https://api-docs.deepseek.com/guides/thinking_mode
https://developers.openai.com/api/docs/guides/reasoning
https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/output_config_param.py
"""
from copy import deepcopy
from dataclasses import dataclass, replace
import re


REASONING_LEVELS = ("low", "high", "max")
REASONING_TITLES = {"low": "Low", "high": "High", "max": "Max"}


def _mapping(value):
    return dict(value) if isinstance(value, dict) else {}


def _model(config):
    return str(getattr(config, 'model', '')).lower().split('/')[-1]


def _deepseek_toggle(config):
    model = _model(config)
    return model.startswith('deepseek-v4') or model in {'deepseek-pro', 'deepseek-flash'}


def _controls(config):
    """Effective raw controls; extra_body is merged last by SDK transports."""
    params = _mapping(getattr(config, 'params', None))
    extra = _mapping(params.get('extra_body'))
    thinking = _mapping(extra.get('thinking', params.get('thinking')))
    protocol = getattr(config, 'protocol', '')
    if protocol == 'openai':
        effort = {**_mapping(params.get('reasoning')), **_mapping(extra.get('reasoning'))}.get('effort')
    elif protocol == 'anthropic':
        effort = {**_mapping(params.get('output_config')), **_mapping(extra.get('output_config'))}.get('effort')
    else:
        effort = extra.get('reasoning_effort', params.get('reasoning_effort'))
    return thinking.get('type'), effort


def can_disable_thinking(config):
    """Known mandatory-reasoning models cannot be sent an invented 'none'."""
    model = _model(config)
    if getattr(config, 'protocol', '') == 'anthropic' or _deepseek_toggle(config):
        return True
    if model.startswith(('o1', 'o3', 'o4', 'gpt-6-astra', 'gpt-6.1-sol', 'deepseek-reasoner', 'deepseek-r1')):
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
    if _deepseek_toggle(config):
        if enabled:
            return SamplingPolicy(False, True, .95, '思考模式下温度不生效；关闭思考后可调整。')
        return SamplingPolicy(True, False, reason='非思考模式下 top_p 固定为 1。')
    if enabled:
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
        if _deepseek_toggle(config) and protocol == 'openai-compat':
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


def reasoning_options(config):
    """Return (UI level, API effort) pairs only for known supported models.

    Unknown gateways/models keep their original configuration. In particular,
    a model advertising thinking does not necessarily accept effort controls.
    """
    model = str(getattr(config, "model", "")).lower().split("/")[-1]
    protocol = getattr(config, "protocol", "")
    if protocol not in {"openai", "openai-compat", "anthropic"}:
        return ()
    if model.startswith("deepseek-v4") or model in {"deepseek-pro", "deepseek-flash"}:
        return tuple((level, level) for level in REASONING_LEVELS)
    if protocol in {"openai", "openai-compat"}:
        if model.startswith(("gpt-5", "gpt-6")) and "chat" not in model:
            modern = model.startswith("gpt-6") or bool(re.match(r"gpt-5\.[2-9]", model))
            levels = [("low", "low"), ("high", "high")]
            if modern:
                levels.append(("max", "xhigh"))
            if "-pro" in model:
                levels = [item for item in levels if item[0] != "low"]
            return tuple(levels)
        if model.startswith(("o1", "o3", "o4")) and "pro" not in model:
            return (("low", "low"), ("high", "high"))
    if protocol == "anthropic":
        # Effort and adaptive thinking are supported by the 4.6+ families.
        normal = model.replace(".", "-")
        if re.match(r"claude-(opus|sonnet)-4-[6-9]", normal):
            levels = [("low", "low"), ("high", "high")]
            if "opus" in normal:
                levels.append(("max", "max"))
            return tuple(levels)
    return ()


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


def with_reasoning_level(config, requested=""):
    """Copy the config for this request; leave stored credentials/params intact."""
    options = reasoning_options(config)
    if requested not in REASONING_LEVELS or not options:
        return config
    if getattr(config, 'thinking', None) is False:
        return config
    level = effective_reasoning_level(config, requested)
    effort = dict(options)[level]
    params = dict(getattr(config, "params", {}) or {})
    extra = _mapping(params.get("extra_body"))
    protocol = config.protocol
    deepseek = config.model.lower().split("/")[-1].startswith("deepseek")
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
        if deepseek:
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
DEFAULT_OUTPUT_BUDGET = 4096           # "没配过"的哨兵值，与 provider_mapping 的判定一致
DEEPSEEK_OUTPUT_BUDGET = 8192          # 非思考轮
DEEPSEEK_THINKING_OUTPUT_BUDGET = 65_536
DEEPSEEK_MAX_EFFORT_OUTPUT_BUDGET = 131_072
MIN_OUTPUT_BUDGET = 1024


def _is_deepseek(model: object) -> bool:
    return str(model or "").lower().split("/")[-1].startswith("deepseek")


def output_budget(config) -> int:
    """单轮输出预算：用户钉过就用用户的，否则按模型的官方档位推导。

    三条边界，都是"不要自作主张"：
    - 只对 DeepSeek 家族推导。别家模型的思考成本差异太大，放大预算属于瞎猜；
    - ``4096`` 是"没配过"的哨兵（``provider_mapping`` 也按这条判定），显式写了
      任何别的值一律原样尊重；
    - 预算不超过上下文窗口的一半——另一半要留给输入，否则请求会被 API 直接拒绝。
      窗口没显式配置时不做这道限制（此时按协议默认值推，不会先撞窗口）。
    """
    configured = int(getattr(config, "max_output_tokens", DEFAULT_OUTPUT_BUDGET) or 0)
    if configured and configured != DEFAULT_OUTPUT_BUDGET:
        return configured
    if not _is_deepseek(getattr(config, "model", "")):
        return configured or DEFAULT_OUTPUT_BUDGET

    level = effective_reasoning_level(config)
    if level == "max":
        budget = DEEPSEEK_MAX_EFFORT_OUTPUT_BUDGET
    elif effective_thinking(config):
        budget = DEEPSEEK_THINKING_OUTPUT_BUDGET
    else:
        budget = DEEPSEEK_OUTPUT_BUDGET

    window = getattr(config, "context_window", None)
    if window:
        budget = min(budget, max(MIN_OUTPUT_BUDGET, int(window) // 2))
    return budget
