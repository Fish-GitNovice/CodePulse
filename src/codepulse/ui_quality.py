"""Per-task UI acceptance evidence; file/structure checks cannot satisfy it."""
from __future__ import annotations

import json
from pathlib import Path
import re


# 触发词只管「提前置位」：即使这里没命中，写出真实交互/渲染产物也会在 observe()
# 里补激活，所以词表不必穷举用户的所有说法。
_TARGET = re.compile(r'飞机大战|网页游戏|小游戏|前端|网站|网页|页面|落地页|仪表盘|'
                     r'\b(?:website|frontend|web\s*app|web\s*game|landing page|web\s*page)\b', re.I)
# 图形/3D 是独立物种：验收口径是光照、材质、接地与画布分辨率，不是版面断点。
_GRAPHICS = re.compile(r'3\s*d|三维|低多边形|low[-\s]?poly|three\.?js|webgl|shader|glsl|着色器|'
                       r'建模|渲染|粒子|光线追踪|场景搭建', re.I)
_ACTION = re.compile(r'写|做|生成|制作|创建|实现|开发|重写|设计|搭建|\b(?:build|create|implement|design|make|rewrite)\b', re.I)
# 产物里出现这些标记才说明它在渲染/交互，而不是一份静态报告。
_MARKUP = re.compile(r'<canvas\b|<script\b|addEventListener|onClick|useState|requestAnimationFrame|'
                     r'new\s+THREE\.|createRenderer', re.I)
# 只有这些才说明是 3D 渲染；<canvas> 也可能只是图表或星空背景，不能据此上 3D 口径。
_PRODUCT_GRAPHICS = re.compile(r'new\s+THREE\.|WebGLRenderer|OrbitControls|gl_FragColor|'
                               r'ShaderMaterial|BufferGeometry|InstancedMesh', re.I)
_UI_SUFFIXES = {'.html', '.htm', '.jsx', '.tsx', '.vue', '.svelte'}
_CHECK_KINDS = {'interaction', 'layout', 'visual'}
RECEIPT_PREFIX = 'CODEPULSE_UI_TEST='


def screenshot_paths(viewport):
    """Include all captures; retain compatibility with older single-shot receipts."""
    return list(dict.fromkeys([viewport['screenshot'],
                              *(item['path'] for item in viewport.get('screenshots', []))]))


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
    widths, interactions, visuals, evidence = [], set(), [], []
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
                    or check.get('kind') not in _CHECK_KINDS):
                raise ValueError('UI 断言失败或缺少具体交互/布局/画面条件，不能视为通过')
            kinds.add(check['kind'])
            if check['kind'] == 'interaction':
                interactions.add(check['name'])
            elif check['kind'] == 'visual':
                metrics = check.get('metrics')
                if (not isinstance(metrics, dict)
                        or not isinstance(metrics.get('contrast'), (int, float))
                        or not isinstance(metrics.get('saturation'), (int, float))):
                    raise ValueError('画面断言必须带实测指标（对比度/饱和度等），口头声明不算证据')
                visuals.append(metrics)
        if 'layout' not in kinds or not kinds & {'interaction', 'visual'}:
            raise ValueError('每个视口必须有布局断言，且至少验证交互或画面指标')
        captures = viewport.get('screenshots', [])
        if (not isinstance(captures, list) or len(captures) > 24 or any(
                not isinstance(item, dict) or item.get('kind') not in {'initial', 'full_page', 'region', 'state'}
                or not isinstance(item.get('path'), str) or not item['path']
                or not isinstance(item.get('name'), str) or not item['name'].strip()
                for item in captures)):
            raise ValueError('截图清单需要包含有效的名称、类型与实际路径（最多 24 张）')
        normalized = []
        for value in screenshot_paths(viewport):
            screenshot = resolve(value)
            if not screenshot.is_file() or screenshot.stat().st_size > 32_000_000:
                raise ValueError('测试截图缺失或超过 32 MB')
            with Image.open(screenshot) as image:
                if value == viewport['screenshot'] and (image.width < width or image.height < height):
                    raise ValueError('截图尺寸小于声明的测试视口')
                if image.width * image.height > 40_000_000:
                    raise ValueError('测试截图超过 4000 万像素，请分区域截图')
                image.verify()
        for item in captures:
            normalized.append({**item, 'path': str(resolve(item['path']))})
        widths.append(width)
        evidence.append({'width': width, 'height': height, 'screenshot': str(resolve(viewport['screenshot'])),
                         'screenshots': normalized, 'checks': checks})
    if min(widths) > 480 or max(widths) < 900 or len(interactions) + len(visuals) < 2:
        raise ValueError('至少需要桌面(>=900px)、窄屏(<=480px)和两个关键断言（交互或画面指标）')
    return {'url': url, 'viewports': evidence, 'visual_metrics': visuals,
            'scope': '执行脚本报告的交互、布局与画面指标断言；指标只判渲染是否成立，'
                     '美观与手感仍需 read_image 查看，不能据此宣称通过'}


