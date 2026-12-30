"""工具设置页使用的能力分组、名称与说明。"""
from __future__ import annotations

from codepulse.git_specs import GIT_TOOL_NAMES, GIT_TITLES


TOOL_DESCRIPTIONS = {
    **{name: title for name, title in GIT_TITLES.items()},
    'read': '读取文本与 PDF/Word/Excel',
    'read_image': '读取本地图片',
    'read_document_image': '按页查看渲染后的文档图像',
    'review_ui': '用视觉模型审查网页截图',
    'validate_file': '校验文档、表格、图片与文本文件',
    'generate_image': '生成图片',
    'generate_video': '通过 ComfyUI 生成视频',
    'find': '查找文件', 'search': '搜索文件内容',
    'write': '创建与写入文件', 'edit': '修改部分文件内容',
    'run': '执行命令与脚本',
    'terminal_screenshot': '终端执行命令并截图',
    'start_preview': '启动本地静态网页预览',
    'web_search': '搜索互联网信息', 'web_fetch': '读取网页内容',
    'get_weather': '查询天气与预报',
    'browser': '打开并操作网页',
    'browser_snapshot': '读取浏览器页面状态',
    'schedule': '创建与管理定时任务', 'schedule_list': '查看定时任务和结果',
    'verify_task': '检查任务交付成果',
    'task_executions': '查看任务执行记录',
    'continue_task': '继续中断的任务',
}
TOOL_TITLES = {'write': '创建与写入文件', 'edit': '修改文件内容'}
TOOL_GROUPS = (
    ('Git 版本管理', GIT_TOOL_NAMES),
    ('文件与文档', ('read', 'read_image', 'read_document_image', 'find', 'search', 'write', 'edit')),
    ('执行与验收', ('run', 'terminal_screenshot', 'start_preview', 'validate_file', 'review_ui', 'verify_task',
                 'task_executions', 'continue_task')),
    ('联网与浏览器', ('web_search', 'web_fetch', 'get_weather', 'browser', 'browser_snapshot')),
    ('媒体生成', ('generate_image', 'generate_video')),
    ('定时任务', ('schedule', 'schedule_list')),
)
CAPABILITIES = (
    ('git', 'Git 版本管理', '差异、提交、分支与远端同步', GIT_TOOL_NAMES),
    ('web', '联网搜索', '搜索网页与查询天气', ('web_search', 'web_fetch', 'get_weather')),
    ('browser', '浏览器操作', '打开网页与交互操作', ('browser', 'browser_snapshot')),
    ('image', '图片生成', '使用图片模型或 ComfyUI 生成图片', ('generate_image',)),
    ('video', '视频生成', '使用 ComfyUI 工作流生成视频', ('generate_video',)),
    ('schedule', '定时任务', '创建和管理定时任务', ('schedule', 'schedule_list')),
)
