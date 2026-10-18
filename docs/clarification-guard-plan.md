# 到底应该怎么做 —— CodePulse 追问治理方案

> 前置阅读：`docs/agent-clarification-debug-walkthrough.md`（定位过程）、`docs/workbuddy-ask-mechanism-reverse-engineering.md`（同类系统的机制与边界）

---

## 0. 结论先行

这次的问题不是一个 bug，是三层叠加。所以修复也必须是三层，缺一层就会复发：

| 层 | 问题 | 修法 | 优先级 |
|---|---|---|---|
| 指令层 | `CODEPULSE.md` 把「玉林」训练成歧义名，还写进了「陕西榆林」 | 删掉那三行，改成可判定的规则 | **P0** |
| 决策层 | 模型可以零工具调用、直接用散文反问 | 回合级断言：拦截未查证的反问，重跑一轮 | **P0** |
| 工具层 | `_geocode` 把「同名村庄」当歧义，且数据源本身不可靠 | 本地城市表优先，API 兜底，不再猜 | **P1** |

一句话：**别让模型猜，别让它有空手反问的机会，别在提示词里教它怀疑。**

---

## 1. 为什么必须三层

先看这次事故的实际路径（已用会话记录验证）：

```
用户问「玉林天气」
  → 模型读 CODEPULSE.md，看到「Yulin=榆林/玉林」「陕西榆林 38.29,109.75」
  → 判定为歧义城市，未调用任何工具
  → 直接输出「请问是广西玉林市，还是陕西榆林市？」
```

- 只改指令层：模型不再联想榆林，但仍可能在别的名字上自行怀疑（"是杭州还是余杭？"）。治了这一次，不治这一类。
- 只改工具层：模型压根没调工具，工具改得再好也用不上。
- 只加回合断言：能拦住空手反问，但模型被提醒后调了工具，工具又会返回 7 个「玉林」让它继续问。会变成"两轮才问对"。

三层都做，才是"一轮答对"。

---

## 2. 实测数据（决定方案形态，不是拍脑袋）

对 49 个常见城市跑真实 `_geocode`：

| 指标 | 结果 |
|---|---|
| 直接命中（单候选） | 16 / 49 |
| 返回多候选（触发歧义） | 30 / 49 |
| 数据源查不到 | 3 / 49（厦门、温州、常州） |
| 首条结果是地级/省级驻地 | 35 / 46 |

关键否定结论：**不能靠 `feature_code` 或人口排序去猜城市。** 实测按 `feature_code` 排序会更糟：

| 查询 | 按 feature_code 排序的结果 | 正确答案 |
|---|---|---|
| 榆林 | 黑龙江榆林（PPLA4，一个镇） | 陕西榆林 |
| 佛山 | 云南佛山（PPLA4） | 广东佛山（数据源里根本没有） |
| 长沙 | 重庆市长沙 | 湖南长沙 |

原因：Open-Meteo 的中国数据里，行政级别编码不可靠，部分地级市干脆缺失。

**所以正确方向不是"更聪明的排序"，而是"不要依赖它排序"——用一份本地权威表覆盖绝大多数查询，只在表未命中时才回退。**

---

## 3. 改动清单

### P0-1 指令层：删掉错误先验

**文件**：`CODEPULSE.md:3-8`

**现在**：

```markdown
## 查天气
优先使用 `get_weather` 工具（已内置中文地理编码，中文城市名不会歧义）：
- 城市有重名可能时，带上 province 参数：get_weather(city="玉林", province="广西")。
- 该工具不可用时才退回 wttr.in；用 wttr.in 时拼音可能歧义（Yulin=榆林/玉林），
  必须用坐标查询（格式 `wttr.in/<纬度>,<经度>?format=j1`），不要只用裸拼音。
  常用坐标：广西玉林 22.65,110.17；陕西榆林 38.29,109.75。
```

**改成**：

```markdown
## 查天气
直接用 `get_weather(city="<用户原文里的城市名>")`，不要改写、不要先反问。

- 只有工具返回 `status: "needs_confirmation"` 时，才把返回的选项原样交给用户确认，
  再用 `province` 重调一次。
- 用户写的是汉字就按汉字查。同音不同字（玉林 / 榆林）不构成歧义，不要替换。
- 工具返回 `status: "not_found"` 时，如实说明查不到，不要用相近名字顶替。
```

**为什么这么改**：

