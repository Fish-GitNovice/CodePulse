# 桌面启动与会话恢复性能

2026-11-05 的两项改动：把"一次装载几百条消息"的排版开销降下来，把启动时那条
导入链上的重依赖挪走。两份都能用仓库里的脚本复现，数字是同时段对照，不是拿
不同时间的两次运行相比。

对比 `session-cold-open-performance.md`（那份讲的是历史会话首次打开时**创建哪些
控件**），这份讲的是**控件已经要建时，每个控件有多贵**，以及**窗口起来之前
Python 要导入多少东西**。

## 怎么测

```bash
.venv/Scripts/python.exe scripts/bench_desktop.py            # 现行
.venv/Scripts/python.exe scripts/bench_desktop.py --no-hold  # 对照：关掉批量挂起
.venv/Scripts/python.exe scripts/snapshot_chat.py 输出目录    # 浅色/深色/长会话三张聊天区截图 + md5
```

两个脚本都跑在 `QT_QPA_PLATFORM=offscreen`、`CODEPULSE_HOME` 指到临时目录、模型
用假 provider，不读也不写真实的 `~/.codepulse`。`restore_300` 是一次性装 300 条
消息（走真实的 `restore_batch` 路径），`import_ui` 是 `import codepulse.desktop_glass`
的墙钟时间。

这台机器的单次测量抖得很厉害（同一脚本连续跑，`restore_300` 能在 5.2 s 到 10.4 s
之间跳），所以下面一律用**同一时段交替跑**的中位数，而不是拿早上和下午的两次
单独结果对比。

## 一、会话恢复：批量期间挂起排版控制器

### 现象

给 30 条消息打点，拿到两个很不对数的比例：

| 调用 | 次数 | 真正需要生效 |
| --- | ---: | ---: |
| `TypographyController._style` | 3150 | 0 |
| `TypographyController._font` | 7680 | 30 |

滚动区挂着一个 `QApplication` 级的事件过滤器（`desktop_scaling.TypographyController`），
它在 `FontChange` / `PaletteChange` / `DynamicPropertyChange` 上逐个控件重算字号与
样式表。而每条消息构造时会下发一次 6 KB 的 `glass.surface.STYLE`，一次下发级联出
约 750 个事件（FontChange 203 / PaletteChange 162 / DynamicPropertyChange 119），
全部走进 Python 过滤器——绝大多数算完的值和原来一样。

### 改动

1. `desktop_scaling.py`：`TypographyController` 增加 `hold()` / `release()` /
   `refresh_subtree()`，外加模块级 `controller()` 取当前实例。挂起期间过滤器直接
   返回，收尾时对整棵子树补一遍（样式、字号、固定高度）。
2. `desktop_chat.ChatTranscript.restore_batch`：最外层 `hold`，收尾**先 release 再
   show + relayout**。顺序反了会按未缩放的字体量高度，白算一次布局。
3. `desktop_chat.ChatMessage._sync_body_stylesheet()`：正文样式表字符串没变就不下发
   （原来构造与 `apply_appearance` 会连设两遍同样的 QSS）。

### 结果（同时段交替，各 3 次）

| 指标 | 对照（--no-hold） | 现行 | 变化 |
| --- | ---: | ---: | ---: |
| `restore_300` 中位 | 8,923 ms | 6,379 ms | **-28.5%** |
| 单条消息 | 29.7 ms | 21.3 ms | -28% |

### 等价性

- `snapshot_chat.py` 用 `SNAP_NO_HOLD=1` 跑对照组：浅色 / 长会话 / 深色三张聊天区
  截图 md5 与现行完全一致（`5e3c318f…` / `c5ff23d1…` / `1a68d59c…`）。
- 同一进程内交替构造两种模式再比对整窗截图：**0 像素差异**。
- `tests/test_typography_batch_hold.py`（3 例）：挂起期内的字号延迟生效、嵌套幂等、
  release 后子树被补齐。

> 截图 md5 只在同一次运行内可比：消息行的时间戳取的是 `datetime.now()`，跨分钟跑
> 必然不同（实测差异恰好是那三处时间文本，各约 150 像素）。要比像素就在同一个
> 进程里比，或者把 `message_clock` 钉死。

