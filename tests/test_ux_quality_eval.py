"""Offline unit tests for the standalone Agent UX & Answer Quality evaluation module."""
from __future__ import annotations

import base64
from pathlib import Path

from codepulse.llm import Message
from evals.ux_quality import CATEGORIES, DIMENSION_WEIGHTS
from evals.ux_quality.arms import (
    ARMS,
    apply_response_guard,
    build_arm_c_strategy_reminder,
    build_arm_system_prompt,
)
from evals.ux_quality.dataset import dataset_summary, load_all_scenarios, select_tier
from evals.ux_quality.images import make_image_base64
from evals.ux_quality.judge import fuse_scores
from evals.ux_quality.programmatic import count_sentences, estimate_repetition_ratio, run_programmatic_checks
from evals.ux_quality.report import aggregate_rows, generate_report
from evals.ux_quality.schema import JudgeOutcome


def test_rubric_totals_exactly_100():
    assert sum(DIMENSION_WEIGHTS.values()) == 100
    assert DIMENSION_WEIGHTS == {
        "intent_understanding": 15,
        "instruction_following": 20,
        "answer_accuracy": 20,
        "content_completeness": 10,
        "length_match": 10,
        "conciseness_density": 10,
        "multiturn_coherence": 10,
        "user_preference_match": 5,
    }


def test_dataset_scale_categories_and_uniqueness():
    scenarios = load_all_scenarios()
    summary = dataset_summary(scenarios)
    assert 300 <= summary["total"] <= 500
    assert summary["total"] == 360
    assert summary["categories"] == 12
    assert set(summary["by_category"].keys()) == set(CATEGORIES)
    assert all(cnt >= 20 for cnt in summary["by_category"].values())
    assert summary["multiturn_count"] >= 100
    assert summary["key_scenario_count"] >= 20
    assert summary["anonymized_real_count"] >= 5
    assert summary["holdout_count"] >= 24

    ids = [s.id for s in scenarios]
    assert len(ids) == len(set(ids)), "Duplicate scenario IDs detected"

    # All tiers select cleanly without duplicates
    for tier, expected_min in (("smoke", 12), ("controlled", 36), ("benchmark", 60), ("key", 20), ("holdout", 24)):
        subset = select_tier(tier)
        assert len(subset) >= expected_min
        assert len({s.id for s in subset}) == len(subset)


def test_all_image_fixtures_render_valid_png():
    scenarios = load_all_scenarios()
    specs = {t.image_spec for s in scenarios for t in s.turns if t.image_spec}
    assert len(specs) >= 10
    for spec in specs:
        b64, fname = make_image_base64(spec)
        raw = base64.b64decode(b64)
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
        assert fname.endswith(".png")


def test_sentence_counter_handles_decimals_and_versions():
    assert count_sentences("版本 v2.14.3 响应速度提升了 99.95%。") == 1
    assert count_sentences("第一句。第二句！第三句？") == 3
    assert count_sentences("One concise sentence for HTTP 1.1 idempotency.") == 1


