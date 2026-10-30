"""Per-task UI acceptance evidence; file/structure checks cannot satisfy it."""
from __future__ import annotations

import json
from pathlib import Path
import re


_TARGET = re.compile(r'飞机大战|网页游戏|小游戏|前端|网站|网页|落地页|仪表盘|\b(?:website|frontend|web\s*app|web\s*game|landing page)\b', re.I)
_ACTION = re.compile(r'写|做|生成|制作|创建|实现|开发|重写|设计|搭建|\b(?:build|create|implement|design|make|rewrite)\b', re.I)
_UI_SUFFIXES = {'.html', '.htm', '.jsx', '.tsx', '.vue', '.svelte'}
RECEIPT_PREFIX = 'CODEPULSE_UI_TEST='


def ui_test_evidence(record, resolve):
    """Accept an executed test receipt, never file_contains/function names."""
    from .automation.browser import http_url
    from PIL import Image

    payload = json.loads(record.content)
    if (not isinstance(payload, dict) or payload.get('exit_code') != 0
            or payload.get('timed_out') or payload.get('output_truncated')
            or payload.get('output_complete') is False):
        raise ValueError('UI 测试命令未完整成功退出')
    stdout = payload.get('stdout', '')
    if not isinstance(stdout, str):
        raise ValueError('测试命令没有文本输出')
    receipts = [line[len(RECEIPT_PREFIX):] for line in stdout.splitlines() if line.startswith(RECEIPT_PREFIX)]
    if len(receipts) != 1:
        raise ValueError('需要本次真实浏览器测试输出唯一 CODEPULSE_UI_TEST=JSON 回执')
    report = json.loads(receipts[0])
    if not isinstance(report, dict):
        raise ValueError('UI 回执必须是 JSON 对象')
    url = http_url(report['url'])
    viewports = report['viewports']
    if not isinstance(viewports, list) or not 2 <= len(viewports) <= 6:
        raise ValueError('需要桌面和窄屏两类视口的实际测试')
    widths, interactions, evidence = [], set(), []
    for viewport in viewports:
        if not isinstance(viewport, dict):
            raise ValueError('视口回执必须是对象')
        width, height = viewport['width'], viewport['height']
        if any(type(value) is not int or not 240 <= value <= 4096 for value in (width, height)):
            raise ValueError('测试视口尺寸无效')
        checks = viewport['checks']
        if not isinstance(checks, list) or not 2 <= len(checks) <= 30:
            raise ValueError('每个视口需要实际交互与布局断言')
        kinds = set()
        for check in checks:
            if (not isinstance(check, dict) or not isinstance(check.get('name'), str) or not check['name'].strip()
                    or len(check['name']) > 300 or check.get('passed') is not True
                    or check.get('kind') not in {'interaction', 'layout'}):
                raise ValueError('UI 断言失败或缺少具体交互/布局条件，不能视为通过')
            kinds.add(check['kind'])
            if check['kind'] == 'interaction':
                interactions.add(check['name'])
        if kinds != {'interaction', 'layout'}:
            raise ValueError('每个视口必须同时验证交互和布局')
        screenshot = resolve(viewport['screenshot'])
        if not screenshot.is_file() or screenshot.stat().st_size > 32_000_000:
            raise ValueError('测试截图缺失或超过 32 MB')
        with Image.open(screenshot) as image:
            if image.width < width or image.height < height:
                raise ValueError('截图尺寸小于声明的测试视口')
            image.verify()
        widths.append(width)
        evidence.append({'width': width, 'height': height, 'screenshot': str(screenshot), 'checks': checks})
    if min(widths) > 480 or max(widths) < 900 or len(interactions) < 2:
        raise ValueError('至少需要桌面(>=900px)、窄屏(<=480px)和两个不同关键交互断言')
    return {'url': url, 'viewports': evidence,
            'scope': '执行脚本报告的交互与布局断言；截图仍需 read_image 查看，不能据此宣称美观或手感通过'}