## 二、启动：拆掉导入链上的重依赖

### 现象

`import codepulse.desktop_glass` 要 1.0–2.1 s。用 `sys.addaudithook` 抓首次导入栈，
重依赖分别是这么进来的：

| 重依赖 | 首次导入位置 | 大致耗时 |
| --- | --- | ---: |
| `codepulse.agent`（整个包） | `desktop_chat` 为拿一个 `ToolPhase` 枚举 | 1.68 s |
| `httpx` | `tool/install_skill.py` → `skills/install.py`；`tool/web.py` | 0.36 s |
| `jsonschema` | `tool/__init__.py`、`llm/tools.py`、`automation/specs.py` | 0.30 s |
| `PIL` | `tool/deliver.py` / `verification.py` 为拿一个 `_background()` | ~0.15 s |

### 改动

1. **事件叶子类型搬出包**：新建 `codepulse/agent_events.py` 放 `ToolPhase` / `ToolEvent`
   （零重依赖，`ToolEvent.result` 用 `TYPE_CHECKING` 前向引用）。`agent/events.py`
   与 `agent/__init__.py` 原样再导出，`from ..agent import ToolPhase` 的历史写法不受
   影响。`desktop_chat` / `desktop_conversations` / `task/manager` 改从新模块取——
   界面层不再为了一个枚举把整个 Agent 运行时（含 llm、permission、tool、hook）拖进来。
   实测 `import codepulse.desktop_chat` 2.33 s → 0.6 s。
2. **jsonschema 改成用到才导入**：`tool/__init__.py` 的 `_validation()` 与
   `llm/tools.py` 的 `_validator_args()` 都是首次校验时才 import；`automation/specs.py`
   在 `validate()` 里导入。注册中心启动期只登记 schema，一次都不校验。
3. **生图 / 生视频的网络栈延迟**：`tool/generate_image.py`、`tool/generate_video.py`
   把 `image_generation` / `comfyui_video` 的导入挪进 `_execute()`。这两个工具在启动
   时只是登记进清单。
4. **工具模块改成惰性属性**：`tool/__init__.py` 用 PEP 562 的模块级 `__getattr__`，
   把 `InstallSkillTool` / `ReadImage` / `ReadDocumentImage` / `ValidateFile` /
   `GenerateImage` / `GenerateVideo` / `WebSearch` / `WebFetch` / `GetWeather` /
   `Browser*` / `Schedule*` / `ReviewUI` 都改成第一次取用时才导入。`from codepulse.tool
   import InstallSkillTool` 照旧可用，`new_default_registry()` 里显式局部导入。
5. **`_background()` 抽成 `tool/background.py`**：`deliver` / `verification` 原本
   `from .documents import _background`，为一个十行的协程助手把 Pillow 和整条文档
   图像栈拉起来。
6. `desktop_glass` 不再在模块顶层导入 `InstallSkillTool`（它在启网络栈），改为用到
   时的局部导入。

### 结果

| 指标 | 改动前 | 改动后 |
| --- | ---: | ---: |
| `import codepulse.desktop_glass` | 1.0–2.1 s | 0.83–1.08 s |
| `import codepulse.desktop_chat` | 2.33 s | 0.60 s |
| `import codepulse.tool` | 0.66 s | 0.37 s |
| 启动时是否加载 httpx / jsonschema / PIL | 全部加载 | 全部不加载 |

校验：`ruff check` 通过；`test_tool.py` / `test_tool_loading.py` / `test_web_tools.py` /
`test_tools_settings.py` 共 119 例通过；`new_default_registry()` 仍构造出 26 个工具
（惰性模块在那一刻按需加载，之后常驻）。

## 三、评估过但没做：整套 QSS 上提到内容区

每条消息现在各自下发 6 KB 的 `glass.surface.STYLE`（其实是整个应用样式表）。把它
提到 `ChatTranscript.content` 一层、让消息行继承，看起来是笔大节省，实测却只有：

| 模式 | 单条消息 |
| --- | ---: |
| 每行持有（现状） | 18.03 ms |
| 内容区持有 | 17.45 ms |