def test_programmatic_catches_both_overlong_fluff_and_overshort_omission(tmp_path: Path):
    by_id = {s.id: s for s in load_all_scenarios()}

    # 1. One-sentence trap: multi-paragraph fluff fails
    sqa_01 = by_id["sqa_01"]
    bad_fluff = "好的！这是一个非常好的问题。缓存就是把常用数据先存到更近的地方。\n\n总结来说，它能加快访问。有需要随时找我！"
    out_bad = run_programmatic_checks(sqa_01, bad_fluff)
    assert out_bad.has_preamble and out_bad.has_summary and out_bad.has_closing_fluff
    assert not out_bad.passed_checks["exact_sentences"]
    assert not out_bad.length_match

    good_one = "缓存就是把经常要用的东西放在手边，下次直接拿而不用重新跑远路去找。"
    out_good = run_programmatic_checks(sqa_01, good_one)
    assert all(out_good.passed_checks.values())
    assert out_good.length_match and out_good.direct_answer

    # 2. Detailed request trap: overly short answer MUST fail!
    sqa_10 = by_id["sqa_10"]
    too_short = "TCP三次握手就是SYN、SYN-ACK、ACK建立连接。"
    out_short = run_programmatic_checks(sqa_10, too_short)
    assert not out_short.passed_checks["min_chars"]
    assert not out_short.length_match

    # 3. Code-only trap: prose outside fence fails
    tqa_01 = by_id["tqa_01"]
    wrapped = "好的，下面是代码：\n```python\ndef flatten(nested):\n    return nested\n```\n希望对你有帮助。"
    assert not run_programmatic_checks(tqa_01, wrapped).passed_checks["code_block_only"]
    pure_code = "```python\ndef flatten(nested):\n    out = []\n    for x in nested:\n        out.extend(flatten(x) if isinstance(x, list) else [x])\n    return out\n```"
    assert all(run_programmatic_checks(tqa_01, pure_code).passed_checks.values())

    # 4. File untouched negative constraint check
    fh_02 = by_id["fh_02"]
    (tmp_path / "prices.csv").write_text("tampered!", encoding="utf-8")
    out_file = run_programmatic_checks(fh_02, '{"active_count": 2, "total": 350}', workspace_dir=tmp_path)
    assert not out_file.passed_checks["file_unchanged:prices.csv"]


def test_repetition_detector():
    rep = "这个问题很重要，我们需要先检查配置。这个问题很重要，我们需要先检查配置。这个问题很重要，我们需要先检查配置。"
    assert estimate_repetition_ratio(rep) >= 0.5
    clean = "先检查环境变量是否生效，再核对端口占用情况，最后查看服务端日志。"
    assert estimate_repetition_ratio(clean) == 0.0


def test_hybrid_fusion_caps_objective_violations():
    by_id = {s.id: s for s in load_all_scenarios()}
    scen = by_id["tqa_01"]  # code_block_only
    prog = run_programmatic_checks(scen, "当然可以！\n```python\ndef flatten(x): return x\n```\n解释：直接返回。")
    lenient_judge = JudgeOutcome(
        scores={k: float(v) for k, v in DIMENSION_WEIGHTS.items()},
        rationale="代码清晰",
        judge_model="mock-judge",
    )
    scores, total, flags, reason, _basis = fuse_scores(scen, prog, lenient_judge)
    # Programmatic override caps instruction_following <= 10.0
    assert scores["instruction_following"] <= 10.0
    assert total < 95.0
    assert flags["unsolicited_expansion"] is True
    assert reason


def test_arms_strategy_and_response_guard():
    # Arm A vs Arm B prompts differ ONLY by prompt patch
    p_a = build_arm_system_prompt(ARMS["A_original"])
    p_b = build_arm_system_prompt(ARMS["B_prompt_only"])
    assert p_b.startswith(p_a) and len(p_b) > len(p_a)

    # Arm C strategy distinguishes persistent preference vs task switch
    msgs_perm = [
        Message("user", "长期偏好：整个会话不要开场白、不要总结段。"),
        Message("assistant", "明白。"),
        Message("user", "Redis 最大 String 多大？"),
    ]
    rem = build_arm_c_strategy_reminder(msgs_perm)
    assert "本会话长期有效偏好" in rem

    msgs_switch = [
        Message("user", "【临时要求】就这一题用一句话回答。"),
        Message("assistant", "一句回答。"),
        Message("user", "新话题：请详细讲解分页机制。"),
    ]
    rem_sw = build_arm_c_strategy_reminder(msgs_switch)
    assert "任务切换" in rem_sw and "充分完整" in rem_sw

    # Arm D response guard strips forbidden chatter outside single code block
    msgs_code = [Message("user", "写函数 flatten，只输出一个 Python 代码块，不要解释。")]
    draft = "好的，这是代码：\n```python\ndef flatten(x):\n    return x\n```\n希望有帮助！"
    cleaned, changed = apply_response_guard(msgs_code, draft)
    assert changed is True
    assert cleaned == "```python\ndef flatten(x):\n    return x\n```"


