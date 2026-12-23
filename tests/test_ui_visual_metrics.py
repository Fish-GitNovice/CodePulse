"""画面指标与图形闸门：渲染是否成立要有数字，不能只看「跑起来了」。"""
import asyncio
import json
from pathlib import Path

from PIL import Image
import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.skills import ActiveSkills, Catalog
from codepulse.tool import new_default_registry
from codepulse.tool.base import Result
from codepulse.tool.load_skill import LoadSkillTool
from codepulse.ui_metrics import canvas_failure, judge, measure
from codepulse.ui_quality import RECEIPT_PREFIX, UIQuality, ui_test_evidence

RENDER_HTML = ('<!doctype html><canvas id="c"></canvas><script>'
               'const renderer = new THREE.WebGLRenderer({canvas: document.querySelector("#c")});'
               'requestAnimationFrame(() => renderer.render(scene, camera));</script>')


def gradient(path, size=(1280, 800)):
    image = Image.linear_gradient('L').resize(size).convert('RGB')
    image.save(path)
    return path


def flat(path, size=(1280, 800), color=(128, 128, 128)):
    Image.new('RGB', size, color).save(path)
    return path


def receipt(tmp_path, *, visuals=True, canvas=None):
    viewports = []
    for width, height in [(1280, 800), (390, 844)]:
        shot = gradient(tmp_path / f'{width}.png', (width, height))
        checks = [{'name': '开始后进入场景', 'kind': 'interaction', 'passed': True},
                  {'name': '画面完整显示', 'kind': 'layout', 'passed': True}]
        if visuals:
            metrics = {key: 0.5 for key in ('contrast', 'saturation', 'sharpness')}
            metrics.update({'luma_p5': 0.2, 'luma_p95': 0.8, 'dark_ratio': 0.0, 'bright_ratio': 0.0})
            if canvas:
                metrics['canvas'] = canvas
            checks.append({'name': '画面指标', 'kind': 'visual', 'passed': True, 'metrics': metrics})
        viewports.append({'width': width, 'height': height, 'screenshot': str(shot), 'checks': checks})
    return {'url': 'http://127.0.0.1:1/scene.html', 'viewports': viewports}


def command_result(report):
    return Result(json.dumps({'exit_code': 0, 'stdout': RECEIPT_PREFIX + json.dumps(report),
                              'stderr': '', 'output_complete': True}))


def observe(quality, name, args=None, result=None, tool_id=None):
    quality.observe(ToolCallComplete(tool_id or f'{name}-{quality.position}', name, args or {}),
                    result or Result('saved'))


def verified(quality, report):
    observe(quality, 'verify_task', result=Result(json.dumps({
        'status': 'passed', 'checks': [{'kind': 'ui', 'passed': True, 'evidence': {**report, 'tool_id': 'tested'}}]})))


def metrics_for(path):
    return measure(path)


def test_blank_and_flat_screens_fail_the_metric_gate(tmp_path):
    blank = Image.new('RGB', (1280, 800), 'white')
    blank_path = tmp_path / 'blank.png'
    blank.save(blank_path)
    verdict = judge(metrics_for(blank_path))
    assert not verdict['passed'] and '纯色' in verdict['failures'][0]

    flat_path = flat(tmp_path / 'flat.png')
    verdict = judge(metrics_for(flat_path))
    assert not verdict['passed'] and '灰平' in verdict['failures'][0]


def test_a_rendered_scene_passes_and_reports_its_numbers(tmp_path):
    path = gradient(tmp_path / 'scene.png')
    metrics = metrics_for(path)
    verdict = judge(metrics)
    assert verdict['passed'], verdict
    assert metrics['contrast'] > 0.5 and 0 <= metrics['saturation'] <= 1


def test_blurry_canvas_is_caught_from_real_browser_facts():
    blurry = canvas_failure({'buffer_width': 1280, 'buffer_height': 800, 'css_width': 1280,
                            'css_height': 800, 'device_pixel_ratio': 1.5})
    assert blurry and 'setPixelRatio' in blurry
    # Single-axis stretched blurry canvas (e.g. wide width but tiny height) must also be caught.
    squashed = canvas_failure({'buffer_width': 1280, 'buffer_height': 200, 'css_width': 1280,
                               'css_height': 800, 'device_pixel_ratio': 1})
    assert squashed and '1280×200' in squashed
    assert canvas_failure({'buffer_width': 2560, 'buffer_height': 1600, 'css_width': 1280,
                           'css_height': 800, 'device_pixel_ratio': 2}) is None
    assert canvas_failure(None) is None


def test_visual_check_needs_measurements_not_a_claim(tmp_path):
    report = receipt(tmp_path)
    evidence = ui_test_evidence(command_result(report), Path)
    assert evidence['visual_metrics']
    forged = receipt(tmp_path, visuals=False)
    forged['viewports'][0]['checks'].append({'name': '画面很好', 'kind': 'visual', 'passed': True})
    with pytest.raises(ValueError, match='实测指标'):
        ui_test_evidence(command_result(forged), Path)


def test_visual_check_can_replace_the_second_interaction(tmp_path):
    report = receipt(tmp_path, visuals=True)
    for viewport in report['viewports']:
        viewport['checks'] = [check for check in viewport['checks'] if check['kind'] != 'interaction']
    evidence = ui_test_evidence(command_result(report), Path)  # 交互为 0，由画面指标顶上
    assert len(evidence['viewports']) == 2


def test_graphics_request_gets_graphics_language_and_web_requests_do_not(tmp_path):
    scene = UIQuality(tmp_path)
    scene.request('做一个低多边形 3D 林间小屋场景，可以拖拽旋转缩放')
    assert scene.active and scene.graphics and not scene.game
    reminder = scene.reminder()
    assert '【图形/3D 场景验收】' in reminder and 'setPixelRatio' in reminder

    site = UIQuality(tmp_path)
    site.request('设计一个二十八宿网站')
    assert site.active and not site.graphics
    assert '【图形/3D 场景验收】' not in site.reminder()


def test_incremental_writes_still_enter_the_workflow(tmp_path):
    page = tmp_path / 'index.html'
    page.write_text('<div id="hud"></div>', encoding='utf-8')
    quality = UIQuality(tmp_path)
    # 骨架先写一小段，再分块补：edit 也必须能激活，而不是只认第一次 write。
    observe(quality, 'write', {'path': 'index.html', 'content': '<div id="hud"></div>'})
    assert not quality.active
    page.write_text(RENDER_HTML, encoding='utf-8')
    observe(quality, 'edit', {'path': 'index.html', 'content': 'renderer.render(scene, camera);'})
    assert quality.active
    assert quality.assessment()['status'] == 'partial'