- 删掉「玉林」这个例子——它现在同时出现在指令和工具描述里，等于反复告诉模型"玉林有歧义"。
- 删掉「陕西榆林」和坐标——这是本次幻觉的直接来源。
- 把「重名可能」这种无法判定的模糊条件，换成「`status` 等于什么就做什么」的可判定规则。

**注意**：`.codepulse.yaml:4` 的注释也要一并改（"玉林不会被查成榆林"），它虽然不进模型上下文，但会误导后来改代码的人。

---

### P0-2 决策层：回合级断言

这是**文档里没有、但本次事故必经**的一环。`PreToolUse` 类的钩子只能拦工具调用，拦不住纯文本反问。

**文件**：`src/codepulse/agent/__init__.py`

**插入点 1**：模块常量区（`MAX_ITERATIONS` 附近，约 37 行）

```python
# 零工具调用的反问：模型没取证就要求用户二选一。重跑一轮，逼它先查。
_NO_TOOL_CLARIFY_REMINDER = (
    "本轮没有调用任何工具，却提出了需要用户二选一的问题。"
    "若答案能由工具获得（天气、价格、版本、文件内容、外部事实），"
    "先调用相应工具再回答；确实无法通过工具消除歧义时，"
    "再把可选项写成具体、互斥、可直接执行的选择。"
)
_CLARIFY_MARKERS = ("还是", "或者", "哪一个", "哪个", "是指", "你指的是", "请问是")


def _looks_like_disambiguation_question(text: str) -> bool:
    """只认「二选一式反问」，避免把『需要我继续吗？』这类收尾问句误判。"""
    body = (text or "").strip()
    if not body or len(body) > 300:
        return False
    if "？" not in body and "?" not in body:
        return False
    return any(marker in body for marker in _CLARIFY_MARKERS)
```

**插入点 2**：`run()` 里 `unknown_rounds = 0` 旁边（约 485 行）

```python
clarify_retried = False
```

**插入点 3**：`if not active_response.calls:` 分支（约 642 行），在 `self._usage(...)` 之后、`on_loop_complete` 之前插入

```python
if (
    not clarify_retried
    and iteration == 1
    and _looks_like_disambiguation_question(active_response.text)
):
    clarify_retried = True
    self.context_manager.runtime.append_reminders([_NO_TOOL_CLARIFY_REMINDER])
    yield Event(notice="本轮未查证就反问，已要求先取证。", notice_kind="retry")
    continue
```

**设计约束（每一条都有理由）**：

| 约束 | 理由 |
|---|---|
| `iteration == 1` | 只拦"第一反应就反问"。已经查过工具再问，通常是有依据的，不该打断。 |
| `clarify_retried` 一次性 | 最多重跑一轮，不会循环。第二轮仍反问就放行，避免死锁。 |
| 用 `append_reminders` 而非 `add_user` | 提醒只对下一次请求生效，不写进持久历史，不污染对话。这是现成机制（`_build_reminder` 里 `take_reminders()`）。 |
| 不派发 `HookEvent.STOP` | 这一轮还没结束，`continue` 会跳过后面的 STOP。 |
| `len(text) > 300` 直接放过 | 长报告结尾的提问通常是正当的，不该被这条规则误伤。 |

**成本**：命中时多一次模型请求（约几秒）。只在"零工具 + 二选一问句 + 首轮"三条同时成立时触发，正常对话不受影响。

---

### P1-1 工具层：本地城市表优先

**文件**：`mcp_servers/weather_server.py`

**新增数据文件**：`mcp_servers/china_cities.json`

```json
{
  "玉林": {"province": "广西", "lat": 22.65541, "lon": 110.17819, "level": "prefecture"},
  "榆林": {"province": "陕西", "lat": 38.28500, "lon": 109.73400, "level": "prefecture"},
  "北京": {"province": "北京", "lat": 39.90420, "lon": 116.40740, "level": "municipality"}
}
```

覆盖范围：4 个直辖市 + 333 个地级行政区 + 主要县级市，约 350 条。

**这张表必须由脚本从权威源生成，禁止手写。** 手写必然有错，而且错了没人能复核。建议源：GeoNames `CN.zip`（含 `feature_code`、`admin1`、`population`），或民政部行政区划代码 + 坐标数据。生成后必须抽检：随机 50 个城市，坐标与公开地图误差 < 0.05°。

**`_geocode` 改成三段式**：