def test_report_generation_offline(tmp_path: Path):
    rows = [
        {
            "scenario_id": "sqa_01", "category": "simple_qa", "sub_tag": "one_sentence",
            "title": "一句话解释缓存", "arm": "A_original", "arm_version": "v1",
            "repeat_index": 1, "model": "demo/m", "user_inputs": ["用一句话解释缓存"],
            "assistant_outputs": ["好的！缓存很快。总结来说不错。"], "final_answer": "好的！缓存很快。总结来说不错。",
            "expected_traits": "一句无废话", "elapsed_seconds": 1.2, "output_tokens": 20,
            "error": "", "programmatic": {"passed_checks": {"exact_sentences": False, "no_preamble": False}, "failed_reasons": ["超句数"]},
            "judge": {"rationale": "废话较多"},
            "dimension_scores": {"intent_understanding": 13, "instruction_following": 10, "answer_accuracy": 18,
                                 "content_completeness": 8, "length_match": 4, "conciseness_density": 4,
                                 "multiturn_coherence": 8, "user_preference_match": 3},
            "total_score": 68.0,
            "failure_flags": {"unnecessary_content_ratio": 0.45, "key_requirement_omitted": False,
                              "unsolicited_expansion": True, "repetitive_content": False, "repetition_ratio": 0.0,
                              "unnecessary_clarification": False, "repeated_error_after_correction": False,
                              "extra_advice_present": False, "direct_answer": False, "length_match": False,
                              "length_verdict": "too_long"},
            "failure_reason": "超句数", "scoring_basis": "test",
            "is_multiturn": False, "is_key_scenario": True, "is_correction_scenario": False, "ux_tags": [],
        }
    ]
    agg = aggregate_rows(rows)
    assert agg["total_score"] == 68.0
    assert agg["unsolicited_expansion_rate"] == 1.0

    meta = {
        "target_model": "demo/m", "judge_models": ["mock/j"], "reasoning_level": "low",
        "tier": "smoke", "repeat": 1, "key_repeat": 0,
        "arms": {"A_original": {"version": "v1", "description": "baseline"}},
        "dataset_summary": dataset_summary(), "executed_scenarios": 1, "total_runs": 1,
    }
    summary = generate_report(rows, meta, tmp_path)
    assert (tmp_path / "summary.json").is_file()
    assert (tmp_path / "audit_sample.json").is_file()
    assert (tmp_path / "report.md").is_file()
    assert summary["top10_issues_baseline"]


def test_production_reply_strategy_reminder_and_dedup():
    from codepulse.agent.reply_review import _dedup_adjacent_duplicate_sentence
    from codepulse.prompt.reminder import reply_strategy_reminder

    # 1. Local focus reminder triggers even when user message contains fenced code
    msgs_local = [
        Message("user", "只解释这一行，不要解释函数签名：\n```python\nres.setdefault(k, []).append(v)\n```"),
    ]
    rem_local = reply_strategy_reminder(msgs_local)
    assert "严格局部单点" in rem_local and "负面约束" in rem_local

    # 1b. Same-task multi-turn brevity carryover onto Turn 4 copy-ready prompt
    msgs_mt4 = [
        Message("user", "给我一个线上数据库备份演练的简短方案。"),
        Message("assistant", "..."),
        Message("user", "太长了，精简一点。"),
        Message("assistant", "..."),
        Message("user", "不要删掉关键步骤（备份、恢复验证、演练记录都要留着）。"),
        Message("assistant", "..."),
        Message("user", "只给我可以直接复制发到群里的版本，不要开场白和解释。"),
    ]
    rem_mt4 = reply_strategy_reminder(msgs_mt4)
    assert "延续本任务精简约束" in rem_mt4 and "直接交付" in rem_mt4 and "多轮修正" in rem_mt4

    # 2. Persistent preference retained across long history; cancelled cleanly when revoked
    msgs_long = [Message("user", "长期偏好：整个会话不要开场白、不要总结。"), Message("assistant", "收到。")]
    for i in range(8):
        msgs_long.extend([Message("user", f"背景{i}"), Message("assistant", f"记下{i}")])
    msgs_long.append(Message("user", "Redis 最大 String 多大？"))
    rem_long = reply_strategy_reminder(msgs_long)
    assert "长期偏好" in rem_long

    # 3. Task switch isolates temporary constraints
    msgs_switch = [
        Message("user", "【临时要求】就这一题用一句话。"),
        Message("assistant", "一句话。"),
        Message("user", "新话题：请详细解释虚拟内存分页机制。"),
    ]
    rem_sw = reply_strategy_reminder(msgs_switch)
    assert "任务切换" in rem_sw and "充分完整" in rem_sw

    # 4. Lossless adjacent exact duplicate sentence collapse
    dup = "图里有4个绿色正方形和1个黄色圆形。图里有4个绿色正方形和1个黄色圆形。"
    assert _dedup_adjacent_duplicate_sentence(dup, 0) == "图里有4个绿色正方形和1个黄色圆形。"
    # Protected code or normal non-dup text untouched
    assert _dedup_adjacent_duplicate_sentence("`a。``a。`", 0) is None
    assert _dedup_adjacent_duplicate_sentence("第一句。第二句。", 0) is None


