# 模型清单范围：跟随工作区 / 所有工作区统一

模型下拉里出现的模型，来自**当前工作区生效的 `config.yaml`**，不是会话自己的属性。
所以同一个窗口里，属于不同工作区的两个会话会看到不同数量的模型——这不是缓存错乱，
是每个工作区各自带一份 provider 列表。

> **选哪个模型是会话级的。** 清单决定"能选什么"，会话档案记着"这个会话上次用哪个"：
> 打开会话就选回它自己那个，新会话沿用上一次的选择。见下面「会话级模型记忆」。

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
- **设置 → 模型不再摆「模型清单」下拉**：范围是"这份配置从哪来"的实现细节，不是
  用户可以顺手切的偏好，切错了只会让人以为模型丢了。切换入口只保留模型列表页的
  来源条；`window.set_model_scope()` 仍是唯一实现，切完立即重载配置、重建下拉、
  刷新模型卡片。
- 切到「统一」而 `~/.codepulse/config.yaml` 不存在时**把各处的清单并成一份**写进去
  （`model_scope.merge_catalogues()`：当前工作区在前，其余已登记工作区依次跟上来，
  按「模型 + 入口 + 协议」去重），并把当前配置文件整份复制过去——图片/视频生成不在
  `providers` 段里，只写 providers 会把它们丢掉。写失败整体回退，不留"设置改了界面
  没变"的半截状态。

## 每个模型两栏：模型 ID + 显示名称

编辑表单的模型目录里，一行是两个输入框：左边是**真正发给接口的模型 ID**，右边是
**给人看的名字**。名字留空就按 ID 推断（`provider_catalog.model_title()`：目录里
声明了 `display_name` 就用它，否则 `humanize_model_id()` 按品牌与版本号拼，
`glm-5.2 → GLM-5.2`、`qwen3.8-max → Qwen3.8 Max`）。

推断值不落盘：只有用户手动改过才写进 `model_label`（`ProviderConfig.model_label`），
所以配置文件里不会因为"界面显示了个名字"就多出一堆噪音。改左边的 ID 会就地生效，
重名或留空会退回原值。

![模型列表的来源条](images/model-catalogue-scope.png)

深色档：`images/model-catalogue-scope-dark.png`。

## 会话级模型记忆

模型是对**整体**说的，用哪个是对**会话**说的：

- 打开会话：`_commit_loaded_session` 调 `_select_session_model(metadata)`，按档案里的
  `SessionMeta.model/provider` 选回这个会话自己的模型。清单里找不到那条（换过清单、
  删了连接）就保持当前选择，不把下拉弄空、也不静默降级成第一个。
- 切换模型：`_provider_changed` 除了写应用级偏好（新会话的默认），还会把选择记到
  当前会话上（`_remember_session_model` → `sessions.record_session_model`），
  下次打开这个会话就是它。只追加一条 metadata 记录，不新建会话、不重写消息体。
- 新会话：沿用当前窗口的选择，也就是"上次选的那个"。
- 应用级偏好 `preferences/provider_key` 仍存在，但只负责"新会话默认用哪个"。

## 与既有行为的关系

- **借用清单**：`preferences/provider_source` 记着"上次选的模型来自哪份文件"，
  **自己没有 `config.yaml`** 的工作区（安装目录、空文件夹、通用会话）会沿用那份
  清单，省得下拉变空；工作区自己有清单时一律用它自己那份——即便上次在别处选过
  别的模型，也不会把这份顶掉，更不会把保存写进别人的文件。判定只在
  `SilverDesktopApp._adopt_remembered_catalogue()`：启动加载（`_load_project_context`）
  与切换空间（`_set_project` 的 `origin == "current"`）共用它，且 `global` 档不借用、
  `workspace` 档不借用**全局文件**。
- **切空间**：`ProjectRegistry.prepare(..., scope=...)` 在 `global` 档下不再加载项目配置。
- **图片 / 视频配置**：`image_config_path()` / `video_config_path()` 接受同一个 `scope`，
  否则会出现"聊天模型是全局的、图片模型却是某个项目的"。
- 项目自己的 `config.yaml` 在 `global` 档下留在磁盘上，不删除、不改写，随时切回去。

## 回归

`tests/test_model_scope.py`：解析优先级、`describe` 标签、`prepare` 忽略项目配置、
切档重载、无全局文件时的播种（含合并各工作区、保留图片段）、切回工作区、
跨空间切换保持同一份清单、有自己清单的工作区不借用别处清单、
列表来源条与「管理」入口、推理等级页不带来源条、设置页下拉联动。

`tests/test_session_model_memory.py`：打开会话恢复它自己的模型、切换模型写回会话档案、
新会话沿用上次选择、清单里没有的模型不把下拉弄空。
