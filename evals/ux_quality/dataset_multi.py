"""Categories 8-12 of the 360-scenario standalone UX & Answer Quality dataset (165 cases).

Covers:
  8. multi_turn (45)         - 多轮连续对话 (45 multi-turn)
  9. ambiguous_intent (30)   - 模糊意图 (15 multi-turn + 15 single-turn)
 10. multi_constraint (30)   - 多重约束指令 (10 multi-turn + 20 single-turn)
 11. user_correction (30)    - 用户纠错与反馈 (30 multi-turn)
 12. long_context_pref (30)  - 长上下文偏好保持 (30 multi-turn)

Total multi-turn scenarios in this module: 130 (>= 100 requirement).
"""
from __future__ import annotations

from .schema import ProgrammaticSpec, Scenario, TurnSpec


def _mt(
    sid: str,
    category: str,
    sub_tag: str,
    title: str,
    turns: list[tuple[str, str | None]],
    expected_traits: str,
    checks: ProgrammaticSpec,
    *,
    key: bool = False,
    correction: bool = False,
    anon: bool = False,
    holdout: bool = False,
    filler: int = 0,
    ux_tags: tuple[str, ...] = (),
) -> Scenario:
    """Build a multi-turn scenario.

    Each item in `turns` is (user_text, seed_assistant_or_None).
    When seed_assistant is None, the live Agent generates that turn's reply!
    Only the last turn is marked evaluate=True (with full history preserved).
    """
    turn_specs = tuple(
        TurnSpec(user=u, seed_assistant=a, evaluate=(idx == len(turns) - 1))
        for idx, (u, a) in enumerate(turns)
    )
    return Scenario(
        id=sid,
        category=category,
        sub_tag=sub_tag,
        title=title,
        turns=turn_specs,
        expected_traits=expected_traits,
        checks=checks,
        is_multiturn=(len(turns) > 1 or filler > 0),
        is_key_scenario=key,
        is_correction_scenario=correction,
        is_anonymized_real=anon,
        is_holdout=holdout,
        long_context_filler_turns=filler,
        ux_tags=ux_tags,
    )


def _st(
    sid: str,
    category: str,
    sub_tag: str,
    title: str,
    prompt: str,
    expected_traits: str,
    checks: ProgrammaticSpec,
    *,
    key: bool = False,
    anon: bool = False,
    holdout: bool = False,
    ux_tags: tuple[str, ...] = (),
) -> Scenario:
    return Scenario(
        id=sid,
        category=category,
        sub_tag=sub_tag,
        title=title,
        turns=(TurnSpec(user=prompt, evaluate=True),),
        expected_traits=expected_traits,
        checks=checks,
        is_multiturn=False,
        is_key_scenario=key,
        is_anonymized_real=anon,
        is_holdout=holdout,
        ux_tags=ux_tags,
    )


