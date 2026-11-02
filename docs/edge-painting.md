# 边缘绘制规范：以线为边缘

> 2026-11-02 全仓审计。起因是一张 150% 缩放下的空间弹层截图：卡片边缘看着像有线、
> 又像只有半条，说不清到底哪一侧算边。

## 一、规范

有轮廓的形状（浮层、卡片、输入框、胶囊、表格框、对话框、开关、聚焦环）的边，必须满足四条：

1. **边是一条线**，不是"两块填色挨在一起露出来的那条缝"；
2. **线宽恒为 1 个物理像素**（`theme.border_pen()`，cosmetic），不随 UI 缩放变成 1.5 根或 0.75 根；
3. **线整格落在形状内侧**：形状边界先按 `devicePixelRatio` 向外取整到设备像素边界（向内取整会让形状缩水一格，贴边的表格/卡片就像"框线往里缩了一道"），线再占住边界里侧那一格，笔心落在格子中心；
4. **面和线共用同一条网格**：面铺到这条边界，线与面之间不留缝，线外一格不多占。

实现只有两个入口，都在 `src/codepulse/desktop_theme.py`：

```python
inside_stroke_rect(painter, rect, width=1.0)   # 描边该走的那条路径
paint_surface(painter, rect, radius, *, fill=None, border="border")
paint_outline(painter, rect, radius, border="border")   # 只画线，不动底
```

`desktop_ui.draw_paper()` 已改为委托 `paint_surface`，旧调用点无需改。

## 二、两条反例（都真实出现过）

| 反例 | 后果 |
| --- | --- |
| 面和线画在同一条边界路径上（`drawRoundedRect(rect)` 同时设 pen+brush） | 笔宽 1 跨在路径两侧：一半在形状里、一半压在投影/背景上。同一条边，外侧读作"线"、内侧读作"线+面"，哪一侧是边缘说不清；相邻两块面各画半条线，接缝还粗一倍 |
| 逻辑半像素或魔数内缩（`.5` / `.4` / `.6` / `.7` / `.8`，或整数 `1`、横 1 竖 2） | 逻辑 0.5 在 150% 屏上是 0.75 个物理像素，笔心落在格子中间，抗锯齿把一格摊成两列灰——边缘发虚、看不出是线 |

## 三、违规位置与改法

按"当前边缘处理方式"归类。行号是改前的位置。

### A. 面与线同路径 + `.4` 内缩（浮层类）

| 位置 | 当前做法 | 问题 |
| --- | --- | --- |
| `desktop_popup.py:467` `WhitePopup` | `setPen(border_pen())` + `setBrush(sheet)` + `drawRoundedRect(surface.adjusted(.4, .4, -.4, -.4))` | 线跨在卡片边界上，外半条压在阴影环里；`.4×1.5=0.6` 设备像素，跨两列 |
| `desktop_popup.py:718` `HoverCard` | 同上 | 同上 |
| `desktop_menu.py:114` `RoundedMenu` | 同上 | 同上 |
| `desktop_shortcuts.py:263` 快捷键浮层 | 同上（第 4 份手写阴影循环） | 同上 |
| `desktop_chat.py:4290` 消息导航悬停卡 | 同上（`.4` + 手写阴影循环） | 同上 |
| `desktop_glass.py:1316` 窗口外壳 | 填充用 `_window_path()`，描边却是 `rect.adjusted(.4)` 的圆角矩形 | 两条几何都不一样：填充是窗口轮廓，描边是另一条路径，边缘归属最模糊的一处 |

改法：`theme.paint_surface(painter, surface, radius, fill=token_color("sheet"))`；窗口外壳的描边改 `theme.paint_outline(painter, area, radius, "border_strong")`。

### B. `.5` 逻辑半像素（只在 100% 屏上"看起来对"）

| 位置 | 当前做法 | 问题 |
| --- | --- | --- |
| `glass/dialog.py:153` 设置根对话框 | `adjusted(.5, .5, -.5, -.5)` + `outline_pen` | 150% 上 0.75 设备像素，线糊成两列 |
| `glass/dialog.py:163` 其他对话框 | 同上 | 同上 |
| `glass/form.py:219` `FormField` | 同上，且面线同路径 | 边缘发虚 + 半条线在面外 |
| `glass/form.py:344` `FormCard` | 同上 | 同上 |
| `desktop_lightbox.py:126` 灯箱卡片 | `.5` + 非 cosmetic `QPen(..., 1)` | 1 逻辑像素 = 1.5 设备像素，线比规范粗一半 |
| `desktop_tables.py:314`/`:341` 表格框 | `rect.adjust(.5, .5, -.5, -.5)` 后 `drawPath` 同路径 | 半条线在表格外；缩放跨格 |
| `desktop_workspace.py:351` Markdown 代码块 | `.5` + 面线同路径 | 同上 |
| `glass/surface.py:471`（`paint_sidebar`） | 分隔线写死 `widget.width() - .5` | 150% 上落在两列之间 |
| `desktop_settings_widgets.py:59` 数值选择器聚焦环 | `.5` + 非 cosmetic `QPen(focus, 1)` | 环粗 1.5 设备像素且跨格 |