def graphics_reminder():
    """图形/3D 的验收口径与网页版面不同：量的是光照、接地、空气感与画布分辨率。"""
    return ('【图形/3D 场景验收】\n'
            '先定美术方案再写第一行代码：主光方向与色温、补光强度、5 个色值（地面/植被/主体/暗部/天空）、'
            '主体占屏比、雾的起止距离。跳过这一步直接堆 primitive，就会得到「每件都在、每件都没调」的清单式场景。\n'
            '低多边形靠三件事立住：① 面片明暗分割——环境光压到 0.25~0.35，主光给方向，亮面/暗面亮度比约 1:0.55；'
            '② 接地——所有离地道具 castShadow，接触点有暗部，不允许悬浮；③ 空气透视——用雾把远景推向天空色，'
            '远近同饱和会让画面彻底扁平。\n'
            '造型语言要统一：树是硬面，地形就不能是光滑细分曲面；屋檐要有厚度、门窗要有进深。'
            '色调映射不能留空（ACESFilmic + exposure 1.0~1.1），否则高光全部硬裁剪成奶白。\n'
            '画布分辨率是画质的底线：renderer.setPixelRatio(Math.min(devicePixelRatio, 2))，'
            'CSS 尺寸与画布同步；canvas 后备缓冲小于 CSS×dpr 的 90% 会被判失败。\n'
            '完整场景通常 1500~3000 行，不要为了塞进一轮而删细节：先 write 骨架与美术参数，'
            '再用 edit 分段补全（光照/材质、地形与植被、道具与细节、交互与界面）。'
            '单轮输出被上限截断会作废重写，反而更费时间。\n'
            '交付前用 ui_test 量画面指标（plan 写 "visual": true；画布占屏 ≥40% 时默认开启）：'
            '门槛是亮度 p95-p5 ≥ 0.18、无白屏/黑屏、canvas 后备缓冲 ≥ CSS×dpr 的 90%；'
            '质量目标另算——平均饱和度 ≥ 0.3、对比 ≥ 0.25。'
            '指标不达标不会生成回执。指标只证明渲染成立，构图与美感仍要自己看图判断。\n')


