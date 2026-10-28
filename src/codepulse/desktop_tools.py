"""桌面端的内置工具词汇表：唯一来源。

三处曾经各写一份：设置对话框里"可勾选的内置工具"（`desktop_panels`）、工具行
的展示名与分类（`desktop_chat`）、以及按 `enabled_tools` 开关注册表的名单
（`desktop`）。漏改一处的表现很隐蔽——设置里勾了却不生效，或者工具行直接显示
英文工具名。所以集中到这里。

本模块不依赖 PySide6，也不依赖任何内部模块：tkinter 层（历史遗留，见
docs/project-review.md §二 P2-8）与桌面玻璃层都能安全导入。
"""

from __future__ import annotations

# 用户可在设置里逐个开关的内置工具。顺序即设置面板里的显示顺序。
BUILTIN_TOOLS: tuple[str, ...] = (
    "read",
    "read_image",
    "read_document_image",
    "validate_file",
    "verify_task", "task_executions", "continue_task",
    "generate_image",
    "generate_video",
    "write",
    "edit",
    "run",
    "find",
    "search",
    "web_search",
    "web_fetch",
    "get_weather",
    "browser", "browser_snapshot", "schedule", "schedule_list",
)

# 工具名 -> (展示名, 分类标签)。分类标签用于工具行右侧的小字。
# 基础工具（read / write / edit / run / find / search）的展示名就是英文工具名本身；
# 其余工具（图片、联网、天气等）仍给中文动作名。未登记的回落到原名 + "工具"分类。
TOOL_VOCABULARY: dict[str, tuple[str, str]] = {
    'ask_user': ('补充必要信息', '对话'),
    'verify_task': ('验收任务成果', '验收'),
    'task_executions': ('查看执行记录', '任务'),
    'continue_task': ('续做中断任务', '任务'),
    "read": ("read", "文件"),
    "read_image": ("读取图片", "图片"),
    "read_document_image": ("查看文档图像", "文档"),
    "validate_file": ("校验文件", "文件"),
    "generate_image": ("生成图片", "图片"),
    "generate_video": ("生成视频", "视频"),
    "write": ("write", "文件"),
    "edit": ("edit", "编辑"),
    "deliver": ("交付产物", "交付"),
    "run": ("run", "Shell"),
    "find": ("find", "搜索"),
    "search": ("search", "搜索"),
    "web_search": ("网页搜索", "联网"),
    "web_fetch": ("读取网页", "网页"),
    "get_weather": ("查询天气", "天气"),
    "browser": ("控制浏览器", "浏览器"),
    "browser_snapshot": ("读取浏览器", "浏览器"),
    "open_preview": ("打开右侧预览", "浏览器"),
    "schedule": ("管理定时任务", "调度"),
    "schedule_list": ("查看定时任务", "调度"),
    "TeamCreate": ("创建团队", "协作"),
    "TeamDelete": ("结束团队", "协作"),
    "ListTeams": ("查看团队", "协作"),
    "SpawnTeammate": ("启动协作成员", "协作"),
    "SendMessage": ("发送协作消息", "协作"),
    "TaskCreate": ("创建任务", "任务"),
    "TaskGet": ("查看任务", "任务"),
    "TaskList": ("查看任务列表", "任务"),
    "TaskUpdate": ("更新任务", "任务"),
    # 常见 MCP 工具：取不到服务端描述时的兜底展示名。
    "mcp__weather__get_weather": ("查询天气", "天气"),
    "mcp__fetch__fetch": ("读取网页", "网页"),
}

UNKNOWN_TOOL = "工具"

# 工具行标题里显示哪个参数。顺序就是优先级：命令/路径/检索词/城市等
# 只挑一个，避免一行塞进整份 JSON。
SUMMARY_KEYS: tuple[str, ...] = (
    "query", "command", "path", "file_path", "pattern", "city", "url", "name", "description",
)


def tool_summary(arguments: dict) -> str:
    """返回工具行里显示的参数摘要；复杂结构不展开成 JSON。"""
    value = next((arguments.get(key) for key in SUMMARY_KEYS if arguments.get(key)), "")
    if isinstance(value, (dict, list, tuple)):
        return "复杂参数"
    return " ".join(str(value)[:500].split())


def tool_display(name: str) -> tuple[str, str]:
    """返回 (展示名, 分类标签)；未登记的工具回落成原名。"""
    return TOOL_VOCABULARY.get(name, (name, UNKNOWN_TOOL))


def tool_label(name: str) -> str:
    """只要展示名（设置面板的勾选项用）。"""
    return tool_display(name)[0]
