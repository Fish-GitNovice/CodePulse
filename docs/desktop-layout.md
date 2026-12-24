# 桌面端模块布局

`src/codepulse/desktop/` 按职责分组。分组只回答「文件放哪」，不改变任何导入语义。

## 目录

```
desktop/
├── desktop_glass.py            组合根：SilverDesktopApp 与 main()
├── desktop_glass_account.py    主窗口账号、权限模式与安全交互拆分
├── desktop_glass_appearance.py 主窗口外观、主题与壁纸呈现拆分
├── desktop_glass_build.py      主窗口控件树与菜单构建拆分
├── desktop_glass_startup.py    主窗口启动初始化与预热拆分
├── desktop_glass_turns.py      主窗口对话轮次与事件调度拆分
├── desktop_glass_window.py     主窗口几何、生命周期与关闭拆分
├── desktop_events.py           worker / Qt 边界的类型化消息
├── desktop_tools.py            内置工具词汇表（唯一来源）
├── shell/      （44）窗口外壳、启动与生命周期、导航、后台任务
├── chat/       （40）对话区：消息渲染、输入、流式输出、审批、澄清
├── settings/   （27）设置窗口及各分区：外观、模型、工具、账号、插件
├── workspace/  （23）对话右侧的工作台：文件、预览、Git、终端、产物
├── theme/      （21）主题、字体、缩放、通用绘制原语与浮层
├── plugins/    （ 4）桌面端主题/扩展插件适配与清单桥接
└── automation/ （ 3）定时任务的创建与呈现
```

归属判据是「这块界面为谁服务」，不是文件名的前缀：

- **shell** —— 窗口本身和它的生命周期。启动序列、单实例守卫、协议注册、
  侧栏导航、快捷键、后台任务胶囊都归这里；切换主题、调整窗口形状属于视图
  状态，仍归 theme。
- **chat** —— 对话区里出现的一切。消息行、代码卡片、输入框、模型选择器、
  审批卡片、澄清卡片都算，因为它们都锚在输入框周围、共享同一条流式时间线。
- **settings** —— 设置窗口打开后的世界。包括账号页、模型服务商编辑器、
  壁纸选择器——这些控件只在这里出现，即使它们操作的是 theme 的状态。
- **workspace** —— 对话右侧的可开合工作台。文件树、预览、Git 视图、终端、
  产物卡片、灯箱都归这里。
- **theme** —— 被两侧共用的绘制底座：调色板、字体度量、缩放、滚动条、
  悬浮层外形、壁纸与揭幕动画。

## 三条规则

**1. 包内引用一律用绝对导入。**

```python
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ChatMessage
```

模块下沉后，`from .` 的基准跟着变，相对层级要逐个重算；绝对导入把这个
问题一次性消掉，也让「这个模块在哪」在 grep 时直接可读。

**2. 目录锚点只有一处：`codepulse.desktop.PACKAGE_ROOT / ASSETS / PROJECT_ROOT`。**

```python
from codepulse.desktop import ASSETS            # src/codepulse/assets
from codepulse.desktop import PROJECT_ROOT      # 仓库根
```

不要再写 `Path(__file__).parent / "assets"` 或数 `parents[N]`——模块挪一层
就会静默指错（资源读不到、根目录跳到 `src/`），而错误出现在运行期。

这条对**测试**同样成立。迁移时 `tests/test_model_icons.py` 就是用
`Path(icons.__file__).parent / 'assets'` 找彩色稿目录，下沉一层后 10 个品牌
全部「缺失」；测试用的锚点必须和生产代码同一个来源，否则代码对了、断言错了。

**3. 新增桌面模块直接进组，不再平铺到 `codepulse/` 根。**

`codepulse/` 根只留领域层与组合入口。新增一块桌面界面时，先判断它属于
哪一个组，再决定文件名。

这三条都有回归闸门（`tests/test_desktop_layout.py`）：平铺的 `desktop_*.py`、
未登记的组、包内相对导入、按 `__file__` 反推 `assets`，任何一条都会红。

## 为什么保留 `desktop_` 前缀

迁移时试过把前缀去掉（`desktop_chat.py → chat/chat.py`），但这不只是改路径：
`from codepulse import desktop_glass` 绑定的**名字**是 `desktop_glass`，改短名
会同时改掉 132 个文件里在用的标识符（`desktop_glass.SilverDesktopApp(...)`），
而且短名 `app` / `chat` 与测试 fixture 重名。那是行为改动，不是移动。

所以分组这一轮只换目录、不改模块名。真要改名，按文件逐个来——改一个文件时
连带改它在同一文件里的用法，范围可控。

## 迁移记录（2026-11-07）

- 116 个 `src/codepulse/desktop_*.py` → `src/codepulse/desktop/<组>/desktop_*.py`；
  `src/codepulse/` 根的 `.py` 从 178 个降到 62 个。
- 约 1,470 处导入改写为绝对导入（含 `tests/`、`scripts/`、`evals/` 与
  `.codepulse/` 的自查脚本）；字符串形式的模块路径与文件名一并更新。
- 顺带修掉一处隐性耦合：11 个文件各自用 `Path(__file__)` 反推资源目录，
  现在统一走 `ASSETS`；另有 4 处项目根改为 `PROJECT_ROOT`（含 `main()` 构造
  主窗口的 2 处，此前是 `parents[2]`，下沉后要数到 `parents[3]`——正是这种
  「多一层就多一个数字」的写法该被消掉）。
- 早期过程审查快照（原 `docs/architecture-review.md`、`docs/project-review.md`）已在后续仓库清理中归档移除。

## 迁移后的回归收尾（2026-11-07）

全量回归（317 个模块、每模块独立进程 + 独立 basetemp）暴露了三类问题，都已
处理：

| 现象 | 真实原因 | 处理 |
|---|---|---|
| 10 个用例 `FileNotFoundError` | 测试 basetemp 用了 `%TEMP%` 长路径，`.codepulse/sessions/<uuid>/compactions/images/<sha>.png` 超过 Windows 260 字符上限 | 运行器改用短根（`C:/cp_t/mNNN`），非代码问题 |
| 5 个用例挂死（`test_desktop_glass` 停在 145/214） | 侧栏「删除」加了确认门后，`test_recent_session_menu_targets_...` 没同步替换 `_confirm`，`FormDialog.exec()` 在没有事件循环的同步调用栈里阻塞 | 补 `window._confirm = lambda ...: True`，与同类删除用例一致 |
| `test_model_icons` 报 10 个彩色稿缺失 | 测试用 `Path(icons.__file__).parent / 'assets'` 反推，下沉一层后指到组目录 | 改用 `codepulse.desktop.ASSETS` |

仍为红色的 6 项经迁移前提交（`f92fa55`）对照，属既有缺陷，与本次迁移无关：
`test_desktop_background_runs`（后台回合结束不清 `busy`）、`test_desktop_redesign`
（工具选择保存成 `git_status`）、`test_desktop_shell` / `test_workbench_redesign` /
`test_workspace_drag_frames`（像素级排版断言）、`test_desktop_preview`（离屏
WebEngine 建不出 GLES 上下文）；`test_desktop_glass::..._spaces_section_...`
依赖前一条用例留下的折叠状态，单独跑必失败，属测试隔离不足。
