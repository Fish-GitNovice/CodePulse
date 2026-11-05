# 桌面壁纸：入口、合成与交叉叠化

窗口底下那张图从"只能手改 QSettings"变成了一条完整链路：设置页选图 → 拷进
用户目录 → 按主题合成 → 换图时交叉叠化。壁纸是**装饰层**，所有可读性判断都在
它上面（`desktop_scrim` 的薄纱、玻璃档面板）单独做，壁纸自己不做压暗。

| 件 | 路径 |
| --- | --- |
| 合成与裁切 | `src/codepulse/desktop_wallpaper.py` |
| 存储对齐 | `src/codepulse/desktop_background_state.py` |
| 设置页入口 | `src/codepulse/desktop_wallpaper_picker.py` |
| 内置壁纸 | `src/codepulse/assets/wallpapers/blue-whale.png` |
| 绘制与叠化 | `src/codepulse/desktop_glass.py`（`_paint_background_image` / `_start_background_fade`） |
| 验收脚本 | `scripts/preview_wallpaper_settings.py`、`scripts/build_wallpaper_whale.py` |
| 回归测试 | `tests/test_wallpaper_picker.py`、`tests/test_background_state.py` |

---

## 一、入口为什么放在「通用设置 → 壁纸」

`WallpaperEditor`（裁切对话框）早在，但**没有任何调用点**——用户只能改
QSettings，内置图也没人引用。补齐时只做两行：

- **当前壁纸**：名字 + 「选择图片 / 调整 / 移除」。没设图时后两个是灰的。
- **内置壁纸**：图卡（缩略图在上、名字在下），点一下即用，并切到 `fill` 档。

三个动作都只改 `SettingsDialog` 上的草稿字段再调 `commit()`，不自己写盘：
「即改即存 + 基线推进」由 `SettingsDialog.mark_committed` 统一处理。多写一次
QSettings 只会让两条路径各说各话（`apply_saved_background` 是按签名比对存储的）。

### 内置图是"图卡"而不是带图标的按钮

设置页的通用按钮规则是 `padding:6px 12px`，52px 高的按钮里只剩 38px 内容高，
`iconSize` 一大就被 Qt **静默丢掉**——只画文字，不报错、不留痕迹（实测
`iconSize=24/32` 时按钮左半边一个像素都不变，`16` 才画得出来）。所以内置壁纸
用 `QToolButton` + `ToolButtonTextUnderIcon`，尺寸和样式都自己给。

### 选图要拷贝，不能引用原图

`_apply_background_selection` 把文件读进来、按 sha256 命名存到
`~/.codepulse/desktop-backgrounds/`，再提交新路径。理由：

- 用户把原图删了、挪了，壁纸不该跟着消失；
- 内置图会随版本升级变化，直接引用 `assets/` 等于"升级就换壁纸"；
- 同名替换（`current.png`）靠文件戳判不出来，内容哈希天然区分。

## 二、交叉叠化：让"别人的淡出"变成"我的叠化"

单段淡出再接单段淡入，在两段交界处会露出底色——看起来就是闪一下。所以换图时
**上一张垫在下面淡出**，两张同时"够实"地叠着换：

```python
# apply_saved_background() 里，`_background_scaled` 还是旧图（paintEvent 才会重算）
window._background_pixmap = picture
window._background_cache_key = None
window._start_background_fade()   # 抓走旧图当 prev
window.update()
```

- `BACKGROUND_FADE_MS = 420`、`BACKGROUND_FADE_TICK_MS = 16`；
- `_paint_background_image()` 末尾按进度给 `_background_prev` 设
  `1 - progress` 的不透明度；
- 淡出期间窗口被改尺寸 → 上一张的构图已经不对，直接收掉（不缩放凑合）；
- **第一张不叠化**：从"没有壁纸"切过来时 `_background_scaled` 是空的，没有旧图
  可垫，硬要淡入反而会先露一段底色；
- 签名没变就早退，所以主题刷新、打开设置页都不会重新叠化一遍。

## 三、合成走主题，别写死颜色

`compose_background` 的衬底（`fit` 档的留白、无图时的整片底色）取
`theme.color(230, 237, 245)`，并且**必须不透明**：留着那 7/255 的透明会让底下
的原生玻璃透出来，在窗口边缘留一圈脏边。

缓存键 `_background_cache_key` 里带了 `theme.current()`：不重算的话，切深色后
那圈浅色留白会一直留在缓存里。

## 四、验收

```bash
# 深浅两档各一张整窗 + 设置页 + 图卡裁切，产物在 .codepulse/ui-preview/wallpaper/
python scripts/preview_wallpaper_settings.py

python -m pytest tests/test_wallpaper_picker.py tests/test_background_state.py -q
```

手动：设置 → 通用设置 → 壁纸 → 点「蓝色大肥鱼」→ 整窗应交叉叠化（不闪）→
「调整」拖一下位置 → 「移除」回到无壁纸。

> 深色夜景壁纸在**浅色档**下会被界面薄纱压成一片灰蓝，这是玻璃档的既有行为
> （正文可读性优先）。想要壁纸更透，调低玻璃不透明度，而不是改壁纸合成。
