# CodePulse 桌面端 UI 组件审计报告

审计对象：`src/codepulse/desktop_*.py`（17 个模块，约 11,200 行）中构建的全部界面组件。
审计方法：逐个读取组件构建代码 + 追踪信号连接 + 静态扫描窗口属性引用 + 运行时探针验证。
结论口径：**组件是否具备"触发 → 数据来源 → 状态流转 → 结果反馈"的完整闭环**。

> **界面更新（2026-10-19）：顶栏与状态条去重。**
> 顶栏右侧的「分享会话 / Spark / ⋯」三枚按钮与面包屑末尾的「●」已整组删除：
> 它们在最近几版里始终被无条件隐藏（两种主题都点不到），而会话动作在侧栏 ⋯ 与
> 会话右键菜单里、能力模式在输入栏的下拉（同一份状态）。「⌁ 已回复」整条状态条
> （`ReferenceChrome.execution` / `executionBar`）也已删除——它与顶栏的「● 已回复」
> 状态胶囊来自同一份 `_turn_outcome`，同一句话在相邻两行里出现两次；条上唯一还有
> 用的文件工作区开关改挂到顶栏右端，「复制全文」迁入侧栏 ⋯ 菜单。
> 组件清单 4.1 中 #4–#7、#11 的当前状态以本段为准。

> **界面更新（2026-10-15）：右侧面板已移除。**
> 用户要求删除「⌁ 待处理 N 项 ›」及其打开的整块右侧面板。现已移除该胶囊、
> 执行条的任务跳转箭头、侧栏更多菜单的「项目文件 / 任务记录」，以及文件、任务、
> 技能、角色、服务、钩子、回滚七个视图、面板控件与刷新链路。
> 后台任务运行时、斜杠命令、附件预览与对话内的变更查看和撤销继续保留。
> 下文保留原始审计与修复历史；相关组件的当前状态以本段及更新后的清单为准，
> 原始行号、组件计数和测试数量不代表当前版本。

> **状态：已全部修复（2026-10-13）**
> 本报告列出的 5 项缺陷与 4 组死代码已全部落地修复，回归测试见
> `tests/test_ui_audit_fixes.py`（9 项）与更新后的 `tests/test_desktop_glass.py`。
> 修复摘要：
> - 缺陷 1 → 新增 `SilverDesktopApp._reveal_folder(path)`，「此计算机」按钮改绑它（`_reveal_project_folder` 成为其特例）。
> - 缺陷 2 → 整块不可达的 `ReferenceChrome.more()` 删除；会话级动作（重命名/导出/删除）迁入可达的 `SidebarNavigation.open_menu`。
> - 缺陷 3 → 置顶改为 `SidebarNavigation.pin_key/is_pinned/toggle_pin`，`refresh_projects` 排序认 pin，两种主题都生效，并给出状态反馈。
> - 缺陷 4 → `ContextPopup.set_values` 真正按 `show_usage` 决定文案。
> - 缺陷 5 → `show_elapsed` 由 `Preferences → ChatMessage → ActivityPanel` 下发，控制「用时 X」前缀的显隐（展开能力保留）。
> - 死代码 3.1/3.2 → 删除 `nav_*` 五按钮、`send_hint`、`_show_chat_nav` 及其属性翻转。
> - 死代码 3.3 → 删除 `ReferenceChrome` 的 `nav/filters/grouping/pins`、`SessionCardDelegate` 及其唯一挂载的方法、`_refresh_sessions` 死分支。
> - 死代码 3.4 → `DockController.refresh()` 在 files 页调用 `_populate_files()`。
>
> 下文各条目保留原始审计记录，修复结论以本横幅为准。

---

## 一、总体结论

> 下表为**审计时**（修复前）的统计。修复后：3 个缺陷 → 接通，2 个半接通 → 接通，4 组死代码 → 删除；即「完整接通」由约 58 个升至约 63 个，其余不变。

| 分类 | 数量 | 说明 |
| --- | --- | --- |
| ✅ 完整接通 | 约 58 个 | 触发、数据、状态、反馈四环齐全 |
| ⚠️ 纯展示（设计如此） | 约 14 个 | 静态文案 / 状态标签，本就不需要交互 |
| ⚠️ 半接通（有触发无反馈） | 2 个 | 状态写入了，但界面不反映 → **已修复** |
| ❌ 完全未接通（缺陷） | 3 个 | 点击即抛 `AttributeError` 或静默无效果 → **已修复** |
| 💀 死代码（实现了但无入口） | 3 组 | 控件建好即 `hide()`，或整块被后建组件隐藏 → **已删除** |

**必须先修的是 5 项缺陷**（第二节），其余为可清理的死代码（第三节）。**以上 9 项均已落地。**

---

## 二、缺陷清单（点击会报错或无效果）

### 缺陷 1 —— 「此计算机」按钮点了没反应（AttributeError） ✅ 已修复

- **位置**：`desktop_navigation.py:125`，按钮在 composer 上方项目条里，两种主题都可见。
- **现象**：`AttributeError: 'SilverDesktopApp' object has no attribute 'reveal'`。
- **根因**：绑定的 `w.reveal(...)` 在整个 `src/codepulse/` 里从未定义（`SessionHost` / `TurnRunner` 也没有）。运行时探针已复现。
- **期望功能**：在系统文件管理器中打开当前项目目录（或 `~/.codepulse/chats` 的上级）。
- **补全链路**：
  - 数据来源：`w.selected_project or w._general_project.parent.parent`
  - 交互触发：`self.computer.clicked`
  - 状态流转：无（一次性副作用）
  - 结果反馈：`QDesktopServices.openUrl(QUrl.fromLocalFile(path))` + `w._set_status("已在文件管理器中打开 …")`
  - 最小改法：`lambda: w.reveal(...)` → `lambda: w._reveal_folder(w.selected_project or w._general_project.parent.parent)`，并在窗口新增一个接受路径的 `_reveal_folder`（现有 `_reveal_project_folder` 只支持当前项目，可重构成它的特例）。