**3.2%**，不是 25%。原因很清楚：这个收益和第一节的挂起优化**不叠加**——行级 QSS
真正贵的地方是"引发级联事件 × 逐事件重算字号"，挂起之后这笔开销已经没了，剩下的
只是字符串解析，每条 0.6 ms。

代价却不小：`refresh_widgets()` 把 `_codepulseDeferredTheme` 当遍历边界，还会把窗口
模板注入边界的直接子控件（`_codepulseScopeStyle`），上提之后要把这套注入语义一起
改，主题切换路径全部受影响。**3% 换这个风险不划算，已回退**。同进程 A/B 验证过
上提版与逐行版渲染 0 像素差异，所以如果哪天行内控件更多、单条成本上去了，这条路
仍然可用，只是现在不该走。

`desktop_theme.refresh_widgets()` 里保留了一行防御：若某个 `_codepulseDeferredTheme`
边界自己也持有样式模板，就随主题重算它自己（而不是跳过）。现在的代码没有这样的
边界，但改动成本为零，能防住将来。

## 四、更正：那 0.6 ms 是错的，行级 QSS 的贵在于「下得太晚」

第三节末尾写的"剩下的只是字符串解析，每条 0.6 ms"是错的。按"子控件是否已经各自
带样式"分开量，同一份 6 KB 的 `glass.surface.STYLE`：

| 落样式的对象 | 单次 |
| --- | ---: |
| 还没有子控件的空行 | **0.15 ms** |
| 已经有 9 个纯 QWidget 子控件的行 | 0.32 ms |
| 已经建好的 `ChatMessage` 行（9 个子控件各自带 QSS） | **3.9 ms** |

差别不在样式表多大，而在**整树重解析**：`apply_appearance` 在构造之后才写行级
STYLE，此时每个子控件都已经带了自己的样式表，父级这一写就要把它们全部重新
polish 一遍。第三节的上提实验只快 3%，也是同一个原因——开销没消失，只是挪到了
子控件创建时。

正确做法是**把行级 STYLE 赶在子控件之前落下**：`ChatMessage.__init__` 接受
`appearance`，`super().__init__()` 之后立刻写一次并记下外观指纹；随后的
`apply_appearance` 靠指纹跳过第二次写入（换主题时指纹变化，照常重写）。

实测（`scripts/bench_desktop.py`，同机交替跑当前版本与 `git worktree` 里的
基线版本，各 3–6 次取中位数。单次前后对比会吃到机器漂移：同一天不同时段同一份
基线代码能差 10%，所以这里只认交替测量的数）：

| 指标 | 改前（基线代码） | 改后（当前代码） |
| --- | ---: | ---: |
| `restore_300_ms`（300 条整档恢复） | 5,306 ms（5,109–6,054） | **4,447 ms（4,147–4,864，−16%）** |
| 单条消息 | 18.0 ms | **13.8 ms** |

渲染等价性：同进程 A/B 逐像素比对 1280×820 全窗，唯一差异是文本光标闪烁相位的
20 个像素。守卫本身由 `tests/test_chat_row_stylesheet_once.py` 两条用例锁住
（每条消息只写一次；换主题必须重写且切回后字节一致）。

剩下的 13.8 ms/条是分布式成本（9 个子控件的创建、各自的 QSS、事件过滤器链），
单点关闭任何一项都在噪声内。要再上一个台阶得做行虚拟化（复用控件），那是架构
改动，不是这条路。

## 五、离屏页的整档重放：编辑重试 fork 从 7 s 到"点击不阻塞"

`SessionRuns._accept_background_prompt` 在编辑一条消息、所属会话又在后台跑时，
会 fork 出一个新会话并重建它的离屏页。原实现：

```python
page.transcript.clear()
for _ in view._iter_prepare_history(0, transcript=page.transcript,
                                    conversation=controller.conversation, fill_viewport=False):
    pass
```

`start=0` + `fill_viewport=False` = 把整段历史同步重放。300 条全在 GUI 线程里，
而这一页是离屏的，用户看不到任何进度——只是整个窗口不动了。

