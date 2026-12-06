---
name: comfyui
description: 通过 comfyui MCP Server 生成图片或视频本地资产
mode: inline
---

当需要生成图片素材或短视频时，调用 `comfyui` MCP 工具（`mcp__comfyui__generate_image` / `mcp__comfyui__generate_video`）：

1. 准确传递目标相对路径（`path`）与用户指定的时长（`duration_seconds`）、尺寸（`size`）或采样步数（`steps`）；
2. 复杂正文、带精确刻度的图表与多页报告仍使用文档/代码工具生成，不使用生图模型替代；
3. 生成完成后产物路径会自动登记，并可用 `read_image` 复核画面效果。