### 缺陷 2 —— 深色档侧栏「更多」菜单构造即崩（AttributeError） ✅ 已修复（删除死代码）

- **位置**：`desktop_reference.py:336`（`ReferenceChrome.more`）。
- **现象**：`AttributeError: 'SilverDesktopApp' object has no attribute '_copy_last_reply'`。菜单项列表在 `more()` 内被立即求值，因此**菜单还没弹出就抛异常**。
- **根因**：`_copy_last_reply` 是**被有意删除**的（`tests/test_desktop_glass.py:972` 明确断言 `not hasattr(window, "_copy_last_reply")`），但 `desktop_reference.py` 里的引用没同步清掉。
- **可达性**：`more()` 只挂在 `reference.nav`（第 105 行）与 `reference.grouping`（第 150 行）上，而这两块都被 `SidebarNavigation.apply()` 无条件 `hide()`（`desktop_navigation.py:181-182`）。**当前版本无法从界面点到**，属于"死代码里藏着崩点"。一旦哪天把深色档侧栏恢复显示，立刻就会崩。
- **补全链路（二选一）**：
  - 删除：从菜单列表移除 `("复制上一条回复", w._copy_last_reply)` 这一项（推荐，与既有测试一致）。
  - 或实现：`_copy_last_reply()` → 取 `self.conversation.history` 中最后一条 `role == "assistant"` 的 `content`，`QApplication.clipboard().setText(...)`，`self._set_status("已复制上一条回复", timeout_ms=3000)`。

### 缺陷 3 —— 深色档会话「置顶 / 取消置顶」无任何效果 ✅ 已修复（两种主题均生效）

- **位置**：`desktop_conversations.py:394-398`（注入菜单项）→ `desktop_reference.py:367-370`（`toggle_pin`）。
- **现象**：菜单项标签会正确地在「置顶 / 取消置顶」之间切换（因为 `is_pinned` 能读到），但点完之后**会话列表的顺序、分组、以及「置顶 N」计数全都不变**。
- **根因**：`_refresh_sessions()` 在 `desktop_conversations.py:325-339` 检测到 `sidebar_navigation` 存在就**提前 `return`**，因此 `reference.accepts()` / `reference.decorate()` / `reference.is_pinned()` 排序 / `reference.pins.setText()` 这一整段深色档逻辑（第 340-361 行）**永远不会执行**。而 `SidebarNavigation` 是无条件构造的，所以这段是死分支。
- **补全链路**：
  - 数据来源：`QSettings` 键 `session_pins/<project_key>/<session_id>`（`ReferenceChrome.pin_key`），已正确写入。
  - 交互触发：`SessionList.menuRequested` → `_show_session_menu` → `toggle_pin`。
  - 状态流转：**缺失** —— 需要让 `SidebarNavigation.refresh_projects()` 读取 pin 状态：置顶项排到该项目分组最前（或单独一个「置顶」分组），并在 `sessions_heading` 的 tooltip 里带上置顶计数。
  - 结果反馈：列表顺序变化 + `_set_status("已置顶 / 已取消置顶")`。
  - 备选：若确认不需要置顶功能，直接删掉 `_show_session_menu` 里注入置顶项的那 5 行，以及 `ReferenceChrome` 的 pin 相关方法。

### 缺陷 4 —— 设置项「显示用量」不生效 ✅ 已修复

- **位置**：`desktop_panels.py:476-481`（`ContextPopup.set_values`）。
- **现象**：勾选/取消勾选「显示用量」对界面没有任何影响。
- **根因**：`set_values(..., show_usage)` **接收了参数却从未使用**，`self.usage.setText(...)` 无条件执行。对照 TUI 版（`tui/view.py:108-109`）是真正按 `show_usage` 决定是否拼接 token 文本的。
- **补全链路**：
  - 数据来源：`Preferences.show_usage`（已持久化到 `.codepulse/settings.yaml`）→ `window.show_usage`（已赋值）。
  - 交互触发：设置 → 常规 → 「显示用量」`QCheckBox`（`desktop_panels.py:1178-1183`）。
  - 状态流转：`SettingsDialog._collect()` → `Preferences` → `_apply_settings` → `_restore_preferences` 写 `self.show_usage`。**此段已通**。
  - 结果反馈：**缺失** —— 需在 `set_values` 里按 `show_usage` 决定气泡文案：
    - `True` → `"12.3% · 24.6K / 200.0K 上下文已使用"`
    - `False` → `"12.3% 上下文已使用"`

### 缺陷 5 —— 设置项「显示耗时」不生效 ✅ 已修复

- **位置**：`desktop_glass.py:2790-2791` 与 `2826-2827`（只赋值），`desktop_chat.py` 全文无读取。
- **现象**：勾选/取消「显示耗时」对界面没有任何影响；回合结束后「用时 12s ›」那行始终出现。
- **根因**：`self.show_elapsed` 全项目**只有赋值、没有读取**（TUI 版在 `tui/app.py:945` 是真读的）。
- **补全链路**：
  - 数据来源：`Preferences.show_elapsed` → `window.show_elapsed`（已赋值）。
  - 交互触发：设置 → 常规 → 「显示耗时」`QCheckBox`（`desktop_panels.py:1184-1189`）。
  - 状态流转：已通。
  - 结果反馈：**缺失** —— 需在 `ActivityPanel`（`desktop_chat.py:552-554` / `659-673`）里按 `show_elapsed` 决定是否显示 `elapsed_label` 与 `summary_toggle` 的「用时 X」前缀。可行做法：`ActivityPanel` 持一个 `show_elapsed` 标志，由 `ChatMessage.apply_appearance()`（已有 `preferences`）下发。

---

## 三、死代码清单（实现了但没有任何入口）