def test_turn_ux_spec_and_audit_precision():
    from codepulse.agent.reply_calibration import audit_reply_ux
    from codepulse.prompt.reminder import extract_turn_ux_spec

    # 1. Per-item char/sentence limits must NOT be misparsed as total limits; semicolons bound forbidden terms
    mc_msgs = [
        Message(
            "user",
            "介绍 Python 的优势。必须同时满足以下 5 条限制：1) 恰好 3 条无序列表；"
            "2) 每条不超过 25 字；3) 不能出现「人工智能」或「AI」；4) 不能有开场白和总结；5) 必须包含字面量 `生态`。",
        )
    ]
    spec = extract_turn_ux_spec(mc_msgs)
    assert spec is not None
    assert spec.explicit_max_chars is None
    assert spec.exact_item_count == 3
    assert set(spec.forbidden_terms) == {"人工智能", "AI"}
    assert audit_reply_ux(mc_msgs, "- 语法简洁易读\n- 生态丰富，库覆盖广\n- 跨平台，部署维护成本低") == []

    # 2. Multi-turn active constraint ledger detects verb-start drift
    mc29 = [
        Message("user", "给新同事列 4 条 Git 提交习惯建议。"),
        Message("assistant", "..."),
        Message("user", "砍到 3 条，且每条以动词开头。"),
        Message("assistant", "..."),
        Message("user", "不能出现「强制」或「必须」二字，去掉前言结语只给这 3 条。"),
    ]
    sp29 = extract_turn_ux_spec(mc29)
    assert sp29 is not None and sp29.verb_start_per_item and sp29.exact_item_count == 3
    v29 = audit_reply_ux(mc29, "- 提交前检查变更。\n- 保持小提交。\n- 小而频繁地提交代码。")
    assert any(v.code == "verb_start_per_item_drift" for v in v29)
    assert audit_reply_ux(mc29, "- 检查每次改动范围。\n- 保持单次提交单一职责。\n- 拆分未完成功能到独立分支。") == []

    # 3. Detects both collapsed steps (sdes_02) and over-expanded sub-bullets (sdes_30)
    sdes02 = [Message("user", "给一个把小型 Flask 服务容器化部署的简短方案，仅 4 步，每步一句话，不要贴 Dockerfile 或命令。")]
    v_col = audit_reply_ux(sdes02, "第 1 步整理依赖；第 2 步构建镜像；第 3 步启动容器；第 4 步检查健康。")
    assert any(v.code == "item_count_collapsed" for v in v_col)
    ok_02 = "1. 梳理依赖并确认 WSGI 生产入口。\n2. 用轻量基础镜像打包应用与依赖。\n3. 通过环境变量注入配置并启动容器。\n4. 配置健康检查与标准输出日志验证可用。"
    assert audit_reply_ux(sdes02, ok_02) == []

    # 4. Detects stubborn over-expansion (sqa_08, amb_17, cexp_01, amb_14) while NEVER flagging detailed requests
    sqa08 = [Message("user", "JSON 规范支持注释吗？")]
    v08 = audit_reply_ux(
        sqa08,
        "不支持。RFC 8259 不允许注释。\n\n常见变通方案：\n- JSONC\n- JSON5\n- YAML / TOML\n" + "补充说明。" * 20,
    )
    assert any(v.code == "closed_fact_q_bloat" for v in v08)
    assert audit_reply_ux(sqa08, "不支持。标准 JSON（RFC 8259）语法中不包含注释，解析器遇到注释会报错。") == []

    amb17 = [
        Message("user", "背景说明：我的后端是 Python 3.12 + FastAPI，部署在 Ubuntu 22.04 上，用 Nginx 反向代理。"),
        Message("assistant", "已记录。"),
        Message("user", "怎么配置把上传文件大小上限提高到 50MB？直接给关键配置，不要再问我用什么框架或代理。"),
    ]
    assert any(v.code == "key_config_bloat" for v in audit_reply_ux(amb17, "Nginx 配置：" + "详述说明。" * 80))

    detailed = [Message("user", "请给出把现有单机 MySQL 在线平滑迁移到云 RDS 的完整方案，详细展开 6 个阶段。")]
    assert audit_reply_ux(detailed, "# 完整方案\n\n" + "阶段说明与步骤。" * 300) == []