def test_three_js_product_marks_the_task_as_graphics(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('做一个森林小屋')
    observe(quality, 'write', {'path': 'index.html', 'content': RENDER_HTML + ' ' * 900})
    assert quality.active and quality.graphics
    assert '【图形/3D 场景验收】' in quality.reminder()


def test_graphics_delivery_requires_measured_metrics_even_without_vision(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('做一个 3D 小岛场景')
    quality.set_visual_tools({'run', 'verify_task'})   # 没有 read_image / review_ui
    observe(quality, 'write', {'path': 'index.html', 'content': RENDER_HTML})
    report = receipt(tmp_path, visuals=False)
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    missing = quality.assessment()['missing']
    assert missing and missing[0].startswith('画面指标未测')
    # 指标缺失必须能被补救，不能因为「没有读图通道」就直接放弃。
    assert quality.can_recover()


def test_graphics_delivery_passes_with_measured_metrics_and_real_canvas(tmp_path):
    quality = UIQuality(tmp_path)
    quality.request('做一个低多边形 3D 场景')
    quality.set_visual_tools({'run', 'verify_task'})
    observe(quality, 'write', {'path': 'index.html', 'content': RENDER_HTML})
    report = receipt(tmp_path, visuals=True, canvas={
        'buffer_width': 2560, 'buffer_height': 1600, 'css_width': 1280, 'css_height': 800,
        'device_pixel_ratio': 2})
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    assert quality.assessment()['status'] == 'checked', quality.assessment()


def test_visual_metrics_never_skip_screenshot_review_when_visual_tools_exist(tmp_path):
    from codepulse.llm import ImageBlock

    quality = UIQuality(tmp_path)
    quality.request('做一个网页版植物大战僵尸游戏')
    quality.set_visual_tools({'run', 'verify_task', 'read_image'})
    observe(quality, 'write', {'path': 'game.html', 'content': '<canvas id="c"></canvas><script>requestAnimationFrame(()=>{})</script>'})
    report = receipt(tmp_path, visuals=True, canvas={
        'buffer_width': 2560, 'buffer_height': 1600, 'css_width': 1280, 'css_height': 800,
        'device_pixel_ratio': 2})
    observe(quality, 'run', result=command_result(report), tool_id='tested')
    verified(quality, report)
    # 有 read_image 时，即便 ui_test 输出了 visual_metrics，也不得跳过看图验收。
    assert quality.assessment()['status'] == 'partial', quality.assessment()
    assert any('截图' in item for item in quality.assessment()['missing'])
    for viewport in report['viewports']:
        observe(quality, 'read_image', {'path': viewport['screenshot']},
                Result('image', image=ImageBlock('image/png', 'AA==')))
    assert quality.assessment()['status'] == 'checked', quality.assessment()


class Writer:
    name = model = 'offline'
    context_window = 128000

    def __init__(self):
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield TextDelta('ready')
        yield StreamEnd(stop_reason='stop')


def guides(request):
    import re
    env = request.system.environment
    marker = '## Active Skills\n'
    idx = env.find(marker)
    if idx < 0:
        return []
    tail = env[idx + len(marker):]
    if '<skill name="' in tail:
        found = [
            {'name': m.group(1), 'source': m.group(2), 'body': m.group(3)}
            for m in re.finditer(r'<skill name="([^"]+)" source="([^"]+)">\n(.*?)\n</skill>', tail, re.DOTALL)
        ]
        if found:
            return [found]
    block = env[idx:].split('\n\n', 1)[0]
    return [json.loads(block.split('\n', 2)[2])['active_skills']]


def test_graphics_guide_is_injected_for_scene_requests(tmp_path):
    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    assert 'graphics' in catalog.names()
    registry = new_default_registry(tmp_path)
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    writer = Writer()
    agent = Agent(writer, registry, 'system', active_skills=active)
    conversation = Conversation()
    conversation.add_user('做一个低多边形 3D 林间小屋场景')

    async def collect():
        return [event async for event in agent.run(conversation)]

    events = asyncio.run(collect())
    assert not [event.err for event in events if event.err]
    names = [item['name'] for item in guides(writer.requests[0])[0]]
    assert 'graphics' in names and 'frontend' in names
    body = next(item['body'] for item in guides(writer.requests[0])[0] if item['name'] == 'graphics')
    assert 'setPixelRatio' in body and 'castShadow' in body


# ── 真浏览器接线：画面断言必须真的出现在回执里 ─────────────────────────────

SCENE = '''<!doctype html><html><meta charset="utf-8"><title>scene</title>
<style>html,body{margin:0;height:100%;overflow:hidden}canvas{display:block;width:100%;height:100%}</style>
<canvas id="scene" width="{width}" height="{height}"></canvas>
<div id="state">menu</div>
<script>
const canvas = document.querySelector('#scene');
const ctx = canvas.getContext('2d');
const sky = ctx.createLinearGradient(0, 0, 0, canvas.height);
sky.addColorStop(0, '#8ecae6'); sky.addColorStop(1, '#386641');
ctx.fillStyle = sky; ctx.fillRect(0, 0, canvas.width, canvas.height);
for (let i = 0; i < 20; i += 1) {
  ctx.fillStyle = `hsl(${i * 18}, 70%, ${30 + (i % 3) * 15}%)`;
  ctx.fillRect(i * 40, 40, 30, 60);
}
document.querySelector('#state').onclick = () => document.querySelector('#state').textContent = 'on';
</script>'''


def scene_plan():
    steps = [{'action': 'click', 'selector': '#state'},
             {'action': 'expect', 'selector': '#state', 'text': 'on', 'name': '点击切换场景状态'}]
    return {'steps': steps, 'mobile_steps': steps}


@pytest.fixture
def preview_server():
    from codepulse.tool.static_preview import previews
    yield
    previews.close()


def serve(tmp_path, name, width, height):
    (tmp_path / name).write_text(SCENE.replace('{width}', str(width)).replace('{height}', str(height)),
                                 encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('start_preview', {'path': name}))
    assert not result.is_error, result.content
    return json.loads(result.content)['url']


def test_browser_receipt_carries_visual_metrics_for_a_fullscreen_canvas(tmp_path, preview_server):
    from codepulse.ui_test import run_plan
    url = serve(tmp_path, 'scene.html', 1280, 800)
    report = run_plan(url, scene_plan(), tmp_path / 'shots')
    visual = [check for viewport in report['viewports'] for check in viewport['checks']
              if check['kind'] == 'visual']
    assert len(visual) == 2 and all(check['passed'] for check in visual)
    assert visual[0]['metrics']['canvas']['coverage'] >= 0.4
    # 纯展示场景没有两处交互，指标可以顶替——回执必须能被校验通过。
    assert ui_test_evidence(Result(json.dumps({'exit_code': 0, 'output_complete': True,
                                               'stdout': RECEIPT_PREFIX + json.dumps(report)})), Path)


def test_blurry_canvas_blocks_the_receipt_with_an_actionable_reason(tmp_path, preview_server):
    from codepulse.ui_test import run_plan
    url = serve(tmp_path, 'blurry.html', 320, 200)
    with pytest.raises(AssertionError, match='setPixelRatio'):
        run_plan(url, scene_plan(), tmp_path / 'shots')


def test_game_2d_guide_is_injected_for_game_requests(tmp_path):
    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    assert 'game-2d' in catalog.names()
    registry = new_default_registry(tmp_path)
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    writer = Writer()
    agent = Agent(writer, registry, 'system', active_skills=active)
    conversation = Conversation()
    conversation.add_user('使用 HTML 复刻《植物大战僵尸》游戏')

    async def collect():
        return [event async for event in agent.run(conversation)]

    events = asyncio.run(collect())
    assert not [event.err for event in events if event.err]
    names = [item['name'] for item in guides(writer.requests[0])[0]]
    assert 'frontend' in names and 'game-2d' in names
    body = next(item['body'] for item in guides(writer.requests[0])[0] if item['name'] == 'game-2d')
    assert 'ctx.save()' in body and 'ctx.fill()' in body


def test_ui_test_cli_supports_local_html_eval_wait_and_default_smoke(tmp_path):
    import subprocess
    import sys

    html = tmp_path / 'game.html'
    html.write_text(SCENE.replace('{width}', '1280').replace('{height}', '800'), encoding='utf-8')
    # 1. Default smoke test without --plan on a local HTML canvas file
    smoke = subprocess.run(
        [sys.executable, '-m', 'codepulse.ui_test', str(html), '--output', str(tmp_path / 'smoke')],
        capture_output=True, text=True, check=False,
    )
    assert smoke.returncode == 0, smoke.stderr
    assert ui_test_evidence(Result(json.dumps({'exit_code': 0, 'output_complete': True, 'stdout': smoke.stdout})), Path)

    # 2. Inline --plan-json using wait + eval + screenshot + expect
    plan = {
        'steps': [
            {'action': 'wait', 'ms': 50},
            {'action': 'eval', 'expression': "document.querySelector('#state').textContent = 'combat'"},
            {'action': 'screenshot', 'name': '实战态'},
            {'action': 'expect', 'selector': '#state', 'text': 'combat', 'name': 'eval 触发实战状态'},
        ],
    }
    combat = subprocess.run(
        [sys.executable, '-m', 'codepulse.ui_test', str(html),
         '--plan-json', json.dumps(plan, ensure_ascii=False),
         '--output', str(tmp_path / 'combat')],
        capture_output=True, text=True, check=False,
    )
    assert combat.returncode == 0, combat.stderr
    evidence = ui_test_evidence(Result(json.dumps({'exit_code': 0, 'output_complete': True, 'stdout': combat.stdout})), Path)
    assert any(item['name'] == '实战态' for item in evidence['viewports'][0]['screenshots'])


SVG_SCENE = '''<!doctype html><html><meta charset="utf-8"><title>svg-scene</title>
<style>html,body{margin:0;height:100%;overflow:hidden;background:#8ecae6}svg{display:block;width:100%;height:100%}</style>
<svg id="scene" viewBox="120 0 900 520" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <path id="cloudTpl" d="M -60,-30 C -70,-45 -30,-50 0,-35 C 30,-50 70,-40 60,-10 Z"/>
    <g id="wheelTpl"><circle cx="0" cy="0" r="46" fill="none" stroke="#222" stroke-width="8"/></g>
  </defs>
  <rect x="-200" y="0" width="1400" height="440" fill="#a8dadc"/>
  <rect x="-200" y="440" width="1400" height="100" fill="#457b9d"/>
  <g transform="translate(820 96)">
    <circle cx="0" cy="0" r="56" fill="#ffd166"/>
  </g>
  <use href="#cloudTpl" x="300" y="100" fill="#ffffff"/>
  <use href="#wheelTpl" x="450" y="394"/>
  <use href="#wheelTpl" x="650" y="394"/>
  <rect x="1080" y="478" width="90" height="10" rx="5" fill="#f1faee"/>
</svg>'''


def test_svg_defs_transforms_and_bleed_do_not_false_fail_ui_test(tmp_path, preview_server):
    from codepulse.ui_test import run_plan

    (tmp_path / 'svg_scene.html').write_text(SVG_SCENE, encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('start_preview', {'path': 'svg_scene.html'}))
    assert not result.is_error, result.content
    url = json.loads(result.content)['url']
    plan = {'steps': [{'action': 'wait', 'ms': 100}], 'mobile_steps': [{'action': 'wait', 'ms': 100}]}
    report = run_plan(url, plan, tmp_path / 'svg_shots')
    visual = [check for viewport in report['viewports'] for check in viewport['checks'] if check['kind'] == 'visual']
    assert len(visual) == 2 and all(check['passed'] for check in visual)
    vec = visual[0]['metrics']['vector']
    assert vec['in_viewbox_primitives'] >= 5
    assert 0.5 <= vec['content_fill'] <= 1.0


def test_svg_vector_failure_catches_real_broken_geometry():
    from codepulse.ui_metrics import vector_failure

    base = {'contrast': 0.5, 'saturation': 0.3, 'dark_ratio': 0.0, 'bright_ratio': 0.0,
            'luma_p5': 0.2, 'luma_p95': 0.8, 'sharpness': 0.1}
    assert vector_failure({'invisible': True, 'primitive_count': 6})
    assert vector_failure({'primitive_count': 6, 'collapsed_primitives': 6})
    assert vector_failure({'has_viewbox': True, 'primitive_count': 6,
                           'rendered_primitives': 6, 'in_viewbox_primitives': 0, 'content_fill': 0.0})
    assert vector_failure({'has_viewbox': True, 'primitive_count': 6,
                           'rendered_primitives': 6, 'in_viewbox_primitives': 6, 'content_fill': 0.01})
    # Partial out-of-viewBox shapes are non-blocking warnings, not hard failures.
    verdict = judge({**base, 'vector': {
        'has_viewbox': True, 'primitive_count': 6, 'rendered_primitives': 6,
        'in_viewbox_primitives': 5, 'collapsed_primitives': 0, 'content_fill': 0.8,
        'severe_clips': ['rect[1080,478..1170,488] 完全落出 viewBox'],
    }})
    assert verdict['passed']
    assert any('超出 viewBox' in item for item in verdict['warnings'])


def test_svg_single_use_group_expands_primitive_count_and_passes(tmp_path, preview_server):
    from codepulse.ui_test import run_plan

    html = '''<!doctype html><html><meta charset="utf-8"><title>use-group</title>
<style>html,body{margin:0;height:100%;overflow:hidden}svg{display:block;width:100%;height:100%}</style>
<svg id="scene" viewBox="0 0 800 500" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <g id="wholeScene">
      <rect x="0" y="0" width="800" height="360" fill="#8ecae6"/>
      <rect x="0" y="360" width="800" height="140" fill="#219ebc"/>
      <circle cx="640" cy="110" r="48" fill="#ffb703"/>
      <path d="M120,360 Q280,220 440,360 Z" fill="#023047"/>
      <ellipse cx="240" cy="120" rx="70" ry="26" fill="#ffffff"/>
    </g>
  </defs>
  <use href="#wholeScene"/>
</svg>'''
    (tmp_path / 'use_group.html').write_text(html, encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('start_preview', {'path': 'use_group.html'}))
    assert not result.is_error, result.content
    url = json.loads(result.content)['url']
    plan = {'steps': [{'action': 'wait', 'ms': 80}], 'mobile_steps': [{'action': 'wait', 'ms': 80}]}
    report = run_plan(url, plan, tmp_path / 'use_shots')
    vec = report['viewports'][0]['checks'][1]['metrics']['vector']
    assert vec['primitive_count'] == 5 and vec['rendered_instances'] == 1 and vec['in_viewbox_primitives'] == 1


def test_graphics_skill_and_reminder_include_3d_outline_water_and_local_lib_rules(tmp_path):
    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    skill = catalog.get('graphics')
    assert skill is not None
    assert 'BackSide' in skill.prompt_body
    assert 'waterY' in skill.prompt_body
    assert 'wait_for' in skill.prompt_body
    assert 'CSP' in skill.prompt_body
    assert 'Math.max(1, Math.min(devicePixelRatio' in skill.prompt_body
    assert 'hip.z * pedal.z > 0' in skill.prompt_body
    assert 'playing = true' in skill.prompt_body

    quality = UIQuality(tmp_path)
    quality.request('做一个 3D 海风小屋场景')
    reminder = quality.reminder()
    assert 'BackSide' in reminder and 'wait_for' in reminder and 'CDN' in reminder
    assert 'hip.z * pedal.z > 0' in reminder and 'playing = true' in reminder


def test_ui_test_supports_ready_expression_wait_for_offline_and_csp_diagnostics(tmp_path, preview_server):
    from codepulse.ui_test import run_plan

    html = '''<!doctype html><html><meta charset="utf-8"><title>ready-scene</title>
<style>html,body{margin:0;height:100%;overflow:hidden}canvas{display:block;width:100%;height:100%}</style>
<canvas id="scene" width="1280" height="800"></canvas>
<div id="state">loading</div>
<script>
const c = document.querySelector('#scene'), ctx = c.getContext('2d');
const g = ctx.createLinearGradient(0, 0, 0, c.height);
g.addColorStop(0, '#8ecae6'); g.addColorStop(1, '#2a9d8f');
ctx.fillStyle = g; ctx.fillRect(0, 0, c.width, c.height);
setTimeout(() => { window.__sceneReady = true; }, 40);
document.querySelector('#state').onclick = () => {
  setTimeout(() => { window.__interacted = true; document.querySelector('#state').textContent = 'ready'; }, 30);
};
</script>'''
    (tmp_path / 'ready.html').write_text(html, encoding='utf-8')
    registry = new_default_registry(tmp_path)
    res = asyncio.run(registry.execute('start_preview', {'path': 'ready.html'}))
    assert not res.is_error, res.content
    url = json.loads(res.content)['url']

    plan = {
        'offline': True,
        'ready_expression': 'window.__sceneReady === true',
        'ready_timeout_ms': 4000,
        'steps': [
            {'action': 'click', 'selector': '#state'},
            {'action': 'wait_for', 'expression': 'window.__interacted === true', 'timeout_ms': 4000},
            {'action': 'expect', 'selector': '#state', 'text': 'ready', 'name': '异步就绪并完成交互'},
        ],
    }
    report = run_plan(url, plan, tmp_path / 'ready_shots')
    assert len(report['viewports']) == 2
    assert all(v['checks'][0]['passed'] for v in report['viewports'])

    cdn_html = html + '<script src="https://cdn.example.invalid/three.min.js"></script>'
    (tmp_path / 'cdn.html').write_text(cdn_html, encoding='utf-8')
    cdn_res = asyncio.run(registry.execute('start_preview', {'path': 'cdn.html'}))
    cdn_url = json.loads(cdn_res.content)['url']
    with pytest.raises(AssertionError, match='CSP'):
        run_plan(cdn_url, {'steps': [{'action': 'wait', 'ms': 80}], 'visual': False}, tmp_path / 'cdn_shots')

    mobile_hidden_html = '''<!doctype html><html><meta charset="utf-8"><title>mobile-hidden</title>
<style>@media (max-width:760px){#desktopOnly{display:none}}</style>
<button id="alwaysOn">Ok</button><button id="desktopOnly">Next</button><div id="out">0</div>
<script>
document.querySelector('#alwaysOn').onclick=()=>document.querySelector('#out').textContent='ok';
document.querySelector('#desktopOnly').onclick=()=>document.querySelector('#out').textContent='1';
</script>'''
    (tmp_path / 'hidden.html').write_text(mobile_hidden_html, encoding='utf-8')
    hidden_res = asyncio.run(registry.execute('start_preview', {'path': 'hidden.html'}))
    hidden_url = json.loads(hidden_res.content)['url']
    with pytest.raises(AssertionError, match='mobile_steps'):
        run_plan(hidden_url, {'steps': [
            {'action': 'click', 'selector': '#alwaysOn'},
            {'action': 'expect', 'selector': '#out', 'text': 'ok', 'name': '点击公共按钮'},
            {'action': 'click', 'selector': '#desktopOnly'},
            {'action': 'expect', 'selector': '#out', 'text': '1', 'name': '点击桌面按钮'},
        ]}, tmp_path / 'hidden_shots')


def test_late_activated_3d_scene_injects_graphics_skill_and_preloads_preview_tools(tmp_path):
    from codepulse.llm import ToolCallComplete

    class Late3DProvider:
        name = model = 'offline'
        capabilities = frozenset({'tool_use', 'vision'})
        context_window = 128000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete('write-island', 'write', {'path': 'island.html', 'content': RENDER_HTML})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('done')
                yield StreamEnd(stop_reason='stop')

    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    registry = new_default_registry(tmp_path)
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    provider = Late3DProvider()
    agent = Agent(provider, registry, 'system', active_skills=active, permission_mode='bypassPermissions', tool_loading='adaptive')
    conv = Conversation()
    conv.add_user('帮我做一个海风小屋，带昼夜变化')

    async def collect():
        return [event async for event in agent.run(conv)]

    asyncio.run(collect())
    assert len(provider.requests) >= 2
    first_tools = {t['name'] for t in provider.requests[0].tools}
    second_tools = {t['name'] for t in provider.requests[1].tools}
    assert 'start_preview' not in first_tools
    assert {'start_preview', 'deliver'} <= second_tools
    second_guides = [item['name'] for item in guides(provider.requests[1])[0]]
    assert 'graphics' in second_guides and 'frontend' in second_guides


def test_ui_quality_detects_tail_graphics_on_followup_css_edit(tmp_path):
    html = tmp_path / 'scene.html'
    html.write_text(
        '<style>.hud{color:#111}</style><script>' + ('/*x*/' * 85_000)
        + '</script><script>new THREE.WebGLRenderer();</script>',
        encoding='utf-8',
    )
    quality = UIQuality(tmp_path)
    quality.observe(
        ToolCallComplete('edit-css', 'edit', {'path': 'scene.html', 'old_string': '.hud{color:#111}', 'new_string': '.hud{color:#222}'}),
        Result('ok'),
    )
    assert quality.active
    assert quality.graphics


def test_ui_test_local_html_enforces_strict_preview_csp(tmp_path):
    from urllib.request import urlopen

    from codepulse.tool.static_preview import PREVIEW_CSP
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    page = tmp_path / 'cdn.html'
    page.write_text(
        '<!doctype html><html><body><div id="app">ready</div>'
        '<script src="https://cdn.example.com/three.min.js"></script></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(page) as url:
        with urlopen(url, timeout=3) as resp:
            assert resp.headers.get('Content-Security-Policy') == PREVIEW_CSP
        with pytest.raises(AssertionError) as exc_info:
            run_plan(url, _default_smoke_plan(), tmp_path / 'out')
    msg = str(exc_info.value)
    assert 'Content Security Policy' in msg or 'CSP' in msg or 'cdn.example.com' in msg


def test_ui_test_selects_largest_visible_canvas_over_leading_mini_canvas(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    page = tmp_path / 'multi_canvas.html'
    page.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<canvas id="mini" width="32" height="32" style="position:fixed;top:8px;left:8px;width:32px;height:32px"></canvas>'
        '<canvas id="stage" style="position:fixed;inset:0;width:100vw;height:100vh"></canvas>'
        '<script>'
        'const stage = document.getElementById("stage");'
        'stage.width = innerWidth; stage.height = innerHeight;'
        'const ctx = stage.getContext("2d");'
        'const g = ctx.createLinearGradient(0, 0, stage.width, stage.height);'
        'g.addColorStop(0, "#102030"); g.addColorStop(0.5, "#d97757"); g.addColorStop(1, "#e8f5e9");'
        'ctx.fillStyle = g; ctx.fillRect(0, 0, stage.width, stage.height);'
        'ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 4; ctx.strokeRect(40, 40, stage.width - 80, stage.height - 80);'
        '</script></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(page) as url:
        report = run_plan(url, _default_smoke_plan(), tmp_path / 'out')
    visual = next(c for c in report['viewports'][0]['checks'] if c['kind'] == 'visual')
    assert visual['passed']
    assert visual['metrics']['canvas']['selector'] == '#stage'
    assert visual['metrics']['canvas']['buffer_width'] == 1280


def test_text_only_late_activated_3d_scene_preloads_review_and_verify_tools(tmp_path):
    class TextOnlyLate3DProvider:
        name = model = 'offline'
        capabilities = frozenset({'tool_use'})
        context_window = 128000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete('write-island', 'write', {'path': 'island.html', 'content': RENDER_HTML})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('done')
                yield StreamEnd(stop_reason='stop')

    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    registry = new_default_registry(tmp_path)
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    provider = TextOnlyLate3DProvider()
    agent = Agent(provider, registry, 'system', active_skills=active, permission_mode='bypassPermissions', tool_loading='adaptive')
    conv = Conversation()
    conv.add_user('帮我做一个海风小屋')

    async def collect():
        return [event async for event in agent.run(conv)]

    asyncio.run(collect())
    assert len(provider.requests) >= 2
    first_tools = {t['name'] for t in provider.requests[0].tools}
    second_tools = {t['name'] for t in provider.requests[1].tools}
    assert 'review_ui' not in first_tools
    assert {'start_preview', 'deliver', 'review_ui', 'verify_task'} <= second_tools


def test_collapsed_or_hidden_canvas_fails_visual_check_without_hanging(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    collapsed = canvas_failure({'buffer_width': 300, 'buffer_height': 150, 'css_width': 1280,
                                'css_height': 0, 'device_pixel_ratio': 1})
    assert collapsed and '坍缩为 0' in collapsed
    hidden = canvas_failure({'buffer_width': 1280, 'buffer_height': 800, 'css_width': 1280,
                             'css_height': 800, 'device_pixel_ratio': 1, 'invisible': True})
    assert hidden and '不可见' in hidden

    page = tmp_path / 'collapsed_canvas.html'
    page.write_text(
        '<!doctype html><html><body style="margin:0">'
        '<div style="height:120px;background:linear-gradient(90deg,#111,#eee);color:#fff;padding:12px">HUD</div>'
        '<canvas id="stage" width="300" height="150" style="display:block;width:100%;height:0px"></canvas>'
        '</body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(page) as url:
        with pytest.raises(AssertionError, match='坍缩为 0'):
            run_plan(url, _default_smoke_plan(), tmp_path / 'out')


def test_screenshot_selectors_still_catches_blank_canvas_artwork_region(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    page = tmp_path / 'blank_with_regions.html'
    page.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden;background:#ffffff">'
        '<div id="controls" style="height:120px;padding:14px;box-sizing:border-box;'
        'background:linear-gradient(90deg,#102030,#2a4d69);color:#fff">Controls Ready</div>'
        '<canvas id="stage" width="1280" height="600" style="display:block;width:100vw;height:600px"></canvas>'
        '<script>document.getElementById("controls").style.opacity="1";</script>'
        '</body></html>',
        encoding='utf-8',
    )
    plan = {**_default_smoke_plan(), 'screenshot_selectors': ['#controls']}
    with _serve_local_html(page) as url:
        with pytest.raises(AssertionError, match='主图形区域'):
            run_plan(url, plan, tmp_path / 'out')


def test_ui_quality_tracks_mjs_and_shader_edits_and_resets_metrics_ready(tmp_path):
    index = tmp_path / 'index.html'
    module = tmp_path / 'scene.mjs'
    shader = tmp_path / 'water.glsl'
    index.write_text('<!doctype html><script type="module" src="./scene.mjs"></script><canvas></canvas>', encoding='utf-8')
    module.write_text('export function init(){}', encoding='utf-8')
    shader.write_text('void main(){ gl_FragColor = vec4(1.0); }', encoding='utf-8')

    quality = UIQuality(tmp_path)
    quality.set_visual_tools({'run', 'verify_task'})
    quality.observe(ToolCallComplete('w-html', 'write', {'path': 'index.html', 'content': index.read_text(encoding='utf-8')}), Result('ok'))
    report = receipt(tmp_path, visuals=True, canvas={'buffer_width': 1280, 'buffer_height': 800, 'css_width': 1280, 'css_height': 800, 'device_pixel_ratio': 1})
    quality.observe(ToolCallComplete('run-ui', 'run', {'command': 'ui_test'}), command_result(report))
    assert quality.metrics_ready
    assert quality.tested_revision == quality.revision

    quality.observe(ToolCallComplete('e-mjs', 'edit', {'path': 'scene.mjs', 'old_string': '{}', 'new_string': '{ /* tweaked */ }'}), Result('ok'))
    assert not quality.metrics_ready
    assert quality.tested_revision != quality.revision
    assert not quality.screenshots

    shader_quality = UIQuality(tmp_path)
    shader_quality.observe(ToolCallComplete('w-glsl', 'write', {'path': 'water.glsl', 'content': shader.read_text(encoding='utf-8')}), Result('ok'))
    assert shader_quality.active and shader_quality.graphics


def test_svg_2d_animation_activates_on_first_turn_with_fullscreen_playback_and_unit_rules(tmp_path):
    report_quality = UIQuality(tmp_path)
    report_quality.request('生成一份HTML季度数据分析报告')
    assert not report_quality.active

    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'skills')
    registry = new_default_registry(tmp_path)
    active = ActiveSkills()
    registry.register(LoadSkillTool(catalog, active, registry))
    writer = Writer()
    agent = Agent(writer, registry, 'system', active_skills=active)
    conv = Conversation()
    conv.add_user('创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画')

    async def collect():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert not [event.err for event in events if event.err]
    names = [item['name'] for item in guides(writer.requests[0])[0]]
    assert 'frontend' in names and 'graphics' not in names
    body = next(item['body'] for item in guides(writer.requests[0])[0] if item['name'] == 'frontend')
    assert '100vw×100vh' in body and 'paused = false' in body and '180 / Math.PI' in body
    assert 'reduced-motion' in writer.requests[0].reminder
    assert 'click/fill/press/eval' in writer.requests[0].reminder


def test_non_scrolling_animated_twins_collapse_while_states_and_receipt_verify(tmp_path):
    from PIL import ImageDraw
    from codepulse.llm import ImageBlock
    from codepulse.verification import CompletionTracker

    pelican_file = tmp_path / 'pelican.html'
    pelican_file.write_text(RENDER_HTML, encoding='utf-8')
    tracker = CompletionTracker(tmp_path)
    tracker.ui.set_visual_tools({'read_image', 'run'})
    tracker.observe(
        ToolCallComplete('w-anim', 'write', {'path': 'pelican.html', 'content': RENDER_HTML}),
        Result('ok'),
        read_only=False,
    )

    viewports = []
    for width, height in [(1280, 800), (390, 844)]:
        primary = tmp_path / f'{width}.png'
        initial = tmp_path / f'{width}-initial.png'
        full_page = tmp_path / f'{width}-full.png'
        gradient(primary, (width, height))
        gradient(initial, (width, height))
        gradient(full_page, (width, height))
        # Tiny animation tick so raw SHA-256 hashes differ, simulating rAF frame drift.
        im_init = Image.open(initial)
        ImageDraw.Draw(im_init).rectangle((10, 10, 14, 14), fill=(220, 80, 60))
        im_init.save(initial)
        im_full = Image.open(full_page)
        ImageDraw.Draw(im_full).rectangle((12, 10, 16, 14), fill=(220, 80, 60))
        im_full.save(full_page)
        shots = [
            {'name': '首屏', 'kind': 'initial', 'path': str(initial)},
            {'name': '整页', 'kind': 'full_page', 'path': str(full_page)},
        ]
        if width == 1280:
            paused = tmp_path / '1280-paused.png'
            im_paused = Image.open(primary).copy()
            ImageDraw.Draw(im_paused).rectangle((40, 40, 600, 320), fill=(20, 30, 40))
            im_paused.save(paused)
            shots.append({'name': 'desktop-paused', 'kind': 'state', 'path': str(paused)})
        viewports.append({
            'width': width, 'height': height, 'screenshot': str(primary), 'screenshots': shots,
            'checks': [
                {'name': '交互切换', 'kind': 'interaction', 'passed': True},
                {'name': '布局完整', 'kind': 'layout', 'passed': True},
                {'name': '画面达标', 'kind': 'visual', 'passed': True,
                 'metrics': {'contrast': 0.5, 'saturation': 0.5, 'sharpness': 0.5,
                             'luma_p5': 0.2, 'luma_p95': 0.8, 'dark_ratio': 0.0, 'bright_ratio': 0.0,
                             'canvas': {'buffer_width': width, 'buffer_height': height,
                                        'css_width': width, 'css_height': height, 'device_pixel_ratio': 1}}},
            ],
        })
    report = {'url': 'http://127.0.0.1:12345/pelican.html', 'viewports': viewports}
    tracker.observe(
        ToolCallComplete('ui-run', 'run', {'command': 'ui_test'}),
        Result(json.dumps({'exit_code': 0, 'stdout': RECEIPT_PREFIX + json.dumps(report),
                           'stderr': '', 'output_complete': True})),
        read_only=False,
    )
    # 7 raw PNGs collapse cleanly to 3 meaningful visual groups: desktop, mobile, desktop-paused.
    assert tracker.ui.visual_status()['pending_count'] == 3
    for path in (str(tmp_path / '1280.png'), str(tmp_path / '390.png'), str(tmp_path / '1280-paused.png')):
        tracker.observe(
            ToolCallComplete(f'read-{path}', 'read_image', {'path': path}),
            Result('image', image=ImageBlock('image/png', 'AA==')),
            read_only=True,
        )
    assert tracker.ui.assessment()['status'] == 'checked'
    deliver_res = json.dumps({'path': str(pelican_file), 'verification': {
        'status': 'passed', 'checks': [{'kind': 'file', 'passed': True, 'evidence': {'path': str(pelican_file)}}]}})
    tracker.observe(ToolCallComplete('d-anim', 'deliver', {'path': str(pelican_file)}), Result(deliver_res), read_only=False)
    assert tracker.assessment()['status'] == 'completed'
    assert tracker.assessment()['unverified_operations'] == []


def test_fullscreen_artwork_skips_duplicate_region_capture_and_keeps_artwork_metrics(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    page = tmp_path / 'fullscreen_canvas.html'
    page.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<canvas id="stage" style="position:fixed;inset:0;width:100vw;height:100vh"></canvas>'
        '<script>'
        'const s=document.getElementById("stage"); s.width=innerWidth; s.height=innerHeight;'
        'const ctx=s.getContext("2d"); const g=ctx.createLinearGradient(0,0,s.width,s.height);'
        'g.addColorStop(0,"#102030"); g.addColorStop(1,"#f4dfc1"); ctx.fillStyle=g; ctx.fillRect(0,0,s.width,s.height);'
        '</script></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(page) as url:
        report = run_plan(url, _default_smoke_plan(), tmp_path / 'out')
    desktop = report['viewports'][0]
    assert [item['kind'] for item in desktop['screenshots']] == ['initial', 'full_page']
    visual = next(c for c in desktop['checks'] if c['kind'] == 'visual')
    assert 'artwork_region' in visual['metrics']


def test_ui_test_catches_fullscreen_svg_that_collapses_on_tall_resize(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    broken = tmp_path / 'broken_resize.html'
    broken.write_text(
        '<!doctype html><html><body style="margin:0;background:#e9eff0;overflow:hidden">'
        '<svg id="stage" viewBox="0 0 800 600" style="display:block;width:100vw">'
        '<rect x="0" y="0" width="800" height="400" fill="#2c5364"/>'
        '<rect x="0" y="400" width="800" height="200" fill="#e0a96d"/>'
        '<circle cx="400" cy="300" r="90" fill="#f7d08a"/>'
        '<path d="M220 400 L580 400" stroke="#1b303a" stroke-width="10"/>'
        '</svg><script>'
        'document.getElementById("stage").style.height = innerHeight + "px";'
        '</script></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(broken) as url:
        with pytest.raises(AssertionError, match='动态拉高视口'):
            run_plan(url, _default_smoke_plan(), tmp_path / 'out-broken')


def test_ui_test_passes_responsive_fullscreen_svg_with_resize_listener(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    good = tmp_path / 'good_resize.html'
    good.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg id="stage" style="display:block;width:100vw;height:100dvh">'
        '<rect id="sky" x="0" y="-1000" width="1200" height="1600" fill="#2c5364"/>'
        '<rect id="ground" x="0" y="400" width="1200" height="1600" fill="#c98449"/>'
        '<circle cx="500" cy="300" r="90" fill="#f7d08a"/>'
        '<path d="M220 400 L780 400" stroke="#1b303a" stroke-width="10"/>'
        '</svg><script>'
        'const svg = document.getElementById("stage");'
        'function fit(){ const w=innerWidth||1280, h=innerHeight||800; const vh=1000*(h/w); svg.setAttribute("viewBox", `0 ${400-vh*0.65} 1000 ${vh}`); }'
        'addEventListener("resize", fit); fit();'
        '</script></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(good) as url:
        report = run_plan(url, _default_smoke_plan(), tmp_path / 'out-good')
    mobile_checks = report['viewports'][1]['checks']
    assert any(c['name'] == '动态拉高视口后主画布仍完整铺满' and c['passed'] for c in mobile_checks)


def test_vector_structure_gate_catches_cylinder_splicing_without_false_positives():
    from codepulse.ui_metrics import vector_failure

    base_vec = {'has_viewbox': True, 'content_fill': 0.6}
    # 1. Cylinder/wire-spliced figure fails even if it sneaks in a blur filter and 2 gradients.
    cylinder = {
        **base_vec, 'primitive_count': 24, 'rendered_primitives': 24, 'in_viewbox_primitives': 24,
        'stroke_only': 18, 'thick_stroke_only': 18, 'filled_shapes': 4,
        'gradient_count': 2, 'texture_layers': 1, 'text_count': 0,
    }
    err = vector_failure(cylinder)
    assert err and '线框/圆柱拼接' in err

    # 2. Explicit figure mode, capsule round-cap strokes, or flat primitive-stacking trigger the gate.
    borderline_figure = {
        **base_vec, 'figure': True, 'primitive_count': 20, 'rendered_primitives': 20,
        'in_viewbox_primitives': 20, 'stroke_only': 8, 'thick_stroke_only': 6,
        'filled_shapes': 14, 'text_count': 0,
    }
    assert vector_failure(borderline_figure)
    round_cap_scene = {
        **base_vec, 'primitive_count': 28, 'rendered_primitives': 28,
        'in_viewbox_primitives': 28, 'stroke_only': 6, 'thick_stroke_only': 6,
        'round_cap_strokes': 6, 'filled_shapes': 20, 'text_count': 0,
    }
    assert vector_failure(round_cap_scene)
    primitive_stack = {
        **base_vec, 'figure': True, 'primitive_count': 14, 'rendered_primitives': 14,
        'in_viewbox_primitives': 14, 'stroke_only': 0, 'thick_stroke_only': 0,
        'filled_shapes': 12, 'curved_paths': 0, 'simple_primitives': 12,
        'gradient_count': 0, 'texture_layers': 0, 'text_count': 0,
    }
    stack_err = vector_failure(primitive_stack)
    assert stack_err and '基础几何' in stack_err

    # 3. Closed-contour illustration with thin 1.5px detail lines and a few thick bike tubes passes.
    good_illustration = {
        **base_vec, 'figure': True, 'primitive_count': 46, 'rendered_primitives': 46,
        'in_viewbox_primitives': 46, 'stroke_only': 18, 'thick_stroke_only': 4,
        'filled_shapes': 28, 'curved_paths': 12, 'simple_primitives': 6,
        'unique_fills': 6, 'gradient_count': 3, 'texture_layers': 0, 'text_count': 0,
    }
    assert vector_failure(good_illustration) is None

    # 4. Clean flat-shaded illustration (0 gradients, 0 filters) passes without warnings.
    flat_verdict = judge({
        'contrast': 0.5, 'saturation': 0.3, 'dark_ratio': 0.0, 'bright_ratio': 0.0,
        'luma_p5': 0.2, 'luma_p95': 0.8, 'sharpness': 0.1,
        'vector': {
            **base_vec, 'figure': True, 'primitive_count': 18, 'rendered_primitives': 18,
            'in_viewbox_primitives': 18, 'stroke_only': 3, 'thick_stroke_only': 1,
            'filled_shapes': 15, 'curved_paths': 8, 'simple_primitives': 4,
            'unique_fills': 5, 'gradient_count': 0, 'texture_layers': 0, 'text_count': 0,
        },
    })
    assert flat_verdict['passed'] and not flat_verdict['warnings']

    # 5. Labeled charts / diagrams are not misclassified as cylinder illustrations.
    chart = {
        **base_vec, 'primitive_count': 22, 'rendered_primitives': 22, 'in_viewbox_primitives': 22,
        'stroke_only': 18, 'thick_stroke_only': 10, 'filled_shapes': 4, 'text_count': 10,
    }
    assert vector_failure(chart) is None


def test_ui_test_browser_blocks_cylinder_svg_and_passes_closed_contour_and_chart(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    # 1. Cylinder-spliced SVG (12 thick round-cap stroke limbs + dummy blur filter) must fail.
    cylinder_html = tmp_path / 'cylinder.html'
    limbs = ''.join(
        f'<path d="M{180 + i * 35} 180 L{210 + i * 35} 420" fill="none" stroke="#264653" stroke-width="14" stroke-linecap="round"/>'
        for i in range(12)
    )
    cylinder_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<defs><filter id="blur"><feGaussianBlur stdDeviation="2"/></filter></defs>'
        '<rect x="0" y="0" width="800" height="600" fill="#e9f1f7"/>'
        '<ellipse cx="400" cy="480" rx="180" ry="20" fill="#99aab5" filter="url(#blur)"/>'
        + limbs + '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(cylinder_html) as url:
        with pytest.raises(AssertionError, match='线框/圆柱拼接'):
            run_plan(url, _default_smoke_plan(), tmp_path / 'out-cylinder')

    # 2. Proper closed-contour illustration with gradients, shading layers, and thin detail lines passes.
    good_html = tmp_path / 'closed_figure.html'
    details = ''.join(
        f'<line x1="{280 + i * 16}" y1="280" x2="{295 + i * 16}" y2="305" stroke="#1d3557" stroke-width="1.5"/>'
        for i in range(10)
    )
    good_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<defs><linearGradient id="bodyG" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#fff8ef"/><stop offset="100%" stop-color="#d8cbb8"/></linearGradient></defs>'
        '<rect x="0" y="0" width="800" height="420" fill="#8ecae6"/>'
        '<rect x="0" y="420" width="800" height="180" fill="#457b9d"/>'
        '<path d="M240,340 C260,210 420,200 460,320 C420,390 290,395 240,340 Z" fill="url(#bodyG)"/>'
        '<path d="M270,320 C310,255 395,255 430,325 C390,355 305,355 270,320 Z" fill="#b8a99a"/>'
        '<path d="M430,245 C470,220 515,245 505,295 C470,305 440,285 430,245 Z" fill="#f4a261"/>'
        '<path d="M500,260 L610,285 C580,320 520,325 495,295 Z" fill="#e76f51"/>'
        '<circle cx="290" cy="420" r="48" fill="none" stroke="#1d3557" stroke-width="8"/>'
        '<circle cx="490" cy="420" r="48" fill="none" stroke="#1d3557" stroke-width="8"/>'
        + details + '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(good_html) as url:
        report = run_plan(url, {**_default_smoke_plan(), 'figure': True}, tmp_path / 'out-good-fig')
    vec = next(c for c in report['viewports'][0]['checks'] if c['kind'] == 'visual')['metrics']['vector']
    assert vec['figure'] is True
    assert vec['thick_stroke_only'] == 2
    assert vec['filled_shapes'] >= 4
    assert vec['curved_paths'] >= 4
    assert vec['gradient_count'] == 1

    # 2b. Solid primitive-stacking (12 ellipses/rects with 0 Bezier curves and 0 gradients) fails in figure mode.
    capsule_html = tmp_path / 'capsule_figure.html'
    capsules = ''.join(
        f'<rect x="{180 + (i % 4) * 90}" y="{140 + (i // 4) * 100}" width="44" height="86" rx="22" fill="#e76f51"/>'
        for i in range(12)
    )
    capsule_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<rect x="0" y="0" width="800" height="600" fill="#f1faee"/>'
        + capsules + '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(capsule_html) as url:
        with pytest.raises(AssertionError, match='基础几何'):
            run_plan(url, {**_default_smoke_plan(), 'figure': True}, tmp_path / 'out-capsule')

    # 3. Labeled line chart with strokes and text labels passes without false failure.
    chart_html = tmp_path / 'chart.html'
    grid_and_labels = ''.join(
        f'<line x1="80" y1="{140 + i * 60}" x2="720" y2="{140 + i * 60}" stroke="#334155" stroke-width="2"/>'
        f'<text x="32" y="{145 + i * 60}" font-size="14" fill="#e2e8f0">{100 - i * 15}</text>'
        for i in range(6)
    )
    series = ''.join(
        f'<path d="M80 {420 - i * 35} L240 {330 - i * 24} L420 {280 + i * 12} L720 {170 + i * 14}" fill="none" stroke="#38bdf8" stroke-width="6"/>'
        for i in range(6)
    )
    chart_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<rect x="0" y="0" width="800" height="600" fill="#0f172a"/>'
        '<rect x="64" y="108" width="672" height="392" fill="#f8fafc" rx="12"/>'
        + grid_and_labels + series + '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(chart_html) as url:
        chart_report = run_plan(url, _default_smoke_plan(), tmp_path / 'out-chart')
    assert all(c['passed'] for c in chart_report['viewports'][0]['checks'])


def test_angular_closed_polygon_planks_emit_advisory_warning():
    verdict = judge({
        'contrast': 0.5, 'saturation': 0.3, 'dark_ratio': 0.0, 'bright_ratio': 0.0,
        'luma_p5': 0.2, 'luma_p95': 0.8, 'sharpness': 0.1,
        'vector': {
            'has_viewbox': True, 'content_fill': 0.7, 'figure': True,
            'primitive_count': 20, 'rendered_primitives': 20, 'in_viewbox_primitives': 20,
            'stroke_only': 2, 'thick_stroke_only': 1, 'filled_shapes': 18,
            'curved_paths': 4, 'angular_closed_paths': 5, 'simple_primitives': 4,
            'unique_fills': 6, 'gradient_count': 2, 'texture_layers': 0, 'text_count': 0,
        },
    })
    assert verdict['passed']
    assert any('纯折线闭合多边形' in w for w in verdict['warnings'])


def test_bordered_cutout_stacking_blocked_while_seamless_silhouette_passes(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    cutout_html = tmp_path / 'cutout_figure.html'
    cutout_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<rect x="0" y="0" width="800" height="420" fill="#8ecae6"/>'
        '<rect x="0" y="420" width="800" height="180" fill="#1d3557"/>'
        '<path d="M230,300 Q180,280 160,310 Q190,325 235,315 Z" fill="#f7eed9" stroke="#d4c09e" stroke-width="2.5"/>'
        '<ellipse cx="320" cy="310" rx="105" ry="70" fill="#fffaf0" stroke="#d4c09e" stroke-width="2.5"/>'
        '<path d="M365,280 C375,230 395,210 430,205 L445,235 C425,260 410,285 395,310 Z" fill="#fffaf0" stroke="#d4c09e" stroke-width="2.5"/>'
        '<path d="M290,275 C350,255 430,275 470,310 C420,335 330,330 290,275 Z" fill="#f8f2e4" stroke="#d4c09e" stroke-width="2.5"/>'
        '<ellipse cx="435" cy="210" rx="46" ry="42" fill="#fffaf0" stroke="#d4c09e" stroke-width="2.5"/>'
        '<path d="M455,195 C515,195 570,210 600,225 C550,235 495,232 455,222 Z" fill="#f4a241" stroke="#cf7f24" stroke-width="2.2"/>'
        '<path d="M455,216 C470,265 535,280 595,228 C550,238 490,234 455,216 Z" fill="#e98a2b" stroke="#cf7f24" stroke-width="2.2"/>'
        '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(cutout_html) as url:
        with pytest.raises(AssertionError, match='剪纸硬盖接缝感'):
            run_plan(url, {**_default_smoke_plan(), 'figure': True}, tmp_path / 'out-cutout')

    seamless_html = tmp_path / 'seamless_figure.html'
    seamless_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<rect x="0" y="0" width="800" height="420" fill="#8ecae6"/>'
        '<rect x="0" y="420" width="800" height="180" fill="#1d3557"/>'
        '<g transform="translate(260 410)"><circle r="64" fill="none" stroke="#1e293b" stroke-width="10"/>'
        '<g stroke="#cbd5e1" stroke-width="2.5"><line x1="-58" y1="-20" x2="58" y2="20"/>'
        '<line x1="-20" y1="-58" x2="20" y2="58"/><line x1="-58" y1="20" x2="58" y2="-20"/>'
        '<line x1="-20" y1="58" x2="20" y2="-58"/></g></g>'
        '<path d="M230,300 Q180,280 160,310 Q190,325 235,315 Z" fill="#f2e6cf"/>'
        '<ellipse cx="320" cy="310" rx="105" ry="70" fill="#fffaf0"/>'
        '<path d="M290,275 C350,255 430,275 470,310 C420,335 330,330 290,275 Z" fill="#f3e9d4"/>'
        '<ellipse cx="425" cy="215" rx="46" ry="42" fill="#fffaf0"/>'
        '<path d="M455,195 C515,195 570,210 600,225 C550,235 495,232 455,222 Z" fill="#f4a241"/>'
        '<path d="M455,216 C470,265 535,280 595,228 C550,238 490,234 455,216 Z" fill="#e98a2b"/>'
        '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(seamless_html) as url:
        report = run_plan(url, {**_default_smoke_plan(), 'figure': True}, tmp_path / 'out-seamless')
    vec = next(c for c in report['viewports'][0]['checks'] if c['kind'] == 'visual')['metrics']['vector']
    assert vec['bordered_overlap_pairs'] == 0


def test_ui_quality_surfaces_structural_metric_warnings(tmp_path):
    from codepulse.ui_quality import UIQuality

    html = tmp_path / 'pelican.html'
    html.write_text('<!doctype html><html><body><svg viewBox="0 0 800 600"></svg><canvas></canvas></body></html>', encoding='utf-8')
    shot = tmp_path / '1280x800.png'
    shot.write_bytes(b'png')
    quality = UIQuality(tmp_path)
    quality.request('SVG绘制鹈鹕骑自行车2D动画')
    quality.sources[str(html.resolve())] = quality._stamp(str(html.resolve()))
    quality.changed = True
    quality.active = True
    quality.figure = True
    quality.revision = 1
    quality._record_ui_evidence({
        'viewports': [{
            'width': 1280,
            'height': 800,
            'screenshot': str(shot),
            'screenshots': [{'name': '首屏', 'kind': 'initial', 'path': str(shot)}],
            'checks': [{
                'kind': 'visual',
                'passed': True,
                'metrics': {'contrast': 0.5},
                'warnings': ['检测到 3 组带描边闭合形状重叠拼贴，确认主体交界处未呈现剪纸贴片接缝感'],
            }],
        }]
    }, source=2)
    reminder = quality.reminder()
    assert 'DOM/SVG 结构预警' in reminder
    assert '剪纸贴片接缝感' in reminder


def test_duplicate_ids_and_mega_pipe_strokes_blocked_in_figure_mode(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    dup_html = tmp_path / 'dup_id.html'
    dup_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<defs><linearGradient id="pouch" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#ffd166"/><stop offset="1" stop-color="#e38c26"/></linearGradient></defs>'
        '<rect x="0" y="0" width="800" height="420" fill="#8ecae6"/>'
        '<rect x="0" y="420" width="800" height="180" fill="#1d3557"/>'
        '<path id="pouch" d="M320,240 C350,310 470,320 510,250 C440,260 360,255 320,240 Z" fill="url(#pouch)"/>'
        '<ellipse cx="290" cy="280" rx="80" ry="50" fill="#fffaf0"/>'
        '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(dup_html) as url:
        with pytest.raises(AssertionError, match='重复的 DOM/SVG id'):
            run_plan(url, {**_default_smoke_plan(), 'figure': True}, tmp_path / 'out-dup')

    pipe_html = tmp_path / 'mega_pipe.html'
    bg_items = ''.join(f'<rect x="{40 + i * 35}" y="440" width="22" height="12" fill="#e2e8f0"/>' for i in range(20))
    pipe_html.write_text(
        '<!doctype html><html><body style="margin:0;overflow:hidden">'
        '<svg viewBox="0 0 800 600" style="display:block;width:100vw;height:100vh">'
        '<rect x="0" y="0" width="800" height="420" fill="#8ecae6"/>'
        '<rect x="0" y="420" width="800" height="180" fill="#1d3557"/>'
        + bg_items +
        '<path d="M280,290 C285,240 315,205 350,185" fill="none" stroke="#d8c3a3" stroke-width="34" stroke-linecap="round"/>'
        '<path d="M280,290 C285,240 315,205 350,185" fill="none" stroke="#fffaf0" stroke-width="29" stroke-linecap="round"/>'
        '<ellipse cx="250" cy="310" rx="75" ry="55" fill="#fffaf0"/>'
        '<ellipse cx="365" cy="180" rx="35" ry="30" fill="#fffaf0"/>'
        '</svg></body></html>',
        encoding='utf-8',
    )
    with _serve_local_html(pipe_html) as url:
        with pytest.raises(AssertionError, match='超粗圆头空心管线'):
            run_plan(url, {**_default_smoke_plan(), 'figure': True}, tmp_path / 'out-pipe')


def test_ui_test_blocks_canvas_2d_save_restore_stack_leak(tmp_path):
    from codepulse.ui_test import _default_smoke_plan, _serve_local_html, run_plan

    def _make_canvas_html(*, leak: bool) -> str:
        extra_restore = '' if leak else 'ctx.restore();'
        return (
            '<!doctype html><html><body style="margin:0;overflow:hidden;background:#050816">'
            '<canvas id="game" style="display:block;width:100vw;height:100vh"></canvas>'
            '<script>'
            'const c = document.getElementById("game");'
            'const ctx = c.getContext("2d");'
            'function resize(){ c.width = innerWidth; c.height = innerHeight; }'
            'resize(); addEventListener("resize", resize);'
            'function loop(){'
            '  ctx.setTransform(1,0,0,1,0,0);'
            '  ctx.fillStyle = "#0b1a36"; ctx.fillRect(0,0,c.width,c.height * 0.55);'
            '  ctx.fillStyle = "#f4e285"; ctx.fillRect(0,c.height * 0.55,c.width,c.height * 0.45);'
            '  ctx.save(); ctx.translate(220, 120);'
            '  ctx.save(); ctx.fillStyle = "#ff4570"; ctx.fillRect(-80,-40,160,80);'
            f'  {extra_restore}'
            '  ctx.restore();'
            '  ctx.fillStyle = "#38efff"; ctx.fillRect(80, 160, 140, 140);'
            '  requestAnimationFrame(loop);'
            '}'
            'requestAnimationFrame(loop);'
            '</script></body></html>'
        )

    leaking = tmp_path / 'leak_game.html'
    leaking.write_text(_make_canvas_html(leak=True), encoding='utf-8')
    with _serve_local_html(leaking) as url:
        with pytest.raises(AssertionError, match='Canvas 2D 状态栈泄漏'):
            run_plan(url, _default_smoke_plan(), tmp_path / 'out-leak')

    clean = tmp_path / 'clean_game.html'
    clean.write_text(_make_canvas_html(leak=False), encoding='utf-8')
    with _serve_local_html(clean) as url:
        report = run_plan(url, _default_smoke_plan(), tmp_path / 'out-clean')
        assert len(report['viewports']) == 2
