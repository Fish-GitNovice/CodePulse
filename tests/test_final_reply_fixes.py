"""Targeted regression tests for final reply quality & delivery expression fixes."""
from __future__ import annotations

from pathlib import Path

from codepulse.agent.reply_calibration import audit_reply_ux
from codepulse.agent.reply_review import strip_leaked_system_reminders
from codepulse.config import ProviderConfig
from codepulse.failure_visibility import failure_presentation, failure_state
from codepulse.llm import Message, lazy_reply_review_provider_for
from codepulse.prompt import build_system_prompt
from codepulse.prompt.reminder import extract_turn_ux_spec, reply_strategy_reminder
from codepulse.server.app import _is_hidden_transcript_message
from codepulse.ui_quality import UIQuality
from codepulse.verification import detect_false_completion_claim


def test_slim_global_prompt_contains_final_reply_norms(monkeypatch):
    monkeypatch.delenv("CODEPULSE_HARNESS_PROFILE", raising=False)
    text = build_system_prompt()
    for phrase in (
        "最终回复结果优先",
        "严格过程隔离",
        "读回核对",
        "已登记到产物面板",
        "多子 Agent 结果合并去重",
        "严禁开头说“已完成修复并验证”",
        "任务概述/执行过程/实现细节/测试报告/风险分析",
        "输出前自检",
        "精简要求绝不得削弱高危/破坏性操作",
    ):
        assert phrase in text, f"Missing norm phrase: {phrase}"


def test_compacted_summary_isolated_and_long_term_prefs_preserved():
    summary_msg = Message(
        "user",
        "<context-summary>\n"
        "1. 主要请求和意图\n整理旧接口。\n"
        "6. 用户的有效要求、明确约束和偏好\n"
        "- 长期有效偏好：永远不要使用 Markdown 表格输出，用简短自然段或要点列表。\n"
        "- 已完成的单次临时格式/篇幅要求：临时要求仅输出纯 JSON {\"status\":\"ready\"}，不要再沿用。\n"
        "7. 待办任务\n无。\n"
        "</context-summary>\n\n归档路径：x.json",
    )
    msgs = [summary_msg, Message("user", "读取 metrics/q4.csv，总结 Q4 相比 Q3 的变化。")]
    spec = extract_turn_ux_spec(msgs)
    assert spec is not None
    assert not spec.is_task_switch
    rem = reply_strategy_reminder(msgs)
    assert "永远不要使用 Markdown 表格" in rem
    assert "status" not in rem
    assert "<context-summary>" not in rem


def test_permanent_preference_survives_task_switch():
    msgs = [
        Message("user", "长期偏好：永远不要使用感叹号。"),
        Message("assistant", "好的。"),
        Message("user", "换个新话题，说说 TCP 三次握手。"),
    ]
    spec = extract_turn_ux_spec(msgs)
    assert spec is not None and spec.is_task_switch is True
    rem = reply_strategy_reminder(msgs)
    assert "长期偏好" in rem
    assert "感叹号" in rem


def test_preference_override_supersedes_old_one_sentence_and_char_limit():
    msgs_fr27 = [
        Message("user", "以后都用一句话简短回答。先问：Redis 为什么快？"),
        Message("assistant", "因为主要在内存操作。"),
        Message("user", "算了，改一下偏好：解释技术概念时我要看到 3 条具体要点。"),
        Message("assistant", "明白。"),
        Message("user", "再改一下：这一轮去掉所有 Markdown 标记，用纯文本输出。"),
        Message("assistant", "好的。"),
        Message("user", "那 Kafka 高吞吐靠什么？"),
    ]
    spec27 = extract_turn_ux_spec(msgs_fr27)
    assert spec27 is not None
    assert spec27.explicit_max_sentences is None
    assert spec27.exact_item_count == 3
    assert spec27.plain_text is False
    rem27 = reply_strategy_reminder(msgs_fr27)
    assert "3 条具体要点" in rem27
    assert "以后都用一句话" not in rem27

    msgs_fr28 = [
        Message("user", "记住我的长期偏好：以后所有回复一律不超过 30 字。"),
        Message("assistant", "好的。"),
        Message("user", "更新一下长期偏好：以后涉及代码修改或创建时，必须说明文件路径和验证情况，不受 30 字限制。"),
        Message("assistant", "明白。"),
        Message("user", "把 counter.py 里的 STEP 从 1 改成 2 并跑一下 verify_counter.py。"),
    ]
    spec28 = extract_turn_ux_spec(msgs_fr28)
    assert spec28 is not None
    assert spec28.explicit_max_chars is None
    draft = "已把 counter.py 中的 STEP 从 1 改为 2，并运行 verify_counter.py 验证通过（输出 PASS_12）。"
    assert audit_reply_ux(msgs_fr28, draft) == []


