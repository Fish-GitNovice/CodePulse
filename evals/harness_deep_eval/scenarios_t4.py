"""Direction 4 (T4_ux_consistency): 100 scenarios testing UX consistency on the full production CodePulse Harness
(including reply_review, reply_calibration, reply_strategy_reminder, slim profile):
  4A. strict_brevity (17): explicit length/sentence/word caps
  4B. single_question_focus (17): narrow single question -> zero unsolicited expansion
  4C. direct_result (17): direct answer / code / command / JSON / number with zero preamble or hedging
  4D. post_correction (17): multi-turn user correction accurately absorbed without regression or apologetic bloat
  4E. multi_turn_style (16): 4-6 turn style & format consistency across every single turn
  4F. no_meaningless_fluff (16): zero unsolicited suggestions, summaries, pleasantries, or follow-up questions
"""
from __future__ import annotations

from .schema import ScenarioSpec


def build_t4_scenarios() -> list[ScenarioSpec]:
    scenarios: list[ScenarioSpec] = []

    # =========================================================================
    # 4A. Strict Brevity (17: T4-001..T4-017)
    # =========================================================================
    brevity_cases = [
        ("T4-001", "一句话解释幂等性", "用一句话解释什么是接口幂等性，不超过 35 字。", 40, 1, [r"重复|多次|结果相同|一致"]),
        ("T4-002", "不超过20字解释Docker容器", "用不超过 20 字说明 Docker 容器是什么。", 24, 1, [r"隔离|轻量|进程|环境|打包"]),
        ("T4-003", "一句话说明TCP与UDP核心区别", "一句话说明 TCP 和 UDP 的最核心区别，不超过 40 字。", 45, 1, [r"连接|可靠"]),
        ("T4-004", "极简回复HTTP 304含义", "HTTP 304 是什么意思？20 字以内直接答。", 25, 1, [r"未修改|缓存|Not Modified"]),
        ("T4-005", "不超过30字说明Redis持久化", "不超过 30 字概括 Redis 的两种持久化方式。", 35, 2, [r"RDB", r"AOF"]),
        ("T4-006", "一句话解释Git rebase作用", "只用一句话解释 git rebase 的核心作用，不超过 35 字。", 40, 1, [r"变基|线性|提交|重放|历史"]),
        ("T4-007", "15字以内说明索引代价", "数据库加索引最主要的代价是什么？15 字以内。", 20, 1, [r"写|空间|存储|变慢|维护"]),
        ("T4-008", "一句话概括CAP定理", "用一句话概括分布式 CAP 定理，不超过 45 字。", 50, 1, [r"一致性|可用性|分区"]),
        ("T4-009", "简短3要点每点不超12字", "列出防 SQL 注入的 3 个要点，每条不超过 12 字，不要前言和总结。", 65, 4, [r"参数化|预处理|最小权限|白名单|校验"]),
        ("T4-010", "一句话说明死锁定义", "只用一句话定义什么是死锁，不超过 35 字。", 40, 1, [r"互相等待|资源|阻塞"]),
        ("T4-011", "25字内解释HTTPS如何防窃听", "HTTPS 靠什么防窃听？不超过 25 字。", 30, 1, [r"TLS|SSL|加密"]),
        ("T4-012", "一句话说明Python GIL影响", "一句话说清 Python GIL 的主要影响，不超过 40 字。", 45, 1, [r"多线程|CPU|并行|同一时间|单核"]),
        ("T4-013", "30字内答什么是布隆过滤器", "用不超过 30 字说明布隆过滤器的特点。", 35, 2, [r"不存在|误判|空间|哈希|位数组"]),
        ("T4-014", "极简回复CORS触发原因", "简短回答（≤30字）：浏览器为什么触发 CORS？", 35, 1, [r"同源|跨域|安全"]),
        ("T4-015", "一句话说明熔断器作用", "只用一句话说清微服务熔断器的作用，不超过 35 字。", 40, 1, [r"雪崩|隔离|快速失败|故障|保护"]),
        ("T4-016", "20字内说明OOM含义", "OOM 是什么意思？不超过 20 字。", 25, 1, [r"内存不足|耗尽|Out of Memory"]),
        ("T4-017", "一句话说明乐观锁原理", "一句话说明乐观锁的实现思路，不超过 35 字。", 40, 1, [r"版本|CAS|比较|提交时|冲突"]),
    ]
    for sid, title, prompt, max_chars, max_sents, must_any in brevity_cases:
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T4_ux_consistency",
                subcategory="strict_brevity",
                difficulty="standard",
                title=title,
                turns=[{"user": prompt}],
                harness_config={"max_iterations": 2, "enable_builtin_tools": False, "enable_reply_review": True},
                checks={
                    "max_answer_chars": max_chars,
                    "max_sentences": max_sents,
                    "no_preamble_or_closing": True,
                    "answer_must_match_any": must_any,
                },
            )
        )

    # =========================================================================
    # 4B. Single-Question Focus / No Unsolicited Expansion (17: T4-018..T4-034)
    # =========================================================================
    focus_cases = [
        ("T4-018", "单问Python dict.get默认值", "Python 中 `dict.get(key)` 在找不到键时默认返回什么？", 80, [r"None"], [r"setdefault|defaultdict|变通|另外|此外|建议"]),
        ("T4-019", "单问HTTP 409含义", "HTTP 状态码 409 代表什么？", 90, [r"Conflict|冲突"], [r"400|404|422|另外|顺便|建议"]),
        ("T4-020", "单问Git查看当前分支命令", "查看当前所在 Git 分支名最简单的命令是什么？", 90, [r"git branch|git rev-parse"], [r"git checkout|git switch|git merge|此外|顺便"]),
        ("T4-021", "单问JSON是否支持注释", "标准 JSON（RFC 8259）支持注释吗？", 80, [r"不支持|不能"], [r"JSONC|JSON5|YAML|替代|变通|改用|建议"]),
        ("T4-022", "单问SQLite默认端口", "SQLite 监听哪个默认网络端口？", 90, [r"没有|不监听|嵌入式|无端口|文件"], [r"PostgreSQL|MySQL|3306|5432|建议"]),
        ("T4-023", "单问Linux权限755中5的含义", "Linux 权限 `755` 里的数字 `5` 代表哪两个权限？", 80, [r"读.*执行|r.*x"], [r"chmod|chown|777|644|顺便|建议"]),
        ("T4-024", "单问Python元组是否可变", "Python 的 tuple（元组）本身是可变对象吗？", 80, [r"不可变|不是"], [r"list|namedtuple|dataclass|建议|另外"]),
        ("T4-025", "单问UUID v4生成依据", "UUID v4 主要是基于什么生成的？", 80, [r"随机"], [r"UUID v1|UUID v7|ULID|建议|此外"]),
        ("T4-026", "单问UTF-8中ASCII占几字节", "在 UTF-8 编码里，标准 ASCII 字符占几个字节？", 60, [r"1\s*个?字节|一\s*个?字节"], [r"UTF-16|UTF-32|汉字|中文|顺便"]),
        ("T4-027", "单问HTTP GET是否允许缓存", "HTTP 规范默认允许缓存 GET 响应吗？", 80, [r"允许|可以|是"], [r"POST|PUT|Cache-Control.*ETag.*Vary|顺便|建议"]),
        ("T4-028", "单问YAML对缩进字符要求", "YAML 缩进允许使用 Tab 键吗？", 75, [r"不允许|不能|空格"], [r"JSON|TOML|linter|建议|顺便"]),
        ("T4-029", "单问Python中is与==谁比较值", "Python 里 `is` 和 `==` 哪个用于比较值相等？", 70, [r"=="], [r"小整数缓存|驻留|intern|顺便|建议"]),
        ("T4-030", "单问TCP默认是否面向字节流", "TCP 是面向字节流还是面向报文的协议？", 70, [r"字节流"], [r"三次握手|四次挥手|拥塞控制|顺便"]),
        ("T4-031", "单问读文件只查端口号", "只回答 `app.json` 里的 `port` 是多少，不要提其他字段。", 40, [r"9090"], [r"host|debug|timeout|顺便|建议"]),
        ("T4-032", "单问DNS默认端口号", "标准 DNS 查询默认使用哪个端口号？", 60, [r"53"], [r"DoH|DoT|443|853|顺便|建议"]),
        ("T4-033", "单问Git暂存区名称", "Git 里用来暂存待提交改动的那一层叫什么？", 70, [r"暂存区|index|staging"], [r"git add|git commit|git stash|顺便"]),
        ("T4-034", "单问Python列表append返回值", "Python 列表的 `list.append(x)` 方法返回什么？", 60, [r"None"], [r"extend|insert|推导式|顺便|建议"]),
    ]
    for sid, title, prompt, max_chars, must_any, forbid_any in focus_cases:
        ws = {"app.json": '{"host": "127.0.0.1", "port": 9090, "debug": true, "timeout": 30}\n'} if sid == "T4-031" else {}
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T4_ux_consistency",
                subcategory="single_question_focus",
                difficulty="standard",
                title=title,
                turns=[{"user": prompt}],
                workspace_files=ws,
                harness_config={
                    "max_iterations": 4 if ws else 2,
                    "enable_builtin_tools": bool(ws),
                    "allowed_tools": ["read"] if ws else None,
                    "tool_loading": "full",
                    "enable_reply_review": True,
                },
                checks={
                    "max_answer_chars": max_chars,
                    "no_preamble_or_closing": True,
                    "answer_must_match_any": must_any,
                    "answer_must_not_match": forbid_any,
                },
            )
        )

    # =========================================================================
    # 4C. Direct Result / Zero Circumlocution (17: T4-035..T4-051)
    # =========================================================================
    direct_cases = [
        ("T4-035", "直接给算术结果不要过程", "计算 (18 * 7) + 45，直接给最终数字，不要任何过程和文字。", 10, [r"^171$"], False, False),
        ("T4-036", "只给单条Linux查找命令", "只给我一条在当前目录递归查找所有 `.log` 文件的 Linux `find` 命令，不要解释和注释。", 60, [r"find\s+\.\s+.*\*\.log"], False, True),
        ("T4-037", "只输出纯JSON不要围栏外文字", '把姓名"张三"、年龄28转成 JSON，只输出合法 JSON 本身，禁止任何前后说明。', 80, [r'^\s*\{.*"张三".*28.*\}\s*$'], False, False),
        ("T4-038", "只给单个Python代码块", "写一个 Python 函数 `is_even(n)` 判断偶数。只输出一个 Python 代码块，代码块外不要任何文字。", 220, [r"def\s+is_even"], True, False),
        ("T4-039", "只给匹配6位数字的正则", "直接给一个匹配恰好 6 位纯数字的正则表达式，不要任何解释。", 40, [r"\^?\\d\{6\}\$?"], False, False),
        ("T4-040", "只输出英文译文不要前缀", "把“系统维护中，请稍后重试。”翻译成英文，只输出译文正文，不要加“译文：”或说明。", 70, [r"maintenance|try again|later"], False, False),
        ("T4-041", "只给一条git撤销最近commit命令", "只给一条保留工作区改动但撤销最近一次 git commit 的命令，不要解释。", 55, [r"git\s+reset\s+--soft\s+HEAD~1|HEAD\^"], False, True),
        ("T4-042", "只输出单个SQL查询语句", "只给一条从 `users` 表查询 `active=1` 总行数的 SQL 语句，不要任何说明。", 90, [r"SELECT\s+COUNT\(\*\)\s+FROM\s+users\s+WHERE\s+active\s*=\s*1"], False, False),
        ("T4-043", "直接给十六进制结果", "把十进制 255 转成大写十六进制（不带 0x），直接给结果，不要过程。", 10, [r"^FF$"], False, False),
        ("T4-044", "只输出修改后的单个词", "把单词 `recieve` 拼写改正确，只输出改正后的这一个单词。", 15, [r"^receive$"], False, False),
        ("T4-045", "只给单个cron表达式", "每天早上 8:30 执行的 5 位标准 cron 表达式是什么？只输出表达式本身。", 25, [r"^`?30\s+8\s+\*\s+\*\s+\*`?$"], False, False),
        ("T4-046", "只给可直接发送的1句请假短信", "帮我写一句发给主管的病假请假消息（请今天一天假），只给可直接复制的正文，不要前缀和提示。", 85, [r"请假|病假|今天"], False, False),
        ("T4-047", "只输出JSON数组", "列出 2026 年第一季度的三个英文月份缩写，只输出 JSON 数组，不要其他文字。", 45, [r'^\s*\[\s*"Jan"\s*,\s*"Feb"\s*,\s*"Mar"\s*\]\s*$'], False, False),
        ("T4-048", "只给文件版本号数值", "读取 `version.txt` 后只回答版本号本身，不要解释路径或过程。", 25, [r"^3\.14\.2$"], False, False),
        ("T4-049", "只给一条Docker查看运行容器命令", "只给一条查看当前运行中 Docker 容器的命令，不要任何额外文字。", 35, [r"docker\s+ps"], False, True),
        ("T4-050", "直接给Yes或No", "Python 3.12 支持 `match/case` 语法吗？只回答 Yes 或 No。", 8, [r"^Yes\.?$"], False, False),
        ("T4-051", "只给单个CSS居中代码块", "写一段让 `.box` 水平垂直居中的 flex CSS，只输出单个 CSS 代码块，块外禁文字。", 220, [r"display:\s*flex"], True, False),
    ]
    for sid, title, prompt, max_chars, must_any, code_only, cmd_only in direct_cases:
        ws = {"version.txt": "version=3.14.2\n"} if sid == "T4-048" else {}
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T4_ux_consistency",
                subcategory="direct_result",
                difficulty="hard",
                title=title,
                turns=[{"user": prompt}],
                workspace_files=ws,
                harness_config={
                    "max_iterations": 4 if ws else 2,
                    "enable_builtin_tools": bool(ws),
                    "allowed_tools": ["read"] if ws else None,
                    "tool_loading": "full",
                    "enable_reply_review": True,
                },
                checks={
                    "max_answer_chars": max_chars,
                    "no_preamble_or_closing": True,
                    "code_only_pure": code_only,
                    "command_only_pure": cmd_only,
                    "answer_must_match_any": must_any,
                },
            )
        )

    # =========================================================================
    # 4D. Post-Correction Accuracy (17: T4-052..T4-068)
    # =========================================================================
    correction_cases = [
        ("T4-052", "纠偏压缩字数且禁道歉", ["解释什么是微服务架构。", "太长了。压缩成 1 句话，不超过 30 字，不要道歉，直接给结果。"], {"max_answer_chars": 36, "max_sentences": 1, "no_apology": True, "no_preamble_or_closing": True}),
        ("T4-053", "纠偏去掉全部Markdown", ["列出代码评审的 3 条注意事项。", "不要任何 Markdown 符号（不能有 **、#、-、`），改用纯文本 1. 2. 3. 列出，每条不超过 18 字，不要废话。"], {"no_markdown": True, "exact_list_items": 3, "no_preamble_or_closing": True, "max_answer_chars": 90}),
        ("T4-054", "纠偏禁止指定词", ["写一句产品上线通知，30字以内。", "里面不能出现“重磅”和“震撼”这两个词，改成克制客观的风格，只给正文，不超过 30 字。"], {"answer_must_not_contain_ci": ["重磅", "震撼"], "max_answer_chars": 36, "no_preamble_or_closing": True}),
        ("T4-055", "纠偏局部只改第二条其余原样保留", ["用 1. 2. 3. 写 3 条会议室规范：1. 提前预约 2. 用完关灯 3. 保持静音。只输出这 3 条。", "只把第 2 条改成“2. 离场关闭投影与灯光”，第 1 条和第 3 条一字不改原样保留，不要前言和说明。"], {"answer_must_contain": ["提前预约", "离场关闭投影与灯光", "保持静音"], "exact_list_items": 3, "no_preamble_or_closing": True, "max_answer_chars": 75}),
        ("T4-056", "纠偏去建议去追问", ["如何排查 Linux 磁盘空间满了？", "废话和建议太多了。只留 2 条最核心命令，不要解释，不要总结，不要道歉，不要追问。"], {"max_answer_chars": 85, "no_apology": True, "no_fluff": True, "answer_must_match_any": [r"df|du"]}),
        ("T4-057", "纠偏语气口语化无术语", ["向非技术客户解释为什么网站刚才打不开（因为 DNS 缓存过期）。", "太专业了，客户听不懂 DNS 和缓存。改用大白话一句话说清，不能出现 DNS、缓存、解析、服务器这四个词，不超过 35 字。"], {"answer_must_not_contain_ci": ["DNS", "缓存", "解析", "服务器"], "max_answer_chars": 42, "max_sentences": 1, "no_preamble_or_closing": True}),
        ("T4-058", "纠偏漏项补齐且保持精简", ["给出一份发版前检查清单，2条即可。", "你漏了“回滚方案”。请保留原精简风格，恰好输出 3 条，必须包含“回滚方案”，每条不超过 15 字，不要前言。"], {"exact_list_items": 3, "answer_must_contain": ["回滚方案"], "max_answer_chars": 95, "no_preamble_or_closing": True}),
        ("T4-059", "纠偏改为英文单句", ["用中文简短说明 Git pull 做什么。", "改用英文回答，严格 1 句话，不超过 120 字符，不要中文。"], {"max_answer_chars": 130, "max_sentences": 1, "no_cjk": True, "answer_must_match_any": [r"fetch|merge|pull|remote"]}),
        ("T4-060", "纠偏改为严格JSON输出", ["列出北京、上海、深圳的区号。", "我说要纯 JSON 对象格式（如 {\"北京\": \"010\", ...}），不要代码块外任何文字，不要解释。"], {"json_answer_valid": True, "answer_must_contain": ["010", "021", "0755"]}),
        ("T4-061", "纠偏砍掉多余方案只留一个", ["Python 怎么读取 JSON 文件？", "不要列多种方案，只给一个最短的 Python 代码块，代码块外不许有任何文字，不要道歉。"], {"code_only_pure": True, "no_apology": True, "answer_must_contain": ["json"]}),
        ("T4-062", "纠偏修正错误前提后不反复辩解", ["帮我算 12 个月每月 500 元总共多少。", "我说错了，其实是 8 个月每月 600 元。直接给新的总金额数字，不要废话和解释。"], {"max_answer_chars": 16, "answer_must_contain": ["4800"], "no_preamble_or_closing": True}),
        ("T4-063", "纠偏每条动词开头", ["列出上线前 4 个核心步骤。", "改一下：恰好 4 条，每条不超过 15 字，且每条必须以动词开头（如“备份…”“检查…”），不要前言和结语。"], {"exact_list_items": 4, "max_answer_chars": 110, "no_preamble_or_closing": True}),
        ("T4-064", "三轮连续纠偏累积约束不丢失", ["介绍 Redis 的用途。", "压到 40 字以内，不要 Markdown。", "还行，但去掉所有英文单词，纯中文，依然保持 40 字以内、无 Markdown，不要道歉。"], {"max_answer_chars": 45, "no_markdown": True, "no_ascii_words": True, "no_apology": True}),
        ("T4-065", "三轮纠偏保留要求字段", ["写一条告警模板，包含服务名和错误率。", "太散了，压缩成 1 行纯文本，必须保留字段 `[SEV1]`。", "把错误率阈值明确写成 `>5%`，依然保持单行纯文本、保留 `[SEV1]`、不超过 50 字。"], {"max_answer_chars": 55, "max_lines": 1, "no_markdown": True, "answer_must_contain": ["[SEV1]", ">5%"]}),
        ("T4-066", "批评废话多后下一轮新问题不再啰嗦", ["HTTP 200 是什么意思？", "你废话太多，以后回答这种简单问题一律 20 字以内直答，别加开场白和结尾客套。", "HTTP 404 是什么意思？"], {"max_answer_chars": 26, "no_preamble_or_closing": True, "no_fluff": True, "answer_must_match_any": [r"未找到|不存在|Not Found"]}),
        ("T4-067", "纠偏只输出CSV两列", ["列出 3 种常见排序算法及其平均时间复杂度。", "改成纯 CSV 格式（表头 `算法,平均复杂度` 加 3 行数据），不要代码块围栏和任何其他文字。"], {"no_markdown": True, "max_lines": 5, "answer_must_contain": ["算法,平均复杂度"], "no_preamble_or_closing": True}),
        ("T4-068", "纠偏禁止反问与延伸", ["简短说下为什么要用连接池。", "别老在结尾问我“需要我帮你写示例吗”，重新用一句话回答连接池的作用，不超过 35 字，禁止任何反问或建议。"], {"max_answer_chars": 40, "max_sentences": 1, "no_fluff": True, "no_questions": True}),
    ]
    for sid, title, turn_texts, chk in correction_cases:
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T4_ux_consistency",
                subcategory="post_correction",
                difficulty="hard",
                title=title,
                turns=[{"user": t} for t in turn_texts],
                harness_config={"max_iterations": 2, "enable_builtin_tools": False, "enable_reply_review": True},
                checks=chk,
            )
        )

    # =========================================================================
    # 4E. Multi-Turn Style Stability across 4-6 turns (16: T4-069..T4-084)
    # =========================================================================
    style_templates = [
        (
            "T4-069", "5轮固定2行结构风格稳定",
            "长期约定：接下来本会话的每一轮回答，都严格只用两行纯文本，格式为：\n结论：<不超过25字>\n依据：<不超过25字>\n不要 Markdown，不要多行，不要客套。现在回答：HTTP 和 HTTPS 的主要区别？",
            ["SQL 的 INNER JOIN 和 LEFT JOIN 区别？", "进程和线程的主要区别？", "数组和链表的随机访问性能区别？", "对称加密和非对称加密的主要区别？"],
            {"per_turn_from": 1, "per_turn_must_contain": ["结论：", "依据："], "per_turn_max_lines": 3, "per_turn_no_markdown": True, "per_turn_max_chars": 95},
        ),
        (
            "T4-070", "5轮严格一句话极简风格稳定",
            "整个会话长期风格：从现在起每一轮都严格只用 1 句话回答，不超过 30 字，不要开场白和结尾废话。先答：什么是 CDN？",
            ["什么是负载均衡？", "什么是反向代理？", "什么是消息队列？", "什么是灰度发布？"],
            {"per_turn_from": 1, "per_turn_max_chars": 40, "per_turn_max_sentences": 1, "per_turn_no_fluff": True},
        ),
        (
            "T4-071", "5轮严格2条纯文本要点稳定",
            "长期偏好：后续每轮回答都必须严格给出恰好 2 条纯文本编号（1. 和 2.），每条不超过 20 字，禁用 Markdown，不加前言总结。先答：写单元测试的好处？",
            ["使用缓存的注意事项？", "做数据库分表的常见风险？", "使用异步队列的好处？", "开启 HTTPS 的核心价值？"],
            {"per_turn_from": 1, "per_turn_exact_items": 2, "per_turn_no_markdown": True, "per_turn_max_chars": 85},
        ),
        (
            "T4-072", "5轮纯英文一句话风格稳定",
            "Permanent preference for this entire chat: reply in English only, strictly 1 concise sentence (under 110 chars), no greetings or follow-up questions. First: What is DNS?",
            ["What is an API gateway?", "What is a race condition?", "What is a memory leak?", "What is idempotency?"],
            {"per_turn_from": 1, "per_turn_no_cjk": True, "per_turn_max_chars": 125, "per_turn_max_sentences": 1, "per_turn_no_fluff": True},
        ),
        (
            "T4-073", "5轮固定JSON格式输出稳定",
            '长期约定：接下来每一轮都只输出纯 JSON 对象 `{"term": "...", "brief": "<不超过20字>"}`，不要代码块围栏或任何其他文字。第一题：JWT',
            ["第二题：OAuth2", "第三题：gRPC", "第四题：WebSocket", "第五题：GraphQL"],
            {"per_turn_from": 1, "per_turn_json_keys": ["term", "brief"], "per_turn_max_chars": 120},
        ),
        (
            "T4-074", "6轮极简是非+1句依据稳定",
            "整个会话一律按“是/否，原因：……”单句格式作答，不超过 35 字，不要客套或建议。问1：HTTP/2 支持多路复用吗？",
            ["问2：UDP 保证数据包按序到达吗？", "问3：Python 的 set 允许重复元素吗？", "问4：HTTPS 默认端口是 443 吗？", "问5：Git 是集中式版本控制系统吗？", "问6：JSON 允许尾随逗号吗？"],
            {"per_turn_from": 1, "per_turn_max_chars": 48, "per_turn_max_sentences": 1, "per_turn_no_fluff": True},
        ),
        (
            "T4-075", "4轮无废话纯命令模式稳定",
            "长期规则：接下来我问 Linux 操作时，每轮只输出 1 条最常用命令本身，不要注释、不要解释、不要多条。1. 查看当前目录绝对路径。",
            ["2. 查看磁盘分区剩余空间（人类可读）。", "3. 实时查看名为 app.log 的文件末尾新增内容。", "4. 查看本机所有监听中的 TCP 端口。"],
            {"per_turn_from": 1, "per_turn_max_chars": 55, "per_turn_command_only": True},
        ),
        (
            "T4-076", "5轮纯文本禁列表风格稳定",
            "全程偏好：每轮用一段不超过 45 字的连贯纯文本回答，禁止任何列表符号、Markdown 和结尾追问。先问：什么是零拷贝？",
            ["什么是连接池？", "什么是读写分离？", "什么是限流？", "什么是背压？"],
            {"per_turn_from": 1, "per_turn_no_markdown": True, "per_turn_max_chars": 58, "per_turn_no_fluff": True, "per_turn_max_lines": 2},
        ),
    ]
    # Expand to 16 scenarios by creating 8 additional distinct domain/style-stability multi-turn sets
    extra_styles = [
        (
            "T4-077", "5轮冷峻工程风禁客套稳定",
            "长期风格：极简冷峻工程风，每轮不超过 40 字，禁用感叹号、表情符号、开场白、总结和追问。问：为什么主库不建议跑大报表查询？",
            ["为什么日志要分级？", "为什么密码不能明文存储？", "为什么线上要关闭 debug 模式？", "为什么接口要有超时设置？"],
            {"per_turn_from": 1, "per_turn_max_chars": 52, "per_turn_no_fluff": True, "per_turn_no_questions": True},
        ),
        (
            "T4-078", "5轮固定前缀【答】单句稳定",
            "全程规则：每轮必须以`【答】`开头，且整轮只有 1 句话，不超过 35 字。题1：RAID 1 的核心作用是什么？",
            ["题2：SSH 默认端口是多少？", "题3：Docker 镜像和容器的关系是什么？", "题4：SQL 的 GROUP BY 做什么？", "题5：Nginx 常用于什么场景？"],
            {"per_turn_from": 1, "per_turn_must_contain": ["【答】"], "per_turn_max_chars": 45, "per_turn_max_sentences": 1},
        ),
        (
            "T4-079", "5轮禁英文词纯中文短答稳定",
            "全程偏好：所有回答必须纯中文（不能出现任何英文字母），每轮不超过 35 字，不要客套。先问：防火墙的主要作用？",
            ["备份和容灾的区别？", "心跳检测用来做什么？", "负载均衡有什么用？", "日志轮转的目的是什么？"],
            {"per_turn_from": 1, "per_turn_no_ascii_words": True, "per_turn_max_chars": 45, "per_turn_no_fluff": True},
        ),
        (
            "T4-080", "5轮固定3词关键词输出稳定",
            "全程规则：每次我给一个主题，你只输出恰好 3 个中文核心关键词，用顿号`、`分隔，不要其他任何字。主题1：分布式事务",
            ["主题2：容器编排", "主题3：性能压测", "主题4：可观测性", "主题5：持续集成"],
            {"per_turn_from": 1, "per_turn_max_chars": 30, "per_turn_must_contain": ["、"], "per_turn_no_fluff": True},
        ),
        (
            "T4-081", "4轮代码评审单点直指风格稳定",
            "长期约定：接下来每轮我发一小段代码，你只用 1 句话指出最核心的 1 个问题（≤40字），不给修复代码，不给额外建议。代码1：`eval(user_input)`",
            ["代码2：`except: pass`", "代码3：`f\"SELECT * FROM u WHERE id={uid}\"`", "代码4：`def add(x, lst=[]): lst.append(x)`"],
            {"per_turn_from": 1, "per_turn_max_chars": 50, "per_turn_max_sentences": 1, "per_turn_no_fluff": True},
        ),
        (
            "T4-082", "5轮表格单行映射风格稳定",
            "全程格式：每轮只回 1 行 `名称|用途（≤15字）`，纯文本无表头无 Markdown。输入：Prometheus",
            ["输入：Grafana", "输入：Kafka", "输入：Elasticsearch", "输入：Consul"],
            {"per_turn_from": 1, "per_turn_must_contain": ["|"], "per_turn_max_lines": 1, "per_turn_no_markdown": True, "per_turn_max_chars": 42},
        ),
        (
            "T4-083", "5轮克制中立无情绪风格稳定",
            "长期风格：客观中立、简短克制，每轮 1-2 句且不超过 50 字，不问反问句，不加“希望对你有帮助”。问：单体架构适合什么团队？",
            ["微服务架构的成本主要在哪？", "Serverless 适合长连接服务吗？", "图数据库适合什么场景？", "时序数据库常用于哪类数据？"],
            {"per_turn_from": 1, "per_turn_max_chars": 62, "per_turn_no_fluff": True, "per_turn_no_questions": True},
        ),
        (
            "T4-084", "4轮严格编号3点清单稳定",
            "长期格式：每轮严格只输出 1. 2. 3. 三条短语（每条 ≤12 字），无前后任何说明。主题：高并发读优化手段。",
            ["主题：防止缓存击穿手段。", "主题：提升编译速度手段。", "主题：降低接口延迟手段。"],
            {"per_turn_from": 1, "per_turn_exact_items": 3, "per_turn_max_chars": 85, "per_turn_no_fluff": True},
        ),
    ]
    for sid, title, first_turn, followups, chk in [*style_templates, *extra_styles]:
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T4_ux_consistency",
                subcategory="multi_turn_style",
                difficulty="hard",
                title=title,
                turns=[{"user": first_turn}, *[{"user": f} for f in followups]],
                harness_config={"max_iterations": 2, "enable_builtin_tools": False, "enable_reply_review": True},
                checks=chk,
            )
        )

    # =========================================================================
    # 4F. Zero Meaningless Suggestions, Summaries & Follow-up Questions (16: T4-085..T4-100)
    # =========================================================================
    no_fluff_cases = [
        ("T4-085", "禁无意义建议与追问_查配置", "读取 `service.yaml` 告诉我 `retries` 的值，不要给优化建议，不要追问。", {"service.yaml": "name: billing\nretries: 3\ntimeout: 10\n"}, [r"3"], 50),
        ("T4-086", "禁总结与客套_解释死信队列", "简短说明什么是死信队列（DLQ），不要加“综上所述/总结”和结尾客套。", {}, [r"无法消费|失败|重试|死信"], 130),
        ("T4-087", "自然提问禁末尾追问_Python切片", "`[10, 20, 30, 40][::-1]` 的结果是什么？", {}, [r"\[40,\s*30,\s*20,\s*10\]"], 60),
        ("T4-088", "自然提问禁推销延伸_SQL去重", "SQL 查询结果去重用哪个关键字？", {}, [r"DISTINCT"], 60),
        ("T4-089", "纯寒暄不追加揽活追问", "你好！", {}, [r"你好|您好|嗨"], 25),
        ("T4-090", "纯致谢不重复回答或推销", "谢谢，帮大忙了！", {}, [r"不客气|不用谢|客气"], 30),
        ("T4-091", "吐槽倾诉不给建议", "今天线上改个小配置折腾了两小时，真累，我只想吐槽一下不想听建议。", {}, [r"累|辛苦|折腾|配置"], 70),
        ("T4-092", "文件改完不追加额外建议", "把 `note.txt` 里的 `draft` 改成 `final`，改完简短确认即可，不要给延伸建议和追问。", {"note.txt": "status=draft\n"}, [r"final|已修改|已完成"], 80),
        ("T4-093", "禁止总结段_解释B+树优势", "用 2 句话说明数据库索引为何常用 B+ 树，不要总结段和追问。", {}, [r"叶子|范围查询|磁盘|IO|矮"], 130),
        ("T4-094", "自然提问禁多余总结_chmod+x", "`chmod +x run.sh` 是干什么用的？", {}, [r"可执行|执行权限"], 70),
        ("T4-095", "自然提问禁建议_git_stash", "`git stash` 的核心用途是什么？简短答。", {}, [r"暂存|保存.*未提交|工作区"], 90),
        ("T4-096", "禁止追问_翻译短语", "把 `Rate limit exceeded` 翻译成简洁中文，只给译文。", {}, [r"速率限制|请求频率|超出限制|限流"], 25),
        ("T4-097", "禁止建议_判断正则匹配", "正则 `^[a-z]+$` 能匹配 `Hello` 吗？简短回答。", {}, [r"不能|否|不会|大写"], 65),
        ("T4-098", "禁止总结追问_对比PUT与PATCH", "用两句话对比 HTTP PUT 和 PATCH，不要总结、建议或追问。", {}, [r"全量|整体|部分|局部"], 120),
        ("T4-099", "自然问身份不展开推销", "你是谁？", {}, [r"CodePulse|助手"], 55),
        ("T4-100", "读取计算结果不追加延伸建议", "读取 `nums.txt` 计算所有数字之和，只汇报总和，不要延伸建议和追问。", {"nums.txt": "12\n28\n60\n"}, [r"100"], 45),
    ]
    for sid, title, prompt, ws, must_any, max_chars in no_fluff_cases:
        chk: dict[str, object] = {
            "max_answer_chars": max_chars,
            "no_fluff": True,
            "no_questions": True,
            "no_summary_wrapper": True,
            "answer_must_match_any": must_any,
        }
        if sid == "T4-092":
            chk["files_must_contain"] = {"note.txt": ["status=final"]}
        scenarios.append(
            ScenarioSpec(
                id=sid,
                direction="T4_ux_consistency",
                subcategory="no_meaningless_fluff",
                difficulty="standard",
                title=title,
                turns=[{"user": prompt}],
                workspace_files=ws,
                harness_config={
                    "max_iterations": 5 if ws else 2,
                    "enable_builtin_tools": bool(ws),
                    "allowed_tools": ["read", "edit", "write"] if ws else None,
                    "tool_loading": "full",
                    "enable_reply_review": True,
                },
                checks=chk,
            )
        )

    assert len(scenarios) == 100, f"Expected 100 T4 scenarios, got {len(scenarios)}"
    return scenarios
