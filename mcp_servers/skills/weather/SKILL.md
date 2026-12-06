---
name: weather
description: 通过 weather MCP Server 查询实时与未来天气预报
mode: inline
---

当需要查询城市实时天气、温度、降水概率或未来多日预报时，优先调用已挂载的 `weather` MCP 工具（`mcp__weather__get_weather`）：

1. 尽量给出清晰的地级市与省份（`city`、`province`），避免跨省同名城市歧义；
2. 遵循 MCP 返回的真实数据源与坐标，不伪造实况数据或预报数值。