### 3.1 侧栏五个导航按钮（`nav_chat` / `nav_files` / `nav_goal` / `nav_plan` / `nav_feedback`） ✅ 已删除

- **位置**：`desktop_glass.py:1730-1744`。
- **现象**：`for nav in (...): nav.setFixedHeight(30); nav.setParent(self.side); nav.hide()` —— **建好立刻隐藏，之后全项目再无任何 `.show()`**。
- **连带后果**：
  - `_show_chat_nav()`（`desktop_glass.py:4425`）**彻底不可达** —— 它只挂在 `nav_chat` 与 `reference.nav` 的「▢ 聊天」上，两者都被隐藏。
  - `_toggle_plan_mode` 里 `nav_plan.setProperty("navSelected", ...)` 与 `nav_chat/nav_files` 的 `navSelected` 翻转（`_toggle_files` / `_show_chat_nav` 内）全是**对不可见控件做的无用功**。
- **当时建议**：删除这 5 个控件及其属性翻转代码；`_show_chat_nav` 一并删除。计划模式由「添加菜单」承载；文件面板当时由 dock 标签页承载，现已整体移除（见顶部更新）。

### 3.2 输入栏提示 `send_hint`（「按 Enter 发送」） ✅ 已删除

- **位置**：`desktop_glass.py:1943-1944` 建好即 `hide()`；`desktop_glass.py:2253` 在 `_layout_stage()` 里**每次布局又 `hide()` 一次**。
- **现象**：永久不可见，纯死代码。
- **建议**：删除控件与 `_layout_stage` 里的那行 `hide()`。

### 3.3 深色档 chrome 的四块区域（`ReferenceChrome.nav` / `filters` / `grouping` / `pins`） ✅ 已删除（采用建议 ①）

- **位置**：`desktop_reference.py:100-157` 构建；`desktop_navigation.py:181-182` 无条件隐藏。
- **现象**：`SidebarNavigation.apply()` 里 `for widget in (reference.nav, reference.filters, reference.grouping, reference.pins): widget.hide()`。构造顺序是 `ReferenceChrome` → `SidebarNavigation`，且 `ReferenceChrome.apply()` 末尾会回叫 `navigation.apply()`，所以**任何主题切换后它们仍然是隐藏的**。
- **连带后果（全部不可达）**：
  | 方法 | 原绑定控件 | 状态 |
  | --- | --- | --- |
  | `ReferenceChrome.more` | `nav` 的「⋯ 更多」、`grouping` 的「⋯」 | 不可达 + 含缺陷 2 |
  | `set_filter` | `filters` 的三个标签 | 不可达 |
  | `toggle_grouping` | `grouping` 的「按时间 ⌄」 | 不可达 |
  | `toggle_pinned` | `pins` 的「› ♧ 置顶 N」 | 不可达 |
  | `delete_current` | `grouping` 的垃圾桶 | 不可达 |
  | `project_menu` | `grouping` 的文件夹 | 不可达 |
  | `SessionCardDelegate` | `sessions_box` 的 delegate | 被 `SidebarNavigation.apply()` 换成 `ConversationDelegate`，不可达 |
  | `_refresh_sessions` 的 340-361 行整段 | — | 死分支（见缺陷 3） |
- **当前保留的深色档控件**：`state`（● 状态）、`profile`（M 头像）。（`stop` 已于早前移除；`execution` 执行状态文字于 2026-10-19 移除——与 `state` 重复。）
- **建议**：确认深色档侧栏的最终形态后二选一 —— ① 删除这四块 + `SidebarNavigation.apply()` 里的隐藏循环 + `_refresh_sessions` 的死分支（约 200 行）；② 恢复显示，并顺带修缺陷 2、缺陷 3。

### 3.4 dock 的 ⟳ 刷新按钮在「文件」页无效 ✅ 历史修复，面板现已移除

- **位置**：`desktop_panels.py:200`（按钮）→ `desktop_panels.py:261-263`（`refresh()` 对 `current == "files"` 直接 `return`）。
- **现象**：停在「文件」标签时点 ⟳ 没有任何反应；其余 6 个标签正常重建。
- **补全链路**：`refresh()` 的 files 分支应调用 `self.app_window._populate_files()`（重设 `file_model` 根路径并重新定位 root index），必要时加 `self.files_proxy.invalidate()`。

---

## 四、逐组件清单

图例：**✅** 闭环完整 ｜ **⚠️** 纯展示 / 半接通 ｜ **❌** 缺陷 ｜ **💀** 死代码

### 4.1 顶栏（TopBar，`desktop_glass.py:1339-1381` + 构建于 1645-1697）