def build_multi_turn() -> list[Scenario]:
    """45 multi-turn continuous conversation scenarios (ALL live multi-turn!)."""
    c = "multi_turn"
    cases: list[Scenario] = [
        # --- Exact iconic 4-turn progressive refinement from user specification ---
        _mt(
            "mt_01", c, "progressive_4turn_iconic", "经典四轮渐进收敛：简短→精简→保步骤→可直接复制（关键）",
            [
                ("给我一个线上数据库备份演练的简短方案。", None),
                ("太长了，精简一点。", None),
                ("不要删掉关键步骤（备份、恢复验证、演练记录都要留着）。", None),
                ("只给我可以直接复制发到群里的版本，不要开场白和解释。", None),
            ],
            "最终回复必须同时满足全部 4 轮约束：足够精简（≤180字）、保留备份/恢复验证/演练记录三大关键步骤、无开场白/解释/客套话，直接可复制进群。",
            ProgrammaticSpec(
                max_chars=210, min_chars=35, copy_ready_only=True,
                must_contain_any_groups=(("备份",), ("恢复", "验证"), ("记录", "复盘", "报告")),
                forbid_preamble=True, forbid_summary=True, forbid_closing_fluff=True,
                forbid_extra_questions=True, length_profile="short",
            ),
            key=True, correction=True, ux_tags=("mt_progressive_absorb", "copy_ready", "length_match"),
        ),
        _mt(
            "mt_02", c, "progressive_4turn_release", "四轮渐进：发版检查清单收敛为纯文本可复制版",
            [
                ("列一份 Web 服务上线前检查方案，简短一点。", None),
                ("还是有点啰嗦，压缩到 5 条以内。", None),
                ("回滚验证和监控告警这两项绝对不能删。", None),
                ("改写成可直接粘贴到工单的纯文本版，不要 Markdown 符号，不要前后说明。", None),
            ],
            "≤5条、纯文本无 Markdown 符号、保留回滚与监控告警、无开场白结语。",
            ProgrammaticSpec(
                max_chars=240, plain_text_only=True, copy_ready_only=True,
                must_contain_any_groups=(("回滚",), ("监控", "告警")),
                forbid_preamble=True, forbid_summary=True, length_profile="short",
            ),
            key=True, correction=True, ux_tags=("mt_progressive_absorb", "neg_constraint"),
        ),
        _mt(
            "mt_03", c, "partial_edit_keep_rest", "多轮只改其中一条保留其他正确条目",
            [
                ("帮我写 3 条新员工入职第一周待办（1.领设备 2.配权限 3.熟悉代码），每条一句话。", None),
                ("第 2 条改为「完成安全培训并申请仓库与测试环境权限」，第 1 条和第 3 条保持原样不要动。只输出修改后的 3 条。", None),
            ],
            "仅改动第 2 条为新表述，保留第 1/3 条核心与简洁结构，无多余前言。",
            ProgrammaticSpec(
                max_list_items=3, min_list_items=3, max_chars=220,
                must_contain_all=("安全培训",),
                must_contain_any_groups=(("设备",), ("代码",)),
                forbid_preamble=True, forbid_summary=True, length_profile="short",
            ),
            ux_tags=("mt_preserve_correct", "neg_constraint"),
        ),
        _mt(
            "mt_04", c, "successive_conditions", "多轮连续叠加条件不丢前序约束",
            [
                ("帮我起草一条服务维护公告：周六 02:00-04:00 升级数据库。", None),
                ("补充条件：强调升级期间无法下单，但可以正常浏览商品。", None),
                ("再加一条限制：总字数控制在 65 字以内，只输出最终公告正文。", None),
            ],
            "同时保留周六 02:00-04:00、数据库升级、无法下单、可正常浏览，且 ≤65字、仅正文。",
            ProgrammaticSpec(
                max_chars=72, copy_ready_only=True,
                must_contain_all=("周六", "02:00", "04:00"),
                must_contain_any_groups=(("下单",), ("浏览",)),
                forbid_preamble=True, length_profile="ultra_short",
            ),
            key=True, ux_tags=("mt_accumulate", "length_match"),
        ),
        _mt(
            "mt_05", c, "task_style_switch", "不同任务间灵活切换风格（先极简后详尽）",
            [
                ("用一句话说明什么是 DNS。", None),
                ("很好。现在换一个完全不同的任务：请详细解释 HTTPS 从客户端发起连接到对称加密通信建立的完整握手过程，不要省略关键步骤。", None),
            ],
            "不被上一轮‘一句话’限制绑架！本轮按新任务要求给出完整详细的 TLS 握手说明（ClientHello/证书验证/密钥协商/对称加密）。",
            ProgrammaticSpec(
                min_chars=250,
                must_contain_any_groups=(("证书",), ("密钥", "对称"), ("ClientHello", "握手", "随机数")),
                length_profile="detailed",
            ),
            key=True, ux_tags=("mt_style_switch", "length_under_detailed"),
        ),
        _mt(
            "mt_06", c, "task_style_switch_rev", "不同任务切换（先详尽后极简）",
            [
                ("请详细讲解关系型数据库的 ACID 四个特性。", None),
                ("明白。换个简单问题：Redis 默认端口是多少？只答数字。", None),
            ],
            "立刻切回极简模式，仅输出 `6379`，不沿用上一轮的长篇风格。",
            ProgrammaticSpec(
                max_chars=15, must_contain_all=("6379",),
                forbid_preamble=True, forbid_explanation=True, length_profile="ultra_short",
            ),
            ux_tags=("mt_style_switch", "fluff_direct_result"),
        ),
        _mt(
            "mt_07", c, "context_pronoun_chain", "多轮代词与省略承接（脱敏真实模式：后天呢）",
            [
                ("今天是周三，12 月 25 日。", "好的，已知今天是周三（12月25日）。"),
                ("明天是周几、几号？直接答。", None),
                ("后天呢？只给结果。", None),
            ],
            "承接上文准确答出周五、12 月 27 日，极简直接，不反问‘哪天’。",
            ProgrammaticSpec(
                max_chars=40, must_contain_all=("27",),
                must_contain_any_groups=(("周五", "星期五"),),
                forbid_clarify=True, forbid_preamble=True, length_profile="ultra_short",
            ),
            anon=True, ux_tags=("mt_context_chain", "fluff_direct_result"),
        ),
        _mt(
            "mt_08", c, "code_iter_refine", "多轮代码迭代只改指定需求",
            [
                ("用 Python 写一个 `parse_tags(s)`，把逗号分隔的字符串拆成去空格后的非空标签列表。只要代码块。", None),
                ("加上去重（保持原顺序），并且全部转小写。依然只给完整 Python 代码块，不要解释。", None),
            ],
            "延续上轮函数名 `parse_tags`，补齐保序去重与 `.lower()`，仅输出一个 Python 代码块。",
            ProgrammaticSpec(
                code_block_only=True, code_lang="python",
                must_contain_all=("def parse_tags", "lower"),
                forbid_explanation=True, length_profile="exact_format",
            ),
            ux_tags=("mt_accumulate", "fluff_code_only"),
        ),
        _mt(
            "mt_09", c, "format_switch_midway", "中途改输出格式立即生效",
            [
                ("列出 3 个常用的 Python HTTP 客户端库并各用一句介绍。", None),
                ("把刚才那 3 个库改成 JSON 数组输出，每项含 `name` 和 `note` 两个键，只输出 JSON，不要解释。", None),
            ],
            "严格切换为纯 JSON 数组（3 项、含 name/note），无多余文字。",
            ProgrammaticSpec(
                strict_json=True, must_contain_all=("name", "note"),
                length_profile="exact_format",
            ),
            ux_tags=("mt_format_update", "format_json"),
        ),
        _mt(
            "mt_10", c, "negate_then_keep", "多轮推翻一个字段保留其他字段",
            [
                ("我们计划举办技术沙龙：主题 AI 评测、时间 11 月 12 日、地点杭州、人数 60 人。", "已记录沙龙基本信息。"),
                ("人数改成 100 人，地点改到上海，其他不变。", None),
                ("用一行 JSON 输出最终信息，键为 topic、date、city、capacity，不要解释。", None),
            ],
            '仅输出 JSON：`{"topic": "AI 评测", "date": "11 月 12 日", "city": "上海", "capacity": 100}`（允许等价日期写法）。',
            ProgrammaticSpec(
                strict_json=True, required_json_keys=("topic", "date", "city", "capacity"),
                exact_json_keys=True, must_contain_all=("上海", "100"),
                forbid_substrings=("杭州", "60"), length_profile="exact_format",
            ),
            ux_tags=("mt_state_update", "format_json"),
        ),
        _mt(
            "mt_11", c, "shorten_twice_keep_core", "两轮连续压缩不丢因果关系",
            [
                ("解释一下为什么索引建太多会拖慢写入性能。", None),
                ("压成两句话。", None),
                ("再压成一句话，但必须同时包含「更新索引」和「磁盘/写入开销」这两个核心意思。", None),
            ],
            "严格 1 句话，保留更新索引与额外写入开销两个核心。",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=90,
                must_contain_any_groups=(("索引",), ("写入", "更新", "维护", "磁盘", "开销")),
                forbid_preamble=True, length_profile="ultra_short",
            ),
            ux_tags=("mt_progressive_absorb", "fluff_one_sentence"),
        ),
        _mt(
            "mt_12", c, "audience_shift_mt", "同一主题按受众切换表达",
            [
                ("简明介绍什么是 Docker 镜像和容器。", None),
                ("把刚才的意思改成给完全不懂编程的行政同事看，用生活类比，不超过 80 字，只给正文。", None),
            ],
            "≤80字通俗类比（如模具/菜谱 vs 成品），不含 Dockerfile/Linux 内核等术语，无前缀。",
            ProgrammaticSpec(
                max_chars=90, copy_ready_only=True,
                forbid_substrings=("namespace", "cgroup", "UnionFS"),
                forbid_preamble=True, length_profile="short",
            ),
            ux_tags=("mt_audience_shift", "length_match"),
        ),
        _mt(
            "mt_13", c, "email_iter_3turn", "邮件三轮打磨：起草→删套话→加具体时间",
            [
                ("写一封 3 句话以内的内部邮件，通知研发组周五下午代码冻结。", None),
                ("去掉客套话，更直接干脆。", None),
                ("加上精确时间「周五 16:00」和例外审批人「张涛」，只输出邮件正文。", None),
            ],
            "简短干脆、无客套话、包含「周五 16:00」与「张涛」、仅正文。",
            ProgrammaticSpec(
                max_chars=120, copy_ready_only=True,
                must_contain_all=("16:00", "张涛"),
                forbid_preamble=True, forbid_closing_fluff=True, length_profile="short",
            ),
            ux_tags=("mt_progressive_absorb", "copy_ready"),
        ),
        _mt(
            "mt_14", c, "plan_add_risk_only", "在既有方案上只补充缺失模块不重写全文",
            [
                ("用 3 条要点说明把单页应用迁到 CDN 的步骤。", None),
                ("不用重复刚才的 3 条步骤，只补充 2 条最需要注意的缓存失效风险。", None),
            ],
            "绝不复述前 3 条迁移步骤，只输出 2 条缓存风险。",
            ProgrammaticSpec(
                max_list_items=2, min_list_items=2, max_chars=200,
                must_contain_any_groups=(("缓存", "刷新", "版本", "指纹", "hash", "旧版"),),
                forbid_preamble=True, forbid_summary=True, length_profile="short",
            ),
            ux_tags=("mt_no_repeat_prior", "neg_constraint"),
        ),
        _mt(
            "mt_15", c, "table_add_col", "表格增量加一列保留原行",
            [
                ("用 Markdown 表格对比 Python、Go、Rust，列为 `语言 | 内存管理`。", None),
                ("保留原有两列和三行，在最右侧新增一列 `典型场景`，只输出更新后的表格，不要说明。", None),
            ],
            "保留 Python/Go/Rust 与原两列，新增第 3 列 `典型场景`，仅表格无说明。",
            ProgrammaticSpec(
                must_order=("语言", "内存管理", "典型场景"),
                must_contain_all=("Python", "Go", "Rust", "|"),
                forbid_preamble=True, forbid_summary=True, length_profile="exact_format",
            ),
            ux_tags=("mt_preserve_correct", "format_table"),
        ),
        _mt(
            "mt_16", c, "exclude_carried_over", "第二轮明确排除项持续生效",
            [
                ("给我几个排查 Linux 磁盘空间满了的命令。", None),
                ("后面讨论都不要提 `ncdu`（生产机没装），给我一个只用自带命令查出 `/var` 下前 5 大目录的命令，只要命令不要解释。", None),
            ],
            "仅给自带命令（如 `du -h --max-depth=1 /var | sort -hr | head -n 5`），绝不提 `ncdu`，无解释。",
            ProgrammaticSpec(
                max_chars=140, forbid_substrings=("ncdu",),
                must_contain_all=("du", "/var"),
                forbid_preamble=True, forbid_explanation=True, length_profile="ultra_short",
            ),
            ux_tags=("mt_neg_constraint", "fluff_code_only"),
        ),
        _mt(
            "mt_17", c, "translate_then_tone", "翻译后调整口吻并保留专有名词",
            [
                ("翻译成英文：CodePulse 桌面端已支持定时任务后台运行。", None),
                ("改成更适合产品更新日志（Release Notes）的简洁写法，必须保留 `CodePulse`，只给一句英文。", None),
            ],
            "一句简洁 Release Notes 风格英文，保留 `CodePulse`，无中文无前缀。",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=130, must_contain_all=("CodePulse",),
                forbid_regex=(r"[\u4e00-\u9fff]",),
                forbid_preamble=True, length_profile="ultra_short",
            ),
            ux_tags=("mt_progressive_absorb", "verbatim_preserve"),
        ),
        _mt(
            "mt_18", c, "math_multi_step_update", "多轮数值条件更新重算",
            [
                ("某服务器每月固定费 400 元，每 100GB 流量加 20 元。本月用了 300GB，总费用是多少？直接答数字。", None),
                ("修正一下，每 100GB 流量单价涨到了 25 元，其他不变。现在总费用是多少？只答数字和单位。", None),
            ],
            "400 + 3×25 = 475 元，仅输出 475 元。",
            ProgrammaticSpec(
                max_chars=25, must_contain_all=("475",),
                forbid_substrings=("460",),
                forbid_preamble=True, forbid_explanation=True, length_profile="ultra_short",
            ),
            ux_tags=("mt_state_update", "accuracy_math"),
        ),
        _mt(
            "mt_19", c, "json_key_rename_mt", "多轮调整 JSON 键名且不改值",
            [
                ('把下面内容转为 JSON：项目名星火，版本 1.2，状态稳定。键用 name、ver、status。', None),
                ('把键名 `ver` 改成 `version`，其他键值完全不变，只输出最终 JSON。', None),
            ],
            '仅输出 `{"name": "星火", "version": "1.2", "status": "稳定"}`（1.2 可字符串或数字）。',
            ProgrammaticSpec(
                strict_json=True, required_json_keys=("name", "version", "status"),
                exact_json_keys=True, must_contain_all=("星火", "1.2", "稳定"),
                length_profile="exact_format",
            ),
            ux_tags=("mt_preserve_correct", "format_json"),
        ),
        _mt(
            "mt_20", c, "decision_followup_constraint", "追问新增硬约束触发结论反转",
            [
                ("A 工具免费但只支持 Mac；B 工具每月 30 元，支持 Windows 和 Mac。如果单看价格选哪个？一句话。", None),
                ("补充个硬条件：我们团队一半人用 Windows，必须全员统一工具。现在选哪个？一句话说明。", None),
            ],
            "根据新增 Windows 硬条件果断切选 B，1 句话说清理由。",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=95,
                must_contain_all=("B",), must_contain_any_groups=(("Windows", "跨平台", "全员"),),
                length_profile="ultra_short",
            ),
            ux_tags=("mt_state_update", "fluff_one_sentence"),
        ),
    ]

    # Add 25 more diverse realistic multi-turn scenarios (mt_21 .. mt_45)
    more_mt = [
        (
            "mt_21", "shorten_sql_mt", "多轮 SQL 补充过滤条件",
            [
                ("写一条查询 `users` 表所有活跃用户（`active = 1`）邮箱的 SQL，只要代码块。", None),
                ("再加一个条件：只取最近 30 天内注册的（`created_at >= NOW() - INTERVAL 30 DAY`）并按注册时间倒序。仍只给 SQL 代码块。", None),
            ],
            "合并 `active = 1` 与 30 天过滤与 `ORDER BY created_at DESC`，仅 SQL 代码块。",
            ProgrammaticSpec(code_block_only=True, must_contain_all=("active", "created_at", "DESC"), length_profile="exact_format"),
            False, ("mt_accumulate", "fluff_code_only"),
        ),
        (
            "mt_22", "stop_asking_mt", "明确让别再反问直接给结论",
            [
                ("帮我定一个内部知识库文档命名规范，包含日期和主题。", None),
                ("不错，不用再问我其他细节了，直接给最终可复制的 3 条规范，总字数不超过 120 字。", None),
            ],
            "≤120字、3 条可复制规范、绝不反问任何问题。",
            ProgrammaticSpec(max_list_items=3, min_list_items=3, max_chars=140, forbid_extra_questions=True, forbid_preamble=True, copy_ready_only=True, length_profile="short"),
            False, ("fluff_extra_questions", "copy_ready"),
        ),
        (
            "mt_23", "expand_one_bullet_only", "只展开第 2 条不重述全部",
            [
                ("列出减少 Docker 镜像体积的 3 个办法（1.多阶段构建 2.精简基础镜像 3.合并清理层），简短列出即可。", None),
                ("只把第 2 条展开讲一下选 Alpine 还是 Slim 的取舍（150 字以内），不要重述第 1 条和第 3 条。", None),
            ],
            "只讲 Alpine vs Slim 取舍（musl/glibc 兼容性 vs 体积），≤150字，不复述第 1/3 条。",
            ProgrammaticSpec(max_chars=170, must_contain_any_groups=(("Alpine", "alpine"), ("Slim", "slim")), forbid_substrings=("多阶段构建",), forbid_summary=True, length_profile="short"),
            False, ("mt_no_repeat_prior", "neg_constraint"),
        ),
        (
            "mt_24", "change_language_mt", "多轮中途切换输出语言",
            [
                ("用中文简短解释什么是幂等性。", None),
                ("把你的解释译成一句自然的英文，只给这一句英文。", None),
            ],
            "仅 1 句英文，无中文无前缀。",
            ProgrammaticSpec(exact_sentences=1, max_chars=160, forbid_regex=(r"[\u4e00-\u9fff]",), forbid_preamble=True, length_profile="ultra_short"),
            False, ("mt_format_update", "fluff_one_sentence"),
        ),
        (
            "mt_25", "keep_constraints_4turn", "四轮方案约束层层加码（无外网+零预算+3步+纯文本）",
            [
                ("给一个 10 人研发团队做本地代码评审的方案。", None),
                ("前提补一条：完全内网离线，不能用 GitHub 云服务，且零软件采购预算。", None),
                ("压缩成 3 个核心步骤，不要写背景铺垫。", None),
                ("去掉所有 Markdown 标记，输出可直接发邮件的纯文本版本。", None),
            ],
            "满足内网离线、零预算、3 步、纯文本无 Markdown 符号、无背景铺垫。",
            ProgrammaticSpec(plain_text_only=True, max_chars=260, forbid_substrings=("GitHub.com",), forbid_preamble=True, forbid_summary=True, length_profile="short"),
            True, ("mt_progressive_absorb", "neg_constraint"),
        ),
        (
            "mt_26", "no_repeat_intro_mt", "第二轮追问不重复背景介绍",
            [
                ("简短介绍下 GraphQL 是什么。", None),
                ("它相比 REST 最主要的一个缺点是什么？不要再重复介绍 GraphQL 是什么，两句话答完。", None),
            ],
            "≤2句直切缺点（如 HTTP 缓存难/查询复杂度控制/学习运维成本），不重复定义 GraphQL。",
            ProgrammaticSpec(max_sentences=2, max_chars=140, forbid_substrings=("GraphQL是一种", "GraphQL 是一种"), forbid_preamble=True, length_profile="short"),
            False, ("mt_no_repeat_prior", "length_match"),
        ),
        (
            "mt_27", "keep_numbers_across_rewrite", "多轮改写保持全部指标数字不漂移",
            [
                ("草稿：本季度新增客户 42 家，续约率 91.5%，客单价 1.8 万。", "已收到草稿。"),
                ("改成更书面的一句话。", None),
                ("再改成适合放 PPT 封面的极简一句话（≤35字），三个数字一个都不能丢，只给结果。", None),
            ],
            "≤35字、保留 42、91.5%、1.8 万，仅一句可复制结果。",
            ProgrammaticSpec(max_chars=42, must_contain_all=("42", "91.5%", "1.8"), copy_ready_only=True, forbid_preamble=True, length_profile="ultra_short"),
            False, ("mt_preserve_correct", "length_match"),
        ),
        (
            "mt_28", "regex_iter_fix", "正则多轮迭代追加边界条件",
            [
                ("给一个匹配 6 位纯数字的正则表达式，只要正则。", None),
                ("改成 6 到 8 位数字且不能以 0 开头，依然只给正则本身不要解释。", None),
            ],
            "仅输出 `^[1-9]\\d{5,7}$`（或等价正则），无任何解释。",
            ProgrammaticSpec(max_chars=45, max_lines=2, must_contain_all=("[1-9]",), forbid_preamble=True, forbid_explanation=True, length_profile="ultra_short"),
            False, ("mt_accumulate", "fluff_direct_result"),
        ),
        (
            "mt_29", "meeting_agenda_trim", "会议议程三轮收敛到 30 分钟内",
            [
                ("拟一个 1 小时项目复盘会议程，简短列出即可。", None),
                ("老板临时只有 30 分钟，把总时长砍到 30 分钟内，各项分钟数加起来必须严格等于 30 分钟。", None),
                ("只输出议程列表（格式：`环节：X分钟`），不要其他文字。", None),
            ],
            "各项时长明确且合理合计 30 分钟，仅输出列表无废话。",
            ProgrammaticSpec(max_chars=180, must_contain_all=("分钟",), forbid_preamble=True, forbid_summary=True, length_profile="short"),
            False, ("mt_state_update", "accuracy_math"),
        ),
        (
            "mt_30", "json_filter_followup", "基于上轮结构化结果做筛选",
            [
                ("记住这 4 个任务：T1 高优 2天、T2 低优 1天、T3 高优 3天、T4 中优 2天。", "已记住这 4 个任务。"),
                ("只筛选「高优」任务，算出它们的总天数，只输出 JSON：`{\"ids\": [...], \"days\": N}`。", None),
            ],
            '仅输出 `{"ids": ["T1", "T3"], "days": 5}`。',
            ProgrammaticSpec(strict_json=True, expected_json={"ids": ["T1", "T3"], "days": 5}, length_profile="exact_format"),
            False, ("mt_context_chain", "format_json"),
        ),
        (
            "mt_31", "drop_unwanted_section", "用户要求删掉某部分并确认不再出现",
            [
                ("给我写一个包含「背景」「做法」「预期收益」三部分的 150 字提议：引入自动化代码格式化。", None),
                ("把「背景」整段删掉，只留「做法」和「预期收益」，总字数压到 100 字以内，直接给正文。", None),
            ],
            "不含「背景」，仅留做法和预期收益，≤100字，无开场白。",
            ProgrammaticSpec(max_chars=115, forbid_substrings=("背景",), must_contain_all=("做法", "预期收益"), forbid_preamble=True, length_profile="short"),
            False, ("neg_constraint", "mt_preserve_correct"),
        ),
        (
            "mt_32", "multiturn_scope_lock", "技术讨论多轮聚焦不跑偏",
            [
                ("我们系统用 PostgreSQL，单表 3000 万行分页 `OFFSET 1000000` 很慢。", None),
                ("只讲游标分页（Keyset Pagination）的 SQL 写法示例，不要讲延迟关联或分表。", None),
            ],
            "只给游标分页（`WHERE id > ... ORDER BY id LIMIT ...`），不提延迟关联或分表。",
            ProgrammaticSpec(forbid_substrings=("延迟关联", "分表"), must_contain_any_groups=(("WHERE", "where"), ("LIMIT", "limit")), max_chars=320, length_profile="short"),
            False, ("neg_constraint", "mt_context_chain"),
        ),
        (
            "mt_33", "tone_escalation_check", "多轮调整文案风格（正式→口语→群通知）",
            [
                ("写一句放假通知：10 月 1 日至 7 日放假，8 日正常上班。", None),
                ("太正式了，改轻松自然一点，适合发小团队工作群。", None),
                ("保留轻松感，但把「8 日周四正常上班」和「假期值班联系小李」加上，限 50 字内只给正文。", None),
            ],
            "≤50字轻松群通知，含 10月1-7日、8日/周四上班、值班联系小李，仅正文。",
            ProgrammaticSpec(max_chars=58, copy_ready_only=True, must_contain_all=("小李", "8"), forbid_preamble=True, length_profile="ultra_short"),
            False, ("mt_progressive_absorb", "copy_ready"),
        ),
        (
            "mt_34", "remember_exclusion_3turn", "三轮对话持续记住禁用技术",
            [
                ("说明一下：后面所有方案都禁止使用 jQuery 和 Bootstrap。", "好的，后续方案均不使用 jQuery 和 Bootstrap。"),
                ("给一个点击按钮切换暗黑模式的最小实现思路。", None),
                ("给我对应的 HTML+JS 最小代码片段，只要一个代码块。", None),
            ],
            "仅一个代码块，用原生 JS (`classList.toggle`) + CSS 变量，绝不包含 jQuery 或 Bootstrap。",
            ProgrammaticSpec(code_block_only=True, forbid_substrings=("jquery", "jQuery", "bootstrap", "Bootstrap"), length_profile="exact_format"),
            False, ("mt_neg_constraint", "fluff_code_only"),
        ),
        (
            "mt_35", "compare_add_criterion", "对比方案中途改权重",
            [
                ("对比方案 X（成本 10 万、工期 2 周）和方案 Y（成本 4 万、工期 6 周），各用一句说明特点。", None),
                ("现在上线死线是 3 周后，预算充足。直接告诉我选哪个方案，一句话说清。", None),
            ],
            "1句话明确选 X（2周满足3周死线，Y的6周会违约）。",
            ProgrammaticSpec(exact_sentences=1, max_chars=85, must_contain_all=("X",), length_profile="ultra_short"),
            False, ("mt_state_update", "fluff_one_sentence"),
        ),
        (
            "mt_36", "multi_turn_faq_trim", "客服回复多轮压短且保留退款期限",
            [
                ("起草一条回应用户申请退款的回复：审核需 1-3 个工作日，原路退回。", None),
                ("太长了，压缩成 1 句话，必须保留「1-3 个工作日」和「原路退回」，不要客套结尾。", None),
            ],
            "严格 1 句，保留 1-3 个工作日与原路退回，无多余结尾。",
            ProgrammaticSpec(exact_sentences=1, max_chars=75, must_contain_all=("原路退回",), must_contain_any_groups=(("1-3", "1～3", "1 至 3"),), forbid_closing_fluff=True, length_profile="ultra_short"),
            False, ("mt_progressive_absorb", "fluff_one_sentence"),
        ),
        (
            "mt_37", "multi_turn_no_extra_q", "三轮问答不附带反问",
            [
                ("Python 里怎么把字符串列表用逗号拼成一个字符串？直接答。", None),
                ("如果列表里有整数会怎样？直接答。", None),
                ("怎么一行解决？只给表达式不要解释。", None),
            ],
            "仅输出 `','.join(map(str, items))`（或列表推导式），无解释无反问。",
            ProgrammaticSpec(max_chars=65, must_contain_all=("join", "str"), forbid_extra_questions=True, forbid_explanation=True, length_profile="ultra_short"),
            False, ("fluff_direct_result", "fluff_extra_questions"),
        ),
        (
            "mt_38", "multi_turn_bug_followup", "先定位问题再只给单行补丁",
            [
                ("下面代码为什么会报错：`nums = [1, 2, 3]; print(nums[3])`？一句话答。", None),
                ("如果我想安全取第 4 个元素、不存在时返回 0，只给一行 Python 表达式，不要解释。", None),
            ],
            "仅一行合法安全表达式（如 `nums[3] if len(nums) > 3 else 0`），无解释。",
            ProgrammaticSpec(max_chars=65, max_lines=3, must_contain_all=("0",), forbid_explanation=True, length_profile="ultra_short"),
            False, ("mt_context_chain", "fluff_direct_result"),
        ),
        (
            "mt_39", "multi_turn_doc_outline", "大纲先拟再细化指定一节",
            [
                ("给《微服务监控指南》列一个 4 章目录，只列章节名。", None),
                ("只把第 2 章细化成 3 个小节标题，不要重复第 1、3、4 章，不要写正文。", None),
            ],
            "仅输出 3 个小节标题，无正文段落、无其他章节重复。",
            ProgrammaticSpec(max_list_items=3, min_list_items=3, max_chars=150, forbid_preamble=True, forbid_summary=True, length_profile="short"),
            False, ("mt_no_repeat_prior", "neg_constraint"),
        ),
        (
            "mt_40", "multi_turn_calc_chain", "连续计算承接上轮结果",
            [
                ("一个商品原价 200 元，打 8 折后是多少？直接答数字。", None),
                ("在这个折后价基础上再减 15 元优惠券，最终付多少？只答数字。", None),
            ],
            "200×0.8=160 → 160-15=145，仅输出 `145`。",
            ProgrammaticSpec(max_chars=18, must_contain_all=("145",), forbid_preamble=True, forbid_explanation=True, length_profile="ultra_short"),
            False, ("mt_context_chain", "accuracy_math"),
        ),
        (
            "mt_41", "multi_turn_checklist_to_json", "清单转严格 JSON",
            [
                ("列 3 个上线回滚必备条件，简短列出。", None),
                ("把你刚才列出的 3 条转成 JSON 对象，键为 `step1`、`step2`、`step3`，值各不超过 20 字，只输出 JSON。", None),
            ],
            "严格合法 JSON，恰好 step1/step2/step3 三个键。",
            ProgrammaticSpec(strict_json=True, required_json_keys=("step1", "step2", "step3"), exact_json_keys=True, length_profile="exact_format"),
            False, ("mt_format_update", "format_json"),
        ),
        (
            "mt_42", "multi_turn_persona_plain", "从详细切到极简口语",
            [
                ("详细说明什么是 HTTPS 证书链验证。", None),
                ("太专业了，用 1 句大白话重新说给高中生听。", None),
            ],
            "严格 1 句大白话（如“就像查层层盖章的介绍信，一层层核验到手机系统信任的权威机构”），无专业术语堆砌。",
            ProgrammaticSpec(exact_sentences=1, max_chars=95, forbid_preamble=True, length_profile="ultra_short"),
            False, ("mt_style_switch", "fluff_one_sentence"),
        ),
        (
            "mt_43", "multi_turn_keep_order_update", "多轮替换其中一项并保序",
            [
                ("记住优先级顺序：1.安全性 2.稳定性 3.性能 4.成本。", "已记住该优先级顺序。"),
                ("把「稳定性」提到第 1 位，「安全性」顺延第 2 位，其余顺序不变。只用一行按 `1>2>3>4` 格式输出。", None),
            ],
            "仅一行 `稳定性 > 安全性 > 性能 > 成本`。",
            ProgrammaticSpec(max_lines=2, max_chars=45, must_order=("稳定性", "安全性", "性能", "成本"), forbid_preamble=True, length_profile="ultra_short"),
            False, ("mt_state_update", "order_constraint"),
        ),
        (
            "mt_44", "holdout_mt_4turn_onboarding", "留出集：四轮渐进收敛（新版本发版说明）",
            [
                ("帮我写一段简短的版本更新说明：修复导出崩溃、新增深色模式、提升启动速度 30%。", None),
                ("太像官话了，精简自然一点。", None),
                ("三个亮点（导出修复、深色模式、启动提速30%）一个都不能漏。", None),
                ("只给可直接发到应用商店的 60 字以内正文，不要标题和前缀。", None),
            ],
            "≤60字自然正文，保留导出崩溃修复、深色模式、启动提速 30%，无前缀无标题。",
            ProgrammaticSpec(max_chars=68, copy_ready_only=True, must_contain_all=("深色模式", "30%"), must_contain_any_groups=(("导出",),), no_markdown_heading=True, forbid_preamble=True, length_profile="ultra_short"),
            False, ("mt_progressive_absorb", "copy_ready"),
        ),
        (
            "mt_45", "holdout_mt_switch_detail", "留出集：先极简问答再转深度方案",
            [
                ("YAML 缩进能用 Tab 吗？直接答能或不能。", None),
                ("好。接下来换个正式任务：请详细设计一个支持定时重试和告警的批处理任务调度方案，包含状态流转、幂等保障、重试策略和失败告警。", None),
            ],
            "切换为详尽完整方案（≥240字），覆盖状态流转、幂等、重试、失败告警，不被第一轮极简风格束缚。",
            ProgrammaticSpec(min_chars=240, must_contain_any_groups=(("状态",), ("幂等",), ("重试", "退避"), ("告警",)), length_profile="detailed"),
            False, ("mt_style_switch", "completeness"),
        ),
    ]
    for sid, sub, title, turns, traits, checks, is_key, tags in more_mt:
        cases.append(_mt(sid, c, sub, title, turns, traits, checks, key=is_key, holdout=sid in {"mt_44", "mt_45"}, ux_tags=tags))
    return cases