def workflow_reminder(game=False, graphics=False, *, has_start_preview=True, has_open_preview=True):
    preview_line = (
        '纯静态 HTML 优先用 start_preview(path=入口文件) 获取已探活的本机地址；'
        if has_start_preview
        else '纯静态 HTML 可用本地 HTTP 服务（如 python -m http.server）提供访问地址；'
    )
    open_preview_line = '展示用 open_preview，独立自动化测试不能替代右侧展示。\n' if has_open_preview else '\n'
    return ('【交互成品制作与验收】\n'
            '先确定适合任务的视觉方向与核心使用路径，直接实现，不把可逆设计选择变成问卷。'
            '复用项目已有组件、素材与测试环境；简洁不等于只交演示骨架。'
            '网站制作按需加载 frontend Skill，落实构图、字体层级、色彩和内容密度，不把所有主题套成同一种卡片模板。'
            + ('3D/图形场景同时按需加载 graphics Skill（图形验收口径与版面不同）。\n' if graphics else '\n')
            + '实现后在真实浏览器操作关键路径，检查正常、失败和重开/恢复流程；'
            '至少检查桌面与窄屏的布局、内容裁切和操作可达性。分别查看首屏、整页、关键区域和交互状态，不能只看最后的弹窗。'
            '本轮有 read_image 时直接看图；主模型不能看图但提供 review_ui 时，用它调用已配置的视觉模型审查截图。'
            '用户提供参考图时，用 reference_path 同时对照相近视口和区域，优先落实最多三项可见差距；不凭链接猜测风格。'
            '没有视觉通道时明确缺项，不向同样不能看图的子 Agent 反复委派。'
            '修复发现的问题后重新验证。页面能打开、函数存在、像素变化都不能代替体验验收。\n'
            + (graphics_reminder() if graphics else '')
            + ('游戏使用时间差更新运动/冷却/难度，处理窗口失焦与触控；检查移动、射击命中反馈、'
               '敌我辨识、难度节奏和重开。按正常玩法测试，不能改血量、跳关来宣称真实战斗通过；'
               '这种隔离测试只能补充验证状态分支。\n' if game else '')
            + preview_line
            + '已有开发服务先探活复用，不要反复换端口/命令写法启动。连续失败先读日志定位原因。'
            + open_preview_line
            + '可用本应用 Python 执行 python -m codepulse.ui_test URL --plan plan.json --output 截图目录；'
            '计划为 {"steps":[{"action":"click","selector":"#openDetails"},'
            '{"action":"expect","selector":"#details","attribute":"data-state","value":"visible",'
            '"name":"打开后显示详情"},第二次操作及断言],"mobile_steps":[窄屏实际操作及断言]}。'
            '支持 click、fill(value)、press(key,duration_ms)、screenshot(name,selector 可选) 和 expect(text 或 attribute/value 或只读 expression)；'
            '顶层 screenshot_selectors 可列出星图、图鉴等实际区域选择器；脚本自动保存操作前首屏与整页，操作中可保存详情状态。'
            '有占屏 ≥40% 的 canvas 时脚本自动追加 kind=visual 的画面指标断言（可用 "visual": true/false 开关），'
            '纯展示场景不强制两条交互断言。'
            '每个视口至少两个操作后的状态断言，自动检查控制台错误、画布裁切并保存截图。'
            '选择器和预期取自实际实现，不能照抄示例猜测。其他项目环境可读取此入口源码或自行编写同等测试。'
            '也可用 run 执行已有的真实浏览器断言；每个视口记录实际执行的 interaction、layout 和 visual 检查。'
            '测试脚本仅在断言通过后输出一行 CODEPULSE_UI_TEST=JSON：'
            '{"url":"实际地址","viewports":[{"width":1280,"height":800,"screenshot":"截图路径",'
            '"checks":[{"name":"具体操作及预期","kind":"interaction","passed":true},'
            '{"name":"内容未裁切","kind":"layout","passed":true}]}]}。'
            '同时提供 width<=480 的窄屏记录；总体至少两个关键断言（交互或画面指标）。'
            '不要预填成功、用文件文字搜索伪装浏览器测试或绕过失败。'
            '之后 verify_task 使用 kind=ui、tool_id=该 run 的 ID；读取报告中的截图。'
            '源码再修改后需重测。不能运行浏览器或看图时保留成果，明确未验收项，不声称全面通过。')


