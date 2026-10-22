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
    "read_file",
    "read_image",
    "generate_image",
    "write_file",
    "edit_file",
    "bash",
    "glob",
    "grep",
    "web_search",
    "web_fetch",
    "get_weather",
)

# 工具名 -> (展示名, 分类标签)。分类标签用于工具行右侧的小字。
# 这里只登记"值得说人话"的工具；其余回落到工具原名 + "工具"分类。
TOOL_VOCABULARY: dict[str, tuple[str, str]] = {
    'ask_user': ('补充必要信息', '对话'),
    "read_file": ("读取文件", "文件"),
    "read_image": ("读取图片", "图片"),
    "generate_image": ("生成图片", "图片"),
    "write_file": ("写入文件", "文件"),
    "edit_file": ("编辑文件", "编辑"),
    "bash": ("运行命令", "Shell"),
    "glob": ("查找文件", "搜索"),
    "grep": ("搜索内容", "搜索"),
    "web_search": ("网页搜索", "联网"),
    "web_fetch": ("读取网页", "网页"),
    "get_weather": ("查询天气", "天气"),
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


def tool_display(name: str) -> tuple[str, str]:
    """返回 (展示名, 分类标签)；未登记的工具回落成原名。"""
    return TOOL_VOCABULARY.get(name, (name, UNKNOWN_TOOL))


def tool_label(name: str) -> str:
    """只要展示名（设置面板的勾选项用）。"""
    return tool_display(name)[0]
