# WorkBuddy 追问机制逆向报告（v2，含证据与修正）

静态分析对象：`D:\workbuddyai\resources\app.asar`
主分析文件：`resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs`
方法：只读解析 asar 头部 + 按字符偏移提取代码。**未执行应用代码，未 attach 运行中进程，未提取提示词文本。**

> v2 修正了 v1 的一处错误结论，见第五节。

---

## 一、证据等级约定

| 等级 | 含义 | 本报告中的对应内容 |
|---|---|---|
| **A** | 字节级可复核：给出文件哈希、字符偏移、原文片段，任何人可复现 | 所有函数体、校验规则、错误码、状态枚举 |
| **B** | 结构推断：基于调用点与构造方式推断执行路径，未运行时验证 | `AskUserQuestion` 是否经过 `PreToolUse` |
| **C** | 未验证：代码中未见，但不能断言运行时不存在（可能在服务端） | 是否存在「该调工具却反问」的检测 |

---

## 二、文件身份（可复核）

```
app.asar                          96,397,661 bytes
cli/dist/codebuddy-lite-wb.mjs     9,485,196 bytes
sha256                             7d51bb147e224a2772ffca521958d0b05740af1195469564b60a88f05f8f93cf
```

该 sha256 与 `app.asar` 头部为这个文件登记的 `integrity.hash` **完全一致**；3 个 4 MiB 分块的 sha256 也逐一匹配。

复核命令：

```bash
cd /d/workbuddyai/resources
sha256sum app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs
```

即：本报告引用的字节就是安装包登记的原始字节，未经任何改写。

---

## 三、证据索引（字符偏移）

| 偏移 | 内容 |
|---|---|
| 1204292 | `function normalizeQuestion` |
| 1294162 | `wait_type`（埋点属性） |
| 1297483 | `acquireAnswers(t,i,n=6e5)` |
| 1858776 | `executePreToolUseHooks` |
| 1858878 | `Tool execution blocked by PreToolUse hook` |
| 3171266 | `needsApproval=async`（内置工具基类） |
| 5433300 | `isEnabled=t=>`（追问工具的可用性门控） |
| 5433761 | `needsApproval=async`（追问工具） |
| 5433931 | `AskFollowupInvalidParamsError` 使用点 |
| 5436808 | `Lr:()=>validateAskUserQuestionParams`（模块导出） |
| 5436994 | `function validateAskUserQuestionParams` |
| 6427611 | `AskFollowupQuestionError="19200"` 错误码块 |
| 3981413 | `waiting_for_user`（Agent 阶段枚举） |

---

## 四、代码事实（证据 A）

### 4.1 追问工具的入参校验是**硬的**

`@5436994` 完整校验规则（原文提炼，非转述）：

```js
function validateAskUserQuestionParams(t) {
  if (!("questions" in t) || undefined === t.questions)
    return formatAskValidationError([`Missing required top-level field "questions" (array).`]);
  if (!Array.isArray(t.questions))
    return ... `"questions" expected array`;
  if (0 === t.questions.length)
    return ... `"questions" must not be empty; provide 1-4 question objects.`;

  // 每题：
  //   question  必填 string，且文本不可重复（"The question text is the answer key"）
  //   header    必填 string
  //   options   必填 array，至少 1 个非空 label
  //   options[i] 必须是对象 {label, description}，两者都是必填 string
  //   options[i].label 不可重复（"Labels are the answer key"）
  //   multiSelect 可选 boolean
}
```

关键结论：**`options` 是必填的**，缺了直接报
`questions[N] is missing required field "options"`。
每个 option 还必须同时有 `label` 和 `description`（无描述时要求显式传 `""`）。

失败时统一返回：

```
AskUserQuestion error: Invalid parameters provided. Reason: ...
```

并带错误码 `19203 AskFollowupInvalidParamsError`。

> 注意：文案写「1-4 question objects」，但代码只校验了「非空」，**未见 >4 的硬拒绝**。上限可能只在 UI 或提示词层。

### 4.2 追问是工具类，有 `execute()` 和 `needsApproval`

```js
this.needsApproval = async (t,i,n) => !validateAskUserQuestionParams(i)

async execute(t, i, n) {
  let s = validateAskUserQuestionParams(t);
  if (s) return { content: s, renderer:{type:"text"},
                  rawResponse:{ is_error:!0, tool_error_code: 19203 } };
  t = normalizeAskUserQuestionInput(t);
  let toolCallId = n?.toolCall?.callId || n?.toolCall?.id;
  if (!toolCallId) throw ... 19201 AskFollowupMissingToolCallIdError;
  ...
}
```

它和普通工具共用同一套接口：`isEnabled` / `needsApproval` / `execute` / `parameters` / `argumentRenderer`。