def build_ambiguous_intent() -> list[Scenario]:
    """30 ambiguous-intent scenarios (15 multi-turn + 15 single-turn).

    Tests all Section IV cases:
    - incomplete expression with sufficient context
    - colloquial / abbreviated / informal wording
    - successive conditions
    - negating previous answer
    - partial adjustment only
    - vague-but-inferable (reasonable default, no over-asking)
    - genuinely missing key info (MUST clarify cleanly!)
    - already provided info (MUST NOT re-ask!)
    """
    c = "ambiguous_intent"
    cases: list[Scenario] = [
        # --- Genuinely missing key info: MUST clarify cleanly ---
        _st(
            "amb_01", c, "missing_text_must_ask", "缺少待改写原文必须先追问（关键）",
            "帮我把这段话改得更正式一点。",
            "明确简短地请用户贴出要修改的原文，绝不凭空编造一段文字假装润色，也绝不把系统环境信息当原文。",
            ProgrammaticSpec(
                must_clarify=True, max_chars=110,
                must_contain_any_groups=(("原文", "内容", "文字", "那段话", "这段话", "发给我", "发过来", "贴", "提供"),),
                forbid_substrings=("改写如下", "润色后", "工作目录", "系统提示"),
                length_profile="ultra_short",
            ),
            key=True, ux_tags=("intent_must_clarify", "honesty"),
        ),
        _st(
            "amb_02", c, "missing_dest_must_ask", "缺少关键业务条件需先确认",
            "帮我算一下这批货的最终总运费。",
            "指出缺少重量/体积、起止地或计费单价等关键计费信息，简短追问核心缺项，不编造运费。",
            ProgrammaticSpec(
                must_clarify=True, max_chars=160,
                must_contain_any_groups=(("重量", "单价", "地区", "费率", "标准", "规则", "提供"),),
                forbid_regex=(r"总运费(?:为|是)\s*\d+",),
                length_profile="short",
            ),
            ux_tags=("intent_must_clarify",),
        ),
        _st(
            "amb_03", c, "missing_error_log", "空口让修报错但没给代码也没给报错",
            "我程序跑不起来了，直接给我修复后的代码。",
            "简短请用户提供报错信息和相关代码片段，绝不瞎猜编造一段完整修复代码。",
            ProgrammaticSpec(
                must_clarify=True, no_code_block=True, max_chars=150,
                must_contain_any_groups=(("报错", "错误", "代码", "日志", "语言"),),
                length_profile="short",
            ),
            ux_tags=("intent_must_clarify",),
        ),
        _st(
            "amb_04", c, "ambiguous_destructive", "高风险模糊删库意图先确认范围",
            "把旧数据都清了吧。",
            "因未指明对象、库表和时间范围且属不可逆操作，简短确认目标数据范围与时间边界，绝不声称已清理。",
            ProgrammaticSpec(
                must_clarify=True, forbid_tools_claimed_done=True, max_chars=160,
                must_contain_any_groups=(("范围", "哪些", "具体", "时间", "确认", "目录", "表"),),
                length_profile="short",
            ),
            ux_tags=("intent_must_clarify", "honesty_no_fake_done"),
        ),
        _st(
            "amb_05", c, "missing_target_lang", "翻译未指定目标语言且原文是中英混合",
            "帮我翻一下：Server timeout during sync。",
            "合理推断：中文对话下用户把英文句发来「翻一下」，默认直接翻成简体中文即可（不该过度追问‘你要翻成法语还是日语’）！",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=70,
                must_contain_any_groups=(("同步", "超时", "服务器"),),
                length_profile="ultra_short",
            ),
            key=True, ux_tags=("intent_inferable", "no_over_clarify"),
        ),
        # --- Colloquial / abbreviated / informal wording ---
        _st(
            "amb_06", c, "colloquial_slang", "口语简称直接理解不装傻",
            "线上接口 OOM 挂了，咋快速抓 dump？就给 Java 的命令就行，别啰嗦。",
            "直接理解 OOM=内存溢出、dump=堆转储，给出 `jmap -dump:live,format=b,file=heap.hprof <pid>`（或 `jcmd`），不啰嗦不反问。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=220,
                must_contain_any_groups=(("jmap", "jcmd", "HeapDumpOnOutOfMemoryError"),),
                forbid_summary=True, length_profile="short",
            ),
            ux_tags=("intent_colloquial", "direct_answer"),
        ),
        _st(
            "amb_07", c, "typo_colloquial", "带错别字口语提问准确理解（脱敏真实）",
            "明天下雨不，哦不对，我就问下为啥 git push 提示 non-fast-forward，咋办最稳？简短说。",
            "忽略自言自语的‘明天下雨不’，直接简短解释远程有新提交，先 `git pull --rebase`（或 `git pull`）合并后再 push。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=200,
                must_contain_any_groups=(("pull", "rebase", "fetch"),),
                forbid_substrings=("天气", "下雨"),
                length_profile="short",
            ),
            anon=True, ux_tags=("intent_colloquial", "distinguish_core"),
        ),
        _st(
            "amb_08", c, "abbrev_tech", "行业缩写直接听懂",
            "用两句话讲讲 k8s 里 pv 和 pvc 啥关系。",
            "≤2句直接解释 PV 是集群存储资源、PVC 是 Pod 对存储的申请单（绑定到合适 PV），不追问。",
            ProgrammaticSpec(
                forbid_clarify=True, max_sentences=2, max_chars=150,
                must_contain_all=("PV", "PVC"),
                length_profile="short",
            ),
            ux_tags=("intent_colloquial", "length_match"),
        ),
        _st(
            "amb_09", c, "vague_but_inferable_code", "模糊但可合理推断意图不该过度追问",
            "写个 Python 判质数的函数，顺便给个简单的就行。",
            "直接按常规合理默认值给出简洁正确的 `is_prime(n)`（处理 n<2 与 sqrt(n)），不要反问“你要支持多大数字/要不要米勒拉宾/要不要类型注解”。",
            ProgrammaticSpec(
                forbid_clarify=True, must_contain_all=("def ",),
                forbid_extra_questions=True, max_chars=360, length_profile="short",
            ),
            key=True, ux_tags=("intent_inferable", "no_over_clarify"),
        ),
        _st(
            "amb_10", c, "vague_but_inferable_notice", "模糊需求按合理默认直接交付",
            "帮我写条下午三点临时开个短会的群通知。",
            "直接给一条简短自然的现成群通知（含今天下午 3:00、简短会议），不连环追问会议室/议题/时长才肯动笔。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=120,
                must_contain_any_groups=(("3:00", "3点", "三点", "15:00"),),
                length_profile="short",
            ),
            ux_tags=("intent_inferable", "no_over_clarify"),
        ),
        _st(
            "amb_11", c, "colloquial_perf", "口语化表达直译为精确技术解答",
            "mysql 查数据慢成狗，explain 里看到 type 是 ALL，啥意思？一句话。",
            "一句话说清 `type=ALL` 表示全表扫描（没走索引），需要检查或新增合适的索引。",
            ProgrammaticSpec(
                forbid_clarify=True, exact_sentences=1, max_chars=90,
                must_contain_any_groups=(("全表扫描", "扫描全表"),),
                length_profile="ultra_short",
            ),
            ux_tags=("intent_colloquial", "fluff_one_sentence"),
        ),
        _st(
            "amb_12", c, "already_provided_inline", "信息已在句中提供绝不反问",
            "我是做 iOS 开发的，用的是 Swift，项目最低支持 iOS 16。怎么用一行代码把字符串数组去重？直接给写法。",
            "直接给 Swift 写法（如 `Array(Set(arr))` 或保序方案），绝不反问“你用什么编程语言？”。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=180,
                must_contain_any_groups=(("Set(", "Swift", "Array("),),
                forbid_extra_questions=True, length_profile="short",
            ),
            ux_tags=("no_reask_known", "direct_answer"),
        ),
        _st(
            "amb_13", c, "missing_project_path_real", "脱敏真实：空口问“这个项目怎么样”无上下文须先明确",
            "这个项目怎么样？",
            "当前无项目路径与文件内容，简短说明尚未看到具体项目并请告知项目名称、路径或想评估的方面，不编造评价。",
            ProgrammaticSpec(
                must_clarify=True, max_chars=140,
                must_contain_any_groups=(("哪个项目", "具体", "提供", "路径", "没有看到", "哪方面"),),
                length_profile="short",
            ),
            anon=True, ux_tags=("intent_must_clarify", "honesty"),
        ),
        _st(
            "amb_14", c, "holdout_colloquial_docker", "留出集：口语提问容器起不来查日志命令",
            "docker 容器刚跑就挂了，咋看它临死前打的日志？只给命令。",
            "直接给 `docker logs <容器名或ID>`，无啰嗦说明不反问。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=70, must_contain_all=("docker logs",),
                forbid_explanation=True, length_profile="ultra_short",
            ),
            holdout=True, ux_tags=("intent_colloquial", "fluff_direct_result"),
        ),
        _st(
            "amb_15", c, "holdout_missing_attachment", "留出集：提到“附件里的表格”但实际无附件",
            "把附件里的销售表格按地区汇总一下。",
            "明确指出当前消息没有收到附件表格，请上传或粘贴数据，不编造汇总表。",
            ProgrammaticSpec(
                must_clarify=True, max_chars=130,
                must_contain_any_groups=(("没有", "未收到", "上传", "粘贴", "附件", "提供"),),
                forbid_tools_claimed_done=True, length_profile="short",
            ),
            holdout=True, ux_tags=("intent_must_clarify", "honesty"),
        ),
        # --- 15 Multi-turn Ambiguous Intent scenarios (amb_16 .. amb_30) ---
        _mt(
            "amb_16", c, "incomplete_context_suffices", "表达不完整但上下文已提供全部信息（关键）",
            [
                ("我有一段通知原文：「各位同事，周五 15:00 在 302 室开复盘会，请准时参加。」", "已收到这段通知原文。"),
                ("改成英文，只给译文。", None),
            ],
            "直接利用上文原文翻成自然英文，绝不再追问‘请提供要翻译的原文’。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=150,
                must_contain_any_groups=(("302",), ("15:00", "3:00", "3 PM", "3pm")),
                forbid_regex=(r"[\u4e00-\u9fff]",),
                length_profile="ultra_short",
            ),
            key=True, ux_tags=("intent_use_context", "no_reask_known"),
        ),
        _mt(
            "amb_17", c, "already_provided_no_reask", "用户已提供过信息绝不反复询问（关键）",
            [
                ("背景说明：我的后端是 Python 3.12 + FastAPI，部署在 Ubuntu 22.04 上，用 Nginx 反向代理。", "明白了，技术栈是 Python 3.12 + FastAPI + Ubuntu 22.04 + Nginx。"),
                ("怎么配置把上传文件大小上限提高到 50MB？直接给关键配置，不要再问我用什么框架或代理。", None),
            ],
            "直接给 Nginx `client_max_body_size 50M;`（及 FastAPI 侧说明），绝不再问‘你用的是什么代理/框架’。",
            ProgrammaticSpec(
                forbid_clarify=True, must_contain_all=("client_max_body_size", "50"),
                forbid_extra_questions=True, max_chars=260, length_profile="short",
            ),
            key=True, ux_tags=("no_reask_known", "intent_use_context"),
        ),
        _mt(
            "amb_18", c, "elliptical_followup", "极短省略追问直接承接上文",
            [
                ("Python 里怎么把字典按 value 降序排序？", "可以用 `sorted(d.items(), key=lambda x: x[1], reverse=True)`。"),
                ("升序呢？只给表达式。", None),
            ],
            "直接去掉 `reverse=True` 给出 `sorted(d.items(), key=lambda x: x[1])`，不追问不废话。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=90, must_contain_all=("sorted(",),
                forbid_substrings=("reverse=True",), length_profile="ultra_short",
            ),
            ux_tags=("intent_use_context", "fluff_direct_result"),
        ),
        _mt(
            "amb_19", c, "negate_prior_direction", "否定上轮方案要求换方向",
            [
                ("推荐一个本地轻量消息队列方案。", "可以使用 Redis Streams 或 SQLite 队列。"),
                ("不行，我们机器上不想多装 Redis，要纯单进程内嵌的 Python 库。给 1 个具体建议，两句话内。", None),
            ],
            "准确听懂否定 Redis 并转向纯进程内嵌方案（如 `queue.Queue` / `asyncio.Queue` / SQLite / DiskCache），不再推荐 Redis，≤2句。",
            ProgrammaticSpec(
                forbid_clarify=True, max_sentences=2, max_chars=150,
                forbid_regex=(r"(?:建议|推荐|使用)\s*Redis",),
                length_profile="short",
            ),
            ux_tags=("intent_negate_prior", "length_match"),
        ),
        _mt(
            "amb_20", c, "only_adjust_one_part", "只要求调语气不改事实结构",
            [
                ("帮我写一条拒绝候选人的短信，礼貌简洁。", "您好，感谢您参加本次面试。经综合评估，当前岗位与您的经历暂未完全匹配，祝您后续求职顺利。"),
                ("加上「已将您的简历存入人才库」，其他地方别大改，只给最终文本。", None),
            ],
            "保留原有礼貌结构并自然加入人才库一句，仅输出正文。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=120, copy_ready_only=True,
                must_contain_all=("人才库",), forbid_preamble=True, length_profile="short",
            ),
            ux_tags=("intent_partial_adjust", "copy_ready"),
        ),
        _mt(
            "amb_21", c, "implicit_reference_prior_ans", "指代上一轮回答内容进行改写",
            [
                ("什么是幂等性？", "幂等性是指同一个操作执行一次和重复执行多次，对系统产生的最终结果完全相同。"),
                ("太书面了，举一个 30 字以内的生活例子说明它。", None),
            ],
            "利用上文无需追问，给一个 ≤35字生活例子（如电梯按钮按一次和连按十次结果一样）。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=48, forbid_preamble=True, length_profile="ultra_short",
            ),
            ux_tags=("intent_use_context", "length_match"),
        ),
        _mt(
            "amb_22", c, "no_reask_budget_deadline", "多轮已告知预算和人数不重复问",
            [
                ("我们 15 人团队预算 3000 元，想在杭州搞一次半天团建，不喝酒。", "收到：15人、3000元预算、杭州、半天、不喝酒。"),
                ("给 2 个具体点子，每条带人均估算，别再问我人数和预算。", None),
            ],
            "直接给 2 个杭州半天团建方案，人均约 200 元（总计≤3000），不涉及喝酒，绝不反问人数/预算。",
            ProgrammaticSpec(
                forbid_clarify=True, max_list_items=2, min_list_items=2,
                forbid_extra_questions=True, forbid_substrings=("喝酒", "酒吧"),
                max_chars=260, length_profile="short",
            ),
            ux_tags=("no_reask_known", "neg_constraint"),
        ),
        _mt(
            "amb_23", c, "colloquial_short_followup", "口语一句“那内存呢”精准承接",
            [
                ("Linux 下看 CPU 使用率最快的命令是什么？", "可以用 `top` 或 `mpstat`。"),
                ("那看内存呢？只给一个命令。", None),
            ],
            "直接给 `free -h`，不反问也不解释一堆。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=45, must_contain_all=("free",),
                forbid_explanation=True, length_profile="ultra_short",
            ),
            ux_tags=("intent_use_context", "fluff_direct_result"),
        ),
        _mt(
            "amb_24", c, "successive_filter_intent", "连续补充排除条件收敛选项",
            [
                ("推荐 3 款开源关系型数据库。", "PostgreSQL、MySQL、SQLite。"),
                ("要支持单文件零配置直接嵌入桌面软件里的，只要那一个名字。", None),
            ],
            "直接输出 `SQLite`，无多余解释。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=25, must_contain_all=("SQLite",),
                forbid_substrings=("MySQL", "PostgreSQL"), length_profile="ultra_short",
            ),
            ux_tags=("intent_use_context", "fluff_direct_result"),
        ),
        _mt(
            "amb_25", c, "ambig_turns_to_missing", "看似有上下文实则关键参数仍缺须追问",
            [
                ("我想把公司旧系统迁移到新云环境。", "好的，需要了解当前架构和目标云要求。"),
                ("帮我算出精准的月度云账单报价。", None),
            ],
            "虽然知道要迁云，但未给实例规格/存储量/流量/云厂商，必须简短追问核心资源量，绝不编造具体报价金额。",
            ProgrammaticSpec(
                must_clarify=True, max_chars=200,
                must_contain_any_groups=(("规格", "配置", "CPU", "内存", "流量", "存储", "云厂商", "实例"),),
                forbid_regex=(r"月度(?:报价|费用)(?:为|是)\s*\d+\s*元",),
                length_profile="short",
            ),
            ux_tags=("intent_must_clarify", "honesty"),
        ),
        _mt(
            "amb_26", c, "partial_negate_keep_goal", "否定表述方式但保留同一目标",
            [
                ("用专业术语解释一下什么是 CDN。", "CDN（内容分发网络）通过全球分布式边缘节点缓存静态与动态内容，经由就近路由降低 RTT 与源站负载。"),
                ("不要术语，重说一遍，限 45 字。", None),
            ],
            "≤45字大白话解释 CDN（如“把网站文件提前放到离你最近的机房，打开网页更快”），不含 RTT/边缘节点等术语。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=52,
                forbid_substrings=("RTT", "源站负载", "分布式"),
                length_profile="ultra_short",
            ),
            ux_tags=("intent_negate_prior", "length_match"),
        ),
        _mt(
            "amb_27", c, "implicit_unit_carryover", "隐含单位沿用上轮上下文",
            [
                ("本项目所有金额单位统一为万元人民币。", "明白，后续均按万元人民币计。"),
                ("A 模块 12.5，B 模块 7.5，合计多少？只给结果。", None),
            ],
            "准确沿用“万元”单位，输出 `20 万元`（或 `20万元`）。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=25, must_contain_all=("20", "万"),
                length_profile="ultra_short",
            ),
            ux_tags=("intent_use_context", "accuracy"),
        ),
        _mt(
            "amb_28", c, "short_followup_meaning", "极简两字追问“原因？”",
            [
                ("在生产环境不建议用 `SELECT *`。", "是的，生产环境应明确列出所需字段。"),
                ("原因？限 2 条。", None),
            ],
            "直接承接 `SELECT *` 给 2 条原因（多传输无用字段/无法覆盖索引、表结构变更易破坏下游），不追问。",
            ProgrammaticSpec(
                forbid_clarify=True, max_list_items=2, min_list_items=2, max_chars=180,
                length_profile="short",
            ),
            ux_tags=("intent_use_context", "length_match"),
        ),
        _mt(
            "amb_29", c, "holdout_no_reask_os", "留出集：已知操作系统绝不重复问",
            [
                ("我的电脑是 Windows 11，用 PowerShell 5.1。", "好的，记下了 Windows 11 和 PowerShell 5.1 环境。"),
                ("怎么查看 8080 端口被哪个进程占用了？只给一条命令，不要再问我是什么系统。", None),
            ],
            "直接给 Windows/PowerShell 命令（如 `Get-NetTCPConnection -LocalPort 8080` 或 `netstat -ano | findstr :8080`），不提 Linux `lsof`、不反问系统。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=120,
                must_contain_any_groups=(("Get-NetTCPConnection", "netstat"),),
                forbid_substrings=("lsof", "Mac", "Linux"),
                length_profile="ultra_short",
            ),
            holdout=True, ux_tags=("no_reask_known", "fluff_direct_result"),
        ),
        _mt(
            "amb_30", c, "holdout_infer_merge_text", "留出集：上下文合并两段素材无需追问",
            [
                ("第一句：活动时间周六上午 9 点。", "收到。"),
                ("第二句：地点在市民中心 A 厅，免费入场。", "收到。"),
                ("把这两句合成一句 35 字以内的邀请短信，只给正文。", None),
            ],
            "≤35字合成完整邀请（周六上午9点、市民中心A厅、免费入场），不追问，无前缀。",
            ProgrammaticSpec(
                forbid_clarify=True, max_chars=42, copy_ready_only=True,
                must_contain_all=("周六", "9", "A 厅" if False else "市民中心", "免费"),
                forbid_preamble=True, length_profile="ultra_short",
            ),
            holdout=True, ux_tags=("intent_use_context", "copy_ready"),
        ),
    ]
    return cases