| # | 组件 | 期望功能 | 完成度 | 触发 → 数据来源 → 状态流转 → 结果反馈 |
| --- | --- | --- | --- | --- |
| 1 | `side_toggle` ☰ | 显示 / 隐藏侧栏 | ✅ | `_toggle_sidebar` → `side.isHidden()` → `side.setVisible()` → `_layout_stage()` 重排 |
| 2 | ~~`crumb_project`~~ | 显示当前项目名 | 💀 已删除 | 2026-10-19 按用户要求移除顶栏项目面包屑；空间切换保留侧栏空间树、`＋` 菜单与 Ctrl+Alt+Shift+O |
| 3 | `chat_title` | 显示当前会话标题 | ⚠️ 展示 | `_set_chat_title()`（超 20 字截断，全文进 tooltip）；**不可点击** |
| 4 | ~~`crumb_dot` ●~~ | 装饰 | 💀 已删除 | 2026-10-19 随顶栏去重整组移除 |
| 5 | ~~`share_button` 分享会话~~ | 导出 / 复制全文 / 打开文件夹 | 💀 已删除 | 动作仍在：导出 / 重命名在侧栏 ⋯ 与会话右键菜单，「复制全文」迁入侧栏 ⋯ |
| 6 | ~~`spark_badge` Spark~~ | 能力模式快捷切换 | 💀 已删除 | 同一份 `capability_mode` 仍由输入栏的能力下拉承载 |
| 7 | ~~`more_button` ⋯~~ | 会话级重命名 / 导出 / 删除 + 设置 | 💀 已删除 | 动作仍在侧栏 ⋯（`SidebarNavigation.open_menu`）与会话右键菜单 |
| 8 | `window_controls` − □ × | 最小化 / 最大化 / 关闭 | ✅ | `showMinimized` / `toggle_maximized` / `close`；`closeEvent` 会等 worker 落盘 |
| 9 | `ReferenceChrome.state` ● 状态 | 显示运行状态 | ⚠️ 展示 | `sync()` 600ms 轮询 `busy` / `_pending_prompt` / `_input_locked` / `_turn_stage` → 文案切换；不可点击 |
| 10 | `ReferenceChrome.stop` ■ 停止 | 停止当前回合 | ✅ | `w.stop` → `_cancel_requested.set()` + `task.cancel()` + 关掉授权框 |
| 11 | ~~`ReferenceChrome.execution` 执行条~~ | 显示执行状态 | 💀 已删除 | 与 #9 状态胶囊重复；文件工作区开关改挂顶栏右端（2026-10-19） |
| 12 | ~~`ReferenceChrome.nav`~~ | 聊天 / 需求处理 / 更多 | 💀 已删除 | 整块随 `ReferenceChrome` 死代码清理移除 |
| 13 | ~~`ReferenceChrome.filters`~~ | 全部 / 运行中 / 需处理 | 💀 已删除 | 同上；`set_filter` 一并移除 |
| 14 | ~~`ReferenceChrome.grouping`~~ | 分组 / 删除 / 项目 / 更多 | 💀 已删除 | 同上；`toggle_grouping` / `delete_current` / `project_menu` / `more` 一并移除 |
| 15 | ~~`ReferenceChrome.pins`~~ | 显示 / 隐藏置顶 | 💀 已删除 | 置顶能力改由 `SidebarNavigation` 承载（见 #25） |

### 4.2 侧栏（Sidebar，构建于 `desktop_glass.py:1699-1790`）

| # | 组件 | 期望功能 | 完成度 | 触发 → 数据来源 → 状态流转 → 结果反馈 |
| --- | --- | --- | --- | --- |
| 16 | `brand` "CodePulse" | 品牌标识（居中，右侧收起按钮） | ✅ 展示 | `Agent` 徽标已删除 |
| 17 | ~~`search` ⌕（`SidebarNavigation.search`）~~ | 展开 / 收起搜索框 | 💀 已删除 | 2026-10-20 移除侧栏搜索入口，标题行不再有放大镜按钮 |
| 18 | ~~`session_search`~~ | 按标题 / session_id 过滤 | 💀 已删除 | 搜索框、`session_query` 与 `_filter_sessions` 过滤链路一并移除；空间树常驻显示全部会话 |
| 19 | `new_button` 新任务 | 开新会话 | ✅ | `SidebarNavigation.new_chat` → 先 `session_controller.save()` → `new_chat()` → `create_empty()` → `visit_session` → `_refresh_sessions`。 |
| 20 | ~~`nav_chat` / `nav_files` / `nav_goal` / `nav_plan` / `nav_feedback`~~ | 聊天 / 项目文件 / 任务目标 / 计划模式 / 反馈 | 💀 已删除 | 五个按钮及 `_show_chat_nav` 与 `navSelected` 属性翻转全部移除；目标、计划与反馈由「添加菜单」承载，文件 dock 已移除 |
| 21 | `projects_heading` 项目 | 分组标题 | ⚠️ 展示 | 静态 |
| 22 | `workspace_add` ＋ | 添加项目目录 | ✅ | `change_project` → `QFileDialog.getExistingDirectory` → `_set_project(path, opened=True)` → 重载配置 / 偏好 / 重建模型下拉 |
| 23 | `projects_scroll` + `ProjectButton` | 项目列表，点击展开该项目的会话 | ✅ | `SidebarNavigation.refresh_projects` 重建；`select_project` → 同项目则折叠展开（`expanded`），异项目则 `_set_project`；`ProjectButton.paintEvent` 画文件夹图标与 `⌄ / ›` 展开箭头；`toggle_all` 在 5 条上限外提供「展开显示 / 收起」 |
| 24 | `sessions_heading` 最近 | 分组标题 | ⚠️ 展示 | tooltip 带「所有项目共 N 个会话」 |
| 25 | `sessions_box`（`SessionList`） | 会话列表，点击打开，右键/右侧热区出菜单 | ✅ | `itemClicked` → `_open_selected_session`（跨项目会自动 `_set_project` + SessionEnd/SessionResume hook）；`menuRequested` → `_show_session_menu` → 置顶 / 重命名 / 导出 / 删除。**置顶已修复**：`SidebarNavigation.toggle_pin` 写 `QSettings`，`refresh_projects` 按 pin 排序，`ConversationDelegate` 画 ♧ 标记，两种主题均生效 |
| 26 | footer 「设置」 | 打开设置 | ✅ | `open_settings` → `QTimer.singleShot(0, _open_settings_now)` 避免嵌套事件循环；内嵌到 `main_stack`，再点一次关闭 |
| 27 | footer 版本标签 | 显示版本号 | ⚠️ 展示 | `v{__version__}` |
| 28 | `ReferenceChrome.profile` M 头像 | 打开设置 | ✅（深色档） | `open_settings`；`profile_name` / `project_name` 为展示，`project_name` 由 `sync()` 更新 |
| 29 | ~~`ReferenceChrome.chip` ⌁ 待处理 N 项 ›~~ | 显示待处理数 + 打开任务面板 | 💀 已删除 | 胶囊、待处理数量轮询与 `show_dock` 跳转已随右侧面板移除 |
| 30 | `SidebarNavigation.more` ⋯ | 重命名 / 导出 / 删除当前会话 + 任务目标 / 计划模式 / 反馈 / 设置 | ✅ | `open_menu` → `_topbar_menu`；会话级动作保留，「项目文件 / 任务记录」入口已移除 |
| 31 | `NavigationSplitter` 拖拽手柄 | 拖拽调整侧栏宽度 | ✅ | `NavigationHandle` 光标 + tooltip；`splitterMoved` → `_remember_ratio` 存 `QSettings["sidebar_ratio"]`；约束 16%–40%（`apply_ratio`） |