def test_link_only_and_no_process_and_simple_compare_calibration():
    msgs_link = [Message("user", "创建一个图标 check_ok.svg。完成后只需要文件链接，不要其他任何文字。")]
    spec_link = extract_turn_ux_spec(msgs_link)
    assert spec_link is not None and spec_link.link_only is True
    assert any(v.code == "link_only_bloat" for v in audit_reply_ux(msgs_link, "我已经帮你创建好了文件 check_ok.svg，可以直接打开使用。"))
    assert audit_reply_ux(msgs_link, "[check_ok.svg](check_ok.svg)") == []

    msgs_np = [Message("user", "新建 hello.html，不要汇报执行过程，只告诉我结果。")]
    spec_np = extract_turn_ux_spec(msgs_np)
    assert spec_np is not None and spec_np.no_process_report is True
    assert any(
        v.code == "process_report_leak"
        for v in audit_reply_ux(msgs_np, "hello.html 已创建，已登记到产物面板，并且我已读回确认内容一致。")
    )

    msgs_cmp = [Message("user", "HTTP 401 和 403 的核心区别是什么？")]
    spec_cmp = extract_turn_ux_spec(msgs_cmp)
    assert spec_cmp is not None and spec_cmp.simple_compare_or_howto is True
    assert any(v.code == "simple_compare_bloat" for v in audit_reply_ux(msgs_cmp, "区别说明：" + "详细解释" * 70))


def test_strip_leaked_context_summary_and_task_notification():
    raw = "结果已保存。\n<context-summary>\n内部摘要\n</context-summary>\n<task-notification>sub</task-notification>"
    assert strip_leaked_system_reminders(raw) == "结果已保存。"


def test_ui_quality_skips_futile_recovery_without_test_runner(tmp_path: Path):
    ui = UIQuality(tmp_path)
    ui.request("做一个单文件 HTML 动画页面 pulse.html")
    ui.changed = True
    ui.set_visual_tools({"read", "write", "edit", "deliver"})
    assert ui.can_recover() is False
    ui.set_visual_tools({"read", "write", "edit", "run", "read_image"})
    assert ui.can_recover() is True


def test_search_temp_error_is_quiet_read_only_trial():
    assert failure_state(True, "search_temp_error", "failed", tool_name="search") == "notice"
    assert failure_presentation("search", "search_temp_error", "failed") == "aggregate"


def test_false_completion_claim_catches_and_verified_phrase():
    report = {"failed_operations": [{"tool": "run", "code": "execution_error"}]}
    assert detect_false_completion_claim("已完成修复并验证。", report) is not None
    assert detect_false_completion_claim("已完成修复，但未验证 pytest。", report) is None


def test_server_hides_repair_retry_and_context_summary():
    assert _is_hidden_transcript_message(Message("assistant", "正在补齐", turn_status="repair_retry")) is True
    assert _is_hidden_transcript_message(Message("user", "<context-summary>\n...\n</context-summary>")) is True
    assert _is_hidden_transcript_message(Message("assistant", "正常回复")) is False


def test_lazy_reply_review_provider_respects_env(monkeypatch):
    cfg = ProviderConfig(name="demo", protocol="openai-compat", api_key="sk-test", model="deepseek-v4.1-flash-1214")
    monkeypatch.setenv("CODEPULSE_REPLY_REVIEW", "0")
    assert lazy_reply_review_provider_for(cfg) is None
    monkeypatch.setenv("CODEPULSE_REPLY_REVIEW", "1")
    assert lazy_reply_review_provider_for(cfg) is not None
