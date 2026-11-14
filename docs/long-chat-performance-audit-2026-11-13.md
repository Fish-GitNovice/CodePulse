# 长对话下的帧率下降：定位与优化方案（2026-11-13）

现象：右侧内嵌 Three.js 画布的旋转/拖动明显掉帧，同时聊天区上下滚动不流畅；会话越长越明显。

结论先说：**不是 GPU 或 WebGL 本身的问题，也不是单帧绘制随消息数线性变差。** 主线程上有三笔互相叠加的工作在抢同一帧预算：

1. 一次「整窗重绘」在本机离屏软件栅格化下就是 24–43 ms（p95 40–77 ms），已经吃掉 1–3 帧；
2. 这笔重绘被**每发布一帧壁纸**触发（`window.update()`），而指针拖动只把发布降到 20 fps、并不冻结；
3. 会话变长后，**重排、历史分页、控件树遍历**这些事件级路径全都变成 O(消息数)，一有滚动/分页就开始连续占用主线程。

下面按「证据 → 触发条件 → 影响面」拆开，再给可落地的改法和验收口径。

## 一、测量口径与脚本

新增两个探针（都在离屏平台、隔离配置、不调用模型）：

```bash
PYTHONPATH=scripts .venv/Scripts/python.exe scripts/bench_long_chat_repaint.py \
    --counts 4,16,48 --frames 10 --output output/perf/long-chat-repaint.json
PYTHONPATH=scripts .venv/Scripts/python.exe scripts/bench_live_surface_contention.py \
    --count 8 --seconds 1.2 --output output/perf/live-surface.json
```

- `bench_long_chat_repaint.py`：按真实 `start_message/append` 路径灌 N 条富文本（代码块 + 表格），分别测**同步整窗 render**、`update()` 过事件循环、真实滚动步进、以及 `gc.collect(2)`。
- `bench_live_surface_contention.py`：在面板里放一个每 16 ms `update()` 的子控件（模拟旋转中的画布），统计实际进入 `paintEvent` 的帧率；`publish_hz` 用来模拟 `WallpaperMotion._composed` 的 `window.update()`。

口径限制（必须一起读）：这是**离屏平台上的主线程耗时**，比真实 GPU 合成慢，不能当作显示器帧率；绝对值只能前后自比，不能跨机器比较。

### 实测

| 消息数 | 控件数 | 同步整窗 render 中位 / p95 | `update()` 过事件循环 中位 | 滚动步进 中位 / p95 | `gc.collect(2)` |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 4 | 873 | 33.6 / 46.5 ms | 20.4 ms | 16.7 / 105.4 ms | 203.8 ms |
| 16 | 1 341 | 36.2 / 71.0 ms | 45.6 ms | 12.5 / 20.8 ms | 183.0 ms |
| 48 | 2 589 | 24.0 / 40.2 ms | 25.1 ms | 7.6 / 16.6 ms | 97.7 ms |

两点必须如实说明：

- **整窗重绘成本不随消息数线性增长**（33.6 → 36.2 → 24.0 属于噪声量级）。所以「越长越卡」不是"每帧多画了几百条消息"。
- **滚动步进也没有随消息数变差**。离屏软件栅格化把差异淹掉了；真正的线性成本在下面第二节的事件级路径上。

动画抢帧这条是清楚的：

| 场景（8 条消息） | 画布实测帧率 |
| --- | ---: |
| 窗口不重绘 | 58.8 fps |
| 同时以 20 Hz 整窗重绘（= 壁纸发布节奏） | 52.3 fps |
| 同时以 30 Hz 整窗重绘 | 51.8 fps |

也就是说：只要主线程上还有一个 20–30 Hz 的整窗重绘，画布就掉 ~11% 的帧；会话越长、屏上内容越重，这 20 Hz 的每一帧越贵，掉得越多。

## 二、根因

### 根因 1：壁纸帧 = 整窗重绘，而拖动不冻结发布（画布掉帧的直接来源）

`desktop_wallpaper_motion.py:341-371` 的 `_composed()` 每发布一帧做四件事：换 `_background_pixmap`、`window.update()`（362 行）、`_refresh_background_surfaces()`、`composer.update()`。

`desktop_glass.py:1430-1441` 的 `_refresh_background_surfaces()` 还会对聊天视口 `invalidate_ground()`，于是 `desktop_chat.py:3565` 的 `TranscriptViewport.ground()` 必须重建一张**整视口大小的 QPixmap**（`paint_panel_surface` + 舞台底 + 壁纸采样）。

