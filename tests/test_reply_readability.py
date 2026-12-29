import asyncio

import pytest

from codepulse.agent.reply_calibration import audit_reply_ux, calibrate_reply
from codepulse.llm import Message
from codepulse.prompt import build_system_prompt
from codepulse.prompt.reminder import reply_strategy_reminder


QUESTION = "给我评价一下这个项目，说实话不要敷衍我"


@pytest.mark.parametrize("profile", ["legacy", "slim", "baseline"])
def test_long_analysis_guidance_is_available_across_profiles(monkeypatch, profile):
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", profile)
    prompt = build_system_prompt()
    for rule in ("用户格式优先", "列表每项一个要点", "比较表每格只放短语或代表值"):
        assert prompt.count(rule) == 1
    for request in (QUESTION, "解释一下为什么网页会突然滚到底", "比较三种备份方案", "安排周六的搬家流程"):
        messages = [Message("user", request)]
        assert "【项目评价】" not in reply_strategy_reminder(messages)
        assert "【项目评价】" not in reply_strategy_reminder(messages, has_json_contract=True)


def test_format_constraints_still_take_precedence_over_reading_guidance():
    messages = [Message("user", "用一句话说明为什么复制文字会多出空行")]
    assert "【严格一句】" in reply_strategy_reminder(messages)
    assert "【严格一句】" not in reply_strategy_reminder(messages, has_json_contract=True)
    for subject in ("评价这个项目", "家庭照片备份", "周末搬家"):
        messages = [Message("user", subject + "，只给三条建议")]
        assert "恰好 3 条" in reply_strategy_reminder(messages)


def test_readability_is_advisory_and_never_triggers_a_rewrite():
    messages = [Message("user", QUESTION)]
    intro = "项目的可靠性仍取决于事务回滚后的补偿是否生效。"
    item = "- **一致性**：" + "检查 `store`、`event`、`key`、`log`。" + "重试可能重复计数。" * 14
    paragraph = "如果计数已经写入，重试时可能触发错误的判断。" * 11
    draft = "\n\n".join([intro, item, item, item, paragraph, paragraph, "总结：" + intro])
    hints = audit_reply_ux(messages, draft)
    assert {h.code for h in hints} == {
        "dense_list", "dense_prose", "dense_inline_code", "repeated_summary",
    }
    assert all(h.advisory and not h.target_chars for h in hints)
    result = asyncio.run(calibrate_reply(object(), messages, draft))
    assert result.status == "not_needed" and result.text == draft


def test_readability_ignores_verbatim_examples_tables_and_short_points():
    messages = [Message("user", "详细分析这个项目")]
    line = "- " + "`a`、`b`、`c`、`d` 是四个不同的字段。" * 10
    source = "\n".join(["```md", line, line, line, "```", "| 字段 | 说明 |", "|---|---|",
                        *[f"| test | {line} |"] * 4, *["- 保留失败原因。"] * 30])
    assert audit_reply_ux(messages, source) == []