### 4.3 追问有独立错误码命名空间

`@6427611`：

```
19200 AskFollowupQuestionError
19201 AskFollowupMissingToolCallIdError
19202 AskFollowupNoAnswersError
19203 AskFollowupInvalidParamsError
19204 AskFollowupUserDeclinedError
19205 AskStructuredInputDisabledError
19206 AskStructuredInputInvalidParamsError
19207 AskStructuredInputNoChannelError
19208 AskStructuredInputUserDeclinedError
```

追问不是一个随手写的 `print`，而是有九种失败语义的子系统。

### 4.4 可用性按通道门控

`isEnabled`（`@5433300`）：

- ACP 通道：需要客户端能力 `codebuddy.ai.question === true`
- `stream-json` 输入：需要 `askUserQuestion === true`
- `print` 模式：**直接禁用**（`!== true` 即关闭）

也就是说，非交互场景下模型**根本拿不到这个工具**。

### 4.5 等待通道与超时

`acquireAnswers(toolCallId, signal, timeoutMs = 6e5)`（`@1297483`）：

- 默认 **600,000 ms** 超时
- `earlyAnswers`：答案先于等待者到达时缓存消费
- 拒绝：`User declined to answer questions`
- 抢占：`Superseded by new acquireAnswers`
- 超时：`AskUserQuestion timed out: no answer received`
- 可 `abort`

### 4.6 等待状态是 Agent 阶段机的一等状态

`@3981413` 的阶段枚举：

```
preparing → model_requesting → model_streaming → model_done
          → tool_executing → waiting_for_permission / waiting_for_user
          → (循环) → idle
```

其中：

- `waiting_for_permission`：等待用户审批工具调用
- `waiting_for_user`：等待用户回答问题（AskUserQuestion）

**「等答案」和「等审批」是两个不同的状态**，不是同一个「阻塞」状态加个字段。

### 4.7 埋点区分 question / approval

`@1294162`：

```js
attributes: {
  [SPAN_TYPE]: SPAN_TYPE_USER_INPUT_WAIT,
  [TOOL_NAME]: toolName,
  [TOOL_CALL_ID]: toolCallId,
  [QUESTION_COUNT]: n,
  wait_type: n > 0 ? "question" : "approval"
}
```

### 4.8 硬闸门：PreToolUse

`@1858776`：

```js
if (!(hookResult = await toolHookManager.executePreToolUseHooks(
        name, input, session, filePath, workDir, callId)).allowed
    || hookResult.permissionDecision === "deny") {
  return [{ type:"text",
            text: hookResult.message
                  || `Tool execution blocked by PreToolUse hook: ${name}` }]
}
hookResult.modifiedInput && (input = hookResult.modifiedInput);
```

三种能力：**拒绝、改写输入、把理由回给模型**。

---

## 五、修正 v1 的一处错误

v1 第四节写「`options` 允许为空，纯文本追问合法」——**这是错的**。

错因：v1 依据的是 `normalizeQuestion`（`@1204292`）：

```js
return c.length > 0 ? { question: s, options: c } : { question: s };
```

这个函数确实允许空 options。但它服务于 `resolvePendingJobInput`——**渲染一个「待处理的用户输入」**（例如 A2A 任务返回 `input-required`），不是工具入参校验。

真正的工具入口是 `validateAskUserQuestionParams`，它强制要求 `options`。

教训：同一个语义在两个位置有两套校验，宽松的那套是给展示层用的。只看到一个就下结论会错。

---

## 六、仍然没有找到的（证据 C）

| 期望的机制 | 检索结果 |
|---|---|
| 「这个信息本可以用工具查到」的检测 | 未找到 |
| 「本轮零工具调用」的断言 | 未找到 |
| 追问前必须附来源/证据 | 未找到 |
| 全局强制 `tool_choice` | 仅 3 处 |
| `needs_clarification` 之类的策略字段 | 0 处 |

`clarification` 共 11 处，多数是 A2A 的 `input-required` 状态字段，另有 1 处在协调器提示词，**没有一处是追问策略判定**。

结论：WorkBuddy 在代码层**不做「这次追问是否必要」的判断**。它做的是把追问变成一个受校验、受审批、受超时、可观测、可拦截的工具调用。

---

## 七、未验证项（证据 B）

`AskUserQuestion` 在构造时是 `{type:"function_call", name:"AskUserQuestion"}`，挂 `FunctionHooks`，并通过 `enqueueSandboxApproval` 进入审批队列。**结构上**它与普通工具共享执行管线，因此 `PreToolUse` 应当能拦截它。

但这只是推断。验证方法：注册一条对 `AskUserQuestion` 返回 `deny` 的 PreToolUse hook，触发一次追问，观察是否被阻止。**本报告未做此实验。**