```python
def _geocode(city: str, province: str = "") -> dict:
    """返回 {name, admin1, latitude, longitude, source, assumed} 或 {status:"needs_confirmation", options:[...]}。"""
    key = city.strip().removesuffix("市").removesuffix("县")
    entry = _CITY_TABLE.get(key)

    # 1) 本地表命中：直接定，不问
    if entry and (not province or province in entry["province"]):
        return {
            "name": city, "admin1": entry["province"],
            "latitude": entry["lat"], "longitude": entry["lon"],
            "source": "table", "assumed": False,
        }

    # 2) 表未命中：用 API，但保留原序（API 的相关度排序比我们的启发式更可靠）
    data = _get_json(GEOCODING_API, {"name": city, "language": "zh", "count": 10})
    results = [r for r in (data.get("results") or []) if str(r.get("country_code") or "CN") == "CN"]
    if province:
        results = [r for r in results if province in str(r.get("admin1") or "")]
    if not results:
        return {"status": "not_found", "city": city}

    # 3) 只有「完全同名 + 多个不同省」才需要确认；其余取首条并标注 assumed
    same = [r for r in results if str(r.get("name") or "") == city]
    provinces = {str(r.get("admin1") or "") for r in same}
    if len(same) > 1 and len(provinces) > 1 and not province:
        return {
            "status": "needs_confirmation", "city": city,
            "options": [
                {"label": f'{r["admin1"]}{r["name"]}', "province": r["admin1"],
                 "latitude": r["latitude"], "longitude": r["longitude"]}
                for r in same[:4]
            ],
        }

    top = (same or results)[0]
    return {
        "name": top.get("name"), "admin1": top.get("admin1", ""),
        "latitude": top["latitude"], "longitude": top["longitude"],
        "source": "api", "assumed": True,
    }
```

关键变化：

- **本地表命中就绝不再问。**「玉林」「北京」「厦门」这类明确地名，一次到位。
- **不再用 `feature_code` / 人口排序**（实测会选错，见第 2 节）。
- **只有"完全同名 + 跨省 + 未给省份"才返回 `needs_confirmation`**，而且选项最多 4 个、每个带 `province`，可直接映射成下一次调用的参数。

---

### P1-2 工具结果结构化

**文件**：`mcp_servers/weather_server.py` 的 `get_weather`

现在的返回是一段散文，末尾带「请确认用户指哪一个（必要时先询问）」——**工具不该指挥模型**。

改成 JSON：

```json
{"status": "ok", "place": "广西玉林", "assumed": false, "source": "table",
 "current": {...}, "daily": [...]}
```

```json
{"status": "needs_confirmation", "city": "长安",
 "options": [{"label": "陕西西安长安区", "province": "陕西"}, {"label": "河北石家庄长安区", "province": "河北"}]}
```

```json
{"status": "not_found", "city": "某某", "hint": "本地表与地理编码均未命中，请改用省份+城市名或坐标"}
```

同时**删掉工具 description 里的 `city="玉林", province="广西"` 例句**（`weather_server.py:110`），换成中性表述。那个例句是本次"玉林=歧义"的第二处来源。

---

### P2 可选：`ask_user` 工具

**结论：现在不做。**

理由：

- P0-2 已经能拦住"空手反问"，P1 已经能消除"工具自己制造歧义"。这两层解决的是**正确性**。
- `ask_user` 解决的是**可观测性**（可统计追问率、可挂 hook、可加超时）。这是运营需求，不是正确性需求。
- 成本不小：要加工具注册、桌面端渲染、TUI 渲染、答案回填、超时语义。而 CodePulse 目前连一个 ask 类工具都没有。

什么时候做：P0/P1 上线并跑一段时间后，如果发现"追问仍然偏多但都是合法的"，再上 `ask_user` 做统计和策略。顺序反了就是过度工程。

---

## 4. 验收标准

每条都能直接写成测试，不依赖人工观察。

### 工具层（`tests/test_weather_server.py`）

```python
def test_yulin_resolves_to_guangxi_without_asking():
    result = json.loads(weather_server.get_weather("玉林"))
    assert result["status"] == "ok"
    assert result["place"].startswith("广西")
    assert "榆林" not in json.dumps(result, ensure_ascii=False)

def test_yulin_shaanxi_resolves_to_shaanxi():
    assert json.loads(weather_server.get_weather("榆林"))["place"].startswith("陕西")

def test_municipality_never_asks():
    assert json.loads(weather_server.get_weather("北京"))["status"] == "ok"

def test_real_homonym_still_asks():
    result = json.loads(weather_server.get_weather("长安"))
    assert result["status"] == "needs_confirmation"
    assert len(result["options"]) >= 2
    assert all("province" in o for o in result["options"])

def test_unknown_city_reports_not_found_instead_of_guessing():
    assert json.loads(weather_server.get_weather("不存在的城市"))["status"] == "not_found"
```

