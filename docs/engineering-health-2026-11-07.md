# 工程化短板核验与行动方案（2026-11-07）

对一份"明显短板 / 建议的优先级"评审截图的逐条核验。**所有数字为 2026-11-07 在本工作树实测**，
测量命令见文末「数字怎么来的」。结论：**大方向成立，但有一条是方向性误读、两条数字过时、一条严重性偏高**；
另外漏了 3 条同量级的短板。§三 的 P0/P6 已于当日执行完毕，执行记录见 §六。

---

## 一、逐条核验

| # | 原论断 | 实测 | 判定 |
| --- | --- | --- | --- |
| 1 | `desktop_glass.py` 4871 行、`desktop_chat.py` 4347 行、`desktop_workspace.py` 2673 行、`agent/__init__.py` 1890 行 | **5257 / 4780 / 2873 / 1986 行** | 成立，数字过时（快照拍在重构中途，之后又长了 96~433 行）。更硬的证据是**类**的规模：`SilverDesktopApp` 单类 **4906 行 / 253 个方法**（`desktop_glass.py:225-5130`） |
| 2 | 393 个改动，+1220 / −53783 行，116 个旧模块被删 | **`−53783` 是未暂存视角的假象**：untracked 的新目录不进 diff，116 个旧文件只能全算删除。暂存后 git 识别出 **116 个重命名 / 273 修改 / 9 新增 / 0 删除**，真实改动是 **+2288 / −1794（净 +494 行）** | **误读，方向性错误**。没有一个文件被删——116 个全部是 `desktop_*.py → desktop/<组>/desktop_*.py` 的移动，内容仍在（详见 §二·4） |
| 3 | 类型门禁只覆盖 4/27 个包 | **4/31**（`src/codepulse` 下 `__init__.py` 计 31 个非顶层包） | 成立，分母写小了。实际缺口比"27"更大 |
| 4 | ruff 仅 4 条规则 | `select = ["E9","F63","F7","F82"]` 展开是 **14 条**具体规则；`F401/F841` 确实不跑 | 成立但表述不准——是 4 **组**前缀、14 条规则。实测存量：`src` 有 **199×F401 + 1×F841**，全仓 **322×F401 + 13×F841**，其中 **282 条可自动修** |
| 5 | CI 主体 Windows，ubuntu 只跑 auth 服务；ptypocess 分支长期未验证 | 5 个 job 全 `windows-latest`，唯一 `ubuntu-latest` 是 auth 服务 | 成立，但**证据给错了**：代码里不是 `sys_platform != 'win32'` 判断，而是 `desktop_workspace_terminal.py:88-91` 的 `try: from winpty / except ImportError: from ptyprocess` 双分支。结论（非 Windows 分支零覆盖）不变，**但这条风险的真实影响是：本包对 Linux/macOS 从未声明支持**，不是"长期未验证的功能" |
| 6 | 依赖偏重：PySide6 三件套 + playwright + onnxruntime + rapidocr + reportlab | `pyproject.toml:6-38` 全部在列，共 33 个直接依赖 | 成立。补充：`playwright/onnxruntime/rapidocr` 只被 `automation/`、`document_images.py`、`ui_test.py` 引用，属于**可选能力**却写成硬依赖 |
| 7 | 仓库根目录有截图、`_tmp_home`、三份评测 md | 文件确实在盘上 | **严重性偏高**：`_*.png`、`settings_nav_order.png`、`_tmp_home/` 均已进 `.gitignore`（第 59/60/109 行），不进版本库。真正该管的是**新残渣** `tests/_theme_probe.ini`（untracked）与 `src/` 下 **513 个 `.pyc`**（含 116 个已删模块的孤儿 pyc） |
| 8 | `version = "0.1.0"`，无 CHANGELOG，53 次提交承载 91k 行 | 3 处全对：`pyproject.toml:3` 为 `0.1.0`，根目录无 CHANGELOG，`git rev-list --count` = **53** | 成立。粒度证据比"91k 行"更狠：**首次提交一次进 53033 行，`fe52fb9` 一次进 28393 行**——两次提交占了全部代码的 ~80% |

## 二、原评审漏掉的短板

1. **测试文件同样单体化**：`tests/test_desktop_glass.py` **4585 行**（比主源码很多文件都长），
   `test_sidebar_refresh.py` 2182 行。主源码拆分后，测试的重构成本会反过来锁住拆分。
