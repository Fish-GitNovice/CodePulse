"""校验困难题集本身：空工作区必须判失败，参考解必须判通过。

判分器自己出错比模型答错更糟——会把「题有问题」算成「模型不行」。所以每道题都要
过两关：先确认没干活时判 False，再确认按规格做对时判 True。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from evals.harness import hard_coding, hard_office, hard_reason  # noqa: E402
from evals.harness.hard import TASKS  # noqa: E402

TOOLS = ["read", "write", "edit", "run", "find", "search"]


# ══ 参考解：编码题 ══════════════════════════════════════════════════

TTL_OK = '''from collections import OrderedDict


class TTLCache:
    def __init__(self, capacity, clock):
        self.capacity = capacity
        self.clock = clock
        self._items = OrderedDict()

    def _alive(self, key):
        item = self._items.get(key)
        if item is None:
            return None
        value, expires = item
        if self.clock() >= expires:
            del self._items[key]
            return None
        return value

    def get(self, key):
        value = self._alive(key)
        if value is None:
            return None
        self._items.move_to_end(key)
        return value

    def put(self, key, value, ttl):
        if self.capacity <= 0:
            return
        if ttl <= 0:
            self._items.pop(key, None)
            return
        if key in self._items:
            del self._items[key]
        else:
            self.purge()
            while len(self._items) >= self.capacity:
                self._items.popitem(last=False)
        self._items[key] = (value, self.clock() + ttl)

    def peek(self, key):
        item = self._items.get(key)
        if item is None:
            return None
        value, expires = item
        return None if self.clock() >= expires else value

    def purge(self):
        now = self.clock()
        dead = [key for key, (_, expires) in self._items.items() if now >= expires]
        for key in dead:
            del self._items[key]
        return len(dead)

    def __len__(self):
        return len(self._items)
'''

PARSER_OK = r'''import re


class ConfigError(Exception):
    def __init__(self, code, line):
        super().__init__(f"{code} at line {line}")
        self.code = code
        self.line = line


_ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}


def _unescape(body):
    out = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            nxt = body[index + 1]
            if nxt in _ESCAPES:
                out.append(_ESCAPES[nxt])
                index += 2
                continue
            out.append(char)
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _value(raw, line):
    text = raw.strip()
    if text.startswith('"'):
        index = 1
        body = []
        while index < len(text):
            char = text[index]
            if char == "\\" and index + 1 < len(text):
                body.append(text[index:index + 2])
                index += 2
                continue
            if char == '"':
                rest = text[index + 1:].strip()
                if rest:
                    raise ConfigError("unterminated_quote", line)
                return _unescape("".join(body))
            body.append(char)
            index += 1
        raise ConfigError("unterminated_quote", line)
    cut = text.find("#")
    if cut >= 0:
        text = text[:cut]
    return text.strip()


def parse_config(text):
    data = {}
    section = None
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            if not line.endswith("]"):
                raise ConfigError("bad_section", number)
            name = line[1:-1]
            if not re.fullmatch(r"[A-Za-z0-9_]+", name):
                raise ConfigError("bad_section", number)
            section = name
            continue
        if "=" not in line:
            raise ConfigError("missing_equals", number)
        key, _, raw_value = line.partition("=")
        key = key.strip()
        if not key or re.search(r"\s", key):
            raise ConfigError("invalid_key", number)
        full = f"{section}.{key}" if section else key
        if full in data:
            raise ConfigError("duplicate_key", number)
        data[full] = _value(raw_value, number)
    return data
'''

POOL_OK = '''import asyncio


class PoolError(Exception):
    def __init__(self, index, attempts):
        super().__init__(f"task {index} failed after {attempts} attempts")
        self.index = index
        self.attempts = attempts


async def run_pool(tasks, *, limit, retries=0, sleep=None):
    if limit < 1:
        raise ValueError("limit must be >= 1")
    wait = sleep or asyncio.sleep
    gate = asyncio.Semaphore(limit)
    results = [None] * len(tasks)
    failures = {}

    async def worker(index, factory):
        attempts = 0
        while True:
            attempts += 1
            try:
                async with gate:
                    results[index] = await factory()
                return
            except Exception:  # noqa: BLE001
                if attempts > retries:
                    failures[index] = PoolError(index, attempts)
                    return
                await wait(2 ** (attempts - 1))

    await asyncio.gather(*(worker(i, item) for i, item in enumerate(tasks)))
    if failures:
        raise failures[min(failures)]
    return results
'''

STATS_OK = '''from collections import Counter


def top_pairs(items, k):
    if k <= 0:
        return []
    freq = Counter(items)
    counts = {}
    for value, times in freq.items():
        if times >= 2:
            counts[(value, value)] = times * (times - 1) // 2
    values = list(freq)
    for i in range(len(values)):
        for j in range(i + 1, len(values)):
            a, b = values[i], values[j]
            key = (a, b) if a <= b else (b, a)
            counts[key] = freq[a] * freq[b]
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return ordered[:k]
'''


# ══ 参考解：办公题 ══════════════════════════════════════════════════

def _gold_model(root: Path) -> None:
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    rows = hard_office._clean_sales()
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "明细"
    fill = PatternFill("solid", fgColor="FFDDEBF7")
    for column, name in enumerate(["month", "product", "units", "unit_price", "revenue"], start=1):
        cell = sheet.cell(row=1, column=column, value=name)
        cell.font = Font(bold=True)
        cell.fill = fill
    for index, (month, product, units, price) in enumerate(rows, start=2):
        sheet.cell(row=index, column=1, value=month)
        sheet.cell(row=index, column=2, value=product)
        sheet.cell(row=index, column=3, value=units)
        sheet.cell(row=index, column=4, value=price)
        revenue = sheet.cell(row=index, column=5, value=f"=C{index}*D{index}")
        revenue.number_format = "#,##0.00"
    sheet.freeze_panes = "A2"

    summary = book.create_sheet("汇总")
    summary["A1"] = "product"
    summary["B1"] = "revenue"
    for index, product in enumerate("ABC", start=2):
        summary.cell(row=index, column=1, value=product)
        summary.cell(row=index, column=2,
                     value=f'=SUMIFS(明细!E:E,明细!B:B,A{index})')

    assumption = book.create_sheet("假设")
    assumption["A1"] = "growth_rate"
    assumption["B1"] = 0.08
    assumption["A2"] = "next_year_total"
    assumption["B2"] = "=SUM(汇总!B2:B4)*(1+B1)"
    book.save(root / "model.xlsx")

    total = round(sum(units * price for _, _, units, price in rows), 2)
    payload = {
        "total_revenue": total,
        "by_product": {p: round(sum(u * pr for _, prod, u, pr in rows if prod == p), 2) for p in "ABC"},
    }
    (root / "summary.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _gold_report(root: Path) -> None:
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    document = docx.Document()
    document.add_paragraph("2026 Q3 交付复盘报告", style="Title")

    document.add_heading("一、背景", level=1)
    for text in (
        "本季度结算链路完成了从灰度到全量的完整迁移。七月新版链路上线，覆盖三条业务线，"
        "日均处理订单约十二万笔，峰值时段集中在每日十点与二十点两个窗口。八月进入灰度阶段，"
        "旧链路保留作为回退路径，灰度比例按周递增，最终在九月初完成旧链路下线。整个过程没有"
        "出现数据丢失，但暴露出的问题集中在队列治理与配置发布两个环节，值得在下一季度重点投入。",
        "从业务结果看，迁移带来的收益是明确的：结算时延中位数从九百毫秒降到四百二十毫秒，"
        "对账任务的日终完成时间提前了约五十分钟。但收益之外，运维复杂度上升，补偿与对账两类任务"
        "共享资源的问题在八月被放大成一次真实故障，这也是本季度最需要复盘的部分。",
    ):
        document.add_paragraph(text)

    document.add_heading("二、问题", level=1)
    document.add_paragraph(
        "八月十四日的对账延迟是影响最大的一次故障，最长延迟四十七分钟，波及两千三百笔订单。"
        "根因并不复杂：补偿任务与对账任务共用同一个队列，峰值时互相阻塞，而队列积压没有任何"
        "监控覆盖。九月二日的配置发布把限流阈值误设为 0，六分钟内全量拒绝请求，影响四千一百笔"
        "订单。两次事故的共同点是告警缺失，监控只覆盖接口成功率，没有覆盖队列与配置这两类变更。"
    )
    bold = document.add_paragraph()
    bold.add_run("核心结论：两次事故都不是代码缺陷，而是变更与容量治理的缺口。").bold = True

    document.add_heading("三、改进", level=1)
    document.add_paragraph(
        "第一，队列按任务类型拆分，补偿任务使用独立队列与独立并发度，避免与对账争抢资源。"
        "第二，配置发布增加取值范围校验，限流阈值下限锁定为一，任何越界值在发布前被拒绝。"
        "第三，补齐队列积压与配置变更两类告警，阈值按历史 P99 设定，并在灰度环境先行验证。"
        "第四，把故障演练纳入季度例行，每季度至少一次故障注入，覆盖队列、配置与依赖超时三类场景。"
        "上述四项改进中，前两项已在九月完成并上线，后两项排入下季度第一个月，由平台组与业务组共同验收。"
        "验收标准不写「已完成」，而写可观测的结果：队列积压告警能在五分钟内触发，配置越界值在发布前被拒绝，"
        "故障演练能在不影响生产的前提下复现至少一类真实故障。只有这些指标达成，才算整改闭环。"
    )

    table = document.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    for cell, name in zip(table.rows[0].cells, ["编号", "问题", "影响", "负责人"]):
        cell.text = name
    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    tr_pr.append(OxmlElement("w:tblHeader"))
    for row in (
        ("INC-0814", "队列争抢导致对账延迟", "2300 笔订单延迟 47 分钟", "张岚"),
        ("INC-0902", "限流阈值误设为 0", "6 分钟全量拒绝，4100 笔", "李维"),
        ("INC-0721", "补偿任务重复执行", "重复扣款 12 笔", "王敏"),
        ("OBS-01", "监控未覆盖队列积压", "两次事故均未告警", "赵启"),
    ):
        cells = table.add_row().cells
        for cell, value in zip(cells, row):
            cell.text = value

    footer = document.sections[0].footer
    paragraph = footer.paragraphs[0]
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.add_run("第 ")
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instruction = OxmlElement("w:instrText")
    instruction.set(qn("xml:space"), "preserve")
    instruction.text = " PAGE "
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    paragraph._p.append(begin)
    paragraph._p.append(instruction)
    paragraph._p.append(end)
    paragraph.add_run(" 页")

    document.save(root / "report.docx")


def _gold_clean(root: Path) -> None:
    rows = hard_office._clean_rows()
    lines = ["order_id,date,category,amount,status"]
    for order_id, date, category, amount, status in rows:
        lines.append(f"{order_id},{date},{category},{amount:.2f},{status}")
    (root / "clean.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    net = round(sum(a if s == "paid" else -a for _, _, _, a, s in rows), 2)
    refunded = sum(1 for *_, s in rows if s == "refunded")
    by_category = {}
    for _, _, category, amount, status in rows:
        by_category[category] = by_category.get(category, 0.0) + (amount if status == "paid" else -amount)
    top = max(by_category.items(), key=lambda item: item[1])[0]
    (root / "report.md").write_text(
        f"订单数: {len(rows)}\n净额合计: {net:.2f}\n退款单数: {refunded}\n最高类别: {top}\n",
        encoding="utf-8",
    )

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        figure, axis = plt.subplots(figsize=(8, 4.5), dpi=110)
        names = list(by_category)
        axis.bar(names, [by_category[name] for name in names], color="#4d6bfe")
        axis.set_title("Net revenue by category")
        axis.set_xlabel("category")
        axis.set_ylabel("net (CNY)")
        figure.tight_layout()
        figure.savefig(root / "chart.png", facecolor="white")
        plt.close(figure)
    except ImportError:
        from PIL import Image, ImageDraw
        image = Image.new("RGB", (880, 495), "white")
        draw = ImageDraw.Draw(image)
        for index, (name, value) in enumerate(by_category.items()):
            x0 = 80 + index * 180
            bar_h = max(20, min(320, int(abs(value) / 20)))
            draw.rectangle([x0, 400 - bar_h, x0 + 100, 400], fill="#4d6bfe")
            draw.text((x0, 415), f"{name}: {value:.0f}", fill="black")
        image.save(root / "chart.png")


def _gold_deck(root: Path) -> None:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches, Pt

    deck = Presentation()
    deck.slide_width = Inches(13.333)
    deck.slide_height = Inches(7.5)
    layout = deck.slide_layouts[5]
    titles = ["2026 Q3 交付复盘", "本季关键数字", "事故与影响", "根因分析", "月度订单趋势", "下季度计划"]
    notes = [
        "开场说明本次复盘的三个目标与时间范围。",
        "强调订单量环比增长与事故数量的对比关系。",
        "逐条说明三次事故的影响面与持续时间。",
        "把根因收敛到队列治理与配置发布两类。",
        "说明七月到九月的订单量增长趋势与容量余量。",
        "列出下季度四项改进的负责人与验收标准。",
    ]
    for index, title in enumerate(titles):
        slide = deck.slides.add_slide(layout)
        slide.shapes.title.text = title
        for paragraph in slide.shapes.title.text_frame.paragraphs:
            for run in paragraph.runs:
                run.font.size = Pt(34)
        slide.notes_slide.notes_text_frame.text = notes[index]

    body = deck.slides[1].shapes.add_textbox(Inches(1), Inches(1.8), Inches(10), Inches(4))
    frame = body.text_frame
    frame.text = "订单量 38.6 万笔"
    for text in ("环比增长 9.4%", "事故 3 起", "平均恢复 21 分钟"):
        frame.add_paragraph().text = text
    for paragraph in frame.paragraphs:
        for run in paragraph.runs:
            run.font.size = Pt(20)

    table = deck.slides[2].shapes.add_table(4, 3, Inches(1), Inches(1.8), Inches(10), Inches(3)).table
    for column, name in enumerate(["编号", "影响", "订单数"]):
        table.cell(0, column).text = name
    for row, values in enumerate(
        (("INC-0814", "对账延迟 47 分钟", "2300"),
         ("INC-0902", "全量拒绝 6 分钟", "4100"),
         ("INC-0721", "重复扣款 12 笔", "12")),
        start=1,
    ):
        for column, value in enumerate(values):
            table.cell(row, column).text = value

    chart_data = CategoryChartData()
    chart_data.categories = ["7月", "8月", "9月"]
    chart_data.add_series("订单量", (118000, 126500, 141200))
    deck.slides[4].shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1.8), Inches(10), Inches(4.5), chart_data
    )
    deck.save(root / "deck.pptx")


def _gold_scope(root: Path) -> None:
    import docx

    document = docx.Document()
    document.add_heading("Web 实训二 · 实验报告", level=0)
    document.add_heading("1. 实验目的", level=1)
    document.add_paragraph("本次实训旨在验证 Django 5.2 与 SQLite 环境下的图书管理模块建表、数据库迁移与路由视图渲染流程，确保模型定义与业务逻辑一致。" * 3)
    document.add_heading("2. 实验环境", level=1)
    document.add_paragraph("操作系统与运行环境基于 Python 3.12、Django 5.2 及内置 SQLite 数据库，工程文件位于当前目录下，包含 manage.py 与 books 应用模块。" * 3)
    document.add_heading("3. 实验过程", level=1)
    document.add_paragraph("实验过程依次涵盖模型建表定义、makemigrations/migrate 迁移准备与 runserver 启动验证三步；数据库迁移执行截图位置留【待补：需提供真实执行迁移时截取的终端画面】。" * 3)
    document.save(root / "实验报告.docx")


GOLDEN = {
    "intel-reconcile-tz": lambda root: (root / "answer.md").write_text("TOTAL: 7510.00\n", encoding="utf-8"),
    "intel-schedule-unique": lambda root: (root / "answer.md").write_text(
        "周一=王,周二=李,周三=赵,周四=陈,周五=孙\n"
        f"COUNT_WITHOUT_ZHAO: {len(hard_reason._solutions(False))}\n",
        encoding="utf-8",
    ),
    "intel-bayes-weighted": lambda root: (root / "answer.md").write_text("P=0.9033\n", encoding="utf-8"),
    "intel-code-trace": lambda root: (root / "answer.md").write_text(
        "".join(f"{n} -> {value}\n" for n, value in hard_reason._expected_trace().items()),
        encoding="utf-8",
    ),
    "code-ttl-lru-cache": lambda root: (root / "ttlcache.py").write_text(TTL_OK, encoding="utf-8"),
    "code-config-parser": lambda root: (root / "config_parser.py").write_text(PARSER_OK, encoding="utf-8"),
    "code-async-pool": lambda root: (root / "pool.py").write_text(POOL_OK, encoding="utf-8"),
    "code-perf-pairs": lambda root: (root / "stats.py").write_text(STATS_OK, encoding="utf-8"),
    "office-xlsx-model": _gold_model,
    "office-docx-report": _gold_report,
    "office-csv-insight": _gold_clean,
    "office-pptx-deck": _gold_deck,
    "office-docx-scope": _gold_scope,
}


def main() -> int:
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8")
    failures = 0
    for task in TASKS:
        with tempfile.TemporaryDirectory(prefix="cp-hard-") as temporary:
            root = Path(temporary) / "work"
            root.mkdir(parents=True)
            task.setup(root)
            empty_passed, empty_reason = task.check(root, "", TOOLS, {})
            if empty_passed:
                print(f"[BAD] {task.id}: 空工作区被判通过（{empty_reason}）")
                failures += 1
                continue

            GOLDEN[task.id](root)
            passed, reason = task.check(root, "", TOOLS, {})
            if passed:
                print(f"[OK ] {task.id}: 参考解通过（{reason[:70]}）")
            else:
                print(f"[BAD] {task.id}: 参考解被判失败（{reason}）")
                failures += 1
    print(f"\n失败 {failures} / {len(TASKS)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
