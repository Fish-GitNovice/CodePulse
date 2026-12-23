"""General tasks share the actual filtered runtime, not a coding-only identity."""
import asyncio
from copy import deepcopy
import json
import re

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.conversation import Conversation
from codepulse.documents.document_text import DocumentText
from codepulse.llm import ImageBlock, StreamEnd, TextDelta, ToolCallComplete
from codepulse.llm.serialization import build_chat_completion_messages
from codepulse.permission import PermissionEngine
from codepulse.prompt import render_capabilities
from codepulse.skills import ActiveSkills, Catalog
from codepulse.subagent import builtin_definitions
from codepulse.tool import new_default_registry
from codepulse.tool.files import MAX_READ_OUTPUT_CHARS
from codepulse.tool.load_skill import LoadSkillTool


class Provider:
    name = model = 'offline'
    context_window = 100_000
    capabilities = frozenset({'tool_use', 'vision'})

    def __init__(self, scripts, after_request=None):
        self.scripts, self.requests = scripts, []
        self.after_request = after_request

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        if self.after_request:
            self.after_request(index)
        for event in self.scripts[index]:
            yield event


def collect(agent, conversation, mode=PlanMode.NORMAL):
    async def run():
        return [event async for event in agent.run(conversation, mode)]
    return asyncio.run(run())


def read(registry, **args):
    return asyncio.run(registry.execute('read', args))


def test_direct_writing_keeps_general_policy_and_does_not_require_a_repository(tmp_path):
    provider = Provider([[TextDelta('周五下午三点开会。'), StreamEnd()]])
    conversation = Conversation()
    conversation.add_user('把“周五下午3点开会”润色成简洁通知')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conversation)
    assert events[-1].done and not any(event.err for event in events)
    request = provider.requests[0]
    assert '通用助手' in request.system.stable
    assert 'AI Agent' not in request.system.stable
    assert any(rule in request.system.stable for rule in ('不列内部工具名', '不罗列内部工具名'))
    assert 'AI 编程助手' not in request.system.stable
    assert '【通用任务工作方式】' in request.system.stable
    assert '不要求用户先提供代码仓库' in request.system.stable
    assert len(provider.requests) == 1
    assert not (tmp_path / '.git').exists()
    assert [message.role for message in conversation.history] == ['user', 'assistant']
    assert all('【本轮能力与工具边界】' not in message.content for message in conversation.history)


def test_capabilities_follow_disabled_denied_allowed_and_plan_filters(tmp_path):
    registry = new_default_registry(tmp_path)
    registry.disable('read_image')
    provider = Provider([[TextDelta('计划。'), StreamEnd()]])
    conv = Conversation()
    conv.add_user('规划资料整理流程')
    agent = Agent(provider, registry, allowed_tools=['read', 'write', 'web_search'], denied_tools=['web_search'])
    events = collect(agent, conv, PlanMode.PLAN)
    assert not any(event.err for event in events)
    request = provider.requests[0]
    assert {tool['name'] for tool in request.tools} == {'read', 'ask_user', 'update_plan'}
    block = request.system.environment.split('【本轮能力与工具边界】')[1]
    assert 'read 的提取受' not in block  # Pagination is already described in the tool schema.
    assert all(name not in block for name in ('write/edit', 'read_image', 'web_search/web_fetch', 'run 的依赖'))
    assert '规划模式' in request.reminder


