# CodePulse 启动动画（boot intro）

> 下文是历史全屏影片和六幕序列说明。当前默认入口、总开关、直接线稿揭幕与
> 动态壁纸的实现以 [wallpaper-effects.md](wallpaper-effects.md) 为准。

启动时铺满整屏播一段动画，播完淡出露出主窗口；点击画面或按 Esc / 空格 / 回车
随时跳过。工厂 `create_boot_splash()` 按设置分三档：

| 设置 | 返回 | 说明 |
| --- | --- | --- |
| 启动动画 = 关 | `SplashScreen()` | 极简启动卡（`docs/splash-animation/`） |
| 启动动画 = 开 + 样式 = 原生序列 | `BootSequence` | 矢量六幕，秒开，不依赖视频解码 |
| 启动动画 = 开 + 样式 = 品牌影片 | `VideoBootSplash` | 读 `assets/boot/intro.mp4` |

样式存在 `preferences/startup_animation_style`（`sequence` / `video`），设置 →
通用设置 → 启动 → 启动动画样式。影片缺失时自动退回原生序列。

## 零、原生序列（默认档）

`src/codepulse/desktop_boot_sequence.py`，全部用 `QPainter` 画，无外部素材：

| 幕 | 内容 |
| --- | --- |
| 1 黑幕 | 字标压暗入场 → 收紧 → 一道扫光 |
| 2 过曝洗白 | 白场闪入再退，把黑幕"洗"成档案纸 |
| 3 技术档案底板 | 边角刻线 + 身份档案（编号 / 访问级别 / 品牌三行） |
| 4 五步授权 | 需要访问许可 → 身份资料确认 → 接收访问需求 → 开始读取权限 → 读取完毕·核验通过 |
| 5 揭幕 | 色散 + 光晕炸开 |
| 6 交棒 | 缩放到 `HANDOFF_SCALE` 后淡出 |

- 第 1、2 步有**确认门**（`yield ACTION`）：等用户按空格/回车，或点确认按钮；
  `Esc` 永远跳过，不会被当成"确认"；
- 时间线是**生成器**：`yield 绝对毫秒截止点` 或 `yield ACTION`，`_advance()`
  在同一帧内连续推进多步，所以窗口被拖动/冻结后回来也不会跳帧；
- 过渡统一走 `_anims[key] = (start, duration)` + `_ease(key)`（cubic ease-out），
  **颜色只在 paintEvent 现读**，主题一切就跟着变；
- 深浅两套调色板（暖白 `#e5e3df` / 暗色 `#131418`）版式完全一致，只反相；
- `STALL_MS = 45_000` 兜底：任何一幕卡住都会直接进主窗口。

验收：`python scripts/preview_boot_sequence.py --sheet`，逐帧产物在
`.codepulse/ui-preview/boot/`。

---

以下为品牌影片档的说明。

| 件 | 路径 |
| --- | --- |
| 播放窗与工厂 | `src/codepulse/desktop_boot_animation.py` |
| 视频资产 | `src/codepulse/assets/boot/intro.mp4` |
| 设置开关 | 设置 → 通用 → 启动 → 启动动画（`preferences/startup_animation`） |
| 验收脚本 | `scripts/preview_boot_animation.py` |
| 回归测试 | `tests/test_boot_animation.py`、`tests/test_boot_sequence.py` |

---

## 一、为什么不是"又一个启动画面"

`desktop_splash.SplashScreen` 解决的是"构造主窗口这 1~2 秒别让用户看白屏"，
它必须**等**主窗口就绪。视频动画反过来：它有自己固定的 7 秒片长，主窗口
往往在片长一半时就绪了，要等片尾播完再交棒。

所以 `VideoBootSplash` 复刻 `SplashScreen` 的**接口**（`show` / `bump` /
`set_message` / `finish(window)`），但交棒顺序是反的：**影片先播满，主窗口
片尾才构造**。

```
main()                                   VideoBootSplash
  splash.show()            ───────────▶  定位屏幕 → 全屏 → 立刻开播（静音）
  splash.when_ready(build) ───────────▶  登记"该构造主窗口了"
  app.exec()                              影片播 7s（GUI 空着，才播得动）
                                          片尾 / 跳过 / 15s 兜底
                                          └─ build()：prewarm + 构造窗口
                                             （阻塞 1~3s，屏幕冻在最后一帧）
                                             └─ finish(window) → 垫上 → 淡出 320ms
```

`bump()` / `set_message()` 是签名兼容用的 no-op：视频没有进度条，也没有
状态文字。

### 为什么主窗口必须挪到片尾

