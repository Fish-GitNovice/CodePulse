# CodePulse 性能与逻辑审查

下文记录 2026-12-20 修复前的情况。基线为 `05b942c` 加当时工作区内已有的变更。行号和耗时均为审查时的记录。修复后的行为、复测结果和限制见[修复记录](fixes.md)。

## 一、优先处理的 5 项问题

### A1　检查点索引读取失败时会删除正常备份

[读取索引](../../src/codepulse/filehistory.py#L56)遇到 I/O 异常或坏 JSON 后将数据置空，依然调用[启动清理](../../src/codepulse/filehistory.py#L124)。当引用集合为空时，目录内所有 `.bak` 都被当作孤儿删除，随后还会把空索引写回。

- **复现**　运行 `files`。在临时项目建立一个正常备份，把索引截断成单个左花括号，重新构造 `FileHistory` 后备份从 1 个降到 0 个，索引变为 `tracked={}` 和 `snapshots=[]`。
- **修复**　区分首次使用、完整加载和加载失败。只有索引完整且校验成功时才能按引用清理，读取失败时保留原文件、暂停覆盖索引并提示恢复。部分条目解析失败同样要阻止清理。为损坏、暂时不可读、部分损坏三个分支加回归测试。

### A2　临时读不到文件会让回滚删除它

[备份读取](../../src/codepulse/filehistory.py#L146)捕获所有 `OSError` 后返回 `None`。这个值在[回滚](../../src/codepulse/filehistory.py#L457)中表示“当时文件不存在”，会执行删除。上层[跳过不可读文件的处理](../../src/codepulse/filehistory.py#L203)收不到这个异常。

- **复现**　`files` 只在建立快照期间为临时文件的 `stat()` 模拟一次 `PermissionError`。快照记下 `file.txt: None`，恢复读取权限再回滚，原文件消失。
- **修复**　仅明确的 `FileNotFoundError` 可记录为不存在。对其他错误记录“未备份”及原因，回滚时保留该文件并告知用户，也要阻止后续编辑用更新的内容回填这个未知状态。

### A3　文件同长度且保留修改时间时，回滚版本错误

[备份缓存](../../src/codepulse/filehistory.py#L152)只比较路径、修改时间、字节数和备份大小。复制时保留时间戳或同步还原时间戳，均可能复用旧内容。

- **复现**　`files` 从 `VER1` 改为等长的 `VER2` 并保留原修改时间，生成快照，再写 `VER3`。回滚实际得到 `VER1`。
- **修复**　对编辑过的文件显式失效缓存。外部变更无法可靠判断时，按内容验证，或使用能证明未变更的文件版本信息。仅校验备份自身的哈希无法发现选错版本。

### A4　工具调用中断后，续聊内容写入了日志却无法恢复

[日志回放](../../src/codepulse/sessions_codec.py#L577)遇到尚无结果的工具调用时只保留最后完整的消息前缀。随后遇到普通消息会将 `stopped` 置真，后面的消息都被忽略，直到有替换记录。[桌面恢复](../../src/codepulse/desktop/chat/desktop_conversations_restore.py#L256)和[无界面恢复](../../src/codepulse/headless.py#L309)都传入 `synced=True`，[写入器](../../src/codepulse/session/controller.py#L131)会直接追加到断链之后。

- **复现**　`resume` 写入用户 A、含工具请求的回复 B，模拟没有工具结果就退出。恢复后追加用户 C、回复 D 并保存。内存有 A/C/D，磁盘有 A/B/C/D，再打开只剩 A。更换缓存目录后仍然如此。首次恢复的摘要还显示了已被过滤的 B。
- **修复**　回放返回完整性标记。确认没有其他写入方且档案未变化后，在首次续写前追加一次已验证前缀的恢复记录，再写新消息。保留原始日志，避免直接截断。预览也从最后完整前缀取值。验收应覆盖连续两次重开、多个工具只回了一部分结果及正常完整会话。

### A5　暂停后，已排队的自动触发仍然可以执行

[暂停操作](../../src/codepulse/automation/server.py#L208)更新任务状态，没有更换版本。[任务入口](../../src/codepulse/automation/runner.py#L20)加锁前后都检查版本，但没有校验自动任务是否仍为 active。已经派发的回调有机会在暂停后继续执行。[一次性任务收尾](../../src/codepulse/automation/runner.py#L118)还可能覆盖暂停状态。

- **复现**　`automation` 在临时数据库中创建暂停的一次性提醒，关闭通知，直接调用同版本的自动触发入口。任务和运行记录均变成 completed。这里验证了回调行为，未测量真实调度器出现该时序的频率。
- **修复**　用同一事务确认任务仍有效、版本一致且状态为 active，再登记自动执行。手动执行单独处理。结束时按原版本与状态做条件更新，避免旧任务覆盖用户后续操作。

## 二、性能问题

以下数字来自 Windows、Python 3.12.14、本地临时文件的单次复跑。磁盘缓存和同时运行的测试会影响耗时，建议优先核对操作次数和随数据量的变化。时间均为所测函数的耗时，不能直接当成完整窗口延迟。

| 编号 | 触发场景和证据 | 建议 |
|---|---|---|
| B1 | [侧栏刷新](../../src/codepulse/desktop/chat/desktop_conversations_sessions.py#L153)同步列出每个项目。[64 KiB 以下的档案](../../src/codepulse/sessions.py#L1460)在缓存缺失时同步[回放并写摘要缓存](../../src/codepulse/sessions.py#L1090)。`perf` 建 200 个单行会话，冷读 1769 ms，延迟队列为 0，后续三次为 12–15 ms。 | 给整次刷新设置耗时预算。先展示已有索引，再按项目在后台补齐小文件，合并更新列表。 |
| B2 | [检查点超过 100 个后](../../src/codepulse/filehistory.py#L214)，每次新增都[读取所有可达链节点](../../src/codepulse/checkpoint_store.py#L115)并枚举目录。单轮新增两条消息时，第 100 次读取 0 个旧节点，第 101 次读取 202 个，第 106 次读取 212 个。前后各 6 次的耗时中位数为 9.33 和 101.56 ms。[启动新轮次会等待检查点](../../src/codepulse/session/controller.py#L317)。 | 没有分叉且旧尾被新链完整覆盖时跳过消息回收。改为按增长量、分叉或空闲时间批量回收，保护正在写入的引用。 |
| B3 | [修改单条消息](../../src/codepulse/conversation.py#L485)触发[全历史替换](../../src/codepulse/session/controller.py#L198)和[同步写入](../../src/codepulse/sessions.py#L425)。`archive` 对约 300 KB 的对话改 5 次状态，文件从 300,450 增至 1,802,746 字节。大档案[跳过旧记录的逻辑](../../src/codepulse/sessions_codec.py#L487)仍会对含 model 或 provider 的行解析整个 JSON，而[正常写入](../../src/codepulse/sessions.py#L405)每行都有这两个键。本例冷回放累计解码约 210 万个 ASCII 字符。 | 为单条变更增加按消息标识定位的增量记录，定期合并。让摘要索引保存最后完整快照的位置及必要元信息。普通追加消息不触发这条全量路径。 |
| B4 | [流式 Markdown](../../src/codepulse/desktop/chat/desktop_stream.py#L277)每帧调用 [stable_cut 与 fence_tail](../../src/codepulse/stream_markdown.py#L941)，长代码块闭合前重复拆行、扫描、拼接。`md` 每 256 字符更新一次，500、1000、2000、4000 行累计中位耗时约 7、38、133、611 ms，未计入 Qt 排版。 | 缓存扫描偏移、围栏类型、缩进和末行。增量只扫描新片段与不完整行，遇到重置、闭合或最终确认再统一渲染。 |
| B5 | [后台输出增量读取](../../src/codepulse/background.py#L465)先复制整个 bytearray，再判断是否有新内容。[详情页](../../src/codepulse/desktop/shell/desktop_background_tasks.py#L1037)会重复调用。`output` 在已读完的 2 MiB 缓冲区上返回空字符串，临时内存峰值仍达 2,097,285 字节。 | 锁内先检查长度和偏移，仅复制新增区间，锁外解码并保留跨块 UTF-8 边界。 |
| B6 | [任务淘汰](../../src/codepulse/background.py#L338)只在启动时执行，[退出时](../../src/codepulse/background.py#L417)没有回收。`retention` 模拟同一会话 25 个任务先全部启动再结束，保留 25 个，超过上限 24。全局 64 MiB 已完成输出预算也依赖下一次启动。 | 结束后在释放任务锁的情况下安排一次合并清理，同时维护字节计数。 |
| B7 | [刷新全部额度](../../src/codepulse/desktop/settings/desktop_settings_web.py#L2025)按分组创建线程。[本地统计缓存](../../src/codepulse/provider_quota.py#L1588)只锁查表与写回。`quota` 用同步屏障模拟四个相同项目集合的并发冷请求，统计入口被调用四次。 | 同一项目集合共用进行中的扫描，限制刷新并发数，扫描完成后开始计算有效期。此项仅影响使用本地预算的查询。 |
| B8 | [搜索主流程](../../src/codepulse/tool/search.py#L668)先枚举并过滤文件，同时预热 Python 进程。选用原生搜索后又从[根目录遍历](../../src/codepulse/tool/search.py#L500)，前面收集的列表没有传给它。**代码路径确认，未单独计时。** | 复用前一次枚举出的候选集，或尽早选定引擎。回退引擎按需预热，避免两次遍历。 |
| B9 | [搜索时间预算](../../src/codepulse/tool/search.py#L532)只在从管道拿到一行后检查。无输出时可能一直等待，最后的 [wait 超时](../../src/codepulse/tool/search.py#L611)要等读循环退出才能执行。**时序风险，未模拟子进程卡死。** | 独立计时并在超时或取消时结束、回收本次子进程，保留已读部分并标记不完整。 |
| B10 | [侧栏预热](../../src/codepulse/desktop/chat/desktop_conversations_sessions.py#L192)把路径、会话 ID 和指纹永久加入本窗口的 seen 集合。预热失败直接跳过，清理只发生在[关闭时](../../src/codepulse/desktop/chat/desktop_conversations.py#L304)。**代码路径确认。** | 只对排队或运行中的条目去重，完成后移除。失败可延迟重试，避免临时文件占用后一直显示粗略摘要。 |
| B11 | [工具完成回调](../../src/codepulse/agent/runner_tools.py#L283)同步进入[验收](../../src/codepulse/agent/runner_phases.py#L547)。[页面检测](../../src/codepulse/ui_quality.py#L619)的两条分支可能分别[打开同一个文件](../../src/codepulse/ui_quality.py#L431)。[现有用例](../../tests/test_ui_visual_metrics.py#L575)两次耗时 44.69 和 50.86 秒。用更小的同类页面做函数分析，50.78 秒几乎全花在打开文件，正则约 3 毫秒。**慢打开的系统原因未定位**，无法推断其他机器也会这样。 | 一次验收共享一份文件样本，将磁盘读取移出事件循环，对慢读取设置等待上限和可见的降级状态。仅去掉第二次读取不能解决第一次打开就阻塞的问题。 |

## 三、其他 12 项逻辑错误

以下各项均用临时数据或独立事件序列复现。括号中为脚本参数。函数级复现说明对应输入会触发问题，不能说明真实用户触发的频率。

| 编号 | 现象与定位 | 修复及验收 |
|---|---|---|
| C1 | [保存会话](../../src/codepulse/sessions.py#L698)直接用原始消息构造缓存，把所有消息标成完整。带未完成工具请求的 A/B 保存后，缓存命中得到 A/B，换空缓存只得到 A（`resume`）。 | 写缓存也经过同一回放状态机，保留未完成结果和最后有效位置。对比缓存命中、缓存失效、后续补结果三条路径。 |
| C2 | [内存摘要更新](../../src/codepulse/sessions.py#L1191)在没有新指纹时保留旧磁盘指纹。[实时列表](../../src/codepulse/sessions.py#L1288)临时显示两条消息，再撤去 live 参数，仍返回两条和未落盘的预览，磁盘实际只有一条（`usage`）。 | 实时和磁盘摘要分开缓存，或更新无指纹摘要时清除旧指纹。 |
| C3 | [会话改名](../../src/codepulse/sessions.py#L285)写 metadata.json，[用量页读标题](../../src/codepulse/usage_stats.py#L389)和[扫描指纹](../../src/codepulse/usage_stats.py#L495)却使用 title.json。改名后用量页仍显示 ID，扫描返回 changed=False（`usage`）。 | 共用标题读取函数，把 metadata.json 纳入指纹，保留兼容旧文件的回退。 |
| C4 | [统计扫描](../../src/codepulse/usage_stats.py#L562)跳过缺失用量和零用量的成功响应，但保留错误请求。两个成功响应只有一个带用量时，统计只算一次，进而影响[模型成功率](../../src/codepulse/usage_stats.py#L1110)（`usage`）。 | 请求计数独立于 token 是否可用。缺数据标记为未知，避免把未知费用当成零或重复叠加旁挂总量。 |
| C5 | [按提供商统计](../../src/codepulse/usage_stats.py#L276)接受 Iterable 却遍历两次，一次性迭代器第二次为空。同一事件传列表得到 1 次请求，传迭代器得到 0（`quota`）。 | 一次遍历同时累计 token 和请求数，针对生成器补测试。 |
| C6 | [旧版会话](../../src/codepulse/sessions.py#L951)解析出的用量被[公共加载入口](../../src/codepulse/sessions.py#L894)覆盖。没有 usage.json 时，原有 (100,10,20,0) 变成全零（`legacy`）。 | 仅使用有效的旁挂数据覆盖。迁移到 JSONL 时一并保存旧统计。 |
| C7 | [流式批量合并](../../src/codepulse/desktop/chat/desktop_stream.py#L575)只登记新建合并对象的身份。合并 a、b 后重投原 a，输出从 ab 变为 aba，违反[按投递对象去重](../../src/codepulse/stream_contract.py#L80)的约定（`stream`）。 | 批次提交时登记每个原事件，测试同一对象重复投递和不同对象内容相同两种情况。 |
| C8 | [进程退出适配](../../src/codepulse/stream/adapt.py#L134)仅产生 tool.update。没有先发输出增量且没有同 ID 块时，[更新被丢弃](../../src/codepulse/stream_contract.py#L161)，退出码 1 和错误正文都不显示（`stream`）。 | 无已有块时先创建再结束。测试静默成功、只在退出带 stderr、正常分段输出。 |
| C9 | [结束后的文本被拦截](../../src/codepulse/stream_contract.py#L133)，但 [tool.start](../../src/codepulse/stream_contract.py#L154) 仍可追加运行中工具块。取消后追加迟到的工具事件得到 cancelled 和 in_progress 并存（`stream`）。 | 给同轮新工具事件加终态检查，明确区分下一轮起始与迟到通知。 |
| C10 | [Python 路径匹配](../../src/codepulse/tool/search.py#L62)中 `*.py` 只命中根目录，[原生搜索](../../src/codepulse/tool/search.py#L494)还匹配 level/file.py。候选文件达到 [500 个](../../src/codepulse/tool/search.py#L460)或触及扫描预算时可切换引擎（`search`）。 | 原生返回结果再按相同相对路径规则校验，覆盖根目录、嵌套和递归通配符。 |
| C11 | [原生搜索](../../src/codepulse/tool/search.py#L486)跳过整个大于 256 KiB 的文件。[Python 路径](../../src/codepulse/tool/search.py#L799)搜索前 256 KiB 并提示截断。关键字在超限文件开头时，前者返回未找到且 truncated=False（`search`）。 | 两种引擎统一读取上限和截断语义。超限文件至少应明确提示漏扫，优先补搜前缀。 |
| C12 | [Python](../../src/codepulse/tool/search.py#L805) 和 [原生路径](../../src/codepulse/tool/search.py#L582) 把合法 UTF-8 文本中本来就有的 U+FFFD 当成解码错误。含此字符的测试文件无法命中同一行的 needle（`search`）。 | 依据真实的解码异常或原生结果的字节字段判定编码失败，用含 U+FFFD 的合法文件和非法字节文件分别验证。 |

## 四、验证范围与复跑

本次按代码路径检查了会话、文件历史、桌面聊天、后台任务、定时任务、搜索、用量及额度刷新。Ruff 覆盖 src 下的 Python 源码。未逐行人工检查整个仓库，也没有跑完所有桌面、慢速、浏览器和环境敏感用例。未连接外部模型或额度服务做真实负载测试。

- 项目配置下的 Ruff 检查通过。快速组 3,435 项通过、6 项跳过、1 条警告。另选 5 个文件的桌面用例，238 项通过。两组筛选条件互斥，合计 3,673 项通过。单独复跑的慢用例没有重复计数。
- [probes.py](probes.py) 输出实际观察值，全部工作文件由脚本在临时目录生成。脚本使用部分内部函数，旨在复查这一版实现。运行成功表示完成观察，并不表示问题已修复。`files` 预期会出现一次损坏索引的日志。原生搜索对照需要本机能找到 rg。
- 对现存数据有疑虑时，先在应用关闭后保留会话目录副本，尤其是 `file-history` 和 `conversation.jsonl`。遇到损坏索引应先保留原件再尝试恢复。报告没有检查或判断个人会话是否已受影响。

在项目根目录的 PowerShell 中执行以下命令。第一条只跑优先项，第二条跑全部复现。

```powershell
.venv\Scripts\python.exe docs/performance-review-2026-12-20/probes.py files resume automation
.venv\Scripts\python.exe docs/performance-review-2026-12-20/probes.py
.venv\Scripts\ruff.exe check src
$env:QT_QPA_PLATFORM = "offscreen"
.venv\Scripts\python.exe -m pytest -q -m "not slow and not browser and not desktop and not env_sensitive" --durations=10
.venv\Scripts\python.exe -m pytest -q tests/test_desktop_stream_animation.py tests/test_desktop_background_tasks.py tests/test_sidebar_refresh.py tests/test_desktop_automation.py tests/test_quota_plugin.py -m "desktop and not slow and not env_sensitive and not browser"
```

复测可运行[复现脚本](probes.py)和[新增回归测试](../../tests/test_performance_review.py)。
