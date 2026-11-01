"""Local browser acceptance: python -m codepulse.ui_test URL --plan plan.json --output screenshots."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import uuid
from urllib.parse import urlsplit

from .automation.browser import http_url
from .ui_quality import RECEIPT_PREFIX


def _check_layout(page, selectors):
    return page.evaluate('''selectors => {
        if (document.documentElement.scrollWidth > innerWidth + 1) return false;
        for (const node of document.querySelectorAll(['canvas', ...selectors].join(','))) {
            const rect = node.getBoundingClientRect();
            if (!rect.width || !rect.height) continue;
            if (rect.left < -1 || rect.right > innerWidth + 1) return false;
            for (let p = node.parentElement; p; p = p.parentElement) {
                if (!['hidden', 'clip', 'auto', 'scroll'].includes(getComputedStyle(p).overflowX)) continue;
                const box = p.getBoundingClientRect(), left = box.left + p.clientLeft;
                if (rect.left < left - 1 || rect.right > left + p.clientWidth + 1) return false;
            }
        }
        return true;
    }''', selectors)


def run_plan(url, plan, output):
    from playwright.sync_api import expect, sync_playwright

    url = http_url(url)
    if urlsplit(url).hostname not in {'localhost', '127.0.0.1', '::1'}:
        raise ValueError('此验收入口仅测试本机项目地址')
    if not isinstance(plan, dict):
        raise ValueError('测试计划必须是 JSON 对象')
    selectors = plan.get('layout_selectors', [])
    if not isinstance(selectors, list) or any(not isinstance(s, str) or not s for s in selectors):
        raise ValueError('layout_selectors 必须是选择器列表')
    regions = plan.get('screenshot_selectors', [])
    if (not isinstance(regions, list) or len(regions) > 8
            or any(not isinstance(s, str) or not s.strip() for s in regions)):
        raise ValueError('screenshot_selectors 必须为最多 8 个区域选择器')
    output = Path(output).resolve() / uuid.uuid4().hex[:12]
    output.mkdir(parents=True, exist_ok=False)
    report = {'url': url, 'viewports': []}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for width, height, key in [(1280, 800, 'steps'), (390, 844, 'mobile_steps')]:
                steps = plan.get(key, plan.get('steps'))
                if not isinstance(steps, list) or not 1 <= len(steps) <= 60:
                    raise ValueError('每个视口需要 1-60 个操作/断言步骤')
                context = browser.new_context(viewport={'width': width, 'height': height})
                try:
                    page = context.new_page()
                    page.set_default_timeout(5000)
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text)
                            if message.type == 'error' and not message.location.get('url', '').endswith('/favicon.ico') else None)
                    response = page.goto(url, wait_until='domcontentloaded', timeout=15000)
                    if response is None or response.status >= 400:
                        raise AssertionError('页面加载失败')
                    captures = []

                    def capture(name, kind, selector=None):
                        if len(captures) >= 24:
                            raise ValueError('每个视口最多保存 24 张截图')
                        target = page.locator(selector) if selector else page
                        shot = output / f'{width}x{height}-{len(captures):02d}-{kind}.png'
                        if kind == 'full_page':
                            dimensions = page.evaluate('({width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight})')
                            if dimensions['width'] * dimensions['height'] > 40_000_000:
                                raise ValueError('整页截图超过 4000 万像素，请拆分页面或使用分区域验收')
                        target.screenshot(path=str(shot), animations='disabled', scale='css',
                                          **({'full_page': True} if kind == 'full_page' else {}))
                        captures.append({'name': name, 'kind': kind, 'path': str(shot),
                                         **({'selector': selector} if selector else {})})

                    capture('首屏', 'initial')
                    capture('整页', 'full_page')
                    for selector in regions:
                        capture(selector, 'region', selector)
                    # Region screenshots scroll the page. Start interactions at
                    # the original position without resetting form/app state.
                    page.evaluate('window.scrollTo({top: 0, left: 0, behavior: "instant"})')
                    checks, acted = [], False
                    for step in steps:
                        action = step['action']
                        locator = page.locator(step.get('selector', 'body'))
                        if action == 'click':
                            locator.click()
                            acted = True
                        elif action == 'fill':
                            locator.fill(step['value'])
                            acted = True
                        elif action == 'press':
                            duration = step.get('duration_ms', 0)
                            if type(duration) is not int or not 0 <= duration <= 3000:
                                raise ValueError('按键持续时间应为 0-3000ms')
                            locator.focus()
                            if duration:
                                page.keyboard.down(step['key'])
                                try:
                                    page.wait_for_timeout(duration)
                                finally:
                                    page.keyboard.up(step['key'])
                            else:
                                locator.press(step['key'])
                            acted = True
                        elif action == 'expect':
                            if not acted or not isinstance(step.get('name'), str) or not step['name'].strip():
                                raise ValueError('每个交互断言前需要实际操作和具体检查名称')
                            if 'text' in step:
                                expect(locator).to_have_text(step['text'])
                            elif 'attribute' in step:
                                expect(locator).to_have_attribute(step['attribute'], step['value'])
                            elif 'expression' in step:
                                page.wait_for_function(step['expression'], timeout=5000)
                            else:
                                raise ValueError('断言需要 text、attribute/value 或 expression 条件')
                            checks.append({'name': step['name'], 'kind': 'interaction', 'passed': True})
                            acted = False
                        elif action == 'screenshot':
                            if not isinstance(step.get('name'), str) or not step['name'].strip():
                                raise ValueError('截图步骤需要具体名称')
                            capture(step['name'], 'state', step.get('selector'))
                        else:
                            raise ValueError(f'不支持的步骤：{action}')
                    if len(checks) < 2:
                        raise ValueError('每个视口至少验证两条真实交互路径')
                    if not _check_layout(page, selectors):
                        raise AssertionError(f'{width}px 视口出现横向溢出或 canvas/指定元素被裁切')
                    checks.append({'name': '页面及 canvas/指定元素未横向裁切', 'kind': 'layout', 'passed': True})
                    if errors:
                        raise AssertionError('浏览器运行错误：' + '\n'.join(errors)[:2000])
                    shot = output / f'{width}x{height}.png'
                    page.screenshot(path=str(shot))
                    report['viewports'].append({'width': width, 'height': height,
                                                'screenshot': str(shot), 'screenshots': captures, 'checks': checks})
                except Exception:
                    # A failed check is evidence to fix, not a reason to hide
                    # the screen that caused it. Never emit a passing receipt.
                    if 'page' in locals() and not page.is_closed():
                        failure = output / f'{width}x{height}-failed.png'
                        try:
                            page.screenshot(path=str(failure), timeout=3000)
                            print(f'UI_TEST_SCREENSHOT={failure}', file=sys.stderr)
                        except Exception:
                            pass
                    raise
                finally:
                    context.close()
        finally:
            browser.close()
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url')
    parser.add_argument('--plan', required=True)
    parser.add_argument('--output', default='.codepulse/ui-checks')
    args = parser.parse_args()
    try:
        report = run_plan(args.url, json.loads(Path(args.plan).read_text(encoding='utf-8')), args.output)
    except Exception as exc:
        print(f'UI_TEST_FAILED: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    print(RECEIPT_PREFIX + json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
