# 主题切换：面板周边提前变白 + 面板打开时卡顿

2026-11-13。两类问题的定位、修复与验证。所有数字都是本机离屏软件栅格化下的
主线程耗时，只用于同机同时段前后对照，绝对值比真机偏大。

## 结论

| | 改动前 | 改动后 |
| --- | --- | --- |
| 面板关闭切一次主题 | 1546 ms | **567 ms** |
| 面板打开切一次主题 | 2697 ms | **1075 ms** |
| 连续点 5 次（每次等动画放完） | 中位 1338 ms | **607 ms** |
| 面板开关与切换交错 5 轮 | 中位 1747 ms | **1030 ms** |
| 切界面途中改主题 5 轮 | 中位 7005 ms | **3004 ms** |
| 一次切换里 `setStyleSheet` | 132 次 / 1.91 s | **60 次 / 0.68 s** |
| 一次切换里排版事件回调 | 10 496 次 / 0.92 s | **2 059 次 / 0.03 s** |

面板周边提前变白是**两层原因叠加**：揭示层挖洞挖的是宿主控件（浏览器整块、
HTML 预览整块），把地址栏/工具栏/留白一起露了出来；而面板的整块重贴排在整树
重贴**之后**，可揭示圆恰好从面板所在的那个角开始张开。两处都改掉了。

## 问题一：面板周边先变白

### 1. 揭示层的洞挖大了

`live_media_rects()` 原来用**上报控件的整个矩形**去挖洞：

```python
# 旧
origin = widget.mapTo(window, QPoint(0, 0))
rect = QRect(origin, widget.size()).intersected(window.rect())
```

自报"我在动"的是宿主控件：`WorkspaceBrowser`（含地址栏、工具栏、进度条）、
`HtmlPreview`（含提示标签和它自己的白底）。于是这些 chrome 与留白都在洞内，
圆还没扫到，它们就已经按新主题重画了——深变浅时正是"面板周边先白一圈"。

修复（`theme_live_rect`，`desktop_theme_transition.py:17`）：探针可以额外声明
**真正在动的那块像素**，洞按它算；没有这个钩子才退回宿主矩形。

```python
# src/codepulse/desktop/workspace/desktop_workspace_browser.py
def theme_live_rect(self):
    """只把 Chromium 视口挖出来：上面的提示和留白属于 chrome，必须继续被旧帧盖着。"""
    return self.view
```

`WorkspaceBrowser` 与 `HtmlPreview` 都实现成"返回内层 `QWebEngineView`"。视频
预览本来就是自己画帧，不需要这个钩子。

### 2. 面板的重贴顺序和揭示方向相反

揭示圆从 `window.rect().topRight()` 张开——那正是右侧面板上方的角。而
`apply_theme()` 原来是：整树重贴 → 顶栏图标 → 顺手 `workspace.sync_theme()`
（面板整块 QSS 重抛光约 300 ms）。也就是说圆先扫到面板，面板才刚开始换色。

修复（`desktop_glass.py:2624-2663`）：面板**第一个**换色，再走整树。

```python
scaling.hold()
try:
    workspace.sync_theme()          # 圆从这一角张开，面板必须第一个换好
    theme.refresh_widgets(self, ...)
    ...
```

### 3. 顺带修掉的两个隐患

- **洞的几何是快照**：`ThemeReveal.start()` 现在按控件当前几何重算一次
  （重贴期间滚动条换档、标签页切换都可能挪动它），
  `desktop_theme_transition.py:137`。
- **遮罩可能在重贴途中被自己收掉**：它监听窗口 `Resize`，而重贴会触发重排；
  旧代码随后照样 `reveal.start()`，等于去唤一个正在 `deleteLater` 的控件。
  现在 `start()` 用 `_finished` 守卫，`toggle_theme()` 也会确认
  `window._theme_reveal is reveal`（`desktop_theme_transition.py:203/219`）。

## 问题二：面板打开时明显卡顿

### 剖析（16 条富文本消息 + 面板打开，一次切换 2.399 s）

| 位置 | 次数 | 累计 |
| --- | --- | --- |
| `QWidget.setStyleSheet` | 132 | 1.905 s |
| `desktop_scaling.eventFilter`（Polish/StyleChange） | 10 496 | 0.920 s |
| `workspace.apply_palette` | 1 | 0.838 s |
| `theme.refresh_widgets` | 3 | 0.611 s |
| `transcript.apply_appearance` | 3 | 0.284 s |
| `save_window_preferences` | 1 | 0.151 s |

三笔账：