`SilverDesktopApp(...)` 构造与 `prewarm_web_engine()` 都是**同步阻塞**的
（合计 2~3s），整段 GUI 线程堵死：paintEvent 一次都进不来，而 QMediaPlayer
的播放头照走。所以只要主窗口和影片抢同一个线程，二者必有一伤：

| 顺序 | 实测结果 |
| --- | --- |
| 先构造、后播片 | 黑屏 3s，影片开头两秒（线稿矩形）没画出来，恢复时已到字标 |
| 先摆静态启动页、构造完再播 | 那 3s 里静态页同样画不动，像"卡住的旧启动画面" |
| **先播片、片尾构造** | 动画立刻开始；构造那 1~3s 屏幕冻在影片最后一帧 |

选第三种：用户点开就看到动画，片尾停在自己的字标上，比一张静态加载页
更像"片子放完了"。
## 二、失败路径一律通向"进主窗口"

| 情况 | 行为 |
| --- | --- |
| 偏好关闭 / 视频文件缺失 | 工厂直接返回 `SplashScreen()` |
| 媒体打不开、解码失败 | `errorOccurred` / `InvalidMedia` → 立即淡出 |
| 片尾 | `EndOfMedia` → 淡出 |
| 卡住超过 15s | `MAX_PLAYBACK_MS` 兜底定时器 → 淡出 |
| 用户点击 / Esc / 空格 / 回车 | 立即淡出 |

淡出与 `_finish()` 都做了幂等：三条结束路径先后到达只生效一次。

## 三、换片

直接替换 `assets/boot/intro.mp4` 即可，不用改代码。要求：

- **H.264 + AAC 的 mp4**（Qt Multimedia 在 Windows 走 Media Foundation，
  这组编码最稳；HEVC 需要系统扩展，别用）
- 16:9、1280×720 起步，片长 5~8s（超过 15s 会被兜底定时器截断）
- 画面按 **cover** 铺满：等比放大到盖住整窗、溢出裁掉。所以关键信息
  （字标）要留在中间安全区，别贴边
- 声音会被静音播放，但**不要**做成纯静音轨之外还要靠声音叙事的片子

> 当前 `intro.mp4` 是从 DSH 插件解出的 DeepSeek 品牌片头，只作播放管线
> 的**参照素材**。对外发布前必须换成 CodePulse 自己的片子。

## 四、验收

```bash
# 离屏跑一遍真解码：抓 5 帧 + 超宽裁边 + 跳过淡出，产物在 .codepulse/ui-preview/boot/
python scripts/preview_boot_animation.py
# 想真看动画就加 --show（会摆一块 1280×720 的窗口出来）
python scripts/preview_boot_animation.py --show

python -m pytest tests/test_boot_animation.py tests/test_preferences.py -q
```

手动：`start_codepulse_desktop.bat` → 全屏静音播放 → 点击/Esc 跳过 → 主窗口
淡入；设置里关掉「启动动画」再启动，应回退极简启动卡。

## 五、踩过的坑

- **别在 `show()` 里开播**：会黑屏 2.7s 且吞掉影片开头两秒（见上一节）。
  录屏验证：`show()` → 阻塞 2s → `finish()`，首帧耗时 0.33s、`position=0`，
  影片确实从第 0 帧放起。
- **首帧前的白/灰闪**：`WA_OpaquePaintEvent` + `paintEvent` 每次填满底色，
  Qt 才会跳过擦除底色；底色用加载态的深色而不是黑。
- **加载页只在首帧前露脸 0.3 秒**：它现在的唯一职责是盖住"窗口已上屏、
  首帧还没到"的那一下，所以只要深色底 + 徽标，别做成第二张启动画面。
- **加载页别写字标、别写"正在启动…"**：品牌时刻留给影片，两屏都打品牌
  反而像没做完。
- **加载页要等首帧到手再淡**：先淡后出帧会露出黑底。
- **结尾先垫主窗口再淡出**：先 `close()` 后 `show()` 会露出桌面（实测 2 帧，
  肉眼很明显）。顺序必须是 `window.show()` → 淡出 → `close()`。
- **全屏跑去主屏**：`showFullScreen()` 只认窗口当前几何落在哪块屏，新建
  窗口默认在主屏。`_place_on_screen()` 按鼠标所在屏定位，双屏才不出错。
- **指针留在画面上**：播放期间 `BlankCursor`，窗口关掉后指针自动交还下层。
- **焦点**：全屏窗不抢焦点时 Esc 会被别的窗口吃掉，`show()` 末尾
  `raise_/activateWindow/setFocus`。
- **别在预览脚本里正常退出**：Qt 对象已拆后偶发段错误，脚本末尾 `os._exit(0)`。