class UIQuality:
    def __init__(self, project):
        self.project = Path(project).resolve()
        self.active = False
        self.game = False
        self.graphics = False
        self.changed = False
        self.position = 0
        self.revision = 0
        self.tested_revision = -1
        self.screenshots = set()
        self.screenshot_stamps = {}
        self.viewed = {}
        self.visual_issues = {}
        self.tool_positions = {}
        self.sources = {}
        self.recovery_requested = False
        self.visual_tools = None
        self.has_start_preview = True
        self.has_open_preview = True
        self.visual_failures = {}
        # 回执里带实测画面指标时为 True：没有读图通道也能靠数字完成画面验收。
        self.metrics_ready = False

    def set_visual_tools(self, exposed):
        """Bind to the filtered request, never to the unfiltered registry."""
        names = set(exposed)
        self.visual_tools = names & {'read_image', 'review_ui'}
        self.has_start_preview = 'start_preview' in names
        self.has_open_preview = 'open_preview' in names

    def visual_status(self):
        tools = self.visual_tools
        channel = ('unknown' if tools is None else 'direct' if 'read_image' in tools
                   else 'review_ui' if 'review_ui' in tools else 'unavailable')
        test_position = getattr(self, '_test_position', self.position)
        pending = sorted(path for path in self.screenshots if self.viewed.get(path, -1) <= test_position)
        failures = [dict(tool=name, **failure) for name, failure in sorted(self.visual_failures.items())
                    if tools is None or name in tools]
        return {'channel': channel, 'available_tools': sorted(tools or ()),
                'total': len(self.screenshots), 'pending_count': len(pending),
                'pending_screenshots': pending[:6], 'failures': failures}

    def can_recover(self):
        """Do not spend another model request on an unavailable visual channel."""
        missing = self.assessment()['missing']
        return bool(missing) and not (self.visual_tools == set() and len(missing) == 1
                                      and missing[0].startswith('查看本次测试'))

    def request(self, text):
        graphics = bool(_GRAPHICS.search(text or ''))
        # 图形类措辞本身就是网页产物：不必等用户说"网页/前端"。
        if _ACTION.search(text or '') and (_TARGET.search(text or '') or graphics):
            self.active = True
            self.game = bool(re.search(r'游戏|飞机大战|\bgame\b', text, re.I))
            # 3D 游戏两套口径都要：玩法节奏与画面质感是两件事。
            self.graphics = self.graphics or graphics

    def output_floor(self):
        """本任务要求的单轮输出下限；非交付物任务返回 0（沿用档位预算）。

        判据复用本模块已有的 ``active``，不在预算层再写一份"什么算网页/3D"的
        词表——两处词表迟早会漂移：一处认 3D、另一处不认，就会出现"闸门知道
        要看画面、预算却仍按改错别字给额度"的自相矛盾。
        """
        from .capability import ARTIFACT_OUTPUT_FLOOR

        return ARTIFACT_OUTPUT_FLOOR if self.active else 0

    def _renders(self, content, path):
        """True when this write/edit produces a page that actually renders or reacts.

        ``edit`` only carries a fragment, so fall back to the file on disk:
        writing a skeleton first and filling it in later must not escape the gate.
        """
        if _MARKUP.search(content or ''):
            return True
        target = self._path(path) if path else ''
        if not target or not Path(target).is_file():
            return False
        try:
            if Path(target).stat().st_size > 4_000_000:
                return True
            with open(target, 'r', encoding='utf-8', errors='ignore') as handle:
                head = handle.read(400_000)
        except OSError:
            return False
        return bool(_MARKUP.search(head))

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
                self.metrics_ready = False
                self.sources[path] = current

    def observe(self, call, result):
        self.position += 1
        self.tool_positions[call.tool_id] = self.position
        # Shell scripts and failed commands can still modify files. Keep old
        # test evidence stale even when the model bypasses write/edit tools.
        self._refresh_sources()
        if call.tool_name in {'read_image', 'review_ui'}:
            if result.is_error:
                # Keep fixed, actionable codes, not arbitrary provider output.
                hints = {
                    'vision_review_not_configured': '核对视觉模型配置；有多个候选时按返回名称指定 model',
                    'vision_review_incomplete': '审查回复不完整或格式无效，本张截图仍待审查',
                    'vision_review_unavailable': '视觉模型未能识图，核对该端点的真实图片输入能力',
                    'stale_screenshot': '截图已改变，重新测试并审查最新图片',
                    'size_limit': '图片超过输入限制，改用关键区域截图',
                }
                code = result.code if result.code in hints else 'tool_failed'
                self.visual_failures[call.tool_name] = {
                    'code': code, 'next_step': hints.get(code, '依据工具错误修复后重试，未完成前保留待验收状态')}
            elif result.image is not None or (result.verification or {}).get('scope') == 'ui_visual_review':
                self.visual_failures.pop(call.tool_name, None)
        if result.is_error:
            return
        args, name = call.arguments, call.tool_name
        path = str(args.get('path', ''))
        if name in {'write', 'edit'}:
            content = str(args.get('content', ''))
            suffix = Path(path).suffix.lower()
            # 产物驱动激活：写/改一个真正在渲染或交互的页面就进入工作流。
            # 不看字数、也不看用户第一句里有没有"网页"——分块写文件同样会进来。
            # 静态报告（无 canvas/script/事件绑定）仍然不激活。
            if suffix in _UI_SUFFIXES and (self.active or self._renders(content, path)):
                self.active = True
            if _PRODUCT_GRAPHICS.search(content):
                self.active = True
                self.graphics = True
            if self.active and suffix in _UI_SUFFIXES | {'.js', '.ts', '.css', '.scss'}:
                self.changed = True
                self.revision = self.position
                self.screenshots.clear()
                self.sources[self._path(path)] = self._stamp(self._path(path))
        if name == 'run' and self.active:
            self.changed = True
        if name == 'read_image' and result.image is not None and path:
            self.viewed[self._path(path)] = self.position
        if name == 'review_ui' and path and result.verification:
            evidence = result.verification
            if evidence.get('scope') == 'ui_visual_review' and evidence.get('path') == self._path(path):
                self.viewed[self._path(path)] = self.position
                self.visual_issues[self._path(path)] = evidence.get('blocking_issues', [])
        if name != 'verify_task':
            return
        try:
            report = json.loads(result.content)
            for check in report.get('checks', []):
                evidence = check.get('evidence', {})
                source = self.tool_positions.get(evidence.get('tool_id'), -1)
                if check.get('kind') == 'ui' and check.get('passed') and source >= self.revision and source > 0:
                    self.tested_revision = self.revision
                    self.metrics_ready = bool(evidence.get('visual_metrics')) or any(
                        item.get('kind') == 'visual'
                        for viewport in evidence.get('viewports', [])
                        for item in viewport.get('checks', []))
                    captures = {self._path(p) for v in evidence['viewports'] for p in screenshot_paths(v)}
                    if source != getattr(self, '_test_position', -1) or captures != self.screenshots:
                        self.screenshot_stamps = {path: self._stamp(path) for path in captures}
                    self.screenshots = captures
                    self._test_position = source
        except (ValueError, TypeError, KeyError, AttributeError):
            return

    def assessment(self):
        self._refresh_sources()
        missing = []
        if self.active and self.changed:
            if self.tested_revision != self.revision:
                missing.append('桌面与窄屏的真实交互和布局测试')
            elif any(self._stamp(path) is None or self._stamp(path) != self.screenshot_stamps.get(path)
                     for path in self.screenshots):
                missing.append('本次测试截图已改变或缺失，需要重新运行测试并查看最新截图')
            elif self.graphics and not self.metrics_ready:
                missing.append('画面指标未测：重跑 ui_test 并保留 kind=visual 断言'
                               '（饱和度、亮度分布、canvas 后备缓冲），没有数字不算验收')
            elif not self.metrics_ready and (
                    not self.screenshots
                    or any(self.viewed.get(path, -1) <= self._test_position for path in self.screenshots)):
                missing.append('查看本次测试生成的截图并检查视觉效果'
                               + ('（本轮未提供 read_image 或 review_ui）' if self.visual_tools == set() else ''))
            elif any(self.visual_issues.get(path) for path in self.screenshots):
                missing.append('修复视觉审查指出的遮挡、裁切或无法阅读等严重问题并重新验收')
        return {'status': 'partial' if missing else 'checked' if self.active and self.changed else 'not_required',
                'active': self.active, 'game': self.game, 'graphics': self.graphics,
                'missing': missing,
                'visual_review': self.visual_status(),
                'scope': '记录运行断言、画面指标和截图输入；指标只判渲染是否成立，'
                         '不自动判定美观、手感或所有业务需求'}

    def reminder(self):
        if not self.active:
            return ''
        assessment = self.assessment()
        pending, visual = assessment['missing'], assessment['visual_review']
        details = []
        if visual['channel'] == 'unavailable':
            details.append('本轮未提供 read_image 或 review_ui；继续完成可执行的功能检查，'
                           '保留视觉未验收项，不反复委派给同样不能看图的子 Agent。')
        elif visual['channel'] == 'review_ui':
            details.append('本轮看图通道是 review_ui：主模型无需支持图片；先实际调用，不能未经尝试就说没有读图通道。')
        elif visual['channel'] == 'direct':
            details.append('本轮已提供 read_image，可直接检查实际截图。')
        if visual['pending_count']:
            details.append('待看截图 ' + str(visual['pending_count']) + ' 张，先处理：'
                           + json.dumps(visual['pending_screenshots'][:3], ensure_ascii=False))
        for failure in visual['failures']:
            details.append(f"{failure['tool']} 上次失败：{failure['code']}；{failure['next_step']}。")
        # Preserve concrete repair targets across compaction; merely repeating
        # "fix severe issues" loses the location and the proposed correction.
        blocking = [dict(path=path, **{key: str(issue.get(key, ''))[:240]
                                     for key in ('region', 'problem', 'suggestion')})
                    for path in sorted(self.screenshots) for issue in self.visual_issues.get(path, [])][:3]
        if blocking:
            details.append('当前截图的严重问题（审查意见，须结合实际实现核对）：'
                           + json.dumps(blocking, ensure_ascii=False))
        return (workflow_reminder(self.game, self.graphics,
                                  has_start_preview=self.has_start_preview,
                                  has_open_preview=self.has_open_preview)
                + ('\n当前尚缺：' + '；'.join(pending) if pending else '')
                + ('\n' + '\n'.join(details) if details else ''))