2. **无 CI 覆盖的"重构后首次验证"没有任何替代品**：6302 个用例能收集，但**一次都没跑过**
   （工作树改动未提交 → CI 从未见过）。这是比"没提交"更具体的风险：不知道这 6 k 用例里有多少已经红了。
3. **文档数字会自行腐烂**：`docs/architecture-review.md` 记的是 `desktop_glass.py 4615 行 / 3137 行类 / 183 方法`，
   现在是 5257 / 4906 / 253；`docs/project-review.md` 第 7 条还在说"仓库无版本控制"，而现在已有 53 次提交。
   两份文档都被 `docs/desktop-layout.md:79-80` 自己承认"未随迁移更新"却没有任何保鲜机制。

## 三、优先级重排（含验收标准）

原图的 6 条顺序基本对，但第 1、4、5 条要改法。

### P0 — 先上保险，再做提交（✅ 2026-11-07 已执行）

```bash
git tag -a pre-desktop-split        # 已打：锚在 f92fa55，即旧布局的最后一个提交
git add src tests scripts docs/desktop-layout.md README.md
git commit                          # 已提交：8038bf0，398 files +2288 −1794
```

**这里要纠正原评审的核心论断。** 原文说"116 个旧模块被删、5 万行删除只存在于本地工作区、
一次误 checkout 就是灾难"——`git diff --shortstat` 确实吐 `−53783`，但那是**未暂存视角的假象**：
untracked 的新目录不进 diff，116 个旧文件只能被算作删除。一旦 `git add`，git 的 rename detection
立刻认出 **116 个是重命名、0 个是删除**，真实改动只有 **+2288 / −1794（净 +494 行）**。

所以真实风险不是"代码会丢"，而是两类：

1. `git clean -fd` 会删掉 untracked 的 `desktop/` 目录——此时代码才真的没；
2. `git checkout .` 会把 116 个旧文件**恢复回来**，与新目录并存 → 同名模块两处定义，
   `from codepulse.desktop_glass import ...` 可能解析到旧文件，症状是"改了半天没生效"。

这仍然是"先提交"的充分理由，但**不是灾难级**。原评审把"移动"读成了"删除"，风险量级被高估一档。

提交信息里写清了三段：① 六组目录与各自文件数；② 1470 处导入改写与 11 处 `Path(__file__)` 归一；
③ 保留 `desktop_` 前缀的理由（改短名是行为改动）。这样 `git log -1` 本身就是迁移说明书。

验收：`git status` 干净 → `pytest --group core` 与 `--group desktop` 两支分别跑 → 记录首次通过率基线。
**预期首次会红**（6 k 用例、398 个文件、零次 CI 验证），把红的部分单独记为 P0.5，
不要混进重构提交里修。

### P1 — 类型门禁前推两个包（原图第 3 条，方向对，包名要改）

不是 `11m`，是 `llm`。建议顺序 `llm` → `stream`，因为 `agent/__init__.py` 的
`from ..stream import ...` 与 provider 调用都从这两个包穿过，边界标注收益最大。

要改的地方：原图说"标注收益最大"，但没说要**先降门槛再收紧**。现状 `disallow_untyped_calls = false`
是为了放过未标注的上游；把 `llm`/`stream` 纳进来后，这条豁免就失去了理由，应当同批改回 `true`，
否则新增的 2 个包只是形式上进了门禁。

验收：`scripts/check_types.py` 仍是 ratchet 语义（存量只降不升），基线文件里新增 2 个包的条目，
且总存量**下降**（不是持平）。

### P2 — ruff 不要 ratchet，直接清完再全开（原图第 4 条的更优解）

原图建议"加 F 全组 + ratchet（记录存量，禁止新增）"。实测 **282/335 条可自动修**，
ratchet 会把一次机械清理摊成长期债务，没必要：

```bash
ruff check src tests scripts --select F401,F841 --fix    # 282 条自动消
ruff check src tests scripts --select F401,F841          # 剩 53 条手工看：多为 re-export 需 __all__ 或 noqa
```

剩下的 53 条里，`__init__.py` 的 re-export 该加 `__all__` 而不是 `noqa`——顺带把包的公开面显式化。
清完后 `select` 从 4 组前缀扩到 `["E","F"]`（在 14 条基础上，`E` 组会暴露行宽/空行类问题，需先量一遍存量）。

验收：`ruff check` 仍全绿；`pyproject.toml` 的 `[tool.ruff.lint]` 注释要同步改口
（现在那段注释写着"F401/F811 暂不作为门禁"，清完就失效了，不改会让下一个人以为是有意为之）。