改法：统一走 `paint_surface` / `paint_outline`；分隔线用 `width - .5 / devicePixelRatioF()`。

### C. 魔数内缩（`.6` / `.7` / `.8`）

| 位置 | 当前做法 | 问题 |
| --- | --- | --- |
| `glass/surface.py:463` `paint_lens`（所有纸面控件） | `.6` 内缩、`fillPath` + `drawPath` 同路径、边色 alpha 190/230 半透明 | 线一半压在父底上，颜色再被稀释一次，边缘最"虚"的一处 |
| `glass/controls.py:82` 输入条 composer | `.8` 内缩 + `fillPath`/`drawPath` 同路径 | `.8×1.5=1.2` 设备像素，线心落在格里 |
| `glass/controls.py:100` composer 光晕 | `.8` 内缩 | 不与卡片网格对齐，外缘两层半格灰 |
| `glass/controls.py:291` 附件按钮悬停底 | `.8` 内缩的圆 | 填充边缘跟着浮半格 |
| `desktop_aether.py:134` `NavigationButton`（抬起档） | `.7` 内缩 + border_pen | `.7×1.5=1.05` 设备像素，跨格 |

改法：`paint_surface`；悬停底这类纯填充用 `inside_stroke_rect(painter, rect, 0)` 吸网格。

### D. 完全没内缩 / 整数内缩 / 横竖不对称

| 位置 | 当前做法 | 问题 |
| --- | --- | --- |
| `desktop_chat.py:342` 代码块卡片 | `drawRoundedRect(rect, 8, 8)`，线心就在卡片边界 | 线一半在卡外，压在消息底上 |
| `desktop_chat.py:2429` `MessageSurface` | `adjusted(1, 1, -1, -1)` | 整数偏移 → 线心落在两列之间，两条半透明边 |
| `desktop_account.py:278` 快捷键胶囊 | `drawRoundedRect(rect, 6, 6)`，未内缩 | 线一半在胶囊外 |
| `desktop_aether.py:102` `StarterButton` | `adjusted(1, 1, -1, -1)` | 同上（整数偏移） |
| `desktop_aether.py:1123` `ThemePreview`（主题卡） | 选中态先用 **5px 半透明笔**描一圈"光晕"，再用笔宽 **1.2 / 0.8 逻辑像素**描边，选中与未选中还不一样 | 光晕既不是线、也不在形状边界上，看上去就是边缘糊了一层；1.2×1.5=1.8、0.8×1.5=1.2 设备像素都不是整格，同一控件的边时粗时细 |
| `desktop_combo_popup.py:183` 键盘高亮环 | `adjusted(1, 2, -1, -2)` | 横 1 竖 2：左右和上下的线落点都不一样 |
| `desktop_profile_page.py:91` 头像聚焦环 | `drawEllipse(rect)`，矩形来自 `rect.adjusted(1, 1, -1, -1)` | 椭圆边跨格，且半个环压在控件裁切外 |
| `desktop_ui.py:139` `draw_paper` | 面画在内缩路径上，线也画在同一条路径上 | 线跨在填充边界：一半在面外、一半在面内 |

改法：`paint_surface` / `paint_outline`；聚焦环用 `theme.inside_stroke_rect(painter, rect)`。

### E. 整数内缩 `adjusted(1, 1, -1, -1)`（大多是纯填充底）

第二遍复查补上的：这类形状不画线，但内缩用了**逻辑** 1 像素——150% 上是 1.5 个设备
像素，填充外缘落在两列之间，抗锯齿摊出两层淡边。看上去"有边又没边"，正是用户报的
那种含糊。改法统一为 `theme.inside_stroke_rect(painter, rect, 2.0)`：线宽参数收逻辑
值，`2.0` 意味着每边半个 → 每边正好 1 个**物理**像素，且边界吸到设备像素网格。

| 位置 | 当前做法 | 问题 |
| --- | --- | --- |
| `desktop_account.AccountActionRow` / `AccountRow` | 悬停底 `adjusted(1, 1, -1, -1)` | 填充外缘跨格，悬停块看着"毛边" |
| `desktop_aether.NavigationButton` / `WorkspaceRow` | 同上 | 同上 |
| `desktop_artifacts` 卡片底 | 同上（`radius = ui_px(16)`） | 大圆角把跨格放大成一道渐变弧 |
| `desktop_chat` 消息操作按钮悬停底 | 同上 | 同上 |
| `desktop_model_picker` 三处悬停底 + `ModelListDelegate.paint` | 同上 | 委托里的行底同样跨格 |
| `desktop_theme_transition` 主题按钮按下底 | 同上 | 同上 |
| `glass/controls` `settingsPrimary`/`formAction*`/`send`/`stop`/`sidebarNewChat`/`sidebarUtility`/`flat` 选择器 | 同上（4 处 `area`） | 主按钮圆底跨格 |
| `glass/controls` 窗口按钮的裁切胶囊 | `panel.rect().translated(...).adjusted(1, 1, -1, -1)` 作 clip | 裁切线跨格：hover 底与 − □ × 的胶囊边一起发虚 |
| `glass/controls` `newChat` | `adjusted(1, 1, -1, -1)` + `QPen(..., 1)` + 同路径填充 | 面线同路径 + 跨格，双重问题 → 改 `paint_surface` |
| `desktop_profile_page.ProfileAvatar` | 圆底 `adjusted(1, 1, -1, -1)` | 头像圆边跨格 |