而发布节奏只被两类输入压制：

- `_scrolling()`（289 行）只认「滚轮」和「滚动条被按住」，**不认内嵌浏览器里的指针拖动**；
- `note_input()`（298 行）对带按键的 MouseMove 只是把间隔抬到 `MOTION_INTERVAL_BUSY_MS = 50`，即从 24 fps 降到 **20 fps，仍然在重绘**。

触发条件：把鼠标按在右侧 3D 画布上拖动，或画布开着「自动旋转」。此时 GUI 线程上同时有 Chromium 的出帧和 20 Hz 的整窗重绘 + 整视口 ground 重建。

影响面：所有共享这个窗口的动画——画布旋转/拖动、壁纸自身、输入框光标、滚动缓动。

> 注意：截图里右上角的月亮图标还在，说明 `sync_wallpaper_effects()` 的"动态壁纸开启时隐藏主题切换"没有生效，即 **`_wallpaper_effects_active` 为 False**。所以这一条大概率不是你现在这台机器的主因，但它是最容易被误判的一条——先确认主题，再决定是否动它。

### 根因 2：滚动路径上每帧都要重画"底"（静态壁纸/纯色档的实际主因）

纯色或静态壁纸档下 `_local_backdrop` 为 False（`desktop_chat.py:3909` 只在 `local` 时给视口 `WA_OpaquePaintEvent`），聊天视口本身是透明的。于是**每一次滚动**，被暴露出来的那一条都要从下往上重画：主面板玻璃表面（`paint_panel_surface`，含壁纸采样）→ 舞台底板与阅读栏薄纱（`TranscriptStage.paint_ground` → `desktop_scrim.paint_reading_lane`，一条整宽线性渐变）→ 输入卡辉光（`paint_composer_glow`）→ 最后才是消息。

`_scroll_changed()`（3728 行）每次滚动还会做三件事：清 `_reading_position`、`_sync_visible_appearance()`（对可见消息逐个比签名）、`_update_edge_fade()`（重算 `solid`/`local`、可能 `setAttribute` 并 `update()` 视口）。

实测滚动步进 7.6–16.7 ms 中位、p95 到 105 ms，**单帧就已经吃掉一半以上预算**，这就是"滚动不流畅"。

### 根因 3：会话变长后，事件级路径变成 O(消息数)

这是"越长越卡"的真正来源，四条叠加：

1. **历史分页链**。滚到会话顶部附近时 `_check_earlier_history()` 触发分页，`_advance_earlier_restore()`（`desktop_conversations.py:1560`）每 8 ms 跑一次、每次 6 ms 预算，把一整页消息造出来；页内每条消息的构造成本按 `docs/desktop-perf-notes.md` 实测是 **21.3 ms/条**，一页 40 条 ≈ 850 ms 的主线程工作。插入时 `prepend_history()`（`desktop_chat.py:4285`）末尾调 `self._relayout_rows()`，`changed=None` 会走**全部行**：每行一次 `row_layout.activate()` + `column_layout.activate()` + `_fit_body()` + `updateGeometry()`；结尾还 `navigationChanged.emit()` → `refresh()` 再遍历一遍用户消息。历史越长，这一页越贵，而且用户还在往上滚时它会连续触发。
2. **布局约束放大**。`self.rows.setSizeConstraint(SetMinAndMaxSize)`（3713 行）：任何一行 `updateGeometry()` 都会让 QVBoxLayout 重算**所有行**的 min/max，进而 `content.resize()` → 滚动范围变化 → `rangeChanged` → `_schedule_scroll`。行数越多，单次几何变更的附带代价越大。
3. **阅读锚点从 0 扫**。`_reading_anchor()`（4011 行）从 `self.messages[0]` 开始逐个 `mapTo` 直到第一个可见行，且 `_scroll_changed` 每次滚动都把 `_reading_position` 清空——滚动后只要发生一次重排（拖侧栏、窗口缩放、分页插入），就是一次 O(N) 父链遍历。`_visible_messages()`（3786 行）已经改成二分，锚点这条还留在旧写法上。
4. **整代 GC**。消息数与每条消息的子控件、`QTextDocument`、代码卡片缓存一起涨：48 条时 2 589 个控件、93 k 个 GC 跟踪对象，一次 `gc.collect(2)` 实测 **98–204 ms**。这类停顿不挑时机，正好会落在动画或滚动中间，表现就是"偶发但很明显的卡一下"。