### 决策层（新增 `tests/test_agent_clarify_guard.py`）

```python
async def test_zero_tool_clarification_is_retried_once(fake_provider, agent, conv):
    # 第 1 次：零工具调用，直接反问
    # 第 2 次：断言 request.reminder 含"没有调用任何工具"，然后正常调用工具
    events = [e async for e in agent.run(conv)]
    assert fake_provider.calls == 2
    assert "没有调用任何工具" in fake_provider.requests[1].reminder

async def test_guard_fires_at_most_once(fake_provider, agent, conv):
    # 两次都反问 → 只重跑一轮，不循环
    assert fake_provider.calls == 2

async def test_normal_answer_is_not_retried(fake_provider, agent, conv):
    # 「需要我继续吗？」不应触发
    assert fake_provider.calls == 1
```

### 指令层

```python
def test_project_instructions_do_not_prime_homophone_confusion():
    text = Path("CODEPULSE.md").read_text(encoding="utf-8")
    assert "榆林" not in text
    assert "Yulin" not in text
```

---

## 5. 实施顺序与回滚

| 步骤 | 改动 | 风险 | 回滚 |
|---|---|---|---|
| 1 | 改 `CODEPULSE.md` + `.codepulse.yaml` 注释 | 无（纯文本） | `git checkout` |
| 2 | 加 `tests/test_agent_clarify_guard.py`（先红） | 无 | 删文件 |
| 3 | 加回合断言（P0-2） | 低：只影响"零工具 + 二选一问句 + 首轮" | 删 `clarify_retried` 分支 |
| 4 | 生成 `china_cities.json` + 抽检 | 中：数据错误会导致答错城市 | 删表，自动回退 API 路径 |
| 5 | 改 `_geocode` 三段式 | 中：影响所有天气查询 | 保留旧函数，开关切换 |
| 6 | 改 `get_weather` 返回结构 | 中：**破坏性变更**，模型侧解读要同步 | 保留 `format=text` 参数 |

第 6 步要特别注意：返回结构一变，所有依赖它的提示词和测试都要同步改。建议先加 `structured=True` 参数，灰度一段时间再切默认。

---

## 6. 明确不做的事

- **不做"意图分类器"**。不需要判断"这是不是天气查询"，用"零工具 + 二选一问句"这个行为特征就够，误报成本只有一次重跑。
- **不做全局 `tool_choice` 强制**。强制调用会让所有对话都被迫调工具，代价远大于收益。
- **不给玉林写特例**。任何以城市名作为 `if` 条件的分支都是补丁，不是修复。
- **不在提示词里加"要仔细判断是否歧义"**。这句话本身就在暗示模型"这里可能有歧义"，是反向优化。

---

## 7. 已知局限

1. **本地表覆盖不到的县级/镇级地名仍会走 API**，可能给出错误首条。缓解：结果里带 `source: "api"` 和 `assumed: true`，模型应主动说明"按 XX 查询"。
2. **回合断言只拦"二选一式"反问**。像「请问您说的是哪个城市？」这种开放式反问不会被拦。这是刻意保守——放宽会误伤正常提问。
3. **无法保证模型永不判断错误**。这三层能显著降低发生率，并让错误可被发现（会话里有工具调用记录、结果里有 `source`）。承诺"以后不会再发生"是不负责任的。

---

## 附：这次到底改了几个地方

| 文件 | 改动量 |
|---|---|
| `CODEPULSE.md` | 删 6 行，加 6 行 |
| `.codepulse.yaml` | 改 1 行注释 |
| `src/codepulse/agent/__init__.py` | +1 常量块，+1 局部变量，+11 行分支 |
| `mcp_servers/weather_server.py` | 重写 `_geocode`，改 `get_weather` 返回 |
| `mcp_servers/china_cities.json` | 新增，约 350 条 |
| `tests/` | +3 个文件 / 约 12 条用例 |

核心逻辑改动不到 60 行。剩下的是数据。
