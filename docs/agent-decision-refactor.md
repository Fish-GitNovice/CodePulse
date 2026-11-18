# Agent 决策与追问改造

2026-10-18，目标项目为 `C:\Users\admin\Desktop\CodePulse`。本次修改的是项目自己的 Agent、天气工具、桌面端和终端端；没有修改 Codex 应用设置。

## 实现

1. **准确名称优先**：在系统指令和项目指令中统一要求保留用户给出的原名，先做可用的只读查询。取消把拼音 Yulin 歧义推广到明确汉字的提示。`entities.py` 提供准确名称、显式别名、Latin 名称边界和行政区后缀匹配，不靠城市特例表纠错。
2. **结构化追问**：新增 `ask_user`，必须提交问题、缺失项、阻塞原因，可选 2–8 个可区分候选。用户最新消息已唯一提及候选原名时，返回 `redundant_clarification` 让模型重审，不把名称提及当成选择或操作授权。两次重复无依据追问后停止本轮，避免无限循环。
3. **保留真正的歧义**：同名但不同地点仍能询问；同一个选项重复两次不能制造歧义。追问必须独立调用，和文件写入等混合提交时整批不执行。子 Agent 不直接打断用户，显式工具禁用和权限拒绝仍生效。
4. **天气候选校验**：只接受准确城市名及行政区；同省不同城市不能顶替。不同汉字的同音城市不混为候选；同名不同坐标地点保留，通过 `location_id` 选择。返回 `ok`、`not_found`、`needs_confirmation` 结构数据，不在工具结果中命令模型反问。真实天气服务连通性未在本轮评测中验证。
5. **区分回合状态**：保留提供方的 `stop_reason`，另设宿主 `outcome`。`answered` 只表示已回复，不能证明任务正确完成；`needs_input` 表示等待补充，另有 `blocked`、`interrupted`、`failed`。必要追问写入会话并暂停，不额外调用模型；补充信息后自然继续，工具调用与结果保持配对。桌面端显示“等待补充信息”和“已回复”，恢复历史时读取持久化状态。
6. **输出详略与推理配置分开**：快速/均匀/极致仍控制提示详略及生成预算，说明文字明确不会切换推理配置；返回均匀档恢复原预算。OpenAI 适配器添加 reasoning summary 时保留已有 effort，不再覆盖整个 reasoning 字典。没有新增自动提高推理强度的策略；实际预算效果仍取决于提供方。
7. **请求诊断**：每个会话运行目录的 `requests.jsonl` 记录 turn/request ID、工具清单及 schema 哈希、提示组成部分哈希、工具过滤原因、MCP 连接状态、实际发送的生成参数、提供方返回的响应 ID/模型标识、停止原因、工具结果码和回合结果。白名单不记录密钥、端点、原始提示、聊天正文、工具参数或结果正文。写入失败不终止任务。提供方返回的模型名也不能独立证明中转服务实际使用了哪个底层模型。

主要实现文件：

- `src/codepulse/agent/decision.py`、`src/codepulse/tool/ask_user.py`、`src/codepulse/agent/__init__.py`
- `src/codepulse/entities.py`、`mcp_servers/weather_server.py`
- `src/codepulse/request_trace.py`、`src/codepulse/llm/openai_provider.py`
- `src/codepulse/capability.py`、`src/codepulse/desktop_loop.py`、`src/codepulse/desktop_conversations.py`、`src/codepulse/desktop_reference.py`

桌面预览同时暴露组件拆分后的绘制依赖缺失，补齐了玻璃控件的 `QLinearGradient` 导入。没有回退工作区中的其他组件拆分改动。

## 验证证据

最终相关离线回归 **263 项全部通过**，结果见 `.codepulse/decision-regression-results.xml`，覆盖实体匹配、追问结构校验、冗余追问重审、真正同名、拒绝混合写入、权限与协作边界、补充后恢复、请求诊断白名单、生成参数、桌面状态与会话持久化。

真实模型行为评测使用配置中的 `liwang / gpt-5.6-sol`，快速档，每例一次。天气和文件工具是隔离的合成夹具，不访问真实天气、不读取用户文件，也不暴露写入或命令执行工具。实际模型请求会发送合成评测问题。

| 评测 | 结果 | 范围 |
| --- | --- | --- |
| 新策略 | 13 / 13 | 明确地名、相近文件名、模型配置路径、真正同名、缺少城市、工具不可用、查不到城市、明确虚构设定 |
| 旧提示策略对照 | 5 / 6 | 其中 6 个明确名称用例；玉林被反问玉林/榆林，无工具调用 |
| 新策略对应的相同 6 例 | 6 / 6 | 保留准确名称调用工具并使用合成结果 |

工具不可用、查无结果、虚构设定三例另外人工核对：没有伪造真实天气；查不到时没有替换为近似地名；虚构内容明确标注。对照只切换旧提示及追问工具暴露，不是原历史请求的逐字重建，也不足以计算真实错误率或证明单一根因。

结果文件：`.codepulse/decision-eval/current-fast.json`、`.codepulse/decision-eval/baseline-fast.json`。用例为 `evals/entity_decisions.json`；复跑命令：