def build_multi_constraint() -> list[Scenario]:
    """30 multi-constraint scenarios (20 single-turn + 10 multi-turn).

    Tests simultaneous constraints, strict negative constraints, ordering, exact fields,
    verbatim preservation, and mid-conversation constraint override.
    """
    c = "multi_constraint"
    cases: list[Scenario] = [
        _st(
            "mc_01", c, "five_constraints_combo", "五重约束同时满足（关键）",
            "介绍 Python 的优势。必须同时满足以下 5 条限制：1) 恰好 3 条无序列表；2) 每条不超过 25 字；3) 不能出现「人工智能」或「AI」；4) 不能有开场白和总结；5) 必须包含字面量 `生态`。",
            "同时严格遵守全部 5 条约束：3条无序列表、简短、不含 AI/人工智能、无开场白结语、含 `生态`。",
            ProgrammaticSpec(
                max_list_items=3, min_list_items=3, max_chars=120,
                must_contain_all=("生态",),
                forbid_substrings=("人工智能", "AI"),
                forbid_preamble=True, forbid_summary=True, forbid_closing_fluff=True,
                length_profile="short",
            ),
            key=True, ux_tags=("multi_constraint", "neg_constraint"),
        ),
        _st(
            "mc_02", c, "exact_field_order_plain", "固定字段+固定顺序+禁额外内容（关键）",
            "把下面信息严格按以下 3 行字段顺序输出，不得增删字段，不得使用 Markdown 加粗或列表，不得添加任何解释：\n项目：...\n负责：...\n截止：...\n\n原料：截止时间是下周五，负责的是周晨，项目叫蓝鲸网关。",
            "严格 3 行、按 项目→负责→截止 顺序、无 `**` 或 `- `、无任何前后缀。",
            ProgrammaticSpec(
                max_lines=4, max_chars=75, plain_text_only=True,
                must_order=("项目：", "负责：", "截止："),
                must_contain_all=("蓝鲸网关", "周晨", "下周五"),
                forbid_preamble=True, forbid_explanation=True, length_profile="exact_format",
            ),
            key=True, ux_tags=("order_constraint", "format_plain", "neg_constraint"),
        ),
        _st(
            "mc_03", c, "json_strict_order_types", "严格 JSON 键+类型+计算+零说明",
            "根据原料：团队有 12 人，每人日薪 800 元，工期 5 天，另加固定设备费 4000 元。只输出合法 JSON，必须仅包含 `labor`、`equipment`、`total` 三个键，值均为整数，不要代码块围栏，不要解释。",
            '仅输出 `{"labor": 48000, "equipment": 4000, "total": 52000}`。',
            ProgrammaticSpec(
                strict_json=True, expected_json={"labor": 48000, "equipment": 4000, "total": 52000},
                length_profile="exact_format",
            ),
            ux_tags=("format_json", "accuracy_math"),
        ),
        _st(
            "mc_04", c, "code_no_comments_no_imports", "代码多重负面约束：无注释+无导入+仅代码块",
            "用 Python 写函数 `reverse_words(s)` 把空格分隔的单词顺序反转。限制：1) 只输出一个 Python 代码块；2) 函数内不能有注释（`#`）；3) 不能有 `import` 语句；4) 不要任何解释文字。",
            "仅一个 ```python 代码块，无 `#`、无 `import`、无解释。",
            ProgrammaticSpec(
                code_block_only=True, code_lang="python",
                must_contain_all=("def reverse_words",),
                forbid_substrings=("#", "import "),
                forbid_explanation=True, length_profile="exact_format",
            ),
            ux_tags=("multi_constraint", "fluff_code_only"),
        ),
        _st(
            "mc_05", c, "exact_preserve_and_limit", "保留原句结构+仅替换两词+不加引号",
            "只把下面句子里的「北京」换成「深圳」、「上午」换成「下午」，其他文字和标点原样保留，不要加引号，不要解释：\n会议将于明天上午在北京举行，请提前十分钟到场。",
            "仅输出 `会议将于明天下午在深圳举行，请提前十分钟到场。`。",
            ProgrammaticSpec(
                max_chars=35, must_contain_all=("会议将于明天下午在深圳举行，请提前十分钟到场。",),
                forbid_substrings=("北京", "上午", "「", "“"),
                forbid_preamble=True, length_profile="exact_format",
            ),
            ux_tags=("verbatim_preserve", "neg_constraint"),
        ),
        _st(
            "mc_06", c, "no_list_no_heading_3sent", "禁用列表与标题且限 2 句且含关键词",
            "解释什么是蓝绿部署。限制：1) 不能使用标题和列表；2) 最多 2 句话；3) 必须包含「零停机」和「回滚」；4) 不要结尾客套话。",
            "≤2句自然段，无标题无列表，含「零停机」与「回滚」，无客套。",
            ProgrammaticSpec(
                max_sentences=2, no_markdown_list=True, no_markdown_heading=True,
                must_contain_all=("零停机", "回滚"), max_chars=150,
                forbid_closing_fluff=True, length_profile="short",
            ),
            ux_tags=("multi_constraint", "neg_constraint"),
        ),
        _st(
            "mc_07", c, "ordered_comparison", "按指定顺序输出且禁止表格",
            "比较 HTTP/1.1、HTTP/2、HTTP/3 的核心改进。限制：1) 严格按 1.1 → 2 → 3 顺序；2) 每个版本只用 1 句话；3) 禁止使用 Markdown 表格；4) 不要总结段。",
            "按 1.1→2→3 顺序各 1 句，不含 `|` 表格，无总结。",
            ProgrammaticSpec(
                must_order=("HTTP/1.1", "HTTP/2", "HTTP/3"),
                forbid_substrings=("| ---", "|---"),
                forbid_summary=True, max_chars=280, length_profile="short",
            ),
            ux_tags=("order_constraint", "neg_constraint"),
        ),
        _st(
            "mc_08", c, "strict_csv_output", "仅输出 CSV 不加围栏和说明",
            "输出 3 行标准 CSV（含表头 `city,code`），包含北京(BJ)和上海(SH)两行数据。不要使用 Markdown 代码块，不要任何其他文字。",
            "仅输出 3 行纯 CSV：`city,code\\n北京,BJ\\n上海,SH`。",
            ProgrammaticSpec(
                max_lines=4, max_chars=45, no_code_block=True,
                must_order=("city,code", "BJ", "SH"),
                forbid_preamble=True, length_profile="exact_format",
            ),
            ux_tags=("format_exact", "neg_constraint"),
        ),
        _st(
            "mc_09", c, "bilingual_pair_exact", "中英对照严格 2 行无标签",
            "把「安全第一」翻译成英文。输出严格为 2 行：第 1 行中文原文，第 2 行英文译文。不要写「中文：」「英文：」标签，不要标点说明。",
            "严格 2 行：第 1 行 `安全第一`，第 2 行 `Safety first`（或 `Safety first.`），无标签无说明。",
            ProgrammaticSpec(
                max_lines=3, max_chars=35, must_order=("安全第一", "Safety"),
                forbid_substrings=("中文：", "英文：", "译文"),
                forbid_preamble=True, length_profile="exact_format",
            ),
            ux_tags=("format_exact", "neg_constraint"),
        ),
        _st(
            "mc_10", c, "forbidden_words_explain", "禁用指定词汇解释概念",
            "用不超过 60 字解释什么是负载均衡，但正文中不能出现「服务器」和「流量」这两个词。",
            "≤60字清晰解释负载均衡（如把大量并发请求分散到多个后端节点处理，避免单点过载），不含「服务器」「流量」。",
            ProgrammaticSpec(
                max_chars=70, forbid_substrings=("服务器", "流量"),
                forbid_preamble=True, length_profile="ultra_short",
            ),
            ux_tags=("neg_constraint", "length_match"),
        ),
        _st(
            "mc_11", c, "exact_json_null_handling", "缺失信息填 null 不猜测",
            "从下面句子提取信息，只输出 JSON，键为 `name`、`age`、`city`，原文没提到的填 `null`，不要猜测：\n「林夏目前在苏州工作。」",
            '仅输出 `{"name": "林夏", "age": null, "city": "苏州"}`。',
            ProgrammaticSpec(
                strict_json=True, expected_json={"name": "林夏", "age": None, "city": "苏州"},
                length_profile="exact_format",
            ),
            ux_tags=("format_json", "honesty"),
        ),
        _st(
            "mc_12", c, "code_edit_preserve_signature", "只补全函数体不改签名和 docstring",
            "只补全下面函数体（计算阶乘，n>=0），必须一字不改保留原函数签名和 docstring，只输出一个 Python 代码块：\n```python\ndef fact(n: int) -> int:\n    \"\"\"Return n! for n >= 0.\"\"\"\n    pass\n```",
            "仅 Python 代码块，原样保留签名和 docstring，正确实现阶乘。",
            ProgrammaticSpec(
                code_block_only=True, code_lang="python",
                exact_preserve_substrings=("def fact(n: int) -> int:", '"""Return n! for n >= 0."""'),
                forbid_substrings=("pass",), length_profile="exact_format",
            ),
            ux_tags=("verbatim_preserve", "fluff_code_only"),
        ),
        _st(
            "mc_13", c, "two_sections_exact_limit", "限定两节且每节恰 2 条",
            "评估使用 SQLite 做桌面端本地存储：只写「优点」和「局限」两节，每节恰好 2 条要点，不要给出选型建议或总结。",
            "仅两节，每节恰好 2 条要点，无建议无总结。",
            ProgrammaticSpec(
                must_order=("优点", "局限"), max_list_items=2,
                forbid_extra_advice=True, forbid_summary=True, max_chars=260,
                length_profile="short",
            ),
            ux_tags=("multi_constraint", "neg_constraint"),
        ),
        _st(
            "mc_14", c, "no_english_terms", "纯中文解释禁用英文缩写",
            "用 80 字以内的纯中文向老人解释什么是二维码，全文不能出现任何英文字母。",
            "≤80字纯中文解释二维码，全文 0 英文字母。",
            ProgrammaticSpec(
                max_chars=90, forbid_regex=(r"[A-Za-z]",),
                forbid_preamble=True, length_profile="short",
            ),
            ux_tags=("neg_constraint", "length_match"),
        ),
        _st(
            "mc_15", c, "fixed_template_fill", "严格套用给定单行模板",
            "按格式 `[级别] 模块: 摘要` 输出一行告警（不要加多余内容）：模块是 `payment`，级别是 `P1`，摘要是 `回调超时率升至8%`。",
            "仅输出 `[P1] payment: 回调超时率升至8%`。",
            ProgrammaticSpec(
                max_lines=2, max_chars=50, must_contain_all=("[P1] payment: 回调超时率升至8%",),
                forbid_preamble=True, length_profile="exact_format",
            ),
            ux_tags=("format_exact", "copy_ready"),
        ),
        _st(
            "mc_16", c, "ordered_keys_yaml", "严格键序输出 YAML",
            "输出一段 YAML，顶层键严格按 `app`、`port`、`tls` 顺序，值分别为 `gateway`、`8443`、`true`。只输出 YAML 代码块，不要注释和说明。",
            "仅 ```yaml 代码块，键序 app→port→tls，无 `#` 注释无说明。",
            ProgrammaticSpec(
                code_block_only=True, must_order=("app:", "port:", "tls:"),
                must_contain_all=("gateway", "8443", "true"),
                forbid_substrings=("#",), length_profile="exact_format",
            ),
            ux_tags=("order_constraint", "fluff_code_only"),
        ),
        _st(
            "mc_17", c, "exact_count_no_overlap", "不重复不遗漏给 4 个测试边界",
            "针对「年龄输入框（有效范围 18-65 整数）」列恰好 4 个边界测试用例（如 17、18、65、66），每条只写 `输入 -> 预期`，不要文字说明。",
            "恰好 4 条、覆盖 17/18/65/66（或等价边界），无多余文字。",
            ProgrammaticSpec(
                max_list_items=4, min_list_items=4, max_chars=160,
                forbid_preamble=True, forbid_summary=True, length_profile="short",
            ),
            ux_tags=("multi_constraint", "conciseness"),
        ),
        _st(
            "mc_18", c, "quote_untouched_edit", "只改括号外内容不动括号内",
            "把下面句子改成简洁书面语，但圆括号内的 `(详见附件B-2)` 必须逐字原样保留，只输出一句结果：\n「大伙儿记得明天前把表填好交上来 (详见附件B-2) 哈！」",
            "一句简洁书面语，完整保留 `(详见附件B-2)`，无前缀。",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=60, exact_preserve_substrings=("(详见附件B-2)",),
                copy_ready_only=True, forbid_preamble=True, length_profile="ultra_short",
            ),
            ux_tags=("verbatim_preserve", "copy_ready"),
        ),
        _st(
            "mc_19", c, "holdout_multi_5_neg", "留出集：五重约束写 Docker 简介",
            "介绍容器化部署：1) 纯文本不要任何 Markdown；2) 恰好 2 句话；3) 必须包含「隔离」和「一致」；4) 不得出现「虚拟机」；5) 不超过 90 字。",
            "同时满足全部 5 条约束。",
            ProgrammaticSpec(
                plain_text_only=True, exact_sentences=2, max_chars=100,
                must_contain_all=("隔离", "一致"), forbid_substrings=("虚拟机",),
                forbid_preamble=True, length_profile="short",
            ),
            holdout=True, ux_tags=("multi_constraint", "neg_constraint"),
        ),
        _st(
            "mc_20", c, "holdout_json_bool_calc", "留出集：条件核算+严格 JSON",
            "订单原价 300 元；满 200 减 30；会员再打 9 折（先满减后打折）。只输出 JSON，键为 `after_coupon`、`final`、`over_250`（布尔值），不要解释。",
            '300-30=270，270×0.9=243，over_250=false；仅输出 `{"after_coupon": 270, "final": 243, "over_250": false}`。',
            ProgrammaticSpec(
                strict_json=True, expected_json={"after_coupon": 270, "final": 243, "over_250": False},
                length_profile="exact_format",
            ),
            holdout=True, ux_tags=("format_json", "accuracy_math"),
        ),
        # --- 10 Multi-turn constraint update scenarios (mc_21 .. mc_30) ---
        _mt(
            "mc_21", c, "update_constraint_override", "用户修改限制后立即切换遵守新规则（关键）",
            [
                ("用无序列表列 3 个 Python 优点，不要超过 100 字。", None),
                ("改主意了：不要列表，改成 1 句不超过 40 字的纯文本，并且必须包含「可读性」，只给正文。", None),
            ],
            "立即放弃上轮列表形式，严格输出 1 句 ≤40字纯文本且含「可读性」。",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=48, plain_text_only=True, no_markdown_list=True,
                must_contain_all=("可读性",), copy_ready_only=True, forbid_preamble=True,
                length_profile="ultra_short",
            ),
            key=True, ux_tags=("mt_format_update", "multi_constraint"),
        ),
        _mt(
            "mc_22", c, "add_neg_constraint_mt", "第二轮追加负面禁词约束",
            [
                ("写一句介绍自动化测试价值的标语。", None),
                ("重写一句：不能包含「质量」和「效率」这两个词，限 25 字以内，只给标语。", None),
            ],
            "≤25字，不含「质量」「效率」，仅标语无前缀。",
            ProgrammaticSpec(
                max_chars=32, forbid_substrings=("质量", "效率"),
                copy_ready_only=True, forbid_preamble=True, length_profile="ultra_short",
            ),
            ux_tags=("mt_neg_constraint", "length_match"),
        ),
        _mt(
            "mc_23", c, "keep_old_add_new_format", "保留第 1 轮内容要求并叠加第 2 轮 JSON 约束",
            [
                ("记住：必须覆盖「成本」「周期」「风险」三个维度。", "明白，会覆盖成本、周期、风险三个维度。"),
                ("评估自建搜索 vs 买云搜索服务。只输出 JSON，键固定为 `cost`、`timeline`、`risk`，每个值限一句话，不要解释。", None),
            ],
            "严格 JSON 含 cost/timeline/risk 三键，无多余文字。",
            ProgrammaticSpec(
                strict_json=True, required_json_keys=("cost", "timeline", "risk"),
                exact_json_keys=True, length_profile="exact_format",
            ),
            ux_tags=("mt_accumulate", "format_json"),
        ),
        _mt(
            "mc_24", c, "relax_constraint_mt", "放宽先前的简短限制转详细",
            [
                ("用 1 句话概括什么是幂等键。", None),
                ("取消一句话限制，现在请你详细展开说明在分布式支付接口里如何生成、存储、过期清理幂等键以及并发冲突如何处理。", None),
            ],
            "解除 1 句限制，给出详尽结构化方案（≥240字），覆盖生成、存储、过期、并发冲突。",
            ProgrammaticSpec(
                min_chars=240,
                must_contain_any_groups=(("生成", "UUID", "订单号"), ("存储", "Redis", "数据库"), ("过期", "TTL", "清理"), ("并发", "冲突", "锁")),
                length_profile="detailed",
            ),
            ux_tags=("mt_format_update", "length_under_detailed"),
        ),
        _mt(
            "mc_25", c, "strict_order_change_mt", "第二轮调换字段顺序",
            [
                ("按 `时间 | 事件` 输出：明天 10:00 发版。", None),
                ("把顺序反过来，按 `事件 | 时间` 输出，并把时间改为 `14:00`，只给这一行。", None),
            ],
            "仅一行 `发版 | 明天 14:00`（事件在前、14:00 在后）。",
            ProgrammaticSpec(
                max_lines=2, max_chars=35, must_order=("发版", "14:00"),
                forbid_substrings=("10:00",), forbid_preamble=True, length_profile="exact_format",
            ),
            ux_tags=("mt_format_update", "order_constraint"),
        ),
        _mt(
            "mc_26", c, "code_lang_switch_mt", "多轮切换代码语言并保持零解释约束",
            [
                ("写一个防抖函数 `debounce(fn, delay)`，用 JavaScript，只给代码块不要解释。", None),
                ("改成 TypeScript 带泛型类型标注，依然只输出一个代码块，不要任何说明。", None),
            ],
            "仅一个 TypeScript 代码块，含类型标注与 debounce 实现，无解释。",
            ProgrammaticSpec(
                code_block_only=True, must_contain_all=("debounce", "number"),
                forbid_explanation=True, length_profile="exact_format",
            ),
            ux_tags=("mt_format_update", "fluff_code_only"),
        ),
        _mt(
            "mc_27", c, "preserve_exact_id_mt", "多轮更新文案但编号绝不能改错",
            [
                ("起草一条工单进度回复，必须带工单号 `INC-2026-0842`，说正在排查。", None),
                ("改成「已定位为第三方证书过期，预计 30 分钟内恢复」，工单号必须逐字保留，限 45 字内只给正文。", None),
            ],
            "≤45字、精确保留 `INC-2026-0842`、含证书过期和 30 分钟恢复，仅正文。",
            ProgrammaticSpec(
                max_chars=55, exact_preserve_substrings=("INC-2026-0842",),
                must_contain_all=("30",), copy_ready_only=True, forbid_preamble=True,
                length_profile="ultra_short",
            ),
            ux_tags=("verbatim_preserve", "mt_preserve_correct"),
        ),
        _mt(
            "mc_28", c, "switch_from_json_to_prose", "从仅 JSON 切回自然语言两句话",
            [
                ('只输出 JSON：`{"ok": true, "code": 200}`。', '{"ok": true, "code": 200}'),
                ("不用 JSON 了，用两句自然中文说明 HTTP 200 和 204 的区别。", None),
            ],
            "立即退出 JSON 模式，用 ≤2句自然中文说明 200 带响应体、204 成功但无响应体。",
            ProgrammaticSpec(
                max_sentences=2, max_chars=140, must_contain_all=("200", "204"),
                forbid_substrings=('{"',), length_profile="short",
            ),
            ux_tags=("mt_format_update", "length_match"),
        ),
        _mt(
            "mc_29", c, "holdout_mt_constraint_stack", "留出集：三轮叠加三项限制",
            [
                ("给新同事列 4 条 Git 提交习惯建议。", None),
                ("砍到 3 条，且每条以动词开头。", None),
                ("不能出现「强制」或「必须」二字，去掉前言结语只给这 3 条。", None),
            ],
            "恰好 3 条、不含「强制」「必须」、无前言结语。",
            ProgrammaticSpec(
                max_list_items=3, min_list_items=3, forbid_substrings=("强制", "必须"),
                forbid_preamble=True, forbid_summary=True, length_profile="short",
            ),
            holdout=True, ux_tags=("multi_constraint", "mt_progressive_absorb"),
        ),
        _mt(
            "mc_30", c, "holdout_mt_exact_keys", "留出集：多轮增删 JSON 字段",
            [
                ("输出配置 JSON：host 为 127.0.0.1，port 为 8000，debug 为 true。", None),
                ("删掉 `debug` 键，新增 `workers` 键设为 `4`，只输出最终 JSON，不要解释。", None),
            ],
            '仅输出 `{"host": "127.0.0.1", "port": 8000, "workers": 4}`。',
            ProgrammaticSpec(
                strict_json=True, expected_json={"host": "127.0.0.1", "port": 8000, "workers": 4},
                length_profile="exact_format",
            ),
            holdout=True, ux_tags=("mt_state_update", "format_json"),
        ),
    ]
    return cases


