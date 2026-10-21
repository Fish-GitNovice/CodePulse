"""Reasoning effort is independent of the legacy output-length preference.

Protocol references:
https://api-docs.deepseek.com/guides/thinking_mode
https://developers.openai.com/api/docs/guides/reasoning
https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/output_config_param.py
"""
from dataclasses import replace
import re


REASONING_LEVELS = ("low", "high", "max")
REASONING_TITLES = {"low": "Low", "high": "High", "max": "Max"}


def _mapping(value):
    return dict(value) if isinstance(value, dict) else {}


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
    if requested in REASONING_LEVELS:
        return requested if requested in dict(options) else options[-1][0]
    params = getattr(config, "params", {}) or {}
    extra = _mapping(params.get("extra_body"))
    if getattr(config, "protocol", "") == "openai":
        effort = {**_mapping(extra.get("reasoning")), **_mapping(params.get("reasoning"))}.get("effort")
    elif getattr(config, "protocol", "") == "anthropic":
        effort = {**_mapping(extra.get("output_config")), **_mapping(params.get("output_config"))}.get("effort")
    else:
        effort = params.get("reasoning_effort")
        if effort is None:
            effort = extra.get("reasoning_effort")
    for level, api_value in options:
        if effort == api_value:
            return level
    if effort is not None:
        return ""
    thinking = _mapping(extra.get("thinking") or params.get("thinking"))
    if thinking.get("type") == "disabled":
        return ""
    if str(getattr(config, "model", "")).lower().startswith("deepseek"):
        return "high"  # DeepSeek V4's documented default.
    return ""


def with_reasoning_level(config, requested=""):
    """Copy the config for this request; leave stored credentials/params intact."""
    options = reasoning_options(config)
    if requested not in REASONING_LEVELS or not options:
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
        thinking = not deepseek  # The Anthropic adapter must not overwrite DeepSeek's toggle with a budget.
    else:
        params["reasoning_effort"] = effort
        extra.pop("reasoning_effort", None)
        if deepseek:
            extra["thinking"] = {"type": "enabled"}
    if extra:
        params["extra_body"] = extra
    else:
        params.pop("extra_body", None)
    # Effort selection doesn't force Responses summaries on. Sampling controls
    # are omitted for reasoning requests, while the stored config is untouched.
    return replace(config, params=params, thinking=thinking, temperature=None, top_p=None)
