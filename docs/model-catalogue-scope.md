# 模型清单范围：跟随工作区 / 所有工作区统一

模型下拉里出现的模型，来自**当前工作区生效的 `config.yaml`**，不是会话自己的属性。
所以同一个窗口里，属于不同工作区的两个会话会看到不同数量的模型——这不是缓存错乱，
是每个工作区各自带一份 provider 列表。

## 两档范围

| 值 | 解析顺序 | 适用场景 |
| --- | --- | --- |
| `workspace`（默认） | `<项目>/.codepulse/config.yaml` → `~/.codepulse/config.yaml` | 不同项目接不同中转 / 不同密钥；配置随仓库分发 |
| `global` | 只用 `~/.codepulse/config.yaml` | 希望所有工作区共用一套模型 |

判定只有一处：`codepulse/model_scope.py`（Qt-free），桌面端、设置页、`ProjectRegistry`
共用它。`catalogue_path()` 决定读哪份、`save_path()` 决定写回哪份、`describe()` 产出
界面上的来源标签。

## 界面上怎么看见

- 模型列表页顶部有来源条：`工作区配置 · lab-agent` / `全局配置 · 所有工作区共用`，
  悬停给出完整路径，右侧「管理」直接跳到设置 → 模型。
- 设置 → 模型第一行是「模型清单」下拉，切换后立即重载配置、重建下拉、刷新模型卡片。
- 切到「统一」而 `~/.codepulse/config.yaml` 不存在时，先把当前工作区的清单写进去，
  避免列表凭空变空；写失败整体回退，不留"设置改了界面没变"的半截状态。

![模型列表的来源条](images/model-catalogue-scope.png)

深色档：`images/model-catalogue-scope-dark.png`。

## 与既有行为的关系

- **借用清单**：`preferences/provider_source` 记着"上次选的模型来自哪份文件"，
  换工作区时会沿用那份清单。这条规则现在只在两档都成立的前提下生效：
  `global` 档不借用；`workspace` 档不借用**全局文件**（用户选了跟随工作区，
  工作区自己的配置必须赢过上一轮用过的全局模型）。
- **切空间**：`ProjectRegistry.prepare(..., scope=...)` 在 `global` 档下不再加载项目配置。
- **图片 / 视频配置**：`image_config_path()` / `video_config_path()` 接受同一个 `scope`，
  否则会出现"聊天模型是全局的、图片模型却是某个项目的"。
- 项目自己的 `config.yaml` 在 `global` 档下留在磁盘上，不删除、不改写，随时切回去。

## 回归

`tests/test_model_scope.py`：解析优先级、`describe` 标签、`prepare` 忽略项目配置、
切档重载、无全局文件时的播种、切回工作区、跨空间切换保持同一份清单、
列表来源条与「管理」入口、推理等级页不带来源条、设置页下拉联动。