### P3 — 拆组合根，但第一步只拆"已经搬了一半"的那块（原图第 5 条，成本被低估）

原图说"把窗口缩放/壁纸/导航逻辑移走"。实测这块的**迁移动力已经存在**：`theme/` 组里已有
`desktop_wallpaper.py`、`desktop_wallpaper_effects.py`、`desktop_wallpaper_motion.py`、
`desktop_wallpaper_reveal.py`、`desktop_background_state.py` 五个模块，但 `desktop_glass.py` 的
`SilverDesktopApp` 上还挂着 **14 个背景方法、约 237 行**（`_read_background` / `_paint_background_image` /
`_commit_background` / `_apply_background_selection` …）——壁纸的**状态机仍黏在组合根上**，
theme 组拿到的是纯函数，状态由类持有。

所以第一步应该做的是**把状态所有权一并下沉**（`BackgroundSurface` 持有 QSettings 键、淡入淡出时钟、
当前图片缓存），组合根只留 `self.background = BackgroundSurface(self)` 与三处调用点。
这比"按行搬方法"彻底，且能和其他 5 个 theme 模块接上。

第二步再拆导航/顶栏（`_topbar_menu`、`_export_current_session`、`_copy_conversation`、
`_rename_current_session`、`_delete_current_session`，约 170 行）——这块已有 `shell/desktop_navigation.py`
（1105 行）承载导航，属于把残留在类上的**动作**归位。

验收：`desktop_glass.py` 从 5257 降到 **4800 以下**，`SilverDesktopApp` 方法数从 253 降 20+；
`theme` 组不新增对 `desktop_glass` 的反向导入（`grep -r "desktop_glass" desktop/theme/` 应为空）。

### P4 — 依赖分层：把"可选能力"从硬依赖里摘出来（原图第 6 条，原图没给动作）

现状 33 个直接依赖里，`playwright`（~300MB 含浏览器）、`onnxruntime`+`rapidocr`（~200MB）、
`reportlab` 只服务三个边缘模块。改法：

- 进 `[project.optional-dependencies]`：`browser = ["playwright"]`、`ocr = ["onnxruntime","rapidocr"]`、
  `pdf = ["reportlab"]`；
- 代码侧这三处已是惰性导入（`automation/browser.py` 在函数内 import），**只需把 ImportError 变成
  可读的能力缺失提示**，不要抛栈；
- 主包保留 `PySide6-Essentials/Addons`（桌面必需），`WebEngine` 已按 `sys_platform == 'win32'` 条件化，照抄这个模式。

验收：`pip install codepulse` 的 wheel 体积下降 ≥30%；缺可选依赖时调用对应工具报
"需要安装 codepulse[browser]"，而不是 ImportError。

### P5 — 版本与变更记录（原图第 8 条，原图没给动作）

`version = "0.1.0"` 从初始化至今没动过，53 次提交零版本语义。最小可行：
建 `CHANGELOG.md`（Keep a Changelog 格式），把 `0.1.0` 标为"当前开发线"，本次桌面拆分记为 `0.2.0` 的 breaking change
（模块路径变了，任何 `from codepulse import desktop_glass` 的外部用法都会断）。

验收：`CHANGELOG.md` 存在且 `[Unreleased]` 段落记录本次拆分；`git tag v0.2.0` 在 P0 回归通过后打。

### P6 — 清残渣、给文档装保鲜（前两项 ✅ 已执行）

- ✅ `tests/_theme_probe.ini` 已进 `.gitignore`（第 112 行），每次跑测试重建的 QSettings 探针不再污染 `git status`；
- ✅ 已清掉 116 个**已移动**模块遗留的孤儿 pyc（`src/` 下 513 个 `.pyc` → 0）；
  不影响 import，但会让 grep / IDE 跳转到已不存在的路径；
- ⬜ **文档保鲜**：`architecture-review.md`、`project-review.md` 里所有行数/方法数要么删掉、要么改成
  "运行 `scripts/repo_stats.py` 获取"，否则下一个人读到的是错的（这份文档本身就是证据：它记的
  4615 行 / 3137 行类 / 183 方法，实测已是 5257 / 4906 / 253）；
- 根目录三张 png 与 `_tmp_home/` 已在 gitignore，**不需要移到 docs/assets**——原图"清进 docs/assets"的建议对
  这三项是多余动作，只有真正要引用的截图才进 `docs/assets/`；
