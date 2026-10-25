# 搜索与请求组装优化（2026-10-25）

本次实现搜索进程复用、文件清单缓存、同一工具迭代中的请求计算复用。使用现有 Python 标准库，没有新增运行依赖、切换模型或修改用户配置。

## 实现

- `src/codepulse/tool/search_worker.py`：最多复用 2 个独立 Python worker，每个进程串行处理 JSON-lines 请求。Python 正则仍在子进程内执行；工具取消或超时会终止所属进程，下一次调用重新建立。异常响应不会自动重复搜索；空闲 30 秒后回收进程。worker 不绑定某个 asyncio 事件循环，可跨多次 `asyncio.run()` 复用。
- `src/codepulse/tool/search_cache.py`：`find`、`search` 共享按规范根目录隔离的文件清单。最多保留 8 个根目录，每份清单最多 4 MiB 路径数据、10,000 个文件；有效期 2 秒。指纹覆盖目录（包括空目录）、嵌套及祖先 `.gitignore`、Git 索引、`info/exclude` 和已识别的 Git 配置；支持 worktree 的 Git 路径。每次命中仍检查指纹；新增、删除、重命名或相关规则变化会提前失效。超过 512 个目录的树不保留缓存，避免无界指纹维护。自定义外部配置中未监测到的变化由短有效期兜底。
- `src/codepulse/tool/search.py`：文件内容始终重新读取；缓存路径仍经过沙箱校验，不作为访问授权。现有 Python 正则、Git 忽略规则、二进制过滤、编码处理和搜索截断规则继续生效。目录枚举移至父进程，worker 接收有界候选清单，避免不同 worker 重复启动 Git。单次命令行 worker 协议也保留。
- `src/codepulse/agent/__init__.py`：未发生压缩时，复用本次迭代预算检查中已生成的请求投影和输入 Token 估算，省去发送前的第二次去重与估算。任何压缩尝试均使复用失效（包括失败），重新构造发送请求；紧急压缩仍重新投影并核验预算。没有跨迭代缓存可变历史。

这些改动减少本机等待与重复计算。它们不改变模型 Token 单价，也不直接减少实际发送的 Token 数。

## 离线压测

使用正常 Windows 执行环境、当前项目虚拟环境，生成独立临时 Git 仓库（300 个小文本文件，12 个子目录）。一次性 worker 对照运行 3 次；复用链路先执行一次冷调用，再执行 8 次热调用。每次比较返回内容，未使用真实会话、外部网络或付费模型。

最近一次结果：

| 范围 | 一次性 worker 中位数 | 复用首次调用 | 复用后 8 次中位数 |
| --- | ---: | ---: | ---: |
| 单文件 | 2,227.44 ms | 2,100.99 ms | 1.59 ms |
| 300 文件目录 | 3,705.31 ms | 2,847.07 ms | 148.67 ms |

每种范围的 9 次实际工具调用仅启动 1 个 Python 搜索 worker。目录场景另启动 2 次 Git 枚举进程：首次装载后，冷启动时间超过 2 秒缓存有效期，第二次调用重新枚举；后续调用复用清单。单文件场景不需要 Git 枚举。

对照组使用保留的一次性 worker 入口，不是历史版本二进制。进程启动速度和文件系统开销受本机环境影响很大，结果用于确认实际链路的重复调用收益，不能承诺所有机器或所有任务都获得相同加速。首次调用、空闲回收后首次调用、大目录未缓存和文件真实扫描仍有各自成本。

复测命令：

```powershell
.venv/Scripts/python.exe scripts/bench_search_runtime.py --output .codepulse/audits/search-runtime-after-2026-10-25.json
```

原始结果保存在项目忽略目录 `.codepulse/audits/search-runtime-after-2026-10-25.json`。临时合成仓库在测试完成后自动删除。

## 回归验证

新增 `tests/test_search_efficiency.py` 和 `tests/test_request_preparation_reuse.py`，覆盖文件变化、忽略规则及 Git 索引失效、缓存容量与过期、并发枚举、路径越权、Python 正则兼容、跨事件循环复用、修改后实时内容、异常进程重建、并发响应隔离、运行中及排队取消、创建进程期间取消、空闲回收、普通迭代复用、压缩成功/失败后重建及无工具收尾请求。

同时验证已有工具超时、模型重试、权限控制与压缩回归。Windows 无符号链接创建权限时，相关符号链接替换用例跳过；其他路径越权用例继续执行。

最终新增用例复测为 18 passed、1 skipped。此前包含已有工具与推理回归的一组测试为 94 passed、1 skipped；包含权限与压缩回归的另一组为 184 passed、1 skipped。这两组均包含部分新增用例，数量不能直接相加。静态检查与 `git diff --check` 通过。

```powershell
.venv/Scripts/python.exe -m pytest tests/test_search_efficiency.py tests/test_request_preparation_reuse.py tests/test_tool.py tests/test_inference_efficiency.py tests/test_inference_runtime.py -q
.venv/Scripts/python.exe -m pytest tests/test_compact.py tests/test_compact_responsiveness.py tests/test_compact_output_budget.py tests/test_agent.py tests/test_agent_permission.py tests/test_permission.py tests/test_review_permission_fixes.py -q
```

先前审计中提出的侧栏元数据枚举、长回复装饰扫描、文档分页解析和检查点哈希计算仍属于后续可独立实施的优化，见 [内部效率检查](internal-efficiency-audit-2026-10-25.md)。