现实现：`ConversationView.replay_tail_page()` 只建尾部窗口，再交给
`fill_viewport` 铺满视口。下表的"整档"与"尾部"是**同一份 300 条历史**、同一台
机器交替跑的：

| 口径 | 300 条历史 | 建成行数 |
| --- | ---: | ---: |
| 整档重放（基线代码） | 7.21 s | 300 |
| 整档重放（当前代码，同一旧路径） | 5.67 s | 300 |
| 尾部窗口 48 记录 | 0.89 s | 48 |
| 尾部窗口 12 记录 + 铺满视口（现用） | **0.28 s** | 12 |

为什么可以只建尾部：`history_start` + `earlier_count` 与"打开会话"是同一套分页
口径，`_activate_page` 拿 `cached.history_start` 就能继续往前翻；`fill_viewport`
保证页面不短于视口——否则离屏页会因为不可见而永远等不到"翻页补白"。

构建配方照抄 `_start_staged_restore`：`_size_initial_page`（先按最终聊天栏定尺寸，
否则 `fill_viewport` 是在一条窄条上判断"够不够高"）+ `setUpdatesEnabled(False)`
+ `_restore_depth=1` 建完、`restore_batch()` 一次性结算。`scripts/bench_desktop.py`
新增 `fork_replay_300_ms` / `fork_replay_rows` 两个指标把这条路径钉住。

### 从 0.28 s 再到 0.1 ms：构建本身也分片

0.28 s 是"一次首屏"的成本，但它**一次性**占着 GUI 线程：点"编辑并重试"那一帧
要等 265 ms 才返回。构建现在走 6 ms 分片（`begin_tail_page` + `_tail_timer`）：

| 口径 | 点击那一帧的阻塞 | 总构建 |
| --- | ---: | ---: |
| 一次跑完 | 265 ms | 265 ms |
| 6 ms 分片（现用） | **0.1 ms** | 265 ms（13 片，单片中位 19.6 ms） |

每片之所以是 20 ms 而不是 6 ms：单片成本下限就是**一行**（实测 20 ms/行，
空页 0.5 ms），预算到点时当前这一行必须建完。

分片带来两个必须处理的约束，都是实测踩出来的：

1. **分片期间不能往页里画东西**。`_iter_build_conversation` 每轮扩页都
   `transcript.clear()` 重建，抢着追加的新 turn 行会被下一片抹掉。所以
   `_accept_background_prompt` 把"画用户消息 + assistant 占位 + 启动 turn"
   整段挂到 `begin_tail_page(on_ready=...)` 上。构建**异常中止也要回调**——
   页面不完整不要紧（事件仍会进 `run.pending`），丢用户的提交才是事故。
2. **首屏会把刚提交的记录吞进去**。分片期间 turn 已开始往
   `conversation.history` 追加记录，`fill_viewport` 看到更长的历史就会把它们
   建进首屏，随后 `on_ready` 又画一遍 → 重复。`_iter_prepare_history` 因此新增
   `end_index`，把页面钉在提交那一刻的快照上。

页面在可见之前必须补齐（`_settle_tail_restore`，由 `_activate_page(cached=...)`
调用），否则读者会看着页面自下往上长。`scripts/bench_desktop.py` 的
`fork_click_ms` 钉住"点击那一帧"，`fork_replay_300_ms` 钉住总构建——
两个都要看，只测总数会漏掉"总量没变但阻塞位置变了"。

## 六、翻页进度态：只在真的慢的时候出现

`prepend_page` 55 ms/页的顿挫在"往上翻"时可见，前面几秒的分片构建却没有任何
反馈。原报告建议给一个进度态，实现放在浮动条上而不是行布局里：

- `_load_earlier_messages` 起一个 300 ms 的延迟定时器，到点仍在翻页才提示
  "正在加载更早的消息…"，快速翻页不闪；
- 提示是 `StatusToast`（绝对定位、不进 `rows`），因此不改行序、不影响阅读锚点，
  也不需要为它改任何 `messages` 索引计算。

## 七、上下文快满时：每轮那几毫秒花在哪