## 三、优化方案（按收益/风险排序）

**P0-1｜拖动与实时画面期间，壁纸发布完全冻结**
`desktop_wallpaper_motion.py`：`note_input()` 对 `MouseMove && buttons != NoButton` 记一个 `_drag_clock`，`_scrolling()` 把它和 `WHEEL_FREEZE_MS` 同等对待；松手后 150 ms 恢复。另外在 `_frame()` 里加一条：`live_media_rects(window)` 非空（内嵌浏览器可见）时把发布率降到 ≤5 fps。
收益：画布交互期间主线程不再有 20 Hz 整窗重绘。验证指标见下。

**P0-2｜壁纸帧不要整窗重绘，也不要重建 ground**
`_composed()` 的 `window.update()` 换成只 update 背景层与需要壁纸的面板（`BACKGROUND_SURFACES` + 舞台），不碰消息子树；`TranscriptViewport._signature()`（3553 行）把 `_background_pixmap.cacheKey()` 拆出去——壁纸层逐帧贴，结构层（玻璃、薄纱、辉光）长期缓存，ground 不再因换帧而重建。

**P1-1｜消息列表窗口化**
只保留视口 ±1 屏的消息为活控件，其余 `hide()` 并保留 `setFixedHeight` 占位。滚动/重排时按需 attach/detach。
收益：控件数从 2 589（48 条）压到常量级 ~900，把 `findChildren`、`refresh_widgets`、`_relayout_rows`、锚点扫描全部从 O(N) 降到 O(视口)。
风险：`_visible_messages()` 的 bisect 依赖 `y()` 单调，窗口化后必须用占位高度维持；验收要断言滚动范围与阅读位置不变。

**P1-2｜去掉 `SetMinAndMaxSize`**
改 `SetDefaultConstraint`，由 `ChatTranscript` 在 `_relayout_rows()` 收尾时 `content.setFixedHeight(total)`；插入/删除做增量。单行几何变更不再引发 N 行 min/max 重算与滚动范围抖动。

**P1-3｜锚点走二分**
`_reading_anchor()` 复用 `_visible_messages()` 的 bisect 起点；`_scroll_changed` 不再无条件清空 `_reading_position`，改为"滚动后按新值失效一次但保留 widget 引用"。

**P2-1｜分页收窄**
`prepend_history()` 末尾改 `_relayout_rows(changed=incoming)`；`navigationChanged` 只在用户消息数变化时发；分页预算改成"一帧 ≤4 ms，且当前有滚轮/拖动时暂停"，避免和滚动抢帧。

**P2-2｜GC 治理**
启动完成后对常驻对象图 `gc.freeze()`，或把 gen2 阈值抬到万级（`gc.set_threshold(50_000, 50, 50)`）；用 `gc.callbacks` 记录每次 gen2 的耗时，确认动画期间不再触发。

**P3｜预览标签页**
每个标签页各建一个 `QWebEngineProfile`（`desktop_workspace_browser.py:116-127`、`277-283`，内存模式），多标签常驻就是多份缓存与渲染上下文；`stop()` 只停加载、不停 `requestAnimationFrame`。可以考虑共享单一 profile，并在标签隐藏时显式暂停页面动画。

## 四、验证方式

同一台机器、同一参数、改动前后各跑一遍（脚本都会隔离配置，不碰真实 `~/.codepulse`）：

```bash
# 画布帧率（核心指标）
PYTHONPATH=scripts .venv/Scripts/python.exe scripts/bench_live_surface_contention.py \
    --count 8 --wallpaper --seconds 1.5 --output before.json
# 滚动
.venv/Scripts/python.exe scripts/bench_chat_scroll.py --messages 40 --blocks 12 \
    --kind rich --frames 60 --wheel --output before-scroll.json
# 整窗重绘 / 滚动 / GC
PYTHONPATH=scripts .venv/Scripts/python.exe scripts/bench_long_chat_repaint.py \
    --counts 4,16,48 --frames 10 --output before-repaint.json
```

验收线（同机对照，不设"某台机器多少毫秒"的绝对阈值）：