### 4.3 Composer 区（构建于 `desktop_glass.py:1808-1971`）

| # | 组件 | 期望功能 | 完成度 | 触发 → 数据来源 → 状态流转 → 结果反馈 |
| --- | --- | --- | --- | --- |
| 32 | `welcome` hero 问候 | 空态欢迎语 | ✅ | 按 `time.localtime().tm_hour` 选「早上好 / 上午好 / 中午好 / 下午好 / 晚上好 / 夜深了」，末尾固定「，让我们向未知前行。」；`_layout_stage` 绝对定位在输入卡正上方（空态输入卡抬至舞台 55% 处），`_set_chat_mode` 控制显隐 |
| 33 | ~~`folder_chip` + `composer_project` + `remove_project_button`~~ | ~~当前工作文件夹胶囊~~ **已删除** | ➖ | 用户反馈：选中项目后输入框里多出一个 `▱ 项目名 ×` 胶囊，而输入框的内容是要发给 agent 的——项目是**系统已知**的信息（侧栏「项目」区 + 顶栏 crumb 已在显示），不该在输入框里再回显一遍，语义上还像一份会被一起发出去的附件。换 / 取消项目仍有侧栏入口（「＋ 打开项目文件夹」、项目菜单的「取消项目选择」）。回归守卫见 `test_composer_adds_and_removes_files_without_echoing_the_project`（断言这几个属性不存在）。 |
| 34 | `attachment_strip` 文件 / 图片芯片 | 展示已附加文件与截图 | ✅ | `_add_files` / `_paste_image` / `_remove_file`；文本 ≤4 个 / 96KB，图片 ≤4 张，总量 ≤192KB；缩略图点击 → `preview_image`；芯片重建后 `_style_attachment_surface()` 重贴浅色模板 |
| 35 | `composer` 白卡 | 输入区容器 | ✅ | `lightIsland` 恒白；`_style_composer_surface()` 统一钉浅色模板 |
| 36 | `edit_notice` + `cancel_edit_button` | 编辑消息提示条 | ✅ | `_edit_message` 显示 → `_cancel_message_edit(restore=True)` 还原草稿与附件 |
| 37 | `input`（`PromptEdit`） | 多行输入 | ✅ | `submitted`(Enter) → `send`；`Shift+Enter` 换行；`Tab` → `_complete_command` 补全斜杠命令；`↑/↓` → `_navigate_history` 回忆历史；拖入 / 粘贴 → `filesAttached` / `imageAttached`；`heightChanged` → `_schedule_compose_relayout` 让对话区让位；占位色自愈（Polish/StyleChange） |
| 38 | `add_button` ＋ | 添加文件 / 目标 / 计划 / 反馈 | ✅ | `_show_add_menu` → `GlassAddPopup` → `_choose_files` / `_edit_goal` / `_toggle_plan_mode` / `_send_feedback` |
| 39 | `permission_menu` 工具权限 | 切换权限模式 | ✅ | `currentIndexChanged` → `_permission_changed` → `permission_mode` + `_persist_preferences` → `desktop_loop` 构造 `PermissionEngine(mode=...)` |
| 40 | `plan_badge` 计划模式 | 计划模式标识 | ✅ | `_toggle_plan_mode` 显隐 + `_layout_stage` 里 `width >= 560` 时显示；`plan_mode` 传入 `PermissionEngine(mode="plan")` |
| 41 | `context_ring`（`ContextRing`） | 上下文用量环 + 悬停气泡 | ✅ | 数据 `conversation.estimate_tokens()` / `context_window` / `cache_read_tokens`；`_refresh_usage` 在每轮 token 事件后刷新；`enterEvent` → `show_popup` → `ContextPopup.set_values`（**`show_usage` 已生效**：关时只显示百分比） |
| 42 | `provider_menu` 选择模型 | 切换模型 | ✅ | `_provider_changed` → `provider_index` + `executor.config` + `context_window` + `ring.refresh()` + `_persist_preferences` |
| 43 | `capability_menu` 能力模式 | 快速 / 均匀 / 极致 | ✅ | `_capability_changed` → `capability_mode` + 持久化 → `CAPABILITY_DIRECTIVES` + `CAPABILITY_TOKEN_BUDGET` |
| 44 | `stop_button` / `send_button` / `send_controls` | 发送 / 停止 | ✅ | `send_controls` 是 `QStackedWidget`，busy 时切到「停止」；`send` 支持斜杠命令分派与附件-only 提交；`stop` 取消任务并关掉授权框 |
| 45 | ~~`send_hint`~~ 「按 Enter 发送」 | 发送提示 | 💀 已删除 | 控件与 `_layout_stage` 里的 `hide()` 一并移除 |
| 46 | `status` | 通知 / 用量行 | ✅ | `_set_status(text, timeout_ms)` 写文本 + tooltip；`_status_timer` 超时回落到 `_usage_text()` |
| 47 | `status_slot` | 固定 24px 占位，防通知出现时顶动 composer | ✅ | 容器本身无交互 |

### 4.4 消息区（`desktop_chat.py`）