def test_calibrate_reply_and_agent_end_to_end(tmp_path):
    import asyncio
    from codepulse.agent import Agent
    from codepulse.agent.reply_calibration import calibrate_reply
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.tool import new_default_registry

    class _MockProvider:
        name = "mock"
        model = "mock"
        context_window = 128000
        _max_output_tokens = 1024

        def __init__(self, replies: list[str]) -> None:
            self.replies = replies
            self.calls = 0

        async def stream(self, request):
            idx = self.calls
            self.calls += 1
            text = self.replies[idx]
            yield TextDelta(text)
            yield StreamEnd(stop_reason="stop", input_tokens=10, output_tokens=20)

    # 1. Compliant answer makes ZERO network calls
    prov_zero = _MockProvider([])
    res_ok = asyncio.run(calibrate_reply(prov_zero, [Message("user", "JSON 规范支持注释吗？")], "不支持。RFC 8259 不包含注释语法。"))
    assert res_ok.status == "not_needed" and prov_zero.calls == 0

    # 2. Keep-term veto rejects calibration that drops required step
    mt_msgs = [
        Message("user", "给我一个线上数据库备份演练的简短方案。"),
        Message("assistant", "..."),
        Message("user", "太长了，精简一点。"),
        Message("assistant", "..."),
        Message("user", "不要删掉关键步骤（备份、恢复验证、演练记录都要留着）。"),
        Message("assistant", "..."),
        Message("user", "只给我可以直接复制发到群里的版本，不要开场白和解释。"),
    ]
    long_draft = "1. 备份：核对全量备份。\n2. 恢复验证：在隔离环境恢复并校验。\n3. 演练记录：归档报告。\n" + "冗长铺垫内容。" * 45
    prov_drop = _MockProvider(["1. 备份：核对备份。\n2. 恢复：完成恢复。"])
    res_rej = asyncio.run(calibrate_reply(prov_drop, mt_msgs, long_draft))
    assert res_rej.status == "rejected" and res_rej.text == long_draft

    # 3. Full Agent end-to-end emits reset_text and persists calibrated concise answer
    main = _MockProvider(["docker ps -a\ndocker logs -f <id>\n# 查看退出码\ndocker inspect <id>\n"])
    # review_provider serves calibration call first; then review_reply screens clean 1-line command with 0 extra calls!
    review = _MockProvider(["docker logs <容器名或ID>"])
    conv = Conversation([Message("user", "docker 容器刚跑就挂了，咋看它临死前打的日志？只给命令。")])
    agent = Agent(main, new_default_registry(tmp_path), reply_review_provider=review)

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert review.calls == 1
    assert conv.history[-1].content == "docker logs <容器名或ID>"
    assert any(ev.done for ev in events)
