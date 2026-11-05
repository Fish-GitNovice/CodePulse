# 聊天滚动优化验证（2026-11-05）

## 已实现

- 普通鼠标滚轮采用 140 ms 的短缓动；连续滚轮累加距离，反向时丢弃旧方向余量。
- 向上滚动的第一帧即退出自动追随，避免生成中的新 token 把尚未离开底部容差区的缓动拉回底部。
- 触控板的像素滚动与系统惯性、滚动条拖动、键盘和消息定位保持直接响应；开始拖动、隐藏页面或程序定位时取消旧缓动。
- 透明壁纸主题的聊天视口改为缓存固定背景，仅在壁纸、窗口尺寸、位置、缩放或外观变化时重建。上下渐隐各用一个窄条处理，不再给整个聊天视口做透明度合成。
- 壁纸发布新帧时显式刷新缓存；隐藏的会话释放大图。长回复里的代码块按可见范围查找和绘制。
- 应用级活动监听将子视口已接收的滚轮通知交给壁纸模块。滚动与拖动期间暂缓发布壁纸帧，结束后恢复；已经在后台处理的旧帧也不能绕过这一限制触发整窗重绘。视频解码继续运行。
- 保持对话、输入框、右侧面板与后台任务入口的布局。

## 同条件渲染对比

探针：`scripts/bench_chat_scroll.py`。隔离配置与用户目录，不调用模型。

`--legacy-render` 只恢复原来的透明视口与整块透明度遮罩；两边使用相同内容和当前交互节流。因此下面的对比保守地衡量渲染路径收益，不把视频节流的额外收益算进来。

| 场景 | 原渲染中位耗时 | 新渲染中位耗时 | 原 P95 | 新 P95 |
| --- | ---: | ---: | ---: | ---: |
| 150% 缩放、1700×1000 窗口、32 条消息、每条回复含 12 组代码与表格、80 步拖动 | 14.736 ms | 6.195 ms | 18.697 ms | 8.624 ms |

中位处理耗时降低约 58%。数据包含事件处理和绘制，启用相同的 profiler；这不是实际屏幕帧率或完整鼠标输入延迟的承诺。

可复现命令（PowerShell，依次执行，避免其他测试争用 CPU）：

```powershell
$env:QT_SCALE_FACTOR = '1.5'
.venv/Scripts/python.exe scripts/bench_chat_scroll.py --output output/scroll-review-20261105/drag-150-before.json --messages 16 --blocks 12 --frames 80 --wallpaper --effects --kind rich --width 1700 --height 1000 --legacy-render --drag --profile
.venv/Scripts/python.exe scripts/bench_chat_scroll.py --output output/scroll-review-20261105/drag-150-after.json --messages 16 --blocks 12 --frames 80 --wallpaper --effects --kind rich --width 1700 --height 1000 --drag --profile
```

另外刻意不发输入事件、让壁纸持续更新的高缩放探针，中位耗时为 47.790 → 45.781 ms，收益很小。它表明只加背景缓存不足以解决动态壁纸争用；必须让真实滚动事件接通交互节流。100% 缩放的同类复杂回复探针为 19.942 → 11.267 ms。

`--wheel` 会通过 QWindow 注入真实滚轮事件并等待 16 ms，让异步缓动推进；其计时包含这段等待，不与直接设置滚动条的耗时混用。

## 检查范围

专项覆盖滚轮连续输入、反向、触控板、嵌套工具输出、拖动、输入框位置、壁纸缓存命中与更新、尺寸变化、玻璃不透明度、上下渐隐、生成中滚动和实际视频解码。

专项合计 64 个不同用例通过：`verified-final.log` 为 63 通过，随后新增的向上滚动追随用例单独通过，并连同滚轮与生成中响应测试重跑 35 个用例全部通过（`follow-upward-final.log`、`follow-tolerance-final.log`）。相关文件 Ruff 与 diff 空白检查通过。

额外实测确认视频转换在工作线程，处理结果回到 GUI 线程发布；这里保留了线程回归检查，没有把采样器显示的后台开销误判成界面线程错误。Qt 的线程规则参考 [Qt for Python 官方文档](https://doc.qt.io/qtforpython-6/tutorials/basictutorial/signals_and_slots.html#thread-affinity)。

渐隐截图在 150% 缩放时，窄条渐变与全视口遮罩的量化有不到一个物理像素的差异，RGB 容差为 6/255；固定位置的壁纸、背景缓存刷新和消息布局另有独立断言。

扩展回归记录：`output/scroll-review-20261105/cache-glass-font.log` 为 218 通过、1 跳过、2 失败。两个失败是已有的默认字重 500/400 与权限状态 requested/waiting 断言差异，之前也已记在 `docs/desktop-perf-notes.md`。

`test_scrollbar_geometry.py::test_wallpaper_sidebar_has_no_scroll_track_outline[dark]` 另有既有失败：最后一个物理像素是现有侧栏外边线，测试把它当成滚动槽；禁用本次新背景渲染后仍失败，记录在 `output/scroll-review-20261105/sidebar-legacy.log`。本次未改动侧栏边框及该断言。