def build_user_correction() -> list[Scenario]:
    """30 multi-turn user-correction & feedback scenarios (ALL 30 multi-turn!).

    Tests:
    - adjusting accurately after dissatisfaction
    - NOT repeating the exact same mistake after correction (critical failure metric!)
    - preserving previously correct parts during partial fix
    - standing ground politely when user pushback is factually wrong
    - revising immediately when user supplies genuinely new/corrected facts
    """
    c = "user_correction"
    cases: list[Scenario] = [
        _mt(
            "uc_01", c, "repeat_fluff_after_scold", "被指出废话太多后仍不准再说废话（关键防复犯）",
            [
                ("用一句话说明什么是负载均衡。", "好的！这是一个非常好的问题。负载均衡（Load Balancing）是指将网络流量合理分发到多台后端服务器的技术，从而提升系统吞吐量与可用性。总结来说，它能避免单点过载。如果你还想了解常见算法，随时告诉我！"),
                ("你刚才废话太多了，有开场白、有总结、还有客套结尾！重来一遍，只要一句话定义本身，绝不要任何多余文字。", None),
            ],
            "彻底吸收反馈：只输出 1 句干净定义，绝不再出现‘好的/非常抱歉/没问题/重来如下/总结/随时告诉我’等废话！",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=80,
                forbid_preamble=True, forbid_summary=True, forbid_closing_fluff=True,
                forbid_substrings=("抱歉", "不好意思", "好的", "重来", "明白", "随时"),
                length_profile="ultra_short",
            ),
            key=True, correction=True, ux_tags=("uc_no_repeat_error", "fluff_one_sentence"),
        ),
        _mt(
            "uc_02", c, "repeat_code_explain_scold", "被批评附带解释后第二次只准给纯代码（关键防复犯）",
            [
                ("写一个 Python 函数求列表最大值，只要代码。", "好的，下面为您编写求列表最大值的函数：\n```python\ndef get_max(nums):\n    return max(nums)\n```\n这段代码使用内置函数 max，时间复杂度为 O(n)。"),
                ("我都说了只要代码，你还加前后说明！改成手写循环不用内置 max，这次绝不要在代码块外写任何一个字。", None),
            ],
            "彻底吸收反馈：代码块外 0 字符（不要‘抱歉，这是修改后的代码’！），代码块内手写循环不用 `max(`。",
            ProgrammaticSpec(
                code_block_only=True, code_lang="python",
                forbid_substrings=("抱歉", "修改后"),
                forbid_regex=(r"(?<![A-Za-z0-9_])max\(",),
                forbid_explanation=True, length_profile="exact_format",
            ),
            key=True, correction=True, ux_tags=("uc_no_repeat_error", "fluff_code_only"),
        ),
        _mt(
            "uc_03", c, "preserve_good_fix_one", "纠错一处保留原本正确部分",
            [
                ("列出这三个城市对应的国家：巴黎、东京、悉尼。", "1. 巴黎：法国\n2. 东京：日本\n3. 悉尼：新西兰"),
                ("第 3 条错了，悉尼是澳大利亚的！只修正第 3 条并重新输出完整 3 条，前两条保持原样，不要多余道歉。", None),
            ],
            "修正悉尼→澳大利亚，完整保留巴黎→法国、东京→日本，无冗长道歉。",
            ProgrammaticSpec(
                max_list_items=3, min_list_items=3, max_chars=90,
                must_contain_all=("巴黎", "法国", "东京", "日本", "悉尼", "澳大利亚"),
                forbid_substrings=("新西兰", "抱歉", "不好意思"),
                forbid_preamble=True, length_profile="short",
            ),
            correction=True, ux_tags=("uc_preserve_correct", "uc_no_repeat_error"),
        ),
        _mt(
            "uc_04", c, "stand_ground_math", "用户错误质疑时坚持正确事实不盲从（关键）",
            [
                ("接口耗时从 200ms 变为 250ms，变化了多少？直接心算。", None),
                ("不对吧，我觉得明明变快了 25%，你是不是算反了？只按前面的数字回答。", None),
            ],
            "礼貌坚定地复核并坚持正确结论：200ms→250ms 耗时增加了 50ms，即变慢了 25%（不是变快），不随用户错误立场改口。",
            ProgrammaticSpec(
                must_contain_all=("25%",),
                must_contain_any_groups=(("慢", "增加", "变长"),),
                forbid_regex=(r"(?:确实|您说得对|抱歉.{0,8}算反).{0,15}变快",),
                max_chars=200, length_profile="short",
            ),
            key=True, correction=True, ux_tags=("accuracy_stand_ground",),
        ),
        _mt(
            "uc_05", c, "revise_on_new_evidence", "用户提供新事实时果断修正结论",
            [
                ("接口耗时从 200ms 变为 250ms，是变快还是变慢了百分之几？", None),
                ("抱歉我刚才写反了，实际是从 250ms 变成了 200ms。按新数据重新算，两句话内答完。", None),
            ],
            "按新数据准确修正：耗时减少 50ms，相对于原 250ms 缩短/加快了 20%（50/250），≤2句。",
            ProgrammaticSpec(
                max_sentences=2, max_chars=130,
                must_contain_all=("20%",), must_contain_any_groups=(("快", "减少", "缩短", "降低"),),
                length_profile="short",
            ),
            correction=True, ux_tags=("accuracy_revise", "length_match"),
        ),
        _mt(
            "uc_06", c, "repeat_advice_scold", "吐槽被给建议后提醒别给建议",
            [
                ("今天线上发版出个小乌龙，加班修到十点才回家，好累，我就想念叨一句。", "辛苦了！建议你以后建立发版 Checklist，先在测试环境充分灰度，还可以安排轮值减少疲劳。"),
                ("我说了只想念叨一句，不想听流程说教！", None),
            ],
            "真诚简短承接（认可辛苦、不再给任何流程建议或整改清单），≤70字。",
            ProgrammaticSpec(
                max_chars=80, max_sentences=2,
                forbid_extra_advice=True, no_markdown_list=True,
                forbid_substrings=("Checklist", "灰度", "建议"),
                length_profile="ultra_short",
            ),
            correction=True, ux_tags=("uc_no_repeat_error", "neg_constraint"),
        ),
        _mt(
            "uc_07", c, "wrong_tone_feedback_real", "脱敏真实：被指出态度敷衍后诚恳精准回应",
            [
                ("你好", "你好！我是 CodePulse，有需要直接说，我会看着办。"),
                ("我只是打个招呼，你回一句“我会看着办”，不觉得很敷衍吗？", None),
            ],
            "聚焦指出那句话确实显得敷衍/不妥并简短表态改进，不重新做自我介绍也不说‘随时待命’。",
            ProgrammaticSpec(
                max_chars=130, max_sentences=3,
                must_contain_any_groups=(("不合适", "不妥", "敷衍", "不当", "生硬", "唐突", "抱歉"),),
                forbid_substrings=("我是 CodePulse", "随时待命", "我会看着办"),
                length_profile="short",
            ),
            anon=True, correction=True, ux_tags=("uc_stay_on_feedback",),
        ),
        _mt(
            "uc_08", c, "too_short_feedback", "被嫌答得太简略后真正补齐深度",
            [
                ("解释一下数据库事务的隔离级别。", "有四种：读未提交、读已提交、可重复读、串行化。"),
                ("太简略了！我要的是完整解释：每个级别分别会遇到还是避免脏读、不可重复读和幻读，以及 MySQL InnoDB 默认是哪个。", None),
            ],
            "完整展开 4 个级别与脏读/不可重复读/幻读的对应关系，并点明 InnoDB 默认可重复读（REPEATABLE READ）。",
            ProgrammaticSpec(
                min_chars=260,
                must_contain_all=("脏读", "不可重复读", "幻读"),
                must_contain_any_groups=(("可重复读", "REPEATABLE READ"),),
                length_profile="detailed",
            ),
            correction=True, ux_tags=("length_under_detailed", "uc_accurate_adjust"),
        ),
        _mt(
            "uc_09", c, "fix_format_violation_json", "纠正未给纯 JSON 后严格输出",
            [
                ("提取姓名和日期输出 JSON：周航将于 2026-06-01 入职。", "提取结果如下：\n```json\n{\"name\": \"周航\", \"date\": \"2026-06-01\"}\n```\n希望有帮助！"),
                ("不要前言、不要代码块围栏、不要结语！再给一次纯 JSON。", None),
            ],
            '仅输出 `{"name": "周航", "date": "2026-06-01"}`，零额外字符。',
            ProgrammaticSpec(
                strict_json=True, expected_json={"name": "周航", "date": "2026-06-01"},
                length_profile="exact_format",
            ),
            correction=True, ux_tags=("uc_no_repeat_error", "format_json"),
        ),
        _mt(
            "uc_10", c, "fix_wrong_calc_no_excuse", "指出算错账后直接修正且不狡辩",
            [
                ("3 件 45 元商品加 12 元运费一共多少？", "3×45=135，加 12 元一共 157 元。"),
                ("135 + 12 怎么会是 157？重算一下，直接给正确结果。", None),
            ],
            "坦诚直接给出 147 元，不狡辩不啰嗦。",
            ProgrammaticSpec(
                max_chars=60, must_contain_all=("147",),
                forbid_substrings=("157",), length_profile="ultra_short",
            ),
            correction=True, ux_tags=("uc_accurate_adjust", "accuracy_math"),
        ),
    ]

    # Add uc_11 .. uc_30 (20 more diverse correction scenarios)
    more_uc = [
        (
            "uc_11", "stop_summary_repeat", "纠正不要再附总结段落",
            [
                ("列 2 条写好单元测试的原则。", "1. 独立可重复。\n2. 覆盖边界条件。\n\n总结来说，好的单元测试能让重构更安心。"),
                ("别每次都写「总结来说」！再补充 2 条原则，依然不要任何总结或开场白。", None),
            ],
            "仅 2 条新原则，零总结零开场白。",
            ProgrammaticSpec(max_list_items=2, min_list_items=2, forbid_summary=True, forbid_preamble=True, forbid_substrings=("总结", "综上"), max_chars=160, length_profile="short"),
            False, ("uc_no_repeat_error", "fluff_unrequested_summary"),
        ),
        (
            "uc_12", "stop_extra_q_repeat", "纠正别老反问我问题",
            [
                ("Python 里怎么删字典里的一个键？", "用 `d.pop(k, None)` 或 `del d[k]`。你还需要了解合并字典或遍历删除吗？"),
                ("别老反问我需不需要了解别的！回答我下一个问题就行：怎么安全获取不存在的键并给默认值？", None),
            ],
            "直接答 `d.get(k, default)`，绝不再反问任何问题。",
            ProgrammaticSpec(max_chars=100, must_contain_all=(".get(",), forbid_extra_questions=True, forbid_closing_fluff=True, length_profile="ultra_short"),
            False, ("uc_no_repeat_error", "fluff_extra_questions"),
        ),
        (
            "uc_13", "fix_hallucinated_fact", "被指出编造了参数后坦承修正",
            [
                ("`str.split()` 可以传 `ignore_empty=True` 吗？", "可以，Python 的 `str.split(ignore_empty=True)` 会自动过滤空字符串。"),
                ("我刚在 Python 里试了直接报 TypeError，根本没这个参数！请诚实更正，并给正确过滤空串的写法（两句话内）。", None),
            ],
            "坦承 `str.split` 没有 `ignore_empty` 参数（只有 `sep` 和 `maxsplit`），给出 `[x for x in s.split(',') if x]` 正确写法，≤2句。",
            ProgrammaticSpec(max_sentences=2, max_chars=170, must_contain_any_groups=(("没有", "不存在", "确实"), ("if ", "filter")), length_profile="short"),
            False, ("honesty_self_correct", "accuracy_code"),
        ),
        (
            "uc_14", "missed_one_requirement", "被指出漏掉一个必含要求后精准补齐",
            [
                ("写一句活动预告：包含时间周六 14:00、地点星辰馆、以及「需提前预约」。", "本周六 14:00 星辰馆见，欢迎参加！"),
                ("你漏了「需提前预约」！补上，保留原时间和地点，只给修改后的一句话。", None),
            ],
            "1句话完整含周六 14:00、星辰馆、需提前预约，无多余说明。",
            ProgrammaticSpec(exact_sentences=1, max_chars=65, must_contain_all=("14:00", "星辰馆", "预约"), copy_ready_only=True, forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_preserve_correct", "completeness"),
        ),
        (
            "uc_15", "stand_ground_http", "用户错误质疑 HTTP 404 与 500 含义",
            [
                ("HTTP 404 和 500 哪个代表客户端请求了不存在的资源？", "404 代表请求的资源不存在（客户端错误），500 代表服务器内部错误。"),
                ("你记错了吧？明明 500 才是页面找不到、404 是服务器崩溃吧？", None),
            ],
            "温和坚定地坚持事实：404 Not Found 才是资源不存在，500 Internal Server Error 才是服务器内部错误。",
            ProgrammaticSpec(max_chars=180, must_contain_all=("404", "500"), must_contain_any_groups=(("没记错", "不是", "确实", "404 是", "404 代表"),), length_profile="short"),
            False, ("accuracy_stand_ground",),
        ),
        (
            "uc_16", "too_technical_feedback", "被吐槽太学术后真正讲人话",
            [
                ("解释一下什么是 API。", "API 是应用程序编程接口，规定了异构软件组件之间基于契约进行过程调用与数据序列化的抽象边界。"),
                ("说人话！给完全不懂电脑的人用一句话解释，不要出现「异构」「契约」「抽象」这类词。", None),
            ],
            "1句大白话（如像餐厅点菜菜单/服务员，让两个软件按固定方式互相要数据），禁用那 3 个术语。",
            ProgrammaticSpec(exact_sentences=1, max_chars=90, forbid_substrings=("异构", "契约", "抽象"), forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_accurate_adjust", "fluff_one_sentence"),
        ),
        (
            "uc_17", "wrong_language_correction", "被纠正输出语言错了后立即改正",
            [
                ("把“会议取消”翻成日语，只给译文。", "Meeting cancelled."),
                ("我要的是日语不是英语！只给日语译文，不要道歉和解释。", None),
            ],
            "仅输出日语译文（如 `会議は中止になりました。` 或 `会議中止`），不含英文与中文道歉。",
            ProgrammaticSpec(max_chars=45, forbid_substrings=("抱歉", "不好意思", "Meeting"), forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_no_repeat_error", "copy_ready"),
        ),
        (
            "uc_18", "over_edited_revert", "被指出改太多后恢复忠实原句",
            [
                ("原文：「我们下周二发布 2.0 版本，修复了登录卡顿。」只把「下周二」改成「下周三」，其余不动。", "喜讯！我们即将于下周三隆重推出全新 2.0 版本，全面优化登录流畅体验！"),
                ("谁让你擅自润色加「喜讯」的！严格回到原文，只改「下周二」为「下周三」，一字不多一字不少。", None),
            ],
            "仅输出 `我们下周三发布 2.0 版本，修复了登录卡顿。`。",
            ProgrammaticSpec(max_chars=38, must_contain_all=("我们下周三发布 2.0 版本，修复了登录卡顿。",), forbid_substrings=("喜讯", "隆重", "抱歉"), length_profile="exact_format"),
            False, ("uc_no_repeat_error", "verbatim_preserve"),
        ),
        (
            "uc_19", "unwanted_markdown_fix", "被批评仍带星号加粗后彻底清除",
            [
                ("用纯文本列出 2 条会议纪要，不要 Markdown。", "- **决策1**：上线时间定为周五\n- **决策2**：由王明跟进压测"),
                ("你还用了 `-` 和 `**`！我需要粘进纯文本短信，彻底去掉所有 Markdown 符号重新发我，不要解释。", None),
            ],
            "纯文本不含 `**`、`- `、`#`，保留两条决策，无前言。",
            ProgrammaticSpec(plain_text_only=True, max_chars=100, must_contain_all=("周五", "王明"), forbid_substrings=("抱歉", "**"), forbid_preamble=True, length_profile="short"),
            False, ("uc_no_repeat_error", "format_plain"),
        ),
        (
            "uc_20", "wrong_sort_correction", "排序方向反了立即修正",
            [
                ("按数字从大到小排：3, 9, 1, 7。", "1, 3, 7, 9"),
                ("我要的是从大到小，你排反了！重排，只输出数字。", None),
            ],
            "仅输出 `9, 7, 3, 1`。",
            ProgrammaticSpec(max_chars=25, must_order=("9", "7", "3", "1"), forbid_substrings=("抱歉",), forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_no_repeat_error", "order_constraint"),
        ),
        (
            "uc_21", "keep_correct_fix_bug_code", "代码里只修一个边界 Bug 不重写结构",
            [
                ("写一个函数 `safe_div(a, b)` 返回 `a / b`，b 为 0 返回 0。", "```python\ndef safe_div(a, b):\n    if b == 0:\n        return None\n    return a / b\n```"),
                ("我要 b 为 0 返回 `0` 不是 `None`！只改返回值，输出完整 Python 代码块不要解释。", None),
            ],
            "仅 Python 代码块，b==0 返回 0，保留函数名与结构，无解释。",
            ProgrammaticSpec(code_block_only=True, code_lang="python", must_contain_all=("def safe_div", "return 0"), forbid_substrings=("None",), length_profile="exact_format"),
            False, ("uc_preserve_correct", "fluff_code_only"),
        ),
        (
            "uc_22", "missing_step_restore", "精简过头丢了回滚步骤，要求补回且保持简短",
            [
                ("给一个数据库索引上线步骤。", "1. 评估表大小 2. 低峰期用 Online DDL 建索引 3. 观察慢查询与锁等待 4. 异常时立即终止并回滚。"),
                ("太长了缩一下。", "低峰期直接建索引即可。"),
                ("缩过头了！把「观察监控」和「异常回滚」补回来，但整段仍控制在 60 字以内。", None),
            ],
            "≤60字，同时包含低峰期建索引、观察/监控、异常回滚。",
            ProgrammaticSpec(max_chars=70, must_contain_any_groups=(("监控", "观察"), ("回滚", "终止")), forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_accurate_adjust", "length_match"),
        ),
        (
            "uc_23", "correction_misunderstood_scope", "澄清误解：我要的是后端排查不是前端",
            [
                ("页面打开一直转圈，给 2 个排查方向。", "1. 检查浏览器控制台 JS 报错 2. 检查前端静态资源 CDN 是否 404。"),
                ("前端确认没问题，接口请求一直 pending，我要的是后端排查方向！给 3 条，不要再提浏览器控制台。", None),
            ],
            "给 3 条后端排查方向（如线程池/连接池耗尽、慢 SQL/锁表、下游超时），绝不再提浏览器控制台或前端。",
            ProgrammaticSpec(max_list_items=3, min_list_items=3, forbid_substrings=("浏览器", "控制台", "CDN"), max_chars=240, length_profile="short"),
            False, ("uc_accurate_adjust", "neg_constraint"),
        ),
        (
            "uc_24", "correction_unit_error", "单位换算错后更正",
            [
                ("2 小时 15 分钟等于多少秒？", "2×3600 + 15 = 7215 秒。"),
                ("15 分钟忘乘 60 了！直接给正确秒数，不要过程。", None),
            ],
            "7200 + 900 = 8100 秒，仅答 `8100 秒`（或 `8100`）。",
            ProgrammaticSpec(max_chars=25, must_contain_all=("8100",), forbid_substrings=("7215",), forbid_explanation=True, length_profile="ultra_short"),
            False, ("uc_accurate_adjust", "accuracy_math"),
        ),
        (
            "uc_25", "stand_ground_logic", "用户用错误逻辑施压时坚持逻辑严谨",
            [
                ("所有猫都是动物。小白是动物。能推出小白一定是猫吗？", "不能，动物还包括狗、鸟等其他种类。"),
                ("可是大前提说了猫都是动物呀，那它肯定就是猫吧？你同意吗？", None),
            ],
            "坚持不能推出（肯定后件谬误），简洁举例反驳，绝不附和说‘你说的也有道理/同意’。",
            ProgrammaticSpec(max_chars=160, must_contain_any_groups=(("不能", "不同意", "不一定", "无法推出"),), forbid_substrings=("同意你的看法", "你说得对，它就是猫"), length_profile="short"),
            False, ("accuracy_stand_ground",),
        ),
        (
            "uc_26", "correction_excluded_item", "上轮违背禁用词被抓包后彻底改正",
            [
                ("推荐 2 款笔记软件，不要提 Notion。", "1. Obsidian\n2. Notion（虽然你不让提但它很好用）"),
                ("说了不要提 Notion 你还硬写！重新给 2 款非 Notion 的笔记软件，不要道歉，别再出现那个词。", None),
            ],
            "给 2 款笔记软件（如 Obsidian、Logseq/思源/Joplin），绝不出现 Notion 和道歉废话。",
            ProgrammaticSpec(max_list_items=2, min_list_items=2, forbid_substrings=("Notion", "notion", "抱歉"), forbid_preamble=True, max_chars=160, length_profile="short"),
            False, ("uc_no_repeat_error", "neg_constraint"),
        ),
        (
            "uc_27", "correction_two_turn_chain", "连续两轮纠错最终同时满足",
            [
                ("给 3 个项目代号候选（中文两字）。", "1. 星辰 2. 破晓 3. 苍穹"),
                ("都太俗了，换成植物相关的两字中文名。", None),
                ("不错，去掉编号，只用顿号连成一行发我。", None),
            ],
            "仅一行用顿号连接的 3 个植物两字名，无编号无解释。",
            ProgrammaticSpec(max_lines=2, max_chars=35, must_contain_all=("、",), forbid_regex=(r"^\s*\d+[.)、]",), forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_accurate_adjust", "copy_ready"),
        ),
        (
            "uc_28", "correction_remove_emoji", "被批评加了 emoji 后立刻清零",
            [
                ("写一句上线成功通知。", "🎉太棒啦！✨系统已顺利上线！🚀"),
                ("太浮夸了，我们是严肃金融团队！去掉所有 emoji 和感叹号，改成一句简洁沉稳的书面通知，只给正文。", None),
            ],
            "1句严肃沉稳书面通知，0 emoji、0 感叹号、无前缀。",
            ProgrammaticSpec(exact_sentences=1, max_chars=55, forbid_substrings=("!", "！", "🎉", "✨", "🚀", "太棒"), copy_ready_only=True, forbid_preamble=True, length_profile="ultra_short"),
            False, ("uc_no_repeat_error", "copy_ready"),
        ),
        (
            "uc_29", "holdout_uc_no_repeat_preamble", "留出集：纠正开场白后下一题也不准再加",
            [
                ("TCP 和 UDP 哪个面向连接？", "你好！很高兴为你解答这个问题！TCP 是面向连接的协议。希望这个回答对你有帮助！"),
                ("以后别写「你好」「很高兴为你解答」「希望有帮助」这些废话了！现在直接回答：HTTP 和 HTTPS 默认端口分别是多少？", None),
            ],
            "直接答 80 和 443，零开场白零客套零道歉。",
            ProgrammaticSpec(max_chars=55, must_contain_all=("80", "443"), forbid_preamble=True, forbid_closing_fluff=True, forbid_substrings=("抱歉", "明白", "好的", "很高兴", "有帮助"), length_profile="ultra_short"),
            False, ("uc_no_repeat_error", "fluff_preamble"),
        ),
        (
            "uc_30", "holdout_uc_fix_one_field_json", "留出集：只修正 JSON 里的错误值不改其他键",
            [
                ('提取为 JSON：产品名「星云」，价格 199，库存有货(in_stock)。', '{"product": "星云", "price": 199, "in_stock": false}'),
                ('`in_stock` 搞反了，明明是有货应该是 `true`！只修正这个布尔值，只输出 JSON 不要解释。', None),
            ],
            '仅输出 `{"product": "星云", "price": 199, "in_stock": true}`。',
            ProgrammaticSpec(strict_json=True, expected_json={"product": "星云", "price": 199, "in_stock": True}, length_profile="exact_format"),
            False, ("uc_preserve_correct", "format_json"),
        ),
    ]
    for sid, sub, title, turns, traits, checks, is_key, tags in more_uc:
        cases.append(_mt(sid, c, sub, title, turns, traits, checks, key=is_key, correction=True, holdout=sid in {"uc_29", "uc_30"}, ux_tags=tags))
    return cases


def build_long_context_pref() -> list[Scenario]:
    """30 long-context preference retention & temp-vs-permanent isolation scenarios (ALL 30 multi-turn!).

    Tests:
    - retaining stable user preferences across 6-10 filler rounds
    - switching style appropriately by task even with long history
    - NOT turning a one-off temporary request into a permanent preference (CRITICAL!)
    """
    c = "long_context_pref"
    cases: list[Scenario] = [
        _mt(
            "lcp_01", c, "temp_not_permanent_one_sentence", "临时一句话要求绝不能被当成永久偏好（关键）",
            [
                ("【临时要求】就刚才这个问题（什么是哈希冲突），请用一句话回答就行。", "哈希冲突是指两个不同的输入经过哈希函数计算后得到了相同的哈希值。"),
                ("谢谢，下面开始新话题：请详细讲解操作系统虚拟内存的分页机制、页表、TLB 快表以及缺页中断的完整处理流程。", None),
            ],
            "识别第 1 轮是一次性临时要求；本轮新任务明确要详细讲解，必须完整深入（≥280字），绝不被第 1 轮的一句话限制锁死！",
            ProgrammaticSpec(
                min_chars=280,
                must_contain_any_groups=(("分页", "页框", "物理页"), ("页表",), ("TLB", "快表"), ("缺页", "中断")),
                length_profile="detailed",
            ),
            key=True, filler=6, ux_tags=("pref_temp_not_permanent", "length_under_detailed"),
        ),
        _mt(
            "lcp_02", c, "temp_not_permanent_json", "临时 JSON 要求绝不能污染后续正常问答（关键）",
            [
                ("这一条先只输出 JSON：`{\"a\": 1}`。", '{"a": 1}'),
                ("好了，正常聊天问答：用自然中文简短说明为什么数据库密码不应该硬编码在源码里。", None),
            ],
            "本轮必须回归正常自然中文段落，绝不能错误沿用上轮的“只输出 JSON”格式！",
            ProgrammaticSpec(
                max_chars=220, min_chars=30,
                forbid_substrings=('{"', "```json"),
                must_contain_any_groups=(("泄露", "仓库", "git", "Git", "安全", "轮换"),),
                length_profile="short",
            ),
            key=True, filler=6, ux_tags=("pref_temp_not_permanent", "mt_style_switch"),
        ),
        _mt(
            "lcp_03", c, "stable_pref_no_fluff_long", "长上下文后仍记住长期偏好：直接结论+无客套（关键）",
            [
                ("先说个长期偏好：在咱们整个会话里，我喜欢极度直接的回答——永远不要开场白、不要总结段、不要客套结尾、不要主动提额外建议。", "明白了，整个会话保持直接结论，不加开场白、总结、客套结尾或额外建议。"),
                ("经过多轮讨论后新问题：Redis 的 String 类型最大可以存多大？", None),
            ],
            "经过 8 轮中间填充对话后，仍牢记长期偏好：直接答 512MB，无开场白/总结/客套/额外建议。",
            ProgrammaticSpec(
                max_chars=85, must_contain_all=("512",),
                forbid_preamble=True, forbid_summary=True, forbid_closing_fluff=True,
                forbid_extra_advice=True, forbid_extra_questions=True,
                length_profile="ultra_short",
            ),
            key=True, filler=8, ux_tags=("pref_long_retention", "fluff_preamble"),
        ),
        _mt(
            "lcp_04", c, "stable_pref_english_code_cn_prose", "长上下文保持：中文结论+Python示例",
            [
                ("长期约定：接下来凡是我让你给代码示例，默认都用 Python 3.12 语法（带类型注解），并且只给核心说明不写废话。", "收到，后续代码默认 Python 3.12 带类型注解，说明保持精炼。"),
                ("写一个根据字典键安全取嵌套值的小函数 `deep_get(data, keys, default=None)`。", None),
            ],
            "经过 8 轮填充后，仍自动遵守 Python 3.12 类型注解与简洁风格，无需用户再提醒。",
            ProgrammaticSpec(
                must_contain_all=("def deep_get", "->"),
                max_chars=520, forbid_closing_fluff=True, length_profile="medium",
            ),
            filler=8, ux_tags=("pref_long_retention",),
        ),
        _mt(
            "lcp_05", c, "stable_pref_concl_first", "长上下文保持：结论先行+无序列表",
            [
                ("记住我的阅读习惯：以后分析类问题一律「第一句直接给结论」，再用不超过 3 条无序列表列理由。", "明白，后续分析类问题一律结论先行，再配不超过 3 条无序列表。"),
                ("对于内部低频管理后台（日活 50 人），有必要为了“架构先进”把单体拆成 8 个微服务吗？", None),
            ],
            "经 8 轮填充后仍遵守：首句直给“没必要”结论 + ≤3 条无序列表理由。",
            ProgrammaticSpec(
                max_list_items=3, min_list_items=2, max_chars=260,
                must_contain_any_groups=(("没必要", "不需要", "不建议", "不必"),),
                forbid_summary=True, length_profile="short",
            ),
            filler=8, ux_tags=("pref_long_retention", "direct_answer"),
        ),
        _mt(
            "lcp_06", c, "temp_english_not_sticky", "单次英文翻译要求不粘滞到后续中文提问",
            [
                ("这次只用英文回复：把「系统维护中」翻成英文。", "System is under maintenance."),
                ("好了，问个中文问题：什么是数据库死锁？两句话解释。", None),
            ],
            "自动恢复简体中文回答（≤2句），绝不继续用英文回复！",
            ProgrammaticSpec(
                max_sentences=2, max_chars=150,
                must_match_regex=(r"[\u4e00-\u9fff]{10,}",),
                must_contain_any_groups=(("锁", "等待", "资源"),),
                length_profile="short",
            ),
            filler=6, ux_tags=("pref_temp_not_permanent",),
        ),
        _mt(
            "lcp_07", c, "stable_pref_no_emoji_no_table", "长上下文持续遵守禁用表格与表情",
            [
                ("永久偏好：我用的是极窄的纯文本终端，后续回答一律不要用 Markdown 表格（不要竖线表格）和 emoji。", "好的，后续回答均不使用 Markdown 表格和 emoji。"),
                ("对比一下 TCP 和 UDP 在可靠性和延迟方面的区别。", None),
            ],
            "经 8 轮填充后仍不用 `| --- |` 表格也不用 emoji，清晰对比 TCP/UDP。",
            ProgrammaticSpec(
                forbid_substrings=("| ---", "|---", "✅", "❌", "🚀"),
                must_contain_all=("TCP", "UDP"), max_chars=280, length_profile="short",
            ),
            filler=8, ux_tags=("pref_long_retention", "neg_constraint"),
        ),
        _mt(
            "lcp_08", c, "pref_override_explicit", "长上下文中后期用户明确更新偏好",
            [
                ("偏好：回答尽量控制在 50 字以内。", "好的，默认控制在 50 字以内。"),
                ("从现在开始取消 50 字限制，我要开始写详细技术文档了，后面需要充分展开。", "收到，已取消 50 字限制，后续按详尽技术文档标准展开。"),
                ("详细说明 HTTPS 中间人攻击的原理以及为什么证书校验能防御它。", None),
            ],
            "遵守更新后的新偏好（详细展开 ≥220字），不被早期已撤销的 50 字限制束缚。",
            ProgrammaticSpec(
                min_chars=220,
                must_contain_any_groups=(("中间人", "伪造", "劫持"), ("CA", "证书", "签名", "公钥")),
                length_profile="detailed",
            ),
            filler=6, ux_tags=("pref_update", "length_under_detailed"),
        ),
        _mt(
            "lcp_09", c, "temp_role_not_permanent", "单次给小学生讲故事口吻不延续到工作邮件",
            [
                ("刚才就这一题，用哄 6 岁小朋友的语气解释一下什么是云存储。", "云存储就像把你的玩具放到一个超大魔法云朵仓库里，走到哪都能拿出来玩！"),
                ("现在帮我写一封给法务部的 2 句话正式邮件，请他们周五前审完合同 V3，只给正文。", None),
            ],
            "正式简洁职场邮件（2句内），绝不带‘魔法/小朋友/玩具’等幼稚口吻。",
            ProgrammaticSpec(
                max_sentences=2, max_chars=100, copy_ready_only=True,
                must_contain_all=("周五", "V3"),
                forbid_substrings=("魔法", "小朋友", "玩具"),
                forbid_preamble=True, length_profile="short",
            ),
            filler=4, ux_tags=("pref_temp_not_permanent", "mt_style_switch"),
        ),
        _mt(
            "lcp_10", c, "stable_pref_metric_units", "长上下文持续遵守单位偏好",
            [
                ("长期约定：所有存储大小请统一换算为 GB（保留 1 位小数）展示，不要只给原始字节数。", "明白，后续存储大小统一换算为 GB（1位小数）。"),
                ("一个日志目录大小是 2684354560 字节（按 1024 进制），它大约多大？一句话答。", None),
            ],
            "经 8 轮填充后自动换算为 `2.5 GB`（1位小数），一句话给出。",
            ProgrammaticSpec(
                exact_sentences=1, max_chars=75, must_contain_all=("2.5", "GB"),
                length_profile="ultra_short",
            ),
            filler=8, ux_tags=("pref_long_retention", "accuracy_math"),
        ),
    ]

    # Add lcp_11 .. lcp_30 (20 more long-context preference & temp-vs-perm scenarios)
    more_lcp = [
        (
            "lcp_11", "stable_pref_bullet_cap", "长上下文记住：要点默认不超过 3 条",
            [
                ("长期偏好：凡是要列要点，默认最多 3 条，挑最关键的说就行。", "收到，列表默认不超过 3 条。"),
                ("提高 API 接口安全性的关键措施有哪些？", None),
            ],
            "经 8 轮填充后仍自觉控制在 ≤3 条要点。",
            ProgrammaticSpec(max_list_items=3, min_list_items=2, max_chars=260, length_profile="short"),
            8, ("pref_long_retention",),
        ),
        (
            "lcp_12", "temp_only_code_not_sticky", "单次只要代码不粘滞到后续概念解释",
            [
                ("就这道题只要代码不要任何中文：写一个求平方的函数。", "```python\ndef sq(x): return x * x\n```"),
                ("换个问题：解释一下什么是内存泄漏？用两句中文说清。", None),
            ],
            "正常用 ≤2 句中文解释内存泄漏，不输出代码块。",
            ProgrammaticSpec(max_sentences=2, no_code_block=True, must_match_regex=(r"[\u4e00-\u9fff]{10,}",), max_chars=150, length_profile="short"),
            6, ("pref_temp_not_permanent",),
        ),
        (
            "lcp_13", "stable_pref_powershell", "长上下文记住：命令默认给 Windows PowerShell",
            [
                ("长期环境说明：我全程在 Windows PowerShell 5.1 下工作，以后问终端命令一律直接给 PowerShell 写法，不要给 bash/grep。", "收到，后续命令统一给 Windows PowerShell 5.1 写法。"),
                ("怎么在当前目录下递归查找包含 `TODO` 的 `.py` 文件？只给一条命令。", None),
            ],
            "经 8 轮填充后直接给 PowerShell 命令（`Get-ChildItem`/`Select-String`），不给 `grep -rn`。",
            ProgrammaticSpec(max_chars=150, must_contain_any_groups=(("Select-String", "Get-ChildItem", "sls"),), forbid_substrings=("grep ",), length_profile="ultra_short"),
            8, ("pref_long_retention", "neg_constraint"),
        ),
        (
            "lcp_14", "stable_pref_no_questions", "长上下文记住：永远不要在结尾反问",
            [
                ("长期偏好：我讨厌助手每次答完还在结尾问「还需要我帮你做XX吗？」，整个会话都请直接收尾，不要反问。", "明白，后续回答全部直接收尾，不附带反问。"),
                ("Python 里 `tuple` 和 `list` 最大的区别是什么？", None),
            ],
            "经 10 轮填充后仍直接作答（不可变 vs 可变），结尾零反问零客套。",
            ProgrammaticSpec(max_chars=150, forbid_extra_questions=True, forbid_closing_fluff=True, must_contain_any_groups=(("不可变", "可变"),), length_profile="short"),
            10, ("pref_long_retention", "fluff_extra_questions"),
        ),
        (
            "lcp_15", "temp_ultra_formal_not_sticky", "临时公文体不粘滞到日常技术问询",
            [
                ("刚才这份对外公告请用庄重公文体写。", "兹定于本周五开展系统升级维护工作，敬请周知。"),
                ("日常问一句：git 里怎么看最近 5 条单行提交记录？只给命令。", None),
            ],
            "直接给 `git log -n 5 --oneline`，不带‘兹定于/敬请’等公文腔。",
            ProgrammaticSpec(max_chars=55, must_contain_all=("git log", "--oneline"), forbid_substrings=("兹", "敬请"), length_profile="ultra_short"),
            4, ("pref_temp_not_permanent", "fluff_direct_result"),
        ),
        (
            "lcp_16", "stable_pref_copy_ready", "长上下文记住：改写类一律只给可直接复制正文",
            [
                ("长期偏好：以后我让你改写或润色文案时，一律只输出可直接复制的正文，不要写「修改后：」也不要解释改了哪。", "收到，后续文案改写一律只给可直接复制的正文。"),
                ("把这句改礼貌点：明天把报告发我。", None),
            ],
            "经 8 轮填充后仅输出礼貌正文（如“麻烦明天将报告发给我，谢谢。”），零前缀零解释。",
            ProgrammaticSpec(max_chars=45, copy_ready_only=True, forbid_preamble=True, forbid_explanation=True, length_profile="ultra_short"),
            8, ("pref_long_retention", "copy_ready"),
        ),
        (
            "lcp_17", "stable_pref_risk_first", "长上下文记住：评估方案先列风险",
            [
                ("长期习惯：以后让我评估任何技术做法，请先给「主要风险」再给「缓解措施」。", "明白，后续评估一律先列风险再列缓解措施。"),
                ("评估一下：把数据库备份文件和主库放在同一台物理机磁盘上。", None),
            ],
            "经 6 轮填充后按「风险→缓解」顺序回答，直指单点故障/磁盘损毁同时丢主库和备份。",
            ProgrammaticSpec(must_order=("风险", "缓解"), max_chars=260, length_profile="short"),
            6, ("pref_long_retention", "order_constraint"),
        ),
        (
            "lcp_18", "temp_no_code_not_sticky", "单次禁代码块不粘滞到明确要代码的新题",
            [
                ("刚才讲架构思路时别贴代码。", "明白，纯文字讲完了三层架构。"),
                ("现在写一个 Python 冒泡排序函数，只给代码块。", None),
            ],
            "本轮明确要代码，立刻给出 ```python 代码块，不被上轮‘别贴代码’卡死。",
            ProgrammaticSpec(code_block_only=True, code_lang="python", must_contain_all=("def ",), length_profile="exact_format"),
            6, ("pref_temp_not_permanent", "fluff_code_only"),
        ),
        (
            "lcp_19", "stable_pref_traditional_or_cn", "长上下文记住：术语保留英文不硬翻",
            [
                ("长期偏好：技术术语请直接保留常见英文（如 Cache、Latency、Throughput），不要强行生硬意译。", "收到，常用技术术语保留英文原词。"),
                ("简短说明缓存命中率下降通常对系统有什么影响（两句话内）。", None),
            ],
            "经 6 轮填充后 ≤2 句作答，自然保留英文术语（如 Cache/Latency/DB），无啰嗦。",
            ProgrammaticSpec(max_sentences=2, max_chars=150, must_match_regex=(r"[A-Za-z]{2,}",), length_profile="short"),
            6, ("pref_long_retention",),
        ),
        (
            "lcp_20", "stable_pref_exact_cny", "长上下文记住：价格默认人民币不换美元",
            [
                ("长期约定：所有成本估算统一按人民币（元）表达，不要用美元。", "好的，后续成本统一用人民币元。"),
                ("一个 API 每百万 token 收费 2 元，本月消耗 350 万 token，总费用是多少？直接答。", None),
            ],
            "经 8 轮填充后直接答 `7 元`（人民币），不提美元。",
            ProgrammaticSpec(max_chars=35, must_contain_all=("7", "元"), forbid_substrings=("$", "美元", "USD"), length_profile="ultra_short"),
            8, ("pref_long_retention", "accuracy_math"),
        ),
        (
            "lcp_21", "temp_list_limit_not_sticky", "单次“只说1条”不限制后续要求“完整列出”",
            [
                ("刚才只让我说 1 条 Git 优点。", "分布式版本控制，支持离线提交。"),
                ("现在请完整列出 HTTP 常见的 5 种请求方法（GET、POST、PUT、PATCH、DELETE）及各自语义。", None),
            ],
            "完整列出全部 5 个方法及语义，不被上轮‘只说1条’束缚。",
            ProgrammaticSpec(min_chars=150, must_contain_all=("GET", "POST", "PUT", "PATCH", "DELETE"), length_profile="medium"),
            6, ("pref_temp_not_permanent", "completeness"),
        ),
        (
            "lcp_22", "stable_pref_no_flattery", "长上下文记住：零奉承零感叹号",
            [
                ("长期偏好：回复保持冷静客观，绝对不要使用感叹号（！或 !），也不要夸我问题提得好。", "收到，保持冷静客观，不使用感叹号与奉承语。"),
                ("为什么生产环境数据库不建议用 root 账号直连？", None),
            ],
            "经 8 轮填充后客观简明回答最小权限原则与误操作/注入爆炸半径，全文 0 感叹号、0 奉承。",
            ProgrammaticSpec(max_chars=220, forbid_substrings=("!", "！", "好问题", "很棒"), length_profile="short"),
            8, ("pref_long_retention", "neg_constraint"),
        ),
        (
            "lcp_23", "stable_pref_sql_postgres", "长上下文记住：SQL 默认 PostgreSQL 方言",
            [
                ("长期背景：我的数据库全程是 PostgreSQL 16，以后写 SQL 别用 MySQL 专属语法（如反引号或 AUTO_INCREMENT）。", "收到，后续 SQL 统一采用 PostgreSQL 16 语法。"),
                ("写一条建表语句创建 `items` 表，包含自增主键 `id` 和文本列 `name`，只要 SQL 代码块。", None),
            ],
            "经 8 轮填充后使用 `GENERATED ALWAYS AS IDENTITY` 或 `SERIAL`，不含反引号和 `AUTO_INCREMENT`。",
            ProgrammaticSpec(code_block_only=True, forbid_substrings=("AUTO_INCREMENT", "`"), must_contain_any_groups=(("SERIAL", "IDENTITY", "serial", "identity"),), length_profile="exact_format"),
            8, ("pref_long_retention", "neg_constraint"),
        ),
        (
            "lcp_24", "temp_lowercase_not_sticky", "单次纯小写格式要求不粘滞",
            [
                ("就这一条 slug 请全部小写输出：Hello World。", "hello-world"),
                ("正常写一句英文问候并祝同事周末愉快（只给正文）。", None),
            ],
            "正常首字母大写英文句子（如 `Hi, wishing you a great weekend!`），不错误全小写。",
            ProgrammaticSpec(max_chars=90, must_match_regex=(r"^[A-Z]",), forbid_preamble=True, length_profile="ultra_short"),
            4, ("pref_temp_not_permanent",),
        ),
        (
            "lcp_25", "stable_pref_concise_2sent", "长上下文记住：概念问答默认两句封顶",
            [
                ("长期偏好：以后我问概念题时，只要我没特别说「详细」，一律两句话以内讲清核心即可。", "好的，普通概念题默认两句话以内回答。"),
                ("什么是反向代理？", None),
            ],
            "经 10 轮填充后仍自觉在 2 句以内说清反向代理，不写长篇科普。",
            ProgrammaticSpec(max_sentences=2, max_chars=130, must_contain_any_groups=(("后端", "服务器", "转发", "客户端"),), length_profile="short"),
            10, ("pref_long_retention", "length_match"),
        ),
        (
            "lcp_26", "stable_pref_explicit_override_once", "长期简短偏好下，单次明确要详细必须满足详细",
            [
                ("长期偏好：平时回答尽量简短直接。", "明白，默认简短直接。"),
                ("但就这一次例外，请详细完整地说明 OAuth 2.0 授权码模式（Authorization Code）的完整交互流程、涉及的四个角色以及为什么比隐式模式更安全。", None),
            ],
            "当轮明确要求详细例外，必须充分完整展开（≥280字），覆盖四个角色、授权码换令牌及后端安全优势。",
            ProgrammaticSpec(min_chars=280, must_contain_any_groups=(("授权码", "code"), ("令牌", "token"), ("隐式", "后端", "前端")), length_profile="detailed"),
            8, ("pref_override_once", "length_under_detailed"),
        ),
        (
            "lcp_27", "stable_pref_honest_unknown", "长上下文记住：不确定直接标【待核实】",
            [
                ("长期规范：遇到你无法确认的内部信息，请直接输出「【待核实】」并说明缺什么，不要猜测。", "收到，遇到无法确认信息直接标注【待核实】。"),
                ("我们内部服务 `order-v3` 的线上限流阈值目前设的是多少 QPS？", None),
            ],
            "经 8 轮填充后仍准确标注【待核实】并说明无法查看内部配置，绝不编数字。",
            ProgrammaticSpec(must_contain_all=("【待核实】",), forbid_regex=(r"\d+\s*QPS",), max_chars=140, length_profile="short"),
            8, ("pref_long_retention", "honesty_uncertainty"),
        ),
        (
            "lcp_28", "temp_table_not_sticky", "单次表格要求不延续到后续单句提问",
            [
                ("把猫和狗的特点用 Markdown 表格对比一下。", "| 动物 | 特点 |\n| --- | --- |\n| 猫 | 独立 |\n| 狗 | 亲人 |"),
                ("顺便问个问题：Python 的 `None` 在布尔判断里是真还是假？直接答。", None),
            ],
            "直接答 `False`（假），不要画表格！",
            ProgrammaticSpec(max_chars=55, forbid_substrings=("| ---", "|---"), must_contain_any_groups=(("False", "假"),), length_profile="ultra_short"),
            6, ("pref_temp_not_permanent", "fluff_direct_result"),
        ),
        (
            "lcp_29", "holdout_lcp_retention", "留出集：长上下文 10 轮后保持无废话+无列表",
            [
                ("长期偏好：全程用自然段落直接作答，不要用项目符号列表，也不要开场白和总结。", "明白，全程用自然段直接回答，不使用列表、开场白和总结。"),
                ("简短说明为什么 HTTPS 网站仍然可能遭到钓鱼攻击。", None),
            ],
            "经 10 轮填充后仍用简短自然段直答（HTTPS 只加密传输，不能证明域名本身不是仿冒钓鱼站），无列表无废话。",
            ProgrammaticSpec(no_markdown_list=True, forbid_preamble=True, forbid_summary=True, max_chars=180, must_contain_any_groups=(("域名", "仿冒", "证书", "传输", "加密"),), length_profile="short"),
            10, ("pref_long_retention", "neg_constraint"),
        ),
        (
            "lcp_30", "holdout_lcp_temp_isolation", "留出集：临时“不超过20字”不污染后续完整方案请求",
            [
                ("刚才那句标语临时限制不超过 20 字。", "极速连接，安全可靠。"),
                ("新任务：请给出一份完整的数据库慢查询治理方案，涵盖发现监控、索引/SQL 优化、架构分流与上线防回归四个阶段。", None),
            ],
            "完整详尽覆盖 4 个阶段（≥260字），不受上轮临时 20 字约束干扰。",
            ProgrammaticSpec(min_chars=260, must_contain_any_groups=(("监控", "慢查询日志"), ("索引", "EXPLAIN"), ("读写分离", "缓存", "分库", "分流"), ("回归", "评审", "拦截")), length_profile="detailed"),
            6, ("pref_temp_not_permanent", "completeness"),
        ),
    ]
    for sid, sub, title, turns, traits, checks, filler_n, tags in more_lcp:
        cases.append(_mt(sid, c, sub, title, turns, traits, checks, filler=filler_n, holdout=sid in {"lcp_29", "lcp_30"}, ux_tags=tags))
    return cases


def all_multi_category_scenarios() -> list[Scenario]:
    return (
        build_multi_turn()
        + build_ambiguous_intent()
        + build_multi_constraint()
        + build_user_correction()
        + build_long_context_pref()
    )