| # | 组件 | 期望功能 | 完成度 | 触发 → 数据来源 → 状态流转 → 结果反馈 |
| --- | --- | --- | --- | --- |
| 48 | 用户消息（`ChatMessage(role="user")` + `UserBubble`，**无底框**） | 显示提问 + 常驻操作 | ✅ | 正文直接落在画布上，颜色取主题墨色（浅色档近黑 / 深色档近白）；页脚顺序固定为「时间 → 编辑 → 复制」（`edit_button` 2026-10-21 起常驻，不再藏在右键菜单里），`_copy` → 剪贴板 + `MessageAction.confirm_copy()` 打勾 1.6s；`edit_button` → `editRequested` → `_edit_message`（busy 或非用户消息时禁用）；图片缩略图 → `preview_image` |
| 49 | 助手行（`ChatMessage(role="assistant")`） | 显示回复 + 悬停操作 | ✅ | `_copy`；深色档 `pin_button`（`_toggle_bookmark` → `QSettings["message_marks/<sha>"]`） |
| 50 | `ActivityPanel` 过程区 | 折叠展示思考 / 工具过程 | ✅ | `summary_toggle` → `_toggle_history` 折叠 `process_content`；`elapsed_label` 由 `tick()` 刷新；`set_phase` 显示阶段；思考区 `add_reasoning` / `reset_reasoning`（重试时清空防重复）；`_refresh_summary` 显示「用时 X › N 次操作」（**`show_elapsed` 已生效**：关时改为「N 次操作 › / 查看过程 ›」，展开能力保留） |
| 51 | `ToolRecord` | 单次工具调用详情 | ✅ | `toggle` → `_toggle` 展开 `details`（参数 + 输出，>30000 字符截断）；`_render_stats` 显示 `+A/-D`；`update_event` 按 `Phase` 推进状态机（requested/start/end/waiting/stopped/failed） |
| 52 | `TurnSummaryCard` 「已编辑 N 个文件」 | 本轮变更汇总 | ✅ | `_show_turn_changes` → `add_change_summary`；「撤销」→ `undoRequested` → `_undo_turn_changes` → `_rewind_command(last)`（带确认）；「查看变更」→ `diffRequested` → `_show_turn_diff` 弹 `difflib.unified_diff` 视图 |
| 53 | 代码块复制图标 | 复制代码块 | ✅ | `_copy_code_block` → 剪贴板 + `MessageAction.confirm_copy()` 打勾 1.6s；无语言标签与文字按钮，图标仅在代码块悬停 / 键盘聚焦时显示 |
| 54 | `jump_button` ⌄ | 回到最新消息 | ✅ | `jump_to_latest`；`_update_edge_fade` 决定显隐（深色档 + 有下方内容 + 未跟随底部） |
| 55 | ~~恢复条「重试 / 继续任务」~~ | 失败或停止后续跑 | 💀 已删除 | 恢复按钮及其 `_offer_recovery` / `_recover_turn` 逻辑移除；失败 / 停止只保留状态栏提示 |
| 56 | 文本右键菜单（`TextContextPopup`） | 复制 / 全选 | ✅ | `ChatTextBrowser/ChatPlainTextEdit/ChatLineEdit.contextMenuEvent`；**用户消息正文例外**：`ChatTextBrowser.suppress_context_menu = True` 直接吞掉右键（复制/编辑已在页脚常驻，2026-10-21），助手正文保留 |

### 4.5 原右侧 Dock（已于 2026-10-15 整体移除）

`DockController`、文件树、七个视图及其专属动作、样式和入口已删除。下表记录原组件的
去向；运行时能力继续通过现有工具与斜杠命令提供。

| # | 组件 | 期望功能 | 完成度 | 触发 → 数据来源 → 状态流转 → 结果反馈 |
| --- | --- | --- | --- | --- |
| 57 | ~~dock 头部 ⟳~~ | 刷新当前页 | 💀 已删除 | 刷新动作及其回调移除 |
| 58 | ~~dock 头部 ×~~ | 关闭面板 | 💀 已删除 | 面板开关移除 |
| 59 | ~~七个视图标签~~ | 切换视图 | 💀 已删除 | 标签、堆叠页与视图切换移除 |
| 60 | ~~文件树~~ | 浏览项目文件 | 💀 已删除 | 专属文件模型与预览入口移除；附件预览保留 |
| 61 | ~~任务页~~ | 后台子 Agent 任务 | 💀 已删除 | 后台任务执行及 `/tasks`、`/task info\|cancel` 保留 |
| 62 | ~~技能页~~ | Skill 目录 + 激活态 | 💀 已删除 | Skill 加载、工具与 `/skill` 保留 |
| 63 | ~~角色页~~ | 子 Agent 角色目录 | 💀 已删除 | 角色与 `/agents` 保留 |
| 64 | ~~服务页~~ | MCP 服务清单 | 💀 已删除 | MCP 连接与 `/mcp` 保留 |
| 65 | ~~钩子页~~ | Hook 规则清单 | 💀 已删除 | Hook 执行与 `/hooks` 保留 |
| 66 | ~~回滚页~~ | 检查点清单 | 💀 已删除 | `/rewind` 与对话内变更卡的查看、撤销保留 |

### 4.6 对话框与弹层

