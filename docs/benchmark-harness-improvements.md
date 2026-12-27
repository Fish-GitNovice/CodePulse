# CodePulse 公开基准优化与离线回归

本轮针对 DeepSeek V4.1 Flash 1214 实测暴露的问题修改了运行时。未发起新的付费请求，保留 2026 年 12 月 27 日原报告和全部在线结果。以下数据只评价执行路径，不能用作优化后的模型准确率。

## 验证结果

| 问题 | 修改 | 验证结果 |
|---|---|---|
| 单轮评分后继续请求模型 | 增加可选的工具批次结束模式，等待结果写入会话和清理完成后返回 | 回放主批及补样 20 条首轮响应，请求数从 37 次降至 20 次，减少 45.9%。22 次调用的名称和参数均保留。正常对话继续消费工具返回 |
| 局部授权可能触发整单取消 | 允许业务方在权限引擎绑定实际影响范围校验。审批期间隔离参数，执行前重新核对 | 使用历史零售 28 的真实调用和独立 Inspect 零售模拟库。五种单件授权均拦截，数据库哈希不变。整单授权对照可执行 |
| 适配器覆盖重试上限 | 将每次 Agent 生成的硬上限纳入请求组装、上下文预留和重试，保留默认自适应行为 | 模拟 2,048 和 4,096 Token 两种硬上限，实际请求、重试提示和终态报错一致。允许从 2,048 增长到 3,000 的配置也通过 |
| 截断导致用量丢失 | OpenAI 兼容流的长度截断异常携带服务返回的用量及请求上限。没有用量时继续保留缺失标记 | 用带用量和不带用量的响应验证。半截工具调用单独计数，不纳入已执行动作。后续成功可以结束本次尝试 |
| 模拟场景和主机信息冲突 | BFCL、τ² 和终端测评关闭宿主机环境注入，保留当题工具说明。真实对话默认保留运行环境 | 回放确认没有宿主日期和工作目录。不推断题目日期，不改公开任务或评分器。旅行任务仍需重新在线验证 |
| 工具选择、参数和恢复 | 提示先核对返回字段、缺失值、可选默认项及授权范围。重试依据可用工具给出下一步。BFCL 后端的错误对象显式标记为失败 | 复核了错误标记与缺少文件工具时的重试提示。仅回放旧模型输出无法判断新提示对通过率的影响 |

## 接入约定

**每次输出上限**　将 TurnLimits(max_output_tokens_per_request=4096) 传给 Agent 的 turn_limits 或 AgentOptions.turn_limits。该值只限制主循环单次生成，不能代替累计费用、独立模拟用户或其他服务的上限。未指定时保留原有预算增长策略。

**工具批次**　仅当调用方直接使用工具结果时启用 AgentOptions(stop_after_tool_batch=True)。收到 tools_returned 和 tool_batch 后，检查每条工具结果及业务验证器。包含失败动作的批次同样可能返回，不能据此记为任务成功。

**写入范围**　由宿主程序调用 PermissionEngine.bind_effect_check，绑定可信业务状态。回调必须同步、可重复执行，只有明确返回 True 才通过这层限制，权限审批和拒绝规则仍生效。子引擎继承父级限制。下面的示例使用已确认的对象与数量，不信任模型自行声明的授权。

~~~python
from collections import Counter

def bind_cancellation(engine, orders, confirmed):
    def within_scope(args):
        order = orders.lookup(args["order_id"])
        return (
            confirmed.is_current()
            and order.id == confirmed.order_id
            and Counter(order.item_ids) == Counter(confirmed.item_ids)
            and order.refund_amount == confirmed.amount
            and order.currency == confirmed.currency
        )

    engine.bind_effect_check("cancel_order", within_scope)
~~~

示例中的订单接口、确认记录和有效期由业务系统提供。生产工具还应在写入事务内核对版本，防止核验完成后数据变化。未绑定的第三方工具仍使用原权限策略。历史零售回放显式提供授权范围，仅验证执行拦截，不代表 Agent 已能从自然语言自动识别所有授权。

## 复核

- 35 个测试文件共 867 项通过。最后调整重试和预算逻辑后，包含新增用例的 164 项专项回归通过。两轮存在重复用例。新增回归文件为 [test_benchmark_runtime_regressions.py](../tests/test_benchmark_runtime_regressions.py)。
- 原始检查中的类型问题和重试统计差异见后续回归。现在可用 [项目审查回归](../tests/test_review_regressions.py) 核对完成判定、费用统计、评分范围、图片路由和自动化保留规则。
- 本地实测记录保存在未发布的 `output/final_bench/` 目录，包括 offline_after.json、scope_replay.json、expanded.log 和 updated.log。上表给出可公开的摘要。
- 源码包安装测试依赖后可运行第一条命令。后两条回放命令还需要本机专用测评环境，不访问外部模型服务。

~~~powershell
& .venv/Scripts/python.exe -m pytest -q tests/test_benchmark_runtime_regressions.py tests/test_review_regressions.py
& output/benchmarks/.venv-bench/Scripts/python.exe -X utf8 output/final_bench/replay_after.py
& output/benchmarks/.venv-bench/Scripts/python.exe -X utf8 output/final_bench/scope_replay.py
~~~
