# 左下角「大肥鱼」伙伴

进界面之后，左下角会有一条小鲸鱼游进来、眨一下眼，之后每隔几秒做一个幅度很小
的随机动作。它**只是装饰**：不承载状态、不吃鼠标、空闲不耗 CPU。

| 件 | 路径 |
| --- | --- |
| 伙伴控件 | `src/codepulse/desktop_mascot.py` |
| 字形来源 | `src/codepulse/assets/model-logos/deepseek.svg` |
| 落位 | `src/codepulse/desktop_glass.py`（`_place_mascot`） |
| 验收脚本 | `scripts/preview_mascot.py`、`scripts/preview_mascot_in_window.py` |
| 回归测试 | `tests/test_desktop_mascot.py` |

---

## 一、六个小动作 + 一个入场

```python
MOTIONS = {"bob", "wiggle", "hop", "squash", "bubble", "peek"}
ENTER_MS = 900          # 入场：从左侧游进来
BLINK_MS = 160          # 眨眼
IDLE_GAP_MS = (3200, 6200)   # 两个动作之间的间隔
BLINK_GAP_MS = (2600, 5400)
```

- 入场只播一次（`_entered` 拦重复），切会话不会又游一遍；
- 动作和眨眼是**两层**：眨眼不占动作槽，走路时也会眨；
- `_pick()` 随机挑动作时**排除上一个**——连着两次同一个动作很出戏；
- 动作播完回 `rest` 姿态并**停掉 ticker**，空闲时零重绘。

## 二、画布比内容大一圈

`CANVAS_RATIO = 1.5`：跳起来、甩尾巴都会把鲸鱼推出内容框，画布不留余量就会在
控件边缘被裁掉，看起来像画坏了。所以 `side` 是**本体**尺寸，控件尺寸是
`side * 1.5`。

`fit_side(gap)` 按"本体右缘要落在角落里"反推可用尺寸，比"整块画布都得塞进去"
能多挤出 25%；窄到放不下就返回 `0`，由窗口决定这一档干脆不画。

## 三、眼睛：垫一层身体色

鲸鱼的 SVG 自带两个透明孔当眼窝。直接在上面画眼珠，深色档会透出画布色，看起来
像"眼眶发黑"。所以 `_paint_face()` 先用**与本体同一个竖渐变**画
`EYE_RADIUS * EYE_BACKING` 的圆垫底，再画眼珠/腮红/闭眼弧线。

闭眼是两道向上弯的弧（`drawArc(path, 200*16, 140*16)`）：Qt 的角度单位是
1/16 度，start 和 span **都要乘 16**。眼距拉开到 `0.450 / 0.602` 是为了让两道弧
不连成一撇胡子。

泡泡从**头顶偏左**起跳，不从肚皮：白肚皮上冒一颗圆点，看起来像多长了一只眼。

## 四、主题适配

着色位图缓存键是 `(side, devicePixelRatio, dark)`：

```python
def _ensure_glyph(self):
    key = (self._side, self.devicePixelRatioF(), theme.is_dark())
    if key == self._glyph_key and not self._glyph.isNull():
        return
```

**档位必须进键**。只按尺寸缓存的话，切主题后鲸鱼会留着上一档的颜色（深色档下
一片发暗的蓝，或者浅色档下一块过亮的蓝），而且不会有任何报错。渐变用
`CompositionMode_SourceIn` 给 SVG 字形上色，一次渲染、之后只 blit。

## 五、别踩的坑

- **别在伙伴上自绘 `paintEvent` 加载 SVG**：`QPainter` + `QSvgRenderer` 在这个
  小控件上偶发访问冲突。字形先渲成 `QImage` 缓存，`paintEvent` 只 `drawImage`。
- **`setVisible(True)` 的无父控件就是真顶层窗口**：伙伴必须带 parent
  （挂在 `stage` 上），否则窗口一显示它就单独弹一块出来。
- **`WA_TransparentForMouseEvents`**：它压在对话区左下角，不穿透会挡住正文的
  点击和选择。
- **`pause()` / `resume()`**：窗口隐藏或最小化时把三个定时器全停掉，重新出现时
  只接空闲调度，不重播入场。

## 六、验收

```bash
# 离屏逐帧看六个动作 + 眨眼，产物在 .codepulse/ui-preview/mascot/
python scripts/preview_mascot.py

# 真实窗口里的落位（深/浅各一张整窗 + 角落 1:1 裁切）
python scripts/preview_mascot_in_window.py

python -m pytest tests/test_desktop_mascot.py -q
```