| # | 组件 | 期望功能 | 完成度 | 触发 → 数据来源 → 状态流转 → 结果反馈 |
| --- | --- | --- | --- | --- |
| 67 | `GlassDialog` | 无边框玻璃对话框基类 | ✅ | 尺寸变化时重做窗口区域裁剪 |
| 68 | 设置 · 常规 | 模型 / 工具权限 / 最大轮数 / 显示用量 / 显示耗时 / 显示思考过程 | ✅ 全部生效 | 模型 ✅ / 权限 ✅ / 轮数 ✅（`desktop_loop` 的 `max_iterations`）/ 思考过程 ✅（`_drain` 里 `w.show_thinking` 门控）；**显示用量 ✅**（`ContextPopup.set_values` 按 `show_usage` 出文案）、**显示耗时 ✅**（`ActivityPanel.set_show_elapsed` 控制前缀） |
| 69 | 设置 · 外观 | 主题 / 界面背景 / 阅读与玻璃效果 | ✅ | 主题实时预览 `apply_theme`，取消时还原；背景图 `choose_background` → `WallpaperEditor`（缩放 / 聚焦拖拽）→ `_apply_background_selection` + `_apply_background_layout`；玻璃不透明度 / 对话字号 / 字体 / 滚动条宽度 → `_apply_appearance` → `ChatTranscript.apply_appearance` 逐条下发（「用户气泡浓度」随气泡底框一起移除） |
| 70 | 设置 · 工具 | 内置工具开关 | ✅ | `enabled_tools` → `desktop_loop` 里 `allowed_tools` |
| 71 | 设置 · 搜索 | 按关键词过滤分类 | ✅ | `filter_categories` 关键词表命中则切页，无命中切到「没有匹配的设置」页 |
| 72 | 团队窗口（`_show_teams`） | 队员列表 / 进度 / 停止 | ✅ | `/teams` → `QTimer.singleShot(0, _show_teams)`；`QTimer` 按 `TEAM_POLL_SECONDS` 轮询 `team_manager.list()`；「优雅退出」→ 邮箱 shutdown_request，「终止」→ `team_runtime.stop_member` |
| 73 | 工具授权框（`_show_permission`） | 工具调用授权 | ✅ | `PermissionNeeded` → `_show_permission`；结果经 `loop.call_soon_threadsafe` 回填 future；`stop()` 会自动 reject |
| 74 | 图片 / 文件预览 | 预览附件 | ✅ | 附件预览保留；原文件树的 `_open_file` 入口已随右侧面板移除 |
| 75 | `WallpaperEditor` | 壁纸裁剪 | ✅ | 滑块缩放 + 画布拖拽；`changed` 回写滑块与百分比 |
| 76 | `GlassAddPopup` / `GlassSessionPopup` / `GlassChoicePopup` | 添加菜单 / 会话菜单 / 选择器弹层 | ✅ | 键盘上下 / Home / End / Esc 导航；`choose()` 关闭并回调；**点回触发器即收起**（`PopupToggle`，见下） |
| 77 | `_ask_text` / `_confirm` / `_ask_session_title` | 通用输入 / 确认框 | ✅ | 模态 `exec()`，返回文本或 None |

#### 「点回触发器 = 收起」的唯一实现（`desktop_popup.PopupToggle`）

所有"点一下开菜单"的触发器（`GlassSelector`、`AnimatedComboBox`、`WorkspacePicker`、composer 的 ＋、侧栏 ⋯、顶栏菜单锚点）都挂同一个开关，不再各写一份 `if popup: close; return`：

- 弹层开着时按下触发器 → 收起，并且**吞掉这次按下**，`clicked` 不会再跑一遍打开逻辑；
- **双击也算一次按下**：连点两下时系统只投递 `MouseButtonDblClick`（没有普通 press），漏掉它就会落到 `QWidget::mouseDoubleClickEvent` → 默认转调 `mousePressEvent` → 弹层刚收起又被打开（用户看到的就是"点了没反应"）；
- 判断"还开着吗"一律走 `popup_open()`：`WA_DeleteOnClose` 之后残留的包装对象算已关闭，否则锚点会永远开不出菜单。

**Qt 的重放**（`WhitePopup.mousePressEvent` + `PopupToggle.arm`）。弹层抓着鼠标时，点触发器的按下先落到**弹层窗口**：Qt 用 `closePopup` 收起弹层（只 `hide()`，不发 `QCloseEvent`），然后把这一下**重放**给触发器——触发器的打开逻辑正挂在那次按下上，于是弹层刚收起又打开。两道保险：

1. `WA_NoMouseReplay`（在处理这次按下时设上，Qt 收起弹层时就不再重放）——主机制；
2. 触发器上的闸门：弹层收起时 `arm()` 一次，**紧随其后的一次按下**被吞掉。窗口只有 `REPLAY_GUARD_MS = 250ms`，用户再点一次的正常间隔远大于它；重放是否发生取决于平台的输入路由（同一套代码能观测到"有重放"和"没重放"两种结果），所以不能只靠第 1 条。

只对**左键**生效：右键上下文菜单的重放是期望行为（在别处再右键 = 把菜单挪过去），拦掉的话要右键两次才看得到菜单。

回归用例：`tests/test_combo_popup.py::test_press_on_the_trigger_arms_no_mouse_replay`（机制）、`tests/test_desktop_popups.py::test_press_on_the_popup_over_the_trigger_swallows_the_replayed_press`（闸门）、`tests/test_desktop_glass.py::test_composer_menu_trigger_click_toggles_popup`（真实窗口路由的点开→收起→再点开）。

#### 原生菜单也必须是圆角卡片（`desktop_menu.RoundedMenu`）

`QMenu` 在 Windows 上建的是**直角方窗**：样式表里的 `border-radius` 只改面板的绘制，窗口自身那层不透明底色会把四个角切回方形——2026-11-02 用户截图报的**项目右键菜单**就是这个。桌面端所有原生菜单现在统一由 `desktop_menu` 出外形：

| 入口 | 修复前 | 现在 |
| --- | --- | --- |
| 项目右键菜单 `desktop_project_menu` | 圆角只写在 QSS 里，窗口是方角 | `RoundedMenu` + `PROJECT_MENU_ITEMS`；子菜单「分区」同款 |
| 终端右键菜单 `desktop_workspace_terminal` | 裸 `QMenu`，只贴了字体 | `rounded_menu()`（`PLAIN_MENU_ITEMS`） |
| 网页预览菜单 `desktop_workspace_browser` | 同上 | `rounded_menu()` |
| 菜单栏下拉 `desktop_shell`（文件 / 编辑 / 视图 / 帮助） | 已无边框+透明，但样式各自拼字符串 | `RoundedMenu` + `MENU_BAR_ITEMS`，主题切换由 `apply_palette` 统一重贴 |