| 指标 | 现状 | 目标 |
| --- | --- | --- |
| 画布帧率（8 条消息 + 20 Hz 发布） | 52.3 fps | ≥ 57 fps（与不发布时差 ≤1 帧） |
| 滚动步进 p95 | 20.8 ms（16 条） | ≤ 8 ms |
| 壁纸换帧触发的 ground 重建次数 | 每帧 1 次 | 0 |
| 200 条消息时的活控件数 | 2 589 @48 条 | ≤ 1 200 |
| 动画期间 gen2 回收 | 98–204 ms 随时可能发生 | 动画期间 0 次，或单次 ≤ 60 ms |
| 分页插入的重排行数 | 全部已加载行 | 只 reflow 新插入行 |

回归：`tests/test_chat_scroll_responsiveness.py`、`tests/test_busy_chat_responsiveness.py`、`tests/test_desktop_performance_caches.py`、`tests/test_scrollbar_geometry.py` 必须全绿；窗口化落地后要新增断言——滚动范围、阅读锚点、`_visible_messages()` 结果与未窗口化实现逐项一致。

## 五、还没验证的（需要在你机器上确认）

1. **主题档位**：截图里有月亮图标 → 大概率是静态深色档，`_wallpaper_effects_active=False`。若确实如此，根因 1 不适用，画布掉帧的主因退化为根因 2（每帧重画底）+ 根因 3（分页/重排抢帧），P0-1/P0-2 可以先不做。
2. **Chromium 是否走 GPU 合成**：`QWebEngineView` 在 `WA_TranslucentBackground` + 圆角 + 150% DPI 的窗口里，若回落到软件合成，画布本身就会掉帧，与对话长度无关。需要在应用里打开 `chrome://gpu` 或抓 QtWebEngine 日志确认。
3. **你机器上的真实帧时间**：上面所有数字都是离屏软件栅格化下的主线程耗时，只能用于前后对比。真实掉帧幅度要在桌面应用里用帧时间直方图确认（可在 `wallpaper_frame` 与滚动两处各埋一个 `QElapsedTimer` 采样）。

## 六、已落地的改动（2026-11-13，同一台机器前后对照）

### 1. 拖画布时冻结壁纸发布，网页画布在屏时降到 5fps

`desktop_wallpaper_motion.py`：`note_input` 现在把「按住指针的 MouseMove」记进 `_drag_clock`，
`_scrolling()` 把它与滚轮同等对待（`DRAG_FREEZE_MS = 150`，松手自动过期，不需要释放事件）。
新增 `_live_media_visible()`：右侧工作区可见时，才在它自己的子树里找 `theme_live_surface()`
自报家门的画面（网页画布/视频），命中结果缓存 1 秒；有这类画面在屏时发布间隔抬到
`LIVE_MEDIA_INTERVAL_MS = 200`（5fps）。

意义：一次发布 = 一次 `window.update()` + 一次整视口 ground 重建。画布旋转时它不再和
Chromium 抢同一条 GUI 线程；拖动时完全不发布。

### 2. 纯色档也用本地缓存底

`ChatTranscript._update_edge_fade`：`local = not solid and ...` 改为 `local = self.viewport().supports_ground()`。
纯色档的阅读栏薄纱本来就为空（`reading_lane_stops` 无壁纸返回 `None`），所以两种档位画出来是
同一张图——`tests/test_chat_long_history_cost.py` 用逐像素比较钉住了这一点（≤2/255）。
收益：滚动暴露出来的每条带不再从「主面板路径 → 薄纱渐变 → 输入卡辉光」整链重画，
而是一次 `drawPixmap`。真实窗口上直接对照（24 条富文本、40 步）：中位数没有差别
（22.4 vs 23.1ms），p95 57.6 → 45.4ms、最大值 90.9 → 65.1ms——这组是在机器有负载时跑的，
只能看方向。**这条不要太指望**，理由见第 7 节。

### 3. 行结算只跑一遍，分页只结算新插入的页

`_relayout_rows` 现在只在**宽度变化**时跑第二遍（富文档换宽会在首遍之后继续长高）。
流式一帧、插入一页都只结算一次——旧实现无条件两遍，等于把每次流式帧的成本翻倍。
`prepend_history` 改传 `changed=incoming, adopt_width=True`：已加载的几百行不再被
`invalidate()` 一遍（`tests/test_chat_long_history_cost.py` 断言 `_last_reflow == (页内行数, False)`）。

同时 `prepend_history` 把整段重挂载包进字号缩放控制器的 `hold()/release(content)`：
重挂载会让每个子控件收到 Polish/StyleChange，逐事件缩放几乎全是白跑。

