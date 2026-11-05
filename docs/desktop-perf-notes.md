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

## 遗留

- **`window_build` 0.84–1.13 s** 还没拆。它和 `import_ui` 是两笔：导入完了之后构造
  主窗口还要一秒。下一步该对 `SilverDesktopApp.__init__` 做一次 cProfile，看是控件
  数量、图标渲染还是首屏布局。
- **全量测试 6142 例**，光收集 39 s，全量跑 7 分钟以上。日常回归应该有分层入口
  （smoke / full），不然没人会跑。
- **既有红用例**：`test_desktop_glass.py` 里 `test_the_default_reading_face_is_shared_by_ui_and_chat`
  （`font_weight()` 是 500，断言写 400）与 `test_activity_waits_for_real_permission_then_shows_denial`
  （活动状态停在 `requested`，断言要 `waiting`）在本次改动之前就是红的，与上面两项无关。