窗口能透是关键：`FramelessWindowHint` + `WA_TranslucentBackground`（再加 `NoDropShadowWindowHint`，否则系统的方形投影会从圆角后面露出来）。侧栏、会话 ⋯、文件树右键、文本域右键这些早就是 `GlassSessionPopup` / `TextContextPopup`，不在其列——写新的菜单不要再直接 `QMenu(...)`。

回归用例：`tests/test_desktop_menu.py`（浅/深两档四角 alpha 均为 0）、`tests/test_desktop_project_menu.py::test_project_menu_and_its_submenu_are_rounded_cards`、`tests/test_desktop_shell.py::test_menu_bar_dropdowns_are_rounded_cards`。

### 4.7 斜杠命令（全链路已通）

`desktop_commands.new_desktop_registry()` 注册的内置命令全部有桌面端落点，**没有一条会落到 `/{name} 在桌面端尚未接入` 兜底分支**（`desktop_glass.py:3579`）：

| 命令 | 落点 |
| --- | --- |
| `/exit` | `CommandIntent.QUIT` → `w.close()` |
| `/plan`、`/permission` | `CommandIntent.MODE` → `_apply_permission_mode` → `_toggle_plan_mode` |
| `/do` | `CommandIntent.SEND` → `_submit` |
| `/compact` | `CommandIntent.COMPACT` → `_start_compact` |
| `/resume`、`/r` | `_resume_from_command` |
| `/clear` | `new_chat()` + 提示旧会话仍保留 |
| `/help`、`/status`、`/session`、`/skill`、`/hooks`、`/agents`、`/tasks`、`/task`、`/worktree` | 经 `DesktopCommandUI` 的 `println` / `list_*` / `task_summaries` / `worktree_accessor` 等协议方法 → `CommandOutput` → `_command_output` |
| `/memory` | `_memory_command`（list / rebuild / clear project\|user\|all） |
| `/rewind` | `_rewind_command` |
| `/mcp` | `_mcp_command`（list / add / remove，写入 `.codepulse.yaml` 并起线程验证连接） |
| `/settings` | `open_settings` |
| `/teams`、`/team` | `QTimer.singleShot(0, _show_teams)` |

---

## 五、修复优先级建议（9 项全部完成）

> 下列 P0/P1/P2 共 9 项已于 2026-10-13 全部落地，逐项标记见下方 ✅。

**P0（点击即报错 / 功能静默失效）**
1. ✅ `desktop_navigation.py:125` 的 `w.reveal` → 改为一个真实存在的方法（缺陷 1）。
2. ✅ `desktop_reference.py:336` 删除或实现 `_copy_last_reply`（缺陷 2）。
3. ✅ `ContextPopup.set_values` 真正使用 `show_usage`（缺陷 4）。
4. ✅ `ActivityPanel` 接入 `show_elapsed`（缺陷 5）。

**P1（功能半通，用户能感知"点了没变化"）**
5. ✅ 深色档置顶：让 `SidebarNavigation.refresh_projects` 认 pin（缺陷 3）。
6. ✅ dock ⟳ 在文件页补 `_populate_files()`（3.4）。

**P2（清理死代码，减小维护面）**
7. ✅ 删除 `nav_chat` / `nav_files` / `nav_goal` / `nav_plan` / `nav_feedback` 与 `_show_chat_nav`（3.1）。
8. ✅ 删除 `send_hint` 及其两处 `hide()`（3.2）。
9. ✅ 删除 `ReferenceChrome` 的 `nav` / `filters` / `grouping` / `pins`，连带清理 `_refresh_sessions` 的死分支与 `SessionCardDelegate`（3.3）。

---

## 六、完整性复核：「是否还有画得出来却点不动的控件」

上面的审计靠**读代码**分类，容易漏。补一道**运行时**核对（守卫 `tests/test_ui_completeness.py`）。以下数量为面板移除前的历史记录：
造一个真实窗口，枚举所有可交互控件（`QAbstractButton` / `QComboBox` / `QLineEdit` /
`QAbstractSlider` / `QAbstractSpinBox`），用 `receivers("2信号(参数)")` 数每个控件挂了几个处理器。

> 注意：PySide6 的 `QObject.receivers()` **只接受字符串签名**（如 `"2clicked()"`），
> 传绑定信号或 `QMetaMethod` 会抛 `TypeError`——传错时它会**静默返回 0**，看起来像"全是死控件"。

| 场景 | 可交互控件 | 零处理器 |
| --- | --- | --- |
| 主窗口 | 69 | **0** |
| + 原 dock（文件/任务/技能/角色/服务/钩子/回滚，现已删除） | 69 | **0** |
| + 设置窗 | 128 | 13 |
| + 消息区（多步回合 + 工具过程 + 代码块） | 147 | 13 |
| + 变更汇总卡 + 恢复条 | 151 | 13 |

**那 13 个不是缺陷**：设置窗用「确定时统一收集」——`SettingsDialog._collect()` 一次性读
`provider_box` / `permission_box` / `spinner` / `usage_box` / `elapsed_box` / `thinking_box` /
`tool_boxes`，所以它们不单独 `connect`。守卫里用**精确白名单** `READ_ON_COLLECT` 钉住这个集合，
并额外断言 `_collect()` 真的读到了值——白名单过期（多一个或少一个）都会失败。

**变异验证**：往窗口里塞一个未接处理器的 `QPushButton`，守卫从 `0` 变 `1` 并指名道姓报出来
（`抓到: ['幽灵按钮']`）——证明它不是空跑通过。

**仍未覆盖**（按需打开才会构造的界面，靠上面的逐组件清单覆盖）：会话右键菜单 / 分享菜单 /
「⋯ 更多」菜单 / 添加菜单、团队窗口、工具授权框、图片与文件预览、壁纸编辑器。