实测（48 行已加载、一页 40 条、真实窗口、机器空闲，各 4 次采样）：

| | 提交一页的中位数 |
| --- | --- |
| 改动前 | 765 ms（769 / 761 / 767 / 1405） |
| 改动后 | 645 ms（635 / 724 / 642 / 649） |

同一条路径上「造消息」本身没变（每条 ~21ms），省下来的是重排与逐事件重抛光。
注意采样时机器负载会把这个数字整体放大 3 倍（负载下测到过 2.4s → 1.9s），只能同机前后比。

### 4. 阅读锚点从二分起点开始

`_reading_anchor()` 不再从 `messages[0]` 逐个 `mapTo`，改用与 `_visible_messages()` 同一个
bisect（键 = `y() + height()`）。`tests/…` 把「锚点只摸到 ≤3 行」钉住（60 行的会话）。

### 5. 分页给手势让路

`_advance_earlier_restore()` 在滚轮缓动中、滚动条被按住、或任意鼠标键按下时
`start(48)` 重排，而不是继续造消息（每条 ~20ms）。松手后立刻续上。

### 6. 滚动时的窗口描边不再重建（有条件）

`desktop_window_border.paintEvent`：暴露区域完全落在描边环以内时直接返回，不再重建整条圆角
路径 + 擦四个角（剖析里这一步 5.5ms/次，约占一次滚动重绘的 1/5）。真正碰到窗口边缘
（换壁纸、改大小、主题揭示）时照旧绘制。

口径说明：离屏平台有时会把这一整层都标脏（实测拿到的重绘区域可以是整块 widget），那种
情况下提前返回就不会触发；能不能吃到这 5.5ms 取决于合成器是否只把暴露的那条带交给它。
改动本身是纯跳过，触发与否都不改变画面，`tests/test_desktop_window_shape.py` 钉住了
"环内跳过、贴边照画"。

### 7. 三处结论修正

- **根因 2 被高估了**：干净环境下用同一脚本跑同一台机器（4/16/48 条），滚动步进中位数
  6.2 / 6.8 / 7.0ms → 6.9 / 7.5 / 8.4ms——**没有变好**，也就是说滚动不流畅的大头不在
  "重画底板"，而在可见富文本行的文档重绘 + 描边 + Qt 自身的布局/派发（真实 GPU 合成下
  绝对数值会低很多，但结构一样）。底板这条仍然保留：结构性少一笔整链重画，且让纯色档
  与壁纸档走同一条路径；但不能指望它把帧率抬上去。
- **微基准对机器负载极敏感**：同一脚本在负载下测到滚动步进 20–28ms、整窗 render 42–80ms，
  空闲时是 6–8ms 与 17ms。所有数字只能同机、同时段、前后对照。
- **`tests/test_session_switch_performance.py` 的失败是这台机器上的既有问题**：
  同一组用例在 `git worktree add C:/cp_pre <HEAD>` 的旧代码上同样失败（5 个，
  `SWITCH_LIMIT_SECONDS=3.0`，本机冷切换 5.0–5.1s），改动后反而少失败一个。
  `tests/test_desktop_glass.py` 全量跑完 208 passed / 3 failed / 3 skipped，其中两个可复现的
  （`test_spaces_section_collapses_and_reveals_add_on_hover`、
  `test_composer_and_controls_follow_the_theme`）在旧代码上同样失败，剩下的
  `test_removing_last_attachment_and_clearing_text_restore_composer_height` 单跑通过，是顺序相关。

### 还剩什么（按收益排序）

1. **分页提交仍是 O(页大小 × 30ms)**。剖析显示一页 40 条里 `setParent` 占 ~0.9s——每行
   重挂载要 ~23ms（修前 43ms），Qt 会重新 polish 整棵子树。下一步应该让旧页的行**一开始就
   建在活的 `content` 下**（页面只负责构造，不负责挂载），彻底去掉重挂载；或走 P1-1 的行窗口化。
2. **可见富文本行的重绘**（每步 ~4ms/2–3 行）。要压下去只能做行虚拟化（P1-1），
   让屏外行不参与绘制与布局。
3. **整代 GC**：48 条 → 93k 跟踪对象、`gc.collect(2)` 98–204ms，仍未处理。

验收脚本与口径不变，见第一节；新增断言在 `tests/test_chat_long_history_cost.py`、
`tests/test_wallpaper_motion.py`（两个新用例）、`tests/test_desktop_window_shape.py`（一个）。