1. **每份样式表被写两遍**。`refresh_widgets` 先写模板原文，随后 `StyleChange`
   回到 `TypographyController._style()` 里算出缩放版**再写一次**；第二遍还会把
   整棵子树重新抛光。一次切换因此级联出上万条 Polish/StyleChange，每条都要
   复制一遍样式表字符串、读一份 QFont。
2. **面板整块 QSS 的重抛光排在最后一个同步块里**（`_refresh_topbar_icons` →
   `sync_theme` → `apply_palette`），面板打开时这笔约 300–800 ms，中途不还给
   事件循环。
3. 面板打开时也没有切片：`smooth` 只在"屏幕上有东西自己动"（视频/网页）时才开，
   面板开着但页面是静态的常见情形下，整段重贴仍是独占。

### 修复

**一次写入**（`desktop_scaling.render_for:39` / `desktop_theme._scaled_for:1081`）：
在写样式表的那一刻就把当前字号档折进去，并把结果登记为
`_typographyRenderedStyle`。`_style()` 的稳态快速路径随即命中，第二遍写入和
随之而来的子树重抛光彻底消失。

```python
def render_for(widget, text):
    base = text
    result = base if widget.property(ABSOLUTE_TEXT) else scaled_stylesheet(base)
    widget.setProperty("_typographyBaseStyle", base)
    widget.setProperty("_typographyRenderedStyle", result)
    widget.setProperty("_typographyRenderedScale", typography.ui_scale())
    return result
```

`style_widget`、`refresh_widgets`（含延迟边界分支）、以及面板那份整块 QSS
（新增 `theme.apply_stylesheet`）全部走这条出口。

**挂起 + 收尾扫描**（`desktop_glass.py:2624/2663`）：整段重贴包进
`TypographyController.hold()/release(self, fonts=False)`。主题只换颜色、不换字号档，
所以收尾扫描只补样式表：`_font()`（上千次 QFont 复制）和 `_fit_control()`
（每个文本控件量一遍 fontMetrics）都跳过。扫描保留着当安全网——万一有别的
代码在挂起期间直接写了样式表，这里仍会按当前档补齐。

**面板开着也切片**（`desktop_theme_transition.py:245`）：`_theme_smooth_restyle`
从 `bool(media)` 扩成 `bool(media) or panel_open`。遮罩不是 live 时盖着旧帧，
切片不会让半新半旧露出；窗口则不会被独占几百毫秒（系统会把它标成"未响应"，
播放中的视频、计时器也全被堵住）。

## 压力测试

`scripts/stress_theme_switch.py`（`--rounds 5`，离屏 1350×850，12 条富文本消息）：

| 场景 | 改动前 | 改动后 |
| --- | --- | --- |
| 连续点击（点/等/再点） | 中位 1338 ms，最长 1431 ms | 中位 607 ms，最长 810 ms |
| 遮罩在跑时连点 6 次 | 6 次全部拒绝，1 个遮罩 | 6 次全部拒绝，1 个遮罩 |
| 面板开关 + 切主题交错 5 轮 | 中位 1747 ms，最长 2170 ms | 中位 1030 ms，最长 1192 ms |
| 设置页/定时任务/对话快速切换 5 轮 | 中位 7005 ms，最长 7474 ms | 中位 3004 ms，最长 3161 ms |
| 结束后一致性 | 主题一致、无残留遮罩 | 同左，且排版控制器未卡在挂起态 |

一致性检查看四项：`preferences.theme == theme.current()`、QSettings 里落盘的档位
一致、没有残留的 `themeReveal` 子控件、`TypographyController._holds == 0` 且
`busy is False`。

同一脚本用 `--rounds 6` 复跑一次，与上表同量级：连续点击中位 691 ms / 最长 781 ms、
面板交错中位 917 ms / 最长 1342 ms、切界面中位 3129 ms / 最长 3219 ms；一致性四项
仍全为真，残留遮罩 0 个。

**一个必须说明的量**：`worst_gap_ms`（16 ms 心跳的最大间隔）在整段切换被独占时
拿到的是 `null`——心跳根本没机会跑，这本身就是"卡住"的证据。面板交错的 219 ms
出现在 `smooth` 切片之间的空档，切界面场景的 907 ms 来自设置页整块重贴（见文末）。

**压力测试发现并修掉的问题**：

1. 重贴触发窗口重排时，遮罩会在 `finish()` 里被收掉，旧代码随后仍对它
   `start()`——唤一个正在 `deleteLater` 的控件。现在 `start()` 有 `_finished`
   守卫，调用方也核对 `_theme_reveal is reveal`。
2. 洞的几何在切换开始时定死。面板在抓图与开动画之间换了尺寸时，视频/页面会被
   旧帧盖住一条边。现在 `start()` 重算。
