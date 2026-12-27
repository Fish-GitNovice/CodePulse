"""Describe the tools exposed on this request, after all runtime filters."""
from __future__ import annotations

from collections.abc import Iterable


def render_capabilities(
    tool_names: Iterable[str],
    *,
    model_capabilities: Iterable[str] | None = None,
    has_tools: bool | None = None,
) -> str:
    names = set(tool_names)
    any_tools = bool(names) if has_tools is None else bool(has_tools)
    lines = [
        "【本轮能力与工具边界】",
        "仅用本轮工具清单。用户直接附带的图片不依赖读图工具，按可见内容答，看不清说明限制，不猜测画面，不用运行环境信息替代图中内容。不要假装读取了本地图片。工具名、未启用的内部校验工具、产物登记动作及读回核对均属内部执行细节，面向用户的最终回复不要提及（只陈述结果、路径与实质未验证限制）。",
    ]
    groups = (
        ({'git_status', 'git_diff', 'git_commit', 'git_push'}, 'Git 操作优先用 git_* 工具（先 status/diff，提交前看 staged diff，推送前核对远端与授权；git_pull 仅快进）。'),
        ({"start_preview"}, "start_preview 仅用于项目内静态 HTML；已有框架开发服务按项目命令启动。"),
        ({"review_ui"}, "review_ui 调用已配置的视觉模型审查截图；无视觉候选时如实说明未验收。"),
        ({"validate_file"}, "validate_file 在交付前校验文件，rendered 不等于答案或视觉通过。"),
        ({"deliver"}, "只有 deliver 登记的文件才作为成品交付；只 deliver 这些目标文件（不登记中间 *.html/脚本）。日常问答、群聊摘录、待办清单或简短提纲未要求存文件时直接正文回复，不擅自写盘或 deliver。聊天正文不内联渲染本地 Markdown 图片（![...](path)），请引导用户在产物面板查看。"),
        ({"run"}, "run 的依赖、路径与退出结果须实际检查；退出码非 0 不算成功。"),
        ({"terminal_screenshot"}, "需要真实终端运行截图时直接用 terminal_screenshot，核对退出码并查看实际图片。"),
        ({"get_weather"}, "get_weather 仅内部核对多源数据；回答只给天气、气温与必要建议。"),
        ({"open_preview"}, "open_preview 在右侧面板内嵌浏览器打开网页，展示前端时不得用独立 browser 或系统浏览器替代；返回 status=loaded 才算加载。"),
        ({"browser"}, "browser 默认 headless=true；仅在用户明确要求弹窗时传 headless=false。"),
        ({"schedule"}, "schedule 创建后报告任务 ID、时区与下次时间，结果见 schedule_list。"),
        ({"generate_image", "generate_video"}, "生图/生视频结果以实际返回文件为准。"),
    )
    lines.extend(text for required, text in groups if names & required)
    if names & {'web_search', 'web_fetch'}:
        lines.append('检索回答逐项核对证据，读到正文节选不代表已核实全部结论，附工具实际返回的 Markdown 来源链接。证据不足时先做有限只读补查。')
        if 'browser' in names:
            lines.append('脚本渲染页可用 browser(headless=true) 打开已找到的公开链接，不绕过登录、验证码、付费或权限限制，未经要求不弹窗。')
        elif 'browser_snapshot' in names:
            lines.append('仅有 browser_snapshot 时只能读取现有浏览器页面，不能据此声称可导航新网页。')
    if 'browser_snapshot' in names and 'browser' not in names:
        lines.append('browser_snapshot 可读取现有独立浏览器页面状态。')
    if 'schedule_list' in names and 'schedule' not in names:
        lines.append('schedule_list 可查看定时任务与执行结果。')
    if "read_image" in names:
        if model_capabilities is None:
            lines.append("read_image 可读本地图片，模型尚未声明视觉能力，以实际返回为准。")
        elif "vision" in model_capabilities:
            lines.append("read_image 已提供，当前模型声明支持图像输入。")
        else:
            lines.append("read_image 已提供，但当前模型未声明图像输入能力，请勿猜测画面。")
    external = sum(name.startswith("mcp__") for name in names)
    if external:
        lines.append(f"本轮提供 {external} 个 MCP 工具，具体能力以对应 schema 和执行结果为准。")
    if 'discover_tools' in names:
        lines.append('需要目录中延迟加载的工具时先用 discover_tools 加载；未在当前工具列表或延迟目录中的工具均未启用，禁止惯性调用，加载替代工具后请直接按其 schema 调用。')
    else:
        lines.append("未列出的工具不可调用；没有定时工具时不承诺后台提醒。")
    if not any_tools:
        lines.append("本次请求没有可调用工具，仅依据已有信息回答，不声称执行新操作。")
    return "\n".join(lines)