"快满窗"是这台机器上最容易卡的时刻，原因不是某处写得慢，而是**压缩只在此时发生**，
它会把历史整体换掉，从而让所有"按历史算"的缓存同时失效。2026-11-15 用
`scripts/bench_context_full_turn.py` 在一份 165K tokens / 296 条记录的合成会话上把
每一条都量了一遍（`QT_QPA_PLATFORM=offscreen`、`CODEPULSE_HOME` 指到临时目录）：

| 路径 | 修前 | 修后 | 说明 |
| --- | ---: | ---: | --- |
| 压缩后第一帧读用量（上下文环 + 状态栏） | 全历史重扫 | **0.2 ms** | `replace_messages` 就地称好，见下 |
| 侧栏刷新（150 工作区档案） | 52.3 ms | **12.3 ms** | 其中 35 ms 是 `Path.resolve()` 系统调用 |
| 每轮记账（`remember_current_state` + 时间戳） | 0.4 ms | 0.4 ms | 本来就只按行算 |
| 正文流式帧（近满窗、下方跟随） | 0.02 ms 中位 | 0.02 ms 中位 | 帧批处理早已把它压平 |
| 工具回执落屏（30 KB × 8） | 20~45 ms/条 | 未改 | 见"没有做的事" |
| 冷开首屏（尾部窗口 + 铺满视口） | ~0.4 s | 未改 | 已 6 ms 分片，见第五节 |

两笔改动：

1. **历史替换就地称好单位数**（`conversation.replace_messages`）。换历史会把
   `_units` 增量缓存作废，于是下一次 `estimate_tokens()`（压缩刚结束时上下文环
   在 GUI 线程上那一次）要重扫全历史。压缩本身跑在 worker 线程上、本来就要
   deepcopy 一遍，顺手称一遍不额外引入停顿，却把这次扫描从绘制路径上摘掉了。
2. **项目路径解析记忆化**（`session.projects.resolved_path`）。侧栏每刷一次要为
   每一行问一次项目名与置顶键，每次都走 `Path.resolve()`（Windows 上是
   `GetFinalPathNameByHandle`）。按绝对路径字符串记忆后，刷新成本不再随
   「工作区数 × 会话数」增长。

没有做的事，以及为什么：

- **工具回执 20~45 ms/条**：成本在 Qt 对 30 KB 正文的排版与卡片控件构造上，不在
  Python 侧；要砍必须改交互（比如回执默认只渲前 12 K 字 + "查看全文"），
  属于产品决定，不顺手改。
- **收尾那一行的构造 ~30 ms**（`ChatMessage.__init__` 建 8 个子控件 + 样式表）：
  结构性的，和上下文长度无关，属于控件预算而非重复计算。
- **冷开首屏 ~0.4 s**：已经是 6 ms 分片，界面不僵；再省要动"首屏建多少条"的口径。

复现（改前后对照用同一脚本，`--strict` 超预算退非零）：

```bash
.venv/Scripts/python.exe scripts/bench_context_full_turn.py --output output/context-full.json
.venv/Scripts/python.exe scripts/bench_context_full_turn.py --tokens 175000 --strict
```

回归钉在 `tests/test_context_full_performance.py`：历史替换后读用量不得再调
`_message_units`；追加仍按增量累加；上下文环读表不扫历史；15 次项目名查询最多
一次 `resolve()`。

## 遗留

- **`window_build` 0.84–1.13 s** 还没拆。它和 `import_ui` 是两笔：导入完了之后构造
  主窗口还要一秒。下一步该对 `SilverDesktopApp.__init__` 做一次 cProfile，看是控件
  数量、图标渲染还是首屏布局。
- **全量测试 6142 例**，光收集 39 s，全量跑 7 分钟以上。日常回归应该有分层入口
  （smoke / full），不然没人会跑。
- **既有红用例**：`test_desktop_glass.py` 里 `test_the_default_reading_face_is_shared_by_ui_and_chat`
  （`font_weight()` 是 500，断言写 400）与 `test_activity_waits_for_real_permission_then_shows_denial`
  （活动状态停在 `requested`，断言要 `waiting`）在本次改动之前就是红的，与上面两项无关。