3. `panel_open` 下的重贴没有切片，事件循环连续几百毫秒不跑，Windows 会把窗口
   标成"未响应"。已并入 `smooth`。

## 回归

新增 `tests/test_theme_switch_sync.py`（6 个用例、7 项，其中洞的几何参数化 ×2）钉住这几条契约：

- `test_live_page_hole_covers_only_the_moving_pixels`：洞只盖画面，chrome 在洞外；
  没有 `theme_live_rect` 时退回宿主矩形（`precise=False` 分支）。
- `test_browser_surfaces_declare_the_precise_rect_hook`：两个浏览器宿主的
  `theme_live_rect()` 必须返回内层视口，且视口不可见时返回 `None`。
- `test_page_chrome_keeps_the_old_frame_until_the_circle_arrives`：圆半径 0 时，
  预览页工具栏的像素必须还是旧主题。
- `test_right_panel_is_styled_before_the_tree_is_restyled`：`apply_palette` 是第一个
  跑的换色步骤，且它读到的已经是新档位。
- `test_theme_restyle_writes_each_stylesheet_once`：一份带 `font-size` 的样式表
  只写一次，写入时就已按当前档缩放（子类计 `setStyleSheet` 调用数）。
- `test_repeated_clicks_never_stack_overlays`：连点只能有一个遮罩。

通过的既有套件：`test_theme_toggle`（24 过 / 3 失败，见下）、
`test_settings_theme_consistency`(13)、`test_animation_theme`(16)、
`test_theme_storage`(34)、`test_theme_lifecycle`(8)、`test_desktop_workspace`(152)、
`test_document_workspace`(7)、`test_workspace_panel_interactions`(17)、
`test_message_content_layout`(48)、`test_wallpaper_motion`(9)、
`test_chat_long_history_cost`(5)。

`test_theme_toggle` 的 3 个失败在 `HEAD` 上同样失败（`0.8s` 预算与 120 ms 内
≥3 次心跳的预算，本机分别是 0.82 s 与 2 次）：用
`git worktree add C:/cp_base <HEAD>` 跑同一批用例可复现，与本次改动无关。

`test_desktop_glass.py` 全量：**210 过 / 3 跳过 / 1 失败**，唯一失败是
`test_spaces_section_collapses_and_reveals_add_on_hover`（项目空间折叠动画的时序，
在 `HEAD` 上同样失败）。

期间还排掉一个**与本次改动无关、但会伪造成"随机失败"**的坑：
`AppearanceCoordinator` 挂着一支 1 秒轮询的看门狗（`_timer → refresh`），从
QSettings 读回"已提交的档位"并重贴整树。本文件里大量用例直接调
`window.apply_theme(...)` 验证渲染（不落盘），看门狗跑到第 1 秒就把档位按磁盘上的
旧值翻回去——于是同一个用例「有时过、有时在第三轮 `assert theme.current() == mode`
上挂」，甚至换个用例接着挂（`test_shared_chrome_...` 的 `reference.active`）。
产品路径不受影响（`toggle_theme → _apply_settings` 先落盘，看门狗读到的就是新值）；
已在 `window` 夹具里停掉这支定时器，让渲染断言变成确定性的，跨窗同步仍由
`test_settings_theme_consistency.py` 覆盖。

## 还没做

- **面板整块 QSS 的重抛光仍是单笔 300 ms 左右**。它是一份带几百条后代选择器的
  样式表，Qt 每次 `setStyleSheet` 都要重抛整棵子树。要彻底消掉，得把
  `apply_palette` 拆成"每个控件自己的小组件样式"，属于结构性改造。
- **设置页打开时切主题约 1.3–1.4 s**（`refresh_surface` 0.28 s + 101 次
  `setStyleSheet` 0.55 s）。实测：设置页没开过时 740 ms，开过一次之后 1411 ms、
  关掉页面仍有 1287 ms——设置面的控件树建好就一直在。设置面是**跟着主题翻档**的
  （深色黑底灰卡 / 浅色白底浅灰卡），所以不能像"恒白面板"那样跳过；要压下去得
  把那份带几百条后代选择器的整块 QSS 拆成逐控件的小样式表，属于结构性改造。
- **设置页本身打开要 1.2–1.5 s**（`_open_settings_now`），与主题无关，但它把
  "快速切界面"场景的中位数抬到了 3.1 s，读那行数字时要扣掉这笔。
- **两次整窗 `grab()`**（旧帧 + 新帧快照，长会话下各约 0.1 s）。实时画面在场时
  第二张已经省掉；非 live 情形可以改成"只抓脏区"，但收益不如上面两项。