def workflow_reminder(game=False):
    return ('【交互成品制作与验收】\n'
            '先确定适合任务的视觉方向与核心使用路径，直接实现，不把可逆设计选择变成问卷。'
            '复用项目已有组件、素材与测试环境；简洁不等于只交演示骨架。\n'
            '实现后在真实浏览器操作关键路径，检查正常、失败和重开/恢复流程；'
            '至少检查桌面与窄屏的布局、内容裁切和操作可达性。截图后用 read_image 查看实际画面，'
            '修复发现的问题后重新验证。页面能打开、函数存在、像素变化都不能代替体验验收。\n'
            + ('游戏使用时间差更新运动/冷却/难度，处理窗口失焦与触控；检查移动、射击命中反馈、'
               '敌我辨识、难度节奏和重开。按正常玩法测试，不能改血量、跳关来宣称真实战斗通过；'
               '这种隔离测试只能补充验证状态分支。\n' if game else '')
            + '纯静态 HTML 优先用 start_preview(path=入口文件) 获取已探活的本机地址；'
            '已有开发服务先探活复用，不要反复换端口/命令写法启动。连续失败先读日志定位原因。'
            '展示用 open_preview，独立自动化测试不能替代右侧展示。\n'
            '可用本应用 Python 执行 python -m codepulse.ui_test URL --plan plan.json --output 截图目录；'
            '计划为 {"steps":[{"action":"click","selector":"#start"},'
            '{"action":"expect","selector":"#game","attribute":"data-state","value":"playing",'
            '"name":"开始后进入游戏"},第二次操作及断言],"mobile_steps":[窄屏实际操作及断言]}。'
            '支持 click、fill(value)、press(key,duration_ms) 和 expect(text 或 attribute/value 或只读 expression)；'
            '每个视口至少两个操作后的状态断言，自动检查控制台错误、画布裁切并保存截图。'
            '选择器和预期取自实际实现，不能照抄示例猜测。其他项目环境可读取此入口源码或自行编写同等测试。'
            '也可用 run 执行已有的真实浏览器断言；每个视口记录实际执行的 interaction 和 layout 检查。'
            '测试脚本仅在断言通过后输出一行 CODEPULSE_UI_TEST=JSON：'
            '{"url":"实际地址","viewports":[{"width":1280,"height":800,"screenshot":"截图路径",'
            '"checks":[{"name":"具体操作及预期","kind":"interaction","passed":true},'
            '{"name":"内容未裁切","kind":"layout","passed":true}]}]}。'
            '同时提供 width<=480 的窄屏记录；总体至少两个不同关键交互断言。'
            '不要预填成功、用文件文字搜索伪装浏览器测试或绕过失败。'
            '之后 verify_task 使用 kind=ui、tool_id=该 run 的 ID；读取报告中的截图。'
            '源码再修改后需重测。不能运行浏览器或看图时保留成果，明确未验收项，不声称全面通过。')


class UIQuality:
    def __init__(self, project):
        self.project = Path(project).resolve()
        self.active = False
        self.game = False
        self.changed = False
        self.position = 0
        self.revision = 0
        self.tested_revision = -1
        self.screenshots = set()
        self.viewed = {}
        self.tool_positions = {}
        self.sources = {}
        self.recovery_requested = False

    def request(self, text):
        if _TARGET.search(text) and _ACTION.search(text):
            self.active = True
            self.game = bool(re.search(r'游戏|飞机大战|\bgame\b', text, re.I))

    def _path(self, path):
        return str((self.project / path).resolve())

    @staticmethod
    def _stamp(path):
        try:
            info = Path(path).stat()
            return info.st_mtime_ns, info.st_size
        except OSError:
            return None

    def _refresh_sources(self):
        for path, previous in list(self.sources.items()):
            current = self._stamp(path)
            if current != previous:
                self.changed = True
                self.revision = self.position
                self.screenshots.clear()
                self.sources[path] = current

    def observe(self, call, result):
        self.position += 1
        self.tool_positions[call.tool_id] = self.position
        # Shell scripts and failed commands can still modify files. Keep old
        # test evidence stale even when the model bypasses write/edit tools.
        self._refresh_sources()
        if result.is_error:
            return
        args, name = call.arguments, call.tool_name
        path = str(args.get('path', ''))
        if name in {'write', 'edit'}:
            content = str(args.get('content', ''))
            # A full interactive document also activates the workflow when the
            # user only says "continue". Small style fixes do not opt in.
            new_ui = (name == 'write' and Path(path).suffix.lower() in _UI_SUFFIXES
                      and len(content) >= 800 and re.search(
                          r'<canvas\b|addEventListener|onClick|useState|<script\b', content, re.I))
            if new_ui:
                self.active = True
                self.game |= bool(re.search(r'<canvas\b|requestAnimationFrame', content))
            if self.active and Path(path).suffix.lower() in _UI_SUFFIXES | {'.js', '.ts', '.css', '.scss'}:
                self.changed = True
                self.revision = self.position
                self.screenshots.clear()
                self.sources[self._path(path)] = self._stamp(self._path(path))
        if name == 'run' and self.active:
            self.changed = True
        if name == 'read_image' and result.image is not None and path:
            self.viewed[self._path(path)] = self.position
        if name != 'verify_task':
            return
        try:
            report = json.loads(result.content)
            for check in report.get('checks', []):
                evidence = check.get('evidence', {})
                source = self.tool_positions.get(evidence.get('tool_id'), -1)
                if check.get('kind') == 'ui' and check.get('passed') and source >= self.revision and source > 0:
                    self.tested_revision = self.revision
                    self.screenshots = {self._path(v['screenshot']) for v in evidence['viewports']}
                    self._test_position = source
        except (ValueError, TypeError, KeyError, AttributeError):
            return

    def assessment(self):
        self._refresh_sources()
        missing = []
        if self.active and self.changed:
            if self.tested_revision != self.revision:
                missing.append('桌面与窄屏的真实交互和布局测试')
            elif not self.screenshots or any(self.viewed.get(path, -1) <= self._test_position for path in self.screenshots):
                missing.append('查看本次测试生成的截图并检查视觉效果')
        return {'status': 'partial' if missing else 'checked' if self.active and self.changed else 'not_required',
                'active': self.active, 'game': self.game,
                'missing': missing,
                'scope': '记录运行断言和截图输入，不自动判定美观、手感或所有业务需求'}

    def reminder(self):
        if not self.active:
            return ''
        pending = self.assessment()['missing']
        return workflow_reminder(self.game) + ('\n当前尚缺：' + '；'.join(pending) if pending else '')