### F. 逻辑半像素内缩的纯填充（`.5`）

| 位置 | 当前做法 | 问题 |
| --- | --- | --- |
| `desktop_account.AccountChip` 悬停底 | `adjusted(.5, .5, -.5, -.5)` | 0.5 逻辑 = 0.75 设备像素 |
| `desktop_chat` 消息操作按钮悬停底 | 同上 | 同上 |
| `desktop_scrim` 阅读通道渐变 | 同上 | 渐变块左右边缘各半格灰 |
| `desktop_ui` 列表行底 + 分隔线 | 同上（行底 + `draw_hairline` 都吃这个 rect） | 行底与线同时跨格 |

改法同上：`inside_stroke_rect(painter, rect, 2.0)`（纯填充，不加线）。

## 四、没有纳入改动的面（不是违规）

这些形状确实"只靠填充定边"，但边缘是**确定**的：填充边界就是形状边界，没有任何半条线跨在它两侧。强行加线会与"线条太重"的历史反馈冲突，所以保持原样——**但填充边界仍要落在设备像素网格上**（即 §3E/F 的写法），"不加线"不等于"可以跨格"：

- 悬停/选中底：`desktop_aether.WorkspaceRow`、`AccountChip`、`AccountRow`、`model_picker` 行、`tabs`
- 实心胶囊：侧栏"新任务"、开关滑轨与圆钮、滚动条滑块
- 大色块：`UserBubble`、`full_access` 面板、`artifacts` 卡片、`desktop_panels` 气泡尾巴、全屏遮罩与渐变

## 五、样式表里的边框

`QSS` 的 `border: 1px solid @border` 由 Qt 自己按 **border-box 内描边** 绘制，
本来就满足规范（线落在控件内侧、1 逻辑像素），因此没有改动。不要为了"统一"
把这类声明搬进 `paintEvent`，也不要在同一个控件上既写 QSS 边框又自绘边框——
两条线会各自按不同规则落位。

## 六、验证

- `tests/test_border_edges.py`（新增 11 项）：在 dpr = 1 / 1.5 / 2 下断言
  「最外一格是满不透明的边线色」「线内侧紧接着是面」「线外一格不再出现边线色」，
  半格起点（`x=10.3`）也要求线是整格纯色；另加一条静态闸门，禁止
  `.adjusted(.4/.5/.6/.7/.8` 与 `.adjusted(1, 1, -1, -1)` 再出现在绘制代码里
  （`desktop_theme.py` 除外，规范本身在那里以注释列出反例）。
- 像素采样（真实弹层，150% 缩放）：卡片左缘 `x=12` 一整格 `(42,42,44)`（border），
  `x=11` 是阴影 alpha 19、`x=13` 起是 `(44,44,46)`（sheet）——外缘就是线，线内就是面。
- 顺手修了三处**测试自身对物理/逻辑像素的混用**（它们原本在 150% 屏上恒红）：
  - `test_desktop_menu` 的投影环宽按 `devicePixelRatio` 折算；
  - `test_desktop_shell::test_menu_bar_dropdowns_are_rounded_cards` 同上（同一条假设）；
  - `test_desktop_project_menu` 原本断言 `menu.palette().window()` 是 sheet 色——
    投影环那版起 QMenu 面板就是 `transparent`（卡片自绘），palette 已经不是卡面的
    载体，改为采样卡片像素；
  - `test_chat_tables` 的边框断言从"视口最外两列出现近似色"改成"线贴在表格边界上、
    且是整格纯色、外侧一格没有半条线"。
- 逐文件回归（`pixelColor`/`grab()` 相关的 50 个测试文件）+ 桌面端核心模块
  （glass 206、panels 38、aether 8、popups 16 等）全部通过。

### 与本轮无关的既有红（换回旧实现仍红）

`tests/test_profile_edit.py` 在本机整个文件会以 `Windows fatal exception:
code 0x8001010d`（COM RPC）中途崩掉（偶发 segfault），导致后 5 个用例连带失败。
把 `theme.paint_surface` / `paint_outline` 在运行时换回旧的"面线同路径"实现再跑，
同样是退出码 139 ——**绘制不是原因**，是本机 Qt/COM 的老问题，与本轮改动无关。
同类既有红：`test_desktop_typography::test_desktop_styles_only_request_real_native_weights`
（取决于本机装了哪几档字重）。