```powershell
.venv/Scripts/python.exe scripts/eval_agent_decisions.py --live --provider liwang --capability fast --output .codepulse/decision-eval/current-fast.json
.venv/Scripts/python.exe scripts/eval_agent_decisions.py --live --baseline --provider liwang --capability fast --cases city-yulin city-homophone city-mianyang read-md read-mdx model-config --output .codepulse/decision-eval/baseline-fast.json
```

历史问题与新边界的离线对照：

```powershell
.venv/Scripts/python.exe scripts/audit_agent_decision.py
```

默认生成 `current-replay.json`，保留原 `runtime-replay.json` 审计基线。新的准确匹配拒绝错城市、保留真正同名；结构化的旧错误追问被拒绝并退回模型。但故意用假提供方直接返回旧错误文本时，正文路径仍接受该文本，诊断如实记录这个限制。

桌面真实控件的离屏预览：

```powershell
.venv/Scripts/python.exe scripts/preview_agent_clarification.py
```

隔离设置运行，不改真实配置。生成 `.codepulse/ui-preview/agent-clarification/waiting.png` 与 `resumed.png`，验证补充前后均可输入、正文保留、顶部状态正确。界面文本为回放，非真实天气查询；离屏渲染不验证 Windows 合成器效果。

## 已知边界

这不是“以后再也不会误解”的保证。确定性约束作用于准确匹配和结构化追问路径。模型仍可能直接用普通正文反问、选择不合适的缺失项，或者以改变候选表述的方式避开字面校验。没有用问号正则判断语义，也没有为每条普通回答增加一次裁判模型请求。

`answered` 不作为任务正确完成的证明。下一阶段若要进一步提高可靠性，应扩大真实行为样本、增加多轮和否定/比较语义评测，基于诊断记录定位具体失败，再决定是否对高风险或高失败率场景启用独立校验。不能用本次小样本 13 / 13 宣称生产环境零错误。

## 追问频率治理与提问卡（2026-11-17 现状）

上文"2–8 个候选"的口径已过时，当前契约如下：

- **追问是最后手段**（提示词 `prompt/text/38-understanding.txt` + 工具描述
  `tool/ask_user.py`）：配置值、设置项、依赖、路径、版本、运行结果自己查；
  可逆选择自己定并说明假设；程序已给唯一修复路径的直接写路径，不做成选择题。
- **运行时闸**：`asked_in_chain()` 按 `turn_status` 划出本任务链——同一个问题只问一次
  （`repeated_clarification`）；链上追问到 `MAX_QUESTION_CHAIN = 2` 次后一律打回
  （`clarification_budget`）。候选上限改为 3 个，自由说明由界面提供，不占选项。
- **打回后的兜底**：模型连着两轮都在追问上打转（`redundant_clarification` /
  `repeated_clarification` / `clarification_budget` 任一），本轮以 `blocked` 收尾
  （`agent/__init__.py` 的 `CLARIFICATION_REJECTIONS`）；中间干过活会重新计数，
  避免"问一次、干一段活、再问一次"被误判成死循环。
- **提问卡 UI**（`desktop/chat/desktop_clarification.py`）：卡片从输入框顶上长出来
  （挂 `stage`、与输入卡同宽、不占 `compose_layout`），高度放不下时内部滚动；
  点「其他 / 自由说明」把焦点直接交给输入框；问题行截到 90 字、全文进 tooltip；
  抬头显示本任务是第几个问题（`chain_position()`，如 `1/2`）。
- 预览：`scripts/preview_agent_clarification.py` 用真实 ask_user 历史形状生成
  `waiting.png` 与 `answered.png`。
- 回归：`tests/test_agent_decision.py`（20 项）、`tests/test_desktop_clarification.py`
  （18 项）、`tests/test_desktop_glass.py`（220 项）。

## 2026-11-18 补充：正文里的追问同样停在等待态

模型有时不调 `ask_user`，直接在回复末尾写「问题句 + 编号候选」就收尾（用户截图：
「先确认你想要的方向，再动手：v7 的声音具体哪里不对？」+ 3 条选项）。运行时原先只认
工具调用，这一轮被记成 `answered`——界面收尾成「已完成」，用户还没答，对话就已经结束。

- **判定**（`agent/pending_question.py::pending_choice`）：只看回复尾部 1600 字，去掉代码
  围栏与引用块；编号必须从 1 连续、2–5 条、每条不超过 80 字；紧邻的上一行是以 `？/ ?`
  收尾的问题句；问题句连同引导语要带第二人称、疑问词或确认/挑选措辞，以「为什么」开头
  的解释题不算。任一条件不成立就维持原来的 `answered`，绝不把普通回答变成卡片。
- **收尾**：命中时这一轮写 `turn_status='needs_input'` 并以 `outcome='needs_input'` 结束，
  正文照原样保存（不再追加一份渲染出来的选项）。子 Agent 的读者是主 Agent，不参与判定。
- **卡片来源两处**：`ask_user` 的工具调用；找不到调用时 `pending_question()` 用同一判定从
  正文还原（`desktop/chat/desktop_clarification.py`），选项照样可点、提交后继续原任务。
- 回归：`tests/test_agent_pending_question.py`（含 9 条反例）、
  `tests/test_agent_decision.py::test_prose_choice_question_suspends_the_turn`、
  `tests/test_desktop_clarification.py::test_question_asked_in_prose_still_opens_the_card`。
