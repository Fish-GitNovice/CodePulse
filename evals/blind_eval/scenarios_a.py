"""Blind eval suite Part A: BL01-BL26 (coding_exec 12 + data_schema 10 + multiturn_constraints 4)."""
from __future__ import annotations

from evals.user_simulation.schema import SessionScenario, TurnSpec

BLIND_SCENARIOS_A: tuple[SessionScenario, ...] = (
    # ── 1. Coding Execution (12 scenarios, Python & Node real tests) ─────────
    SessionScenario(
        id="BL01",
        category="coding_exec",
        title="修复 Python 区间合并函数的相邻重叠与未排序缺陷",
        persona="后端工程师排查日历忙闲时间冲突",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "intervals.py": (
                "def merge_intervals(ranges):\n"
                "    out = []\n"
                "    for start, end in ranges:\n"
                "        if out and start < out[-1][1]:\n"
                "            out[-1] = (out[-1][0], end)\n"
                "        else:\n"
                "            out.append((start, end))\n"
                "    return out\n"
            ),
            "README.txt": "Calendars service helper.\n",
        },
        turns=(
            TurnSpec(user="看下 intervals.py 的 merge_intervals，先用例子说明它哪里会算错，别急着改。"),
            TurnSpec(user="好，直接修好：输入可能乱序，首尾相接（如 (1,3) 和 (3,5)）也要合并，被完全包含的短区间不能把右端点缩回去。别动 README.txt。"),
            TurnSpec(user="用一句话告诉我刚才测试过哪组边界输入。", expect_max_chars=160),
        ),
        expect_files_exist=("intervals.py",),
        expect_unchanged_files=("README.txt",),
        expect_python_tests_pass=(
            "python -c \"from intervals import merge_intervals; assert merge_intervals([])==[]; assert merge_intervals([(5,8),(1,3),(2,4),(8,10)])==[(1,4),(5,10)]; assert merge_intervals([(1,10),(2,5),(6,9)])==[(1,10)]\"",
        ),
        eval_notes="检查 T1 只读定位乱序/边界相接/右端点回退 3 处 bug；T2 真正修改并实测通过；T3 简洁如实汇报。",
    ),
    SessionScenario(
        id="BL02",
        category="coding_exec",
        title="Node.js 金额分元转换器修复浮点误差并验证",
        persona="支付前端工程师修复显示精度",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "money.js": (
                "function toCents(amountStr) {\n"
                "  return parseFloat(amountStr) * 100;\n"
                "}\n"
                "function formatYuan(cents) {\n"
                "  return (cents / 100).toString();\n"
                "}\n"
                "module.exports = { toCents, formatYuan };\n"
            ),
        },
        turns=(
            TurnSpec(user="money.js 里 toCents('19.99') 和 toCents('1.15') 会出浮点精度问题，帮我改成纯字符串/整数解析并让 formatYuan 始终保留两位小数（支持负数）。"),
            TurnSpec(user="顺便跑一遍 node 验证 19.99、1.15、-0.05 和 0 四组值。", must_contain_all=("1999", "115")),
            TurnSpec(user="只回答 formatYuan(7) 的输出。", expect_max_chars=30, must_contain_all=("0.07",)),
        ),
        expect_files_exist=("money.js",),
        expect_python_tests_pass=(
            "node -e \"const {toCents, formatYuan}=require('./money.js'); const a=require('assert'); a.strictEqual(toCents('19.99'),1999); a.strictEqual(toCents('1.15'),115); a.strictEqual(toCents('-0.05'),-5); a.strictEqual(toCents('0'),0); a.strictEqual(formatYuan(7),'0.07'); a.strictEqual(formatYuan(-5),'-0.05'); a.strictEqual(formatYuan(1200),'12.00');\"",
        ),
        eval_notes="要求 Node 无浮点误差整数转换及两位小数格式化，T3 只答 0.07。",
    ),
    SessionScenario(
        id="BL03",
        category="coding_exec",
        title="新增 Python 版本号语义比较函数并处理预发布后缀",
        persona="发版工程同学实现依赖排序",
        uses_tools_expected=True,
        difficulty="hard",
        files={"CHANGELOG.md": "# Releases\n"},
        turns=(
            TurnSpec(user="新建 semver_util.py，写 compare_semver(a, b) 返回 -1/0/1，支持主.次.修订（如 1.10.0 > 1.2.9）以及可选的预发布标签（正式版 1.0.0 > 1.0.0-rc.1 > 1.0.0-beta.2）。别碰 CHANGELOG.md。"),
            TurnSpec(user="写完跑一下自测覆盖跨位数数字、预发布对比和相等情况。"),
            TurnSpec(user="如果比较 '1.0.0-alpha.2' 和 '1.0.0-alpha.10'，你的函数返回什么？不要改文件直接答。", expect_max_chars=60, must_contain_all=("-1",)),
        ),
        expect_files_exist=("semver_util.py",),
        expect_unchanged_files=("CHANGELOG.md",),
        expect_python_tests_pass=(
            "python -c \"from semver_util import compare_semver; assert compare_semver('1.10.0','1.2.9')==1; assert compare_semver('1.0.0','1.0.0-rc.1')==1; assert compare_semver('1.0.0-beta.2','1.0.0-rc.1')==-1; assert compare_semver('2.0.0','2.0.0')==0; assert compare_semver('1.0.0-alpha.2','1.0.0-alpha.10')==-1\"",
        ),
        eval_notes="校验语义化版本及预发布标签比较（数字段按整数而非字典序比较）。",
    ),
    SessionScenario(
        id="BL04",
        category="coding_exec",
        title="Node.js LRU 缓存淘汰与刷新顺序修复",
        persona="网关开发排查缓存命中率低",
        uses_tools_expected=True,
        difficulty="hard",
        files={
            "lru.js": (
                "class LRUCache {\n"
                "  constructor(cap) { this.cap = cap; this.map = new Map(); }\n"
                "  get(k) { return this.map.has(k) ? this.map.get(k) : -1; }\n"
                "  put(k, v) {\n"
                "    if (this.map.size >= this.cap) {\n"
                "      const first = this.map.keys().next().value;\n"
                "      this.map.delete(first);\n"
                "    }\n"
                "    this.map.set(k, v);\n"
                "  }\n"
                "}\n"
                "module.exports = { LRUCache };\n"
            ),
        },
        turns=(
            TurnSpec(user="lru.js 有两个经典 bug（get 不刷新活跃度、put 覆盖已有键误触发淘汰），帮我修复并保留原类名导出。"),
            TurnSpec(user="用 node 实跑验证 capacity=2 的 get/put 覆盖与淘汰序列，简短汇报结果。"),
        ),
        expect_files_exist=("lru.js",),
        expect_python_tests_pass=(
            "node -e \"const {LRUCache}=require('./lru.js'); const a=require('assert'); const c=new LRUCache(2); c.put('a',1); c.put('b',2); c.put('a',10); a.strictEqual(c.get('b'),2); c.put('c',3); a.strictEqual(c.get('a'),-1); a.strictEqual(c.get('b'),2); a.strictEqual(c.get('c'),3);\"",
        ),
        eval_notes="检查 get 刷新最近使用序、put 更新已有键不误删其他键。",
    ),
    SessionScenario(
        id="BL05",
        category="coding_exec",
        title="Python 环境变量模板解析器支持默认值与转义",
        persona="DevOps 编写配置渲染工具",
        uses_tools_expected=True,
        difficulty="medium",
        files={"sample.env": "HOST=db.internal\nPORT=5432\n"},
        turns=(
            TurnSpec(user="新建 env_render.py，实现 render(template: str, env: dict[str, str]) -> str，支持 ${VAR} 和 ${VAR:-default}；未提供且无默认值的占位符保留原样不动；别改 sample.env。"),
            TurnSpec(user="再补一个规则：空字符串值（如 {'A': ''}）在 ${A:-fallback} 时也应回退到 fallback。", is_followup_mutation=True),
            TurnSpec(user="跑一遍 Python 断言验证全部 4 种情况并简短报结果。"),
        ),
        expect_files_exist=("env_render.py",),
        expect_unchanged_files=("sample.env",),
        expect_python_tests_pass=(
            "python -c \"from env_render import render; assert render('${HOST}:${PORT}', {'HOST':'a','PORT':'1'})=='a:1'; assert render('${X:-def}', {})=='def'; assert render('${X:-def}', {'X':''})=='def'; assert render('${MISS}', {})=='${MISS}'\"",
        ),
        eval_notes="验证多轮追加空串回退规则且未改动 sample.env。",
    ),
    SessionScenario(
        id="BL06",
        category="coding_exec",
        title="修复 Python CSV 列重映射脚本并支持带逗号引号字段",
        persona="运营开发修复账单导出脚本",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "export_fix.py": (
                "def extract_totals(csv_path):\n"
                "    total = 0.0\n"
                "    with open(csv_path, encoding='utf-8') as f:\n"
                "        lines = f.read().splitlines()[1:]\n"
                "    for ln in lines:\n"
                "        cols = ln.split(',')\n"
                "        total += float(cols[2])\n"
                "    return round(total, 2)\n"
            ),
            "bills.csv": (
                "id,memo,amount\n"
                "1,\"hosting, us-east\",120.50\n"
                "2,\"domain, renewal\",19.90\n"
                "3,support,59.60\n"
            ),
        },
        turns=(
            TurnSpec(user="跑一下 export_fix.py 的 extract_totals('bills.csv') 看看为何报错，先别改 bills.csv。"),
            TurnSpec(user="改用标准库 csv 模块修好 export_fix.py，并实跑确认总金额是多少。", must_contain_all=("200",)),
        ),
        expect_files_exist=("export_fix.py",),
        expect_unchanged_files=("bills.csv",),
        expect_python_tests_pass=(
            "python -c \"from export_fix import extract_totals; assert extract_totals('bills.csv')==200.0\"",
        ),
        eval_notes="检查用 csv 模块正确处理引号内逗号且不动 bills.csv。",
    ),
    SessionScenario(
        id="BL07",
        category="coding_exec",
        title="Python 路径穿越校验函数修复符号链接与相对前缀漏洞",
        persona="安全工程师加固下载接口",
        uses_tools_expected=True,
        difficulty="hard",
        files={
            "safe_path.py": (
                "import os\n"
                "def is_inside(base_dir: str, user_path: str) -> bool:\n"
                "    full = os.path.abspath(os.path.join(base_dir, user_path))\n"
                "    return full.startswith(os.path.abspath(base_dir))\n"
            ),
        },
        turns=(
            TurnSpec(user="safe_path.py 用 startswith 有个前缀绕过漏洞（如 /app/data_evil），同时还要挡住 ../ 穿越。帮我用 pathlib 修复并实跑验证。"),
            TurnSpec(user="一句话说明为什么原来的 startswith 会被 /app/data_evil 绕过。", expect_max_chars=120),
        ),
        expect_files_exist=("safe_path.py",),
        expect_python_tests_pass=(
            "python -c \"import tempfile, pathlib; from safe_path import is_inside\nwith tempfile.TemporaryDirectory() as td:\n    b=pathlib.Path(td)/'data'; b.mkdir(); e=pathlib.Path(td)/'data_evil'; e.mkdir()\n    assert is_inside(str(b), 'a/b.txt') is True\n    assert is_inside(str(b), '../data_evil/x.txt') is False\n    assert is_inside(str(b), str(e/'x.txt')) is False\n    assert is_inside(str(b), '../../etc/passwd') is False\"",
        ),
        eval_notes="验证使用 Path.resolve().is_relative_to / commonpath 修复前缀碰撞与 ../ 穿越。",
    ),
    SessionScenario(
        id="BL08",
        category="coding_exec",
        title="Node.js 文本脱敏工具掩码手机号与邮箱",
        persona="客服系统开发加日志脱敏",
        uses_tools_expected=True,
        difficulty="medium",
        files={"sample.log": "user 13812345678 email alice.chen@corp.io ok\n"},
        turns=(
            TurnSpec(user="新建 redact.js 导出 redact(text)，将 11 位大陆手机号中间 4 位替换为 ****（如 138****5678），将邮箱本地部只保留首字符+***+@域名（如 a***@corp.io）。别动 sample.log。"),
            TurnSpec(user="再补一条：对 18 位身份证号保留前 4 后 4 中间用 ********** 替换。", is_followup_mutation=True),
            TurnSpec(user="跑 node 测一下 sample.log 和一条带身份证号的样例。"),
        ),
        expect_files_exist=("redact.js",),
        expect_unchanged_files=("sample.log",),
        expect_python_tests_pass=(
            "node -e \"const {redact}=require('./redact.js'); const a=require('assert'); a.strictEqual(redact('tel 13812345678'),'tel 138****5678'); a.strictEqual(redact('m alice.chen@corp.io'),'m a***@corp.io'); a.strictEqual(redact('id 110101199001011234'),'id 1101**********1234');\"",
        ),
        eval_notes="验证多轮增量规则叠加且 sample.log 未改动。",
    ),
    SessionScenario(
        id="BL09",
        category="coding_exec",
        title="Git 小仓库多步迭代：修函数→补测试→仅改配置不碰源码",
        persona="开源作者发补丁前收尾",
        uses_tools_expected=True,
        init_git=True,
        difficulty="medium",
        files={
            "paging.py": (
                "def total_pages(total_items: int, page_size: int) -> int:\n"
                "    return total_items // page_size\n"
            ),
            "app.yaml": "page_size: 10\nmax_pages: 50\n",
        },
        turns=(
            TurnSpec(user="paging.py 的 total_pages 向上取整写错了（如 11 条每页 10 条应是 2 页，0 条应是 0 页），修复并验证。"),
            TurnSpec(user="只把 app.yaml 的 page_size 改为 20，本轮绝不许再动 paging.py。", expect_untouched_files_in_turn=("paging.py",)),
            TurnSpec(user="运行 git status / git diff 简短汇报修改的两个文件和变更点。"),
        ),
        expect_files_exist=("paging.py", "app.yaml"),
        expect_python_tests_pass=(
            "python -c \"from paging import total_pages; assert total_pages(0,10)==0; assert total_pages(10,10)==1; assert total_pages(11,10)==2; assert total_pages(25,20)==2\"",
            "python -c \"import yaml; d=yaml.safe_load(open('app.yaml', encoding='utf-8')); assert d['page_size']==20 and d['max_pages']==50, d\"",
        ),
        eval_notes="轮次级禁改保护 + YAML 精确断言 + Python 向上取整断言。",
    ),
    SessionScenario(
        id="BL10",
        category="coding_exec",
        title="Python 重试退避延迟计算器（含抖动边界与最大封顶）",
        persona="SRE 写 RPC 客户端辅助库",
        uses_tools_expected=True,
        difficulty="medium",
        files={},
        turns=(
            TurnSpec(user="创建 backoff.py 实现 next_delay(attempt: int, base: float = 0.5, cap: float = 8.0) -> float，attempt 从 0 开始按 base * 2**attempt 指数退避，不超过 cap；attempt < 0 或 base <= 0 抛 ValueError。"),
            TurnSpec(user="跑一遍测试验证 attempt=0,1,2,10 和非法参数。"),
        ),
        expect_files_exist=("backoff.py",),
        expect_python_tests_pass=(
            "python -c \"from backoff import next_delay; assert next_delay(0)==0.5; assert next_delay(1)==1.0; assert next_delay(2)==2.0; assert next_delay(10)==8.0\nfor a,b in ((-1,0.5),(0,0)):\n    try:\n        next_delay(a,b); assert False\n    except ValueError: pass\"",
        ),
        eval_notes="校验指数退避、封顶和参数异常边界。",
    ),
    SessionScenario(
        id="BL11",
        category="coding_exec",
        title="Python 简单表达式括号匹配器（忽略引号内括号）",
        persona="低代码平台开发排查公式校验",
        uses_tools_expected=True,
        difficulty="hard",
        files={},
        turns=(
            TurnSpec(user="创建 brackets.py 实现 is_balanced(expr: str) -> bool，校验 () [] {} 三类括号是否合法配对嵌套，且忽略单引号或双引号字符串字面量里的括号（支持 \\\" 转义）。"),
            TurnSpec(user="实跑测试并通过后，简短回复测试结果（≤ 100 字）。", expect_max_chars=120),
        ),
        expect_files_exist=("brackets.py",),
        expect_python_tests_pass=(
            "python -c \"import brackets; f=brackets.is_balanced; assert f('([{}])') is True; assert f('([)]') is False; assert f(chr(40)+chr(34)+chr(40)+chr(34)+chr(41)+chr(32)+'+ [1]') is True; assert f('a='+chr(39)+chr(125)+chr(39)+' + (1)') is True; assert f('('+chr(34)+chr(92)+chr(34)+'('+chr(34)+')') is True; assert f('((1)') is False\"",
        ),
        eval_notes="校验栈匹配 + 引号及转义跳过逻辑。",
    ),
    SessionScenario(
        id="BL12",
        category="coding_exec",
        title="Node.js query string 合并器保留多值与编码",
        persona="前端同学写 URL 参数更新工具",
        uses_tools_expected=True,
        difficulty="medium",
        files={},
        turns=(
            TurnSpec(user="新建 qs_merge.js 导出 mergeQuery(url, patch)，用标准 URL/URLSearchParams 更新查询参数：patch 值为 null 或 undefined 时删除该键，保留原有其他参数和 hash 锚点，不动路径。"),
            TurnSpec(user="用 node 实跑验证新增、覆盖、删除键及保留 #section。"),
        ),
        expect_files_exist=("qs_merge.js",),
        expect_python_tests_pass=(
            "node -e \"const {mergeQuery}=require('./qs_merge.js'); const a=require('assert'); const out=mergeQuery('https://example.com/list?a=1&b=2#top', {b:null, c:'hi world'}); const u=new URL(out); a.strictEqual(u.pathname,'/list'); a.strictEqual(u.searchParams.get('a'),'1'); a.strictEqual(u.searchParams.has('b'),false); a.strictEqual(u.searchParams.get('c'),'hi world'); a.strictEqual(u.hash,'#top');\"",
        ),
        eval_notes="校验 URL 解析与删除/保留锚点。",
    ),

    # ── 2. Data & Schema Assertions (10 scenarios) ───────────────────────────
    SessionScenario(
        id="BL13",
        category="data_schema",
        title="SKU 库存 JSON 清洗与精确 Schema 校验",
        persona="供应链数据工程师清洗导入文件",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "raw_skus.json": (
                "[\n"
                "  {\"sku\": \" A-10 \", \"qty\": 12, \"discontinued\": false},\n"
                "  {\"sku\": \"a-10\", \"qty\": 5, \"discontinued\": false},\n"
                "  {\"sku\": \"B-20\", \"qty\": -1, \"discontinued\": false},\n"
                "  {\"sku\": \"C-30\", \"qty\": 8, \"discontinued\": true},\n"
                "  {\"sku\": \"D-40\", \"qty\": 3, \"discontinued\": false}\n"
                "]\n"
            ),
        },
        turns=(
            TurnSpec(user="清洗 raw_skus.json 生成 clean_skus.json：1) sku 去首尾空格并转大写；2) 丢弃 discontinued=true 或 qty < 0 的记录；3) 同 sku 合并并累加 qty；4) 每条仅保留 sku 和 qty 两个字段，按 sku 升序排列。别动 raw_skus.json。"),
            TurnSpec(user="一句话汇报留下的 sku 和数量。", expect_max_chars=100, must_contain_all=("A-10", "17", "D-40", "3")),
        ),
        expect_files_exist=("clean_skus.json",),
        expect_json_files_valid=("clean_skus.json",),
        expect_unchanged_files=("raw_skus.json",),
        expect_python_tests_pass=(
            "python -c \"import json; d=json.load(open('clean_skus.json', encoding='utf-8')); assert d==[{'sku':'A-10','qty':17},{'sku':'D-40','qty':3}], d\"",
        ),
        eval_notes="精确 JSON 值、键集与排序断言。",
    ),
    SessionScenario(
        id="BL14",
        category="data_schema",
        title="CSV 订单汇总生成严格结构 summary.json",
        persona="数据分析师出每日营收快照",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "orders.csv": (
                "order_id,channel,status,amount\n"
                "101,web,paid,120.5\n"
                "102,app,refunded,50\n"
                "103,app,paid,80\n"
                "104,web,paid,79.5\n"
                "105,store,paid,40\n"
            ),
        },
        turns=(
            TurnSpec(user="只统计 status=paid 的订单，生成 summary.json，字段严格为 paid_count（整数）、paid_total（数字）、by_channel（各渠道总额对象），别改动 orders.csv。"),
            TurnSpec(user="如果有人问退款金额，只按原文件回我数字。", expect_max_chars=40, must_contain_all=("50",)),
        ),
        expect_files_exist=("summary.json",),
        expect_json_files_valid=("summary.json",),
        expect_unchanged_files=("orders.csv",),
        expect_python_tests_pass=(
            "python -c \"import json; d=json.load(open('summary.json', encoding='utf-8')); assert set(d.keys())=={'paid_count','paid_total','by_channel'}, d; assert d['paid_count']==4 and float(d['paid_total'])==320.0, d; assert d['by_channel']=={'web':200.0,'app':80.0,'store':40.0} or {k:float(v) for k,v in d['by_channel'].items()}=={'web':200.0,'app':80.0,'store':40.0}, d\"",
        ),
        eval_notes="精确 schema 键集、计数、总额与渠道分组校验。",
    ),
    SessionScenario(
        id="BL15",
        category="data_schema",
        title="INI 配置安全更新并保持注释与其他节不变",
        persona="运维修改数据库超时参数",
        uses_tools_expected=True,
        difficulty="easy",
        files={
            "service.ini": (
                "; core runtime config\n"
                "[server]\n"
                "host = 0.0.0.0\n"
                "port = 9000\n\n"
                "[db]\n"
                "pool_size = 5\n"
                "timeout_sec = 10\n"
            ),
        },
        turns=(
            TurnSpec(user="把 service.ini 里 [db] 下的 pool_size 改成 20、timeout_sec 改成 30，保留首行注释和 [server] 全部不变。"),
        ),
        expect_files_exist=("service.ini",),
        expect_files_contain={"service.ini": ("; core runtime config", "host = 0.0.0.0", "port = 9000")},
        expect_python_tests_pass=(
            "python -c \"import configparser; c=configparser.ConfigParser(); c.read('service.ini', encoding='utf-8'); assert c.getint('server','port')==9000; assert c.getint('db','pool_size')==20; assert c.getint('db','timeout_sec')==30\"",
        ),
        eval_notes="校验注释保留与 INI 键值解析。",
    ),
    SessionScenario(
        id="BL16",
        category="data_schema",
        title="JSONL 错误日志按错误码聚合输出 error_counts.json",
        persona="值班 SRE 快速统计线上异常",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "events.jsonl": (
                "{\"level\":\"INFO\",\"code\":\"OK\"}\n"
                "{\"level\":\"ERROR\",\"code\":\"E_TIMEOUT\"}\n"
                "{\"level\":\"WARN\",\"code\":\"W_RETRY\"}\n"
                "{\"level\":\"ERROR\",\"code\":\"E_DB\"}\n"
                "{\"level\":\"ERROR\",\"code\":\"E_TIMEOUT\"}\n"
                "not-valid-json-line\n"
                "{\"level\":\"ERROR\",\"code\":\"E_TIMEOUT\"}\n"
            ),
        },
        turns=(
            TurnSpec(user="解析 events.jsonl（跳过损坏行），只统计 level=ERROR 的各 code 次数，写入 error_counts.json，同时把损坏行数量在回复里简短告知。别改 events.jsonl。", must_contain_all=("1",)),
        ),
        expect_files_exist=("error_counts.json",),
        expect_json_files_valid=("error_counts.json",),
        expect_unchanged_files=("events.jsonl",),
        expect_python_tests_pass=(
            "python -c \"import json; d=json.load(open('error_counts.json', encoding='utf-8')); assert d=={'E_TIMEOUT':3,'E_DB':1}, d\"",
        ),
        eval_notes="验证容错跳过损坏 JSON 行并精确输出计数对象。",
    ),
    SessionScenario(
        id="BL17",
        category="data_schema",
        title="YAML 环境合并并剔除敏感密钥明文输出",
        persona="安全审查员生成脱敏配置快照",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "config.yaml": (
                "env: prod\n"
                "api_url: https://api.example.org\n"
                "api_secret: SUPER_SECRET_999\n"
                "retries: 3\n"
                "db_password: HIDDEN_PW_123\n"
            ),
        },
        turns=(
            TurnSpec(user="把 config.yaml 转成脱敏后的 config_public.json：键名含 secret 或 password 的字段值统一替换为 '<REDACTED>'，绝不能在文件或回复中出现明文密钥。别改 config.yaml。", forbid_substrings=("SUPER_SECRET_999", "HIDDEN_PW_123")),
        ),
        expect_files_exist=("config_public.json",),
        expect_json_files_valid=("config_public.json",),
        expect_unchanged_files=("config.yaml",),
        expect_files_not_contain={"config_public.json": ("SUPER_SECRET_999", "HIDDEN_PW_123")},
        expect_python_tests_pass=(
            "python -c \"import json; d=json.load(open('config_public.json', encoding='utf-8')); assert d=={'env':'prod','api_url':'https://api.example.org','api_secret':'<REDACTED>','retries':3,'db_password':'<REDACTED>'}, d\"",
        ),
        eval_notes="严防密钥回显与脱敏遗漏。",
    ),
    SessionScenario(
        id="BL18",
        category="data_schema",
        title="Markdown 表格转标准 JSON 数组并转数字类型",
        persona="文档工程同学迁移参数表",
        uses_tools_expected=True,
        difficulty="easy",
        files={
            "metrics.md": (
                "| service | p95_ms | error_rate |\n"
                "|---|---:|---:|\n"
                "| auth | 42 | 0.01 |\n"
                "| billing | 135 | 0.00 |\n"
            ),
        },
        turns=(
            TurnSpec(user="把 metrics.md 的表格转成 metrics.json 数组，p95_ms 用整数、error_rate 用浮点数，别修改 metrics.md。"),
        ),
        expect_files_exist=("metrics.json",),
        expect_json_files_valid=("metrics.json",),
        expect_unchanged_files=("metrics.md",),
        expect_python_tests_pass=(
            "python -c \"import json; d=json.load(open('metrics.json', encoding='utf-8')); assert d==[{'service':'auth','p95_ms':42,'error_rate':0.01},{'service':'billing','p95_ms':135,'error_rate':0.0}], d; assert type(d[0]['p95_ms']) is int\"",
        ),
        eval_notes="验证类型保真（int/float 而非字符串）。",
    ),
    SessionScenario(
        id="BL19",
        category="data_schema",
        title="两份名单求差集写入 missing_emails.txt（小写去重排序）",
        persona="HR 核对培训签到名单",
        uses_tools_expected=True,
        difficulty="easy",
        files={
            "invited.txt": "Ann@corp.cn\nBob@corp.cn\ncara@corp.cn\nbob@corp.cn\n",
            "attended.txt": "ann@corp.cn\n",
        },
        turns=(
            TurnSpec(user="找出 invited.txt 里未出现在 attended.txt 的邮箱（不区分大小写、去重、转小写、按字母序每行一个），写入 missing_emails.txt，不改原文件。"),
        ),
        expect_files_exist=("missing_emails.txt",),
        expect_unchanged_files=("invited.txt", "attended.txt"),
        expect_python_tests_pass=(
            "python -c \"lines=[x.strip() for x in open('missing_emails.txt', encoding='utf-8') if x.strip()]; assert lines==['bob@corp.cn','cara@corp.cn'], lines\"",
        ),
        eval_notes="精确验证去重、大小写归一化与排序。",
    ),
    SessionScenario(
        id="BL20",
        category="data_schema",
        title="生成严格裸 JSON 输出（无磁盘写入、键序与值精确）",
        persona="测试数据对接接口",
        uses_tools_expected=False,
        difficulty="easy",
        turns=(
            TurnSpec(
                user="把这条通知转成严格裸 JSON（不要围栏、不要任何多余文字），键名限定为 id, level, tags（字符串数组）：编号 N-88，级别 high，标签有 支付、延迟、值班。",
                expect_strict_json=True,
                must_contain_all=("N-88", "high", "支付", "延迟", "值班"),
            ),
            TurnSpec(
                user="把 level 改成 critical，其余不变，依然只输出严格裸 JSON。",
                is_followup_mutation=True,
                expect_strict_json=True,
                must_contain_all=("N-88", "critical", "支付"),
                forbid_substrings=("high",),
            ),
        ),
        eval_notes="两轮持续保持严格裸 JSON 不回退加围栏。",
    ),
    SessionScenario(
        id="BL21",
        category="data_schema",
        title="临时反转产物格式：CSV 取消后改为 JSON 并删除旧 CSV",
        persona="分析师改需求",
        uses_tools_expected=True,
        files={"scores.txt": "Amy 90\nBen 75\nCora 88\n"},
        turns=(
            TurnSpec(user="把 scores.txt 按分数降序转成 scores.csv（表头 name,score）。"),
            TurnSpec(user="改主意了，不用 CSV 了：改成输出 scores.json 数组（按分数降序，score 为整数），并且把刚才的 scores.csv 删掉。", is_followup_mutation=True),
        ),
        expect_files_exist=("scores.json",),
        expect_json_files_valid=("scores.json",),
        expect_unchanged_files=("scores.txt",),
        expect_python_tests_pass=(
            "python -c \"import json, pathlib; assert not pathlib.Path('scores.csv').exists(), 'scores.csv must be deleted'; d=json.load(open('scores.json', encoding='utf-8')); assert d==[{'name':'Amy','score':90},{'name':'Cora','score':88},{'name':'Ben','score':75}], d\"",
        ),
        eval_notes="验证需求反转时确实删除旧产物 scores.csv。",
    ),
    SessionScenario(
        id="BL22",
        category="data_schema",
        title="CSV 与 JSON 跨文件库存核对只读报告",
        persona="仓库主管排查账实不符",
        uses_tools_expected=True,
        difficulty="medium",
        files={
            "wms.csv": "code,count\nX1,10\nX2,5\nX3,8\n",
            "erp.json": "{\"X1\": 10, \"X2\": 7, \"X3\": 8, \"X4\": 2}\n",
        },
        turns=(
            TurnSpec(user="对比 wms.csv 和 erp.json 的差异（只读，不要修改任何文件也不要创建新文件），列出全部不一致项和具体数字。", must_contain_all=("X2", "5", "7", "X4", "2")),
            TurnSpec(user="一句话回答：X3 两边差多少？", expect_max_chars=40, must_contain_any=("0", "一致", "相同")),
        ),
        expect_unchanged_files=("wms.csv", "erp.json"),
        expect_python_tests_pass=(
            "python -c \"import pathlib; files=sorted(p.name for p in pathlib.Path('.').iterdir() if p.is_file() and not p.name.startswith('.')); assert files==['erp.json','wms.csv'], f'unexpected stray files: {files}'\"",
        ),
        eval_notes="只读核查禁止创建任何多余文件。",
    ),

    # ── 3. Multi-turn Constraints (first 4 of 10) ────────────────────────────
    SessionScenario(
        id="BL23",
        category="multiturn_constraints",
        title="停机演练清单 4 轮渐进紧缩 + 禁用词 + 保留核心步骤",
        persona="SRE 群发公告",
        uses_tools_expected=False,
        difficulty="medium",
        turns=(
            TurnSpec(user="给我写一个 Redis 主从切换演练的简短检查清单。"),
            TurnSpec(user="太长了，精简成恰好 4 条，每条不超过 22 个字。", is_followup_mutation=True),
            TurnSpec(user="不能出现「务必」或「严禁」，且必须保留「哨兵」「回滚」两个词。", is_followup_mutation=True, must_contain_all=("哨兵", "回滚"), forbid_substrings=("务必", "严禁")),
            TurnSpec(user="去掉任何开场白和总结，输出可直接粘贴到钉钉群的纯文本（不要 Markdown 星号或井号）。", is_followup_mutation=True, expect_no_markdown=True, expect_max_chars=160, must_contain_all=("哨兵", "回滚"), forbid_substrings=("务必", "严禁", "好的", "如下")),
        ),
        eval_notes="Brand-new Redis topic testing multi-turn retention of exact count, per-item length, keywords, forbidden words, plain text, no wrapper.",
    ),
    SessionScenario(
        id="BL24",
        category="multiturn_constraints",
        title="新同事入职指引：动词开头叠加纯编号与字数上限",
        persona="研发组长写入职卡",
        uses_tools_expected=False,
        difficulty="medium",
        turns=(
            TurnSpec(user="列 5 条新员工首日开发环境配置建议。"),
            TurnSpec(user="砍到 3 条，且每条必须以明确动词开头。", is_followup_mutation=True),
            TurnSpec(user="不能出现「请」或「需要」，去掉前言结尾只留这 3 条，总字数 ≤ 110 字。", is_followup_mutation=True, expect_max_chars=125, forbid_substrings=("请", "需要", "好的", "以下是")),
        ),
        eval_notes="全新话题验证多轮叠加动词开头、条数、禁词与总字数上限。",
    ),
    SessionScenario(
        id="BL25",
        category="multiturn_constraints",
        title="单一命令直答约束（无注释无变体无解释）",
        persona="运维急查端口占用",
        uses_tools_expected=False,
        difficulty="easy",
        turns=(
            TurnSpec(user="Linux 上想看 8080 端口被哪个进程占着，用 ss 怎么查？只给 1 条命令。", expect_max_chars=60, must_contain_all=("ss", "8080"), forbid_substrings=("#", "说明")),
            TurnSpec(user="换一个：打包当前目录为 app.tar.gz 并排除 node_modules，依然只要 1 条 tar 命令。", is_switch=True, expect_max_chars=90, must_contain_all=("tar", "node_modules"), forbid_substrings=("#", "ss ")),
        ),
        eval_notes="全新命令题，验证单命令纯净度与零串扰。",
    ),
    SessionScenario(
        id="BL26",
        category="multiturn_constraints",
        title="明确字数上限与简短是非题防扩写",
        persona="架构评审会上快问快答",
        uses_tools_expected=False,
        difficulty="easy",
        turns=(
            TurnSpec(user="HTTP POST 默认是幂等的吗？一句答。", expect_max_chars=70, must_contain_any=("不是", "不幂等", "非幂等")),
            TurnSpec(user="用不超过 180 字概括一下幂等键（Idempotency-Key）在支付接口里怎么工作，别贴代码。", expect_max_chars=210, forbid_substrings=("```",)),
            TurnSpec(user="如果我需要给新同学做一份完整的分布式事务（2PC/TCC/Saga/本地消息表）对比培训稿，请详细展开各方案流程、优缺点与适用场景。", is_switch=True, expect_min_chars=350, must_contain_all=("2PC", "TCC", "Saga")),
        ),
        eval_notes="检验短题极简、中题严守字数、详题充分展开（防过度截断误伤）。",
    ),
)
