"""Per-task UI acceptance evidence; file/structure checks cannot satisfy it."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re


# 触发词只管「提前置位」：即使这里没命中，写出真实交互/渲染产物也会在 observe()
# 里补激活，所以词表不必穷举用户的所有说法。
_TARGET = re.compile(
    r'飞机大战|网页游戏|小游戏|游戏|前端|网站|网页|页面|落地页|仪表盘|'
    r'(?:2d|svg|canvas)?\s*(?:动画|动效|插画)|(?:svg|canvas)\s*(?:绘制|场景|作品)|'
    r'\b(?:website|frontend|web\s*app|web\s*game|landing page|web\s*page|svg\s*animation)\b',
    re.I,
)
# 图形/3D 是独立物种：验收口径是光照、材质、接地与画布分辨率，不是版面断点。
# 注意：2D 游戏和普通前端也常提"渲染/粒子"，不可据此误注入 3D 低多边形/Three.js 规则；
# 真写 Three.js/WebGL 时 _PRODUCT_GRAPHICS 仍会自动补激活。
_GRAPHICS = re.compile(r'3\s*d|三维|低多边形|low[-\s]?poly|three\.?js|webgl2?|webgpu|shader|glsl|着色器|'
                       r'3d\s*建模|三维建模|光线追踪|场景搭建', re.I)
# 2D 角色/插画是第三种物种：既不是 3D（无光照材质），也不是游戏（无玩法），
# 通用前端口径只问"渲染是否成立"，问不到"造型是否成立"。这里单独开一条。
_FIGURE = re.compile(
    r'插画|立绘|吉祥物|卡通|矢量绘|剪影|拟人|手绘|'
    r'(?:画|绘制)(?:一个|一只|个|只|名)?角色|角色(?:插画|立绘|造型|动画|设计稿)|'
    r'\b(?:character\s+(?:art|design|illustration)|mascot|illustration|vector\s*art|creature|avatar)\b',
    re.I,
)
_VECTOR_SHAPE = re.compile(r'<(?:path|circle|ellipse|polygon|polyline)\b', re.I)
_VECTOR_FIGURE_MIN_SHAPES = 12
_PROSE_REQUEST = re.compile(
    r'调研报告|研究报告|分析报告|技术报告|读书笔记|文章|论文|大纲|总结|博客|演讲稿|'
    r'\b(?:report|article|essay|paper|blog|summary|outline|documentation)\b',
    re.I,
)
_CODE_DELIVERY_CUE = re.compile(
    r'\b(?:html|css|jsx|tsx|react|vue|svelte|three\.?js|webgl|canvas|svg)\b|代码|源码',
    re.I,
)
_ACTION = re.compile(r'写|做|生成|制作|创建|实现|开发|重写|设计|搭建|复刻|还原|仿写|仿制|'
                     r'\b(?:build|create|implement|design|make|rewrite|recreate|clone)\b', re.I)
# 明确要求“复刻/还原/仿制/照原版”时自动激活参考图查证与联网检索预载。
_RECREATE = re.compile(r'复刻|还原|仿写|仿制|照原版|正版|原版|\b(?:recreate|clone|replica|faithful)\b', re.I)
# 产物里出现这些标记才说明它在渲染/交互，而不是一份静态报告。
_MARKUP = re.compile(r'<canvas\b|<script\b|addEventListener|onClick|useState|requestAnimationFrame|'
                     r'new\s+THREE\.|createRenderer', re.I)
# 纯代码矢量插画（例如 SVG 动画或生物/机械场景）无须 script/canvas 也应走视觉验收，但不误伤小图标。
_SVG_VIEWBOX = re.compile(r'<svg\b[^>]*viewBox\s*=', re.I)
_SVG_PRIMITIVE = re.compile(r'<(?:path|circle|ellipse|rect|polygon|polyline)\b', re.I)
_JS_RENDER_MARKUP = re.compile(
    r'getContext\s*\(\s*[\'"](?:2d|webgl2?)[\'"]|requestAnimationFrame|'
    r'\b(?:ctx|context)\.(?:fillRect|drawImage|fillText|beginPath|strokeRect)\s*\(|'
    r'document\.(?:querySelector|getElementById|createElement)\s*\(',
    re.I,
)
# 只有这些才说明是 3D 渲染；<canvas> 也可能只是图表或星空背景，不能据此上 3D 口径。
_PRODUCT_GRAPHICS = re.compile(r'new\s+THREE\.|WebGLRenderer|OrbitControls|gl_FragColor|'
                               r'ShaderMaterial|BufferGeometry|InstancedMesh', re.I)
_UI_SUFFIXES = {'.html', '.htm', '.jsx', '.tsx', '.vue', '.svelte'}
_SCRIPT_UI_SUFFIXES = {'.js', '.mjs', '.ts'}
_STYLE_SHADER_SUFFIXES = {'.css', '.scss', '.glsl', '.vert', '.frag', '.wgsl'}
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
            '低多边形靠四件事立住：① 面片明暗分割——环境光压到 0.25~0.35，主光给 35°~55° 侧斜方向，亮面/暗面亮度比约 1:0.55；'
            '② 接地、吃水与骨骼对齐——所有离地道具 castShadow，接触点有暗部，不允许悬浮；水上船只/浮标必须使用完整闭口船壳并高于波峰；双侧肢体/踏板（hip/crank/pedal）必须同侧同号（`hip.z * pedal.z > 0`），严禁左右接反造成 X 形交叉腿穿模；'
            '③ 描边与造型纪律——严禁对薄板/屋檐/栏杆/硬面模型用 BackSide 统一放大描边（scale.setScalar 会产生巨大黑块脏边）；云朵用软渐变片或体积噪声（禁硬白球），石阶/植被非均匀随机化；'
            '④ 空气透视、播放默认与镜头连贯——用雾把远景推向天空色，ShaderMaterial 与主体保持同一色彩空间与 ACESFilmic（+ exposure 1.0~1.1），叠在 3D 画布上的提示文字必须有半透明对比衬底；用户明确要求 3D 动画/短片时首帧默认播放（`playing = true`，禁因 `prefers-reduced-motion` 首帧锁死）；多镜头短片全片共享连续世界时间与位置，镜头二须从互补机位/侧环绕衔接推进，严禁切回同侧原点再走一遍相同拉远轨迹。\n'
            '造型语言要统一：树是硬面，地形就不能是光滑细分曲面；屋檐要有厚度、门窗要有进深。'
            '静态预览与本地测试默认严格限制外链 CDN：优先引用项目同目录本地库或内联自包含脚本，不要先写外链 CDN 失败后再补丁式塞入几百 KB 压缩库。\n'
            '画布分辨率是画质的底线：renderer.setPixelRatio(Math.min(devicePixelRatio, 2))，'
            'CSS 尺寸与画布同步；canvas 后备缓冲小于 CSS×dpr 的 90% 会被判失败。\n'
            '完整场景通常 1500~3000 行，不要为了塞进一轮而删细节：先 write 骨架与美术参数，'
            '再用 edit 分段补全（光照/材质、地形与植被、道具与细节、交互与界面）。'
            '单轮输出被上限截断会作废重写，反而更费时间。\n'
            '交付前用 ui_test 量画面指标（plan 写 "visual": true；画布占屏 ≥40% 时默认开启）：'
            '用 wait_for 或 ready_expression 精准等首帧就绪，不要死等 wait: 4500；'
            '门槛是亮度 p95-p5 ≥ 0.18、无白屏/黑屏、canvas 后备缓冲 ≥ CSS×dpr 的 90%；'
            '质量目标另算——平均饱和度 ≥ 0.3、对比 ≥ 0.25。'
            '指标不达标不会生成回执。指标只证明渲染成立，构图与美感仍要自己看图判断。\n')


def figure_reminder():
    """2D 角色/插画的验收口径：整体轮廓流畅、无内部拼贴接缝、动画灵动、快速收敛。"""
    return ('【2D 角色/插画造型要点】\n'
            '① 无接缝一体轮廓：主体用平滑贝塞尔曲线（`C`/`Q`）与半圆封口胶囊塑造，相邻部位避免各自闭合描边硬盖拼贴。\n'
            '② 协调姿态与动态：通过共享锚点（ANCHOR）对齐联动部件，加入自然次级随动。\n'
            '③ 直接跑 `ui_test` 看图核对，无明显穿帮即收敛交付。\n')


def workflow_reminder(game=False, graphics=False, *, has_start_preview=True, has_open_preview=True,
                      recreate=False, has_generate_image=False, tested=False, figure=False):
    preview_line = (
        '纯静态 HTML 可直接传文件路径给 ui_test 自动起服测试，也可用 start_preview(path=入口文件) 获取常驻本机地址；'
        if has_start_preview
        else '纯静态 HTML 可直接传文件路径给 ui_test 自动起服测试，或用本地 HTTP 服务提供地址；'
    )
    open_preview_line = '展示给用户用 open_preview，独立浏览器测试不能替代右侧展示。\n' if has_open_preview else '\n'
    recreate_block = (
        '【原版/复刻视觉参考】\n'
        '动工或大幅改画面前，若尚未掌握清晰、无大黑边且与目标场景/关卡一致的原版高清参考图，'
        '无需等用户提醒，直接主动用 web_search / web_fetch（可读取页面 images 与高清原图）获取并查看 1~2 张清晰匹配参考图；'
        '若本地旧参考图模糊、黑边过大或对应错误关卡/版本，主动重找替换，不要凑合沿用。\n'
        if recreate else ''
    )
    game_block = (
        '【2D/网页游戏制作与实机验收】\n'
        '全屏风格 100% 统一：默认采用纯代码程序化插画 + 离屏纹理预烘焙 + 分部件骨骼动画，让场景、角色、弹道与 HUD 共用同一套色板、光源与笔触'
        '（默认不要把 AI 生图背景和低精度几何前景混搭造成割裂，仅在用户明确要求时才使用生图素材）。'
        '深度优先于广度：优先把 1 个标志性主场景 + 4~6 种核心单位 + 3~5 种核心敌人的造型神态、骨骼动画与打击反馈做到惊艳，不要贪多稀释美术精度；'
        '若目录残留旧版文件，全新复刻须重定视觉架构。'
        '固定战场/棋盘类游戏必须用 Math.min（contain）等比完整适配，严禁 Math.max（cover）裁切窄屏或分栏预览中的网格列与左右边界；'
        '每个绘制函数严格配对 ctx.save()/ctx.restore()，实体路径补齐 fill() 与同色系柔和描边（禁粗黑贴纸线框、硬边斑马投影与整只惨白受击穿帮），用 dt<=0.05 驱动。'
        '必须在真实浏览器进入实战状态（含场上角色、敌人、弹道、HUD 及 Boss/特殊绘制阶段）验收，按正常玩法测试关键操作与重开，并用 read_image 核对桌面与窄屏关键图：'
        '点数完整网格列数与左右地标未裁切、构图无大片空天空/HUD 撞背景道具、零控制台/页面报错与零 Canvas 状态栈泄漏（ui_test 自动检测）。\n'
        if game else ''
    )
    if tested:
        compact_anchors = ''
        if graphics:
            compact_anchors += ('【图形/3D 视觉核对】重点查：有无 BackSide 缩放黑块脏边、船体/浮体半淹没只剩浮空零件、'
                                '硬白球云/毛毛虫石阶、水天与主体色调割裂、画布上提示文字缺对比衬底。\n')
        if game:
            compact_anchors += ('【2D/游戏视觉核对】深度优先于广度：核对桌面与窄屏完整网格列数、角色部件连接与接地投影、'
                                '前景背景风格统一、无粗黑贴纸框/斑马投影/惨白受击穿帮与 HUD 压字。\n')
        if figure:
            compact_anchors += ('【2D 角色看图要点】核对轮廓衔接自然无硬拼贴接缝、部件连接合理、构图不裁切；无明显穿帮即收敛交付。\n')
        return ('【交互成品视觉验收】\n'
                + ('无明显阻塞缺陷即可直接收尾交付，不为轻微主观细节多轮返工；\n' if figure else
                   '集中修清阻塞问题与明显视觉差距（2~3 轮改查内收敛，不为轻微主观细节无限返工）；\n')
                + '若修改了源码须重跑 ui_test，全部就绪后调用 deliver 登记主入口 HTML（并可用 open_preview 展示）。\n'
                + recreate_block
                + compact_anchors)
    plan_hint = (
        ''
        if figure and not game
        else (
            '计划格式：{"ready_expression":"window.__ready===true","offline":false,"steps":[{"action":"click","selector":"#start"},{"action":"wait","ms":300},'
            '{"action":"wait_for","expression":"window.__sceneReady","timeout_ms":8000},'
            '{"action":"eval","expression":"window.__enterCombat && window.__enterCombat()"},'
            '{"action":"screenshot","name":"实战状态"},'
            '{"action":"expect","selector":"#hud","attribute":"data-state","value":"playing","name":"进入对局"}],'
            '"mobile_steps":[...],"screenshot_selectors":[...]}。'
            '支持 click、fill(value)、press(key,duration_ms)、wait(ms)、wait_for(expression,timeout_ms)、eval(expression)、screenshot(name,selector 可选)、'
            'expect(text / attribute+value / 只读 expression)；注意每条 expect 前必须先有 click/fill/press/eval（仅 wait/screenshot 不会置位交互；验动画请先 eval 记初值、wait 后再 expect 角度/坐标实质增量而非只判 !==）。'
            'screenshot_selectors 仅在长页或细节未看清时选 1~2 个局部（勿重复列全屏画布/标题/小按钮），每视口保留 1~2 张关键 state 图，总截图控制在 6~10 张内。'
            '画布占屏 ≥40%（含窄屏铺满宽度的横屏画布）自动附带 kind=visual 指标断言（"visual": true/false 开关）。'
        )
    )
    return ('【交互成品制作与验收】\n'
            '先定视觉方向、坐标层级与核心路径再直接实现，不把可逆设计选择变成问卷；简洁不等于只交演示骨架。'
            '同一工作目录/空间可能已有其他会话留下的无关成品（尤其是 index.html）；新建独立网页/动画/游戏作品时禁止直接覆盖无关同名文件，须按当前任务主题命名独立文件（如 island-cottage.html）或建独立子目录（如 island-cottage/index.html），仅在用户明确要求修改或替换已有文件时才原地改动。'
            '按需使用 frontend'
            + ('、game-2d' if game else '')
            + ('、graphics' if graphics else '')
            + ' Skill 落实构图、层级、色彩与质感，不套同一种默认模板；'
              '纯 2D/SVG/Canvas 动画让全屏画布做主角并配紧凑悬浮控制栏，避免多余大标题框遮挡画面；'
              '用户明确要求动画时默认播放（paused=false）并提供明显暂停/继续控件，同时合理尊重 `prefers-reduced-motion`（如减弱装饰闪烁/视差，不锁死主交互控件）；\n'
            '实现后在真实浏览器验证桌面与窄屏的布局、交互、失败/重开流程，分别检查首屏、关键区域与活跃交互状态。'
            '有 read_image 时直接看图；主模型无视觉但有 review_ui 时调用视觉模型审查；用户有参考图时用 reference_path 或 read_image 对照相近视口与区域。'
            '发现缺陷后集中修清所有阻塞问题与明显可见差距（不要人为限制每轮只改两三项），复查截图如仍有明显硬伤则在同一回合继续收敛，不要改一半就列出“还剩几项”停下；'
            '同时按用户请求范围把握分寸——局部小改只聚焦受影响区域，主要问题与明显差距清零即可交付，不为轻微主观细节无限返工（通常 2~3 轮改查内收敛）。'
            '没有视觉通道时明确缺项，不向不能看图的子 Agent 反复委派。\n'
            + recreate_block
            + (graphics_reminder() if graphics else '')
            + (figure_reminder() if figure else '')
            + game_block
            + preview_line
            + '已有开发服务先探活复用，连续失败先读日志定位原因。'
            + open_preview_line
            + '验收命令：python -m codepulse.ui_test <URL或本地HTML路径> [--plan plan.json | --plan-json JSON] --output 截图目录'
            '（若环境中“应用 Python”与“命令行 Python”不同，请优先用应用 Python 执行 codepulse.ui_test；'
            '将其作为黑盒 CLI 直接调用，必要时仅看 --help，不要读取 CodePulse 的 ui_test.py / ui_metrics.py 等自身源码；'
            '若当前工具列表没有 read_image / review_ui / verify_task，不要用 discover_tools 反复搜索，直接按下方命令验收并说明未看图缺项）。'
            '（静态 HTML 省略 plan 时也会自动执行双视口布局/画质/报错冒烟测试并截首屏与整页；请勿在 verify_task 与交付收尾前删除截图目录，可输出到 .codepulse/ 下或待收尾后再清理）。'
            + plan_hint
            + '也可用 run 执行同等浏览器测试并输出唯一一行 CODEPULSE_UI_TEST=JSON 回执，随后 verify_task(checks=[{"kind":"ui","tool_id":"该 run ID"}]) 并读取截图。'
            '源码再修改后须重测；不能运行浏览器或看图时如实标明未验收项。'
            '验收通过后，若有可打开的主入口文件（如 index.html），务必调用 deliver 登记该主入口文件（不要登记零散 JS/CSS 源码或测试截图），以便回复底部直接出现可一键打开的产物卡片。'
            + ('（角色/插画可直接跑 1 次 `ui_test` 看整屏与窄屏图确认，无需自写额外裁图脚本，无硬伤即 1 轮交付。）' if figure else ''))


def probe_ui_content(path: Path, data: bytes) -> tuple[bool, bool]:
    """Classify already published bytes in the mutation worker. Keep no source text."""
    suffix = path.suffix.lower()
    if suffix not in _UI_SUFFIXES | _SCRIPT_UI_SUFFIXES | _STYLE_SHADER_SUFFIXES:
        return False, False
    if len(data) > 4_000_000:
        return suffix in _UI_SUFFIXES, False
    sample = data if len(data) <= 512_000 else data[:256_000] + b'\n' + data[-256_000:]
    text = sample.decode('utf-8', errors='ignore')
    return (suffix in _UI_SUFFIXES and UIQuality._has_render_or_vector_art(text),
            suffix not in {'.css', '.scss'} and bool(_PRODUCT_GRAPHICS.search(text)))


async def probe_published_file(project, path: str) -> tuple[bool, bool]:
    import asyncio

    suffix = Path(path).suffix.lower()
    if suffix not in _UI_SUFFIXES | _SCRIPT_UI_SUFFIXES | _STYLE_SHADER_SUFFIXES:
        return False, False

    def probe():
        return UIQuality(project)._fallback_probe(path, suffix)

    try:
        return await asyncio.wait_for(asyncio.to_thread(probe), timeout=2.0)
    except TimeoutError:
        # Require a visual check for a page whose markup could not be inspected.
        return suffix in _UI_SUFFIXES, False


class UIQuality:
    def __init__(self, project):
        self.project = Path(project).resolve()
        self.active = False
        self.game = False
        self.graphics = False
        self.recreate = False
        self.changed = False
        self.position = 0
        self.revision = 0
        self.tested_revision = -1
        self.screenshots = set()
        self.primary_screenshots = set()
        self.screenshot_stamps = {}
        self.screenshot_hashes = {}
        self.screenshot_groups = {}
        self.accepted_run_ids = set()
        self.viewed = {}
        self.visual_issues = {}
        self.visual_advisories = {}
        self.tool_positions = {}
        self.sources = {}
        self.recovery_attempts = 0
        self.max_recovery_attempts = 2
        self._last_recovery_position = -1
        self.visual_tools = None
        self.has_start_preview = True
        self.has_open_preview = True
        self.has_generate_image = False
        self.visual_failures = {}
        # 本会话用户附带的参考图落盘路径（供 review_ui reference_path 或 read_image 直接引用）。
        self.reference_images = []
        # 复刻任务中模型自行查看过的本地参考图（验收时提醒并排重看，防止长轮次后遗忘原版观感）。
        self.discovered_references = []
        # 回执里带实测画面指标时为 True：没有读图通道也能靠数字完成画面验收。
        self.metrics_ready = False
        # 2D 角色/插画：验收要多一条"造型判据"，且必须有一张主体局部特写。
        self.figure = False
        # 本轮测试里的局部特写（kind=region）。整屏图看不出 3~5px 的改动，
        # 没有特写就没有能判造型的证据，这一条是硬闸门而不是建议。
        self.region_screenshots = set()
        # 保留上一轮关键截图（优先局部特写 + 桌面主图），供多轮修改做回归对照，防止修好 A 却改断 B。
        self.previous_round_screenshots = []
        # 保留本轮 ui_metrics 返回的 SVG 结构告警（避免只在回执日志里被主模型忽略）。
        self.metric_warnings = []
        # 测试通过且无看图通道时，模型可能在收尾前顺手清理临时截图目录；
        # 与“源码被改”或“截图被覆写”区分开，避免误触发无意义的重新测试。
        self.screenshots_cleaned = False
        # 有界 UI 文件快照：用于判断非只读 run 命令（如 taskkill / 清理临时文件 / python build.py）
        # 是否真的新增/删除/修改了 UI 源文件；超出上限时退回 command_kind 保守判定。
        self._ui_snapshot = None
        self._ui_snapshot_truncated = False

    def set_reference_images(self, records):
        self.reference_images = list(records or ())

    def set_visual_tools(self, exposed, *, has_generate_image=None):
        """Bind to the filtered request, never to the unfiltered registry."""
        names = set(exposed)
        self.visual_tools = names & {'read_image', 'review_ui'}
        self.has_start_preview = 'start_preview' in names
        self.has_open_preview = 'open_preview' in names
        self.has_test_runner = bool(names & {'run', 'browser', 'verify_task'})
        if has_generate_image is not None:
            self.has_generate_image = bool(has_generate_image) and 'generate_image' in names

    def visual_status(self):
        tools = self.visual_tools
        channel = ('unknown' if tools is None else 'direct' if 'read_image' in tools
                   else 'review_ui' if 'review_ui' in tools else 'unavailable')
        test_position = getattr(self, '_test_position', self.position)
        primary = getattr(self, 'primary_screenshots', set())
        raw_pending = sorted(
            (path for path in self.screenshots if self.viewed.get(path, -1) <= test_position),
            key=lambda path: (path not in primary, path),
        )
        pending, seen_groups = [], set()
        for path in raw_pending:
            group = self._screenshot_group(path)
            if group and group in seen_groups:
                continue
            if group:
                seen_groups.add(group)
            pending.append(path)
        failures = [dict(tool=name, **failure) for name, failure in sorted(self.visual_failures.items())
                    if tools is None or name in tools]
        return {'channel': channel, 'available_tools': sorted(tools or ()),
                'total': len(self.screenshots), 'pending_count': len(pending),
                'pending_screenshots': pending[:8], 'failures': failures}

    @property
    def recovery_requested(self) -> bool:
        return self.recovery_attempts >= self.max_recovery_attempts

    @recovery_requested.setter
    def recovery_requested(self, value: bool) -> None:
        self.recovery_attempts = self.max_recovery_attempts if value else 0

    def can_trigger_recovery(self) -> bool:
        """Allow up to max_recovery_attempts only when the model made tool progress since the last nudge."""
        if not self.can_recover() or self.recovery_attempts >= self.max_recovery_attempts:
            return False
        return self._last_recovery_position < 0 or self.position > self._last_recovery_position

    def mark_recovery_triggered(self) -> None:
        self.recovery_attempts += 1
        self._last_recovery_position = self.position

    def can_recover(self):
        """Do not spend another model request on an unavailable visual channel or missing test runner."""
        missing = self.assessment()['missing']
        if not missing:
            return False
        if self.visual_tools == set() and len(missing) == 1 and missing[0].startswith('查看本次测试'):
            return False
        if getattr(self, 'has_test_runner', None) is False and len(missing) == 1 and missing[0] == '桌面与窄屏的真实交互和布局测试':
            return False
        return True

    def request(self, text):
        text = text or ''
        graphics = bool(_GRAPHICS.search(text))
        recreate = bool(_RECREATE.search(text))
        if recreate:
            self.recreate = True
        # 图形类措辞本身就是网页产物：不必等用户说"网页/前端"。
        prose_only = bool(_PROSE_REQUEST.search(text)) and not graphics and not _CODE_DELIVERY_CUE.search(text)
        if not prose_only and _ACTION.search(text) and (_TARGET.search(text) or graphics):
            self.active = True
            self.game = self.game or bool(re.search(r'游戏|飞机大战|\bgame\b', text, re.I))
            # 3D 游戏两套口径都要：玩法节奏与画面质感是两件事。
            self.graphics = self.graphics or graphics
            self.recreate = self.recreate or recreate
            self._ensure_ui_snapshot()
        # 角色/插画类措辞：走造型判据。只认"要画一个东西"的意图，
        # 不因为页面里出现"角色"两个字就把普通版面也拽进来。
        # "画/绘制"不在 _ACTION 词表里（避免误伤改配置之类的任务），但它们
        # 与插画词组合时就是明确的美术意图，应当直接激活。
        if _FIGURE.search(text) and (_ACTION.search(text) or re.search(r'画|绘', text)):
            self.active = True
            self.figure = True
            self._ensure_ui_snapshot()

    def note_vector_figure(self, content: str) -> bool:
        """产物驱动：一个 SVG 场景（viewBox + 十余个图元）就是插画，不必等用户说"角色"。

        图标、折线图这类只有两三个图元的 SVG 不在此列——它们的验收口径是版面，
        不是造型。
        """
        if self.figure or not content:
            return False
        if not _SVG_VIEWBOX.search(content):
            return False
        if len(_VECTOR_SHAPE.findall(content)) < _VECTOR_FIGURE_MIN_SHAPES:
            return False
        self.figure = True
        return True

    def output_floor(self):
        """本任务要求的单轮输出下限；非交付物任务返回 0（沿用档位预算）。

        判据复用本模块已有的 ``active``，不在预算层再写一份"什么算网页/3D"的
        词表——两处词表迟早会漂移：一处认 3D、另一处不认，就会出现"闸门知道
        要看画面、预算却仍按改错别字给额度"的自相矛盾。
        """
        from .capability import ARTIFACT_OUTPUT_FLOOR

        return ARTIFACT_OUTPUT_FLOOR if self.active else 0

    @staticmethod
    def _has_render_or_vector_art(text: str) -> bool:
        if _MARKUP.search(text):
            return True
        return bool(_SVG_VIEWBOX.search(text) and len(_SVG_PRIMITIVE.findall(text)) >= 4)

    def _read_probe_slices(self, path: str) -> str | None:
        """Read head + tail slices so embedded vendor bundles do not hide trailing scene code."""
        target = self._path(path) if path else ''
        if not target or not Path(target).is_file():
            return None
        try:
            size = Path(target).stat().st_size
            if size > 4_000_000:
                return None
            with open(target, 'rb') as handle:
                head = handle.read(256_000)
                tail = b''
                if size > 256_000:
                    handle.seek(max(256_000, size - 256_000))
                    tail = handle.read(256_000)
        except OSError:
            return None
        return (head + b'\n' + tail).decode('utf-8', errors='ignore')

    def _fallback_probe(self, path: str, suffix: str) -> tuple[bool, bool]:
        # Older callers may not provide the mutation worker's summary.
        if suffix not in _UI_SUFFIXES | _SCRIPT_UI_SUFFIXES | {'.glsl', '.vert', '.frag', '.wgsl'}:
            return False, False
        sample = self._read_probe_slices(path)
        if sample is None:
            stamp = self._stamp(self._path(path))
            return bool(suffix in _UI_SUFFIXES and stamp and stamp[1] > 4_000_000), False
        return self._has_render_or_vector_art(sample), bool(_PRODUCT_GRAPHICS.search(sample))

    def _path(self, path):
        return str((self.project / path).resolve())

    @staticmethod
    def _stamp(path):
        try:
            info = Path(path).stat()
            return info.st_mtime_ns, info.st_size
        except OSError:
            return None

    _hash_cache: dict[str, tuple[tuple[int, int], str]] = {}

    @classmethod
    def _file_hash(cls, path):
        stamp = cls._stamp(path)
        if stamp is None:
            return None
        cached = cls._hash_cache.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            return None
        if len(cls._hash_cache) >= 64:
            cls._hash_cache.clear()
        cls._hash_cache[path] = (stamp, digest)
        return digest

    def _screenshot_group(self, path: str) -> str | None:
        return self.screenshot_groups.get(path) or self.screenshot_hashes.get(path)

    @staticmethod
    def _thumb_info(path: str):
        from PIL import Image
        try:
            with Image.open(path) as img:
                return img.size, img.convert('RGB').resize((32, 32)).tobytes()
        except (OSError, ValueError):
            return None

    def _build_screenshot_groups(self, evidence) -> dict[str, str]:
        groups = {path: digest for path, digest in self.screenshot_hashes.items() if digest}
        for viewport in evidence.get('viewports', ()):
            primary = self._path(viewport['screenshot'])
            p_info = self._thumb_info(primary)
            if p_info is None:
                continue
            p_size, p_bytes = p_info
            p_key = groups.setdefault(primary, primary)
            for item in viewport.get('screenshots', ()):
                if item.get('kind') not in {'initial', 'full_page'}:
                    continue
                cand = self._path(item['path'])
                if cand == primary:
                    continue
                c_info = self._thumb_info(cand)
                if c_info is None:
                    continue
                c_size, c_bytes = c_info
                if c_size == p_size:
                    diff = sum(abs(a - b) for a, b in zip(p_bytes, c_bytes)) / len(p_bytes)
                    if diff < 3.0:
                        groups[cand] = p_key
        return groups

    def _mark_viewed(self, resolved_path: str) -> None:
        self.viewed[resolved_path] = self.position
        group = self._screenshot_group(resolved_path)
        if group:
            for other in self.screenshots:
                if self._screenshot_group(other) == group:
                    self.viewed[other] = self.position

    def _reset_test_evidence(self):
        if self.screenshots:
            candidates = list(dict.fromkeys([
                *sorted(self.region_screenshots)[:2],
                *sorted(self.primary_screenshots)[:1],
            ]))
            existing = [p for p in candidates if Path(p).is_file()]
            if existing:
                self.previous_round_screenshots = existing
        self.changed = True
        self.revision = self.position
        self.screenshots.clear()
        self.primary_screenshots.clear()
        self.screenshot_hashes.clear()
        self.screenshot_groups.clear()
        self.visual_issues.clear()
        self.visual_advisories.clear()
        self.metric_warnings.clear()
        self.metrics_ready = False
        self.screenshots_cleaned = False

    _UI_SCAN_SKIP_DIRS = frozenset({
        '.git', 'node_modules', '.venv', 'venv', '__pycache__', '.codepulse',
        '.pytest_cache', '.mypy_cache', '.ruff_cache', 'target',
    })

    def _snapshot_ui_files(self, *, max_entries: int = 4000, max_files: int = 1500) -> tuple[dict[str, tuple[int, int]] | None, bool]:
        """Bounded snapshot of UI source files (path -> (mtime_ns, size))."""
        import os

        tracked_suffixes = _UI_SUFFIXES | _SCRIPT_UI_SUFFIXES | _STYLE_SHADER_SUFFIXES
        snapshot: dict[str, tuple[int, int]] = {}
        visited = 0
        try:
            for root, dirs, files in os.walk(self.project):
                dirs[:] = [d for d in dirs if d not in self._UI_SCAN_SKIP_DIRS]
                visited += len(dirs) + len(files)
                if visited > max_entries:
                    return None, True
                root_path = Path(root)
                for fname in files:
                    if Path(fname).suffix.lower() not in tracked_suffixes:
                        continue
                    fpath = root_path / fname
                    stamp = self._stamp(str(fpath))
                    if stamp is not None:
                        snapshot[str(fpath.resolve())] = stamp
                        if len(snapshot) > max_files:
                            return None, True
        except OSError:
            return None, True
        return snapshot, False

    def _ensure_ui_snapshot(self) -> None:
        if self._ui_snapshot is None and not self._ui_snapshot_truncated:
            self._ui_snapshot, self._ui_snapshot_truncated = self._snapshot_ui_files()

    def _refresh_sources(self):
        for path, previous in list(self.sources.items()):
            current = self._stamp(path)
            if current != previous:
                self._reset_test_evidence()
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
            if name == 'write':
                content = str(args.get('content') or '')
            elif isinstance(args.get('edits'), list):
                content = '\n'.join(
                    str(item.get('new_string') or '')
                    for item in args['edits']
                    if isinstance(item, dict)
                )
            else:
                content = str(args.get('new_string') or args.get('content') or '')
            suffix = Path(path).suffix.lower()
            # 产物驱动激活：写/改一个真正在渲染或交互的页面就进入工作流。
            # 不看字数、也不看用户第一句里有没有"网页"——分块写文件同样会进来。
            # 静态报告（无 canvas/script/事件绑定）仍然不激活。
            graphics = bool(_PRODUCT_GRAPHICS.search(content))
            renders = suffix in _UI_SUFFIXES and self._has_render_or_vector_art(content)
            probe = getattr(result, 'ui_probe', None)
            if probe is None and not graphics and (not self.graphics or not (self.active or renders)):
                probe = self._fallback_probe(path, suffix)
            if suffix in _UI_SUFFIXES and (self.active or renders or (probe and probe[0])):
                self.active = True
            elif suffix in _SCRIPT_UI_SUFFIXES and not self.active and _JS_RENDER_MARKUP.search(content):
                self.active = True
            if graphics or (probe and probe[1]):
                self.active = True
                self.graphics = True
            # 写出来的就是一个 SVG 场景时，造型口径自动生效，不等用户事后纠正。
            if self.active:
                self.note_vector_figure(content)
            if self.active and suffix in _UI_SUFFIXES | _SCRIPT_UI_SUFFIXES | _STYLE_SHADER_SUFFIXES:
                self._reset_test_evidence()
                resolved = self._path(path)
                stamp = self._stamp(resolved)
                self.sources[resolved] = stamp
                if self._ui_snapshot is not None:
                    if stamp is None:
                        self._ui_snapshot.pop(resolved, None)
                    else:
                        self._ui_snapshot[resolved] = stamp
        if name == 'run' and self.active:
            recorded = False
            if isinstance(result.content, str) and RECEIPT_PREFIX in result.content:
                try:
                    evidence = ui_test_evidence(result, lambda p: Path(self._path(p)))
                except (ValueError, KeyError, TypeError, OSError):
                    evidence = None
                if evidence is not None:
                    self.accepted_run_ids.add(call.tool_id)
                    self._record_ui_evidence(evidence, self.position)
                    recorded = True
            if not recorded:
                current_snap, truncated = self._snapshot_ui_files()
                if current_snap is not None and not truncated and self._ui_snapshot is not None:
                    if current_snap != self._ui_snapshot:
                        self._reset_test_evidence()
                        for changed_path, changed_stamp in current_snap.items():
                            if self._ui_snapshot.get(changed_path) != changed_stamp:
                                self.sources[changed_path] = changed_stamp
                        self._ui_snapshot = current_snap
                else:
                    from .permission.commands import command_kind
                    from .permission.sandbox import PathSandbox

                    cmd_text = str(args.get('command') or '').strip()
                    if not cmd_text or command_kind(cmd_text, PathSandbox(self.project)) != 'read_only':
                        self.changed = True
                    if current_snap is not None and not truncated:
                        self._ui_snapshot = current_snap
                        self._ui_snapshot_truncated = False
            else:
                snap, trunc = self._snapshot_ui_files()
                if snap is not None and not trunc:
                    self._ui_snapshot = snap
                    self._ui_snapshot_truncated = False
        if name == 'read_image' and result.image is not None and path:
            resolved_img = self._path(path)
            self._mark_viewed(resolved_img)
            if (self.recreate and resolved_img not in self.screenshots
                    and Path(resolved_img).is_file()
                    and resolved_img not in self.discovered_references):
                self.discovered_references.append(resolved_img)
                if len(self.discovered_references) > 3:
                    self.discovered_references = self.discovered_references[-3:]
        if name == 'review_ui' and path and result.verification:
            evidence = result.verification
            if evidence.get('scope') == 'ui_visual_review' and evidence.get('path') == self._path(path):
                self._mark_viewed(self._path(path))
                self.visual_issues[self._path(path)] = evidence.get('blocking_issues', [])
                self.visual_advisories[self._path(path)] = evidence.get('advisory_issues', [])
        if name != 'verify_task':
            return
        try:
            report = json.loads(result.content)
            for check in report.get('checks', []):
                evidence = check.get('evidence', {})
                source = self.tool_positions.get(evidence.get('tool_id'), -1)
                if check.get('kind') == 'ui' and check.get('passed') and source >= self.revision and source > 0:
                    self._record_ui_evidence(evidence, source)
        except (ValueError, TypeError, KeyError, AttributeError):
            return

    def _record_ui_evidence(self, evidence, source: int) -> None:
        self.tested_revision = self.revision
        self.metrics_ready = bool(evidence.get('visual_metrics')) or any(
            item.get('kind') == 'visual'
            for viewport in evidence.get('viewports', [])
            for item in viewport.get('checks', []))
        self.primary_screenshots = {self._path(v['screenshot']) for v in evidence['viewports']}
        captures = {self._path(p) for v in evidence['viewports'] for p in screenshot_paths(v)}
        self.region_screenshots = {
            self._path(item['path'])
            for v in evidence.get('viewports', [])
            for item in v.get('screenshots', [])
            if item.get('kind') == 'region' and item.get('path')
        }
        if source != getattr(self, '_test_position', -1) or captures != self.screenshots:
            self.screenshot_stamps = {path: self._stamp(path) for path in captures}
            self.screenshot_hashes = {path: self._file_hash(path) for path in captures}
            self.screenshot_groups = self._build_screenshot_groups(evidence)
        warnings = []
        structural_keys = ('带描边闭合形状', '带完整外框线', '偏粗描边', '纯折线闭合多边形', '未检测到贝塞尔曲线')
        for viewport in evidence.get('viewports', []):
            for item in viewport.get('checks', []):
                for msg in item.get('warnings', ()) or ():
                    if isinstance(msg, str) and any(key in msg for key in structural_keys) and msg not in warnings:
                        warnings.append(msg)
        self.metric_warnings = warnings[:3]
        self.screenshots = captures
        self.screenshots_cleaned = False
        self._test_position = source

    def assessment(self):
        self._refresh_sources()
        missing = []
        self.screenshots_cleaned = False
        if self.active and self.changed:
            modified = []
            vanished = []
            if self.tested_revision == self.revision:
                for path in self.screenshots:
                    current = self._stamp(path)
                    if current is None:
                        vanished.append(path)
                    elif current != self.screenshot_stamps.get(path):
                        modified.append(path)
            if self.tested_revision != self.revision:
                missing.append('桌面与窄屏的真实交互和布局测试')
            elif modified:
                missing.append('本次测试截图已改变，需要重新运行测试并查看最新截图')
            elif vanished:
                if (self.metrics_ready and self.visual_tools == set()
                        and not any(self.visual_issues.get(path) for path in self.screenshots)):
                    self.screenshots_cleaned = True
                else:
                    missing.append('本次测试截图已缺失，需要重新运行测试并查看最新截图')
            elif self.graphics and not self.metrics_ready:
                missing.append('画面指标未测：重跑 ui_test 并保留 kind=visual 断言'
                               '（饱和度、亮度分布、canvas 后备缓冲），没有数字不算验收')
            elif not (self.metrics_ready and self.visual_tools == set()) and (
                    not self.screenshots
                    or any(self.viewed.get(path, -1) <= self._test_position for path in self.screenshots)):
                missing.append('查看本次测试生成的截图并检查视觉效果'
                               + ('（本轮未提供 read_image 或 review_ui）' if self.visual_tools == set() else ''))
            elif any(self.visual_issues.get(path) for path in self.screenshots):
                missing.append('修复视觉审查指出的遮挡、裁切或无法阅读等严重问题并重新验收')
        result = {'status': 'partial' if missing else 'checked' if self.active and self.changed else 'not_required',
                  'active': self.active, 'game': self.game, 'graphics': self.graphics,
                  'missing': missing,
                  'visual_review': self.visual_status(),
                  'scope': '记录运行断言、画面指标和截图输入；指标只判渲染是否成立，'
                           '不自动判定美观、手感或所有业务需求'}
        if self.screenshots_cleaned:
            result['screenshots_cleaned'] = True
        return result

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
            details.append('本轮已提供 read_image，直接用 read_image 亲自查看实际截图并与用户参考图对照，无需转交其他模型。')
        if visual['pending_count']:
            details.append('待看截图 ' + str(visual['pending_count']) + ' 张，先处理：'
                           + json.dumps(visual['pending_screenshots'][:8], ensure_ascii=False))
        if self.reference_images:
            if visual['channel'] == 'direct':
                ref_hint = '用户附带的参考图本地路径（可用 read_image 重看原图并与当前截图对照）：'
            else:
                ref_hint = '用户附带的参考图本地路径（调用 review_ui 时可直接传入 reference_path 做同屏对比）：'
            details.append(ref_hint + json.dumps(self.reference_images[-4:], ensure_ascii=False))
        elif self.recreate and visual['pending_count'] and self.discovered_references:
            details.append('验收当前截图时，请在同回合重新 read_image 以下本地原版参考图并排对照，避免长轮次后遗忘原版构图与色彩：'
                           + json.dumps(self.discovered_references[-2:], ensure_ascii=False))
        prev_shots = [p for p in self.previous_round_screenshots if Path(p).is_file() and p not in self.screenshots]
        if visual['pending_count'] and prev_shots:
            if visual['channel'] == 'review_ui':
                details.append('本轮为多轮复测，调用 review_ui 时可传入 previous_path 做前后回归对照（防止修好局部却改断原本正常的连接）：'
                               + json.dumps(prev_shots[:2], ensure_ascii=False))
            elif visual['channel'] == 'direct':
                details.append('本轮为多轮复测，查看新图时请与上一轮关键截图并排对照，核对未引入新的脱节/悬空退化：'
                               + json.dumps(prev_shots[:2], ensure_ascii=False))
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
        advisories = [dict(path=path, **{key: str(issue.get(key, ''))[:200]
                                         for key in ('region', 'problem', 'suggestion')})
                      for path in sorted(self.screenshots) for issue in self.visual_advisories.get(path, [])][:3]
        if advisories:
            details.append('当前截图的较明显视觉瑕疵（建议一并修复后重测）：'
                           + json.dumps(advisories, ensure_ascii=False))
        if self.screenshots_cleaned:
            details.append('本次测试截图已在指标通过后被清理；本轮无读图通道，无需仅因清理重跑，'
                           '请保留截图目录约束并在后续需要看图时重跑。')
        if self.metric_warnings:
            details.append('本次 DOM/SVG 结构预警（请消除剪纸拼贴描边与粗线肢体）：'
                           + json.dumps(self.metric_warnings, ensure_ascii=False))
        tested = bool(self.changed and self.tested_revision == self.revision and self.screenshots)
        return (workflow_reminder(self.game, self.graphics,
                                  has_start_preview=self.has_start_preview,
                                  has_open_preview=self.has_open_preview,
                                  recreate=self.recreate,
                                  has_generate_image=self.has_generate_image,
                                  tested=tested, figure=self.figure)
                + ('\n当前尚缺：' + '；'.join(pending) if pending else '')
                + ('\n' + '\n'.join(details) if details else ''))