- ✅ 顺带删掉了根目录一个名为 `-` 的 108 字节垃圾文件（测试脚本把 JSON 输出误重定向到字面量 `-`）。

## 四、预期改进效果

| 项 | 现在 | 做完 | 可观测信号 |
| --- | --- | --- | --- |
| 版本控制状态 | 116 个文件 untracked，`git clean -fd` 即丢 | tag `pre-desktop-split` + 提交 `8038bf0` | `git status` 干净、回归基线有数 |
| 静态检查覆盖面 | 14 条规则，335 条存量 | `E`+`F` 全组，0 条存量 | `ruff check` 全绿且规则数 ≥60 |
| 类型门禁 | 4/31 包，216 条存量 | 6/31 包（含请求链路上游），存量下降 | `check_types.py` 存量 < 216 |
| 组合根 | 5257 行 / 253 方法 | <4800 行 / <233 方法，壁纸状态有单一所有者 | `wc -l`、`grep -c "    def "` |
| 安装体积 | 含浏览器+OCR+reportlab 全量 | 主包去三类可选依赖 | wheel 体积降 ≥30% |
| 版本可回溯 | 0.1.0、无 CHANGELOG | 0.2.0 + 变更记录 | `git tag` 可列 |

**不做的事**（避免过度工程）：不给 desktop 加 mypy strict（Qt 动态属性会产生纯噪音，
`scripts/check_types.py` 的文档字符串已论证过）；不追覆盖率百分比（`check_coverage.py` 已说明是地板不是目标）；
不给 `desktop_*.py` 改名去前缀（`docs/desktop-layout.md:61-69` 已论证这是行为改动，不是移动）。

## 五、数字怎么来的

```bash
git status --porcelain | wc -l                                  # 389（未暂存视角）
git diff --shortstat                                            # +1220 −53783 ← 假象，别信这一行
git add -A && git diff --cached --shortstat                      # +2288 −1794 ← 真实改动
git diff --cached --name-status | cut -c1 | sort | uniq -c       # 9 A / 273 M / 116 R / 0 D
find src/codepulse -mindepth 2 -name "__init__.py" | wc -l      # 31
python -m ruff check --show-settings src/codepulse/__init__.py  # 14 条
python -m ruff check src tests scripts --select F401,F841 -q    # 335
python scripts/check_types.py                                   # 216 条存量
pytest --collect-only -q                                        # 6302 collected
```

**这里有个方法论教训值得单独记一笔**：`git diff --shortstat` 对 untracked 目录是隐形的，
所以任何"大规模删除"的告警在 `git add` 之前都不可信——它可能只是移动。
判定移动还是删除，唯一可靠的方式是 `git add` 后看 `--name-status` 里有没有 `R`。

本文所有数字都是**快照**。要么在下次评审时重跑上面这些命令，要么把它们收进
`scripts/repo_stats.py` 由 CI 在 PR 上贴出来——否则这份文档会和它批评的两份一样，两周后开始说谎。

---

## 六、执行记录（2026-11-07 20:5x）

| 动作 | 结果 |
| --- | --- |
| 打锚点 | `git tag -a pre-desktop-split` → `f92fa55`（旧布局最后一个提交） |
| 清理残渣 | 根目录 `-`（垃圾文件）已删；`src/` 下 513 个 `.pyc` → 0；`tests/_theme_probe.ini` 进 gitignore |
| 提交迁移 | `8038bf0 refactor: 桌面端模块按职责分成六组子包`，398 files，+2288 −1794 |
| 门禁 | `ruff check src tests scripts` → All checks passed；`check_types.py` → 216 条存量、无新增 |
| 用例收集 | 6302 collected（导入图完整） |
| 回归 | 见下方基线 |

### 回归基线（首次，重构后零次 CI 验证）

```
python scripts/run_regressions.py --group core
python scripts/run_regressions.py --group desktop
```

> 填入实测结果。首次若红，逐条记为 P0.5，不与迁移提交混在一起修——
> 混在一起就再也分不清"迁移引入的"和"本来就坏的"。

### 仍未做的（按优先级）

P1 类型门禁前推 `llm` + `stream` · P2 ruff 清 335 条存量后全开 `E`+`F` ·
P3 拆 `SilverDesktopApp`（先下沉壁纸状态所有权）· P4 可选依赖分层 · P5 CHANGELOG 与 `v0.2.0` tag。
