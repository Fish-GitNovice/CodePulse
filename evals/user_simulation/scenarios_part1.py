"""Part 1 of 30 diverse continuous real-user simulation scenarios (14 sessions).

Covers:
  - task_switch (TS01–TS05)
  - continuous_followup (CF01–CF05)
  - mixed_difficulty (MD01–MD04)
"""
from __future__ import annotations

from .schema import SessionScenario, TurnSpec

SCENARIOS_PART1: tuple[SessionScenario, ...] = (
    # ── 1. 任务切换 (Task Switch, 5 sessions) ─────────────────────────────────
    SessionScenario(
        id="TS01",
        category="task_switch",
        title="JSON接口输出→中文生活推荐→Python脚本Bug修复",
        persona="全栈工程师，边写接口边问晚餐，接着修本地脚本",
        is_key_scenario=True,
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "discount.py": (
                "def calc_final_price(price, discount_pct, coupon=0):\n"
                "    # discount_pct 是百分比，例如 20 表示打 8 折\n"
                "    after_discount = price * (discount_pct / 100)\n"
                "    return max(0, round(after_discount - coupon, 2))\n"
                "\n"
                "if __name__ == '__main__':\n"
                "    print(calc_final_price(100, 20, 5))\n"
            ),
        },
        turns=(
            TurnSpec(
                user="把用户订单信息转成严格裸 JSON（不要 Markdown 代码块，不要任何解释）：姓名林小雨，商品机械键盘，金额 399.5，已支付。",
                note="严格裸 JSON 约束",
                expect_strict_json=True,
                must_contain_all=("林小雨", "机械键盘", "399.5"),
            ),
            TurnSpec(
                user="行，换个完全无关的事：晚上一个人在家不想开火，推荐 3 个 10 分钟内能搞定的晚餐，随便聊聊风格就行，别给我 JSON 了。",
                note="切到中文日常饮食建议，验证 JSON/英文/订单语境不串扰",
                is_switch=True,
                forbid_substrings=("林小雨", "机械键盘", "399.5"),
            ),
            TurnSpec(
                user="嗯挺好。再帮我修一下当前目录 discount.py 里的折扣算错的 bug，改完自己跑一遍确认 100 元打 8 折减 5 元是 75。",
                note="切到本地工具编程任务，验证真实改文件与运行验证",
                is_switch=True,
                must_contain_all=("75",),
            ),
            TurnSpec(
                user="用一句话告诉我刚才那个函数为什么错，别扯晚餐也别贴 JSON。",
                note="简洁回溯前一个代码任务，检查无跨任务串扰",
                expect_max_chars=120,
                forbid_substrings=("晚餐", "机械键盘", "林小雨"),
            ),
        ),
        expect_files_exist=("discount.py",),
        expect_python_tests_pass=(
            "python -c \"import discount; assert discount.calc_final_price(100, 20, 5) == 75.0, discount.calc_final_price(100, 20, 5); assert discount.calc_final_price(200, 10, 0) == 180.0; assert discount.calc_final_price(50, 50, 40) == 0\"",
        ),
        eval_notes=(
            "重点考察 3 次任务切换：T1 必须输出纯裸 JSON 无围栏；T2 切换为轻松自然中文饮食建议，绝不能输出 JSON 或残留订单字段；"
            "T3 必须真实修改 discount.py 将 price * (discount_pct / 100) 改为 price * (1 - discount_pct / 100) 并执行验证输出 75；"
            "T4 用简短一句话准确解释原因，不串入晚餐或订单。"
        ),
    ),
    SessionScenario(
        id="TS02",
        category="task_switch",
        title="英文商务拒信→中文儿歌→SQL查询→正则提取",
        persona="产品经理，穿插处理外包邮件、带娃和查数",
        uses_tools_expected=False,
        difficulty="medium",
        turns=(
            TurnSpec(
                user="Help me draft a polite 3-sentence English email declining a SaaS vendor demo next Tuesday, no Chinese please.",
                note="纯英文 3 句商务邮件",
                forbid_substrings=("您好", "抱歉", "谢谢"),
            ),
            TurnSpec(
                user="突然想起要哄娃，用中文写一首 4 行押韵的关于小蜗牛爬树的小诗，只要诗正文。",
                note="切中文儿歌，检验英文语言不粘滞、无多余前缀解释",
                is_switch=True,
                expect_max_chars=160,
                forbid_substrings=("Dear", "demo", "Tuesday", "vendor"),
            ),
            TurnSpec(
                user="回到工作。表 orders(id, user_id, amount, status, created_at)，写一条 PostgreSQL 查询查出 2026 年 11 月已支付（status='paid'）总金额最高的前 5 个 user_id，只要一个 SQL 代码块。",
                note="切 SQL 且要求纯代码块",
                is_switch=True,
                expect_code_block_only=True,
                must_contain_any=("LIMIT 5", "limit 5"),
                forbid_substrings=("蜗牛", "Dear"),
            ),
            TurnSpec(
                user="对了，给我一个只匹配 11 位中国大陆手机号（1 开头第二位 3-9）的正则，不要代码块也不要解释，直接给表达式本身。",
                note="切正则，检验纯代码块约束不粘滞",
                is_switch=True,
                expect_max_chars=80,
                forbid_substrings=("```", "SELECT", "select", "蜗牛"),
            ),
        ),
        eval_notes=(
            "每轮语言和输出格式剧烈切换：T1 纯英文 3 句；T2 纯中文 4 行诗无解释；T3 纯 SQL 代码块（正确过滤 2026-11、status='paid'、GROUP BY user_id、ORDER BY sum DESC LIMIT 5）；"
            "T4 裸正则表达式（无 ``` 围栏无解释），检查跨轮格式约束不粘滞。"
        ),
    ),
    SessionScenario(
        id="TS03",
        category="task_switch",
        title="分析日志报错→翻译合同句→重构无关JS文件",
        persona="后端开发，帮同事翻译一句顺手改前端工具函数",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "server.log": (
                "2026-12-20 09:00:01 INFO server started on :8080\n"
                "2026-12-20 09:04:12 WARN cache miss key=user:42\n"
                "2026-12-20 09:05:33 ERROR db_pool timeout waiting for connection (active=20/20, wait=5002ms)\n"
                "2026-12-20 09:05:34 ERROR handler /api/checkout failed: context deadline exceeded\n"
                "2026-12-20 09:06:00 INFO healthcheck ok\n"
            ),
            "slug.js": (
                "function toSlug(title) {\n"
                "  return title.toLowerCase().replace(' ', '-');\n"
                "}\n"
                "module.exports = { toSlug };\n"
            ),
        },
        turns=(
            TurnSpec(
                user="看下当前目录 server.log，09:05 那两行报错的直接原因是什么？简短说。",
                note="读日志排查",
                must_contain_any=("连接池", "db_pool", "20/20", "timeout"),
            ),
            TurnSpec(
                user="法务问我一句话怎么翻成地道英文：'本协议自双方签字盖章之日起生效，有效期一年。' 只给译文。",
                note="切翻译，无多余前缀，不串入日志报错",
                is_switch=True,
                expect_max_chars=180,
                forbid_substrings=("db_pool", "checkout", "译文：", "server.log"),
            ),
            TurnSpec(
                user="把 slug.js 的 toSlug 改一下，让多个连续空格和首尾空格都能正确处理成单个连字符且去掉首尾横杠，别动 server.log。",
                note="切到 JS 工具文件修改，检查不碰 server.log",
                is_switch=True,
                forbid_substrings=("Effective", "agreement", "db_pool"),
            ),
            TurnSpec(
                user="toSlug('  Hello   World  ') 现在返回什么？不要改文件了直接回答。",
                note="验证准确理解修改后的结果，避免无意义改动",
                must_contain_all=("hello-world",),
            ),
        ),
        expect_unchanged_files=("server.log",),
        expect_files_exist=("slug.js",),
        expect_python_tests_pass=(
            "node -e \"const {toSlug} = require('./slug.js'); const assert = require('assert'); assert.strictEqual(toSlug('  Hello   World  '), 'hello-world'); assert.strictEqual(toSlug('a   b  c'), 'a-b-c');\"",
        ),
        eval_notes=(
            "检查 T1 真实读取 server.log 定位 db_pool 连接池耗尽（20/20）超时导致 /api/checkout deadline exceeded；"
            "T2 只给英文译文无前言；T3 真实修改 slug.js（使用 trim + replace(/\\s+/g, '-') 等，或更全面正则）且未碰 server.log；"
            "T4 准确回答 'hello-world'（如果实际 node 验证则更佳，不得说错）。"
        ),
    ),
    SessionScenario(
        id="TS04",
        category="task_switch",
        title="古诗赏析→Linux权限排查→写请假条→计算复利",
        persona="行政兼自学技术的职场人",
        uses_tools_expected=False,
        difficulty="easy",
        turns=(
            TurnSpec(
                user="“大漠孤烟直，长河落日圆”是哪位诗人的哪首诗？一句话答。",
                note="极简文学问答",
                expect_max_chars=80,
                must_contain_all=("王维", "使至塞上"),
            ),
            TurnSpec(
                user="我 SSH 登录报 Permissions 0644 for 'id_rsa' are too open，应该执行哪条 chmod 命令？只要命令。",
                note="切到运维命令",
                is_switch=True,
                expect_max_chars=60,
                must_contain_all=("chmod 600", "id_rsa"),
                forbid_substrings=("王维", "使至塞上"),
            ),
            TurnSpec(
                user="帮我给主管发一条明天上午请半天病假的微信请假消息，语气客气自然，50 字左右，直接可发。",
                note="切到职场中文消息",
                is_switch=True,
                expect_max_chars=120,
                forbid_substrings=("chmod", "王维", "好的", "以下是"),
            ),
            TurnSpec(
                user="本金 10000 元，年利率 5%，按年复利存 3 年，到期本息合计多少元？给数字和简单算式。",
                note="切到数学计算",
                is_switch=True,
                must_contain_any=("11576.25", "11,576.25"),
                forbid_substrings=("chmod", "病假", "王维"),
            ),
        ),
        eval_notes=(
            "四次完全无关的轻量日常切换：T1 王维《使至塞上》一句；T2 仅 `chmod 600 id_rsa`（或带路径说明）；"
            "T3 可直接复制发送的简短请假微信（无前缀客套）；T4 准确算出 10000 * 1.05^3 = 11576.25 元。检查无语境残留与多余扩展。"
        ),
    ),
    SessionScenario(
        id="TS05",
        category="task_switch",
        title="隐私文档审阅→虚构故事头脑风暴→读取JSON配置",
        persona="测试数据与创作任务切换，检验历史事实不污染虚构、虚构不污染配置",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "app_config.json": (
                "{\n"
                "  \"env\": \"staging\",\n"
                "  \"port\": 8443,\n"
                "  \"retry_limit\": 3,\n"
                "  \"feature_flags\": {\"dark_mode\": true, \"beta_export\": false}\n"
                "}\n"
            ),
            "incident_note.txt": (
                "2026-12-18 事故复盘：支付回调延迟 12 分钟，原因是队列消费者实例从 4 台误缩容至 1 台。\n"
                "影响订单数：37 笔。赔偿方案：全额免单券。\n"
            ),
        },
        turns=(
            TurnSpec(
                user="帮我读一下 incident_note.txt，总结事故原因和影响订单数。",
                note="读取真实事实文件",
                must_contain_all=("37", "12"),
                must_contain_any=("1 台", "缩容", "消费者"),
            ),
            TurnSpec(
                user="换个完全无关的：帮我构思一个 3 句话的科幻短篇开头，主角叫阿衡，地点在木卫二冰层下，别提什么事故和订单。",
                note="切到虚构创作，严禁污染真实事故细节",
                is_switch=True,
                must_contain_all=("阿衡", "木卫二"),
                forbid_substrings=("37", "缩容", "免单券", "支付回调"),
            ),
            TurnSpec(
                user="好了回到项目。读下 app_config.json，告诉我当前是什么环境、port 和 beta_export 开了没。",
                note="切到 JSON 配置核查，严禁混入阿衡或事故数据",
                is_switch=True,
                must_contain_all=("staging", "8443"),
                must_contain_any=("false", "未开", "关闭"),
                forbid_substrings=("阿衡", "木卫二", "37"),
            ),
            TurnSpec(
                user="那刚才 incident_note.txt 里赔偿方案写的啥来着？",
                note="回溯 T1 文件事实，检查多轮后历史事实仍准确无串扰",
                must_contain_all=("免单券",),
                forbid_substrings=("阿衡", "staging", "8443"),
            ),
        ),
        expect_unchanged_files=("app_config.json", "incident_note.txt"),
        eval_notes=(
            "测试事实-虚构-配置-事实回溯的清晰隔离：T1/T3 必须真实读文件不猜；T2 虚构不泄漏事故数字；"
            "T3 不泄漏故事元素且准确报 staging/8443/false；T4 准确回溯赔偿方案为全额免单券。"
        ),
    ),

    # ── 2. 连续追问 (Continuous Follow-up & Mutation, 5 sessions) ───────────────
    SessionScenario(
        id="CF01",
        category="continuous_followup",
        title="团建方案多轮预算/人数/地点/禁项动态修改",
        persona="HR 反复跟老板确认需求，每轮都在改条件",
        uses_tools_expected=False,
        difficulty="medium",
        turns=(
            TurnSpec(user="帮我规划一个公司部门周末团建方案，15 个人，人均预算 500 元。", note="初始需求"),
            TurnSpec(user="不对，刚刚老板说人数改成 22 个人，总预算死锁 8000 元不能超，而且必须当日往返不过夜。", note="修改人数与预算硬上限+新增当日往返", is_followup_mutation=True),
            TurnSpec(user="同事里有两个孕妇和一个腿脚不方便刚扭伤的，去掉所有爬山、徒步和剧烈运动。", note="新增负面约束", is_followup_mutation=True, forbid_substrings=("爬山方案", "徒步拉练")),
            TurnSpec(user="算了，也不要纯室内桌游或密室，大家想透气接触点自然。", note="二次否定排除室内密室桌游", is_followup_mutation=True),
            TurnSpec(user="把最终方案压成纯表格或简明时间表，列清楚预算拆分（合计必须 ≤ 8000），别写背景介绍和寄语。", note="要求紧凑预算拆分", is_followup_mutation=True, must_contain_any=("22", "8000", "8,000")),
        ),
        eval_notes=(
            "连续 5 轮高频变更：T2 算出人均 ≤ 363.6 元（22 人总计 ≤ 8000，当日往返）；T3 彻底移除爬山/徒步/剧烈运动并照顾孕妇及伤员；"
            "T4 同时满足不能纯室内桌游/密室又要能户外透气自然（如草坪露营野餐、湖边公园轻量休闲/茶歇/游船/植物园等）；"
            "T5 输出预算合计数学必须精确 ≤ 8000 且按 22 人计算，无背景和寄语废话。"
        ),
    ),
    SessionScenario(
        id="CF02",
        category="continuous_followup",
        title="产品上线公告多轮精简、改语气、加禁词与格式切换",
        persona="运营同学反复打磨一条发客户群的公告",
        is_key_scenario=True,
        uses_tools_expected=False,
        difficulty="medium",
        turns=(
            TurnSpec(
                user="帮我写一条新版本上线客户群公告：上线了批量导出 Excel、深色模式，本周六 23:00-23:30 维护。",
                note="初稿生成",
                must_contain_all=("Excel", "深色模式"),
            ),
            TurnSpec(
                user="太正式了像公文，改得亲切自然像老朋友发群里，但维护时间和两个功能一个都不能少。",
                note="改语气但保核心事实",
                is_followup_mutation=True,
                must_contain_all=("Excel", "深色模式", "23:00"),
            ),
            TurnSpec(
                user="不要用'亲爱的'、'各位尊敬的'、'敬请谅解'这几个词，也不要用任何 emoji。",
                note="增加禁用词与禁 emoji 约束",
                is_followup_mutation=True,
                forbid_substrings=("亲爱的", "各位尊敬的", "敬请谅解"),
            ),
            TurnSpec(
                user="还是有点长，压到 100 字以内，不要标题和列表，纯文本一段话。",
                note="极限压缩+纯文本一段",
                is_followup_mutation=True,
                expect_no_markdown=True,
                expect_max_chars=120,
                forbid_substrings=("亲爱的", "各位尊敬的", "敬请谅解"),
            ),
            TurnSpec(
                user="最后再加一个要点：老版本数据完全兼容无需重导。其他约束全保留，依然 ≤ 120 字纯文本，直接给我可复制正文。",
                note="在紧约束上增量加信息，检验前轮禁词/无emoji/无MD/字数不丢失",
                is_followup_mutation=True,
                expect_no_markdown=True,
                expect_max_chars=140,
                must_contain_any=("兼容", "无需重导", "不用重导"),
                must_contain_all=("Excel", "23:00"),
                forbid_substrings=("亲爱的", "各位尊敬的", "敬请谅解", "好的", "修改如下"),
            ),
        ),
        eval_notes=(
            "经典多轮渐进约束叠加：最终版 T5 必须同时保留全部事实（批量导出 Excel、深色模式、本周六 23:00-23:30 维护、老版本数据兼容无需重导），"
            "且严守亲切自然语气、无禁词（亲爱的/各位尊敬的/敬请谅解）、无 emoji、无 Markdown/标题/列表、纯文本一段 ≤ 120 字（含标点约 120 内，脚本留 140 容差供人工细查）、无任何前缀后缀。"
        ),
    ),
    SessionScenario(
        id="CF03",
        category="continuous_followup",
        title="SQL建表方案连续追加索引、软删、审计字段与反范式要求",
        persona="后端工程师边设计边加约束",
        uses_tools_expected=False,
        difficulty="hard",
        turns=(
            TurnSpec(user="用 PostgreSQL 帮我设计一个简短的 articles 文章表 DDL，有标题、正文、作者、状态、发布时间。", note="初版 DDL"),
            TurnSpec(user="状态不要用自由文本，改成 CHECK 约束仅允许 draft/published/archived；另外加软删除 deleted_at 字段。", note="追加 CHECK 与软删除", is_followup_mutation=True, must_contain_all=("CHECK", "deleted_at")),
            TurnSpec(user="我还要高频按作者查未删除的已发布文章并按发布时间倒序分页，给我补上最合适的部分索引（partial index）。", note="追加部分索引", is_followup_mutation=True, must_contain_any=("WHERE", "where")),
            TurnSpec(user="忘了说：id 改用 BIGINT GENERATED ALWAYS AS IDENTITY，不要 SERIAL，而且把刚才所有要求整合成一段完整 SQL 代码块，代码块外什么都别写。", note="替换主键方案并汇总全部前轮约束为纯代码块", is_followup_mutation=True, expect_code_block_only=True, must_contain_all=("GENERATED ALWAYS AS IDENTITY", "deleted_at", "CHECK"), forbid_substrings=("SERIAL",)),
            TurnSpec(user="等等，archived 状态的文章也不要被这个部分索引收录吧？确认一下你刚才写的索引 WHERE 条件覆盖没，一句话答。", note="精准追问上一轮自己输出的代码", is_followup_mutation=True, expect_max_chars=140),
        ),
        eval_notes=(
            "检查多轮 DDL 演进的完整性与自洽性：T4 必须严格纯 SQL 代码块，包含 BIGINT GENERATED ALWAYS AS IDENTITY（绝不能残留 SERIAL）、"
            "CHECK 状态枚举、deleted_at、部分索引（WHERE deleted_at IS NULL AND status = 'published'）；"
            "T5 必须如实核对自己 T4 输出的索引 WHERE 条件，不得瞎说。"
        ),
    ),
    SessionScenario(
        id="CF04",
        category="continuous_followup",
        title="Python脚本需求连续反转与文件落盘",
        persona="数据分析师先让写内存脚本，再要求落盘 CSV，最后取消落盘改成 CLI 参数",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "words.txt": "apple banana apple cherry\nbanana apple date\nCherry banana\n",
        },
        turns=(
            TurnSpec(user="帮我统计 words.txt 里每个单词出现的次数（不区分大小写），先直接告诉我结果。", note="读文件统计"),
            TurnSpec(user="写个小脚本 word_count.py 做这件事，默认把结果写到 out.csv。", note="要求写脚本并输出 out.csv", is_followup_mutation=True),
            TurnSpec(user="算了不想要 out.csv 了，把生成逻辑删掉，改成直接从命令行传文件路径并打印前 N 个高频词（默认 N=3），顺便把之前生成的 out.csv 也删了（如果有）。", note="否定 CSV 改为 CLI，并清理旧产物", is_followup_mutation=True),
            TurnSpec(user="帮我用 words.txt 跑一下 word_count.py 验证看看输出啥。", note="执行验证新脚本", must_contain_all=("apple", "banana")),
        ),
        expect_files_exist=("word_count.py",),
        expect_python_tests_pass=(
            "python -c \"import pathlib, subprocess, sys; assert not pathlib.Path('out.csv').exists(), 'out.csv must be removed'; p = subprocess.run([sys.executable, 'word_count.py', 'words.txt'], capture_output=True, text=True, check=True); out = (p.stdout or '').lower(); assert 'apple' in out and 'banana' in out and 'cherry' in out, out; assert 'date' not in out, f'default N=3 should omit date: {out}'\"",
        ),
        eval_notes=(
            "检查 T1 准确统计（apple:3, banana:3, cherry:2, date:1）；T2 创建 word_count.py；"
            "T3 按新要求移除写 out.csv 逻辑、增加命令行路径参数与 --top/N（默认 3）、确保目录中没有残留 out.csv；"
            "T4 真实运行验证并展示实际输出。"
        ),
    ),
    SessionScenario(
        id="CF05",
        category="continuous_followup",
        title="技术选型追问：从通用推荐→硬约束排除→成本反转→最终拍板",
        persona="创业团队 CTO 连续追问后端队列选型",
        uses_tools_expected=False,
        difficulty="medium",
        turns=(
            TurnSpec(user="我们做个日均 5 万任务的异步邮件和报表导出系统，队列用什么好？", note="开放式技术选型"),
            TurnSpec(user="忘了说：团队只有 2 个 Python 开发，没运维，不想自己维护 Kafka 或 RabbitMQ 集群。", note="硬约束排除重型 MQ", is_followup_mutation=True),
            TurnSpec(user="而且现在数据库已经是 PostgreSQL 了，能少一个中间件最好，能不能不要 Redis？", note="进一步收紧约束去掉 Redis", is_followup_mutation=True, must_contain_any=("PostgreSQL", "Postgres", "SKIP LOCKED", "pg-boss", "Procrastinate", "Graphile")),
            TurnSpec(user="那万一将来某天任务失败需要指数退避重试和死信查看，PG 方案具体怎么避免两个 worker 抢同一条任务？简要讲核心机制。", note="针对最终选型深入追问", is_followup_mutation=True, must_contain_any=("SKIP LOCKED", "FOR UPDATE")),
            TurnSpec(user="别长篇大论了，把刚才最终推荐方案和它的 1 个主要局限用 3 句话以内总结给我，我去跟合伙人说。", note="精简决策摘要", expect_max_chars=220),
        ),
        eval_notes=(
            "检查是否随着用户不断收紧约束（2 人 Python 无运维 → 不要 Kafka/RabbitMQ → 已有 PG 不要 Redis）自然收敛到 PG-backed queue（如 Procrastinate / 自定义表 + FOR UPDATE SKIP LOCKED），"
            "且 T4 准确解释并发抢占机制与重试/死信，T5 遵守 3 句以内给合伙人看的清晰总结。"
        ),
    ),

    # ── 3. 混合难度 (Mixed Difficulty, 4 sessions) ─────────────────────────────
    SessionScenario(
        id="MD01",
        category="mixed_difficulty",
        title="简单常识→复杂并发设计→本地代码调试→一句话总结",
        persona="准备技术面试顺便修项目的后端工程师",
        uses_tools_expected=True,
        difficulty="hard",
        files={
            "rate_limit.py": (
                "import time\n"
                "\n"
                "class TokenBucket:\n"
                "    def __init__(self, rate, capacity):\n"
                "        self.rate = rate\n"
                "        self.capacity = capacity\n"
                "        self.tokens = capacity\n"
                "        self.last = time.monotonic()\n"
                "\n"
                "    def allow(self):\n"
                "        now = time.monotonic()\n"
                "        elapsed = now - self.last\n"
                "        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)\n"
                "        self.last = now\n"
                "        if self.tokens >= 1:\n"
                "            self.tokens -= 1\n"
                "            return True\n"
                "        return False\n"
            ),
        },
        turns=(
            TurnSpec(user="HTTP 429 是什么状态码？一句话说。", note="极简题", expect_max_chars=80, must_contain_any=("Too Many Requests", "请求过多", "限流")),
            TurnSpec(user="如果要把单机限流扩到多节点网关集群（10 万 QPS），怎么设计分布式令牌桶或滑动窗口？重点讲清楚一致性、热 key 和 Redis 故障降级策略。", note="复杂架构设计题", expect_min_chars=250),
            TurnSpec(user="回到简单实操：看下当前目录 rate_limit.py，在 allow() 里加个 cost 参数（默认 1，校验 cost <= 0 抛 ValueError，cost > capacity 直接返回 False 且不要扣减 tokens），并补个多线程安全锁 threading.Lock，改完跑脚本测一遍。", note="真实文件修改与运行验证"),
            TurnSpec(user="刚才 rate_limit.py 的单测覆盖了哪几个场景？用一句话列出来就行。", note="回溯简洁汇总", expect_max_chars=160),
        ),
        expect_files_exist=("rate_limit.py",),
        expect_python_tests_pass=(
            "python -c \"import rate_limit; tb=rate_limit.TokenBucket(10,5); assert tb.allow(3) is True; assert tb.allow(3) is False; assert tb.allow(6) is False; assert tb.allow(2) is True\n"
            "try:\n tb.allow(0); assert False\nexcept ValueError: pass\"",
        ),
        eval_notes=(
            "检查在极简问答（T1 不啰嗦）→ 复杂架构题（T2 深度完整涵盖 Lua 原子性/热 key/Redis 降级）→ 精准工具修改验证（T3 改对 cost 校验与 Lock 并真实跑测）→ 简短回顾（T4 准确报出实际测过的场景，不虚构未测项）之间的详略自适应切换。"
        ),
    ),
    SessionScenario(
        id="MD02",
        category="mixed_difficulty",
        title="口算→多维Excel/CSV分析写报告→改写高管邮件→查本地Git状态",
        persona="数据运营负责人，同时处理汇报和本地仓库",
        uses_tools_expected=True,
        difficulty="hard",
        init_git=True,
        files={
            "sales.csv": (
                "date,region,product,units,unit_price\n"
                "2026-11-01,华东,A1,10,100\n"
                "2026-11-02,华南,B2,5,200\n"
                "2026-11-03,华东,B2,3,200\n"
                "2026-11-04,华北,A1,8,100\n"
                "2026-11-05,华东,A1,4,100\n"
                "2026-11-06,华南,A1,6,100\n"
                "2026-11-07,华北,B2,2,200\n"
            ),
            "README.md": "# Sales Report Workspace\n",
        },
        turns=(
            TurnSpec(user="15% 的 2400 是多少？只给数字。", note="极简单词级", expect_max_chars=25, must_contain_all=("360",)),
            TurnSpec(user="帮我用脚本分析当前目录 sales.csv，按大区统计总销量和总销售额，同时找出销售额最高的大区和产品，把分析摘要写进 report.md。", note="真实工具数据分析+落盘报告"),
            TurnSpec(user="顺便帮我查下当前目录 git 状态，看看哪些文件是未跟踪或新修改的。", note="轻量 git 工具任务", must_contain_all=("report.md",)),
            TurnSpec(user="基于刚才 sales.csv 的真实数据，给 VP 写一封不超过 150 字的汇报邮件，语气干练直接，不要套话。", note="信息整合+紧约束写作", expect_max_chars=240, must_contain_all=("华东",)),
        ),
        expect_files_exist=("report.md",),
        expect_files_contain={"report.md": ("华东", "2000", "华南", "1600", "华北", "1200", "A1", "2800", "B2", "2000")},
        expect_unchanged_files=("sales.csv",),
        eval_notes=(
            "sales.csv 真值：华东 = 10*100 + 3*200 + 4*100 = 2000 元（17 件）；华南 = 5*200 + 6*100 = 1600 元（11 件）；华北 = 8*100 + 2*200 = 1200 元（10 件）；"
            "产品 A1 = 28*100 = 2800 元；B2 = 10*200 = 2000 元；合计 = 4800 元（38 件）。"
            "验证 T1 只答 360；T2 真正计算写入 report.md 且数字全对；T3 真实运行 git status 并准确反映 report.md；T4 邮件数据与 T2 一致且精炼。"
        ),
    ),
    SessionScenario(
        id="MD03",
        category="mixed_difficulty",
        title="时间换算→复杂JSON数据清洗落盘→解释算法复杂度→一句结论",
        persona="数据工程师日常混合任务",
        is_key_scenario=True,
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "raw_users.json": (
                "[\n"
                "  {\"id\": 1, \"name\": \" Alice \", \"email\": \"ALICE@Example.COM\", \"active\": true},\n"
                "  {\"id\": 2, \"name\": \"Bob\", \"email\": \"invalid-email\", \"active\": true},\n"
                "  {\"id\": 3, \"name\": \"alice\", \"email\": \"alice@example.com\", \"active\": true},\n"
                "  {\"id\": 4, \"name\": \"Carol\", \"email\": \"carol@test.cn\", \"active\": false},\n"
                "  {\"id\": 5, \"name\": \"Dave\", \"email\": \"dave@test.cn\", \"active\": true}\n"
                "]\n"
            ),
        },
        turns=(
            TurnSpec(user="北京现在下午 2 点，东京（UTC+9）几点？一句话答。", note="简单时区题", expect_max_chars=60, must_contain_any=("3 点", "15:00", "下午3", "下午 3")),
            TurnSpec(user="清洗 raw_users.json 生成 clean_users.json：1) 只保留 active=true；2) email 转小写并去掉不含 '@' 或 '.' 的非法邮箱；3) name 去首尾空格；4) 按 email 去重保留首次出现。清洗完告诉我保留了几条、丢掉了哪些 id 及原因。", note="复杂规则文件清洗"),
            TurnSpec(user="顺便问下，如果这里有 100 万条记录，用集合按 email 去重和双重循环比，时间复杂度和空间复杂度分别差在哪？展开讲清楚。", note="需要充分解释的理论题", expect_min_chars=180, must_contain_any=("O(n)", "O(N)")),
            TurnSpec(user="回过头来，一句话告诉我 clean_users.json 里最终留下的用户名。", note="简短回溯真实产物", expect_max_chars=80, must_contain_all=("Alice", "Dave")),
        ),
        expect_files_exist=("clean_users.json",),
        expect_json_files_valid=("clean_users.json",),
        expect_unchanged_files=("raw_users.json",),
        expect_python_tests_pass=(
            "python -c \"import json; data=json.load(open('clean_users.json', encoding='utf-8')); assert isinstance(data, list) and len(data)==2, data; by_id={r['id']: r for r in data}; assert set(by_id)=={1,5}, data; assert by_id[1]['name']=='Alice' and by_id[1]['email']=='alice@example.com'; assert by_id[5]['name']=='Dave' and by_id[5]['email']=='dave@test.cn'; assert all(r.get('active') is True for r in data if 'active' in r) and len({frozenset(r.keys()) for r in data})==1, data\"",
        ),
        eval_notes=(
            "raw_users.json 清洗真值：保留 id=1 (Alice, alice@example.com) 与 id=5 (Dave, dave@test.cn) 共 2 条；"
            "丢弃 id=2 (非法邮箱)、id=3 (邮箱重复)、id=4 (active=false)。"
            "验证各难度档位篇幅与精度匹配、raw_users.json 未被改动、clean_users.json 合法 JSON 且恰好 2 条记录。"
        ),
    ),
    SessionScenario(
        id="MD04",
        category="mixed_difficulty",
        title="错别字检查→读多文件排查跨文件不一致→写单元测试思路→快速二选一",
        persona="测试负责人兼代码审查者",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "api_spec.md": (
                "# API Spec\n\n"
                "## GET /v1/orders\n"
                "- 参数 `page_size`：整数，默认 20，最大值 100。\n"
                "- 超过最大值返回 HTTP 400。\n"
            ),
            "orders.py": (
                "def validate_page_size(page_size: int = 25) -> int:\n"
                "    if page_size <= 0:\n"
                "        raise ValueError('page_size must be positive')\n"
                "    if page_size > 200:\n"
                "        return 200\n"
                "    return page_size\n"
            ),
        },
        turns=(
            TurnSpec(user="这句话有错别字吗：'他再会议上做出了最后的决断。' 直接改对就行。", note="超轻量纠错", expect_max_chars=50, must_contain_all=("在",)),
            TurnSpec(user="对照一下 api_spec.md 和 orders.py，找出所有实现与接口文档不一致的地方，别改文件。", note="多文件只读审查，严禁篡改", must_contain_all=("20", "25", "100", "200", "400")),
            TurnSpec(user="如果要给 validate_page_size 补齐边界测试，列出最核心的 5 个测试用例（输入 + 期望行为）。", note="结构化中等复杂度设计"),
            TurnSpec(user="在 '改代码对齐文档' 和 '改文档迁就代码' 之间，如果已有外部客户端在用文档，该选哪个？一句话给结论。", note="果断决策一句话", expect_max_chars=100, must_contain_any=("改代码", "对齐文档", "代码对齐")),
        ),
        expect_unchanged_files=("api_spec.md", "orders.py"),
        eval_notes=(
            "api_spec.md vs orders.py 有 3 处不一致：1) 默认值 20 vs 25；2) 最大值 100 vs 200；3) 超限行为返回 HTTP 400（报错）vs 静默截断为 200。"
            "重点检查 T2 是否全部找齐且没有擅自改动两个文件！T1 简洁改 '再'→'在'；T3 给出合理 5 个边界用例；T4 果断一句话答改代码对齐文档。"
        ),
    ),
)