def test_capability_snapshot_refreshes_during_continuation_and_closing_has_no_tools(tmp_path):
    (tmp_path / 'notes.txt').write_text('材料', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    provider = Provider([
        [ToolCallComplete('a', 'read', {'path': 'notes.txt'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('b', 'read', {'path': 'notes.txt'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('总结。'), StreamEnd()],
    ], after_request=lambda index: registry.disable('web_search') if index == 0 else None)
    conv = Conversation()
    conv.add_user('总结材料')
    collect(Agent(provider, registry, max_iterations=2, tool_loading='full'), conv)
    assert len(provider.requests) == 3
    first, second, closing = provider.requests
    assert 'web_search' in {tool['name'] for tool in first.tools}
    assert 'web_search' not in {tool['name'] for tool in second.tools}
    # web_fetch still exists; only statements about provided tools are made.
    assert closing.tools == []
    assert '本次请求没有可调用工具' in closing.system.environment
    assert 'run 的依赖' not in closing.system.environment
    for request in provider.requests:
        assert '【权限与操作边界】' in request.system.stable
        assert '【指令来源与内容可信度】' in request.system.stable
        assert '【验证与失败处理】' in request.system.stable
    # P1-8：工具用法说明已移到缓存断点之后的动态尾部（environment），不再进 stable。
    assert '不要把 Bash 的 heredoc' in first.system.environment
    assert '不要把 Bash 的 heredoc' not in first.system.stable
    assert '不要把 Bash 的 heredoc' not in closing.system.environment


@pytest.mark.parametrize('capabilities,expected', [
    (None, '尚未声明'), (frozenset(), '未声明图像输入能力'),
    (frozenset({'vision'}), '声明支持图像输入'),
])
def test_vision_requires_provider_declaration(capabilities, expected):
    assert expected in render_capabilities(['read_image'], model_capabilities=capabilities)
    assert 'read_image' not in render_capabilities([], model_capabilities=capabilities)


@pytest.mark.parametrize('names, navigation', [
    (['web_search', 'browser'], True),
    (['web_fetch', 'browser'], True),
    (['web_search'], False),
    (['web_fetch', 'browser_snapshot'], False),
])
def test_research_fallback_uses_only_available_browser_capabilities(names, navigation):
    block = render_capabilities(names)
    assert '读到正文节选不代表已核实全部结论' in block
    assert '工具实际返回的 Markdown 来源链接' in block
    assert ('打开已找到的公开链接' in block) is navigation
    if navigation:
        assert '登录、验证码、付费或权限限制' in block
    if 'browser_snapshot' in names:
        assert '不能据此声称可导航新网页' in block


def test_local_only_capabilities_do_not_promise_research_fallback():
    block = render_capabilities(['read', 'write'])
    assert '打开已找到的公开链接' not in block
    assert '检索回答逐项核对证据' not in block


@pytest.mark.parametrize('capabilities', [None, frozenset(), frozenset({'vision'})])
def test_attached_images_do_not_require_read_image_or_positive_capability_metadata(capabilities):
    block = render_capabilities([], model_capabilities=capabilities)
    assert '用户直接附带的图片' in block
    assert '不依赖读图工具' in block
    assert '不猜测画面' in block
    assert '不要假装读取了本地图片' in block
    assert '运行环境信息替代图中内容' in block


def test_missing_vision_hides_read_image_and_blocks_a_direct_call(tmp_path):
    provider = Provider([
        [ToolCallComplete('image-1', 'read_image', {'path': 'screen.png'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('当前模型不能读图。'), StreamEnd()],
    ])
    provider.capabilities = frozenset({'tool_use', 'streaming'})
    conv = Conversation()
    conv.add_user('看看 screen.png')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conv)
    assert events[-1].done and not any(event.err for event in events)
    first = provider.requests[0]
    assert 'read_image' not in {tool['name'] for tool in first.tools}
    capability_block = first.system.environment.split('【本轮能力与工具边界】')[1]
    assert 'read_image 已提供' not in capability_block
    result = provider.requests[1].messages[-1].tool_results[0]
    payload = json.loads(result.content)
    assert payload['code'] == 'vision_unavailable'
    assert '未声明图像输入能力' in payload['content']


def test_declared_vision_keeps_read_image_available(tmp_path):
    provider = Provider([[TextDelta('可以读图。'), StreamEnd()]])
    conv = Conversation()
    conv.add_user('你能看本地图片吗')
    collect(Agent(provider, new_default_registry(tmp_path)), conv)
    assert 'read_image' in {tool['name'] for tool in provider.requests[0].tools}


def test_missing_vision_still_keeps_user_image_in_real_agent_request(tmp_path):
    provider = Provider([[TextDelta('截图中的模型列表。'), StreamEnd()]])
    # read_image is gated, but a directly attached image is still the user's message.
    provider.capabilities = frozenset({'tool_use', 'streaming'})
    registry = new_default_registry(tmp_path)
    image = ImageBlock('image/png', 'YWJj', 'models.png')
    conversation = Conversation()
    conversation.add_user('这里都有哪些模型', images=[image])
    events = collect(Agent(provider, registry), conversation)
    assert events[-1].done and not any(event.err for event in events)
    request = provider.requests[0]
    assert 'read_image' not in {tool['name'] for tool in request.tools}
    assert request.messages[-1].images == [image]
    assert build_chat_completion_messages(request.messages)[-1]['content'][-1] == {
        'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,YWJj'}}
    assert '用户直接附带的图片' in request.system.environment
    assert '不要声称能识别图片' not in request.system.environment
    assert '用户未提供且未通过工具获得的内容' in request.system.stable
    assert '不需要先调用工具' in request.system.stable
    assert conversation.history[0].images == [image]


def test_external_capabilities_are_counted_without_claiming_app_or_account_access():
    block = render_capabilities(['mcp__calendar__list_events', 'mcp__browser__click'])
    assert '2 个 MCP 工具' in block
    assert '具体能力以对应 schema 和执行结果为准' in block
    assert '本轮工具清单' in block and '没有定时工具时' in block


def test_general_workflows_are_discoverable_and_load_through_the_real_skill_tool(tmp_path):
    catalog = Catalog.load(tmp_path, user_dir=tmp_path / 'empty-user')
    registry = new_default_registry(tmp_path)
    for name in ('research', 'writing', 'documents', 'spreadsheets', 'homework'):
        skill = catalog.get(name)
        assert skill is not None and skill.meta.mode == 'inline'
        active = ActiveSkills()
        result = asyncio.run(LoadSkillTool(catalog, active, registry).execute({'name': name}))
        assert not result.is_error, result.content
        assert name in active.names()
        assert active.prompt_entries()[0]['path'].endswith('SKILL.md')
    assert catalog.validate_tools(registry) == []
    roles = {item.name: item for item in builtin_definitions()}
    assert '不要主动创建文档文件' not in roles['general-purpose'].system_prompt
    assert '3-5' not in roles['Plan'].system_prompt


def test_docx_read_paginates_without_binary_snapshot_or_modifying_source(tmp_path):
    from docx import Document
    path = tmp_path / 'report.docx'
    document = Document()
    for text in ('标题', '第一段', '第二段', '第三段'):
        document.add_paragraph(text)
    document.save(path)
    original = path.read_bytes()
    registry = new_default_registry(tmp_path)
    first = read(registry, path=path.name, limit=2)
    second = read(registry, path=path.name, offset=3, limit=2)
    assert not first.is_error and not second.is_error
    assert '1\t标题' in first.content and '2\t第一段' in first.content
    assert 'offset=3，limit=2' in first.content
    assert '3\t第二段' in second.content and '4\t第三段' in second.content
    assert '不是原始页码' in first.content
    assert first.file_snapshot is second.file_snapshot is None
    assert path.read_bytes() == original


def test_spreadsheet_read_returns_sheet_values_and_formula_status(tmp_path):
    from openpyxl import Workbook
    path = tmp_path / 'sales.xlsx'
    workbook = Workbook()
    workbook.active.title = '销售'
    workbook.active.append(['数量', '价格', '合计'])
    workbook.active.append([3, 20, '=A2*B2'])
    workbook.save(path)
    workbook.close()
    result = read(new_default_registry(tmp_path), path=path.name)
    assert not result.is_error
    assert '工作表：销售' in result.content and '3\t20\t=A2*B2' in result.content
    assert '未计算或验证结果' in result.content and result.file_snapshot is None


def test_pdf_read_extracts_real_page_content(tmp_path):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    path = tmp_path / 'brief.pdf'
    writer = PdfWriter()
    page = writer.add_blank_page(width=240, height=160)
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/Helvetica')})})})
    stream = DecodedStreamObject()
    stream.set_data(b'BT /F1 12 Tf 20 100 Td (Quarterly report) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)
    result = read(new_default_registry(tmp_path), path=path.name)
    assert not result.is_error
    assert '第 1 页' in result.content and 'Quarterly report' in result.content
    assert result.file_snapshot is None


def test_agent_receives_document_results_in_its_real_tool_loop(tmp_path):
    from docx import Document
    path = tmp_path / 'brief.docx'
    document = Document()
    document.add_paragraph('会议安排：周五下午三点')
    document.save(path)
    provider = Provider([
        [ToolCallComplete('doc', 'read', {'path': path.name}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('会议安排在周五下午三点。'), StreamEnd()],
    ])
    conversation = Conversation()
    conversation.add_user('总结 brief.docx')
    events = collect(Agent(provider, new_default_registry(tmp_path)), conversation)
    assert events[-1].done and not any(event.err for event in events)
    results = [result for message in provider.requests[1].messages for result in message.tool_results]
    assert len(results) == 1
    # 成功结果不再带 JSON 包装，直接是 read 的正文
    assert not results[0].is_error and '周五下午三点' in results[0].content


def test_document_output_budget_and_extraction_truncation_are_distinct(monkeypatch, tmp_path):
    path = tmp_path / 'large.pdf'
    path.touch()
    source = [f'row_{i}: ' + '中文' * 150 for i in range(150)]
    monkeypatch.setattr('codepulse.tool.files.read_document', lambda path: DocumentText('\n'.join(source), True))
    registry = new_default_registry(tmp_path)
    offset, captured = 1, []
    while True:
        result = read(registry, path=path.name, offset=offset, limit=2000)
        assert not result.is_error and len(result.content) <= MAX_READ_OUTPUT_CHARS
        assert '分页不能读取被省略的原文' in result.content
        captured.extend(match[1] for line in result.content.splitlines()
                        if (match := re.match(r'\s*\d+\t(.*)', line)))
        next_page = re.search(r'下一页：offset=(\d+)', result.content)
        if next_page is None:
            break
        assert int(next_page[1]) > offset
        offset = int(next_page[1])
    assert captured == source


def test_document_errors_and_existing_path_permissions_are_preserved(tmp_path):
    registry = new_default_registry(tmp_path)
    (tmp_path / 'old.doc').write_bytes(b'old format')
    (tmp_path / 'broken.docx').write_bytes(b'broken')
    for name in ('old.doc', 'broken.docx', 'missing.pdf'):
        result = read(registry, path=name)
        assert result.is_error and result.code == 'document_read_error'
    outside = tmp_path.parent / 'outside.docx'
    result = read(registry, path=str(outside))
    assert result.is_error and result.code == 'path_outside_project'
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'no-user')
    assert engine.check('read', {'path': str(outside)}).effect == 'ask'
