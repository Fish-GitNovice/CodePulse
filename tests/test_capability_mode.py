"""能力模式（快速/均匀/极致）的底层生效验证。

不只验证界面下拉框存在，更验证档位真正改写了生成参数：
1. token 硬约束——快速档把 max_output_tokens 压到 1024、极致档放大到 8192；
2. prompt 软约束——三档分别注入对应的行为指令；
3. 持久化——capability_mode 在 Preferences 中往返。
"""

from types import SimpleNamespace

import pytest

from codepulse.desktop.shell import desktop_loop
from codepulse.desktop.shell.desktop_loop import CAPABILITY_DIRECTIVES, CAPABILITY_TOKEN_BUDGET, TurnRunner
from codepulse.preferences import Preferences, load_preferences, save_preferences


def test_capability_token_budget_maps_three_tiers():
    # 快速档有硬约束，均匀档不覆盖（沿用 config 原值），极致档放大。
    assert CAPABILITY_TOKEN_BUDGET["fast"] == 1024
    assert CAPABILITY_TOKEN_BUDGET["thorough"] == 8192
    assert "balanced" not in CAPABILITY_TOKEN_BUDGET


def test_capability_directives_cover_three_tiers():
    assert set(CAPABILITY_DIRECTIVES) == {"fast", "balanced", "thorough"}


def test_verbosity_does_not_change_reasoning_and_balanced_restores_budget():
    from codepulse.capability import apply_output_budget
    provider = SimpleNamespace(_max_output_tokens=4096, _thinking=True,
                               _gen_options={'reasoning': {'effort': 'high'}})
    for mode, budget in [('fast', 1024), ('thorough', 8192), ('balanced', 4096)]:
        apply_output_budget(provider, mode)
        assert provider._max_output_tokens == budget
        assert provider._thinking is True and provider._gen_options == {'reasoning': {'effort': 'high'}}


def test_artifact_floor_only_raises_the_cap_and_never_lowers_it():
    from codepulse.capability import (ARTIFACT_OUTPUT_FLOOR, OUTPUT_BUDGET_CEILING,
                                      grow_output_budget, raise_output_budget)
    # 快速档 1024 装不下一个交付物；普通任务（floor=0）保持原值。
    assert raise_output_budget(1024, ARTIFACT_OUTPUT_FLOOR) == ARTIFACT_OUTPUT_FLOOR
    assert raise_output_budget(1024, 0) == 1024
    # 思考模型的基预算本来就高于交付物下限，不能被"优化"回去。
    assert raise_output_budget(65536, ARTIFACT_OUTPUT_FLOOR) == 65536
    # 贴着窗口上限时保持原值：让上游既有的"超过上下文安全预算"分支照常报错。
    assert raise_output_budget(1024, ARTIFACT_OUTPUT_FLOOR, available=3000) == 3000
    assert raise_output_budget(4096, ARTIFACT_OUTPUT_FLOOR, available=1000) == 4096
    # 截断恢复：翻倍、封顶、抬不动时返回 0（由调用方决定措辞）。
    assert grow_output_budget(4096) == ARTIFACT_OUTPUT_FLOOR
    assert grow_output_budget(20480) == OUTPUT_BUDGET_CEILING
    assert grow_output_budget(OUTPUT_BUDGET_CEILING) == 0
    assert grow_output_budget(4096, available=6000) == 6000


class _Host(TurnRunner):
    def __init__(self, capability_mode):
        from pathlib import Path

        self.project = Path(".")
        self.instruction_text = "项目指令"
        self.memory_manager = None
        self.skills_catalog = None
        self.capability_mode = capability_mode


def test_agent_system_prompt_injects_capability_directive():
    for mode, directive in CAPABILITY_DIRECTIVES.items():
        prompt = _Host(mode)._agent_system_prompt(None)
        assert directive in prompt, f"档位 {mode} 的指令未注入系统提示词"


def test_agent_system_prompt_without_capability_mode_is_silent():
    prompt = _Host(None)._agent_system_prompt(None)
    assert not any(d in prompt for d in CAPABILITY_DIRECTIVES.values())


def test_capability_mode_preference_round_trip(tmp_path):
    path = tmp_path / "settings.yaml"
    save_preferences(path, Preferences(capability_mode="thorough"))
    assert load_preferences(path, provider_count=1).capability_mode == "thorough"


def test_capability_mode_invalid_falls_back(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("capability_mode: turbo\n", encoding="utf-8")
    assert load_preferences(path, provider_count=1).capability_mode == "balanced"
